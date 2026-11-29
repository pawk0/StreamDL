import logging
import os
import threading
import time
import uuid

from server.cleanup import cleanup_task_files
from server.config import load_settings, match_provider
from server.diagnostics import redact_url
from server.engine import execute_download
from server.task import FINAL_STATUSES, DownloadTask, apply_worker_status
from server.utils import (
    get_unique_base,
    is_generic_title,
    normalize_url,
    sanitize_filename,
    staging_dir,
)

logger = logging.getLogger("video_dl.downloader")


class DuplicateTaskError(ValueError):
    """Raised when an identical task (same sanitized title and URL) is already queued or downloading."""



# Tasks that still own (or will own) a worker, a queue slot or a reserved filename.
LIVE_STATUSES = frozenset({"queued", "downloading", "processing", "pausing", "paused", "resuming"})

# How long cancel_task waits for an active worker to unwind and clean up before returning.
CANCEL_WAIT_SECONDS = 1.5


class DownloadManager:
    """
    Manages the queue, concurrency limits, and thread dispatching for downloads.
    Thread-safe; create_app() builds one instance per application.

    Ownership rules:
      - Task status changes only under self._lock. User actions set it in the methods
        below; workers report through _report_status (see apply_worker_status), and
        _finish_worker_locked settles the state once a worker has exited.
      - A task has a running worker exactly while it is in self._active_threads.
      - A task's files are deleted only while no worker runs it. A task cancelled or
        cleared mid-run is cleaned up by its own worker thread once the engine returns.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.tasks: dict[str, DownloadTask] = {}
        self.task_order: list[str] = []
        self._active_threads: dict[str, threading.Thread] = {}
        self._reserved_names: dict[str, str] = {}
        # Finished tasks cleared while their worker was still unwinding; it cleans them up on exit.
        self._cleanup_on_exit: set[str] = set()
        self._stop_dispatcher = False
        # Set to make the dispatcher re-scan immediately instead of finishing its poll interval.
        self._wake = threading.Event()

        self._dispatcher_thread: threading.Thread | None = None

    def start(self) -> None:
        """Start dispatching explicitly; construction never starts background work."""
        with self._lock:
            if self._dispatcher_thread and self._dispatcher_thread.is_alive():
                return
            self._stop_dispatcher = False
            self._wake.clear()
            self._dispatcher_thread = threading.Thread(target=self._dispatcher_loop, daemon=True)
            self._dispatcher_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Pause work, preserving partial files, within one bounded join budget."""
        deadline = time.monotonic() + timeout
        with self._lock:
            self._stop_dispatcher = True
            self._wake.set()
            for task in self.tasks.values():
                task.resume_requested = False
                if task.status in {"queued", "downloading", "processing", "resuming", "pausing"}:
                    task.pause_requested = True
                    task.status = "pausing" if task.id in self._active_threads else "paused"
            threads = list(self._active_threads.values())
            if self._dispatcher_thread:
                threads.append(self._dispatcher_thread)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            logger.warning("Download shutdown timed out; partial files retained")

    def _raise_if_duplicate_locked(self, url: str, title: str | None, exclude_id: str | None = None) -> None:
        """Reject a task whose sanitized title and URL match a live task (call under the lock)."""
        norm_url = normalize_url(url)
        clean_title = sanitize_filename(title) if title else None
        clean_title_lower = (
            clean_title.lower()
            if clean_title and not is_generic_title(clean_title)
            else None
        )
        for existing in self.tasks.values():
            if existing.id == exclude_id or existing.status not in LIVE_STATUSES:
                continue
            ex_clean = sanitize_filename(existing.title) if existing.title else None
            ex_sanitized = (
                ex_clean.lower()
                if ex_clean and not is_generic_title(ex_clean)
                else None
            )
            ex_url = normalize_url(existing.url)

            # Same sanitized name + same url -> reject
            if clean_title_lower and ex_sanitized and clean_title_lower == ex_sanitized:
                if norm_url == ex_url:
                    raise DuplicateTaskError(
                        f"Task with name '{title}' and URL '{url}' is already queued or downloading"
                    )
            elif not clean_title_lower and not ex_sanitized and norm_url == ex_url:
                raise DuplicateTaskError(
                    f"Task for '{url}' is already queued or downloading"
                )

    def add_task(
        self,
        url: str,
        title: str | None = None,
        quality: str = "best",
        fmt: str = "mp4",
        headers: dict[str, str] | None = None,
        provider_id: str | None = None,
        provider_name: str | None = None,
        provider_limit: int | None = None,
    ) -> DownloadTask:
        clean_title = sanitize_filename(title) if title else None
        has_title = bool(clean_title and not is_generic_title(clean_title))

        task_id = str(uuid.uuid4())[:8]

        with self._lock:
            # Prune reservations for tasks that failed or were cancelled
            dead_ids = [
                tid for tid, t in self.tasks.items()
                if t.status in ["failed", "cancelled"] and tid in self._reserved_names
            ]
            for tid in dead_ids:
                del self._reserved_names[tid]

            self._raise_if_duplicate_locked(url, title)

            # Compute unique title and register reservation under lock
            final_title = title
            if has_title and title:
                settings = load_settings()
                download_dir = str(settings.get("download_dir", ""))
                reserved_set = set(self._reserved_names.values())
                final_title = get_unique_base(download_dir, title, reserved_names=reserved_set)
                self._reserved_names[task_id] = sanitize_filename(final_title).lower()

            task = DownloadTask(
                task_id=task_id,
                url=url,
                title=final_title,
                quality=quality,
                fmt=fmt,
                headers=headers,
                provider_id=provider_id,
                provider_name=provider_name,
                provider_limit=provider_limit,
            )
            self.tasks[task_id] = task
            self.task_order.append(task_id)
        self._wake.set()

        logger.info("Task %s [%s] added to queue for %s", task_id, task.provider_name, redact_url(url))
        return task

    def pause_task(self, task_id: str) -> bool:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status not in {"queued", "downloading", "processing"} or task.pause_requested:
                return False
            task.pause_requested = True
            task.status = "pausing" if task_id in self._active_threads else "paused"
            task.speed = "0 B/s"
            task.speed_raw = 0
            task.eta = "--:--"
            return True

    def resume_task(self, task_id: str) -> bool:
        with self._lock:
            task = self.tasks.get(task_id)
            if self._stop_dispatcher or not task or not task.pause_requested or task.resume_requested or task.cancel_requested:
                return False
            if task.status in {"completed", "failed", "cancelled"}:
                return False
            thread = self._active_threads.get(task_id)
            if thread and thread.is_alive():
                # Restart directly after the old worker releases its file handles.
                task.resume_requested = True
                task.status = "resuming"
            else:
                self._start_task_locked(task)
            return True

    def retry_task(self, task_id: str) -> bool:
        """Re-queue a failed task in place.

        The task keeps its output template and tracked files, so the retry writes to the
        same filename and yt-dlp can continue from any partial file the failed run left.
        Raises DuplicateTaskError if an equivalent task or the same filename is now live.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if self._stop_dispatcher or not task or task.status != "failed":
                return False
            thread = self._active_threads.get(task_id)
            if thread and thread.is_alive():
                # The failed worker has not unwound yet; starting now would overlap it.
                return False
            self._raise_if_duplicate_locked(task.url, task.title, exclude_id=task_id)

            clean_title = sanitize_filename(task.title) if task.title else None
            if clean_title and not is_generic_title(clean_title):
                reserved = clean_title.lower()
                if any(
                    name == reserved and tid != task_id and tid in self.tasks
                    and self.tasks[tid].status in LIVE_STATUSES
                    for tid, name in self._reserved_names.items()
                ):
                    raise DuplicateTaskError(
                        f"Another task is already downloading to '{clean_title}'"
                    )
                self._reserved_names[task_id] = reserved

            task.status = "queued"
            task.error_message = None
            task.cancel_requested = False
            task.pause_requested = False
            task.resume_requested = False
            task.progress = 0.0
            task.speed = "0 B/s"
            task.speed_raw = 0
            task.eta = "--:--"
            task.started_at = None
            task.completed_at = None
            task.file_size = None
        self._wake.set()
        logger.info("Task %s re-queued for retry", task_id)
        return True

    def _start_task_locked(self, task: DownloadTask) -> None:
        """Start under the manager lock; explicit resumes bypass queue limits."""
        task.pause_requested = False
        task.resume_requested = False
        task.status = "downloading"
        task.completed_at = None
        task.error_message = None
        th = threading.Thread(target=self._run_worker, args=(task,), daemon=True)
        self._active_threads[task.id] = th
        th.start()

    def cancel_task(self, task_id: str) -> bool:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status in FINAL_STATUSES:
                return False

            task.cancel_requested = True
            task.status = "cancelled"
            self._reserved_names.pop(task_id, None)
            worker = self._active_threads.get(task_id)
            if worker is None:
                task.completed_at = time.time()
                logger.info(f"Queued task {task_id} cancelled.")
            else:
                # The progress hook raises on its next call; the worker then cleans up on exit.
                logger.info(f"Cancellation requested for active task {task_id}.")

        if worker is not None:
            # Wait briefly so callers usually see the files gone, but never clean up under a
            # running worker: it would close and delete the files it is still writing.
            worker.join(timeout=CANCEL_WAIT_SECONDS)
            return True

        # File deletion retries on locked files (Windows), so it never runs under the manager lock.
        cleanup_task_files(task)
        self._prune_staging()
        return True

    def _prune_staging(self) -> None:
        with self._lock:
            self._prune_staging_locked()

    def _prune_staging_locked(self) -> None:
        """Remove the staging folder once it is empty and no worker can be writing into it.

        Workers start under the manager lock and yt-dlp recreates the folder when it
        needs it, so checking for active workers under the same lock is race-free.
        """
        if self._active_threads:
            return
        download_dir = load_settings().get("download_dir")
        if not download_dir:
            return
        try:
            os.rmdir(staging_dir(str(download_dir)))
        except OSError:
            pass  # Missing, or still holds partial files that a resume or retry needs.

    def _remove_finished_task_locked(self, task_id: str) -> DownloadTask | None:
        """Drop a finished task; return it if its files still need cleanup outside the lock.

        Failed tasks keep their files while listed so a retry can resume. Once cleared
        nothing can resume them, so they are cleaned up exactly like cancelled tasks.
        A task whose worker is still unwinding is left for that worker to clean up.
        """
        task = self.tasks.pop(task_id)
        self._reserved_names.pop(task_id, None)
        if task_id in self.task_order:
            self.task_order.remove(task_id)
        if task.status not in {"cancelled", "failed"}:
            return None
        if task_id in self._active_threads:
            self._cleanup_on_exit.add(task_id)
            return None
        return task

    def clear_task(self, task_id: str) -> bool:
        """Remove one finished task using the same cleanup rules as bulk clearing."""
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status not in {"completed", "failed", "cancelled"}:
                return False
            to_clean = self._remove_finished_task_locked(task_id)
        if to_clean:
            cleanup_task_files(to_clean)
            self._prune_staging()
        return True

    def clear_finished(self):
        with self._lock:
            to_remove = [
                tid for tid, t in self.tasks.items()
                if t.status in ["completed", "failed", "cancelled"]
            ]
            removed = [self._remove_finished_task_locked(tid) for tid in to_remove]
        for task in removed:
            if task:
                cleanup_task_files(task)
        self._prune_staging()
        logger.info(f"Cleared {len(to_remove)} finished tasks.")

    def get_all_tasks(self) -> list[dict]:
        with self._lock:
            return [self.tasks[tid].to_dict() for tid in self.task_order if tid in self.tasks]

    def get_task(self, task_id: str) -> dict | None:
        with self._lock:
            task = self.tasks.get(task_id)
            return task.to_dict() if task else None

    def rematch_providers(self, settings: dict | None = None):
        """
        Re-evaluates and updates provider assignments (provider_id, provider_name,
        and provider_limit) for all active and queued tasks in-memory.

        Live Rematching Invariant:
        Whenever provider definitions, URL patterns, or concurrency limits are updated in
        settings, this method dynamically reconciles in-flight and pending tasks without
        dropping task state, interrupting downloads, or requiring server restarts.
        """
        if settings is None:
            settings = load_settings()
        with self._lock:
            for task in self.tasks.values():
                referer = task.headers.get("Referer") or task.headers.get("referer")
                pid, pname, plimit = match_provider(task.url, referer, settings)
                task.provider_id = pid
                task.provider_name = pname
                task.provider_limit = plimit
        logger.info("Rematched tasks against updated provider configuration.")

    def _dispatcher_loop(self):
        while not self._stop_dispatcher:
            # Poll for settings edits, but wake at once on stop, new tasks or when a worker frees a slot.
            self._wake.wait(0.5)
            self._wake.clear()
            if self._stop_dispatcher:
                break
            settings = load_settings()
            max_concurrent = settings.get("max_concurrent", 3)

            with self._lock:
                if self._stop_dispatcher:
                    break
                # Clean up finished threads
                finished_tids = [tid for tid, th in self._active_threads.items() if not th.is_alive()]
                for tid in finished_tids:
                    del self._active_threads[tid]

                active_count = len(self._active_threads)
                if active_count >= max_concurrent:
                    continue

                # Calculate active count per provider
                provider_counts: dict[str, int] = {}
                for tid in self._active_threads:
                    t = self.tasks.get(tid)
                    if t:
                        provider_counts[t.provider_id] = provider_counts.get(t.provider_id, 0) + 1

                slots_available = max_concurrent - active_count
                if slots_available > 0:
                    for tid in self.task_order:
                        task = self.tasks.get(tid)
                        if task and task.status == "queued" and not task.cancel_requested:
                            p_active = provider_counts.get(task.provider_id, 0)
                            # Dynamically resolve latest limit for this provider from settings
                            provider_entry = next((p for p in (settings.get("providers") or []) if p.get("id") == task.provider_id), None)
                            if provider_entry:
                                p_limit = provider_entry.get("max_concurrent") or settings.get("max_concurrent_per_provider", 1)
                            else:
                                p_limit = settings.get("max_concurrent_per_provider", 1)
                            task.provider_limit = p_limit

                            # If this provider has hit its concurrency limit, skip this task for now
                            if p_active >= p_limit:
                                continue

                            # Start task in background thread
                            self._start_task_locked(task)
                            provider_counts[task.provider_id] = p_active + 1
                            slots_available -= 1
                            if slots_available <= 0:
                                break

    def _claim_name(self, task: DownloadTask, download_dir: str, stem: str) -> str:
        """Pick the worker's output stem against other tasks' reservations and the disk, and reserve it.

        Runs under the lock, so two workers that resolve the same title cannot both claim it.
        """
        with self._lock:
            reserved = {name for tid, name in self._reserved_names.items() if tid != task.id}
            unique = get_unique_base(download_dir, stem, reserved_names=reserved)
            self._reserved_names[task.id] = sanitize_filename(unique).lower()
            return unique

    def _report_status(self, task: DownloadTask, status: str, error_message: str | None = None) -> bool:
        """Apply a status reported by a worker; False tells it the task was cancelled."""
        with self._lock:
            return apply_worker_status(task, status, error_message)

    def _finish_worker_locked(self, task: DownloadTask) -> bool:
        """Settle a task's state once its worker has exited; True if its files need cleanup."""
        self._active_threads.pop(task.id, None)
        needs_cleanup = task.id in self._cleanup_on_exit
        self._cleanup_on_exit.discard(task.id)
        if task.cancel_requested:
            task.status = "cancelled"
            task.completed_at = task.completed_at or time.time()
            needs_cleanup = True
        elif task.pause_requested and task.status not in FINAL_STATUSES:
            task.status = "paused"
            if task.resume_requested and not self._stop_dispatcher:
                self._start_task_locked(task)
        elif task.status not in FINAL_STATUSES:
            # Only an engine bug gets here; never leave a task "downloading" with no worker.
            task.status = "failed"
            task.error_message = task.error_message or "Download worker exited unexpectedly."
            task.completed_at = time.time()
        if task.status in {"failed", "cancelled"}:
            self._reserved_names.pop(task.id, None)
        return needs_cleanup

    def _execute_download(self, task: DownloadTask):
        """Run one task's worker inline on the current thread (tests, tools)."""
        with self._lock:
            # Register it like a dispatched worker so cancel and clear see it running.
            self._active_threads.setdefault(task.id, threading.current_thread())
        self._run_worker(task)

    def _run_worker(self, task: DownloadTask):
        """Worker thread body; _start_task_locked registered the thread before starting it."""
        try:
            execute_download(task, report_status=self._report_status, claim_name=self._claim_name)
        finally:
            with self._lock:
                needs_cleanup = self._finish_worker_locked(task)
                if not needs_cleanup:
                    self._prune_staging_locked()
            if needs_cleanup:
                # The engine has returned, so no file of this task is being written any more.
                cleanup_task_files(task)
                self._prune_staging()
            # A worker slot was freed; let the dispatcher start the next queued task now.
            self._wake.set()
