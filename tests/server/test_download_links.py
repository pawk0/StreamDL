"""Files a site's own download buttons offer: signed get_file URLs served only with the session cookies."""

import http.server
import threading
from collections.abc import Iterator
from http.cookies import SimpleCookie
from pathlib import Path
from typing import override

import pytest

from server.engine import execute_download
from server.patches import apply_ytdlp_patches
from server.task import DownloadTask

FAKE_MP4 = (b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256)[:256]
SESSION = {"PHPSESSID": "sess1", "acct_token": "acct2", "member_id": "member3"}
LINK_PATH = (
    "/get_file/3/6fd27f54bbe80d25959dff623ec43a14/56000/56297/56297_720p.mp4/"
    "?v-acctoken=wIKGA2&download=true&download_filename=sample-clip_720p.mp4"
)


def setup_module():
    apply_ytdlp_patches()


class SignedFileServer:
    """Answers LINK_PATH like a site's get_file: with the session cookies it redirects to the
    file, which is sent as an attachment; without them it sends the login page."""

    def __init__(self):
        self.cookies_seen: list[dict[str, str]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def respond(handler, send_body):  # noqa: N805 - handler keeps the enclosing server's state in reach
                if handler.path.startswith("/get_file/"):
                    jar = SimpleCookie(handler.headers.get("Cookie", ""))
                    cookies = {name: morsel.value for name, morsel in jar.items()}
                    outer.cookies_seen.append(cookies)
                    if all(cookies.get(k) == v for k, v in SESSION.items()):
                        handler.send_response(302)
                        handler.send_header("Location", "/remote_control.php?file=56297_720p.mp4&cv=1")
                    else:
                        handler.send_response(302)
                        handler.send_header("Location", "/login/")
                    handler.end_headers()
                elif handler.path.startswith("/remote_control.php"):
                    handler.send_response(200)
                    handler.send_header("Content-Type", "video/mp4")
                    handler.send_header("Content-Length", str(len(FAKE_MP4)))
                    handler.send_header("Content-Disposition", 'attachment; filename="sample-clip_720p.mp4"')
                    handler.end_headers()
                    if send_body:
                        handler.wfile.write(FAKE_MP4)
                else:
                    body = b"<html><body><form>Log in</form></body></html>"
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/html; charset=utf-8")
                    handler.send_header("Content-Length", str(len(body)))
                    handler.end_headers()
                    if send_body:
                        handler.wfile.write(body)

            def do_GET(handler):  # noqa: N805 - handler keeps the enclosing server's state in reach
                handler.respond(True)

            def do_HEAD(handler):  # noqa: N805 - handler keeps the enclosing server's state in reach
                handler.respond(False)

            @override
            def log_message(handler, format, *args):  # noqa: N805 - handler keeps the enclosing server's state in reach
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def link(self) -> str:
        return f"http://127.0.0.1:{self.port}{LINK_PATH}"


@pytest.fixture
def site() -> Iterator[SignedFileServer]:
    server = SignedFileServer()
    server.thread.start()
    yield server
    server.httpd.shutdown()
    server.httpd.server_close()


def run(url: str, tmp_path: Path, headers: dict[str, str]) -> DownloadTask:
    task = DownloadTask(task_id="link_task", url=url, title="Sample clip", headers=headers)
    download_dir = tmp_path / "downloads"
    download_dir.mkdir(parents=True, exist_ok=True)
    execute_download(task, download_dir=str(download_dir))
    return task


def test_download_link_with_session_cookies_completes(site, tmp_path):
    cookie = "; ".join(f"{k}={v}" for k, v in SESSION.items())
    task = run(site.link, tmp_path, {"Cookie": cookie, "Referer": "https://www.example.com/video/sample-clip"})

    assert task.status == "completed"
    assert task.filepath is not None
    assert Path(task.filepath).name == "Sample clip.mp4"
    assert Path(task.filepath).read_bytes() == FAKE_MP4
    assert site.cookies_seen
    assert all(seen == SESSION for seen in site.cookies_seen)


def test_download_link_without_session_fails(site, tmp_path):
    task = run(site.link, tmp_path, {"Referer": "https://www.example.com/video/sample-clip"})

    assert task.status == "failed"
    assert task.filepath is None
    assert site.cookies_seen == [{}] * len(site.cookies_seen)
    assert not list((tmp_path / "downloads").glob("*.mp4"))
