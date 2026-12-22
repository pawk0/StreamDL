import contextlib
import email.utils
import io
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from typing import Any, cast, override

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.networking.common import RequestDirector, Response
from yt_dlp.networking.exceptions import HTTPError

from server import ratelimit
from server.cleanup import cleanup_task_files
from server.config import (
    MAX_REQUEST_DELAY_MS,
    clamp_request_delay_ms,
    resolve_request_delay,
    save_settings,
)
from server.engine import _show_cooldown, execute_download
from server.ratelimit import (
    COOLDOWN_BASE_SECONDS,
    GROUP_HOLD_MARGIN_SECONDS,
    MAX_COOLDOWN_SECONDS,
    REQUEST_GATE_PARAM,
    HostThrottle,
    RequestGate,
    group_held,
    parse_retry_after,
    request_host,
)
from server.task import DownloadTask
from server.utils import STAGING_DIR_NAME


class FakeClock:
    """A monotonic clock that only moves when the throttle sleeps or the test advances it."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def throttle(clock):
    return HostThrottle(clock=clock, sleep=clock.sleep)


def _no_check() -> None:
    pass


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("120", 120.0),
        (" 5 ", 5.0),
        ("0", 0.0),
        (email.utils.formatdate(1_030, usegmt=True), 30.0),
        (email.utils.formatdate(900, usegmt=True), 0.0),
        ("", None),
        (None, None),
        ("-5", None),
        ("soon", None),
    ],
)
def test_parse_retry_after(value, expected):
    assert parse_retry_after(value, now=1_000) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Example.NET/videos/a_converted326.ts?t=1", "example.net"),
        ("http://127.0.0.1:8080/index.m3u8", "127.0.0.1:8080"),
        ("https://user:pw@cdn.example.com/seg.ts", "cdn.example.com"),
        ("not a url", None),
        ("https://[invalid", None),
    ],
)
def test_request_host(url, expected):
    assert request_host(url) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (0, None),
        (-50, None),
        (250, 250),
        ("400", 400),
        (MAX_REQUEST_DELAY_MS + 1, MAX_REQUEST_DELAY_MS),
        (True, None),
        ("slow", None),
    ],
)
def test_clamp_request_delay_ms(value, expected):
    assert clamp_request_delay_ms(value) == expected


@pytest.mark.parametrize(
    ("provider_id", "expected"),
    [("paced", 0.25), ("unpaced", 0.0), ("unknown-host", 0.0), (None, 0.0)],
)
def test_resolve_request_delay(provider_id, expected):
    settings = {"providers": [
        {"id": "paced", "patterns": ["*paced*"], "request_delay_ms": 250},
        {"id": "unpaced", "patterns": ["*unpaced*"], "request_delay_ms": None},
    ]}
    assert resolve_request_delay(settings, provider_id) == expected


@pytest.mark.parametrize(
    ("value", "status"),
    [(None, 200), (0, 200), (500, 200), (MAX_REQUEST_DELAY_MS, 200), (-1, 422), (MAX_REQUEST_DELAY_MS + 1, 422)],
)
def test_settings_api_validates_provider_request_delay(client, value, status):
    body = {"providers": [{"name": "Example", "patterns": ["*example.com*"], "request_delay_ms": value}]}
    response = client.post("/api/settings", json=body)
    assert response.status_code == status
    if status == 200:
        # 0 is stored as "no delay", the same as leaving the field blank.
        expected = value or None
        assert response.json()["settings"]["providers"][0]["request_delay_ms"] == expected
        assert client.get("/api/settings").json()["settings"]["providers"][0]["request_delay_ms"] == expected


def test_cooldown_grows_while_host_keeps_refusing(throttle, clock):
    host = "example.net"
    assert throttle.rate_limited(host, None) == COOLDOWN_BASE_SECONDS
    # Requests that were already on their way (another download's) do not extend it.
    clock.now += 10
    assert throttle.rate_limited(host, None) is None
    assert throttle.cooldown_remaining(host) == COOLDOWN_BASE_SECONDS - 10

    # Nor does a success that was on its way count as the host accepting requests again.
    throttle.succeeded(host)

    clock.now += COOLDOWN_BASE_SECONDS
    assert throttle.rate_limited(host, None) == 2 * COOLDOWN_BASE_SECONDS
    clock.now += 2 * COOLDOWN_BASE_SECONDS
    for _ in range(10):
        wait = throttle.rate_limited(host, None)
        clock.now += wait
    assert wait == MAX_COOLDOWN_SECONDS

    # Any other response from the host starts the next cooldown over at the base length.
    throttle.succeeded(host)
    assert throttle.rate_limited(host, None) == COOLDOWN_BASE_SECONDS
    assert throttle.cooldown_remaining("other.example") == 0


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [(5.0, 5.0), (0.0, 0.0), (MAX_COOLDOWN_SECONDS * 4, MAX_COOLDOWN_SECONDS)],
)
def test_cooldown_follows_retry_after(throttle, retry_after, expected):
    assert throttle.rate_limited("example.net", retry_after) == expected


def test_requests_wait_out_cooldown_and_report_it(throttle, clock):
    throttle.rate_limited("example.net", 2.0)
    shown = []
    throttle.wait_turn("example.net", 0.0, _no_check, shown.append)
    assert sum(clock.sleeps) == pytest.approx(2.0)
    assert shown[0] == pytest.approx(2.0)
    assert shown[-1] is None
    assert all(isinstance(s, float) for s in shown[:-1])

    # Other hosts are not held, and a request with no cooldown reports nothing.
    clock.sleeps.clear()
    throttle.rate_limited("cooling.example", 60.0)
    shown.clear()
    throttle.wait_turn("example.net", 0.0, _no_check, shown.append)
    assert clock.sleeps == []
    assert shown == []


def test_requests_are_spaced_by_delay(throttle, clock):
    starts = []
    for _ in range(4):
        throttle.wait_turn("example.net", 0.25, _no_check)
        starts.append(clock.now)
    assert [round(b - a, 6) for a, b in pairwise(starts)] == [0.25, 0.25, 0.25]

    # Without a delay, and for another host, requests go at once.
    clock.sleeps.clear()
    throttle.wait_turn("example.net", 0.0, _no_check)
    throttle.wait_turn("other.example", 0.25, _no_check)
    assert clock.sleeps == []


def test_wait_stops_when_check_raises(throttle, clock):
    throttle.rate_limited("example.net", 600.0)
    calls = []

    def check() -> None:
        calls.append(clock.now)
        if len(calls) > 2:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        throttle.wait_turn("example.net", 0.0, check)
    # It polls instead of sleeping through the whole cooldown.
    assert max(clock.sleeps) <= ratelimit.WAIT_POLL_SECONDS
    assert clock.now - 1_000.0 < 600.0


def test_gate_shares_one_cooldown_between_tasks(throttle, clock, caplog):
    first = RequestGate("task-1", 0.0, _no_check, throttle=throttle)
    second = RequestGate("task-2", 0.0, _no_check, throttle=throttle)
    with caplog.at_level(logging.WARNING, logger="video_dl"):
        first.after("https://example.net/a_converted55.ts", 429)
        second.after("https://example.net/b_converted109.ts", 429)
    # One warning, from the 429 that started the cooldown.
    expected = (
        "Task task-1: example.net answered HTTP 429; pausing every request to it for "
        f"{int(COOLDOWN_BASE_SECONDS)}s (no Retry-After)."
    )
    assert [r.getMessage() for r in caplog.records] == [expected]

    # The second task's next request waits for the cooldown the first one's 429 started.
    second.before("https://example.net/b_converted109.ts")
    assert sum(clock.sleeps) == pytest.approx(COOLDOWN_BASE_SECONDS)

    # A success resets the strikes, so the next 429 gets the base cooldown again.
    first.after("https://example.net/a_converted56.ts", 200)
    first.after("https://example.net/a_converted57.ts", 429, "7")
    assert throttle.cooldown_remaining("example.net") == pytest.approx(7.0)


@pytest.mark.parametrize("status", [200, 404])
def test_late_response_to_an_early_request_keeps_the_streak(monkeypatch, clock, throttle, status):
    """Through the patched urlopen: a slow request outlives a cooldown another request started."""
    gate = RequestGate("task-1", 0.0, _no_check, throttle=throttle)
    url = "https://example.net/a.ts"
    cooldowns = []
    meanwhile = []

    def refuse():
        gate.after(url, 429)
        cooldowns.append(throttle.cooldown_remaining("example.net"))
        clock.now += cooldowns[-1] + 1

    def send(_director, _request):
        # What happens while the request is on its way.
        for event in meanwhile:
            event()
        response = Response(io.BytesIO(b""), url, {}, status=status)
        if status != 200:
            raise HTTPError(response)
        return response

    monkeypatch.setattr(RequestDirector, "send", send)

    def request(ydl):
        with contextlib.suppress(HTTPError):
            ydl.urlopen(url)

    with YoutubeDL(cast(Any, {"quiet": True, REQUEST_GATE_PARAM: gate})) as ydl:
        meanwhile.append(refuse)
        request(ydl)
        refuse()
        # A request sent after the cooldown does show that the host has recovered.
        meanwhile.clear()
        request(ydl)
        refuse()
    assert cooldowns == [COOLDOWN_BASE_SECONDS, 2 * COOLDOWN_BASE_SECONDS, COOLDOWN_BASE_SECONDS]


def _serve_hls(segments, limited):
    """Serve a VOD playlist whose segment `limited` answers 429 (with these headers) once.

    Returns the server and the list of (time, path, status) for each request it answered.
    """
    manifest = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
        + "".join(f"#EXTINF:1,\n{index}.ts\n" for index in range(len(segments)))
        + "#EXT-X-ENDLIST\n"
    ).encode()
    log = []
    refused = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith(".m3u8"):
                status, body = 200, manifest
            else:
                index = int(self.path.strip("/").removesuffix(".ts"))
                # limited = (segment index, extra 429 headers, refuse every time instead of once)
                if limited is not None and index == limited[0] and (limited[2] or not refused.is_set()):
                    status, body = 429, b"<html>challenge</html>"
                    refused.set()
                else:
                    status, body = 200, segments[index]
            log.append((time.monotonic(), self.path, status))
            self.send_response(status)
            if status == 429:
                self.send_header("Server", "ddos-guard")
                self.send_header("Content-Type", "text/html")
                for name, value in limited[1].items():
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server, log


def _segment_requests(log, path):
    return [(at, status) for at, p, status in log if p == path]


def test_hls_download_waits_out_rate_limit(isolated_env, caplog):
    segments = [bytes([index]) * 188 * 10 for index in range(5)]
    directory = isolated_env["download_dir"]
    # Longer than yt-dlp's own first retry sleep (1 s), so the wait shows the cooldown held it.
    server, log = _serve_hls(segments, limited=(2, {"Retry-After": "3"}, False))
    try:
        task = DownloadTask("rate-hls", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Limited HLS")
        with caplog.at_level(logging.WARNING, logger="video_dl"):
            execute_download(task, str(directory), resolver=lambda *_: None)
    finally:
        server.shutdown()
        server.server_close()

    assert task.status == "completed", task.error_message
    assert (directory / "Limited HLS.mp4").read_bytes() == b"".join(segments)
    (refused_at, first), (retried_at, second) = _segment_requests(log, "/2.ts")
    assert (first, second) == (429, 200)
    assert retried_at - refused_at >= 3.0
    assert "pausing every request to it for 3s" in caplog.text
    # The cooldown display was cleared once requests resumed.
    assert task.speed != "Rate limited"
    assert task.rate_limited is False


def test_cancel_ends_cooldown_wait(isolated_env):
    segments = [bytes([index]) * 188 * 10 for index in range(3)]
    server, log = _serve_hls(segments, limited=(1, {"Retry-After": "600"}, True))
    task = DownloadTask("rate-cancel", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Held HLS")
    shown = []

    def cancel_once_held() -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and task.speed != "Rate limited":
            time.sleep(0.02)
        shown.append((task.speed, task.eta, task.rate_limited))
        task.cancel_requested = True

    canceller = threading.Thread(target=cancel_once_held)
    canceller.start()
    try:
        started = time.monotonic()
        execute_download(task, str(isolated_env["download_dir"]), resolver=lambda *_: None)
        elapsed = time.monotonic() - started
    finally:
        canceller.join(timeout=20)
        server.shutdown()
        server.server_close()

    assert task.status == "cancelled"
    assert shown[0][0] == "Rate limited"
    assert shown[0][1].count(":") >= 1
    assert shown[0][2] is True
    assert elapsed < 30
    # As the manager does once a cancelled worker returns: close its files and delete them.
    staging = isolated_env["download_dir"] / STAGING_DIR_NAME
    assert any(staging.iterdir())
    cleanup_task_files(task, str(isolated_env["download_dir"]))
    assert not any(staging.iterdir())
    # Only the one refused request reached the host while it was blocking.
    assert _segment_requests(log, "/1.ts") == [(_segment_requests(log, "/1.ts")[0][0], 429)]


@pytest.mark.parametrize(("remaining", "shown"), [
    (5.99, "00:06"),
    (5.0, "00:05"),
    (0.3, "00:01"),
    (0.0, "00:00"),
    (61.2, "01:02"),
])
def test_cooldown_countdown_rounds_up(remaining, shown):
    task = DownloadTask("countdown", "http://127.0.0.1/index.m3u8")
    _show_cooldown(task, remaining)
    assert (task.speed, task.speed_raw, task.eta) == ("Rate limited", 0, shown)
    assert task.to_dict()["rate_limited"] is True


def test_cooldown_display_clears_when_requests_resume():
    task = DownloadTask("countdown", "http://127.0.0.1/index.m3u8")
    _show_cooldown(task, 3.0)
    _show_cooldown(task, None)
    assert (task.speed, task.eta, task.rate_limited) == ("0 B/s", "--:--", False)


class RecordingThrottle(HostThrottle):
    """The shared throttle, recording the moment it let each request go and the delay asked."""

    def __init__(self) -> None:
        super().__init__()
        self.released: list[tuple[float, float]] = []

    @override
    def wait_turn(self, host, delay, check, on_cooldown=None) -> None:
        super().wait_turn(host, delay, check, on_cooldown)
        # A paced request's slot starts when it was claimed: next_request is that moment plus delay.
        self.released.append((self._hosts[host].next_request - delay, delay))


def test_provider_request_delay_spaces_segment_requests(isolated_env, monkeypatch):
    segments = [bytes([index]) * 188 * 10 for index in range(6)]
    save_settings({"providers": [{"name": "Loopback", "patterns": ["127.0.0.1"], "request_delay_ms": 200}]})
    throttle = RecordingThrottle()
    monkeypatch.setattr("server.ratelimit.HOST_THROTTLE", throttle)
    server, log = _serve_hls(segments, limited=None)
    try:
        task = DownloadTask("paced-hls", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Paced HLS")
        execute_download(task, str(isolated_env["download_dir"]), resolver=lambda *_: None)
    finally:
        server.shutdown()
        server.server_close()

    assert task.provider_id == "loopback"
    assert task.status == "completed", task.error_message
    # Every request the host received was paced with the provider's delay, the playlist
    # lookups included. Spacing is measured where the gate releases requests: arrival times
    # at the server also carry connection setup, which varies (notably on Windows).
    assert len(log) >= len(segments) + 1
    assert len(throttle.released) == len(log)
    assert {delay for _, delay in throttle.released} == {0.2}
    gaps = [b - a for (a, _), (b, _) in pairwise(throttle.released)]
    assert min(gaps) >= 0.2 - 1e-9


def test_download_reuses_its_pre_extraction(isolated_env):
    """The download must not extract again: each extraction repeats the page and playlist requests."""
    segments = [bytes([index]) * 188 * 10 for index in range(3)]
    server, log = _serve_hls(segments, limited=None)
    url = f"http://127.0.0.1:{server.server_port}/index.m3u8"
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True, "proxy": ""}) as ydl:
            ydl.extract_info(url, download=False)
        one_extraction = len(log)
        log.clear()
        task = DownloadTask("extract-once", url, title="Once HLS")
        execute_download(task, str(isolated_env["download_dir"]), resolver=lambda *_: None)
    finally:
        server.shutdown()
        server.server_close()

    assert task.status == "completed", task.error_message
    assert (isolated_env["download_dir"] / "Once HLS.mp4").read_bytes() == b"".join(segments)
    playlist_requests = [path for _, path, _ in log if path.endswith(".m3u8")]
    # One extraction, plus the HLS downloader's own read of the playlist it was handed.
    assert len(playlist_requests) == one_extraction + 1
    assert sorted(path for _, path, _ in log if path.endswith(".ts")) == ["/0.ts", "/1.ts", "/2.ts"]


def test_429_holds_its_group_past_the_cooldown(throttle, clock):
    assert throttle.rate_limited("cdn.example.net", 30.0, group="example") == 30.0
    # A second provider whose request to the same host was refused during the cooldown is
    # held too, until the same moment: the host is equally sensitive for both.
    clock.now += 10
    assert throttle.rate_limited("cdn.example.net", None, group="mirror") is None
    assert throttle.group_held("example")
    assert throttle.group_held("mirror")
    assert not throttle.group_held("unrelated")

    clock.now += 20 + GROUP_HOLD_MARGIN_SECONDS - 1
    assert throttle.cooldown_remaining("cdn.example.net") == 0
    assert throttle.group_held("example")
    clock.now += 1
    assert not throttle.group_held("example")
    assert not throttle.group_held("mirror")

    # Without a group, a 429 holds nothing beyond the host's own cooldown.
    throttle.rate_limited("other.example", 30.0)
    assert not throttle.group_held("example")


def test_gate_shows_the_cooldown_as_the_429_arrives(throttle, clock):
    shown: list[float | None] = []
    gate = RequestGate("task-1", 0.0, _no_check, on_cooldown=shown.append, throttle=throttle)
    url = "https://example.net/seg-3.ts"

    gate.after(url, 429, "6")
    # Before the client's own retry sleep, not when its retry reaches the gate.
    assert shown == [6.0]

    gate.before(url)
    # The retry waited out the rest, counting down, and the wait was cleared exactly once.
    assert shown[0] == 6.0
    assert shown[-1] is None
    assert shown.count(None) == 1
    assert sum(clock.sleeps) == pytest.approx(6.0)


def test_gate_clears_a_shown_cooldown_that_ended_before_the_retry(throttle, clock):
    shown: list[float | None] = []
    gate = RequestGate("task-1", 0.0, _no_check, on_cooldown=shown.append, throttle=throttle)
    url = "https://example.net/seg-3.ts"

    gate.after(url, 429, "1")
    clock.now += 2.0  # The client slept past the cooldown before retrying.
    gate.before(url)
    # The retry went straight through, and still cleared the countdown the 429 showed.
    assert (shown, clock.sleeps) == ([1.0, None], [])

    gate.before(url)
    # Cleared once; requests without a shown wait say nothing.
    assert shown == [1.0, None]


def test_gate_shows_a_cooldown_another_task_started(throttle):
    shown: list[float | None] = []
    first = RequestGate("task-1", 0.0, _no_check, throttle=throttle)
    second = RequestGate("task-2", 0.0, _no_check, on_cooldown=shown.append, throttle=throttle)
    first.after("https://example.net/a.ts", 429, "9")
    # The second task's 429 was sent before the cooldown began: it joins it, and shows it.
    second.after("https://example.net/b.ts", 429, "60")
    assert shown == [9.0]


def test_gate_shows_nothing_without_a_429(throttle):
    shown: list[float | None] = []
    gate = RequestGate("task-1", 0.0, _no_check, on_cooldown=shown.append, throttle=throttle)
    gate.before("https://example.net/a.ts")
    gate.after("https://example.net/a.ts", 200)
    gate.after("https://example.net/b.ts", 429, "0")
    gate.before("https://example.net/b.ts")
    assert shown == []


def test_gate_holds_the_task_group(throttle, monkeypatch):
    monkeypatch.setattr("server.ratelimit.HOST_THROTTLE", throttle)
    gate = RequestGate("task-1", 0.0, _no_check, group="example")
    gate.after("https://cdn.example.net/seg1.ts", 200)
    assert not group_held("example")
    gate.after("https://cdn.example.net/seg2.ts", 429)
    assert group_held("example")
    assert not group_held(None)


def test_gate_holds_both_hosts_of_a_redirect_that_ends_in_429(throttle, caplog):
    gate = RequestGate("task-1", 0.0, _no_check, throttle=throttle)
    with caplog.at_level(logging.WARNING, logger="video_dl"):
        gate.after("https://example.com/watch/1", 429, "30", response_url="https://cdn.example.net/v/1.ts")
    # The CDN refused, so its direct requests wait; requests to the page host would lead there again.
    assert throttle.cooldown_remaining("cdn.example.net") == pytest.approx(30.0)
    assert throttle.cooldown_remaining("example.com") == pytest.approx(30.0)
    redirector = (
        "Task task-1: example.com redirected to cdn.example.net, which answered HTTP 429; "
        "pausing every request to example.com for 30s."
    )
    refuser = "Task task-1: cdn.example.net answered HTTP 429; pausing every request to it for 30s."
    assert [r.getMessage() for r in caplog.records] == [redirector, refuser]


@pytest.mark.parametrize(
    ("response_url", "cooling"),
    [
        (None, ["example.net"]),
        ("https://example.net/a.ts", ["example.net"]),
        ("https://example.net:8443/a.ts", ["example.net", "example.net:8443"]),
    ],
    ids=["no-response-url", "same-host", "other-port"],
)
def test_gate_keys_429_by_request_and_response_host(throttle, response_url, cooling):
    RequestGate("task-1", 0.0, _no_check, throttle=throttle).after(
        "https://example.net/a.ts", 429, "5", response_url=response_url,
    )
    hosts = ["example.net", "example.net:8443", "other.example"]
    assert [h for h in hosts if throttle.cooldown_remaining(h) > 0] == cooling


def test_redirected_request_refused_by_another_host_cools_both(isolated_env):
    class Refusing(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(429)
            self.send_header("Retry-After", "30")
            self.send_header("Content-Length", "0")
            self.end_headers()

        @override
        def log_message(self, format, *args):
            pass

    cdn = ThreadingHTTPServer(("127.0.0.1", 0), Refusing)
    cdn_url = f"http://127.0.0.1:{cdn.server_port}"

    class Redirecting(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"{cdn_url}/seg1.ts")
            self.send_header("Content-Length", "0")
            self.end_headers()

        @override
        def log_message(self, format, *args):
            pass

    page = ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
    for server in (cdn, page):
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    page_url = f"http://127.0.0.1:{page.server_port}"
    task = DownloadTask("redirect-429", f"{page_url}/watch")
    opts = {"quiet": True, "no_warnings": True, "proxy": "",
            REQUEST_GATE_PARAM: RequestGate(task.id, 0.0, _no_check)}
    try:
        with YoutubeDL(cast(Any, opts)) as ydl, pytest.raises(HTTPError) as refused:
            ydl.urlopen(f"{page_url}/hop")
        refused.value.close()
    finally:
        for server in (cdn, page):
            server.shutdown()
            server.server_close()

    assert refused.value.status == 429
    throttle = ratelimit.HOST_THROTTLE
    assert throttle.cooldown_remaining(f"127.0.0.1:{cdn.server_port}") == pytest.approx(30.0, abs=2)
    assert throttle.cooldown_remaining(f"127.0.0.1:{page.server_port}") == pytest.approx(30.0, abs=2)
