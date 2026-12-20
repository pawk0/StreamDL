"""Download-size estimates for queued tasks: the engine probe, the manager's probe pool and the UI."""

import http.cookiejar
import io
import threading
from pathlib import Path
from typing import Any, ClassVar

import pytest
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError, RequestError
from yt_dlp.utils import DownloadError

from server import engine
from server.config import load_settings, save_settings
from server.diskspace import SpaceEstimate
from server.engine import SizeProbeDeferred, execute_download, probe_download_size
from server.models import MAX_SIZE_HINT_BYTES
from server.ratelimit import GROUP_HOLD_MARGIN_SECONDS, REQUEST_GATE_PARAM, HostThrottle, group_held
from server.task import DownloadTask, remaining_bytes
from tests.waiting import run_dispatch_pass, wait_until

GIB = 1024 ** 3
MEDIA_URL = "https://cdn.example/video.mp4"
OTHER_URL = "https://edge.example/other.mp4"


def found(estimate: SpaceEstimate | None) -> tuple[int, str] | None:
    return (estimate.download, estimate.kind) if estimate else None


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
    head_error: ClassVar[Exception | None] = None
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
        if ProbeYDL.head_error is not None:
            raise ProbeYDL.head_error
        headers = {"Content-Length": ProbeYDL.content_length} if ProbeYDL.content_length is not None else {}
        response = FakeResponse(headers)
        ProbeYDL.responses.append(response)
        return response


@pytest.fixture
def probe_ydl(monkeypatch):
    monkeypatch.setattr(ProbeYDL, "info", None)
    monkeypatch.setattr(ProbeYDL, "content_length", None)
    monkeypatch.setattr(ProbeYDL, "head_error", None)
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
        ({"filesize": 1000, "protocol": "https", "url": MEDIA_URL}, "5", (1000, "exact"), False),
        ({"requested_formats": [{"filesize": 700}, {"filesize": 300}]}, "5", (1000, "exact"), False),
        # Direct links carry no size in yt-dlp's metadata; the HEAD response does.
        ({"protocol": "https", "url": MEDIA_URL}, "4096", (4096, "measured"), True),
        # A response length beats an approximation, which stays when HEAD finds nothing.
        ({"filesize_approx": 2000.5, "protocol": "https", "url": MEDIA_URL}, "2100", (2100, "measured"), True),
        ({"filesize_approx": 2000.5, "protocol": "https", "url": MEDIA_URL}, None, (2000, "approx"), True),
        ({"protocol": "https", "url": MEDIA_URL}, None, None, True),
        ({"protocol": "https", "url": MEDIA_URL}, "0", None, True),
        ({"protocol": "https", "url": MEDIA_URL}, "bytes", None, True),
        # One response length does not describe a manifest or a merge.
        ({"protocol": "m3u8_native", "url": MEDIA_URL}, "4096", None, False),
        ({"protocol": "m3u8_native", "url": MEDIA_URL, "tbr": 800, "duration": 10}, "4096", (1_000_000, "bitrate"), False),
        ({"requested_formats": [{"filesize": 700}, {"protocol": "https"}], "url": MEDIA_URL}, "4096", None, False),
        (None, "4096", None, False),
    ],
    ids=[
        "filesize", "merged", "head", "head-beats-approx", "approx", "head-no-length", "head-zero",
        "head-invalid", "hls", "hls-bitrate", "merged-partly-unknown", "no-info",
    ],
)
def test_probe_estimates_size_without_downloading(probe_ydl, info, content_length, expected, sends_head):
    probe_ydl.info = info
    probe_ydl.content_length = content_length
    task = DownloadTask("probe", MEDIA_URL)

    assert found(probe_download_size(task, resolver=no_resolver)) == expected
    assert [download for _, download, _ in probe_ydl.extractions] == [False]
    assert [(r.method, r.url) for r in probe_ydl.requests] == ([("HEAD", MEDIA_URL)] if sends_head else [])
    assert all(r.closed for r in probe_ydl.responses)
    assert task.status == "queued"
    assert task.estimated_bytes is None


def method_not_allowed() -> HTTPError:
    return HTTPError(Response(io.BytesIO(), MEDIA_URL, {}, status=405, reason="Method Not Allowed"))


@pytest.mark.parametrize(
    "make_error", [method_not_allowed, lambda: RequestError("connection reset")], ids=["http-405", "network"],
)
def test_failed_head_request_keeps_the_metadata_estimate(probe_ydl, make_error):
    probe_ydl.info = {"filesize_approx": 2000, "protocol": "https", "url": MEDIA_URL}
    probe_ydl.head_error = make_error()

    estimate = probe_download_size(DownloadTask("probe", MEDIA_URL), resolver=no_resolver)

    assert found(estimate) == (2000, "approx")
    assert len(probe_ydl.requests) == 1


@pytest.mark.parametrize(
    ("info", "content_length", "expected", "sends_head"),
    [
        # yt-dlp selected the very URL the browser measured: the hint is a measured size.
        ({"protocol": "https", "url": MEDIA_URL}, "4096", (7777, "measured"), False),
        ({"filesize_approx": 7000, "protocol": "https", "url": MEDIA_URL}, None, (7777, "measured"), False),
        ({"filesize": 7500, "protocol": "https", "url": MEDIA_URL}, None, (7500, "exact"), False),
        # Another file was selected, so the hint says nothing about it.
        ({"protocol": "https", "url": OTHER_URL}, "4096", (4096, "measured"), True),
        ({"protocol": "https", "url": OTHER_URL}, None, None, True),
        ({"protocol": "m3u8_native", "url": MEDIA_URL}, None, None, False),
    ],
    ids=["match", "match-beats-approx", "exact-beats-match", "other-url", "other-url-no-length", "manifest"],
)
def test_probe_uses_the_size_hint_only_for_the_selected_file(probe_ydl, info, content_length, expected, sends_head):
    probe_ydl.info = info
    probe_ydl.content_length = content_length
    task = DownloadTask("probe", MEDIA_URL)
    task.size_hint = 7777

    assert found(probe_download_size(task, resolver=no_resolver)) == expected
    assert bool(probe_ydl.requests) == sends_head


def test_download_offers_its_own_estimates_but_checks_space_with_metadata_only(probe_ydl, tmp_path):
    """The worker ranks its estimates like the lookup does, without sending a HEAD request."""
    probe_ydl.info = {"filesize_approx": 4000, "protocol": "https", "url": MEDIA_URL}
    task = DownloadTask("worker", MEDIA_URL)
    task.size_hint = 4096
    task.offer_estimate(4096, "hint")

    execute_download(task, str(tmp_path), resolver=no_resolver)

    assert (task.estimated_bytes, task.estimate_kind, task.size_checked) == (4096, "measured", True)
    assert probe_ydl.requests == []


def test_probe_uses_resolved_stream_task_options_and_format_headers(probe_ydl):
    """The probe looks up what the download would fetch: same resolver, quality and headers."""
    probe_ydl.info = {"protocol": "https", "url": MEDIA_URL, "http_headers": {"Referer": "https://cdn.example/"}}
    probe_ydl.content_length = "2048"
    task = DownloadTask("probe", "https://site.example/watch/1", quality="720p",
                        headers={"Referer": "https://site.example/"})

    def resolver(url, headers):
        return "https://cdn.example/resolved.mp4", {"X-Token": "abc"}

    assert found(probe_download_size(task, resolver=resolver)) == (2048, "measured")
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

    assert found(probe_download_size(task, resolver=no_resolver)) == (1000, "exact")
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

    def __call__(self, task: DownloadTask) -> SpaceEstimate | None:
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
    probe = BlockingProbe({
        "big": SpaceEstimate(GIB),
        "small": SpaceEstimate(512 * 1024 ** 2, kind="bitrate"),
        "broken": RuntimeError("no formats"),
        "unknown": None,
    })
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
    assert (by_title["big"]["estimated_bytes"], by_title["big"]["estimated_str"]) == (GIB, "1.0 GB")
    assert (by_title["big"]["estimate_kind"], by_title["small"]["estimate_kind"]) == ("exact", "bitrate")
    for title in ["broken", "unknown"]:
        assert by_title[title]["estimated_bytes"] is None
        assert by_title[title]["size_checked"] is True
    assert by_title["running"]["size_checked"] is False
    assert all(t.status == "queued" for t in tasks.values())

    # Queued sizes add up; the running task's size is unknown too, so it only counts as unknown.
    assert (data["remaining_bytes"], data["remaining_size_str"]) == (GIB + 512 * 1024 ** 2, "1.5 GB")
    assert data["remaining_unknown_count"] == 3

    status = client.get("/api/status").json()
    assert (status["remaining_bytes"], status["remaining_unknown_count"]) == (GIB + 512 * 1024 ** 2, 3)


@pytest.mark.parametrize(
    ("task", "left"),
    [
        ({"status": "queued", "estimated_bytes": 1000}, 1000),
        # A retried or resumed task's partial file is already on disk, whether or not the source can resume.
        ({"status": "queued", "estimated_bytes": 1000, "downloaded_bytes": 300}, 700),
        ({"status": "downloading", "estimated_bytes": 1000, "downloaded_bytes": 400, "total_bytes": 900}, 600),
        ({"status": "paused", "estimated_bytes": 1000, "downloaded_bytes": 250}, 750),
        # Without an estimate, the size the running download reports counts.
        ({"status": "downloading", "downloaded_bytes": 400, "total_bytes": 900.5}, 500),
        ({"status": "processing", "estimated_bytes": 1000, "downloaded_bytes": 1200}, 0),
        ({"status": "queued", "estimated_bytes": None, "total_bytes": 0}, None),
        ({"status": "resuming"}, None),
        ({"status": "completed", "estimated_bytes": 1000}, 0),
        ({"status": "failed", "estimated_bytes": 1000, "downloaded_bytes": 10}, 0),
        ({"status": "cancelled"}, 0),
    ],
)
def test_remaining_bytes(task, left):
    assert remaining_bytes(task) == left


RANKED = ["exact", "measured", "approx", "bitrate", "hint", "stated"]


@pytest.mark.parametrize("current", [None, *RANKED])
@pytest.mark.parametrize("new", RANKED)
def test_estimate_replaced_by_same_or_better_rank_only(current, new):
    task = DownloadTask("rank", MEDIA_URL)
    if current:
        task.offer_estimate(100, current)
    replaced = current is None or RANKED.index(new) <= RANKED.index(current)

    assert task.offer_estimate(200, new) is replaced
    assert (task.estimated_bytes, task.estimate_kind) == ((200, new) if replaced else (100, current))


@pytest.mark.parametrize("size", [None, 0, -5, True, "100"])
def test_unusable_estimate_is_ignored(size):
    task = DownloadTask("rank", MEDIA_URL)
    task.offer_estimate(100, "hint")

    assert not task.offer_estimate(size, "exact")
    assert (task.estimated_bytes, task.estimate_kind) == (100, "hint")


@pytest.mark.manual_dispatch
@pytest.mark.parametrize(
    ("before", "probed", "after"),
    [
        # A worker's exact size outranks an approximation the lookup finished later.
        ((500, "exact"), SpaceEstimate(999, kind="approx"), (500, "exact")),
        # The lookup's exact size replaces the extension's hint; finding nothing keeps it.
        ((500, "hint"), SpaceEstimate(999), (999, "exact")),
        ((500, "hint"), None, (500, "hint")),
    ],
    ids=["worker-exact-kept", "hint-replaced", "hint-kept"],
)
def test_probe_result_follows_the_ranking(manager, monkeypatch, before, probed, after):
    monkeypatch.setattr("server.downloader.probe_download_size", lambda task: probed)
    task = manager.add_task("https://example.com/v.mp4", title="v")
    task.offer_estimate(*before)

    manager._run_size_probe(task)

    assert (task.estimated_bytes, task.estimate_kind) == after
    assert (task.size_checked, task.status) == (True, "queued")
    assert not manager._probe_threads


@pytest.mark.parametrize(
    ("size_hint", "expected"),
    [
        (734003200, (734003200, "hint")),
        (MAX_SIZE_HINT_BYTES, (MAX_SIZE_HINT_BYTES, "hint")),
        # Unusable hints are dropped; the download is still queued.
        (MAX_SIZE_HINT_BYTES + 1, (None, None)),
        (0, (None, None)),
        (-1, (None, None)),
        (1.5, (None, None)),
        ("734003200", (None, None)),
        (True, (None, None)),
        (None, (None, None)),
    ],
)
def test_download_api_takes_size_hint_from_extension(client, manager, size_hint, expected):
    response = client.post("/api/download", json={"url": MEDIA_URL, "title": "Hinted", "size_hint": size_hint})

    assert response.status_code == 200
    data = response.json()["task"]
    assert (data["estimated_bytes"], data["estimate_kind"]) == expected
    assert manager.tasks[data["id"]].size_hint == expected[0]


@pytest.mark.parametrize(
    ("size_estimate", "expected"),
    [
        (75842273, (75842273, "stated")),
        (MAX_SIZE_HINT_BYTES, (MAX_SIZE_HINT_BYTES, "stated")),
        (MAX_SIZE_HINT_BYTES + 1, (None, None)),
        (0, (None, None)),
        (-1, (None, None)),
        (1.5, (None, None)),
        ("75842273", (None, None)),
        (True, (None, None)),
        (None, (None, None)),
    ],
)
def test_download_api_takes_page_stated_size(client, manager, size_estimate, expected):
    response = client.post(
        "/api/download", json={"url": MEDIA_URL, "title": "Stated", "size_estimate": size_estimate}
    )

    assert response.status_code == 200
    data = response.json()["task"]
    assert (data["estimated_bytes"], data["estimate_kind"]) == expected
    # Only a length the browser saw may later count as measured.
    assert manager.tasks[data["id"]].size_hint is None


def test_browser_length_replaces_page_stated_size(client, manager):
    response = client.post(
        "/api/download", json={"url": MEDIA_URL, "title": "Both", "size_estimate": 75842273, "size_hint": 75839012}
    )

    data = response.json()["task"]
    assert (data["estimated_bytes"], data["estimate_kind"]) == (75839012, "hint")
    assert manager.tasks[data["id"]].size_hint == 75839012


def test_page_stated_size_is_never_promoted_to_measured(manager):
    task = manager.add_task(url=MEDIA_URL, title="Stated", size_estimate=75842273)
    selected = {"url": MEDIA_URL, "protocol": "https"}

    assert engine.hinted_estimate(task, selected) is None
    assert task.offer_estimate(75839012, "measured") is True
    assert (task.estimated_bytes, task.estimate_kind) == (75839012, "measured")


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
    ("tasks", "card_sizes"),
    [
        (
            [queued_task("known", estimated_bytes=GIB, estimated_str="1.0 GB", estimate_kind="approx", size_checked=True),
             queued_task("unknown", size_checked=True),
             queued_task("pending")],
            {"known": ("≈ 1.0 GB", "Approximate download size reported by the source"),
             "unknown": ("Size unknown", None), "pending": None},
        ),
        (
            # Exact and measured sizes need no "≈"; a hint shows before any lookup ran.
            [queued_task("exact", estimated_bytes=GIB, estimated_str="1.0 GB", estimate_kind="exact", size_checked=True),
             queued_task("measured", estimated_bytes=GIB, estimated_str="1.0 GB", estimate_kind="measured"),
             queued_task("hint", estimated_bytes=GIB, estimated_str="1.0 GB", estimate_kind="hint"),
             queued_task("stated", estimated_bytes=GIB, estimated_str="1.0 GB", estimate_kind="stated")],
            {"exact": ("1.0 GB", "Download size reported by the source"),
             "measured": ("1.0 GB", "Download size measured from the server response"),
             "hint": ("≈ 1.0 GB", "Size the browser saw; the download may pick another version"),
             "stated": ("≈ 1.0 GB", "Size the page states for this file; rounded, and the download may pick another version")},
        ),
        ([queued_task("pending")], {"pending": None}),
        (
            # A resumed or retried task falls back to the size its earlier run reported.
            [queued_task("resumed", total_bytes=GIB, total_str="1.0 GB", size_checked=True),
             queued_task("both", total_bytes=GIB, total_str="1.0 GB", estimated_bytes=2 * GIB,
                         estimated_str="2.0 GB", estimate_kind="exact")],
            {"resumed": ("≈ 1.0 GB", "Download size reported when this download last ran"),
             "both": ("2.0 GB", "Download size reported by the source")},
        ),
    ],
    ids=["mixed", "all-known", "none-known", "earlier-run"],
)
def test_dashboard_shows_queued_sizes(browser, tasks, card_sizes):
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
        "tasks": tasks, "providers": [], "queued_count": len(tasks),
    }))
    try:
        page.goto(f"{base}/")
        expect(page.locator("#stat-queued")).to_have_text(str(len(tasks)))
        for task_id, size in card_sizes.items():
            estimate = page.locator(f'.task-item[data-id="{task_id}"] .task-size-estimate')
            if size is None:
                expect(estimate).to_have_count(0)
                continue
            text, title = size
            expect(estimate).to_have_text(text)
            if title:
                expect(estimate).to_have_attribute("title", title)
    finally:
        page.close()


@pytest.mark.parametrize(
    ("queue", "note", "short"),
    [
        ({"remaining_bytes": GIB, "remaining_size_str": "1.0 GB", "remaining_unknown_count": 0},
         "≈ 1.0 GB more needed", False),
        ({"remaining_bytes": GIB, "remaining_size_str": "1.0 GB", "remaining_unknown_count": 2},
         "≈ 1.0 GB more needed + 2 unknown", False),
        ({"remaining_bytes": 0, "remaining_size_str": None, "remaining_unknown_count": 1},
         "1 unfinished download of unknown size", False),
        # 1.0 GB plus the 500 MB reserve does not fit in 1.2 GB.
        ({"remaining_bytes": GIB, "remaining_size_str": "1.0 GB", "remaining_unknown_count": 0,
          "free_bytes": int(1.2 * GIB)},
         "≈ 1.0 GB more needed", True),
        ({}, None, False),
    ],
    ids=["known", "mixed", "unknown-only", "does-not-fit", "nothing-left"],
)
def test_dashboard_shows_remaining_download_size(browser, queue, note, short):
    from playwright.sync_api import expect

    free_bytes = queue.pop("free_bytes", 100 * GIB)
    disk = {
        "path": "D:/Videos", "free_bytes": free_bytes, "total_bytes": 200 * GIB, "free_str": "free",
        "total_str": "200.0 GB", "used_percent": 50.0, "min_free_bytes": 500 * 1024 ** 2,
        "min_free_str": "500.0 MB", "low": False,
    }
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
        "tasks": [], "providers": [], "disk": disk, **queue,
    }))
    try:
        page.goto(f"{base}/")
        expect(page.locator("#stat-disk-note")).to_have_text("of 200.0 GB · 50% used")
        pending = page.locator("#stat-disk-pending")
        if note is None:
            expect(pending).to_be_hidden()
            return
        expect(pending).to_have_text(note)
        expect(pending).to_be_visible()
        if short:
            expect(pending).to_have_class("stat-footer disk-pending disk-short")
            expect(pending).to_have_attribute(
                "title", "Unfinished downloads need more than the free space above the reserve")
        else:
            expect(pending).to_have_class("stat-footer disk-pending")
            expect(pending).to_have_attribute("title", "Disk space unfinished downloads still need")
    finally:
        page.close()


class SteppedClock:
    """A monotonic clock for the shared throttle that only moves when the test advances it."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def held_throttle(monkeypatch):
    """The shared host throttle on a clock the test controls, with providers alpha and beta."""
    clock = SteppedClock()
    throttle = HostThrottle(clock=clock)
    monkeypatch.setattr("server.ratelimit.HOST_THROTTLE", throttle)
    save_settings({"providers": [
        {"name": "Alpha", "patterns": ["*alpha.example*"]},
        {"name": "Beta", "patterns": ["*beta.example*"]},
    ]})
    return throttle, clock


def test_provider_held_after_429_gets_no_size_lookups(manager, monkeypatch, held_throttle):
    throttle, clock = held_throttle
    # The 429 came from the provider's media host, not the page host its tasks are queued under.
    throttle.rate_limited("cdn.alpha.example", 30.0, group="alpha")
    probe = BlockingProbe()
    probe.let_through("a1", "b1")
    monkeypatch.setattr("server.downloader.probe_download_size", probe)
    fill_the_only_slot(manager)

    a1 = manager.add_task("https://alpha.example/a1.mp4", title="a1")
    b1 = manager.add_task("https://beta.example/b1.mp4", title="b1")
    assert (a1.provider_id, b1.provider_id) == ("alpha", "beta")
    wait_until(lambda: b1.size_checked)
    run_dispatch_pass(manager)
    assert probe.started == ["b1"]
    assert not a1.size_checked

    # Still held after the cooldown, for the margin that lets the downloads resume first.
    clock.now += 30.0 + GROUP_HOLD_MARGIN_SECONDS - 1
    run_dispatch_pass(manager)
    assert probe.started == ["b1"]

    clock.now += 2
    wait_until(lambda: a1.size_checked)
    assert probe.started == ["b1", "a1"]


def test_deferred_size_lookup_runs_again_once_released(manager, monkeypatch, held_throttle):
    throttle, clock = held_throttle
    calls = []

    def probe(task):
        calls.append(task.title)
        if len(calls) == 1:
            # The lookup's own request was refused: the provider is now held.
            throttle.rate_limited("alpha.example", 10.0, group=task.provider_id)
            raise SizeProbeDeferred("provider alpha answered HTTP 429 lately")
        return SpaceEstimate(GIB)

    monkeypatch.setattr("server.downloader.probe_download_size", probe)
    fill_the_only_slot(manager)
    task = manager.add_task("https://alpha.example/a1.mp4", title="a1")
    wait_until(lambda: len(calls) == 1)
    run_dispatch_pass(manager)
    # Deferred is not checked: the dashboard keeps showing the lookup as pending.
    assert not task.size_checked
    assert task.estimated_bytes is None

    clock.now += 10.0 + GROUP_HOLD_MARGIN_SECONDS + 1
    wait_until(lambda: task.size_checked)
    assert calls == ["a1", "a1"]
    assert (task.estimated_bytes, task.estimate_kind) == (GIB, "exact")


def test_size_lookup_for_held_provider_sends_no_request(probe_ydl, held_throttle):
    throttle, _ = held_throttle
    throttle.rate_limited("alpha.example", 30.0, group="alpha")
    resolved = []
    task = DownloadTask("probe", "https://alpha.example/a1.mp4")

    with pytest.raises(SizeProbeDeferred):
        probe_download_size(task, resolver=lambda url, headers: resolved.append(url))
    # Neither the resolver, whose requests bypass the request gate, nor yt-dlp ran.
    assert resolved == []
    assert probe_ydl.extractions == []


@pytest.mark.usefixtures("held_throttle")
def test_size_lookup_stops_at_its_next_request_once_provider_is_held():
    task = DownloadTask("probe", "https://alpha.example/a1.mp4")
    assert task.provider_id == "alpha"
    opts = engine._task_ydl_options(
        task, load_settings(), "d", {}, lambda d: None, lambda d: None, check=lambda: engine._probe_check(task),
    )
    gate = opts[REQUEST_GATE_PARAM]
    gate.before("https://alpha.example/a1.mp4")
    # The lookup's first request was refused; its gate holds the task's provider...
    gate.after("https://cdn.alpha.example/master.m3u8", 429)
    assert group_held("alpha")
    # ...so the lookup gives up its slot at its next request instead of waiting out the cooldown.
    with pytest.raises(SizeProbeDeferred):
        gate.before("https://cdn.alpha.example/master.m3u8")
