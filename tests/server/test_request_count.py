"""How many requests size lookups and downloads send to a media host."""

import http.server
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import cast, override

import pytest

from server.config import load_settings, save_settings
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
        self.cookies: list[str | None] = []
        self.responses = dict(RESPONSES)
        # Paths whose next response is cut off halfway, after which they are gone.
        self.dies_midway: set[str] = set()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(http.server.BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        host = cast(MediaHost, self.server)
        host.cookies.append(self.headers.get("Cookie"))
        host.requests.append(f"{self.command} {self.path}")
        if self.path in REDIRECTS:
            self.send_response(302)
            self.send_header("Location", REDIRECTS[self.path])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path not in host.responses:
            self.send_error(404)
            return
        content_type, body = host.responses[self.path]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "seen=1; Path=/")
        self.end_headers()
        if self.command == "GET":
            if self.path in host.dies_midway:
                del host.responses[self.path]
                body = body[:len(body) // 2]
                self.close_connection = True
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
    monkeypatch.setattr("yt_dlp.postprocessor.ffmpeg.FFmpegFixupM3u8PP.run", lambda self, info: ([], info))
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


@pytest.fixture
def looked_up(isolated_env, host, monkeypatch):
    """Look a path up as a queued task's size probe does; the host's request log starts empty after it."""
    monkeypatch.setattr("yt_dlp.postprocessor.ffmpeg.FFmpegFixupM3u8PP.run", lambda self, info: ([], info))

    def look_up(path: str) -> DownloadTask:
        task = DownloadTask("queued", host.base + path)
        probe_download_size(task)
        assert task.recent_lookup is not None
        host.requests.clear()
        host.cookies.clear()
        return task

    return look_up


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/video.mp4", ["GET /video.mp4"]),
        ("/page", ["GET /video.mp4"]),
        ("/master.m3u8", ["GET /s0.ts"]),
        ("/live.m3u8", ["GET /live.m3u8", "GET /s0.ts"]),
    ],
)
def test_download_starts_from_a_recent_lookup(isolated_env, host, looked_up, path, expected):
    task = looked_up(path)
    if path == "/live.m3u8":
        # Only the first request matters here: yt-dlp hands live streams to ffmpeg.
        expected = expected[:1]
    execute_download(task, str(isolated_env["download_dir"]))

    assert host.requests[:len(expected)] == expected
    if path != "/live.m3u8":
        assert (task.status, task.error_message) == ("completed", None)
        assert host.requests == expected
        # The session the lookup opened carries over.
        assert host.cookies[0] == "seen=1"
    assert task.recent_lookup is None


@pytest.mark.parametrize("reply", [None, ("text/plain", b"link expired")])
def test_refused_lookup_link_is_looked_up_again(isolated_env, host, looked_up, reply):
    task = looked_up("/page")
    del host.responses["/video.mp4"]
    if reply:
        host.responses["/video.mp4"] = reply
    host.responses["/new.mp4"] = ("video/mp4", VIDEO)
    host.responses["/page"] = ("text/html", b'<html><title>Clip</title><video src="/new.mp4"></video></html>')
    execute_download(task, str(isolated_env["download_dir"]))

    assert (task.status, task.error_message) == ("completed", None)
    assert host.requests == ["GET /video.mp4", "GET /page", "GET /new.mp4"]


def _hls_page(host: MediaHost, name: str, segments: int, available: int) -> bytes:
    """Serve a page playing the `name` stream, with only its first `available` segments still up."""
    entries = "".join(f"#EXTINF:4,\n/{name}{index}.ts\n" for index in range(segments))
    playlist = f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n{entries}#EXT-X-ENDLIST\n"
    host.responses[f"/{name}.m3u8"] = (HLS, playlist.encode())
    for index in range(available):
        host.responses[f"/{name}{index}.ts"] = ("video/mp2t", b"\x47\0" + f"{name}{index}".encode() * 200)
    page = f'<html><title>Clip</title><video><source src="/{name}.m3u8" type="application/x-mpegURL"></video></html>'
    host.responses["/page"] = ("text/html", page.encode())
    return b"".join(host.responses[f"/{name}{index}.ts"][1] for index in range(available))


@pytest.mark.parametrize("dies_midway", [False, True])
def test_dead_lookup_link_gives_way_to_the_resolvers_fresh_one(isolated_env, host, monkeypatch, dies_midway):
    monkeypatch.setattr("server.engine.retry_backoff", lambda n: 0.0)
    links = {"now": "/old.mp4"}

    def resolver(url: str, headers: dict[str, str] | None) -> tuple[str, dict[str, str]]:
        return host.base + links["now"], {}

    host.responses["/old.mp4"] = ("video/mp4", VIDEO)
    task = DownloadTask("dead-link", f"{host.base}/embed/abc")
    probe_download_size(task, resolver)

    links["now"] = "/new.mp4"
    other_encode = VIDEO[:20] + b"\1" * 5000
    host.responses["/new.mp4"] = ("video/mp4", other_encode)
    if dies_midway:
        host.dies_midway.add("/old.mp4")
    else:
        del host.responses["/old.mp4"]
    execute_download(task, str(isolated_env["download_dir"]), resolver)

    assert (task.status, task.error_message) == ("completed", None)
    assert task.filepath is not None
    # Never the start of the old file joined to the rest of the new one.
    assert Path(task.filepath).read_bytes() == other_encode


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("saved", [0, 2])
def test_dead_lookup_playlist_never_mixes_streams(isolated_env, host, looked_up, monkeypatch, saved, threads):
    monkeypatch.setattr("server.engine.retry_backoff", lambda n: 0.0)
    save_settings({"concurrent_fragment_downloads": threads})
    _hls_page(host, "old", segments=4, available=saved)
    task = looked_up("/page")
    fresh = _hls_page(host, "new", segments=4, available=4)
    execute_download(task, str(isolated_env["download_dir"]))

    assert (task.status, task.error_message) == ("completed", None)
    assert task.filepath is not None
    assert Path(task.filepath).read_bytes() == fresh


@pytest.mark.parametrize("threads", [1, 4])
def test_reused_playlist_downloads_every_segment(isolated_env, host, looked_up, threads):
    save_settings({"concurrent_fragment_downloads": threads})
    content = _hls_page(host, "seg", segments=12, available=12)
    task = looked_up("/page")
    execute_download(task, str(isolated_env["download_dir"]))

    assert (task.status, task.error_message) == ("completed", None)
    assert task.filepath is not None
    assert Path(task.filepath).read_bytes() == content


@pytest.mark.parametrize("change", ["expired", "tls_mode", "retry"])
def test_unusable_lookup_is_not_reused(isolated_env, host, looked_up, monkeypatch, change):
    task = looked_up("/page")
    if change == "expired":
        monkeypatch.setattr("server.recent_lookup.MAX_AGE_SECONDS", -1.0)
    elif change == "tls_mode":
        save_settings({"tls_mode": "strict"})
    else:
        task.reset_for_retry()
    execute_download(task, str(isolated_env["download_dir"]))

    assert task.status == "completed"
    assert host.requests == ["GET /page", "GET /video.mp4"]


@pytest.mark.manual_dispatch
def test_dispatcher_frees_expired_lookups(manager, looked_up, monkeypatch):
    task = looked_up("/video.mp4")
    manager.tasks[task.id] = task
    manager._drop_expired_lookups_locked()
    assert task.recent_lookup is not None

    monkeypatch.setattr("server.recent_lookup.MAX_AGE_SECONDS", -1.0)
    manager._drop_expired_lookups_locked()
    assert task.recent_lookup is None
