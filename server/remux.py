"""Puts finished downloads into the MKV container when the user chose that format.

yt-dlp's merge_output_format only applies when separate video and audio streams are merged,
so without this step an HLS stream or a direct file keeps the container the site used.
"""

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, override

from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessorError, FFmpegVideoRemuxerPP
from yt_dlp.utils import MEDIA_EXTENSIONS, replace_extension

from server.diagnostics import redact_message
from server.utils import read_media_container_ext, read_text_payload

logger = logging.getLogger("video_dl.remux")

MKV = "mkv"
# Files that stay as they are: MKV already, or audio only, which a video container does not improve.
KEPT_EXTENSIONS = frozenset({MKV, *MEDIA_EXTENSIONS.audio})
# yt-dlp's name for MkvRemuxerPP in its post-processor hooks: the class name without "PP".
MKV_REMUXER = "MkvRemuxer"


def needs_mkv_remux(ext: object) -> bool:
    """Whether a download with this extension is remuxed when the user chose MKV."""
    return str(ext or "").lower() not in KEPT_EXTENSIONS


def _needs_repair(info: Mapping[str, Any]) -> bool:
    """Whether a finished file only plays reliably once ffmpeg has rewritten it.

    That is MPEG-TS data under another name, as HLS leaves it, and a live or multi-period
    DASH file, which can hold the MP4 header (moov) of every period.
    """
    if info["ext"] != "ts" and read_media_container_ext(info["filepath"]) == "ts":
        return True
    is_dash = str(info.get("protocol") or "").startswith("http_dash_segments")
    return is_dash and bool(info.get("is_live") or info.get("is_dash_periods"))


class MkvRemuxerPP(FFmpegVideoRemuxerPP):
    """Copies the streams of a finished video into an MKV file, without re-encoding.

    A file ffmpeg cannot remux is delivered in its original container: the download itself is
    complete. The exception is a file many players refuse as downloaded (see _needs_repair).
    yt-dlp skips its own fixups for those when a remuxer like this one follows.
    """

    def __init__(self, downloader: Any = None) -> None:
        # yt-dlp reads this mapping to tell whether its HLS and DASH fixups are still needed.
        super().__init__(downloader, "/".join([*(f"{ext}>{ext}" for ext in sorted(KEPT_EXTENSIONS)), MKV]))

    # info is Any: yt-dlp's info dict type does not list the keys post-processors use.
    @override
    def run(self, info: Any) -> Any:
        source, ext = info["filepath"], info["ext"]
        # What run returns when the file stays as it is: nothing for yt-dlp to delete.
        unchanged: tuple[list[str], Any] = ([], info)
        if not needs_mkv_remux(ext):
            return unchanged
        if not self.available:
            logger.warning("ffmpeg not found; keeping the .%s file instead of making an MKV", ext)
            return unchanged
        if read_text_payload(source) is not None:
            # Not media: the engine rejects the file and quotes the server's message.
            return unchanged

        target = replace_extension(source, MKV, ext)
        failure = self._remux(source, target)
        if failure is not None:
            if _needs_repair(info):
                raise failure
            logger.warning("Could not make an MKV; keeping the .%s file: %s", ext, redact_message(str(failure)))
            return unchanged
        info["filepath"] = target
        info["format"] = info["ext"] = MKV
        return [source], info

    def _remux(self, source: str, target: str) -> FFmpegPostProcessorError | None:
        """Write target; on failure remove what was written and return the error."""
        copy = ["-map", "0", "-dn", "-ignore_unknown", "-c", "copy"]
        failure = None
        # MKV cannot hold MP4's text subtitles as they are, so a second attempt converts them.
        for options in (copy, [*copy, "-c:s", "srt"]):
            try:
                self.run_ffmpeg(source, target, options)
            except FFmpegPostProcessorError as err:
                failure = err
                Path(target).unlink(missing_ok=True)
            else:
                return None
        return failure
