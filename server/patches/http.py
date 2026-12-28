"""yt-dlp patches for the requests it sends and the responses it reads (applied by server/patches/__init__.py)."""

import importlib
import logging
import time
import urllib.parse
from functools import wraps
from typing import Any, cast

import yt_dlp
from yt_dlp.downloader.common import FileDownloader
from yt_dlp.networking import _urllib
from yt_dlp.networking.common import Request, RequestHandler, Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils.networking import HTTPHeaderDict

from server.diagnostics import redact_url, summarize_cookies, summarize_headers
from server.diskspace import error_chain
from server.patches.once import patch_once
from server.ratelimit import REQUEST_GATE_PARAM, RequestGate
from server.utils import fetch_site, get_header

logger = logging.getLogger("video_dl.patches")


# Set on an HTTPError whose request was redirected to a different path before it failed.
_REDIRECTED_ATTR = "_video_dl_redirected"


def _led_elsewhere(requested: str, answered: str) -> bool:
    """Whether a redirect ended at a different path; another host or scheme alone is routine."""
    def path(url: str) -> str:
        return urllib.parse.unquote(urllib.parse.urlsplit(url).path).rstrip("/")

    try:
        return path(requested) != path(answered)
    except ValueError:
        return False


def find_refused_redirect(err: BaseException) -> HTTPError | None:
    """The HTTP 4xx error behind `err` that came from a different address than the one requested.

    Sites answer an expired or refused stream link this way, with a redirect to a placeholder.
    An HTTP 429 is left out: it asks to slow down and says nothing about the link.
    """
    return next((
        e for e in error_chain(err)
        if isinstance(e, HTTPError) and 400 <= e.status < 500 and e.status != 429
        and getattr(e, _REDIRECTED_ATTR, False)
    ), None)


def _request_url(req: object) -> str | None:
    """The URL of a request YoutubeDL.urlopen accepts: a str, a yt-dlp or a urllib Request."""
    if isinstance(req, str):
        return req
    url = getattr(req, "url", None) or getattr(req, "full_url", None)
    return url if isinstance(url, str) else None


@patch_once
def patch_request_gate() -> None:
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
def patch_http_headers() -> None:
    """Finish the headers of each request after yt-dlp merges all defaults, and log requests.

    An empty Accept-Language is left out, and the default Sec-Fetch-Site is replaced by what a
    browser sends from the request's Origin or Referer to its host. A playlist and its segments
    can be on different hosts, so this cannot be decided once for the whole download.
    """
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
            elif name.lower() == "sec-fetch-site" and headers[name] == "cross-site":
                initiator = get_header(headers, "Origin") or get_header(headers, "Referer")
                headers[name] = fetch_site(request.url, initiator) or headers[name]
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
            setattr(exc, _REDIRECTED_ATTR, _led_elsewhere(request.url, exc.response.url))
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


# From the closest relation between a page and the address it requests to the most distant.
_FETCH_SITES = ("same-origin", "same-site", "cross-site")


def _downgrade_fetch_site(headers: Any, url: str) -> None:
    """Correct the Sec-Fetch-Site copied from the request that was redirected to `url`.

    As in a browser it only ever becomes more distant, so a redirect through another site and
    back stays "cross-site". Any other value was set on purpose and is kept.
    """
    name = next((name for name in headers if name.lower() == "sec-fetch-site"), None)
    if name is None or headers[name] not in _FETCH_SITES:
        return
    site = fetch_site(url, get_header(headers, "Origin") or get_header(headers, "Referer"))
    if site is not None:
        headers[name] = max(headers[name], site, key=_FETCH_SITES.index)


@patch_once
def patch_redirected_fetch_site() -> None:
    """Work out Sec-Fetch-Site again for each redirect a request follows.

    yt-dlp's requests and urllib handlers send the first request's headers to every address they
    are redirected to. curl_cffi follows redirects inside libcurl, out of reach.
    """
    redirect_type = cast(Any, _urllib.RedirectHandler)
    original_redirect = redirect_type.redirect_request

    @wraps(original_redirect)
    def redirect_request(self: Any, *args: Any, **kwargs: Any) -> Any:
        redirected = original_redirect(self, *args, **kwargs)
        _downgrade_fetch_site(redirected.headers, redirected.full_url)
        return redirected

    redirect_type.redirect_request = redirect_request

    try:
        # Not in the third-party type stubs.
        handler_module = cast(Any, importlib.import_module("yt_dlp.networking._requests"))
    except ImportError as err:
        logger.debug("yt-dlp cannot use requests, so its redirects are not patched: %s", err)
        return
    session_type = handler_module.RequestsSession
    original_rebuild = session_type.rebuild_method

    @wraps(original_rebuild)
    def rebuild_method(self: Any, prepared_request: Any, response: Any) -> None:
        # Also puts the redirect's address in its final form.
        original_rebuild(self, prepared_request, response)
        _downgrade_fetch_site(prepared_request.headers, prepared_request.url)

    session_type.rebuild_method = rebuild_method


@patch_once
def patch_failed_responses() -> None:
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
def patch_interrupted_reads() -> None:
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
def patch_shared_request_headers() -> None:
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
