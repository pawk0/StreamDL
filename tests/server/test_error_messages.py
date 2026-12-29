import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast, override

import pytest
import yt_dlp
from yt_dlp.utils import DownloadError

from server import engine, ydl_options
from server.diagnostics import console_safe, strip_terminal_codes
from server.engine import execute_download
from server.task import DownloadCancelledError, DownloadPausedError, DownloadTask
from server.ydl_options import build_ydl_options
from tests.ydl_fakes import ReplaysExtraction

COLORED_ERROR = (
    "\x1b[0;31mERROR:\x1b[0m [download] Got error: Remote end closed connection without response. "
    "Giving up after 10 retries"
)
PLAIN_ERROR = (
    "ERROR: [download] Got error: Remote end closed connection without response. Giving up after 10 retries"
)


@pytest.mark.parametrize(("message", "expected"), [
    (COLORED_ERROR, PLAIN_ERROR),
    ("\x1b[1;33mWARNING:\x1b[0m slow", "WARNING: slow"),
    ("\x1b[2K\x1b[1Gline", "line"),
    ("\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\", "link"),
    ("\x1b]0;title\x07text", "text"),
    ("no codes [0;31m here", "no codes [0;31m here"),
    ("", ""),
])
def test_strip_terminal_codes(message, expected):
    assert strip_terminal_codes(message) == expected


def test_console_safe_strips_terminal_codes():
    assert console_safe(COLORED_ERROR) == PLAIN_ERROR


def test_ydl_options_disable_colors_in_raised_errors(tmp_path):
    opts = build_ydl_options(DownloadTask("color-opts", "https://example.com/v.mp4"), str(tmp_path), lambda d: None, lambda d: None)
    assert opts["color"] == "never"

    # yt-dlp would color the "ERROR:" prefix of the raised message if colors were on.
    with yt_dlp.YoutubeDL(cast(Any, {**opts, "color": "always"})) as ydl, pytest.raises(DownloadError) as colored:
        ydl.report_error("boom")
    assert "\x1b[" in str(colored.value)

    with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl, pytest.raises(DownloadError) as plain:
        ydl.report_error("boom")
    assert str(plain.value) == "ERROR: boom"


class ColoredErrorYDL(ReplaysExtraction):
    def __init__(self, opts: dict[str, Any]):
        self.params = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        if download:
            raise DownloadError(COLORED_ERROR)


def test_failed_task_error_message_has_no_terminal_codes(monkeypatch, tmp_path):
    monkeypatch.setattr(ydl_options.yt_dlp, "YoutubeDL", ColoredErrorYDL)
    task = DownloadTask("colored-error", "https://example.com/v.mp4", title="Colored Error")

    execute_download(task, str(tmp_path), resolver=lambda url, headers: None)

    assert task.status == "failed"
    assert task.error_message == PLAIN_ERROR


@pytest.mark.parametrize(("path", "explained"), [
    ("/hls/signed/master.m3u8", True),
    ("/moved/master.m3u8", False),
    ("/limited/master.m3u8", False),
    ("/gone/master.m3u8", False),
], ids=["redirected-to-placeholder", "only-a-slash-added", "rate-limited", "plain-404"])
def test_refused_link_is_explained(tmp_path, path, explained):
    """A link redirected to another path that fails is told apart from a plain HTTP error."""
    redirects = {
        "/hls/signed/master.m3u8": "/na.mp4/master.m3u8",
        "/moved/master.m3u8": "/moved/master.m3u8/",
        "/limited/master.m3u8": "/busy",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[self.path])
                self.end_headers()
                return
            self.send_response(429 if self.path == "/busy" else 404)
            self.send_header("Retry-After", "0")
            self.end_headers()

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            task = DownloadTask("refused", f"http://127.0.0.1:{server.server_port}{path}", title="Refused")
            execute_download(task, str(tmp_path))
        finally:
            server.shutdown()
            worker.join(timeout=2)

    assert task.status == "failed"
    message = task.error_message or ""
    assert ("redirected the request to a different address" in message) is explained
    assert ("429" if "limited" in path else "404") in message


def _fail_downloads_with(monkeypatch, err):
    def fail(*_args):
        raise err

    monkeypatch.setattr(engine._DownloadJob, "run_with_tls_fallback", fail)


@pytest.mark.manual_dispatch
@pytest.mark.parametrize("reply", ["Stream cancelled by user", "Stream paused by user"])
def test_server_text_does_not_pass_for_a_user_request(monkeypatch, manager, tmp_path, reply):
    _fail_downloads_with(monkeypatch, DownloadError(f"The server sent a text response instead of the video: {reply!r}"))
    task = manager.add_task("https://example.com/v.mp4", "Clip")
    partial = tmp_path / "downloads" / "Clip.mp4.part"
    partial.write_bytes(b"data")
    task.track(str(partial))
    manager._execute_download(task)

    assert task.status == "failed"
    assert reply in task.error_message
    assert partial.exists()


@pytest.mark.manual_dispatch
@pytest.mark.parametrize(("stop", "reported"), [
    (DownloadCancelledError("stop"), "cancelled"),
    (DownloadPausedError("stop"), "pausing"),
])
def test_wrapped_stop_is_not_a_failure(monkeypatch, tmp_path, stop, reported):
    # yt-dlp may wrap what a hook raises in a DownloadError.
    _fail_downloads_with(monkeypatch, DownloadError("ERROR: stop", cast(Any, (type(stop), stop, None))))
    reports = []

    def report_status(_task, status, _message):
        reports.append(status)
        return True

    execute_download(DownloadTask("wrapped", "https://example.com/v.mp4"), str(tmp_path), report_status=report_status)
    assert reports == ["downloading", reported]
