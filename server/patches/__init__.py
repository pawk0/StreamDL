import importlib
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from functools import wraps
from pathlib import Path
from typing import Any, cast

import yt_dlp
import yt_dlp.utils
import yt_dlp.utils._utils
from yt_dlp.downloader.common import FileDownloader
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.networking.common import Request, RequestHandler, Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils.networking import HTTPHeaderDict

from server.diagnostics import redact_url, summarize_cookies, summarize_headers
from server.patches.completeness import apply_completeness_checks
from server.patches.ffmpeg_guard import apply_ffmpeg_guard
from server.patches.playable import apply_length_checks
from server.patches.stream_guard import apply_stream_guard
from server.ratelimit import REQUEST_GATE_PARAM, RequestGate

logger = logging.getLogger("video_dl.patches")

UNSAFE_SCRIPT_EXTS = frozenset([
    "php", "asp", "aspx", "jsp", "cgi", "cfm", "pl", "py",
    "html", "htm", "shtml", "action", "do", "js", "css"
])

# Query parameters that commonly hold a media file name, in the order they are checked.
_MEDIA_QUERY_PARAMS = ("file", "filename", "video", "url", "f", "src", "path", "media", "stream")


# Kept on yt-dlp, whose classes hold the patches, so a second copy of a patch module sees them too.
_APPLIED_ATTR = "_video_dl_applied_patches"


def patch_once(patch: Callable[[], None]) -> Callable[[], None]:
    """Make later calls of `patch` do nothing once it has succeeded.

    A patch wraps whatever method it finds, so applying it again would wrap its own wrapper.
    Patches are told apart by name, not by marking the methods they replace: several patches
    can wrap the same method.
    """
    key = f"{patch.__module__}.{patch.__qualname__}"

    @wraps(patch)
    def apply() -> None:
        target = cast(Any, yt_dlp)
        applied: set[str] | None = getattr(target, _APPLIED_ATTR, None)
        if applied is None:
            applied = set()
            setattr(target, _APPLIED_ATTR, applied)
        if key not in applied:
            patch()
            applied.add(key)

    return apply


def apply_ytdlp_patches() -> None:
    """
    Applies compatibility monkey-patches to yt-dlp.

    1. Smart extension detection:
       Addresses false positive '_UnsafeExtensionError: unsafe file extension: php'
       when accessing streaming gateway endpoints (e.g., /remote_control.php?file=xxx.mp4&token=yyy,
       common in KVS and tube CDN architectures).
       Maintains full CVE-2024-38519 / GHSA-79w7-vh3h-8g4j security guarantees:
       files are strictly saved as valid media files (e.g. .mp4), never as executable scripts.

    2. HTTP media headers:
       Treat an empty Accept-Language override as omission after all yt-dlp defaults
       are merged, and report redacted manifest requests and HTTP failures, with the names
       and remaining lifetimes (never the values) of the cookies each request sends.

    3. Request gate:
       Every request a YoutubeDL sends (extraction, manifests, fragments, files) first
       passes the RequestGate in its params, which paces requests to a host and holds them
       while the host cools down after an HTTP 429 (see server/ratelimit.py).

    4. Fragment resume point:
       With parallel fragment downloads, the resume point yt-dlp saves after each appended
       fragment no longer runs ahead of the fragments actually written (see
       _patch_fragment_resume_point).

    5. Fragment output file:
       A parallel fragment worker that gives up no longer closes the file the main thread
       is still appending earlier fragments to, and an append whose write fails no longer
       saves its fragment as the resume point. The resume point also records the partial
       file's size, and a resumed download first cuts the file back to it (see
       _patch_fragment_output).

    6. HLS livestream warning:
       yt-dlp's "Live HLS streams are not supported" warning is dropped for playlists that
       are marked as complete (see _patch_hls_live_warning).

    7. Stream guard:
       A partial file is only continued from the stream it came from, and a text reply to a
       fragment request is retried instead of saved as media (see server/patches/stream_guard.py).

    8. Completeness:
       A transfer that ended early is noticed even when the server stated no length, and a
       fragment whose server ignored its byte range fails. So does an MP4 file the site has
       not finished, whose index or media is missing or cut off (see server/patches/completeness.py).

    9. ffmpeg downloads:
       A playlist that only lacks its end marker is not treated as live, and a download fails
       when ffmpeg skipped segments of it (see server/patches/ffmpeg_guard.py).

    10. Failed requests:
       The response to a request that failed with an HTTP error is closed before the retry
       (see _patch_failed_responses).

    11. Interrupted reads:
       Data that arrived before a connection dropped is kept, so the retry continues after it
       (see _patch_interrupted_reads).

    12. Request headers:
       Each request gets its own headers, so a file or fragment that was complete when its
       download stopped can be resumed (see _patch_shared_request_headers).

    13. Playable length:
       The packets of a finished download are counted before and after ffmpeg merges or
       converts it, as neither a file's header nor ffmpeg shows that media is missing
       (see server/patches/playable.py).
    """
    _patch_determine_ext()
    _patch_http_headers()
    _patch_request_gate()
    _patch_fragment_resume_point()
    _patch_fragment_output()
    _patch_hls_live_warning()
    _patch_failed_responses()
    _patch_interrupted_reads()
    _patch_shared_request_headers()
    # After the other fragment patches: these wrap them.
    patch_once(apply_completeness_checks)()
    patch_once(apply_stream_guard)()
    patch_once(apply_ffmpeg_guard)()
    patch_once(apply_length_checks)()


def _media_ext_from_query(url: str, determine_ext: Callable[..., str | None]) -> str | None:
    """The media extension a script URL's query parameters name (get.php?file=clip.mp4), or None."""
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        # Parameters that usually hold the media file first, then any other.
        values = [value for name in _MEDIA_QUERY_PARAMS for value in params.get(name, [])]
        values += [value for group in params.values() for value in group]
        for value in values:
            ext = determine_ext(value, default_ext=None)
            if ext and ext.lower() in yt_dlp.utils.KNOWN_EXTENSIONS:
                return ext
    except (ValueError, TypeError, AttributeError) as e:
        logger.debug("Failed to inspect query parameters for extension: %s", e)
    return None


def _patch_determine_ext() -> None:
    """Take a script URL's media extension from its query instead of rejecting it as unsafe.

    Not a patch_once: each call also rebinds modules loaded since the last one. It always
    builds on yt-dlp's own function, which the first call keeps as _orig_determine_ext.
    """
    # Private names and the replaced function's type are missing from the third-party type stubs.
    utils = cast(Any, yt_dlp.utils)
    original = getattr(utils, "_orig_determine_ext", None)
    if original is None:
        original = utils._orig_determine_ext = utils.determine_ext

    allowed_exts = getattr(utils._utils._UnsafeExtensionError, "ALLOWED_EXTENSIONS", None)
    if not allowed_exts:
        # Without the allowlist every extension would look unsafe and plain .mp4/.m3u8
        # URLs would lose their extension. Stock determine_ext is the safer fallback.
        logger.error(
            "yt-dlp no longer exposes _UnsafeExtensionError.ALLOWED_EXTENSIONS; "
            "smart extension detection is disabled and script-gateway URLs "
            "(e.g. remote_control.php?file=x.mp4) may fail with unsafe-extension errors."
        )
        return

    def smart_determine_ext(url: str | None, default_ext: str | None = "unknown_video") -> str | None:
        if not url:
            return default_ext
        ext = original(url, default_ext=None)
        if ext and ext.lower() in allowed_exts and ext.lower() not in UNSAFE_SCRIPT_EXTS:
            return ext
        # default_ext (e.g. None) lets GenericIE fall back to urlhandle_detect_ext / Content-Type.
        return _media_ext_from_query(url, original) or default_ext

    cast(Any, smart_determine_ext)._video_dl_patched = True
    utils.determine_ext = utils._utils.determine_ext = smart_determine_ext

    # Rebind modules that imported yt-dlp's determine_ext (or an earlier patched copy);
    # unrelated functions that merely share the name are left alone.
    for mod in list(sys.modules.values()):
        current = getattr(mod, "determine_ext", None) if mod else None
        if current is original or getattr(current, "_video_dl_patched", False):
            try:
                cast(Any, mod).determine_ext = smart_determine_ext
            except (AttributeError, TypeError) as mod_err:
                logger.debug("Could not patch determine_ext on module %s: %s", getattr(mod, "__name__", mod), mod_err)


def _request_url(req: object) -> str | None:
    """The URL of a request YoutubeDL.urlopen accepts: a str, a yt-dlp or a urllib Request."""
    if isinstance(req, str):
        return req
    url = getattr(req, "url", None) or getattr(req, "full_url", None)
    return url if isinstance(url, str) else None


@patch_once
def _patch_request_gate() -> None:
    """Route YoutubeDL.urlopen through the RequestGate stored in the instance's params."""
    ydl_type = cast(Any, yt_dlp.YoutubeDL)
    original = ydl_type.urlopen

    @wraps(original)
    def urlopen(self: Any, req: Any) -> Any:
        gate = self.params.get(REQUEST_GATE_PARAM)
        url = _request_url(req)
        if not isinstance(gate, RequestGate) or url is None:
            return original(self, req)
        sent_at = gate.before(url)
        try:
            response = original(self, req)
        except HTTPError as err:
            gate.after(
                url, err.status, err.response.headers.get("Retry-After"), err.response.url, sent_at=sent_at,
            )
            raise
        gate.after(url, response.status, response_url=response.url, sent_at=sent_at)
        return response

    ydl_type.urlopen = urlopen


@patch_once
def _patch_http_headers() -> None:
    """Omit empty language headers after yt-dlp merges all request defaults."""
    # Private transport methods are missing from the third-party type stubs.
    handler_type = cast(Any, RequestHandler)
    original = handler_type._get_headers
    original_send = handler_type.send

    # self is Any: _get_cookiejar is private and absent from the stubs.
    def sent_cookies(self: Any, request: Request) -> str:
        """The cookies the jar sends with `request`; expired ones are left out, as on the wire."""
        try:
            cookies = self._get_cookiejar(request).get_cookies_for_url(request.url)
        except (AttributeError, ValueError) as err:
            logger.debug("Could not list cookies for %s: %s", redact_url(request.url), err)
            return "<unknown>"
        return summarize_cookies(cookies, time.time())

    @wraps(original)
    # self is Any: the logger and helpers used below are private and absent from the stubs.
    def get_headers(self: Any, request: Request) -> dict[str, str]:
        headers = original(self, request)
        for name in list(headers):
            if name.lower() == "accept-language" and not headers[name]:
                del headers[name]
        path = urllib.parse.urlsplit(request.url).path.lower()
        prefix = "" if path.endswith((".m3u8", ".mpd")) else "[debug] "
        self._logger.info(
            f"{prefix}[http] {request.method} {redact_url(request.url)} "  # noqa: G004 - yt-dlp's _YDLLogger takes one preformatted message, not %-args
            f"via {self.RH_NAME}; headers={summarize_headers(headers)}; "
            f"Accept-Language={'present' if any(k.lower() == 'accept-language' for k in headers) else 'absent'}; "
            f"cookies={sent_cookies(self, request)}; "
            f"proxy_schemes={sorted(self._get_proxies(request))}"
        )
        return headers

    @wraps(original_send)
    def send(self: Any, request: Request) -> Response:
        # Read before sending: the response may set new cookies.
        cookies = sent_cookies(self, request)
        try:
            response = original_send(self, request)
        except HTTPError as exc:
            response_headers = {
                name: exc.response.headers[name]
                for name in ("Server", "Content-Type", "Location", "Retry-After")
                if name in exc.response.headers
            }
            self._logger.warning(
                f"[http] HTTP {exc.status} {request.method} {redact_url(request.url)} "  # noqa: G004 - yt-dlp's _YDLLogger takes one preformatted message, not %-args
                f"via {self.RH_NAME}; response_url={redact_url(exc.response.url)}; "
                f"cookies={cookies}; response_headers={summarize_headers(response_headers)}"
            )
            raise
        if urllib.parse.urlsplit(request.url).path.lower().endswith((".m3u8", ".mpd")):
            self._logger.info(f"[http] HTTP {response.status} {redact_url(response.url)} via {self.RH_NAME}")  # noqa: G004 - see above
        return response

    handler_type._get_headers = get_headers
    handler_type.send = send


# The fragment context whose fragment the current thread is downloading.
_fragment_download = threading.local()


class _ResumePointGuard(MutableMapping[str, Any]):
    """A fragment download's context as its progress hook sees it.

    The hook records each finished fragment as ctx["fragment_index"], the resume point
    _write_ytdl_file saves after each append. With concurrent_fragment_downloads > 1 the
    hook runs on worker threads, which finish fragments out of order and past a stalled
    one, while the main thread appends them in order. A worker's write landing between
    the main thread setting the index and saving it recorded fragments that were never
    appended, so the next run skipped them and finished a file with holes. Workers
    download from a copy of the context and the main thread sets the index before each
    append, so their writes are dropped; sequential downloads keep the stock behaviour.
    """

    def __init__(self, ctx: dict[str, Any]) -> None:
        self._ctx = ctx

    def __getitem__(self, key: str) -> Any:
        return self._ctx[key]

    def __setitem__(self, key: str, value: Any) -> None:
        downloading = getattr(_fragment_download, "ctx", None)
        if key == "fragment_index" and downloading is not None and downloading is not self._ctx:
            return
        self._ctx[key] = value

    def __delitem__(self, key: str) -> None:
        del self._ctx[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._ctx)

    def __len__(self) -> int:
        return len(self._ctx)


@patch_once
def _patch_fragment_resume_point() -> None:
    """Keep parallel fragment workers from moving the saved resume point (see _ResumePointGuard)."""
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_start = fragment_type._start_frag_download
    original_download = fragment_type._download_fragment

    @wraps(original_start)
    def start_frag_download(self: Any, ctx: dict[str, Any], info_dict: Any) -> Any:
        # The progress hook created here keeps whichever context it is given.
        return original_start(self, _ResumePointGuard(ctx), info_dict)

    @wraps(original_download)
    def download_fragment(self: Any, ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        outer = getattr(_fragment_download, "ctx", None)
        _fragment_download.ctx = ctx
        try:
            return original_download(self, ctx, *args, **kwargs)
        finally:
            _fragment_download.ctx = outer

    fragment_type._start_frag_download = start_frag_download
    fragment_type._download_fragment = download_fragment


class _FragmentOutput:
    """The file a fragment download appends to, shared by every thread of the download.

    yt-dlp closes it when a fragment gives up, to release the file before the error
    propagates. With concurrent_fragment_downloads > 1 that happens on a worker thread
    while the appending thread may still be writing earlier fragments, which then failed
    with "write to closed file". Only the appending thread closes it while fragments are
    appended; a close from another thread waits until download_and_append_fragments ends.
    A write that fails is noted, so the append does not save its fragment as done.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        # Thread running download_and_append_fragments for this file, if one is.
        self.appender: int | None = None
        self.close_deferred = False
        self.write_failed = False

    def write(self, data: Any) -> Any:
        try:
            return self._stream.write(data)
        except BaseException:
            self.write_failed = True
            raise

    def flush(self) -> None:
        try:
            self._stream.flush()
        except BaseException:
            self.write_failed = True
            raise

    def close(self) -> None:
        if self.appender is not None and self.appender != threading.get_ident():
            self.close_deferred = True
            return
        self._stream.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


# Key in the .ytdl file's extra_state: the partial file's size when the resume point was saved.
PART_SIZE_STATE_KEY = "video_dl_part_size"


def _saved_part_size(ytdl_path: str) -> int | None:
    """The size the partial file should have, by the .ytdl file; None when it is unknown.

    yt-dlp writes the .ytdl file before opening the partial file, so without one (or with an
    unreadable one, which yt-dlp restarts from) nothing was appended, as at fragment 0.
    """
    try:
        downloader = json.loads(Path(ytdl_path).read_text(encoding="utf-8"))["downloader"]
        index = downloader["current_fragment"]["index"]
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    if not index:
        return 0
    size = (downloader.get("extra_state") or {}).get(PART_SIZE_STATE_KEY)
    # Written before this patch: the size is unknown.
    return size if isinstance(size, int) and size >= 0 else None


def _trim_partial_fragment_file(downloader: Any, ctx: Mapping[str, Any]) -> None:
    """Make a fragment download's partial file match its resume point before yt-dlp resumes.

    yt-dlp resumes after the fragment its .ytdl file names and appends to the partial file as
    it is. A write that failed partway (disk full, a FAT32 drive's 4 GB limit, a dropped
    network drive) or a process killed between writing a fragment and saving the resume point
    leaves extra bytes, which the resumed file kept as a broken or repeated segment. Extra
    bytes are cut off; a file shorter than its resume point is emptied, which yt-dlp restarts.
    """
    if ctx.get("live") is True or not downloader.params.get("continuedl", True):
        return
    if downloader.params.get("_no_ytdl_file"):
        return
    part = downloader.temp_name(ctx["filename"])
    if part == "-":
        return
    try:
        size = Path(part).stat().st_size
    except OSError:
        return
    saved = _saved_part_size(downloader.ytdl_filename(ctx["filename"]))
    if saved is None or size == saved:
        return
    target = saved if size > saved else 0
    try:
        os.truncate(part, target)
    except OSError as err:
        logger.warning("Could not cut %s back to its last appended fragment: %s", part, err)
        return
    if size > saved:
        logger.warning("Discarded %d bytes of %s past its last appended fragment", size - saved, part)
    else:
        logger.warning("%s holds %d of the %d bytes its resume point saved; restarting it", part, size, saved)


@patch_once
def _patch_fragment_output() -> None:
    """Share a fragment download's output file safely between its threads (see _FragmentOutput)."""
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_prepare = fragment_type._prepare_frag_download
    original_append_all = fragment_type.download_and_append_fragments
    original_write_ytdl = fragment_type._write_ytdl_file

    @wraps(original_prepare)
    def prepare_frag_download(self: Any, ctx: dict[str, Any]) -> Any:
        _trim_partial_fragment_file(self, ctx)
        result = original_prepare(self, ctx)
        if ctx.get("dest_stream") is not None:
            ctx["dest_stream"] = _FragmentOutput(ctx["dest_stream"])
        return result

    @wraps(original_append_all)
    def download_and_append_fragments(self: Any, ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        output = ctx.get("dest_stream")
        if not isinstance(output, _FragmentOutput):
            return original_append_all(self, ctx, *args, **kwargs)
        output.appender = threading.get_ident()
        try:
            return original_append_all(self, ctx, *args, **kwargs)
        finally:
            output.appender = None
            if output.close_deferred:
                output.close()

    @wraps(original_write_ytdl)
    def write_ytdl_file(self: Any, ctx: dict[str, Any]) -> Any:
        # _append_fragment saves the resume point even when its write raised; the fragment
        # was not appended, so the next run must download it again.
        output = ctx.get("dest_stream")
        if isinstance(output, _FragmentOutput):
            if output.write_failed:
                return None
            # Called after an append, which flushed the file.
            try:
                ctx.setdefault("extra_state", {})[PART_SIZE_STATE_KEY] = os.fstat(output.fileno()).st_size
            except (OSError, ValueError):
                ctx.get("extra_state", {}).pop(PART_SIZE_STATE_KEY, None)
        return original_write_ytdl(self, ctx)

    fragment_type._prepare_frag_download = prepare_frag_download
    fragment_type.download_and_append_fragments = download_and_append_fragments
    fragment_type._write_ytdl_file = write_ytdl_file


@patch_once
def _patch_failed_responses() -> None:
    """Close the response of a failed download request once it is retried or given up.

    yt-dlp's downloaders only look at its status and leave it open, with its connection, until
    Python's garbage collector finds it. The collector may then finalize the response's file
    first, which makes closing the response fail with "I/O operation on closed file".
    """
    downloader_type = cast(Any, FileDownloader)
    original = downloader_type.report_retry

    @wraps(original)
    def report_retry(self: Any, err: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(err, HTTPError):
            # Its status and headers stay readable.
            err.response.close()
        return original(self, err, *args, **kwargs)

    downloader_type.report_retry = report_retry


@patch_once
def _patch_interrupted_reads() -> None:
    """Return the data that arrived before a connection dropped, and raise the error after it.

    yt-dlp reads files in blocks of up to 4 MB. When the connection closes within a block, its
    requests handler raises and drops the part of the block it already had, which the retry
    then downloads again. Its urllib handler returns that part, and so does this.
    """
    try:
        # Not in the third-party type stubs.
        handler_module = cast(Any, importlib.import_module("yt_dlp.networking._requests"))
    except ImportError as err:
        logger.debug("yt-dlp cannot use requests, so its responses are not patched: %s", err)
        return
    response_type = handler_module.RequestsResponseAdapter
    original = response_type.read

    @wraps(original)
    def read(self: Any, amt: int | None = None) -> bytes:
        interrupted = getattr(self, "_video_dl_interrupted", None)
        if interrupted is not None:
            raise interrupted
        try:
            return original(self, amt)
        except TransportError as err:
            # Where urllib3 collects a block; private, so it may be gone in a later version.
            received = getattr(self.fp, "_decoded_buffer", None)
            if not amt or not received:
                raise
            data = received.get(len(received))
            self._video_dl_interrupted = err
            return data

    response_type.read = read


@patch_once
def _patch_shared_request_headers() -> None:
    """Give each request its own copy of the headers it is created with.

    A download that stopped with all its data saved, but not yet marked as finished, asks for
    the bytes after the end when resumed, and the server answers HTTP 416. yt-dlp then asks for
    the whole file to compare its size, with the headers it created the first request from.
    That request had added its Range to them, so the second one failed with a 416 as well, and
    so did every retry. Pausing parallel fragments often leaves fragments in that state.
    """
    request_type = cast(Any, Request)
    original = request_type.__init__

    @wraps(original)
    def init(self: Any, url: str, data: Any = None, headers: Any = None, *args: Any, **kwargs: Any) -> None:
        if isinstance(headers, HTTPHeaderDict):
            headers = headers.copy()
        original(self, url, data, headers, *args, **kwargs)

    request_type.__init__ = init


_HLS_LIVE_WARNING = "Live HLS streams are not supported by the native downloader"


@patch_once
def _patch_hls_live_warning() -> None:
    """Drop yt-dlp's livestream warning for HLS playlists that cannot be live.

    yt-dlp guesses from the first segment's number: any playlist from its generic extractor
    whose EXT-X-MEDIA-SEQUENCE is not 0 gets the warning, though many finished videos start
    at 1. EXT-X-ENDLIST states that no segments will be added, so such a playlist is not
    live. Without that tag the stream may be live and the warning stays.
    """
    hls_type = cast(Any, HlsFD)
    original_download = hls_type.real_download

    @wraps(original_download)
    def real_download(self: Any, filename: str, info_dict: Any) -> Any:
        original_can_download = self.can_download
        original_warning = self.report_warning
        complete = False

        # real_download passes the playlist it fetched to can_download before it warns.
        def can_download(manifest: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal complete
            complete = any(line.strip() == "#EXT-X-ENDLIST" for line in manifest.splitlines())
            return original_can_download(manifest, *args, **kwargs)

        def report_warning(message: str, *args: Any, **kwargs: Any) -> None:
            if complete and message.startswith(_HLS_LIVE_WARNING):
                return
            original_warning(message, *args, **kwargs)

        self.can_download = can_download
        self.report_warning = report_warning
        try:
            return original_download(self, filename, info_dict)
        finally:
            self.can_download = original_can_download
            self.report_warning = original_warning

    hls_type.real_download = real_download
