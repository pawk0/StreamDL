"""yt-dlp patch that tells how far ffmpeg is while it merges, converts or remuxes a download.

yt-dlp waits for ffmpeg without following it, but an MP3 conversion of a long recording takes
minutes. So ffmpeg is asked to print its position, which is compared with the length of its
source. The length check (server/patches/playable.py) has measured that already.
"""

import threading
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any, cast, override

from yt_dlp.postprocessor import ffmpeg
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor
from yt_dlp.utils import Popen

from server.patches.decode import DecodePosition
from server.patches.playable import measure

# YoutubeDL param: called with the percentage of the running ffmpeg step that is done; not at
# all while that is unknown. The calls come from another thread, and end before the step does.
FFMPEG_PROGRESS_PARAM = "video_dl_on_ffmpeg_progress"

ReportSeconds = Callable[[float], None]


class _Watch(threading.local):
    """What to call with the position of the ffmpeg process the current thread is about to start."""

    report: ReportSeconds | None = None


_watch = _Watch()


def _follow(stream: Any, report: ReportSeconds) -> None:
    """Report each new position ffmpeg prints, until it closes the stream."""
    position = DecodePosition()
    for line in stream:
        before = position.seconds
        position.read([line])
        if position.seconds is not None and position.seconds != before:
            report(position.seconds)


def _source_seconds(processor: Any, paths: list[str]) -> float:
    """Seconds of media ffmpeg writes from these files; 0 if unknown, as without ffprobe."""
    lengths = [0.0]
    for path in paths:
        media = measure(processor, Path(path))
        if media is not None:
            only_audio = isinstance(processor, FFmpegExtractAudioPP)
            lengths.append(media.shown(media.of_kind("audio") if only_audio else media.streams))
    return max(lengths)


def apply_ffmpeg_progress() -> None:
    """Install the patch. Call once."""
    processor_type = cast(Any, FFmpegPostProcessor)
    original = processor_type.real_run_ffmpeg

    class FollowedPopen(Popen[str]):
        """yt-dlp's Popen, which also follows the position of a watched ffmpeg process."""

        def __init__(self, args: Any, *remaining: Any, **kwargs: Any) -> None:
            self._follower: threading.Thread | None = None
            self._positions: Any = None
            report, _watch.report = _watch.report, None
            if report is None:
                super().__init__(args, *remaining, **kwargs)
                return
            super().__init__([args[0], "-progress", "pipe:1", *args[1:]], *remaining, **kwargs)
            # The follower reads this pipe, so communicate() must not: yt-dlp only needs stderr.
            self._positions, self.stdout = self.stdout, None
            self._follower = threading.Thread(target=_follow, args=(self._positions, report), daemon=True)
            self._follower.start()

        @override
        def communicate_or_kill(self, *args: Any, **kwargs: Any) -> Any:
            try:
                return super().communicate_or_kill(*args, **kwargs)
            finally:
                if self._follower is not None:
                    # It ends with ffmpeg, which closes the pipe.
                    self._follower.join(timeout=5)
                    if not self._follower.is_alive():
                        self._positions.close()

    @wraps(original)
    def real_run_ffmpeg(self: Any, input_path_opts: Any, output_path_opts: Any, **kwargs: Any) -> Any:
        # Lists: yt-dlp accepts any iterable, and these are read twice.
        inputs, outputs = list(input_path_opts), list(output_path_opts)
        notify = self.get_param(FFMPEG_PROGRESS_PARAM)
        # A result written to stdout would mix with the positions.
        if callable(notify) and all(path != "-" for path, _ in outputs):
            total = _source_seconds(self, [path for path, _ in inputs if path])
            if total > 0:
                show = cast(Callable[[float], None], notify)
                _watch.report = lambda seconds: show(round(min(seconds / total, 1.0) * 100, 1))
        try:
            return original(self, inputs, outputs, **kwargs)
        finally:
            _watch.report = None

    cast(Any, ffmpeg).Popen = FollowedPopen
    processor_type.real_run_ffmpeg = real_run_ffmpeg
