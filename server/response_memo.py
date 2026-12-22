"""What one YoutubeDL already learned from its responses, so it need not ask a host again.

While extracting, yt-dlp requests the same HLS playlist up to three times (to recognise it,
to list its formats and to check whether it is live) and once more to download it. Hosts that
rate-limit count each of those. A memo lives for one run: a retry, a resumed run or a later
download asks the host for fresh data. The one exception is a download that starts from a
recent size lookup (server/recent_lookup.py), which adopts the memo of that lookup.
"""

import io
import urllib.parse
from dataclasses import dataclass
from typing import Any, cast, override

from yt_dlp.networking import Request, Response

_PLAYLIST_MAGIC = b"#EXTM3U"
# Only these playlists cannot change while a run uses them: a finished media playlist and a
# master playlist. A live playlist grows, so it is never replayed.
_STATIC_PLAYLIST_TAGS = (b"#EXT-X-ENDLIST", b"#EXT-X-STREAM-INF")
# Extraction sends few requests; the cap keeps a long fragment download from filling the memo.
MAX_LENGTHS = 64


def _plain_get_url(req: object) -> str | None:
    """The normalized URL of a request for a whole resource; None for any other request."""
    if isinstance(req, str):
        req = Request(req)
    if not isinstance(req, Request) or req.method != "GET" or req.data is not None or "Range" in req.headers:
        return None
    return req.url


def _may_be_playlist(url: str, response: Response) -> bool:
    if "mpegurl" in (response.headers.get("Content-Type") or "").lower():
        return True
    return any(urllib.parse.urlsplit(u).path.lower().endswith(".m3u8") for u in (url, response.url))


class _PrefixedBody(io.RawIOBase):
    """A response body whose first bytes were already read."""

    def __init__(self, prefix: bytes, response: Response) -> None:
        self._prefix = prefix
        self._response = response

    @override
    def readable(self) -> bool:
        return True

    @override
    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            data, self._prefix = self._prefix, b""
            return data + self._response.read()
        if self._prefix:
            data, self._prefix = self._prefix[:size], self._prefix[size:]
            return data
        return self._response.read(size)

    @override
    def close(self) -> None:
        self._response.close()
        super().close()


def _with_body(response: Response, body: Any) -> Response:
    return Response(
        # Copied field by field; the stubs only accept a dict, which would drop repeated headers.
        body, url=response.url, headers=cast(Any, response.headers), status=response.status,
        reason=response.reason, extensions=response.extensions,
    )


@dataclass(frozen=True)
class _Playlist:
    response: Response
    body: bytes

    def replay(self) -> Response:
        return _with_body(self.response, io.BytesIO(self.body))


class ResponseMemo:
    """The static HLS playlists and response lengths one YoutubeDL has received."""

    def __init__(self) -> None:
        self._playlists: dict[str, _Playlist] = {}
        self._lengths: dict[str, int] = {}

    def recall(self, req: object) -> Response | None:
        """The answer to an earlier request for the same static playlist, if there was one."""
        if not self._playlists:
            return None
        url = _plain_get_url(req)
        playlist = self._playlists.get(url) if url is not None else None
        return playlist.replay() if playlist else None

    def length(self, url: str) -> int | None:
        """The size in bytes a GET for `url` reported, without a request of its own."""
        return self._lengths.get(Request(url).url)

    def record(self, req: object, response: Response) -> Response:
        """Note what `response` tells; returns the response to use in its place."""
        url = _plain_get_url(req)
        if url is None or response.status != 200:
            return response
        length = response.headers.get("Content-Length") or ""
        # The length of a compressed response is not the resource's size.
        encoded = (response.headers.get("Content-Encoding") or "identity").lower() != "identity"
        if length.isdigit() and int(length) > 0 and not encoded and len(self._lengths) < MAX_LENGTHS:
            self._lengths[url] = int(length)
        if not _may_be_playlist(url, response):
            return response

        # Check the start before reading on: the URL or type may be wrong about a huge video.
        prefix = response.read(len(_PLAYLIST_MAGIC))
        if prefix != _PLAYLIST_MAGIC:
            return _with_body(response, _PrefixedBody(prefix, response))
        body = prefix + response.read()
        response.close()
        playlist = _Playlist(response, body)
        if any(tag in body for tag in _STATIC_PLAYLIST_TAGS):
            # yt-dlp follows a redirect by requesting its target again.
            self._playlists[url] = self._playlists[response.url] = playlist
        return playlist.replay()


def response_memo(ydl: Any) -> ResponseMemo:
    """The memo that belongs to `ydl`, created on first use."""
    memo = getattr(ydl, "_streamdl_response_memo", None)
    if memo is None:
        memo = ydl._streamdl_response_memo = ResponseMemo()
    return memo


def adopt_memo(ydl: Any, memo: ResponseMemo) -> None:
    """Let `ydl` start from what another YoutubeDL received."""
    ydl._streamdl_response_memo = memo
