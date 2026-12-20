from typing import Any, cast

import pytest
import yt_dlp
from yt_dlp.utils import DownloadError

from server import engine
from server.diagnostics import console_safe, strip_terminal_codes
from server.engine import build_ydl_options, execute_download
from server.task import DownloadTask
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
    monkeypatch.setattr(engine.yt_dlp, "YoutubeDL", ColoredErrorYDL)
    task = DownloadTask("colored-error", "https://example.com/v.mp4", title="Colored Error")

    execute_download(task, str(tmp_path), resolver=lambda url, headers: None)

    assert task.status == "failed"
    assert task.error_message == PLAIN_ERROR
