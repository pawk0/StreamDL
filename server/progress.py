"""Turns yt-dlp's progress and post-processor hook calls into the progress a task shows."""

import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from yt_dlp.utils import replace_extension

from server.config import AUDIO_CODEC
from server.patches.decode import DecodeCheckPP
from server.remux import MKV, MKV_REMUXER
from server.task import (
    DownloadCancelledError,
    DownloadTask,
    ProcessingStep,
    StatusReporter,
    raise_if_cancelled,
    raise_if_interrupted,
)
from server.utils import format_bytes, format_eta

logger = logging.getLogger("video_dl.progress")

# How recently a fragment worker must have reported to count as downloading a fragment.
# yt-dlp reports each block read; blocks are sized for about a second of transfer.
ACTIVE_FRAGMENT_WINDOW_SECONDS = 3.0

# yt-dlp's names for the post-processors the dashboard has a text for.
PROCESSING_STEPS: dict[str, ProcessingStep] = {
    "Merger": "merging", "ExtractAudio": "converting", MKV_REMUXER: "remuxing",
}


class ProgressTracker:
    """Applies yt-dlp's progress and post-processor hook calls to a task.

    on_progress and on_postprocess are the hooks handed to yt-dlp. With
    concurrent_fragment_downloads > 1, yt-dlp calls on_progress from every fragment worker
    at once, so the tracker changes its own state and the task's only under one lock.

    yt-dlp does not report how many fragments are in flight, only the configured thread
    cap, and it uses fewer threads than that cap (one per stream when it splits the cap
    between simultaneous streams, none once the fragments run out, one for ffmpeg or a
    progressive file). Each fragment worker calls the hook from its own thread, so the
    tracker counts the threads that reported within ACTIVE_FRAGMENT_WINDOW_SECONDS.

    saved_new_data tells whether a failed run made progress worth another run.
    """

    def __init__(
        self,
        task: DownloadTask,
        report_status: StatusReporter,
        check_disk: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._task = task
        self._report_status = report_status
        self._check_disk = check_disk
        self._lock = threading.Lock()
        # Highest byte count and percentage seen per stream file. Separate video/audio downloads
        # each report their own counters, so progress is only comparable within the same file.
        self._high_water: dict[str, int] = {}
        self._progress: dict[str, float] = {}
        # Whether an unfragmented stream passed its previous byte count since the last saved_new_data call.
        self._new_bytes = False
        # Fragmented stream files by .part path: the finished file's path and the most
        # data seen saved in either.
        self._fragmented: dict[str, tuple[str | None, int]] = {}
        self._clock = clock
        # Last progress call per fragment worker thread, by thread ident.
        self._fragment_workers: dict[int, float] = {}

    def saved_new_data(self) -> bool:
        """Whether a stream file holds more data than at the previous call, or than when first seen.

        An unfragmented download writes each byte it reports. yt-dlp's counter for a fragmented
        one also counts fragments still in flight, fragments finished behind a stalled one and
        partial attempts at a fragment, so only fragments appended to the file count there.
        """
        with self._lock:
            grew = self._new_bytes
            self._new_bytes = False
            for part, (final, most) in self._fragmented.items():
                size = _saved_size(part, final)
                if size > most:
                    self._fragmented[part] = (final, size)
                    grew = True
            return grew

    def on_progress(self, d: Mapping[str, Any]) -> None:
        # Snapshot first: other fragment threads keep mutating yt-dlp's shared dict.
        d = dict(d)
        task = self._task
        hook_status = d.get("status")
        fn = d.get("filename")
        tmpfn = d.get("tmpfilename")
        with self._lock:
            if fn:
                task.track(fn)
                if not task.filename:
                    task.set_output(fn)
            if tmpfn:
                task.track(tmpfn)

            if hook_status == "downloading":
                raise_if_interrupted(task)
                if self._check_disk is not None:
                    self._check_disk()
                self._apply_progress(d, tmpfn or fn, fn)
            elif hook_status == "finished":
                # A pause waits: this may be the last stream. If another one follows, its
                # first request or progress call pauses the task.
                raise_if_cancelled(task)
                self._fragment_workers.clear()
                task.active_fragments = None
                self._report_status(task, "processing", None)
                task.progress = 100.0
                task.speed = "Finalizing..."
                task.speed_raw = 0
                task.eta = "00:00"
                task.rate_limited = False
                if fn:
                    task.set_output(fn)

    def on_postprocess(self, d: Mapping[str, Any]) -> None:
        # yt-dlp passes the file a post-processor works on in info_dict. Its "finished" call
        # reuses the info from before the run, so the final path comes from extract_info.
        info = d.get("info_dict") or {}
        fn = info.get("filepath")
        task = self._task
        with self._lock:
            task.verifying = d.get("status") == "started" and d.get("postprocessor") == DecodeCheckPP.pp_key()
            task.verify_progress = None
            task.processing_step = (
                PROCESSING_STEPS.get(str(d.get("postprocessor"))) if d.get("status") == "started" else None
            )
            task.processing_progress = None
            if isinstance(fn, str):
                task.track(fn)
                converted_ext = {"ExtractAudio": AUDIO_CODEC, MKV_REMUXER: MKV}.get(str(d.get("postprocessor")))
                if d.get("status") == "started" and converted_ext:
                    # ffmpeg writes the converted file in place and leaves it half-written if it
                    # fails, so track it before it exists for cleanup to find.
                    task.track(replace_extension(fn, converted_ext, info.get("ext")))

            # Too late to pause: the download is complete, so the task finishes instead.
            raise_if_cancelled(task)
            # Post-processors run once every stream is downloaded. The progress hook's
            # "finished" call cannot tell this: it comes once per stream, so a separate
            # audio stream may still follow it.
            if d.get("status") == "started" and not task.post_processing:
                task.post_processing = True
                # Already "processing"; the report lets the manager hand the provider slot on.
                if not self._report_status(task, "processing", None):
                    raise DownloadCancelledError("Download cancelled by user.")

    def _apply_progress(self, d: Mapping[str, Any], stream_key: str | None, final: str | None) -> None:
        """Copy one "downloading" call onto the task. The caller holds the lock."""
        task = self._task
        # A playlist's next entry, for one, downloads again after post-processing.
        task.post_processing = False
        self._report_status(task, "downloading", None)
        downloaded = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        speed = d.get("speed") or 0
        eta = d.get("eta")

        # Handle HLS fragments progress if byte count isn't available
        frag_index = d.get("fragment_index")
        frag_count = d.get("fragment_count")

        progress: float | None = None
        if total > 0:
            progress = round((downloaded / total) * 100, 1)
            task.total_bytes = total
        elif frag_count and frag_count > 0:
            progress = round(((frag_index or 0) / frag_count) * 100, 1)
        elif "_percent_str" in d:
            try:
                progress = float(re.sub(r'[^\d.]', '', d["_percent_str"]))
            except (ValueError, TypeError) as e:
                logger.debug("Failed to parse percent string %s: %s", d.get("_percent_str"), e)

        if stream_key:
            fragmented = frag_index is not None or frag_count is not None
            if fragmented and stream_key not in self._fragmented:
                # Nothing is appended before a run's first call, so this is the run's starting point.
                self._fragmented[stream_key] = (final, _saved_size(stream_key, final))
            if downloaded > self._high_water.get(stream_key, 0):
                self._high_water[stream_key] = downloaded
                if not fragmented:
                    self._new_bytes = True
            downloaded = self._high_water.get(stream_key, downloaded)
            # yt-dlp re-estimates fragmented totals as fragments land (faster with parallel
            # fragments), so a raw ratio can dip; the bar only moves forward within a file.
            if progress is not None:
                progress = max(progress, self._progress.get(stream_key, 0.0))
                self._progress[stream_key] = progress

        if progress is not None:
            task.progress = min(progress, 100.0)
        task.downloaded_bytes = downloaded
        task.speed_raw = speed
        task.speed = f"{format_bytes(speed)}/s" if speed else "Calculating..."
        task.eta = format_eta(eta)
        # yt-dlp's reading replaces the cooldown countdown; a held request shows it again.
        task.rate_limited = False
        task.active_fragments = self._count_fragment_workers(frag_index, frag_count)

    def _count_fragment_workers(self, frag_index: object, frag_count: object) -> int | None:
        """Fragment worker threads that reported lately; None for a download without fragments.

        The caller holds the lock.
        """
        if frag_index is None and frag_count is None:
            return None
        now = self._clock()
        self._fragment_workers[threading.get_ident()] = now
        cutoff = now - ACTIVE_FRAGMENT_WINDOW_SECONDS
        self._fragment_workers = {k: t for k, t in self._fragment_workers.items() if t >= cutoff}
        return len(self._fragment_workers)


def _saved_size(part: str, final: str | None) -> int:
    """Bytes saved for a stream: its partial file, or once that is renamed, its finished file."""
    for path in (part, final):
        if path:
            try:
                return Path(path).stat().st_size
            except OSError:
                continue
    return 0
