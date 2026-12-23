"""yt-dlp patches for the streams it hands to ffmpeg (applied by server/patches.py).

yt-dlp lets ffmpeg download HLS streams it takes for live and those with encryption it does
not support. ffmpeg skips a segment it cannot fetch and still reports success, and it starts
a playlist without an end marker near its end. None of the checks on yt-dlp's own fragment
downloads apply. So:

1. A playlist without an end marker that does not change is not live. yt-dlp's own HLS
   downloader takes it, from its first segment.

2. A download that is not live fails when ffmpeg lost part of it. A live recording is kept,
   with a warning in the log: what it missed cannot be fetched again.
"""

import logging
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from functools import wraps
from typing import Any, Literal, cast, override

from yt_dlp.downloader import external
from yt_dlp.downloader.external import FFmpegFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.networking.exceptions import CertificateVerifyError, HTTPError, TransportError
from yt_dlp.utils import Popen

from server.diagnostics import redact_message
from server.ratelimit import REQUEST_GATE_PARAM, RequestGate

logger = logging.getLogger("video_dl.ffmpeg_guard")

# A live playlist must change within 1.5 target durations (RFC 8216, section 6.2.1).
_UNCHANGED_TARGET_DURATIONS = 2
_MAX_LIVE_CHECK_SECONDS = 30.0
_DEFAULT_TARGET_DURATION = 6

# Key in a download's info dict: ffmpeg must start at the playlist's first segment.
_FROM_START_KEY = "video_dl_from_start"

# What ffmpeg prints when it skips a segment and when a connection closes early. Its option
# to retry segments (seg_max_retry) is no help: ffmpeg 6.1 then stops there, also with success.
_LOSS = re.compile(rb"Failed to open (?:segment|fragment)\b|Stream ends prematurely")

PlaylistKind = Literal["complete", "event", "live"]


def apply_ffmpeg_guard() -> None:
    """Install the checks. Call once, after the stream guard: this wraps its download check."""
    _patch_live_check()
    _patch_ffmpeg_losses()


def _tag_value(manifest: str, tag: str) -> str | None:
    match = re.search(rf"(?m)^\s*#{tag}:\s*(\S+)", manifest)
    return match[1] if match else None


def _playlist_state(manifest: str) -> tuple[str | None, int]:
    """What changes as a live playlist moves on. Not the URLs, whose signatures can always change."""
    segments = sum(1 for line in manifest.splitlines() if line.strip() and not line.lstrip().startswith("#"))
    return _tag_value(manifest, "EXT-X-MEDIA-SEQUENCE"), segments


def _fetch_playlist(downloader: Any, info: Mapping[str, Any]) -> str | None:
    """The media playlist of a download, or None if it cannot be read."""
    try:
        response = downloader.ydl.urlopen(downloader._prepare_url(info, info["url"]))
        try:
            manifest = response.read().decode("utf-8", "ignore")
        finally:
            response.close()
    except CertificateVerifyError:
        raise
    except (HTTPError, TransportError) as err:
        logger.debug("Could not check whether a playlist is live: %s", redact_message(str(err)))
        return None
    if not manifest.lstrip("\ufeff").startswith("#EXTM3U") or "#EXT-X-STREAM-INF" in manifest:
        return None
    return manifest


def _wait(downloader: Any, seconds: float) -> None:
    """Sleep, but stop at once (by raising) when the task is paused or cancelled."""
    gate = downloader.params.get(REQUEST_GATE_PARAM)
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        if isinstance(gate, RequestGate):
            gate.check()
        time.sleep(min(remaining, 0.25))


def _playlist_kind(downloader: Any, info: Mapping[str, Any]) -> PlaylistKind:
    """Whether a playlist yt-dlp takes for live is one; an "event" keeps all its segments."""
    manifest = _fetch_playlist(downloader, info)
    if manifest is None:
        return "live"
    playlist_type = (_tag_value(manifest, "EXT-X-PLAYLIST-TYPE") or "").upper()
    if "#EXT-X-ENDLIST" in manifest or playlist_type == "VOD":
        return "complete"
    try:
        target = float(_tag_value(manifest, "EXT-X-TARGETDURATION") or _DEFAULT_TARGET_DURATION)
    except ValueError:
        target = _DEFAULT_TARGET_DURATION
    _wait(downloader, min(target * _UNCHANGED_TARGET_DURATIONS, _MAX_LIVE_CHECK_SECONDS))
    later = _fetch_playlist(downloader, info)
    if later is not None and ("#EXT-X-ENDLIST" in later or _playlist_state(later) == _playlist_state(manifest)):
        return "complete"
    return "event" if playlist_type == "EVENT" else "live"


def _is_hls(info: Mapping[str, Any]) -> bool:
    return info.get("protocol") in ("m3u8", "m3u8_native")


def _patch_live_check() -> None:
    """Give playlists that are not live after all to yt-dlp's own HLS downloader."""
    ffmpeg_type = cast(Any, FFmpegFD)
    original = ffmpeg_type.download

    @wraps(original)
    def download(self: Any, filename: Any, info_dict: Any, *args: Any, **kwargs: Any) -> Any:
        if not (info_dict.get("is_live") and _is_hls(info_dict)):
            return original(self, filename, info_dict, *args, **kwargs)
        kind = _playlist_kind(self, info_dict)
        if kind == "complete":
            logger.info("The playlist has no end marker but does not change; downloading it as a finished video")
            native = cast(Any, HlsFD(self.ydl, self.params))
            native._progress_hooks = self._progress_hooks
            return native.download(filename, {**info_dict, "is_live": False}, *args, **kwargs)
        if kind == "event":
            info_dict = {**info_dict, _FROM_START_KEY: True}
        return original(self, filename, info_dict, *args, **kwargs)

    ffmpeg_type.download = download


class _LossCounter:
    """Counts the parts of a stream one ffmpeg process reports as lost."""

    def __init__(self) -> None:
        self.lost = 0

    def read(self, stream: Any) -> None:
        for line in stream:
            if _LOSS.search(line):
                self.lost += 1


class _Watch(threading.local):
    """The counter for the ffmpeg process the current thread is about to start."""

    counter: _LossCounter | None = None


_watch = _Watch()


def _patch_ffmpeg_losses() -> None:
    """Watch ffmpeg's messages for lost segments, which its exit code does not show."""
    ffmpeg_type = cast(Any, FFmpegFD)
    module = cast(Any, external)
    original_call = ffmpeg_type._call_downloader

    class WatchedPopen(Popen[bytes]):
        """yt-dlp's Popen, which also feeds a watched process's messages to its counter."""

        def __init__(self, args: Any, *remaining: Any, **kwargs: Any) -> None:
            self._reader: threading.Thread | None = None
            counter = _watch.counter
            if counter is None:
                super().__init__(args, *remaining, **kwargs)
                return
            # yt-dlp silences ffmpeg; warnings are what tells of a lost segment.
            args = ["warning" if arg == "quiet" and args[i - 1] == "-loglevel" else arg for i, arg in enumerate(args)]
            watched: dict[str, Any] = {**kwargs, "stderr": subprocess.PIPE}
            super().__init__(args, *remaining, **watched)
            self._reader = threading.Thread(target=counter.read, args=(self.stderr,), daemon=True)
            self._reader.start()

        @override
        def wait(self, *args: Any, **kwargs: Any) -> Any:
            result = super().wait(*args, **kwargs)
            if self._reader is not None:
                # The caller closes the pipe next.
                self._reader.join(timeout=5)
            return result

    @wraps(original_call)
    def call_downloader(self: Any, tmpfilename: str, info_dict: Any) -> Any:
        if _is_hls(info_dict) and (info_dict.get(_FROM_START_KEY) or not info_dict.get("is_live")):
            given = info_dict.get("downloader_options") or {}
            args = ["-live_start_index", "0", *(given.get("ffmpeg_args") or [])]
            info_dict = {**info_dict, "downloader_options": {**given, "ffmpeg_args": args}}
        counter = _LossCounter()
        _watch.counter = counter
        try:
            result = original_call(self, tmpfilename, info_dict)
        finally:
            _watch.counter = None
        if result != 0 or not counter.lost:
            return result
        if info_dict.get("is_live"):
            logger.warning("The live recording has gaps: ffmpeg could not fetch %d part(s) of it", counter.lost)
            return result
        self.report_error(f"ffmpeg could not download {counter.lost} part(s) of the video, so the file would have gaps")
        return 1

    module.Popen = WatchedPopen
    ffmpeg_type._call_downloader = call_downloader
