"""Local media for tests that run the real yt-dlp: a loopback file server and hook wrappers."""

import functools
import http.server
import os
import shutil
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import override

import pytest

# GitHub Actions installs ffmpeg, so there a missing one fails these tests instead of skipping them.
needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")) and not os.environ.get("GITHUB_ACTIONS"),
    reason="needs ffmpeg and ffprobe",
)

VIDEO_INPUT = ("-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10")
AUDIO_INPUT = ("-f", "lavfi", "-i", "sine=duration=2")
# Each source needs a different post-processing step: a merge, an HLS remux, an MP3 conversion.
MEDIA_ARGS = {
    "dash.mpd": (*VIDEO_INPUT, *AUDIO_INPUT, "-map", "0:v", "-map", "1:a",
                 "-c:v", "mpeg4", "-c:a", "aac", "-f", "dash", "-seg_duration", "1"),
    "hls.m3u8": (*VIDEO_INPUT, *AUDIO_INPUT, "-c:v", "mpeg2video", "-c:a", "aac",
                 "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod"),
    "song.m4a": (*AUDIO_INPUT, "-c:a", "aac"),
}


@contextmanager
def serve_directory(directory: Path) -> Generator[str]:
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        @override
        def log_message(self, format, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(directory))
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def wrap_hooks(monkeypatch, on_progress=None, on_postprocess=None) -> None:
    """Run extra callbacks before the engine's own yt-dlp hooks."""
    from server.ydl_options import build_ydl_options

    def options(**kwargs):
        opts = build_ydl_options(**kwargs)
        progress, postprocess = opts["progress_hooks"][0], opts["postprocessor_hooks"][0]

        def progress_hook(d):
            if on_progress:
                on_progress(d)
            progress(d)

        def postprocessor_hook(d):
            if on_postprocess:
                on_postprocess(d)
            postprocess(d)

        opts["progress_hooks"] = [progress_hook]
        opts["postprocessor_hooks"] = [postprocessor_hook]
        return opts

    monkeypatch.setattr("server.ydl_options.build_ydl_options", options)
