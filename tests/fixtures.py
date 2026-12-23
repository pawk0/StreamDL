import json
import logging
import subprocess
import time
from collections import OrderedDict, deque
from pathlib import Path
from weakref import WeakKeyDictionary

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from server import log_privacy
from server.app import create_app
from server.config import DEFAULT_PROVIDERS, DEFAULT_SETTINGS
from server.downloader import DownloadManager
from server.ratelimit import HostThrottle
from tests.media import MEDIA_ARGS, serve_directory
from tests.waiting import PassCountingEvent


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch, request):
    """
    Autouse fixture that runs for every test:
    1. Creates an isolated temporary settings.json and download folder.
    2. Sets VIDEO_DL_SETTINGS_FILE.
    3. Creates and shuts down a fresh manager for each test.
    4. Guarantees that production settings.json is never touched, clears VIDEO_DL_DEBUG and
       restores the "video_dl" log level that a debug_logging save changes, and gives the
       test its own host throttle, so no 429 cooldown or request pacing carries over.
    5. Outside live tests, replaces the engine the dispatcher runs with a fake that
       idles until paused or cancelled, and the queued-task size probe with one that
       finds no size, so queued tasks never reach the network.
       Tests marked manual_dispatch get no dispatcher (tasks stay queued) and the
       real engine, for driving manager._execute_download or task state themselves.
    """
    test_settings_file = tmp_path / "test_settings.json"
    test_download_dir = tmp_path / "downloads"
    test_download_dir.mkdir(parents=True, exist_ok=True)

    initial_settings = dict(DEFAULT_SETTINGS)
    initial_settings["download_dir"] = str(test_download_dir)
    initial_settings["providers"] = [dict(p) for p in DEFAULT_PROVIDERS]

    with Path(test_settings_file).open("w", encoding="utf-8") as f:
        json.dump(initial_settings, f, indent=2)

    monkeypatch.setenv("VIDEO_DL_SETTINGS_FILE", str(test_settings_file))
    # Host cooldowns and pacing are process-wide; each test starts with none.
    monkeypatch.setattr("server.ratelimit.HOST_THROTTLE", HostThrottle())
    # Saving settings sets the shared "video_dl" log level (debug_logging); later tests need it back.
    monkeypatch.delenv("VIDEO_DL_DEBUG", raising=False)
    # Log redaction, the names it knows and the lines it keeps are process-wide too.
    monkeypatch.setattr(log_privacy, "_enabled", False)
    monkeypatch.setattr(log_privacy, "_names", OrderedDict())
    monkeypatch.setattr(log_privacy, "_paths", {})
    monkeypatch.setattr(log_privacy, "_recent", deque(maxlen=log_privacy._MAX_RECENT))
    monkeypatch.setattr(log_privacy, "_task_names", WeakKeyDictionary())
    video_dl_logger = logging.getLogger("video_dl")
    video_dl_level = video_dl_logger.level

    manager = DownloadManager()
    # Lets run_dispatch_pass tell when a dispatcher pass has finished.
    manager._wake = PassCountingEvent()
    manual_dispatch = request.node.get_closest_marker("manual_dispatch") is not None
    if not manual_dispatch and request.node.get_closest_marker("live") is None:
        def local_download(task, report_status, claim_name=None):
            report_status(task, "downloading", None)
            while not task.pause_requested and not task.cancel_requested:
                time.sleep(0.01)
        monkeypatch.setattr("server.downloader.execute_download", local_download)
        monkeypatch.setattr("server.downloader.probe_download_size", lambda task: None)
    if manual_dispatch:
        # Also covers the app lifespan (client fixture), which calls manager.start() itself.
        monkeypatch.setattr(manager, "start", lambda: None)
    else:
        manager.start()

    yield {
        "settings_file": test_settings_file,
        "download_dir": test_download_dir,
        "manager": manager
    }

    manager.stop()
    video_dl_logger.setLevel(video_dl_level)


# Per module, not per session: while Playwright's sync API runs, other tests on the same
# worker cannot use asyncio.run().
@pytest.fixture(scope="module")
def playwright():
    with sync_playwright() as p:
        yield p


@pytest.fixture(scope="module")
def browser(playwright):
    """A headless Chromium shared by one module's tests; each test opens and closes its own page."""
    browser = playwright.chromium.launch(headless=True)
    yield browser
    browser.close()


@pytest.fixture
def client(isolated_env):
    """Run ASGI lifespan while isolated settings still exist."""
    with TestClient(create_app(isolated_env["manager"]), base_url="http://127.0.0.1") as client:
        yield client


@pytest.fixture
def manager(isolated_env):
    """Provides the test's isolated DownloadManager."""
    return isolated_env["manager"]


@pytest.fixture
def media_url(tmp_path):
    """Build one of the MEDIA_ARGS sources and return its loopback URL."""
    media = tmp_path / "media"
    media.mkdir()
    with serve_directory(media) as base:
        def build(name: str) -> str:
            # A bare name inside cwd: ffmpeg's DASH muxer misplaces segments for Windows paths.
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", *MEDIA_ARGS[name], name],
                cwd=media, check=True, timeout=60,
            )
            return f"{base}/{name}"

        yield build
