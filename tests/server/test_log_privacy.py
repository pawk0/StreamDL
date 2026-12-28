"""The optional redaction of console logs (server/log_privacy.py)."""

import gc
import logging
import re
import sys
import threading
from pathlib import Path
from typing import Any, cast, override

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import DownloadError

from server import log_privacy
from server.config import load_settings
from server.diagnostics import YtdlpLogger
from server.engine import apply_info_metadata
from server.log_privacy import (
    PrivateLogFormatter,
    apply_log_redaction,
    redact_handlers,
    redact_line,
)
from server.task import DownloadTask

MASTER = "https://cdn77.streamhost.org/hls2/01/12345/qwerty6uiop_h/master.m3u8"
TITLE = "My Holiday: Part 1"


@pytest.fixture
def task(isolated_env):
    apply_log_redaction(True, r"D:\Secret Films")
    task = DownloadTask("t1", MASTER + "?t=tok&s=1", title=TITLE, provider_name="HostNick")
    task.set_output("/data/My Holiday Part 1 (1).mp4")
    return task


@pytest.mark.parametrize(
    ("url", "pattern"),
    [
        (MASTER, r"https://sub-\w{6}\.site-\w{6}/hls2/01/id-\w{6}/id-\w{6}/master\.m3u8"),
        ("https://streamhost.org:8443/e/abc123?x=1", r"https://site-\w{6}:8443/e/id-\w{6}\?<redacted>"),
        ("https://streamhost.org/a/seg-12-v1-a1.ts", r"https://site-\w{6}/a/seg-12-v1-a1\.ts"),
        ("https://streamhost.org/a/index-v1-a1.m3u8,", r"https://site-\w{6}/a/index-v1-a1\.m3u8,"),
        ("https://streamhost.org/video-123456/my-clip.mp4", r"https://site-\w{6}/id-\w{6}/id-\w{6}\.mp4"),
        ("https://user:pw@203.0.113.7/", r"https://ip-\w{6}/"),
        ("http://localhost:7921/api", r"http://localhost:7921/api"),
        ("https://github.com/yt-dlp/yt-dlp/issues.", r"https://github\.com/yt-dlp/yt-dlp/issues\."),
        ("https://github.com/yt-dlp/yt-dlp/issues?q=tok", r"https://github\.com/yt-dlp/yt-dlp/issues\?<redacted>"),
        ("https://github.com/yt-dlp/yt-dlp#tok", r"https://github\.com/yt-dlp/yt-dlp\?<redacted>"),
        ("https://[bad/x", r"<invalid URL>"),
    ],
)
def test_url_aliases_keep_the_structure(isolated_env, url, pattern):
    assert re.fullmatch(pattern, redact_line(url)), redact_line(url)


def test_aliases_can_be_compared(isolated_env):
    line = redact_line("Referer https://a.example.com/e/clip99 Origin https://example.com then https://b.example.com/e/clip99")
    sites = re.findall(r"site-\w{6}", line)
    subdomains = re.findall(r"sub-\w{6}", line)
    ids = re.findall(r"id-\w{6}", line)
    assert (len(sites), len(set(sites))) == (3, 1)
    assert len(set(subdomains)) == 2
    assert (len(ids), len(set(ids))) == (2, 1)


@pytest.mark.parametrize(
    "line",
    [
        "Task t1 [HostNick] added to queue",
        "Task t1: cdn77.streamhost.org answered HTTP 429; pausing",
        "certificate is not valid for 'streamhost.org'",
        "[Streamhost] qwerty6uiop_h: Downloading webpage",
        f"Task with name '{TITLE}' is already queued",
        "cleanup deleted 2 file(s): ['My Holiday Part 1 (1).mp4.part', 'My Holiday Part 1 (1).f137.mp4']",
        r"Destination: D:\Secret Films\.streamdl-incomplete\My Holiday Part 1 (1).mp4",
        r"tracked: ['d:\\secret films\\x.mp4']",
        f'File "{Path.home()}/app/server/engine.py", line 3',
    ],
)
def test_names_and_folders_are_redacted(task, line):
    redacted = redact_line(line).lower()
    for secret in ("hostnick", "streamhost", "cdn77", "qwerty", "holiday", "secret", str(Path.home()).lower()):
        assert secret not in redacted, redacted


def test_listed_tasks_names_outlive_the_limit(task, monkeypatch):
    monkeypatch.setattr(log_privacy, "_MAX_NAMES", 5)
    for i in range(10):
        redact_line(f"https://cdn.other{i}.example/")
    assert len(log_privacy._names) == 5
    redacted = redact_line(f"[HostNick] '{TITLE}' My Holiday Part 1 (1).mp4 qwerty6uiop_h on cdn77.streamhost.org")
    for secret in ("HostNick", "Holiday", "qwerty", "streamhost", "cdn77"):
        assert secret not in redacted, redacted


def test_a_lines_own_urls_do_not_drop_the_names_it_mentions(isolated_env, monkeypatch):
    monkeypatch.setattr(log_privacy, "_MAX_NAMES", 3)
    removed = DownloadTask("t8", "https://late.example/", title="Old Title")
    del removed
    gc.collect()
    line = "Old Title from https://cdn.newhost.example/ and https://cdn.otherhost.example/ on newhost.example"
    redacted = redact_line(line)
    assert "old title" not in log_privacy._names
    for secret in ("Old Title", "newhost", "otherhost"):
        assert secret not in redacted, redacted


def test_removed_tasks_names_are_released(isolated_env):
    removed = DownloadTask("t3", MASTER, title=TITLE)
    assert len(log_privacy._task_names) == 1
    del removed
    gc.collect()
    assert len(log_privacy._task_names) == 0
    # Lines about its cleanup can still follow.
    assert TITLE not in redact_line(TITLE)


def test_ordinary_lines_are_unchanged(isolated_env):
    apply_log_redaction(True, "/downloads")
    DownloadTask("t2", "https://video.com/generic/56000", title="video", provider_name="Generic")
    line = "Task t2 yt-dlp: [generic] video: 56000 bytes; User-Agent Firefox/162.0; server/engine.py line 12"
    assert redact_line(line) == line


class SlugSiteIE(InfoExtractor):
    """Finds IDs that are only part of the link's path: "Xy12zW" in "/video-Xy12zW/", and "ag-2"."""

    _VALID_URL = r"https?://slugsite\.example/video-(?P<id>\w+)/(?P<display_id>[\w-]+)"

    @override
    def _real_extract(self, url):
        video_id, display_id = cast(Any, self)._match_valid_url(url).group("id", "display_id")
        self.report_extraction(display_id)
        self.report_warning("Trying another format", video_id)
        self.write_debug(f"{video_id}: Reading the page")
        if display_id == "gone":
            self.raise_no_formats("No video here", expected=True, video_id=video_id)
        return {
            "id": video_id, "display_id": display_id, "title": "Clip",
            "url": "https://cdn.slugsite.example/a.mp4", "ext": "mp4",
        }


@pytest.mark.parametrize("slug", ["ag-2", "gone"])
def test_ids_ytdlp_prints_are_redacted(isolated_env, caplog, slug):
    """Also in the lines from before the extraction returns, when nothing has told us the ID yet."""
    task = DownloadTask("t9", f"https://slugsite.example/video-Xy12zW/{slug}/", title="Clip")
    options = {"logger": YtdlpLogger("t9"), "simulate": True, "verbose": True, "format": "best"}
    with caplog.at_level(logging.DEBUG, logger="video_dl"), YoutubeDL(cast(Any, options), auto_init=False) as ydl:
        ydl.add_info_extractor(cast(Any, SlugSiteIE()))
        try:
            ydl.extract_info(task.url)
        except DownloadError as err:
            logging.getLogger("video_dl").warning("Task t9 failed: %s", err)
    messages = [record.getMessage() for record in caplog.records]
    printed = [m for m in messages if "Xy12zW: " in m or f"{slug}: " in m]
    assert len(printed) >= 4, messages
    for message in printed:
        redacted = redact_line(message)
        assert not re.search(rf"Xy12zW|\b{slug}\b", redacted), redacted
        assert re.search(r"\] id-\w{6}: ", redacted), redacted


def test_extracted_ids_are_redacted_anywhere(isolated_env):
    task = DownloadTask("t10", "https://slugsite.example/video-Xy12zW/", title="Clip")
    apply_info_metadata(task, {"id": "Xy12zW", "display_id": "a-day-out", "title": "Clip"})
    assert re.fullmatch(
        r"\[info\] Available formats for id-\w{6}: id-\w{6}", redact_line("[info] Available formats for Xy12zW: a-day-out"),
    )


@pytest.mark.parametrize("line", [
    "2026-12-28 18:10:11,667 [INFO] Shutdown: done",
    "Task t1 yt-dlp: [debug] Encodings: locale cp1250",
    "Task t1 yt-dlp: [download] Destination: clip.mp4",
    "Task t1 yt-dlp: [ExtractAudio] Destination: clip.mp3",
    "Task t1 yt-dlp: [hlsnative] Total fragments: 82",
    "Task t1 yt-dlp: [generic] master: Downloading webpage",
    "Task t1 yt-dlp: [http] HTTP 404 GET",
])
def test_words_in_the_place_of_an_id_stay_readable(isolated_env, line):
    assert redact_line(line) == line


def test_formatter_follows_the_setting_and_covers_tracebacks(client):
    logger = logging.Logger("detached")  # noqa: LOG001 - must stay outside the shared logger registry
    try:
        raise OSError(f"cannot fetch {MASTER}")
    except OSError:
        record = logger.makeRecord("x", logging.ERROR, "f", 1, "Failed %s", (MASTER,), sys.exc_info())
    formatter = PrivateLogFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    assert formatter.format(record).count(MASTER) == 2

    assert client.post("/api/settings", json={"redact_logs": True}).json()["settings"]["redact_logs"] is True
    assert load_settings(force_reload=True)["redact_logs"] is True
    redacted = formatter.format(record)
    assert redacted.startswith("[ERROR] Failed https://sub-")
    assert "Traceback" in redacted
    assert "streamhost" not in redacted

    client.post("/api/settings", json={"redact_logs": False})
    assert formatter.format(record).count(MASTER) == 2


def log_line(message):
    record = logging.LogRecord("x", logging.INFO, "f", 1, message, None, None)
    return PrivateLogFormatter(logging.Formatter("%(message)s")).format(record)


def test_recent_log_is_redacted_while_the_console_is_not(client, monkeypatch):
    monkeypatch.setattr(log_privacy, "_MAX_NAMES", 5)
    removed = DownloadTask("t4", MASTER, title=TITLE, provider_name="HostNick")
    message = f"\x1b[32mINFO\x1b[0m Task t4 [HostNick] '{TITLE}' from {MASTER}"
    assert log_line(message) == message
    del removed
    gc.collect()
    # Pushes the removed task's names out of memory.
    for i in range(10):
        log_line(f"https://cdn.other{i}.example/")
    log_line("Found Later Title")
    late = DownloadTask("t5", "https://late.example/", title="Later Title")

    response = client.get("/api/logs")
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["cache-control"] == "no-store"
    lines = response.text.splitlines()
    assert len(lines) == 12
    assert re.fullmatch(
        r"INFO Task t4 \[provider-\w{6}\] 'title-\w{6}' from https://sub-\w{6}\.site-\w{6}/hls2/01/id-\w{6}/id-\w{6}/master\.m3u8",
        lines[0],
    ), lines[0]
    assert re.fullmatch(r"Found title-\w{6}", lines[-1]), lines[-1]
    assert late.title == "Later Title"


def test_recent_log_covers_names_dropped_after_being_learned_late(isolated_env, monkeypatch):
    monkeypatch.setattr(log_privacy, "_MAX_NAMES", 5)
    log_line("Found Later Title and Later Title 2")
    removed = DownloadTask("t6", "https://late.example/", title="Later Title")
    del removed
    gc.collect()
    for i in range(10):
        log_line(f"https://cdn.other{i}.example/")
    assert "later title" not in log_privacy._names
    assert re.fullmatch(r"Found title-(\w{6}) and title-\1 2", log_privacy.recent_log().splitlines()[0])


def test_recent_log_covers_names_dropped_while_it_is_exported(isolated_env, monkeypatch):
    log_line("First Later Title")
    log_line("Second Later Title")
    removed = DownloadTask("t7", "https://late.example/", title="Later Title")
    del removed
    gc.collect()
    replace_names = log_privacy._replace_names

    def replace_then_drop(text, known):
        result = replace_names(text, known)
        # As other threads' log lines can do between two lines of the export.
        log_privacy._names.clear()
        return result

    monkeypatch.setattr(log_privacy, "_replace_names", replace_then_drop)
    assert re.fullmatch(r"First (title-\w{6})\nSecond \1\n", log_privacy.recent_log())


def test_recent_log_covers_names_dropped_before_a_line_is_stored(isolated_env, monkeypatch):
    monkeypatch.setattr(log_privacy, "_MAX_NAMES", 1)
    redact = log_privacy.redact_line

    def learn_and_drop():
        for name in ("Later Title", "Another Title"):
            log_privacy._remember(name.lower(), "title-alias")

    other = threading.Thread(target=learn_and_drop)

    def redact_then_churn(text):
        result = redact(text)
        other.start()
        # Finishes here unless names have to wait until the line is stored.
        other.join(0.2)
        return result

    monkeypatch.setattr(log_privacy, "redact_line", redact_then_churn)
    log_line("Found Later Title")
    other.join()
    assert "later title" not in log_privacy._names
    assert log_privacy.recent_log() == "Found title-alias\n"


def test_recent_log_keeps_only_the_latest_lines(isolated_env):
    for i in range(log_privacy._MAX_RECENT + 2):
        log_line(f"line {i}")
    lines = log_privacy.recent_log().splitlines()
    assert len(lines) == log_privacy._MAX_RECENT
    assert (lines[0], lines[-1]) == ("line 2", f"line {log_privacy._MAX_RECENT + 1}")


def test_redact_handlers_wraps_each_handler_once():
    logger = logging.getLogger("test_log_privacy.handlers")
    handler = logging.StreamHandler()
    logger.addHandler(handler)
    try:
        redact_handlers(logger.name)
        wrapped = handler.formatter
        redact_handlers(logger.name)
        assert isinstance(wrapped, PrivateLogFormatter)
        assert handler.formatter is wrapped
    finally:
        logger.removeHandler(handler)
