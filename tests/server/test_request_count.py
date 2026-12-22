"""How many requests size lookups and downloads send to a media host."""

import http.server
import threading
from collections.abc import Iterator
from typing import cast, override

import pytest

from server.config import load_settings
from server.engine import _ignore_hook, _task_ydl_options, execute_download, open_ydl, probe_download_size
from server.task import DownloadTask

HLS = "application/vnd.apple.mpegurl"
VIDEO = b"\0\0\0\x18ftypmp42" + b"\0" * 5000
MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=1280x720\nmedia.m3u8\n"
LIVE = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\ns0.ts\n"
VOD = LIVE + b"#EXT-X-ENDLIST\n"

RESPONSES = {
    "/video.mp4": ("video/mp4", VIDEO),
    "/page": ("text/html", b'<html><title>Clip</title><video src="/video.mp4"></video></html>'),
    "/nothing": ("text/html", b"<html><title>No player here</title></html>"),
    "/master.m3u8": (HLS, MASTER),
    "/media.m3u8": (HLS, VOD),
    "/plain.m3u8": ("text/plain", VOD),
    "/live.m3u8": (HLS, LIVE),
    "/mislabelled.m3u8": ("video/mp4", VIDEO),
    "/s0.ts": ("video/mp2t", b"\x47" + b"\xff" * 187),
}
REDIRECTS = {"/moved": "/media.m3u8"}


class MediaHost(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[str] = []

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(http.server.BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        cast(MediaHost, self.server).requests.append(f"{self.command} {self.path}")
        if self.path in REDIRECTS:
            self.send_response(302)
            self.send_header("Location", REDIRECTS[self.path])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path not in RESPONSES:
            self.send_error(404)
            return
        content_type, body = RESPONSES[self.path]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    do_HEAD = do_GET  # noqa: N815 - name set by BaseHTTPRequestHandler


@pytest.fixture
def host() -> Iterator[MediaHost]:
    server = MediaHost()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        # The extraction's GET already told the length.
        ("/video.mp4", ["GET /video.mp4"]),
        # Only the page was requested, so the file's length still needs a HEAD.
        ("/page", ["GET /page", "HEAD /video.mp4"]),
        ("/master.m3u8", ["GET /master.m3u8", "GET /media.m3u8"]),
        ("/media.m3u8", ["GET /media.m3u8"]),
        ("/plain.m3u8", ["GET /plain.m3u8"]),
        ("/moved", ["GET /moved", "GET /media.m3u8"]),
        # A live playlist changes, so it is requested each time.
        ("/live.m3u8", ["GET /live.m3u8"] * 3),
    ],
)
def test_size_lookup_requests(isolated_env, host, path, expected):
    estimate = probe_download_size(DownloadTask("probe", host.base + path))

    assert host.requests == expected
    if path in ("/video.mp4", "/page"):
        assert estimate is not None
        assert (estimate.download, estimate.kind) == (len(VIDEO), "measured")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/video.mp4", ["GET /video.mp4"] * 2),
        ("/master.m3u8", ["GET /master.m3u8", "GET /media.m3u8", "GET /s0.ts"]),
        ("/media.m3u8", ["GET /media.m3u8", "GET /s0.ts"]),
    ],
)
def test_download_requests(isolated_env, host, monkeypatch, path, expected):
    # The served segment is no real video, so skip ffmpeg's container fix-up.
    monkeypatch.setattr("yt_dlp.YoutubeDL.post_process", lambda self, filename, info, files_to_move=None: info)
    execute_download(DownloadTask("download", host.base + path), str(isolated_env["download_dir"]))

    assert host.requests == expected


def test_each_run_requests_a_playlist_afresh(isolated_env, host):
    for _ in range(2):
        probe_download_size(DownloadTask("probe", f"{host.base}/media.m3u8"))

    assert host.requests == ["GET /media.m3u8"] * 2


def test_video_behind_a_playlist_url_keeps_its_first_bytes(isolated_env, host):
    task = DownloadTask("video", f"{host.base}/mislabelled.m3u8")
    opts = _task_ydl_options(task, load_settings(), str(isolated_env["download_dir"]), {}, _ignore_hook, _ignore_hook)
    with open_ydl(opts, task.url, {}) as ydl:
        response = ydl.urlopen(task.url)
        assert response.read(4) + response.read() == VIDEO
        response.close()


@pytest.mark.parametrize("path", ["/missing.mp4", "/nothing"])
def test_permanent_failure_is_requested_once(isolated_env, host, path):
    task = DownloadTask("gone", host.base + path)
    execute_download(task, str(isolated_env["download_dir"]))

    assert task.status == "failed"
    assert host.requests == [f"GET {path}"]
