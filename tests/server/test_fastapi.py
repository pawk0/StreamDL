import asyncio
import json
import socket
import threading
import time

import httpx2
import pytest
import uvicorn

from server.app import StreamDLServer, create_app
from server.config import MAX_CONCURRENT, MAX_FREE_SPACE_MB, VALID_QUALITIES, VALID_TLS_MODES
from server.downloader import DownloadManager
from server.events import QueuePublisher
from server.models import SettingsPatch
from server.task import DownloadTask


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"url": " "},
        {"url": 123},
        {"url": "https://example.com/v.m3u8", "quality": "4k"},
        {"url": "https://example.com/v.m3u8", "format": "exe"},
        {"url": "https://example.com/v.m3u8", "headers": {"Cookie": 123}},
    ],
)
@pytest.mark.parametrize("path", ["/api/download", "/download"])
def test_download_validation(client, body, path):
    response = client.post(path, json=body)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
        "javascript:alert(1)",
        "data:video/mp4;base64,AAAA",
        "blob:https://example.com/0f8e7d6c",
        "chrome-extension://abcdef/video.mp4",
        "example.com/video.m3u8",
        "https://",
        "http:///video.mp4",
    ],
)
@pytest.mark.parametrize("path", ["/api/download", "/download"])
def test_download_rejects_non_http_urls(client, manager, url, path):
    response = client.post(path, json={"url": url})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "url"]
    assert "http:// or https://" in response.json()["detail"][0]["msg"]
    assert manager.tasks == {}


@pytest.mark.parametrize(
    ("url", "stored"),
    [
        ("https://example.com/master.m3u8", "https://example.com/master.m3u8"),
        ("http://127.0.0.1:8080/video.mp4", "http://127.0.0.1:8080/video.mp4"),
        ("HTTPS://Example.com/Video.mp4", "HTTPS://Example.com/Video.mp4"),
        ("  https://example.com/padded.mp4\n", "https://example.com/padded.mp4"),
    ],
)
def test_download_accepts_http_urls(client, manager, url, stored):
    response = client.post("/api/download", json={"url": url})
    assert response.status_code == 200
    assert manager.tasks[response.json()["task"]["id"]].url == stored


@pytest.mark.parametrize(
    ("page_url", "stored"),
    [
        ("https://www.example.com/watch/123", "https://www.example.com/watch/123"),
        ("  http://example.com/page?id=1#t=30\n", "http://example.com/page?id=1#t=30"),
        (None, None),
        ("", None),
        ("   ", None),
        ("javascript:alert(1)", None),
        ("chrome://newtab/", None),
        ("file:///home/user/page.html", None),
        ("https://", None),
        (123, None),
        (["https://example.com/"], None),
    ],
)
def test_download_page_url_is_kept_or_dropped(client, manager, page_url, stored):
    # The page URL is display only: an unusable one never blocks the download.
    response = client.post("/api/download", json={"url": "https://cdn.example.com/master.m3u8", "page_url": page_url})
    assert response.status_code == 200
    body = response.json()["task"]
    task = manager.tasks[body["id"]]
    assert task.page_url == stored
    assert body["page_url"] == stored
    assert "Referer" not in task.headers
    assert [t["page_url"] for t in client.get("/api/queue").json()["tasks"]] == [stored]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_concurrent", 0),
        ("max_concurrent", MAX_CONCURRENT + 1),
        ("max_concurrent_per_provider", 0),
        ("max_concurrent_per_provider", MAX_CONCURRENT + 1),
        ("providers", [{"name": "P", "max_concurrent": 0}]),
        ("providers", [{"name": "P", "max_concurrent": MAX_CONCURRENT + 1}]),
        ("concurrent_fragment_downloads", 0),
        ("concurrent_fragment_downloads", 17),
        ("tls_mode", "off"),
        ("default_quality", "4k"),
        ("default_format", "exe"),
        ("download_dir", ""),
        ("debug_logging", "yes"),
        ("debug_logging", 1),
        ("redact_logs", 1),
        ("deep_verify", 1),
    ],
)
def test_settings_validation(client, field, value):
    assert client.post("/api/settings", json={field: value}).status_code == 422


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_concurrent", 1),
        ("max_concurrent", MAX_CONCURRENT),
        ("max_concurrent_per_provider", 1),
        ("max_concurrent_per_provider", MAX_CONCURRENT),
        ("concurrent_fragment_downloads", 1),
        ("concurrent_fragment_downloads", 16),
        ("tls_mode", "strict"),
        ("tls_mode", "auto"),
        ("tls_mode", "permissive"),
        ("min_free_space_mb", 0),
        ("min_free_space_mb", MAX_FREE_SPACE_MB),
        ("debug_logging", True),
        ("debug_logging", False),
        ("redact_logs", True),
        ("deep_verify", True),
    ],
)
def test_settings_boundaries(field, value):
    assert SettingsPatch.model_validate({field: value}).model_dump(
        exclude_unset=True
    ) == {field: value}


@pytest.mark.parametrize(
    "patterns", ["*.example.com,*.example.org", ["*.example.com", "*.example.org"]]
)
def test_provider_patterns_and_partial_settings(client, patterns):
    before = client.get("/api/settings").json()["settings"]
    response = client.post(
        "/api/settings", json={"providers": [{"name": "Example", "patterns": patterns}]}
    )
    assert response.status_code == 200
    settings = response.json()["settings"]
    assert settings["providers"][0]["patterns"] == ["*.example.com", "*.example.org"]
    assert settings["download_dir"] == before["download_dir"]
    assert settings["max_concurrent"] == before["max_concurrent"]


@pytest.mark.parametrize("alias", ["tls_verify", "check_certificate"])
@pytest.mark.parametrize(("value", "mode"), [(False, "permissive"), (True, "auto")])
def test_legacy_tls_alias(client, alias, value, mode):
    if value:
        client.post("/api/settings", json={"tls_mode": "permissive"})
    assert client.post("/api/settings", json={alias: value}).json()["settings"]["tls_mode"] == mode


def test_docs_and_headers(client, manager):
    for path in ["/docs", "/redoc", "/openapi.json"]:
        assert client.get(path).status_code == 200
    schema = client.get("/openapi.json").json()
    assert "TaskResponse" in schema["components"]["schemas"]
    assert (
        "text/event-stream"
        in schema["paths"]["/api/events"]["get"]["responses"]["200"]["content"]
    )
    headers = {
        "rEfErEr": " https://example.com/raw ",
        "Cookie": "a=b; c=d",
        "Origin": "https://example.com",
        "User-Agent": " Raw Agent ",
    }
    response = client.post(
        "/download",
        json={
            "url": "https://example.com/raw?signature=a%2Bb",
            "headers": headers,
            "referer": "https://fallback.example.com/",
        },
    )
    assert response.status_code == 200
    task = manager.tasks[response.json()["task"]["id"]]
    assert task.headers == headers


def test_manager_lifecycle_is_explicit_and_idempotent(isolated_env):
    manager = DownloadManager()
    assert manager._dispatcher_thread is None
    manager.start()
    dispatcher = manager._dispatcher_thread
    assert dispatcher is not None
    manager.start()
    assert manager._dispatcher_thread is dispatcher
    task = manager.add_task("https://example.com/lifecycle")
    manager.stop()
    manager.stop()
    assert task.pause_requested
    assert not task.cancel_requested
    assert not dispatcher.is_alive()
    assert not manager.resume_task(task.id)


def test_manager_stop_wakes_idle_dispatcher(isolated_env):
    """stop() must interrupt the dispatcher's poll wait instead of sleeping it out."""
    manager = DownloadManager()
    manager.start()
    dispatcher = manager._dispatcher_thread
    assert dispatcher is not None
    started = time.monotonic()
    manager.stop()
    elapsed = time.monotonic() - started
    assert not dispatcher.is_alive()
    assert elapsed < 0.25


def test_add_task_wakes_dispatcher(manager):
    """A new task starts without waiting out the dispatcher's poll interval."""
    task = manager.add_task("https://example.com/prompt-dispatch")
    deadline = time.monotonic() + 0.25
    while task.status == "queued" and time.monotonic() < deadline:
        time.sleep(0.005)
    assert task.status == "downloading"


def test_publisher_latest_only_idle_and_recovery():
    async def scenario():
        state = {"value": 0}
        calls = 0
        fail = False

        def snapshot():
            nonlocal calls
            calls += 1
            if fail:
                raise OSError("temporary read failure")
            return dict(state)

        publisher = QueuePublisher(snapshot, interval=0.01)
        assert publisher.heartbeat == 15
        await asyncio.sleep(0.025)
        assert calls == 0
        first = await publisher.subscribe()
        assert await first.get() == {"value": 0}
        second = await publisher.subscribe()
        assert await second.get() == {"value": 0}
        await asyncio.sleep(0.025)
        assert first.empty()
        assert second.empty()
        fail = True
        await asyncio.sleep(0.025)
        fail = False
        state["value"] = 1
        await asyncio.sleep(0.025)
        state["value"] = 2
        await asyncio.sleep(0.025)
        assert first.qsize() == second.qsize() == 1
        assert await first.get() == await second.get() == {"value": 2}
        await publisher.unsubscribe(first)
        await publisher.unsubscribe(second)
        before = calls
        await asyncio.sleep(0.025)
        assert calls == before
        assert publisher._task is None
        third = await publisher.subscribe()
        assert await third.get() == {"value": 2}
        await publisher.unsubscribe(third)
        await publisher.stop()

    asyncio.run(scenario())


def test_state_that_changes_back_during_a_subscription_reaches_everyone():
    async def scenario():
        state = {"value": "A"}
        publisher = QueuePublisher(lambda: dict(state), interval=0.01)
        first = await publisher.subscribe()
        assert first.get_nowait() == {"value": "A"}
        # The new subscriber sees B, which is gone again before the next publication.
        state["value"] = "B"
        second = await publisher.subscribe()
        assert first.get_nowait() == second.get_nowait() == {"value": "B"}
        state["value"] = "A"
        for queue in (first, second):
            assert await asyncio.wait_for(queue.get(), timeout=2) == {"value": "A"}
        await publisher.stop()

    asyncio.run(scenario())


def test_shutdown_during_subscription_snapshot():
    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def snapshot():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("Snapshot was not released")
            return {"value": 1}

        publisher = QueuePublisher(snapshot)
        stream = publisher.stream()
        pending = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            await publisher.stop()
            release.set()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, timeout=2)
            assert not publisher._subscribers
            assert publisher._task is None
            late = await publisher.subscribe()
            assert late.get_nowait() is None
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await stream.aclose()
            await publisher.stop()

    asyncio.run(scenario())


@pytest.fixture
def streaming_server(isolated_env, monkeypatch):
    def local_download(task, report_status, claim_name=None):
        report_status(task, "downloading", None)
        while not task.pause_requested and not task.cancel_requested:
            time.sleep(0.01)

    monkeypatch.setattr("server.downloader.execute_download", local_download)
    app = create_app(isolated_env["manager"])
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    server = StreamDLServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    app.state.publisher.heartbeat = 0.1
    yield f"http://127.0.0.1:{port}", app, server, thread
    server.should_exit = True
    thread.join(6)
    sock.close()
    assert not thread.is_alive()


def next_event(lines):
    event = []
    for line in lines:
        if line:
            event.append(line)
        elif event:
            return event
    raise AssertionError("SSE stream ended")


def test_sse_wire_snapshot_change_heartbeat_reconnect(streaming_server):
    base, app, _, _ = streaming_server
    with httpx2.Client(base_url=base, timeout=3) as client:
        expected = client.get("/api/queue").json()
        with client.stream("GET", "/api/events") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["cache-control"] == "no-cache"
            assert response.headers["x-accel-buffering"] == "no"
            lines = response.iter_lines()
            event = next_event(lines)
            assert "event: queue" in event
            assert "retry: 3000" in event
            assert (
                json.loads(
                    next(line[6:] for line in event if line.startswith("data: "))
                )
                == expected
            )
            assert next_event(lines) == [": heartbeat"]
            result = client.post(
                "/api/download", json={"url": "https://example.com/wire"}
            )
            assert result.status_code == 200
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                event = next_event(lines)
                data = next(
                    (line[6:] for line in event if line.startswith("data: ")), None
                )
                if data and json.loads(data)["tasks"]:
                    break
            else:
                pytest.fail("No changed queue event")
        deadline = time.monotonic() + 2
        while app.state.publisher._subscribers and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not app.state.publisher._subscribers
        with client.stream(
            "GET", "/api/events", headers={"Last-Event-ID": "obsolete"}
        ) as response:
            event = next_event(response.iter_lines())
            snapshot = json.loads(
                next(line[6:] for line in event if line.startswith("data: "))
            )
            assert snapshot == client.get("/api/queue").json()
            assert not any(line.startswith("id:") for line in event)


@pytest.mark.parametrize(
    "total_bytes",
    [0, 136592385, 136592385.88235295],
    ids=["unknown", "exact-size", "fractional-estimate"],
)
def test_queue_and_sse_accept_estimated_sizes(streaming_server, manager, total_bytes):
    task = DownloadTask("estimated-size", "https://example.com/estimate")
    task.status = "paused"
    task.pause_requested = True
    task.total_bytes = total_bytes
    with manager._lock:
        manager.tasks[task.id] = task
        manager.task_order.append(task.id)

    base, _, _, _ = streaming_server
    with httpx2.Client(base_url=base, timeout=3) as client:
        response = client.get("/api/queue")
        assert response.status_code == 200
        snapshot = response.json()
        assert snapshot["tasks"][0]["total_bytes"] == total_bytes
        with client.stream("GET", "/api/events") as stream:
            event = next_event(stream.iter_lines())
            data = next(line[6:] for line in event if line.startswith("data: "))
            assert json.loads(data) == snapshot


@pytest.mark.parametrize("active_fragments", [None, 3], ids=["no-fragments", "fragmented"])
def test_queue_and_sse_report_active_fragments_and_stream_type(streaming_server, manager, active_fragments):
    task = DownloadTask("fragments", "https://example.com/master.m3u8")
    task.status = "downloading"
    task.active_fragments = active_fragments
    with manager._lock:
        manager.tasks[task.id] = task
        manager.task_order.append(task.id)

    base, _, _, _ = streaming_server
    with httpx2.Client(base_url=base, timeout=3) as client:
        snapshot = client.get("/api/queue").json()
        assert snapshot["tasks"][0]["active_fragments"] == active_fragments
        assert snapshot["tasks"][0]["stream_type"] == "hls"
        with client.stream("GET", "/api/events") as stream:
            event = next_event(stream.iter_lines())
            data = next(line[6:] for line in event if line.startswith("data: "))
            assert json.loads(data)["tasks"][0]["active_fragments"] == active_fragments
            assert json.loads(data)["tasks"][0]["stream_type"] == "hls"


def test_uvicorn_shutdown_with_open_stream(streaming_server, caplog):
    base, _, server, thread = streaming_server
    with httpx2.stream("GET", base + "/api/events", timeout=3) as response:
        assert "event: queue" in next_event(response.iter_lines())
        server.should_exit = True
        thread.join(6)
        assert not thread.is_alive()
    assert "timeout graceful shutdown exceeded" not in caplog.text
    assert "Exception in ASGI application" not in caplog.text


def test_shutdown_join_budget_preserves_partials(isolated_env, caplog):
    manager = DownloadManager()
    task = manager.add_task("https://example.com/partial")
    task.status = "downloading"
    partial = isolated_env["download_dir"] / "retained.mp4.part"
    partial.write_bytes(b"partial data")
    release = threading.Event()
    worker = threading.Thread(target=release.wait, daemon=True)
    worker.start()
    manager._active_threads[task.id] = worker
    try:
        started = time.monotonic()
        manager.stop(timeout=0.05)
        assert time.monotonic() - started < 0.5
        assert task.pause_requested
        assert not task.cancel_requested
        assert not task.resume_requested
        assert partial.read_bytes() == b"partial data"
        assert "timed out" in caplog.text
    finally:
        release.set()
        worker.join(1)


@pytest.mark.parametrize(
    "body", [{"download_dir": "   "}, {"providers": [{"name": " "}]}]
)
def test_blank_settings_rejected(client, body):
    assert client.post("/api/settings", json=body).status_code == 422


def test_domain_error_docs_and_request_examples(client):
    schema = client.get("/openapi.json").json()
    assert "409" in schema["paths"]["/api/download"]["post"]["responses"]
    assert "403" in schema["paths"]["/api/open-file/{task_id}"]["post"]["responses"]
    assert schema["components"]["schemas"]["DownloadRequest"]["examples"]
    assert schema["components"]["schemas"]["SettingsPatch"]["examples"]
    # Responses reuse the Settings TypedDict, so its Literal choices reach the schema.
    settings = schema["components"]["schemas"]["Settings"]["properties"]
    assert settings["tls_mode"]["enum"] == list(VALID_TLS_MODES)
    assert settings["default_quality"]["enum"] == list(VALID_QUALITIES)


@pytest.mark.parametrize(
    "path", ["/static/css/style.css", "/static/js/app.js", "/static/js/ui.js", "/static/favicon.ico"]
)
def test_static_assets_require_revalidation(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]

    revalidated = client.get(path, headers={"If-None-Match": etag})
    assert revalidated.status_code == 304
    assert revalidated.headers["cache-control"] == "no-cache"
    assert revalidated.headers["etag"] == etag


def test_root_favicon_redirects_to_static_icon(client):
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.history[0].status_code == 308
    assert str(response.url).endswith("/static/favicon.ico")
    assert response.content.startswith(b"\x00\x00\x01\x00")  # ICO header
    assert '<link rel="icon" href="/static/favicon.ico"' in client.get("/").text


def test_provider_save_from_a_stale_list_is_refused(client):
    loaded = client.get("/api/settings").json()["settings"]["providers"]
    first = [*loaded, {"id": "one", "name": "One", "patterns": ["*one.com*"]}]
    second = [*loaded, {"id": "two", "name": "Two", "patterns": ["*two.com*"]}]

    assert client.post("/api/settings", json={"providers": first, "expected_providers": loaded}).status_code == 200
    refused = client.post(
        "/api/settings", json={"providers": second, "expected_providers": loaded, "max_concurrent": 7})
    assert refused.status_code == 409
    assert refused.json()["success"] is False
    saved = client.get("/api/settings").json()["settings"]
    assert [p["id"] for p in saved["providers"]] == [p["id"] for p in first]
    assert saved["max_concurrent"] != 7

    # From the current list it is accepted, and without one it replaces the list as before.
    current = saved["providers"]
    assert client.post("/api/settings", json={"providers": second, "expected_providers": current}).status_code == 200
    assert client.post("/api/settings", json={"providers": []}).json()["settings"]["providers"] == []


def test_overlapping_settings_updates_apply_in_save_order(client, manager, monkeypatch):
    applying, release = threading.Event(), threading.Event()
    applied = []

    def rematch(settings):
        if not applied and not applying.is_set():
            applying.set()
            assert release.wait(5)
        applied.append(settings["max_concurrent"])

    monkeypatch.setattr(manager, "rematch_providers", rematch)
    posts = [
        threading.Thread(target=client.post, args=("/api/settings",), kwargs={"json": {"max_concurrent": n}})
        for n in (4, 5)
    ]
    posts[0].start()
    try:
        assert applying.wait(5)
        posts[1].start()
        # Time for the second update to overtake the first, if nothing held it back.
        posts[1].join(0.2)
        assert applied == []
    finally:
        release.set()
    for post in posts:
        post.join(5)
    assert applied == [4, 5]
