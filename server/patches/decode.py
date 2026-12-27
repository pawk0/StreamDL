"""yt-dlp patch for the optional full check: decode a finished download to find damaged data in it.

The other checks read a file's packets, not what is in them, so a file whose data was
overwritten (with zeros, for one) passes them. Only decoding shows that. It takes as long as
converting the file would, so it runs only when the user turned it on, and at a low CPU
priority: several checks can run at once, next to downloads and the user's other programs.

ffmpeg skips what it cannot decode and still exits with 0, so its messages tell the result.
Damage is a warning, not a failure: it is nearly always in the site's own copy, which a retry
would only download again, and most of the video usually plays.

The files are checked as downloaded, before they are merged or converted: an MP3 made from
damaged audio decodes without an error.
"""

import contextlib
import logging
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, cast, override

import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor
from yt_dlp.utils import Popen

from server.diagnostics import redact_message
from server.patches.playable import downloaded_files, measure

logger = logging.getLogger("video_dl.decode")

# YoutubeDL param: a DecodeCheck when finished downloads are to be decoded, else missing.
DECODE_CHECK_PARAM = "video_dl_decode_check"

DAMAGED_WARNING = (
    "This video contains damaged data: ffmpeg reported errors while decoding it, so the picture or sound "
    "may break up in places."
)
UNCHECKED_WARNING = "This video could not be checked for damaged data: {reason}."

# How often a running check looks whether the task was cancelled, and reports how far it is.
_POLL_SECONDS = 0.25

# How much "nicer" than the server ffmpeg runs, outside Windows; the default of the nice command.
_NICENESS = 10

# One of ffmpeg's messages of level error or worse, as "-loglevel level+..." prints it.
_ERROR = re.compile(r"(?P<source>(?:\[[^\]]*\]\s*)*)\[(?:error|fatal|panic)\]\s*(?P<text>.*)")
# What ffmpeg's output side reports is not about the file: it objects to the timestamps of a
# stream that was joined from several recordings, for one.
_OUTPUT_SOURCE = re.compile(r"\[(?:null|out#|[av]ost#)")
# What ffmpeg reports for a broken Opus packet, and nothing else. ffmpeg 8 also reports it at the
# end of every intact Opus stream in a WebM or MKV file (see DecodeCheckPP._opus_damaged).
_OPUS_PACKET = "Error parsing Opus packet header."
# What ffmpeg reports for H.264 timing information that comes before the parameters it refers to.
# Only players that simulate a buffer use it, and the picture decodes the same without it. If the
# parameters are really missing, ffmpeg reports each picture that needs them as well.
_BUFFERING_PERIOD = re.compile(r"non-existing SPS \d+ referenced in buffering period")
_NO_DECODER = re.compile(r"Decoder \(codec .*not found|no decoder found|hardware accelerated", re.IGNORECASE)


@dataclass(frozen=True)
class DecodeCheck:
    """How the check reaches the task it runs for."""

    # Called now and then; stops the check by raising.
    raise_if_cancelled: Callable[[], None]
    # Called with a message for the user.
    warn: Callable[[str], None]
    # Called with the percentage checked so far; not at all while that is unknown.
    report_progress: Callable[[float], None]


@dataclass
class DecodeErrors:
    """What ffmpeg reported while it decoded a file."""

    count: int = 0
    first: str = ""
    no_decoder: bool = False
    # Reports of _OPUS_PACKET, which are not in count.
    opus_packets: int = 0

    def read(self, lines: Iterable[str]) -> None:
        for line in lines:
            message = _ERROR.match(line)
            if message is None or _OUTPUT_SOURCE.match(message["source"]):
                continue
            text = message["text"].strip()
            if text == _OPUS_PACKET:
                self.opus_packets += 1
                continue
            if _BUFFERING_PERIOD.fullmatch(text):
                continue
            self.count += 1
            self.first = self.first or text
            self.no_decoder = self.no_decoder or _NO_DECODER.search(text) is not None


@dataclass
class DecodePosition:
    """How far into a file ffmpeg is."""

    # None until ffmpeg reports a time; versions before 4.1 never do.
    seconds: float | None = None

    def read(self, lines: Iterable[str]) -> None:
        """Follow the "key=value" lines that "-progress" prints."""
        for line in lines:
            key, _, value = line.strip().partition("=")
            # The value is "N/A" before the first frame, and can be negative there.
            if key == "out_time_us" and value.isdecimal():
                self.seconds = max(self.seconds or 0.0, int(value) / 1_000_000)


def _low_priority_flags() -> int:
    """Popen's creationflags that start ffmpeg at a low CPU priority; only Windows has them."""
    if sys.platform == "win32":
        # A package manager's launcher (see _stop) passes this priority on to the real ffmpeg.
        return subprocess.BELOW_NORMAL_PRIORITY_CLASS
    return 0


def _lower_priority(process: subprocess.Popen[str]) -> None:
    """Outside Windows, lower the CPU priority of ffmpeg, which has just started.

    Linux changes only the main thread; the decoding threads that it starts later inherit the
    priority. Popen's preexec_fn would be earlier still, but can deadlock in a threaded server.
    """
    if sys.platform != "win32":
        # The check works at any priority.
        with contextlib.suppress(OSError):
            os.setpriority(os.PRIO_PROCESS, process.pid, os.getpriority(os.PRIO_PROCESS, process.pid) + _NICENESS)


def _stop(process: subprocess.Popen[str]) -> None:
    """End ffmpeg at once."""
    if os.name == "nt":
        # Chocolatey and Scoop install a launcher that runs the real ffmpeg as its child. Killing
        # only the launcher would leave ffmpeg running, with the file and our pipe still open.
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(  # noqa: S603 - a system tool, given only a process ID
                [str(taskkill), "/F", "/T", "/PID", str(process.pid)], check=False, timeout=10,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    process.kill()


class DecodeCheckPP(FFmpegPostProcessor):
    """Decodes the downloaded files and warns about damaged data. Changes nothing."""

    def __init__(self, downloader: Any, check: DecodeCheck) -> None:
        super().__init__(downloader)
        self._check = check

    # information is Any: yt-dlp's info dict type does not list the keys post-processors use.
    @override
    def run(self, information: Any) -> Any:
        paths = [path for path, _ in downloaded_files(information)]
        problems = [
            problem for path, report in zip(paths, self._reporters(paths), strict=True)
            if (problem := self._problem(path, report))
        ]
        if problems:
            self._check.warn(DAMAGED_WARNING if DAMAGED_WARNING in problems else problems[0])
        # Nothing for yt-dlp to delete.
        unchanged: tuple[list[str], Any] = ([], information)
        return unchanged

    def _reporters(self, paths: list[Path]) -> list[Callable[[float], None] | None]:
        """For each file, what turns a position in it into the percentage of the whole check.

        Files count by their size: the sound takes far less time to decode than an equally long
        picture. All are None if the length of any file is unknown, as without ffprobe.
        """
        lengths = [self._length(path) for path in paths]
        if not all(lengths):
            return [None] * len(paths)
        sizes = [path.stat().st_size for path in paths]
        total = sum(sizes)

        def reporter(before: int, size: int, length: float) -> Callable[[float], None]:
            return lambda seconds: self._check.report_progress(
                round((before + size * min(seconds / length, 1.0)) / total * 100, 1)
            )

        return [
            reporter(sum(sizes[:index]), size, length)
            for index, (size, length) in enumerate(zip(sizes, lengths, strict=True))
        ]

    def _length(self, path: Path) -> float:
        """Seconds ffmpeg has to decode; 0 if unknown. The length check has already measured the file."""
        media = measure(self, path)
        if media is None:
            return 0.0
        return media.shown(media.of_kind("audio") if self._makes_audio_file() else media.streams)

    def _problem(self, path: Path, report: Callable[[float], None] | None) -> str | None:
        """What to tell the user about a file; None if all of it decodes."""
        if not self.available:
            logger.warning("ffmpeg not found; the download is not checked for damaged data")
            return UNCHECKED_WARNING.format(reason="ffmpeg was not found")
        try:
            exit_code, errors = self._decode(path, report)
            if errors.opus_packets and not errors.count and self._opus_damaged(path, errors.opus_packets):
                errors.count, errors.first = errors.opus_packets, _OPUS_PACKET
        except OSError as err:
            logger.warning("Could not run ffmpeg to check a download: %s", redact_message(str(err)))
            return UNCHECKED_WARNING.format(reason="ffmpeg could not be started")
        if errors.no_decoder:
            logger.warning("Could not check a download for damaged data: %s", redact_message(errors.first))
            return UNCHECKED_WARNING.format(reason="your ffmpeg cannot decode its format")
        if errors.count:
            logger.warning(
                "Damaged data in a download: %d ffmpeg error(s), the first: %s",
                errors.count, redact_message(errors.first),
            )
            return DAMAGED_WARNING
        if exit_code != 0:
            logger.warning("Could not check a download for damaged data: ffmpeg exited with %s", exit_code)
            return UNCHECKED_WARNING.format(reason="ffmpeg stopped before the end")
        return None

    def _decode(self, path: Path, report: Callable[[float], None] | None) -> tuple[int, DecodeErrors]:
        """Decode the picture and sound of a file; ffmpeg's exit code and the errors it reported."""
        streams = ["-map", "0:a?"] if self._makes_audio_file() else ["-map", "0:v?", "-map", "0:a?"]
        return self._run_ffmpeg(path, [], streams, report)

    def _opus_damaged(self, path: Path, reports: int) -> bool:
        """Whether some of the reports of broken Opus packets are about more than the end of the file.

        Copying only the last second, which takes no time, shows how many this ffmpeg makes there.
        """
        _, at_end = self._run_ffmpeg(path, ["-sseof", "-1"], ["-map", "0:a?", "-c", "copy"])
        return reports > at_end.opus_packets

    def _run_ffmpeg(
        self, path: Path, input_options: list[str], output_options: list[str],
        report: Callable[[float], None] | None = None,
    ) -> tuple[int, DecodeErrors]:
        """Read a file with ffmpeg and discard the result; its exit code and the errors it reported.

        report is called with the seconds read so far.
        """
        command = [
            cast(str, self.executable), "-nostdin", "-loglevel", "repeat+level+error", "-progress", "pipe:1", *input_options,
            "-i", cast(Any, self)._ffmpeg_filename_argument(str(path)), *output_options, "-f", "null", "-",
        ]
        errors, position = DecodeErrors(), DecodePosition()
        with Popen(
            command, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=_low_priority_flags(),
        ) as process:
            _lower_priority(process)
            readers = [
                threading.Thread(target=errors.read, args=(process.stderr or (),), daemon=True),
                threading.Thread(target=position.read, args=(process.stdout or (),), daemon=True),
            ]
            for reader in readers:
                reader.start()
            try:
                while True:
                    self._check.raise_if_cancelled()
                    if report is not None and position.seconds is not None:
                        report(position.seconds)
                    try:
                        exit_code = process.wait(timeout=_POLL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                _stop(process)
                raise
            finally:
                # They end with ffmpeg, which closes the pipes.
                for reader in readers:
                    reader.join()
        return exit_code, errors

    def _makes_audio_file(self) -> bool:
        """Whether only the sound of the download is kept."""
        later = cast(Any, self)._downloader._pps["post_process"]
        return any(isinstance(processor, FFmpegExtractAudioPP) for processor in later)


def apply_decode_check() -> None:
    """Install the check. Call once, after apply_length_checks.

    Each of the two puts its check in front of the post-processors and then calls the one
    installed before it, so the length check ends up first.
    """
    ydl_type = cast(Any, yt_dlp.YoutubeDL)
    original = ydl_type.post_process

    @wraps(original)
    def post_process(self: Any, filename: str, info: Any, files_to_move: Any = None) -> Any:
        check = self.params.get(DECODE_CHECK_PARAM)
        if isinstance(check, DecodeCheck):
            info["__postprocessors"] = [DecodeCheckPP(self, check), *(info.get("__postprocessors") or ())]
        return original(self, filename, info, files_to_move)

    ydl_type.post_process = post_process
