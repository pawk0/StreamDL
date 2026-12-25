"""yt-dlp patches that notice a transfer that ended early or held the wrong bytes.

yt-dlp compares a file or fragment with the reply's Content-Length and with nothing else, so
it reports success for (applied by server/patches/__init__.py):

1. A byte-range fragment whose server ignored the range and sent the whole file, which was
   appended once per fragment. That fails the download: the server cannot serve the stream.

2. A reply without a length whose connection closed early, and a resumed reply that covers
   only part of the rest. What the server itself says when asked for the bytes after the end
   decides; if it cannot tell, the media's own structure and the length the browser saw do.
   Such a transfer is retried like any other dropped one.

3. An HLS playlist that was cut off, which reads as a shorter video. One without its end marker
   is requested again; if the marker never comes, the video must be as long as it should be.

4. A whole copy of a file the site itself has not finished: an MP4 whose index (moov) is missing
   or cut off, because the site is still recording or converting it or was interrupted. No player
   can open it. Or one whose media stops early although the index is there, which plays only up
   to that point. Both fail the download, and the copy is deleted so a retry starts over.
"""

import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial, wraps
from pathlib import Path
from typing import Any, BinaryIO, cast

import yt_dlp
from yt_dlp.downloader.fragment import FragmentFD, HttpQuietDownloader
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    IncompleteRead,
    TransportError,
)
from yt_dlp.utils import DownloadError, RetryManager, int_or_none, parse_http_range

from server.diagnostics import redact_message
from server.patches.stream_guard import request_sample

logger = logging.getLogger("video_dl.completeness")

# YoutubeDL param: the length the browser saw for the file being downloaded, when it is known.
EXPECTED_SIZE_PARAM = "video_dl_expected_size"

# Set on a fragment downloader once its server could not tell a fragment's size.
_SIZE_UNKNOWN_ATTR = "_video_dl_size_unknown"

UNFINISHED_MP4_MESSAGE = (
    "The video file on the site is unfinished: its index is missing or incomplete, so no player can open it. "
    "The site may still be processing it; retry the download later"
)

CUT_SHORT_MP4_MESSAGE = (
    "The video file on the site is incomplete: it ends before its video data does, so it would stop partway. "
    "The site may still be processing it; retry the download later"
)

_TS_PACKET_BYTES = 188
_MP4_FIRST_BOXES = frozenset({b"ftyp", b"styp", b"moof", b"moov", b"sidx", b"emsg", b"prft"})


class CutShortError(IncompleteRead):
    """A transfer ended before the end of the media. An IncompleteRead, which yt-dlp retries."""

    def __init__(self, size: int, expected: int | None) -> None:
        super().__init__(partial=size)
        whole = f" of {expected}" if expected else ""
        self.msg = f"The connection closed early, after {size}{whole} bytes"
        self.args = (self.msg,)


class PlaylistCutShortError(IncompleteRead):
    """A playlist came without its end marker, and not twice the same."""

    def __init__(self) -> None:
        super().__init__(partial=0)
        self.msg = "The server sent an incomplete playlist"
        self.args = (self.msg,)


class RangeIgnoredError(DownloadError):
    """The server sent more than the requested part of a file. Asking again would not help."""

    def __init__(self) -> None:
        super().__init__(
            "This stream's segments are parts of one large file, but the server ignores "
            "requests for a part and sends the whole file each time."
        )


@dataclass(frozen=True)
class _Served:
    """What the reply being downloaded said about its size."""

    # Content-Range: first and last byte, and the size of the whole resource.
    first: int | None
    last: int | None
    total: int | None
    # Content-Length, unless the body is compressed: the length is then not that of the media.
    length: int | None
    # Chunked and compressed bodies: the former are checked in transit, the latter cannot be.
    self_checked: bool


class _Transfer(threading.local):
    """The reply the current thread's HttpFD is downloading, if one is running."""

    active = False
    served: _Served | None = None


_transfer = _Transfer()


def apply_completeness_checks() -> None:
    """Install the checks. Call once, before the stream guard, whose text check comes first."""
    _patch_urlopen()
    _patch_file_download()
    _patch_fragments()
    _patch_playlist()


def looks_cut_short(path: Path) -> bool | None:
    """Whether a media file ends before its own structure does; None if that does not tell.

    Covers MP4 (boxes state their size, and headers announce media) and MPEG-TS (fixed-size
    packets). A cut between two packets, or two complete MP4 fragments, cannot be seen.
    """
    size = path.stat().st_size
    with path.open("rb") as f:
        head = f.read(_TS_PACKET_BYTES + 1)
        if head[:1] == b"\x47" and (size <= _TS_PACKET_BYTES or head[_TS_PACKET_BYTES:] == b"\x47"):
            return size % _TS_PACKET_BYTES != 0
        if head[4:8] not in _MP4_FIRST_BOXES:
            return None
        return _mp4_looks_cut_short(f, size)


def _read_box(f: BinaryIO, offset: int) -> tuple[int, bytes] | None:
    """The stated size and the type of the MP4 box at `offset`; None if its header is cut off."""
    f.seek(offset)
    header = f.read(16)
    if len(header) < 8:
        return None
    size, kind = int.from_bytes(header[:4], "big"), header[4:8]
    if size == 1:
        # A large box states its size after its type. If that is cut off, the box is at least
        # as long as its header, so it reaches past the end of the file.
        size = int.from_bytes(header[8:], "big") if len(header) == 16 else 16
    return size, kind


def _index_is_whole(f: BinaryIO, offset: int, box: int, size: int) -> bool:
    """Whether the index box at `offset`, with the stated size `box`, is all there."""
    if box:
        return offset + box <= size
    # It runs to the end of the file, or its writer stopped before filling in the size. In
    # that case a box inside it has no size either, or is cut off.
    offset += 8
    while offset < size:
        found = _read_box(f, offset)
        if found is None or found[0] < 8:
            return False
        offset += found[0]
    return offset == size


def lacks_mp4_index(path: Path) -> bool:
    """Whether a file is an MP4 without a whole index, which its writer adds last.

    A fragment's header (moof) counts as an index, and so does the one of an image (meta).
    An MP4 with neither index nor media is not judged.
    """
    size = path.stat().st_size
    offset = 0
    has_media = False
    with path.open("rb") as f:
        while offset < size and (found := _read_box(f, offset)) is not None:
            box, kind = found
            if offset == 0 and kind != b"ftyp":
                return False
            if kind == b"moov":
                return not _index_is_whole(f, offset, box, size)
            if kind in (b"moof", b"meta"):
                return False
            has_media = has_media or kind == b"mdat"
            if box < 8:
                # 0 is a last box that runs to the end of the file; ffmpeg fills in the real
                # size of the media once it has all of it.
                break
            offset += box
    return has_media


def mp4_media_cut_short(path: Path) -> bool:
    """Whether an MP4 file ends before its media (mdat) does, by the size the media states.

    Narrower than looks_cut_short, for a file its server says is whole: stray bytes after the
    last box do not count, as the file plays with them.
    """
    size = path.stat().st_size
    offset = 0
    with path.open("rb") as f:
        while offset < size and (found := _read_box(f, offset)) is not None:
            box, kind = found
            if box < 8 or (offset == 0 and kind != b"ftyp"):
                return False
            offset += box
            if kind == b"mdat" and offset > size:
                return True
    return False


def _mp4_looks_cut_short(f: BinaryIO, size: int) -> bool | None:
    kinds: set[bytes] = set()
    # A fragment's header (moof) whose media (mdat) has not come yet.
    awaits_media = False
    offset = 0
    while offset < size:
        found = _read_box(f, offset)
        if found is None:
            return True
        box, kind = found
        if box < 8:
            # 0 is a last box that runs to the end of the file, wherever that is.
            return None
        kinds.add(kind)
        if kind in (b"moof", b"mdat"):
            awaits_media = kind == b"moof"
        offset += box
    if offset > size or awaits_media or not kinds & {b"moov", b"moof"}:
        # Without either header nothing in the file can be played.
        return True
    # With no media it is an HLS initialization segment, or a video cut off after its header.
    return False if b"mdat" in kinds else None


def _patch_urlopen() -> None:
    """Note the size a reply states, for the HttpFD that requested it on this thread."""
    ydl_type = cast(Any, yt_dlp.YoutubeDL)
    original = ydl_type.urlopen

    @wraps(original)
    def urlopen(self: Any, req: Any) -> Any:
        response = original(self, req)
        if _transfer.active:
            headers = response.headers
            encoded = bool(headers.get("Content-Encoding"))
            first, last, total = parse_http_range(headers.get("Content-Range"))
            _transfer.served = _Served(
                first, last, total,
                length=None if encoded else int_or_none(headers.get("Content-Length")),
                self_checked=encoded or "chunked" in (headers.get("Transfer-Encoding") or "").lower(),
            )
        return response

    ydl_type.urlopen = urlopen


def _requested_range(info: Mapping[str, Any]) -> tuple[int, int | None]:
    """The part of its URL a format or fragment is: first byte, and last byte if it has one."""
    headers = {k.lower(): v for k, v in (info.get("http_headers") or {}).items()}
    first, last, _ = parse_http_range(headers.get("range"))
    return first or 0, last


def _stated_size(served: _Served, first: int, last: int | None) -> int | None:
    """The size the finished file should have by its reply's headers; None if they do not say."""
    if served.first is not None and served.first >= first:
        end = served.total
        if last is not None:
            end = last + 1 if end is None else min(end, last + 1)
        return None if end is None else end - first
    if last is not None:
        return last + 1 - first
    return served.length


def _ask_for_more(downloader: Any, info: Mapping[str, Any], size: int) -> tuple[bool | None, int | None]:
    """Ask the server for the bytes after `size`: whether there are any, and the whole size.

    (None, None) when its answer does not tell.
    """
    first, last = _requested_range(info)
    try:
        reply = request_sample(downloader, info, info["url"], first + size, None if last is None else last + 1)
    except CertificateVerifyError:
        raise
    except (HTTPError, TransportError) as err:
        logger.debug("Could not ask for the end of a file: %s", redact_message(str(err)))
        return None, None
    if reply is None:
        return False, None
    if reply.total is not None:
        return first + size < reply.total, reply.total - first
    return (bool(reply.data), None) if reply.ranged else (None, None)


def _check_file(downloader: Any, info: Mapping[str, Any], path: Path, served: _Served) -> tuple[CutShortError | None, bool]:
    """The error for a finished file that is cut short, and whether the server confirmed it."""
    size = path.stat().st_size
    stated = _stated_size(served, *_requested_range(info))
    if stated is not None:
        return (CutShortError(size, stated) if size < stated else None), True
    if served.self_checked:
        return None, True
    more, total = _ask_for_more(downloader, info, size)
    if more is not None:
        return (CutShortError(size, total) if more else None), True
    hint = downloader.params.get(EXPECTED_SIZE_PARAM)
    if isinstance(hint, int) and size < hint:
        return CutShortError(size, hint), False
    if looks_cut_short(path):
        return CutShortError(size, None), False
    logger.debug("The server did not state the size of %s; it cannot be checked", path)
    return None, False


def _patch_file_download() -> None:
    """Continue a single file that ended early, as yt-dlp does when the length was stated, and
    fail one that the site has not finished."""
    http_type = cast(Any, HttpFD)
    original = http_type.real_download

    def transfer(self: Any, filename: str, info_dict: Any) -> tuple[Any, _Served | None]:
        outer = _transfer.active, _transfer.served
        _transfer.active, _transfer.served = True, None
        try:
            return original(self, filename, info_dict), _transfer.served
        finally:
            _transfer.active, _transfer.served = outer

    @wraps(original)
    def real_download(self: Any, filename: str, info_dict: Any) -> Any:
        if isinstance(self, HttpQuietDownloader) or filename == "-":
            # Fragments are checked by their progress hook (see _patch_fragments).
            return transfer(self, filename, info_dict)[0]
        largest = -1
        result = False
        for retry in cast(Any, RetryManager)(self.params.get("retries"), self.report_retry):
            result, served = transfer(self, filename, info_dict)
            path = Path(filename)
            if not result or served is None or not path.is_file():
                return result
            error, confirmed = _check_file(self, info_dict, path, served)
            if error is None:
                if lacks_mp4_index(path):
                    fault = UNFINISHED_MP4_MESSAGE
                elif mp4_media_cut_short(path):
                    fault = CUT_SHORT_MP4_MESSAGE
                else:
                    return result
                # A later run would take the copy as it is, or continue it with its bad header.
                path.unlink()
                self.report_error(fault)
                return False
            size = path.stat().st_size
            # Unfinish it, so that this or a later run continues it.
            path.replace(self.temp_name(filename))
            result = False
            if not confirmed and size <= largest:
                # Such a server may restart the file each time; do not repeat that for nothing.
                self.report_error(f"{error.msg}, again. The file is incomplete")
                return False
            largest = max(largest, size)
            retry.error = error
        return result

    http_type.real_download = real_download


def _check_fragment(fragments: Any, status: Mapping[str, Any]) -> None:
    """Raise if the fragment a progress call is about has the wrong size."""
    served = _transfer.served
    if served is None:
        return
    info = status.get("info_dict") or {}
    first, last = _requested_range(info)
    if last is not None and (status.get("downloaded_bytes") or 0) > last + 1 - first:
        # Whatever its Content-Range says: some servers label the whole file as the part.
        raise RangeIgnoredError
    if status.get("status") != "finished":
        return
    path = Path(status["filename"])
    size = path.stat().st_size
    expected = _stated_size(served, first, last)
    if expected is not None:
        cut = size < expected
    elif served.self_checked:
        return
    else:
        cut = looks_cut_short(path)
        # Ask the server when the media does not tell (encrypted, for one), or to confirm.
        if cut is not False and not getattr(fragments, _SIZE_UNKNOWN_ATTR, False):
            more, expected = _ask_for_more(fragments, info, size)
            if more is None:
                setattr(fragments, _SIZE_UNKNOWN_ATTR, True)
            else:
                cut = more
    if cut:
        # Left in place, it would pass for an already downloaded fragment.
        path.unlink()
        raise CutShortError(size, expected)


def _patch_fragments() -> None:
    """Check each fragment's size before it counts as downloaded."""
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_start = fragment_type._start_frag_download
    original_download = fragment_type._download_fragment

    @wraps(original_start)
    def start_frag_download(self: Any, ctx: Any, info_dict: Any) -> Any:
        # Before yt-dlp's own hook, which counts the fragment as done.
        ctx["dl"].add_progress_hook(partial(_check_fragment, self))
        return original_start(self, ctx, info_dict)

    @wraps(original_download)
    def download_fragment(self: Any, ctx: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return original_download(self, ctx, *args, **kwargs)
        except RangeIgnoredError:
            # It holds the start of the whole file; a retry would continue it.
            fragment = f"{ctx['tmpfilename']}-Frag{ctx['fragment_index']}"
            Path(self.temp_name(fragment)).unlink(missing_ok=True)
            raise

    fragment_type._start_frag_download = start_frag_download
    fragment_type._download_fragment = download_fragment


def playlist_state(manifest: str) -> tuple[str | None, int]:
    """What differs between two versions of a playlist: its first segment's number and its length.

    Not the URLs, whose signatures can change with every request.
    """
    sequence = re.search(r"(?m)^\s*#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", manifest)
    segments = sum(1 for line in manifest.splitlines() if line.strip() and not line.lstrip().startswith("#"))
    return sequence[1] if sequence else None, segments


def _playlist_seconds(manifest: str) -> float:
    return sum(float(seconds) for seconds in re.findall(r"(?m)^\s*#EXTINF:\s*(\d+(?:\.\d+)?)", manifest))


def _fetch_whole_playlist(downloader: Any, info: Mapping[str, Any]) -> tuple[str, str]:
    """A media playlist and the URL it came from, requested again while it seems cut off.

    Some sites never send an end marker, so one that arrives the same twice is accepted.
    """
    previous = None
    for retry in cast(Any, RetryManager)(downloader.params.get("fragment_retries"), downloader.report_retry):
        try:
            response = downloader.ydl.urlopen(downloader._prepare_url(info, info["url"]))
            try:
                manifest = response.read().decode("utf-8", "ignore")
            finally:
                response.close()
        except CertificateVerifyError:
            raise
        except TransportError as err:
            retry.error = err
            continue
        state = playlist_state(manifest)
        if "#EXT-X-ENDLIST" in manifest or state == previous:
            return manifest, response.url
        previous = state
        retry.error = PlaylistCutShortError()
    # Reached only with ignoreerrors: report_retry raises otherwise.
    raise DownloadError("Could not download the playlist")


def _patch_playlist() -> None:
    """Hand yt-dlp's HLS downloader a playlist that is known to be whole."""
    hls_type = cast(Any, HlsFD)
    original = hls_type.real_download

    @wraps(original)
    def real_download(self: Any, filename: str, info_dict: Any) -> Any:
        if info_dict.get("is_live") or info_dict.get("hls_media_playlist_data"):
            return original(self, filename, info_dict)
        manifest, url = _fetch_whole_playlist(self, info_dict)
        duration = info_dict.get("duration")
        if "#EXT-X-ENDLIST" not in manifest and isinstance(duration, (int, float)):
            listed = _playlist_seconds(manifest)
            # Durations a site states are rounded, and need not match the playlist exactly.
            if listed <= duration - max(1.0, duration * 0.01):
                self.report_error(
                    f"The server sent an incomplete playlist: it lists {listed:.0f} of the video's {duration:.0f} seconds"
                )
                return False
        # Segment addresses are relative to where the playlist was found after redirects.
        return original(self, filename, {**info_dict, "url": url, "hls_media_playlist_data": manifest})

    hls_type.real_download = real_download
