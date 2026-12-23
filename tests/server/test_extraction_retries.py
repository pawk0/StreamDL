"""Retries of the metadata extraction while the server answers with an error."""

import io
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError

from server import engine
from server.engine import EXTRACTION_RETRIES, execute_download, extraction_retry_wait
from server.task import DownloadTask
from tests.waiting import wait_until

MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 64


class FailingSite:
    """Answers the first `failures` requests with `status`, then serves a video."""

    def __init__(self) -> None:
        self.url = ""
        self.status = 503
        self.failures = 0
        self.hits = 0


@pytest.fixture
def site():
    state = FailingSite()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.hits += 1
            if state.hits <= state.failures:
                self.send_error(state.status)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(MP4)))
            self.end_headers()
            self.wfile.write(MP4)

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        state.url = f"http://127.0.0.1:{srv.server_port}/clip.mp4"
        try:
            yield state
        finally:
            srv.shutdown()
            worker.join(timeout=2)


@pytest.fixture
def backoffs(monkeypatch):
    """Skip the backoff waits and record which retries asked for one."""
    asked: list[int] = []

    def no_wait(n: int) -> float:
        asked.append(n)
        return 0.0

    monkeypatch.setattr(engine, "retry_backoff", no_wait)
    return asked


@pytest.mark.parametrize("status", [500, 503])
def test_server_error_is_retried_with_backoff(site, backoffs, tmp_path, status):
    site.status, site.failures = status, EXTRACTION_RETRIES
    task = DownloadTask("busy", site.url, title="Busy")

    execute_download(task, str(tmp_path))

    assert task.status == "completed", task.error_message
    assert Path(task.filepath or "").read_bytes() == MP4
    assert backoffs == list(range(EXTRACTION_RETRIES))


@pytest.mark.parametrize(("status", "requests"), [(503, EXTRACTION_RETRIES + 1), (404, 2)])
def test_lasting_error_fails_the_task(site, backoffs, tmp_path, status, requests):
    site.status, site.failures = status, 100
    task = DownloadTask("down", site.url, title="Down")

    execute_download(task, str(tmp_path))

    assert task.status == "failed"
    assert str(status) in (task.error_message or "")
    assert site.hits == requests
    assert len(backoffs) == (EXTRACTION_RETRIES if status == 503 else 0)


@pytest.mark.parametrize(("flag", "status"), [("cancel_requested", "cancelled"), ("pause_requested", "pausing")])
def test_cancel_or_pause_ends_the_wait(site, monkeypatch, tmp_path, flag, status):
    monkeypatch.setattr(engine, "retry_backoff", lambda n: 600.0)
    site.failures = 100
    task = DownloadTask("held", site.url, title="Held")
    worker = threading.Thread(target=execute_download, args=(task, str(tmp_path)), daemon=True)
    worker.start()
    wait_until(lambda: task.speed == "Server error, retrying")

    started = time.monotonic()
    setattr(task, flag, True)
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert time.monotonic() - started < 5
    # The manager turns "pausing" into "paused" once the worker has returned.
    assert task.status == status
    assert task.speed != "Server error, retrying"
    assert site.hits == 1


@pytest.mark.parametrize(("retry_after", "expected"), [
    (None, 4.0), ("soon", 4.0), ("0", 4.0), ("20", 20.0), ("3600", 60.0),
])
def test_retry_wait_follows_retry_after(retry_after, expected):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    err = HTTPError(Response(io.BytesIO(), "https://example.com/v", headers, status=503))
    assert extraction_retry_wait(2, err) == expected
