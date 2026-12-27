"""yt-dlp patches that measure how long a finished download really plays (applied by server/patches/__init__.py).

A media file states its length in a header that stays as it was when the media after it is cut
off or damaged, and ffmpeg merges and converts such a file and reports success. So the packets
themselves are read, with ffprobe; without ffprobe no length is checked.

1. Before anything is merged or converted, each downloaded file is measured. A single file that
   ends before its own header says is damaged on the site: the download fails, and the copy is
   deleted so a retry starts over. For HLS and DASH the header proves nothing, as it may
   describe a longer video the stream is a part of; their fragments were checked one by one.

2. What may be the site's intention is a warning, not a failure: a file shorter than the site
   says, a jump in the timestamps, picture and sound of different lengths.

3. After ffmpeg has written a file, that file must hold what its source did, or the step fails.
   This happens before yt-dlp deletes the source.

The files are still in the staging folder at every step: yt-dlp moves the result last.
"""

import logging
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, Literal, cast, override

import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor, FFmpegPostProcessorError
from yt_dlp.utils import Popen, float_or_none

from server.patches.stream_guard import reject_text_file
from server.utils import format_eta

logger = logging.getLogger("video_dl.playable")

# YoutubeDL param: called with a message for the user when a finished download looks too short.
LENGTH_WARNING_PARAM = "video_dl_on_length_warning"

# Attribute of a YoutubeDL that keeps its measurements, so no file is read twice.
_MEASURED_ATTR = "_video_dl_measured"

# Differences up to this many seconds, or this share of the length, are normal: headers and
# sites round, and the last packets of video and audio rarely end together.
_TOLERANCE_SECONDS = 2.0
_TOLERANCE_SHARE = 0.02
# Two streams of a video, and a copy that starts at the first keyframe, can differ by more.
_LOOSE_TOLERANCE_SECONDS = 5.0

# A step between two packets that is longer than this counts as a gap when picture and sound
# both have one. A picture alone may also be a still image, up to the second limit.
_GAP_SECONDS = 2.0
_STILL_IMAGE_SECONDS = 10.0
# A video with fewer frames than this, or than one a second, shows still images.
_STILL_IMAGE_FRAMES = 10

_PROBED_ENTRIES = (
    "packet=stream_index,pts_time,dts_time,duration_time,flags"
    ":stream=index,codec_type,duration:stream_disposition=attached_pic:format=format_name,duration"
)

Kind = Literal["video", "audio"]


@dataclass
class StreamLength:
    """What the packets of one stream add up to."""

    kind: str = ""
    # The length the container's index gives the stream, if any.
    stated: float | None = None
    packets: int = 0
    # Seconds of media without the gaps, and seconds the timestamps jump over.
    played: float = 0.0
    skipped: float = 0.0
    # When the first packet is shown, and when the last one ends.
    first: float = 0.0
    end: float = 0.0

    @property
    def is_still(self) -> bool:
        """Whether this is a video of still images, whose few frames do not tell how long it is shown."""
        return self.kind == "video" and self.packets < max(_STILL_IMAGE_FRAMES, self.end - self.first)


class _Counter:
    """Adds up one stream's packets. ffprobe tells only afterwards whether it is audio or video."""

    def __init__(self) -> None:
        self.packets = 0
        self.played = 0.0
        # Seconds in long steps, which are part of a video that shows still images.
        self.still = 0.0
        self.skipped = 0.0
        self.first = 0.0
        self.end = 0.0
        self._time = 0.0
        self._duration = 0.0

    def add(self, time: float, shown: float, duration: float) -> None:
        """Count a packet: its decoding time, which normally only grows, and when it is shown."""
        if self.packets:
            step, length = time - self._time, self._duration
            # Rounded timestamps make a step slightly longer or shorter than the packet. They
            # restart or jump where a stream was joined from several recordings.
            usual = 0 < step <= 1.5 * length + 0.1
            self.played += step if usual else length
            if not usual and length < step <= _STILL_IMAGE_SECONDS:
                self.still += step - length
            if step - length > _GAP_SECONDS:
                self.skipped += step - length
        self._time, self._duration = time, duration
        self.first = min(self.first, shown) if self.packets else shown
        self.end = max(self.end, shown + duration)
        self.packets += 1

    def total(self, kind: str, stated: float | None) -> StreamLength:
        played = self.played + self._duration + (0.0 if kind == "audio" else self.still)
        return StreamLength(kind, stated, self.packets, played, self.skipped, self.first, self.end)


@dataclass
class MediaLength:
    """The measured streams of a file, and the length its header states."""

    container: str = ""
    stated: float | None = None
    # Video and audio; the rest (subtitles, cover images) counts only towards the end.
    streams: list[StreamLength] = field(default_factory=list)
    end: float = 0.0

    def of_kind(self, kind: Kind) -> list[StreamLength]:
        return [stream for stream in self.streams if stream.kind == kind]

    @property
    def played(self) -> float:
        """Seconds of the longest stream."""
        return max((stream.played for stream in self.streams), default=0.0)

    def shown(self, streams: Sequence[StreamLength]) -> float:
        """Seconds from the start to the end of these streams, on the timestamps ffmpeg gives them.

        ffmpeg closes the jumps in an MPEG-TS file, which may be joined from several recordings,
        and keeps them in any other.
        """
        if not streams:
            return 0.0
        if self.container == "mpegts":
            return max(stream.played for stream in streams)
        return max(stream.end for stream in streams) - min(stream.first for stream in streams)

    @property
    def skipped(self) -> float:
        """Seconds missing from both the picture and the sound."""
        if not self.of_kind("video") or not self.of_kind("audio"):
            # A lone video stream can be a slide show.
            return 0.0
        return min(stream.skipped for stream in self.streams)

    def cut_short(self) -> tuple[float, float] | None:
        """Where the media ends and where the file says it does, if that is clearly later."""
        ends: list[tuple[float, float]] = []
        if self.container.startswith("mov"):
            ends = [(s.end - s.first, s.stated) for s in self.streams if s.stated is not None]
        elif self.container.startswith(("matroska", "flv")) and self.stated is not None:
            ends = [(self.end, self.stated)]
        # Other containers state no length: what ffprobe reports for them is an estimate.
        return next((pair for pair in ends if _is_shorter(*pair)), None)


def _is_shorter(length: float, expected: float, tolerance: float = _TOLERANCE_SECONDS) -> bool:
    return length < expected - max(tolerance, expected * _TOLERANCE_SHARE)


def _fields(line: str) -> dict[str, str]:
    """The values in one line of ffprobe's compact output."""
    values: dict[str, str] = {}
    for part in line.split("|")[1:]:
        key, found, value = part.partition("=")
        if found:
            values.setdefault(key, value)
    return values


def parse_packets(lines: Iterable[str]) -> MediaLength:
    """Add up what ffprobe lists: the packets first, then the streams, then the file."""
    media = MediaLength()
    counters: defaultdict[str, _Counter] = defaultdict(_Counter)
    for line in lines:
        section = line.partition("|")[0].strip()
        if section not in ("packet", "stream", "format"):
            continue
        values = _fields(line.strip())
        if section == "packet":
            shown = float_or_none(values.get("pts_time"))
            time = float_or_none(values.get("dts_time"))
            time = shown if time is None else time
            # "D" marks packets an edit list hides; they are never shown.
            if time is not None and "D" not in values.get("flags", ""):
                duration = max(float_or_none(values.get("duration_time")) or 0.0, 0.0)
                counters[values.get("stream_index", "")].add(time, time if shown is None else shown, duration)
        elif section == "stream":
            counter = counters[values.get("index", "")]
            stream = counter.total(values.get("codec_type", ""), float_or_none(values.get("duration")))
            media.end = max(media.end, stream.end)
            is_cover = values.get("disposition:attached_pic") == "1"
            if stream.kind in ("video", "audio") and not is_cover:
                media.streams.append(stream)
        else:
            media.container = values.get("format_name", "")
            media.stated = float_or_none(values.get("duration"))
    return media


def measure(processor: Any, path: Path) -> MediaLength | None:
    """Read all packets of a file; None if ffprobe is missing or finds no media in it."""
    if not processor.probe_available or not path.is_file():
        return None
    stat = path.stat()
    key = str(path), stat.st_size, stat.st_mtime_ns
    downloader = processor._downloader
    known: dict[Any, MediaLength | None] = getattr(downloader, _MEASURED_ATTR, None) or {}
    if key not in known:
        command = [
            processor.probe_executable, "-v", "quiet", "-of", "compact", "-show_entries", _PROBED_ENTRIES,
            processor._ffmpeg_filename_argument(str(path)),
        ]
        try:
            with Popen(
                command, text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ) as process:
                media = parse_packets(process.stdout or ())
        except OSError as err:
            logger.debug("Could not run ffprobe: %s", err)
            return None
        known[key] = media if any(stream.packets for stream in media.streams) else None
        if downloader is not None:
            setattr(downloader, _MEASURED_ATTR, known)
    return known[key]


def downloaded_files(info: Mapping[str, Any]) -> list[tuple[Path, Mapping[str, Any]]]:
    """The files yt-dlp downloaded and the format of each, before any post-processor ran."""
    formats = (info.get("requested_formats") or ()) if info.get("__files_to_merge") else ()
    files = [(Path(f["filepath"]), f) for f in formats if f.get("filepath")]
    return files or [(Path(info["filepath"]), info)]


class DownloadCheckPP(FFmpegPostProcessor):
    """Checks the downloaded files, for text and for their length, before yt-dlp changes them.

    As a post-processor, it runs once the task has handed its provider slot on.
    """

    # information is Any: yt-dlp's info dict type does not list the keys post-processors use.
    @override
    def run(self, information: Any) -> Any:
        info = information
        # Nothing for yt-dlp to delete.
        unchanged: tuple[list[str], Any] = ([], info)
        files = downloaded_files(info)
        for path, _ in files:
            reject_text_file(cast(Any, self)._downloader, path)
        measured: list[MediaLength] = []
        for path, source in files:
            media = measure(self, path)
            if media is None:
                continue
            measured.append(media)
            if source.get("protocol") in ("http", "https"):
                self._check_file(path, media)
        if measured:
            self._compare(measured, info)
        return unchanged

    def _check_file(self, path: Path, media: MediaLength) -> None:
        cut = media.cut_short()
        if cut is not None:
            # A retry would otherwise take the copy as already downloaded.
            path.unlink()
            cast(Any, self)._downloader.report_error(
                f"The video file on the site is incomplete: it says it is {format_eta(cut[1])} long, but its data "
                f"ends after {format_eta(cut[0])}. The site may still be processing it; retry the download later"
            )
        elif media.skipped:
            self._warn(f"About {format_eta(media.skipped)} is missing from the middle of this video.")

    def _compare(self, measured: Sequence[MediaLength], info: Mapping[str, Any]) -> None:
        """Warn about streams of different lengths, and a video shorter than the site says."""
        played = max(media.played for media in measured)
        expected = float_or_none(info.get("duration"))
        if expected and not info.get("is_live") and _is_shorter(played, expected):
            self._warn(
                f"This video is only {format_eta(played)} long, but the site says {format_eta(expected)}. "
                "It may be a preview or incomplete."
            )
        lengths: dict[str, float] = {}
        for stream in (stream for media in measured for stream in media.streams):
            if not stream.is_still:
                lengths[stream.kind] = max(lengths.get(stream.kind, 0.0), stream.played)
        if len(lengths) == 2:
            short, long = sorted(lengths, key=lengths.__getitem__)
            if _is_shorter(lengths[short], lengths[long], _LOOSE_TOLERANCE_SECONDS):
                names = {"video": "picture", "audio": "sound"}
                self._warn(
                    f"The {names[short]} of this video ends early: it is {format_eta(lengths[short])} long, "
                    f"and the {names[long]} {format_eta(lengths[long])}."
                )

    def _warn(self, message: str) -> None:
        logger.warning("%s", message)
        notify = self.get_param(LENGTH_WARNING_PARAM)
        if callable(notify):
            cast(Callable[[str], None], notify)(message)


def _lost_seconds(sources: Sequence[MediaLength], result: MediaLength, *, copied: bool) -> tuple[float, float] | None:
    """The length of a stream ffmpeg wrote and that of its source, if clearly shorter."""
    for kind in ("video", "audio"):
        # Of several candidates ffmpeg may have picked any, so the shortest one counts.
        source = min((s for media in sources for s in media.of_kind(kind)), key=lambda s: s.played, default=None)
        written = max(result.of_kind(kind), key=lambda s: s.played, default=None)
        if source is None or written is None:
            continue
        length = written.played
        if copied and source.packets:
            # A copy has the same packets, but corrected timestamps can add up to less.
            length = max(length, source.played * written.packets / source.packets)
        if _is_shorter(length, source.played, _LOOSE_TOLERANCE_SECONDS):
            return length, source.played
    return None


def _patch_post_process() -> None:
    """Check the downloaded files before the first post-processor runs."""
    ydl_type = cast(Any, yt_dlp.YoutubeDL)
    original = ydl_type.post_process

    @wraps(original)
    def post_process(self: Any, filename: str, info: Any, files_to_move: Any = None) -> Any:
        info["__postprocessors"] = [DownloadCheckPP(self), *(info.get("__postprocessors") or ())]
        return original(self, filename, info, files_to_move)

    ydl_type.post_process = post_process


def _patch_ffmpeg_output() -> None:
    """Compare what ffmpeg wrote with what it read, as its exit code does not show lost media."""
    processor_type = cast(Any, FFmpegPostProcessor)
    original = processor_type.real_run_ffmpeg

    @wraps(original)
    def real_run_ffmpeg(self: Any, input_path_opts: Any, output_path_opts: Any, **kwargs: Any) -> Any:
        # Lists: yt-dlp accepts any iterable, and these are read twice.
        inputs, outputs = list(input_path_opts), list(output_path_opts)
        messages = original(self, inputs, outputs, **kwargs)
        sources = [media for path, _ in inputs if path and (media := measure(self, Path(path))) is not None]
        if len(outputs) != 1 or not outputs[0][0] or not sources:
            return messages
        target = Path(outputs[0][0])
        result = measure(self, target)
        extracts_audio = isinstance(self, FFmpegExtractAudioPP)
        lost = _lost_seconds(sources, result, copied=not extracts_audio) if result is not None else None
        if lost is None:
            return messages
        target.unlink()
        if extracts_audio:
            # ffmpeg skips audio it cannot decode, so the source is damaged: a retry must not reuse it.
            for path, _ in inputs:
                Path(path).unlink(missing_ok=True)
        raise FFmpegPostProcessorError(
            f"the result is only {format_eta(lost[0])} long, but its source is {format_eta(lost[1])}. "
            "The downloaded data may be damaged; retry the download"
        )

    processor_type.real_run_ffmpeg = real_run_ffmpeg


def apply_length_checks() -> None:
    """Install the checks. Call once."""
    _patch_post_process()
    _patch_ffmpeg_output()
