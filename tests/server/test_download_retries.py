import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from server import engine
from server.engine import (
    DOWNLOAD_RETRIES,
    build_ydl_options,
    execute_download,
    retry_backoff,
)
from server.task import DownloadTask

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB
CUT_AT = 245760


@pytest.fixture
def truncating_server():
    """Serve a media file whose first full-length response is cut short, like a flaky CDN."""
    ranges: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            range_header = self.headers.get("Range")
            ranges.append(range_header)
            match = re.fullmatch(r"bytes=(\d+)-", range_header or "")
            start = int(match.group(1)) if match else 0
            if start:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(PAYLOAD) - start))
            self.end_headers()
            # Responses from offset zero close the connection after CUT_AT bytes.
            self.wfile.write(PAYLOAD[start:] if start else PAYLOAD[:CUT_AT])

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}", ranges
        finally:
            srv.shutdown()
            worker.join(timeout=2)


def test_build_ydl_options_enables_retries(tmp_path):
    opts = build_ydl_options(DownloadTask("retry-opts", "https://example.com/v.mp4"), str(tmp_path), lambda d: None, lambda d: None)
    assert opts["retries"] == DOWNLOAD_RETRIES
    assert opts["fragment_retries"] == DOWNLOAD_RETRIES
    assert opts["continuedl"] is True
    assert opts["retry_sleep_functions"]["http"] is retry_backoff
    assert opts["retry_sleep_functions"]["fragment"] is retry_backoff


@pytest.mark.parametrize(("attempt", "expected"), [(0, 1.0), (1, 2.0), (3, 8.0), (4, 16.0), (5, 30.0), (20, 30.0)])
def test_retry_backoff(attempt, expected):
    assert retry_backoff(attempt) == expected


def test_truncated_response_resumes(truncating_server, tmp_path, monkeypatch):
    base, ranges = truncating_server
    monkeypatch.setattr(engine, "retry_backoff", lambda n: 0)
    task = DownloadTask("retry-task", base + "/video.mp4", title="Retry Video")

    execute_download(task, str(tmp_path))

    assert task.status == "completed", task.error_message
    assert task.progress == 100.0
    assert task.filepath is not None
    with open(task.filepath, "rb") as f:
        assert f.read() == PAYLOAD
    # The resume offset is however many bytes reached the client before the cut,
    # which varies by OS socket buffering, so only require a mid-file resume.
    offsets = [int(m.group(1)) for r in ranges if r and (m := re.fullmatch(r"bytes=(\d+)-", r))]
    assert any(0 < offset <= CUT_AT for offset in offsets), ranges
