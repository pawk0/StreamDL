"""yt-dlp patch for the optional full check: decode a finished download to find damaged data in it.

The other checks read a file's packets, not what is in them, so a file whose data was
overwritten (with zeros, for one) passes them. Only decoding shows that. It takes as long as
converting the file would, so it runs only when the user turned it on.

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
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, cast, override

import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor
from yt_dlp.utils import Popen

from server.diagnostics import redact_message
from server.patches.playable import downloaded_files

logger = logging.getLogger("video_dl.decode")

# YoutubeDL param: a DecodeCheck when finished downloads are to be decoded, else missing.
DECODE_CHECK_PARAM = "video_dl_decode_check"

DAMAGED_WARNING = (
    "This video contains damaged data: ffmpeg reported errors while decoding it, so the picture or sound "
    "may break up in places."
)
UNCHECKED_WARNING = "This video could not be checked for damaged data: {reason}."

# How often a running check looks whether the task was cancelled.
_POLL_SECONDS = 0.25

# One of ffmpeg's messages of level error or worse, as "-loglevel level+..." prints it.
_ERROR = re.compile(r"(?P<source>(?:\[[^\]]*\]\s*)*)\[(?:error|fatal|panic)\]\s*(?P<text>.*)")
# What ffmpeg's output side reports is not about the file: it objects to the timestamps of a
# stream that was joined from several recordings, for one.
_OUTPUT_SOURCE = re.compile(r"\[(?:null|out#|[av]ost#)")
# ffmpeg 8's Opus parser reports this once at the end of every stream in a WebM or MKV file, as if
# a packet were broken. A packet that really is broken makes the same parser report it once more.
_OPUS_PARSER = "[opus @"
_OPUS_END = "Error parsing Opus packet header."
_NO_DECODER = re.compile(r"Decoder \(codec .*not found|no decoder found|hardware accelerated", re.IGNORECASE)


@dataclass(frozen=True)
class DecodeCheck:
    """How the check reaches the task it runs for."""

    # Called now and then; stops the check by raising.
    raise_if_cancelled: Callable[[], None]
    # Called with a message for the user.
    warn: Callable[[str], None]


@dataclass
class DecodeErrors:
    """What ffmpeg reported while it decoded a file."""

    count: int = 0
    first: str = ""
    no_decoder: bool = False
    # The Opus parsers that have reported _OPUS_END.
    _ended: set[str] = field(default_factory=set)

    def read(self, lines: Iterable[str]) -> None:
        for line in lines:
            message = _ERROR.match(line)
            if message is None or _OUTPUT_SOURCE.match(message["source"]):
                continue
            text = message["text"].strip()
            source = message["source"]
            if text == _OPUS_END and source.startswith(_OPUS_PARSER) and source not in self._ended:
                self._ended.add(source)
                continue
            self.count += 1
            self.first = self.first or text
            self.no_decoder = self.no_decoder or _NO_DECODER.search(text) is not None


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
        problems = [problem for path, _ in downloaded_files(information) if (problem := self._problem(path))]
        if problems:
            self._check.warn(DAMAGED_WARNING if DAMAGED_WARNING in problems else problems[0])
        # Nothing for yt-dlp to delete.
        unchanged: tuple[list[str], Any] = ([], information)
        return unchanged

    def _problem(self, path: Path) -> str | None:
        """What to tell the user about a file; None if all of it decodes."""
        if not self.available:
            logger.warning("ffmpeg not found; the download is not checked for damaged data")
            return UNCHECKED_WARNING.format(reason="ffmpeg was not found")
        try:
            exit_code, errors = self._decode(path)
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

    def _decode(self, path: Path) -> tuple[int, DecodeErrors]:
        """Decode the picture and sound of a file; ffmpeg's exit code and the errors it reported."""
        streams = ["-map", "0:a?"] if self._makes_audio_file() else ["-map", "0:v?", "-map", "0:a?"]
        command = [
            cast(str, self.executable), "-nostdin", "-loglevel", "repeat+level+error",
            "-i", cast(Any, self)._ffmpeg_filename_argument(str(path)), *streams, "-f", "null", "-",
        ]
        errors = DecodeErrors()
        with Popen(
            command, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        ) as process:
            reader = threading.Thread(target=errors.read, args=(process.stderr or (),), daemon=True)
            reader.start()
            try:
                while True:
                    self._check.raise_if_cancelled()
                    try:
                        exit_code = process.wait(timeout=_POLL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                _stop(process)
                raise
            finally:
                # Ends with ffmpeg, which closes the pipe.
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
