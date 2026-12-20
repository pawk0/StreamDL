"""How a download is delivered: an HLS or DASH stream of fragments, or one direct file.

Shown on the dashboard so a user can tell which tasks the "Parallel Fragments per
Download" setting applies to. Display only: nothing decides how to download from it.
"""

import urllib.parse
from collections.abc import Mapping
from typing import Any, Literal

StreamType = Literal["hls", "dash", "direct"]

# yt-dlp's `protocol` values per stream type. Others (rtmp, f4m, ism, mhtml, ...) are left unnamed.
_PROTOCOL_TYPES: dict[str, StreamType] = {
    "m3u8": "hls",
    "m3u8_native": "hls",
    "http_dash_segments": "dash",
    "http_dash_segments_generator": "dash",
    "http": "direct",
    "https": "direct",
    "ftp": "direct",
    "ftps": "direct",
}

_MANIFEST_EXTENSIONS: dict[str, StreamType] = {"m3u8": "hls", "mpd": "dash"}
# Media file extensions a captured direct link ends in.
_DIRECT_EXTENSIONS = frozenset(
    {"mp4", "m4v", "webm", "mkv", "mov", "avi", "flv", "wmv", "mpg", "mpeg", "mp3", "m4a", "aac", "ogg", "opus"}
)
_FRAGMENTED: tuple[StreamType, ...] = ("hls", "dash")


def stream_type_from_url(url: str | None) -> StreamType | None:
    """A first guess from the URL's file extension, before yt-dlp has looked at the source."""
    if not url:
        return None
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return None
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return None
    ext = name.rsplit(".", 1)[-1].lower()
    if ext in _MANIFEST_EXTENSIONS:
        return _MANIFEST_EXTENSIONS[ext]
    return "direct" if ext in _DIRECT_EXTENSIONS else None


def _protocol_types(protocol: object) -> set[StreamType | None]:
    # yt-dlp joins the protocols of merged formats with "+", e.g. "m3u8_native+m3u8_native".
    if not isinstance(protocol, str) or not protocol:
        return {None}
    return {_PROTOCOL_TYPES.get(part) for part in protocol.split("+")}


def stream_type_from_info(info: Mapping[str, Any] | None) -> StreamType | None:
    """The stream type of the format(s) yt-dlp selected; None when it cannot be told."""
    if not isinstance(info, Mapping):
        return None
    parts = info.get("requested_formats")
    if isinstance(parts, list) and parts:
        found: set[StreamType | None] = set()
        for part in parts:
            found |= _protocol_types(part.get("protocol") if isinstance(part, Mapping) else None)
    else:
        found = _protocol_types(info.get("protocol"))
    # A fragmented part makes the whole download one: parallel fragments speed that part up.
    for fragmented in _FRAGMENTED:
        if fragmented in found:
            return fragmented
    # "direct" only when every part is; an unnamed protocol leaves the type unknown.
    return "direct" if found == {"direct"} else None
