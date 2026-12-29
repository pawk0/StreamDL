import logging
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, get_args

from server.config import match_provider
from server.diskspace import EstimateKind, replaces_estimate
from server.log_privacy import remember_file, remember_provider, remember_task
from server.streams import StreamType, stream_type_from_url
from server.utils import format_bytes, get_header

logger = logging.getLogger("video_dl.task")

# Every status a task can be in. The manager sets all of them; workers report only WorkerStatus.
#   queued      waiting in the queue for a free slot
#   downloading a worker is transferring data
#   processing  a worker is merging, converting or remuxing the downloaded data
#   pausing     a pause was requested and the worker is stopping
#   paused      stopped by the user, partial files kept; no worker
#   resuming    a resume was requested while the worker was still stopping
#   completed   finished; the output file is in place
#   failed      the download gave up; it can be retried
#   cancelled   stopped by the user; its files are removed
TaskStatus = Literal[
    "queued", "downloading", "processing", "pausing", "paused", "resuming", "completed", "failed", "cancelled",
]
# Statuses a download worker may report; everything else is set by the manager.
WorkerStatus = Literal["downloading", "processing", "pausing", "completed", "failed", "cancelled"]

# Steps of post-processing that the dashboard names.
ProcessingStep = Literal["merging", "converting", "remuxing"]

WORKER_STATUSES: frozenset[WorkerStatus] = frozenset(get_args(WorkerStatus))
FINAL_STATUSES: frozenset[TaskStatus] = frozenset({"completed", "failed", "cancelled"})
# Final statuses "Clear Finished" removes; failed tasks stay listed so they can be retried.
CLEARABLE_STATUSES: frozenset[TaskStatus] = frozenset({"completed", "cancelled"})
# A worker runs the task, or is stopping or about to restart it.
ACTIVE_STATUSES: frozenset[TaskStatus] = frozenset({"downloading", "processing", "pausing", "resuming"})
# Tasks that still own (or will own) a worker, a queue slot or a reserved filename.
LIVE_STATUSES: frozenset[TaskStatus] = frozenset({"queued", "paused", *ACTIVE_STATUSES})
# Statuses a user's pause applies to: waiting, or running with no stop under way. A
# "processing" task only between two streams, not once it is post-processing
# (DownloadTask.post_processing).
PAUSABLE_STATUSES: frozenset[TaskStatus] = frozenset({"queued", "downloading", "processing"})


def remaining_bytes(task: Mapping[str, Any]) -> int | None:
    """Extra disk space an unfinished task (a ``to_dict`` snapshot) still needs; None when unknown.

    The task's size estimate, else the size the running download reports, minus the bytes
    already downloaded. This is disk space, not bytes still to transfer: a failed or paused
    task keeps its partial file, so a source that can resume adds only the rest, and one
    that cannot overwrites the partial file and grows it to full size, which adds the same
    amount. Final tasks need nothing. When video and audio download separately, the
    downloaded bytes cover only the current part, so the result can run high, never low.
    The temporary second copy that merging or an HLS remux writes is not counted.
    """
    if task.get("status") not in LIVE_STATUSES:
        return 0
    size = task.get("estimated_bytes") or task.get("total_bytes") or 0
    if size <= 0:
        return None
    return max(0, int(size) - int(task.get("downloaded_bytes") or 0))


def apply_worker_status(task: "DownloadTask", status: WorkerStatus, error_message: str | None = None) -> bool:
    """Apply a status reported by the task's download worker, unless user requests outrank it.

    The manager owns task status and calls this under its lock; a worker never writes
    ``task.status`` itself. The rules:
      - a final status (completed, failed, cancelled) is never replaced;
      - once cancellation is requested, only "cancelled" is accepted;
      - while a pause is requested, progress reports keep "pausing" or "resuming".

    Returns False when cancellation or a final status overruled the report, so the worker
    must stop and report "cancelled" instead; True otherwise.
    """
    if status not in WORKER_STATUSES:
        raise ValueError(f"Workers cannot report status {status!r}")
    if status == "cancelled":
        if task.status in {"completed", "failed"}:
            return False
        task.status = "cancelled"
        task.completed_at = task.completed_at or time.time()
        return True
    if task.status in FINAL_STATUSES or task.cancel_requested:
        return False

    if status in {"downloading", "processing"}:
        if not task.pause_requested:
            task.status = status
    elif status == "pausing":
        # A resume requested while the worker unwinds keeps "resuming"; the manager re-queues it.
        if task.status != "resuming":
            task.status = "pausing"
    else:
        task.status = status
        task.completed_at = time.time()
        task.clear_pause_requests()
        if status == "failed":
            task.error_message = error_message
    return True


class DownloadTask:
    """Encapsulates the lifecycle, metadata, and progress state of a single download."""

    def __init__(
        self,
        task_id: str,
        url: str,
        title: str | None = None,
        quality: str = "best",
        fmt: str = "mp4",
        headers: dict[str, str] | None = None,
        provider_name: str | None = None,
        page_url: str | None = None,
    ):
        self.id = task_id
        self.url = url
        # The webpage the stream was found on; display only, never sent with requests.
        self.page_url = page_url
        self.title = title or "Fetching info..."
        # The title the task was added with, before a counter or the extracted title changed
        # it. Kept so that adding the same download again is recognized as a duplicate.
        self.requested_title = title
        self.quality = quality
        self.format = fmt
        self.headers = headers or {}

        # Resolve provider
        match = match_provider(url, get_header(self.headers, "Referer"))
        self.provider_id = match.id
        self.provider_name = provider_name or match.name
        self.provider_limit = match.limit
        # The name of the matched provider, which a name given with the request can differ from.
        self._matched_provider_name = match.name

        self.status: TaskStatus = "queued"
        self.progress = 0.0  # 0.0 to 100.0
        self.speed = "0 B/s"
        self.speed_raw = 0
        self.downloaded_bytes = 0
        self.total_bytes: int | float = 0
        self.eta = "--:--"
        # True while a host's 429 cooldown holds the download: eta then counts down to the
        # next request, not to the end of the download. Cleared by any real progress reading.
        self.rate_limited = False
        # Fragment requests the running download has in flight, as measured from yt-dlp's
        # progress calls; None when it downloads no fragments (see ProgressTracker).
        self.active_fragments: int | None = None
        # True while yt-dlp post-processes downloaded streams (merge, HLS remux, audio
        # extraction) and sends the provider no requests; the dispatcher then stops
        # counting the task against its provider's limit, and the task can no longer be
        # paused. Set by the worker, cleared whenever it downloads again or starts a new run.
        self.post_processing = False
        # True while that includes decoding the download to find damaged data, which can take
        # minutes (see server/patches/decode.py). Display only.
        self.verifying = False
        # Percentage of the download decoded so far (0.0 to 100.0); None while unknown.
        self.verify_progress: float | None = None
        # What ffmpeg does with the downloaded data right now; None between its steps and for
        # those without a name of their own. Display only.
        self.processing_step: ProcessingStep | None = None
        # Percentage of that step done so far (0.0 to 100.0); None while unknown.
        self.processing_progress: float | None = None
        # HLS, DASH or a direct file: guessed from the URL, then taken from the format(s)
        # yt-dlp selects (see server/streams.py). None while unknown. Display only.
        self.stream_type: StreamType | None = stream_type_from_url(url)
        self.error_message: str | None = None
        # Why a download that completed may still lack part of the video or be damaged (see
        # server/patches/playable.py and server/patches/decode.py).
        self.warning: str | None = None
        self.filepath: str | None = None
        self.filename: str | None = None
        # Size of the finished file on disk; set once the download completes.
        self.file_size: int | None = None
        # Bytes the download is expected to transfer, and how that was found (see
        # offer_estimate). Display only: the disk-space check never trusts a hint.
        # The lock keeps the pair consistent between the threads that offer estimates.
        self._estimate_lock = threading.Lock()
        self.estimated_bytes: int | None = None
        self.estimate_kind: EstimateKind | None = None
        # Total length the browser saw for this task's URL, sent by the extension.
        self.size_hint: int | None = None
        # True once a size lookup has finished, whether or not it found a size.
        self.size_checked = False
        self.thumbnail: str | None = None

        remember_task(self, url, title, self.provider_name)

        self.created_at = time.time()
        self.started_at: float | None = None
        self.completed_at: float | None = None
        self.cancel_requested = False
        self.pause_requested = False
        self.resume_requested = False
        self.output_template: str | None = None
        self.tracked_files: set[str] = set()
        # Separate video and audio streams already downloaded, for later runs to check
        # (see server/patches/stream_guard.py).
        self.finished_streams: dict[str, Any] = {}

    def rematch_provider(self, settings: Mapping[str, Any]) -> None:
        """Match the task against changed provider settings.

        A name given with the request stays until the task matches another provider, or its
        provider is renamed.
        """
        match = match_provider(self.url, get_header(self.headers, "Referer"), settings)
        if (match.id, match.name) != (self.provider_id, self._matched_provider_name):
            self.provider_name = self._matched_provider_name = match.name
            remember_provider(self, match.name)
        self.provider_id = match.id
        self.provider_limit = match.limit

    def offer_estimate(self, size: int | float | None, kind: EstimateKind) -> bool:
        """Adopt a size estimate unless the current one ranks better; True if it was adopted.

        Every source goes through here (the extension hint, the queue-time lookup and the
        worker), so a rough estimate never replaces a better one, and of two of the same
        rank the later wins. Safe to call from any thread.
        """
        if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
            return False
        with self._estimate_lock:
            if not replaces_estimate(self.estimate_kind, kind):
                return False
            self.estimated_bytes = int(size)
            self.estimate_kind = kind
            return True

    def reset_transfer_stats(self) -> None:
        """Clear the live speed and ETA readings once no worker is transferring data."""
        self.speed = "0 B/s"
        self.speed_raw = 0
        self.eta = "--:--"
        self.rate_limited = False
        self.active_fragments = None

    def reset_for_run(self) -> None:
        """Clear what an earlier yt-dlp run left: one repeated after a failure extracts and downloads again."""
        self.reset_transfer_stats()
        self.post_processing = False
        self.verifying = False
        self.verify_progress = None
        self.processing_step = None
        self.processing_progress = None
        self.warning = None

    def clear_pause_requests(self) -> None:
        """Drop a pending pause and resume once the task is re-queued, started or finished."""
        self.pause_requested = False
        self.resume_requested = False

    def reset_for_retry(self) -> None:
        """Clear the outcome of a failed attempt so the task can run again.

        The output name, tracked files and byte counts stay, so the retry writes to the
        same file and can continue from the partial download. Status is the caller's.
        """
        self.clear_pause_requests()
        self.cancel_requested = False
        self.error_message = None
        self.warning = None
        self.progress = 0.0
        self.reset_transfer_stats()
        self.started_at = None
        self.completed_at = None
        self.file_size = None

    def track(self, path: str) -> None:
        """Remember a file the download wrote, so cleanup can find it."""
        self.tracked_files.add(str(Path(path).absolute()))

    def set_output(self, path: str) -> None:
        """Record the file the task's download produces."""
        self.filepath = str(Path(path).absolute())
        self.filename = Path(path).name
        remember_file(self, path)

    def record_file_size(self) -> bool:
        """Store the size of the finished output file; False when there is no such file.

        A file whose size cannot be read for another reason counts as there, with no size.
        """
        self.file_size = None
        if not self.filepath:
            return False
        try:
            self.file_size = Path(self.filepath).stat().st_size
        except FileNotFoundError:
            return False
        except OSError as err:
            logger.debug("Could not read size of %s: %s", self.filepath, err)
        return True

    def to_dict(self) -> dict[str, Any]:
        with self._estimate_lock:
            estimated_bytes, estimate_kind = self.estimated_bytes, self.estimate_kind
        return {
            "id": self.id,
            "url": self.url,
            "page_url": self.page_url,
            "title": self.title,
            "quality": self.quality,
            "format": self.format,
            "provider": self.provider_name,
            "provider_id": self.provider_id,
            "provider_limit": self.provider_limit,
            "status": self.status,
            "progress": self.progress,
            "speed": self.speed,
            "speed_raw": self.speed_raw,
            "downloaded_bytes": self.downloaded_bytes,
            "downloaded_str": format_bytes(self.downloaded_bytes),
            "total_bytes": self.total_bytes,
            "total_str": format_bytes(self.total_bytes) if self.total_bytes > 0 else "Unknown",
            "eta": self.eta,
            "rate_limited": self.rate_limited,
            "active_fragments": self.active_fragments,
            "post_processing": self.post_processing,
            "verifying": self.verifying,
            "verify_progress": self.verify_progress,
            "processing_step": self.processing_step,
            "processing_progress": self.processing_progress,
            "stream_type": self.stream_type,
            "error_message": self.error_message,
            "warning": self.warning,
            "filename": self.filename,
            "filepath": self.filepath,
            "file_size": self.file_size,
            "file_size_str": format_bytes(self.file_size) if self.file_size else None,
            "estimated_bytes": estimated_bytes,
            "estimated_str": format_bytes(estimated_bytes) if estimated_bytes else None,
            "estimate_kind": estimate_kind,
            "size_checked": self.size_checked,
            "thumbnail": self.thumbnail,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


# Applies a status the worker reports (see apply_worker_status); False means it was cancelled.
StatusReporter = Callable[[DownloadTask, WorkerStatus, str | None], bool]


class DownloadPausedError(Exception):
    """Stop the worker while preserving partial files for a later attempt."""


class DownloadCancelledError(Exception):
    """Raised when a download task is cancelled by user."""


def raise_if_cancelled(task: DownloadTask) -> None:
    """Raise once the user has asked to cancel the task."""
    if task.cancel_requested:
        raise DownloadCancelledError("Download cancelled by user.")


def raise_if_interrupted(task: DownloadTask) -> None:
    """Raise once the user has asked to cancel or pause the task.

    Only for points a later run can continue from: before and while a stream downloads. Once
    a stream is complete, use raise_if_cancelled. Stopping there would save nothing (ffmpeg
    runs to its end anyway), and yt-dlp cannot continue post-processing: it skips the HLS
    remux, leaves merged streams behind, or downloads again a file already delivered.
    """
    raise_if_cancelled(task)
    if task.pause_requested:
        raise DownloadPausedError("Download paused by user.")
