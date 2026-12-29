import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast, override

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.downloader.hls import HlsFD

from server.task import DownloadTask
from server.ydl_options import build_ydl_options

# Binary, as media is: a text reply counts as a failed segment.
SEGMENT = b"\x47\x00segment"


class _Logger:
    def __init__(self):
        self.warnings = []

    def debug(self, message):
        pass

    def warning(self, message):
        self.warnings.append(message)

    def error(self, message):
        pytest.fail(message)


@pytest.mark.parametrize(
    ("sequence", "ending", "newline", "warns"),
    [
        (1, "#EXT-X-ENDLIST", "\n", False),
        (0, "#EXT-X-ENDLIST", "\r\n", False),  # yt-dlp's check also misreads a CRLF playlist's 0
        (1, "", "\n", True),
    ],
    ids=["complete", "complete-crlf", "maybe-live"],
)
def test_livestream_warning_only_for_playlists_without_an_end(tmp_path, sequence, ending, newline, warns):
    manifest = newline.join([
        "#EXTM3U", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{sequence}", "#EXTINF:1,", "0.ts", ending, "",
    ])
    responses = {"/index.m3u8": manifest.encode(), "/0.ts": SEGMENT}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            content = responses[self.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        @override
        def log_message(self, format, *args):
            pass

    log = _Logger()
    output = tmp_path / "video.mp4"
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            task = DownloadTask("hls-live", f"http://127.0.0.1:{server.server_port}/index.m3u8")
            opts = build_ydl_options(task, str(tmp_path), lambda d: None, lambda d: None)
            opts.update(proxy="", logger=log)
            with YoutubeDL(cast(Any, opts)) as ydl:
                success, _ = cast(Any, HlsFD(ydl, cast(Any, opts))).download(str(output), {
                    "id": "hls-live", "title": "HLS", "url": task.url, "ext": "mp4",
                    "protocol": "m3u8_native", "extractor_key": "Generic",
                })
        finally:
            server.shutdown()
            worker.join(timeout=2)

    assert success
    assert output.read_bytes() == SEGMENT
    assert any("Live HLS streams are not supported" in message for message in log.warnings) is warns
