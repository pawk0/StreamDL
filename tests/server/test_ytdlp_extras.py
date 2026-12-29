"""The optional yt-dlp packages pyproject.toml asks for are installed and usable."""

import platform
import sys
from typing import Any, cast

import pytest
import yt_dlp_ejs
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube.jsc._builtin import vendor
from yt_dlp.utils._jsruntime import DenoJsRuntime

from server.task import DownloadTask
from server.ydl_options import build_ydl_options


def test_every_request_handler_trusts_the_system_certificates(isolated_env):
    """The certifi package yt-dlp would otherwise use lacks certificates added to this computer."""
    task = DownloadTask("certs", "https://site.example/a.mp4")
    opts = build_ydl_options(task, "downloads", lambda _d: None, lambda _d: None)
    with YoutubeDL(cast(Any, opts)) as ydl:
        # Copied, because closing the YoutubeDL clears it.
        handlers = dict(cast(Any, ydl)._request_director.handlers)

    # Requests reuses connections; Urllib opens one for every request.
    assert {"Requests", "Urllib"} <= handlers.keys()
    assert all(handler.prefer_system_certs for handler in handlers.values())


@pytest.mark.skipif(
    sys.platform == "win32" and platform.machine() != "AMD64", reason="Deno has no build for Windows on ARM",
)
def test_youtube_scripts_can_run():
    """yt-dlp needs a supported Deno and the script version it was released with."""
    info = DenoJsRuntime().info
    assert info is not None
    assert info.supported
    # yt-dlp accepts a different patch release.
    assert yt_dlp_ejs.version.split(".")[:2] == vendor.VERSION.split(".")[:2]
