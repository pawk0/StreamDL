import contextlib
import logging
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

from server.cleanup import cleanup_task_files
from server.config import load_settings, match_provider, resolve_provider_limit
from server.diagnostics import redact_message, redact_url
from server.engine import SizeProbeDeferred, execute_download, probe_download_size
from server.log_privacy import remember_provider
from server.ratelimit import group_held
from server.reservations import NameReservations
from server.task import (
    CLEARABLE_STATUSES,
    FINAL_STATUSES,
    LIVE_STATUSES,
    PAUSABLE_STATUSES,
    DownloadTask,
    WorkerStatus,
    apply_worker_status,
)
from server.utils import get_header, normalize_url, staging_dir, title_stem

logger = logging.getLogger("video_dl.downloader")


class DuplicateTaskError(ValueError):
    """Raised when an equivalent task (see _raise_if_duplicate_locked) is already queued or downloading."""


class AlreadyDownloadedError(ValueError):
    """Raised when add_task was asked to warn and an equivalent task's finished file still exists."""


def _title_key(title: str | None) -> str | None:
    """Case-insensitive identity of a task's output name; None for a placeholder title."""
    stem = title_stem(title)
    return stem.lower() if stem else None


def _task_title_keys(task: DownloadTask) -> set[str | None]:
    """The names a task goes by: the title it was added with and the one it has now.

    They differ once a counter was appended or a placeholder gave way to the extracted title.
    """
    return {_title_key(task.requested_title), _title_key(task.title)}


# Where move_task can put a queued task, relative to the other queued tasks.
QueueMove = Literal["top", "up", "down", "bottom"]

# How long cancel_task and retry_task wait for a stopping worker to exit before returning.
WORKER_EXIT_WAIT_SECONDS = 1.5

# Queued tasks whose download size is looked up at once; one per provider at a time, and
# none for a provider held after a 429 (see _start_size_probes_locked).
SIZE_PROBE_LIMIT = 2


class DownloadManager:
    """
    Manages the queue, concurrency limits, and thread dispatching for downloads.
    Thread-safe; create_app() builds one instance per application.

    Ownership rules:
      - Task status changes only under self._lock. User actions set it in the methods
        below; workers report through _report_status (see apply_worker_status), and
        _finish_worker_locked settles the state once a worker has exited.
      - A task has a running worker exactly while it is in self._active_threads.
        Every running worker counts against max_concurrent; it counts against its
        provider's limit until post-processing starts (DownloadTask.post_processing).
      - Output names that tasks have reserved live in self._reservations; its class
        docstring lists when a task reserves, keeps and releases one.
      - A task's files are deleted only while no worker runs it. A task cancelled or
        cleared mid-run is cleaned up by its own worker thread once the engine returns.
        Each task is cleaned up once, and keeps its reserved name until that is done
        (_clean_up_task), so cleanup never deletes files of a later task with that name.
      - Size probes only read metadata: they never change a task's status or files, and
        hand their result to DownloadTask.offer_estimate, which ranks every source. The
        dispatcher starts them, so a manager that was never started makes no requests.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.tasks: dict[str, DownloadTask] = {}
        self.task_order: list[str] = []
        self._active_threads: dict[str, threading.Thread] = {}
        # Size lookups for queued tasks (see SIZE_PROBE_LIMIT).
        self._probe_threads: dict[str, threading.Thread] = {}
        self._reservations = NameReservations()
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
                if task.status in LIVE_STATUSES - {"paused"}:
                    self._request_pause_locked(task)
            threads = list(self._active_threads.values())
            if self._dispatcher_thread:
                threads.append(self._dispatcher_thread)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            logger.warning("Download shutdown timed out; partial files retained")

    def _equivalent_tasks_locked(
        self, url: str, titles: set[str | None], exclude_id: str | None = None
    ) -> Iterator[DownloadTask]:
        """The other tasks, in any status, with this URL and one of these title keys (call under the lock).

        `titles` holds _title_key values; None matches a task added without a usable title.
        """
        norm_url = normalize_url(url)
        for existing in self.tasks.values():
            if (
                existing.id != exclude_id
                and normalize_url(existing.url) == norm_url
                and not titles.isdisjoint(_task_title_keys(existing))
            ):
                yield existing

    def _raise_if_duplicate_locked(self, url: str, titles: set[str | None], exclude_id: str | None = None) -> None:
        """Reject a task equivalent to a live one (call under the lock)."""
        for existing in self._equivalent_tasks_locked(url, titles, exclude_id):
            if existing.status in LIVE_STATUSES:
                raise DuplicateTaskError(f"Task '{existing.title}' for '{url}' is already queued or downloading")

    def _raise_if_downloaded_locked(self, url: str, title: str | None, quality: str, fmt: str) -> None:
        """Reject a task whose result is already on disk, as far as the listed tasks show (call under the lock).

        A different quality or format gives a different file, and a deleted or moved file is
        a reason to download again, so neither counts.
        """
        for existing in self._equivalent_tasks_locked(url, {_title_key(title)}):
            if (
                existing.status == "completed"
                and (existing.quality, existing.format) == (quality, fmt)
                and existing.filepath
                and Path(existing.filepath).is_file()
            ):
                raise AlreadyDownloadedError(f"Task {existing.id} already downloaded this")

    def add_task(
        self,
        url: str,
        title: str | None = None,
        quality: str = "best",
        fmt: str = "mp4",
        headers: dict[str, str] | None = None,
        provider_name: str | None = None,
        page_url: str | None = None,
        size_hint: int | None = None,
        size_estimate: int | None = None,
        warn_if_downloaded: bool = False,
    ) -> DownloadTask:
        """Queue a download.

        Raises DuplicateTaskError if an equivalent task is live and, only with
        `warn_if_downloaded`, AlreadyDownloadedError if one completed and its file still exists.
        """
        task_id = str(uuid.uuid4())[:8]

        with self._lock:
            self._raise_if_duplicate_locked(url, {_title_key(title)})
            if warn_if_downloaded:
                self._raise_if_downloaded_locked(url, title, quality, fmt)

            # A placeholder title reserves nothing; the worker claims the extracted name.
            final_title = title
            if title and title_stem(title):
                final_title = self._reservations.claim(task_id, load_settings()["download_dir"], title)

            task = DownloadTask(
                task_id=task_id,
                url=url,
                title=final_title,
                quality=quality,
                fmt=fmt,
                headers=headers,
                provider_name=provider_name,
                page_url=page_url,
            )
            task.requested_title = title
            # A size the page states ranks below a length the browser saw, whichever comes
            # first. Only size_hint can later count as measured.
            if size_estimate:
                task.offer_estimate(size_estimate, "stated")
            if size_hint:
                task.size_hint = size_hint
                task.offer_estimate(size_hint, "hint")
            self.tasks[task_id] = task
            self.task_order.append(task_id)
        self._wake.set()

        logger.info("Task %s [%s] added to queue for %s", task_id, task.provider_name, redact_url(url))
        return task

    def pause_task(self, task_id: str) -> bool:
        """Pause a waiting or downloading task; False if it cannot be paused (any more).

        A pause accepted just before the last stream finishes comes too late, and the task
        completes.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status not in PAUSABLE_STATUSES or task.pause_requested:
                return False
            if task.status == "processing" and task.post_processing:
                # Everything is downloaded; the engine finishes the file instead of stopping.
                return False
            self._request_pause_locked(task)
            return True

    def _request_pause_locked(self, task: DownloadTask) -> None:
        """Ask the task to pause: a running worker stops first, anything else pauses now."""
        task.pause_requested = True
        task.status = "pausing" if self._has_live_worker_locked(task.id) else "paused"
        task.reset_transfer_stats()

    def _has_live_worker_locked(self, task_id: str) -> bool:
        """True while the task's worker thread is still running (call under the lock)."""
        thread = self._active_threads.get(task_id)
        return thread is not None and thread.is_alive()

    def resume_task(self, task_id: str) -> bool:
        """Return a paused task to the end of the queue.

        A resumed task waits for a free global and provider slot like any queued task;
        move_task or start_task let the user run it sooner.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if self._stop_dispatcher or not task or not task.pause_requested or task.resume_requested or task.cancel_requested:
                return False
            if task.status in FINAL_STATUSES:
                return False
            if self._has_live_worker_locked(task_id):
                # Re-queue only after the old worker releases its file handles.
                task.resume_requested = True
                task.status = "resuming"
                return True
            self._requeue_locked(task)
        self._wake.set()
        return True

    def start_task(self, task_id: str) -> bool:
        """Start a queued task now, bypassing the global and per-provider limits."""
        with self._lock:
            task = self.tasks.get(task_id)
            if self._stop_dispatcher or not task or task.status != "queued" or task.cancel_requested:
                return False
            if self._has_live_worker_locked(task_id):
                return False
            self._start_task_locked(task)
        logger.info("Task %s force-started past queue limits", task_id)
        return True

    def move_task(self, task_id: str, to: QueueMove) -> bool:
        """Change where a queued task waits; False if the task is not queued.

        Positions count queued tasks only, so running and finished tasks keep their places:
        "top" puts the task before the first queued task, giving it the next free slot its
        provider allows; "up" and "down" swap it with the nearest queued task; "bottom" puts
        it at the end, like a new task. Moving past either end is a successful no-op, so a
        click based on a slightly stale view never shows an error.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status != "queued":
                return False
            queued = [
                tid for tid in self.task_order
                if (t := self.tasks.get(tid)) and t.status == "queued"
            ]
            index = queued.index(task_id)
            if to == "bottom":
                if index < len(queued) - 1:
                    self._append_to_queue_locked(task)
            elif to == "top":
                if index > 0:
                    self.task_order.remove(task_id)
                    self.task_order.insert(self.task_order.index(queued[0]), task_id)
            else:
                neighbour = index - 1 if to == "up" else index + 1
                if 0 <= neighbour < len(queued):
                    a = self.task_order.index(task_id)
                    b = self.task_order.index(queued[neighbour])
                    self.task_order[a], self.task_order[b] = self.task_order[b], self.task_order[a]
        logger.info("Task %s moved %s in the queue", task_id, to)
        return True

    def retry_task(self, task_id: str) -> bool:
        """Re-queue a failed task at the end of the queue.

        The task keeps its output template and tracked files, so the retry writes to the
        same filename and yt-dlp can continue from any partial file the failed run left.
        Raises DuplicateTaskError if an equivalent task or the same filename is now live.
        """
        with self._lock:
            task = self.tasks.get(task_id)
            worker = self._active_threads.get(task_id) if task and task.status == "failed" else None
        if worker is not None:
            # A task reads as failed slightly before its worker has exited.
            worker.join(timeout=WORKER_EXIT_WAIT_SECONDS)

        with self._lock:
            task = self.tasks.get(task_id)
            if self._stop_dispatcher or not task or task.status != "failed":
                return False
            if self._has_live_worker_locked(task_id):
                # The failed worker has still not unwound; starting now would overlap it.
                return False
            self._raise_if_duplicate_locked(task.url, _task_title_keys(task), exclude_id=task_id)

            # The retry keeps its output name, so it must not share it with a live task.
            clean_title = title_stem(task.title)
            if clean_title:
                if any(
                    (other := self.tasks.get(tid)) and other.status in LIVE_STATUSES
                    for tid in self._reservations.conflicts(task_id, clean_title)
                ):
                    raise DuplicateTaskError(
                        f"Another task is already downloading to '{clean_title}'"
                    )
                self._reservations.reserve(task_id, clean_title)

            self._append_to_queue_locked(task)
            task.reset_for_retry()
            task.status = "queued"
        self._wake.set()
        logger.info("Task %s re-queued for retry", task_id)
        return True

    def _append_to_queue_locked(self, task: DownloadTask) -> None:
        """Move a task to the end of the dispatch order, behind every task already waiting."""
        self.task_order.remove(task.id)
        self.task_order.append(task.id)

    def _requeue_locked(self, task: DownloadTask) -> None:
        """Put a paused task back at the end of the queue; the dispatcher applies the limits."""
        self._append_to_queue_locked(task)
        task.clear_pause_requests()
        task.status = "queued"
        task.reset_transfer_stats()

    def _start_task_locked(self, task: DownloadTask) -> None:
        """Start a worker under the manager lock; limits are the caller's responsibility."""
        task.clear_pause_requests()
        task.status = "downloading"
        task.post_processing = False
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
            worker = self._active_threads.get(task_id)
            if worker is None:
                task.completed_at = time.time()
                logger.info("Queued task %s cancelled.", task_id)
            else:
                # The progress hook raises on its next call; the worker then cleans up on exit.
                logger.info("Cancellation requested for active task %s.", task_id)

        if worker is not None:
            # Wait briefly so callers usually see the files gone, but never clean up under a
            # running worker: it would close and delete the files it is still writing.
            worker.join(timeout=WORKER_EXIT_WAIT_SECONDS)
            return True

        # File deletion retries on locked files (Windows), so it never runs under the manager lock.
        self._clean_up_task(task)
        return True

    def _clean_up_task(self, task: DownloadTask) -> None:
        """Delete a stopped task's files, then give up its name (call without the lock)."""
        try:
            cleanup_task_files(task)
        finally:
            with self._lock:
                self._reservations.release(task.id)
                self._prune_staging_locked()

    def _prune_staging_locked(self) -> None:
        """Remove the staging folder once it is empty and no worker can be writing into it.

        Workers start under the manager lock and yt-dlp recreates the folder when it
        needs it, so checking for active workers under the same lock is race-free.
        """
        if self._active_threads:
            return
        # Missing, or still holds partial files that a resume or retry needs.
        with contextlib.suppress(OSError):
            Path(staging_dir(load_settings()["download_dir"])).rmdir()

    def _remove_finished_task_locked(self, task_id: str) -> DownloadTask | None:
        """Drop a finished task; return it if its files still need cleanup outside the lock.

        Failed tasks keep their files while listed so a retry can resume. Once cleared
        nothing can resume them, so they are cleaned up exactly like cancelled tasks.
        A task whose worker is still unwinding is left for that worker to clean up.
        Cancelled tasks were cleaned up when they stopped, or are about to be; their name may
        belong to a newer download since, so they are never cleaned up again here.
        """
        task = self.tasks.pop(task_id)
        if task_id in self.task_order:
            self.task_order.remove(task_id)
        if task.status == "completed":
            self._reservations.release(task_id)
            return None
        if task.status == "cancelled":
            return None
        if task_id in self._active_threads:
            self._cleanup_on_exit.add(task_id)
            return None
        return task

    def clear_task(self, task_id: str) -> bool:
        """Remove one finished task using the same cleanup rules as bulk clearing."""
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status not in FINAL_STATUSES:
                return False
            to_clean = self._remove_finished_task_locked(task_id)
        if to_clean:
            self._clean_up_task(to_clean)
        return True

    def clear_finished(self):
        """Remove completed and cancelled tasks; failed tasks stay listed so they can be retried."""
        with self._lock:
            to_remove = [tid for tid, t in self.tasks.items() if t.status in CLEARABLE_STATUSES]
            for tid in to_remove:
                # Neither status leaves files to clean up here.
                self._remove_finished_task_locked(tid)
            self._prune_staging_locked()
        logger.info("Cleared %s finished tasks.", len(to_remove))

    def get_all_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self.tasks[tid].to_dict() for tid in self.task_order if tid in self.tasks]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self.tasks.get(task_id)
            return task.to_dict() if task else None

    def rematch_providers(self, settings: Mapping[str, Any] | None = None):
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
                match = match_provider(task.url, get_header(task.headers, "Referer"), settings)
                task.provider_id, task.provider_name, task.provider_limit = match
                remember_provider(task, task.provider_name)
        logger.info("Rematched tasks against updated provider configuration.")

    def _dispatcher_loop(self):
        while not self._stop_dispatcher:
            # Poll for settings edits, but wake at once on stop, new tasks or when a worker frees a slot.
            self._wake.wait(0.5)
            self._wake.clear()
            if self._stop_dispatcher:
                break
            settings = load_settings()
            max_concurrent = settings["max_concurrent"]

            with self._lock:
                if self._stop_dispatcher:
                    break
                self._dispatch_locked(settings, max_concurrent)
                # After dispatching, so tasks that just started are not looked up twice.
                self._start_size_probes_locked()

    def _dispatch_locked(self, settings: Mapping[str, Any], max_concurrent: int) -> None:
        """Start queued tasks in order while the global and per-provider limits allow."""
        # Clean up finished threads
        finished_tids = [tid for tid, th in self._active_threads.items() if not th.is_alive()]
        for tid in finished_tids:
            del self._active_threads[tid]

        active_count = len(self._active_threads)
        if active_count >= max_concurrent:
            return

        # Count each provider's running downloads. A task that is post-processing still
        # holds its global slot (ffmpeg uses the disk and CPU) but no longer contacts its
        # provider, so the next download from that provider can start meanwhile.
        provider_counts: dict[str, int] = {}
        for tid in self._active_threads:
            t = self.tasks.get(tid)
            if t and not t.post_processing:
                provider_counts[t.provider_id] = provider_counts.get(t.provider_id, 0) + 1

        slots_available = max_concurrent - active_count
        for tid in self.task_order:
            task = self.tasks.get(tid)
            if task and task.status == "queued" and not task.cancel_requested:
                p_active = provider_counts.get(task.provider_id, 0)
                # Dynamically resolve latest limit for this provider from settings
                p_limit = resolve_provider_limit(task.provider_id, settings)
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

    def _start_size_probes_locked(self) -> None:
        """Look up the download size of queued tasks, in queue order, within SIZE_PROBE_LIMIT.

        Each task is looked up once; a failed lookup leaves its size unknown rather than
        sending the provider more requests. The worker's own extraction refreshes it.
        A provider whose host answered 429 lately is held (server/ratelimit.py): its lookups
        wait, so they do not compete with its downloads while the host is sensitive.
        """
        if self._stop_dispatcher:
            return
        busy_providers = {
            task.provider_id for tid in self._probe_threads if (task := self.tasks.get(tid))
        }
        for tid in self.task_order:
            if len(self._probe_threads) >= SIZE_PROBE_LIMIT:
                return
            task = self.tasks.get(tid)
            if (
                not task or task.status != "queued" or task.cancel_requested or task.size_checked
                or tid in self._probe_threads or task.provider_id in busy_providers
                or group_held(task.provider_id)
            ):
                continue
            thread = threading.Thread(target=self._run_size_probe, args=(task,), daemon=True)
            self._probe_threads[tid] = thread
            busy_providers.add(task.provider_id)
            thread.start()

    def _run_size_probe(self, task: DownloadTask) -> None:
        """Size probe thread body; _start_size_probes_locked registered the thread first."""
        estimate = None
        deferred = False
        try:
            estimate = probe_download_size(task)
        except SizeProbeDeferred as err:
            # Not checked yet: the lookup runs again once the provider is no longer held.
            deferred = True
            logger.info("Task %s size lookup deferred: %s", task.id, err)
        except Exception as err:  # noqa: BLE001 - a failed lookup only leaves the size unknown
            logger.info("Task %s size lookup failed: %s", task.id, redact_message(str(err)))
        finally:
            # Before size_checked, so the task never reads as checked without its size.
            if estimate is not None:
                task.offer_estimate(estimate.download, estimate.kind)
            with self._lock:
                self._probe_threads.pop(task.id, None)
                if not deferred:
                    task.size_checked = True
            # A probe slot was freed; let the dispatcher start the next lookup.
            self._wake.set()

    def _claim_name(self, task: DownloadTask, download_dir: str, stem: str) -> str:
        """Pick the worker's output stem against other tasks' reservations and the disk, and reserve it.

        Runs under the lock, so two workers that resolve the same title cannot both claim it.
        """
        with self._lock:
            return self._reservations.claim(task.id, download_dir, stem)

    def _report_status(self, task: DownloadTask, status: WorkerStatus, error_message: str | None = None) -> bool:
        """Apply a status reported by a worker; False tells it the task was cancelled."""
        with self._lock:
            applied = apply_worker_status(task, status, error_message)
        if applied and status == "processing" and task.post_processing:
            # Its provider slot is free now; let the dispatcher start the next task.
            self._wake.set()
        return applied

    def _finish_worker_locked(self, task: DownloadTask) -> bool:
        """Settle a task's state once its worker has exited; True if its files need cleanup."""
        self._active_threads.pop(task.id, None)
        needs_cleanup = task.id in self._cleanup_on_exit
        self._cleanup_on_exit.discard(task.id)
        if task.cancel_requested or task.status == "cancelled":
            task.status = "cancelled"
            task.completed_at = task.completed_at or time.time()
            needs_cleanup = True
        elif task.pause_requested and task.status not in FINAL_STATUSES:
            task.status = "paused"
            if task.resume_requested and not self._stop_dispatcher:
                # The worker's exit wakes the dispatcher, which starts it when a slot allows.
                self._requeue_locked(task)
        elif task.status not in FINAL_STATUSES:
            # Only an engine bug gets here; never leave a task "downloading" with no worker.
            task.status = "failed"
            task.error_message = task.error_message or "Download worker exited unexpectedly."
            task.completed_at = time.time()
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
                self._clean_up_task(task)
            # A worker slot was freed; let the dispatcher start the next queued task now.
            self._wake.set()
