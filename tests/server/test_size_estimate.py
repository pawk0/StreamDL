"""Download-size estimates for queued tasks: the engine probe, the manager's probe pool and the UI."""

import http.cookiejar
import threading
from pathlib import Path
from typing import Any, ClassVar

import pytest
from yt_dlp.utils import DownloadError

from server import engine
from server.config import save_settings
from server.engine import probe_download_size
from server.task import DownloadTask
from tests.waiting import run_dispatch_pass, wait_until

GIB = 1024 ** 3
MEDIA_URL = "https://cdn.example/video.mp4"


class FakeResponse:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.closed = False

    def close(self) -> None:
        self.closed = True


class ProbeYDL:
    """Fake YoutubeDL that returns `info` from extraction and `content_length` from HEAD requests."""

    info: ClassVar[dict[str, Any] | None] = None
    content_length: ClassVar[str | None] = None
    # Fail extraction with a certificate error unless certificate checks are off.
    cert_error: ClassVar[bool] = False
    extractions: ClassVar[list[tuple[str, bool, dict[str, Any]]]] = []
    requests: ClassVar[list[Any]] = []
    responses: ClassVar[list[FakeResponse]] = []

    def __init__(self, opts: dict[str, Any]) -> None:
        self.opts = opts
        self.params = opts
        self.cookiejar = http.cookiejar.CookieJar()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        ProbeYDL.extractions.append((url, download, self.opts))
        if ProbeYDL.cert_error and not self.opts.get("nocheckcertificate"):
            raise DownloadError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        return dict(ProbeYDL.info) if ProbeYDL.info is not None else None

    def urlopen(self, req):
        ProbeYDL.requests.append(req)
        headers = {"Content-Length": ProbeYDL.content_length} if ProbeYDL.content_length is not None else {}
        response = FakeResponse(headers)
        ProbeYDL.responses.append(response)
        return response


@pytest.fixture
def probe_ydl(monkeypatch):
    monkeypatch.setattr(ProbeYDL, "info", None)
    monkeypatch.setattr(ProbeYDL, "content_length", None)
    monkeypatch.setattr(ProbeYDL, "cert_error", False)
    monkeypatch.setattr(ProbeYDL, "extractions", [])
    monkeypatch.setattr(ProbeYDL, "requests", [])
    monkeypatch.setattr(ProbeYDL, "responses", [])
    monkeypatch.setattr(engine.yt_dlp, "YoutubeDL", ProbeYDL)
    return ProbeYDL


def no_resolver(url, headers):
    return None


@pytest.mark.parametrize(
    ("info", "content_length", "expected", "sends_head"),
    [
        ({"filesize": 1000, "protocol": "https", "url": MEDIA_URL}, "5", 1000, False),
        ({"filesize_approx": 2000.5, "protocol": "https", "url": MEDIA_URL}, None, 2000, False),
        ({"requested_formats": [{"filesize": 700}, {"filesize": 300}]}, "5", 1000, False),
        # Direct links carry no size in yt-dlp's metadata; the HEAD response does.
        ({"protocol": "https", "url": MEDIA_URL}, "4096", 4096, True),
        ({"protocol": "https", "url": MEDIA_URL}, None, None, True),
        ({"protocol": "https", "url": MEDIA_URL}, "0", None, True),
        ({"protocol": "https", "url": MEDIA_URL}, "bytes", None, True),
        # One response length does not describe a manifest or a merge.
        ({"protocol": "m3u8_native", "url": MEDIA_URL}, "4096", None, False),
        ({"requested_formats": [{"filesize": 700}, {"protocol": "https"}], "url": MEDIA_URL}, "4096", None, False),
        (None, "4096", None, False),
    ],
    ids=[
        "filesize", "filesize-approx", "merged", "head", "head-no-length", "head-zero",
        "head-invalid", "hls", "merged-partly-unknown", "no-info",
    ],
)
def test_probe_estimates_size_without_downloading(probe_ydl, info, content_length, expected, sends_head):
    probe_ydl.info = info
    probe_ydl.content_length = content_length
    task = DownloadTask("probe", MEDIA_URL)

    assert probe_download_size(task, resolver=no_resolver) == expected
    assert [download for _, download, _ in probe_ydl.extractions] == [False]
    assert [(r.method, r.url) for r in probe_ydl.requests] == ([("HEAD", MEDIA_URL)] if sends_head else [])
    assert all(r.closed for r in probe_ydl.responses)
    assert task.status == "queued"
    assert task.estimated_bytes is None


def test_probe_uses_resolved_stream_task_options_and_format_headers(probe_ydl):
    """The probe looks up what the download would fetch: same resolver, quality and headers."""
    probe_ydl.info = {"protocol": "https", "url": MEDIA_URL, "http_headers": {"Referer": "https://cdn.example/"}}
    probe_ydl.content_length = "2048"
    task = DownloadTask("probe", "https://site.example/watch/1", quality="720p",
                        headers={"Referer": "https://site.example/"})

    def resolver(url, headers):
        return "https://cdn.example/resolved.mp4", {"X-Token": "abc"}

    assert probe_download_size(task, resolver=resolver) == 2048
    [(url, _, opts)] = probe_ydl.extractions
    assert url == "https://cdn.example/resolved.mp4"
    assert "height<=720" in opts["format"]
    assert opts["http_headers"]["X-Token"] == "abc"
    assert opts["http_headers"]["Referer"] == "https://site.example/"
    assert probe_ydl.requests[0].headers["Referer"] == "https://cdn.example/"


def test_probe_retries_opted_in_provider_without_tls_verification(probe_ydl):
    save_settings({"tls_mode": "auto"})
    probe_ydl.cert_error = True
    probe_ydl.info = {"filesize": 1000}
    task = DownloadTask("probe", "https://doodstream.com/e/abc123")

    assert probe_download_size(task, resolver=no_resolver) == 1000
    assert [opts["nocheckcertificate"] for _, _, opts in probe_ydl.extractions] == [False, True]


@pytest.mark.parametrize(
    ("tls_mode", "url"),
    [("auto", "https://random-unknown-site.org/video.mp4"), ("strict", "https://doodstream.com/e/abc123")],
)
def test_probe_keeps_tls_verification_otherwise(probe_ydl, tls_mode, url):
    save_settings({"tls_mode": tls_mode})
    probe_ydl.cert_error = True
    probe_ydl.info = {"filesize": 1000}

    with pytest.raises(DownloadError):
        probe_download_size(DownloadTask("probe", url), resolver=no_resolver)
    assert len(probe_ydl.extractions) == 1


class BlockingProbe:
    """Stand-in for probe_download_size that waits until each task is released."""

    def __init__(self, results: dict[str, Any] | None = None) -> None:
        self.results = results or {}
        self.started: list[str] = []
        self.release: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def __call__(self, task: DownloadTask) -> int | None:
        with self._lock:
            event = self.release.setdefault(task.title, threading.Event())
            self.started.append(task.title)
        assert event.wait(5), f"probe for {task.title} was never released"
        result = self.results.get(task.title)
        if isinstance(result, BaseException):
            raise result
        return result

    def let_through(self, *titles: str) -> None:
        with self._lock:
            for title in titles:
                self.release.setdefault(title, threading.Event()).set()


def fill_the_only_slot(manager) -> DownloadTask:
    """Allow one download at a time and start one, so every task added afterwards stays queued."""
    save_settings({"max_concurrent": 1})
    running = manager.add_task("https://running.example/run.mp4", title="running")
    wait_until(lambda: running.status == "downloading")
    return running


def test_probe_pool_limits_lookups_overall_and_per_provider(manager, monkeypatch):
    probe = BlockingProbe()
    monkeypatch.setattr("server.downloader.probe_download_size", probe)
    fill_the_only_slot(manager)

    # a1 and a2 share a provider; the pool runs at most one lookup per provider and two overall.
    for title, host in [("a1", "alpha"), ("a2", "alpha"), ("b1", "beta"), ("c1", "gamma")]:
        manager.add_task(f"https://{host}.example/{title}.mp4", title=title)
    wait_until(lambda: len(probe.started) == 2)
    run_dispatch_pass(manager)
    assert sorted(probe.started) == ["a1", "b1"]

    # Freeing a1's slot starts the next eligible task in queue order: a2, ahead of c1.
    probe.let_through("a1")
    wait_until(lambda: len(probe.started) == 3)
    assert probe.started[2] == "a2"

    probe.let_through("a2", "b1", "c1")
    wait_until(lambda: all(t.size_checked for t in manager.tasks.values() if t.title != "running"))
    run_dispatch_pass(manager)
    # The running task was never looked up, and nothing was looked up twice.
    assert sorted(probe.started) == ["a1", "a2", "b1", "c1"]


def test_queued_sizes_reach_the_queue_api(client, manager, monkeypatch):
    probe = BlockingProbe({"big": GIB, "small": 512 * 1024 ** 2, "broken": RuntimeError("no formats"), "unknown": None})
    probe.let_through("big", "small", "broken", "unknown")
    monkeypatch.setattr("server.downloader.probe_download_size", probe)
    fill_the_only_slot(manager)

    tasks = {
        title: manager.add_task(f"https://{title}.example/{title}.mp4", title=title)
        for title in ["big", "small", "broken", "unknown"]
    }
    wait_until(lambda: all(t.size_checked for t in tasks.values()))

    data = client.get("/api/queue").json()
    by_title = {t["title"]: t for t in data["tasks"]}
    assert data["queued_count"] == 4
    assert data["queued_bytes"] == GIB + 512 * 1024 ** 2
    assert data["queued_size_str"] == "1.5 GB"
    assert (by_title["big"]["estimated_bytes"], by_title["big"]["estimated_str"]) == (GIB, "1.0 GB")
    for title in ["broken", "unknown"]:
        assert by_title[title]["estimated_bytes"] is None
        assert by_title[title]["size_checked"] is True
    assert by_title["running"]["size_checked"] is False
    assert all(t.status == "queued" for t in tasks.values())

    status = client.get("/api/status").json()
    assert (status["queued_bytes"], status["queued_size_str"]) == (GIB + 512 * 1024 ** 2, "1.5 GB")


@pytest.mark.manual_dispatch
def test_probe_result_never_replaces_a_worker_estimate(manager, monkeypatch):
    monkeypatch.setattr("server.downloader.probe_download_size", lambda task: 999)
    task = manager.add_task("https://example.com/v.mp4", title="v")
    task.estimated_bytes = 500

    manager._run_size_probe(task)

    assert (task.estimated_bytes, task.size_checked, task.status) == (500, True, "queued")
    assert not manager._probe_threads


@pytest.mark.manual_dispatch
def test_manager_that_was_never_started_does_not_probe(manager, monkeypatch):
    calls = []
    monkeypatch.setattr("server.downloader.probe_download_size", calls.append)
    task = manager.add_task("https://example.com/v.mp4", title="v")

    assert manager._dispatcher_thread is None
    assert (calls, task.size_checked) == ([], False)


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


def queued_task(task_id: str, **size: Any) -> dict[str, Any]:
    return {
        "id": task_id, "title": task_id, "url": f"https://example.com/{task_id}.mp4", "quality": "best",
        "format": "mp4", "status": "queued", "progress": 0, "provider": "Direct", "provider_id": "direct",
        **size,
    }


@pytest.mark.parametrize(
    ("tasks", "queued_size_str", "card_sizes", "note"),
    [
        (
            [queued_task("known", estimated_bytes=GIB, estimated_str="1.0 GB", size_checked=True),
             queued_task("unknown", size_checked=True),
             queued_task("pending")],
            "1.0 GB",
            {"known": "≈ 1.0 GB", "unknown": "Size unknown", "pending": None},
            "≈ 1.0 GB to download + 2 unknown",
        ),
        (
            [queued_task("known", estimated_bytes=GIB, estimated_str="1.0 GB", size_checked=True)],
            "1.0 GB",
            {"known": "≈ 1.0 GB"},
            "≈ 1.0 GB to download",
        ),
        ([queued_task("pending")], None, {"pending": None}, "Waiting for slots"),
    ],
    ids=["mixed", "all-known", "none-known"],
)
def test_dashboard_shows_queued_sizes(browser, tasks, queued_size_str, card_sizes, note):
    from playwright.sync_api import expect

    root = Path(__file__).resolve().parents[2] / "server"
    base = "http://localhost:17921"
    page = browser.new_page()
    page.add_init_script("""
        window.EventSource = class {
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify(data) }));
            }
            close() {}
        };
    """)
    page.route("**/*", lambda route: route.abort())
    page.route(f"{base}/", lambda route: route.fulfill(
        content_type="text/html", body=(root / "templates" / "index.html").read_text(encoding="utf-8")))
    page.route(f"{base}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript",
        body=(root / "static" / "js" / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{base}/api/queue", lambda route: route.fulfill(json={
        "tasks": tasks, "providers": [], "queued_count": len(tasks), "queued_size_str": queued_size_str,
    }))
    try:
        page.goto(f"{base}/")
        expect(page.locator("#stat-queued-note")).to_have_text(note)
        for task_id, size in card_sizes.items():
            estimate = page.locator(f'.task-item[data-id="{task_id}"] .task-size-estimate')
            if size is None:
                expect(estimate).to_have_count(0)
            else:
                expect(estimate).to_have_text(size)
    finally:
        page.close()
