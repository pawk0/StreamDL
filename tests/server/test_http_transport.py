import logging
import threading
import time
from http.cookiejar import Cookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast, override

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.networking.common import Request
from yt_dlp.networking.exceptions import HTTPError, IncompleteRead
from yt_dlp.utils.networking import HTTPHeaderDict

from server.diagnostics import (
    YtdlpLogger,
    redact_message,
    redact_url,
    summarize_cookies,
    summarize_headers,
)
from server.engine import execute_download
from server.task import DownloadTask
from server.utils import get_header
from server.ydl_options import build_ydl_options, scope_cookie_header


@pytest.fixture
def media_server():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers))
            if self.path.startswith("/limited"):
                # An anti-bot rate limit: an HTML challenge page with no Retry-After.
                self.send_response(429)
                self.send_header("Server", "ddos-guard")
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                return
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "/master.m3u8?t=redirect-secret")
                self.end_headers()
                return
            # Reproduce a server that rejects even an empty language header.
            self.send_response(403 if "Accept-Language" in self.headers else 200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.end_headers()
            self.wfile.write(b"#EXTM3U\n")

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            worker.join(timeout=2)


@pytest.mark.parametrize("path", ["/master.m3u8", "/chunk.ts", "/redirect"])
@pytest.mark.parametrize(
    ("headers", "request_headers", "expected"),
    [
        pytest.param({}, {}, None, id="default-absent"),
        pytest.param({"accept-language": ""}, {}, None, id="explicit-empty-absent"),
        pytest.param({"accept-language": "pl-PL"}, {}, "pl-PL", id="captured-preserved"),
        pytest.param({}, {"ACCEPT-LANGUAGE": "de-DE"}, "de-DE", id="extractor-override-preserved"),
    ],
)
def test_language_header_on_wire(media_server, tmp_path, path, headers, request_headers, expected):
    base, received = media_server
    opts = build_ydl_options(
        DownloadTask("wire-test", base + path), str(tmp_path), lambda d: None, lambda d: None,
        custom_headers={"Referer": base + "/player", "User-Agent": "CapturedBrowser/1.0", **headers},
    )
    opts["proxy"] = ""
    with YoutubeDL(cast(Any, opts)) as ydl:
        if expected is None:
            with ydl.urlopen(cast(Any, Request(base + path, headers=request_headers))) as response:
                assert response.status == 200
        else:
            with pytest.raises(HTTPError) as error:
                ydl.urlopen(cast(Any, Request(base + path, headers=request_headers)))
            assert error.value.status == 403
            error.value.close()
    assert received
    for _, actual in received:
        assert actual.get("Accept-Language") == expected
        assert actual["Referer"] == base + "/player"
        assert actual["Origin"] == base
        assert actual["User-Agent"] == "CapturedBrowser/1.0"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param({"Referer": "{base}/player"}, "same-origin", id="same-origin"),
        pytest.param({"Referer": "http://127.0.0.1:1/player"}, "same-site", id="other-port"),
        pytest.param({"Referer": "https://player.example.com/"}, "cross-site", id="other-site"),
        pytest.param(
            {"Referer": "{base}/player", "Origin": "https://player.example.com"}, "cross-site", id="origin-first",
        ),
        pytest.param({}, "cross-site", id="unknown-page"),
        pytest.param({"Referer": "{base}/player", "Sec-Fetch-Site": "none"}, "none", id="given-value-kept"),
    ],
)
def test_sec_fetch_site_on_wire(media_server, tmp_path, headers, expected):
    base, received = media_server
    opts = build_ydl_options(
        DownloadTask("fetch-site", base), str(tmp_path), lambda d: None, lambda d: None,
        custom_headers={name: value.format(base=base) for name, value in headers.items()},
    )
    opts["proxy"] = ""
    with YoutubeDL(cast(Any, opts)) as ydl, ydl.urlopen(base + "/master.m3u8") as response:
        assert response.status == 200
    assert [sent["Sec-Fetch-Site"] for _, sent in received] == [expected]


@pytest.mark.parametrize("handler_name", ["Requests", "Urllib"])
@pytest.mark.parametrize(
    ("hosts", "given", "expected"),
    [
        pytest.param(["127.0.0.1", "127.0.0.1"], None, ["same-origin", "same-origin"], id="same-host"),
        pytest.param(["127.0.0.1", "localhost"], None, ["same-origin", "cross-site"], id="other-site"),
        pytest.param(
            ["127.0.0.1", "localhost", "127.0.0.1"], None, ["same-origin", "cross-site", "cross-site"],
            id="back-from-other-site",
        ),
        pytest.param(["127.0.0.1", "localhost"], "none", ["none", "none"], id="given-value-kept"),
    ],
)
def test_sec_fetch_site_after_redirect(tmp_path, handler_name, hosts, given, expected):
    """Each redirect is judged too, and a redirect through another site is not forgotten."""
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            sent.append(self.headers["Sec-Fetch-Site"])
            if len(sent) < len(hosts):
                self.send_response(302)
                self.send_header("Location", f"http://{hosts[len(sent)]}:{self.server.server_port}/{len(sent)}.ts")  # pyrefly: ignore [missing-attribute] - always an HTTPServer here
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"
        opts = build_ydl_options(
            DownloadTask("redirected", base), str(tmp_path), lambda d: None, lambda d: None,
            custom_headers={"Referer": base + "/player", **({"Sec-Fetch-Site": given} if given else {})},
        )
        opts["proxy"] = ""
        try:
            with YoutubeDL(cast(Any, opts)) as ydl:
                handler = cast(Any, ydl)._request_director.handlers[handler_name]
                handler.send(Request(base + "/0.ts")).close()
        finally:
            server.shutdown()
            worker.join(timeout=2)
    assert sent == expected


@pytest.fixture
def dropping_server():
    """Serves half of the body its Content-Length promises, then closes the connection."""
    body = bytes(range(256)) * 400

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(2 * len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/clip.mp4", body
        finally:
            server.shutdown()
            worker.join(timeout=2)


@pytest.mark.parametrize("block", [1024, 70_000, 4 * 1024 * 1024], ids=["small", "partly-filled", "larger-than-body"])
def test_data_received_before_a_drop_is_returned(dropping_server, block):
    """Reading in blocks loses nothing, and the drop is still reported, however often it is read on."""
    url, body = dropping_server
    with YoutubeDL(cast(Any, {"quiet": True, "proxy": ""})) as ydl:
        handler = cast(Any, ydl)._request_director.handlers["Requests"]
        with handler.send(Request(url)) as response:
            received = b""
            while len(received) < len(body):
                received += response.read(block)
            for _ in range(2):
                with pytest.raises(IncompleteRead):
                    response.read(block)
        # A page read in one go is unusable when it is cut off.
        with handler.send(Request(url)) as response, pytest.raises(IncompleteRead):
            response.read()
    assert received == body


def test_request_does_not_share_its_headers():
    """yt-dlp adds a Range to one request, then sends another without it from the same headers."""
    headers = HTTPHeaderDict({"X-Token": "a"})
    ranged = Request("https://site.example/a.mp4", headers=headers)
    ranged.headers["Range"] = "bytes=10-"

    assert "Range" not in headers
    assert cast(Any, ranged.headers).sensitive() == {"X-Token": "a", "Range": "bytes=10-"}


def test_unpatched_empty_header_is_transmitted(media_server, tmp_path, monkeypatch):
    from yt_dlp.networking.common import RequestHandler

    base, received = media_server
    # Demonstrate why checking YoutubeDL.params alone missed the original bug.
    monkeypatch.setattr(RequestHandler, "_get_headers", cast(Any, RequestHandler)._get_headers.__wrapped__)
    opts = build_ydl_options(DownloadTask("empty-wire", base), str(tmp_path), lambda d: None, lambda d: None)
    opts["proxy"] = ""
    with YoutubeDL(cast(Any, opts)) as ydl:
        with pytest.raises(HTTPError) as error:
            ydl.urlopen(base + "/master.m3u8")
        error.value.close()
    assert received[0][1].get("Accept-Language") == ""


def test_failed_download_diagnostics(media_server, tmp_path, caplog):
    base, received = media_server
    task = DownloadTask(
        "diagnostic-task", base + "/master.m3u8?t=stream-secret", headers={
            "Accept-Language": "pl-PL", "Cookie": "session=cookie-secret",
            "Referer": base + "/player?session=referer-secret", "X-Custom": "header-secret",
        },
    )
    with caplog.at_level(logging.DEBUG, logger="video_dl"):
        execute_download(task, str(tmp_path))
    assert task.status == "failed"
    assert "HTTP 403" in caplog.text
    assert "captured headers" in caplog.text
    assert "effective headers" in caplog.text
    assert "Accept-Language=present" in caplog.text
    assert "via requests" in caplog.text or "via urllib" in caplog.text
    assert "metadata pre-extraction failed" in caplog.text
    assert "Deprecated Feature" not in caplog.text
    for secret in ("stream-secret", "cookie-secret", "referer-secret", "header-secret"):
        assert secret not in caplog.text
    assert received
    for _, actual in received:
        assert actual["Cookie"] == "session=cookie-secret"
        assert actual["Referer"] == base + "/player?session=referer-secret"
        assert actual["Origin"] == base
        assert actual["X-Custom"] == "header-secret"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:password@example.com/master.m3u8?t=secret#secret", "https://example.com/master.m3u8?<redacted>"),
        ("https://example.com/a.m3u8#secret", "https://example.com/a.m3u8"),
        ("https://example.com/stream.ts", "https://example.com/stream.ts"),
        ("http://token@127.0.0.1:8443/a.ts?sig=1", "http://127.0.0.1:8443/a.ts?<redacted>"),
        ("https://[invalid", "<invalid URL>"),
    ],
)
def test_redact_url(url, expected):
    assert redact_url(url) == expected


@pytest.mark.parametrize("message", [
    "GET https://user:password@example.com/master.m3u8?t=secret",
    "ERROR [generic] master.m3u8?t=secret&s=secret: HTTP 403",
    "[debug] ffmpeg command line: ffmpeg -headers 'Cookie: secret' -i stream",
    "[debug] ffmpeg command line: ffmpeg -cookies 'session=secret; path=/;' -i stream",
    "[debug] params: {'http_headers': {'X-Custom': 'secret'}, 'proxy': 'http://user:password@proxy'}",
])
def test_redact_message(message):
    assert "secret" not in redact_message(message)
    assert "password" not in redact_message(message)


def test_redacting_twice_keeps_the_query_marker():
    """The transport log redacts its URLs, then the logger redacts the whole line."""
    line = f"GET {redact_url('https://example.com/master.m3u8?t=secret')} via requests"
    assert line == "GET https://example.com/master.m3u8?<redacted> via requests"
    assert redact_message(line) == line


@pytest.mark.parametrize("name", ["Cookie", "Authorization", "X-Api-Key", "X-Custom"])
def test_unknown_header_values_are_redacted(name):
    assert summarize_headers({name: "secret"}) == {name: "<present>"}
    assert summarize_headers({name: ""}) == {name: "<empty>"}


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("User-Agent", "Captured/1.0", "Captured/1.0"),
        ("accept-language", "pl-PL", "pl-PL"),
        ("Retry-After", "30", "30"),
        ("Referer", "https://u:p@player.example.com/e/1?t=secret", "https://player.example.com/e/1?<redacted>"),
        ("Origin", "https://player.example.com", "https://player.example.com"),
        ("Location", "https://cdn.example.com/seg.ts?sig=secret#x", "https://cdn.example.com/seg.ts?<redacted>"),
    ],
)
def test_known_header_values_are_summarized(name, value, expected):
    assert summarize_headers({name: value}) == {name: expected}


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize("message", [
    "[debug] transport details",
    "[generic] Downloading m3u8 information",
    "[http] HTTP 200 https://example.com/master.m3u8?t=secret",
])
def test_downloader_diagnostics_require_debug(caplog, level, message):
    with caplog.at_level(level, logger="video_dl"):
        YtdlpLogger("diagnostics").debug(message)
    assert bool(caplog.records) == (level == logging.DEBUG)
    assert "secret" not in caplog.text


@pytest.mark.parametrize(("method", "level"), [("warning", logging.WARNING), ("error", logging.ERROR)])
def test_downloader_problems_remain_visible(caplog, method, level):
    with caplog.at_level(logging.INFO, logger="video_dl"):
        getattr(YtdlpLogger("problem"), method)("HTTP failure")
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == level


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("https://media.example.com/master.m3u8", {"a": "1", "b": "x=y"}, id="same-host"),
        pytest.param("https://cdn.media.example.com/seg.ts", {"a": "1", "b": "x=y"}, id="subdomain"),
        pytest.param("https://example.com/seg.ts", {}, id="parent-domain"),
        pytest.param("https://other.org/seg.ts", {}, id="other-domain"),
    ],
)
def test_cookie_header_scoped_to_download_host(url, expected):
    with YoutubeDL(cast(Any, {"quiet": True})) as ydl:
        loaded = scope_cookie_header(ydl.cookiejar, 'a=1; b="x=y"', "https://media.example.com/master.m3u8")
        assert loaded == 2
        cookies = {c.name: c.value for c in ydl.cookiejar.get_cookies_for_url(url)}
    assert cookies == expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param({"cookie": "a=1"}, "a=1", id="lowercase"),
        pytest.param({"COOKIE": "a=1", "Referer": "x"}, "a=1", id="uppercase"),
        pytest.param({"Cookie": ""}, None, id="empty"),
        pytest.param({"Cookie": "", "cookie": "b=2"}, "b=2", id="first-non-empty"),
        pytest.param(None, None, id="no-headers"),
    ],
)
def test_get_header_matches_name_case_insensitively(headers, expected):
    assert get_header(headers, "Cookie") == expected


def test_cookie_header_without_host_is_ignored():
    with YoutubeDL(cast(Any, {"quiet": True})) as ydl:
        assert scope_cookie_header(ydl.cookiejar, "a=1", "not-a-url") == 0
        assert len(ydl.cookiejar) == 0


def test_deprecated_feature_logged_once(caplog):
    with (
        caplog.at_level(logging.DEBUG, logger="video_dl"),
        YoutubeDL(cast(Any, {"logger": YtdlpLogger("deprecated")})) as ydl,
    ):
        ydl.deprecated_feature("old option")
    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.levelno for r in problems] == [logging.WARNING]


def test_retry_exhaustion_left_to_engine(caplog):
    from yt_dlp.downloader.common import FileDownloader
    from yt_dlp.utils import ContentTooShortError, DownloadError

    with (
        caplog.at_level(logging.DEBUG, logger="video_dl"),
        YoutubeDL(cast(Any, {"logger": YtdlpLogger("short")})) as ydl,
    ):
        fd = FileDownloader(ydl, cast(Any, {}))
        with pytest.raises(DownloadError):
            fd.report_retry(str(ContentTooShortError(100, 200)), 11, 10)
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]
    assert "Giving up after 10 retries" in caplog.records[0].getMessage()
    assert "\r" not in caplog.records[0].getMessage()


@pytest.mark.parametrize("method", ["debug", "warning", "error"])
def test_logged_messages_are_single_line(caplog, method):
    with caplog.at_level(logging.DEBUG, logger="video_dl"):
        getattr(YtdlpLogger("line"), method)("ERROR: \r[download] partial\nfailure")
    assert caplog.records[0].getMessage() == "Task line yt-dlp: ERROR: [download] partial failure"


def _cookie(name: str, expires: float | None, domain: str = "127.0.0.1", value: str = "cookie-secret") -> Cookie:
    return Cookie(
        version=0, name=name, value=value, port=None, port_specified=False,
        domain=domain, domain_specified=False, domain_initial_dot=False,
        path="/", path_specified=True, secure=False, expires=None if expires is None else int(expires),
        discard=expires is None, comment=None, comment_url=None, rest={},
    )


@pytest.mark.parametrize(
    ("cookies", "expected"),
    [
        pytest.param([], "[]", id="none"),
        pytest.param([_cookie("sid", None)], "[sid session]", id="session-cookie"),
        pytest.param(
            [_cookie("__ddg8_", 1_412), _cookie("__ddg1_", 1_000 + 31_536_000)],
            "[__ddg1_ 31536000s, __ddg8_ 412s]", id="sorted-with-lifetimes",
        ),
        pytest.param([_cookie("old", 900)], "[old 0s]", id="past-expiry-clamped"),
        pytest.param([_cookie("bad\r\nname x", None)], "[bad??name?x session]", id="unsafe-characters"),
        pytest.param([_cookie("n" * 100, None)], f"[{'n' * 64} session]", id="long-name-truncated"),
    ],
)
def test_summarize_cookies(cookies, expected):
    summary = summarize_cookies(cookies, now=1_000)
    assert summary == expected
    assert "cookie-secret" not in summary


def test_rate_limit_warning_names_sent_cookies(media_server, tmp_path, caplog):
    base, received = media_server
    opts = build_ydl_options(DownloadTask("cookie-log", base), str(tmp_path), lambda d: None, lambda d: None)
    opts["proxy"] = ""
    opts["logger"] = YtdlpLogger("cookie-log")
    now = time.time()
    with YoutubeDL(cast(Any, opts)) as ydl:
        ydl.cookiejar.set_cookie(_cookie("__ddg1_", now + 31_536_000))
        ydl.cookiejar.set_cookie(_cookie("__ddg8_", now + 600))
        ydl.cookiejar.set_cookie(_cookie("__ddg9_", now - 60))
        ydl.cookiejar.set_cookie(_cookie("other_host", now + 600, domain="other.example"))
        with caplog.at_level(logging.DEBUG, logger="video_dl"), pytest.raises(HTTPError) as error:
            ydl.urlopen(base + "/limited/seg326.ts")
        error.value.close()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "HTTP 429" in warnings[0]
    assert "cookies=[__ddg1_ " in warnings[0]
    assert ", __ddg8_ " in warnings[0]
    # Expired and other hosts' cookies are not sent, so the log leaves them out too.
    for absent in ("__ddg9_", "other_host", "cookie-secret"):
        assert absent not in caplog.text
    assert "cookies=[__ddg1_ " in caplog.text.split("HTTP 429")[0]
    assert "__ddg9_" not in received[0][1].get("Cookie", "")
