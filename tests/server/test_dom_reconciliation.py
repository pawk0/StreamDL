import copy
import json
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

from server.app import FORM_LIMITS
from server.config import DEFAULT_SETTINGS

INDEX_HTML_PATH = Path(__file__).resolve().parent.parent.parent / "server" / "templates" / "index.html"
APP_JS_PATH = Path(__file__).resolve().parent.parent.parent / "server" / "static" / "js" / "app.js"
BASE_TEST_URL = "http://localhost:17921"


def saved_settings(**overrides):
    """Settings as /api/settings returns them: complete, so the dashboard needs no fallbacks."""
    return {**copy.deepcopy(DEFAULT_SETTINGS), "providers": [], "download_dir": "d", **overrides}


@pytest.fixture(scope="module")
def browser_context():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


def test_dom_reconciliation_preserves_card_elements(browser_context):
    """Verify that renderTasks updates cards in place rather than destroying and recreating DOM nodes."""
    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)

    html_content = INDEX_HTML_PATH.read_text(encoding="utf-8")

    current_tasks = [
        {
            "id": "task-alpha",
            "title": "Alpha Stream",
            "url": "https://example.com/alpha.mp4",
            "quality": "1080p",
            "format": "mp4",
            "status": "downloading",
            "downloaded_str": "10MB",
            "total_str": "100MB",
            "speed": "2MB/s",
            "eta": "45s",
            "progress": 10.0,
            "provider": "Direct",
            "provider_id": "direct",
        },
        {
            "id": "task-beta",
            "title": "Beta Stream",
            "url": "https://example.com/beta.mp4",
            "quality": "720p",
            "format": "mp4",
            "status": "queued",
            "progress": 0.0,
            "provider": "Direct",
            "provider_id": "direct",
        },
    ]

    page.route(
        f"{BASE_TEST_URL}/",
        lambda route: route.fulfill(status=200, content_type="text/html", body=html_content),
    )
    page.route(
        f"{BASE_TEST_URL}/static/js/*.js",
        lambda route: route.fulfill(status=200, content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")),
    )
    page.route(
        f"{BASE_TEST_URL}/api/queue",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "tasks": current_tasks,
                "providers": [],
                "max_concurrent": 3,
            }),
        ),
    )

    page.goto(f"{BASE_TEST_URL}/")
    page.wait_for_selector('.task-item[data-id="task-alpha"]', timeout=5000)

    # Store references to initial DOM elements
    page.evaluate("""
        window.__cardAlpha = document.querySelector('.task-item[data-id="task-alpha"]');
        window.__cardBeta = document.querySelector('.task-item[data-id="task-beta"]');
    """)

    # Update tasks: Alpha progressed to 85%, Beta started downloading
    current_tasks[0]["progress"] = 85.0
    current_tasks[0]["downloaded_str"] = "85MB"
    current_tasks[0]["speed"] = "5MB/s"
    current_tasks[1]["status"] = "downloading"
    current_tasks[1]["progress"] = 15.0

    # Refresh directly; evaluate awaits the returned promise, then wait for the render.
    page.evaluate("window.__testFetchQueue()")
    page.wait_for_function(
        """document.querySelector('.task-item[data-id="task-alpha"] .progress-bar-fill')"""
        """?.getAttribute('style')?.includes('85%')""",
        timeout=5000,
    )

    # Assert that the EXACT same DOM nodes are preserved in memory
    is_alpha_preserved = page.evaluate("""
        document.querySelector('.task-item[data-id="task-alpha"]') === window.__cardAlpha
    """)
    is_beta_preserved = page.evaluate("""
        document.querySelector('.task-item[data-id="task-beta"]') === window.__cardBeta
    """)

    assert is_alpha_preserved, "Card for task-alpha was recreated instead of reconciled in-place!"
    assert is_beta_preserved, "Card for task-beta was recreated instead of reconciled in-place!"

    # Verify that in-place updates took effect
    fill_width = page.locator('.task-item[data-id="task-alpha"] .progress-bar-fill').get_attribute("style")
    assert "85%" in fill_width

    alpha_metrics = page.locator('.task-item[data-id="task-alpha"] .task-metrics').inner_text()
    assert "85MB" in alpha_metrics
    assert "5MB/s" in alpha_metrics

    page.close()


def test_dom_reconciliation_task_lifecycle_and_delegation(browser_context):
    """Verify adding, completing, clearing tasks and delegated button actions."""
    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)

    html_content = INDEX_HTML_PATH.read_text(encoding="utf-8")

    cancel_called = []
    open_called = []

    tasks_state = [
        {
            "id": "task-running",
            "title": "Active Download",
            "url": "https://example.com/active.mp4",
            "quality": "1080p",
            "format": "mp4",
            "status": "downloading",
            "progress": 50.0,
            "provider": "Direct",
            "provider_id": "direct",
        },
        {
            "id": "task-done",
            "title": "Finished Download",
            "url": "https://example.com/done.mp4",
            "quality": "best",
            "format": "mp4",
            "status": "completed",
            "filename": "done.mp4",
            "file_size": 52428800,
            "file_size_str": "50.0 MB",
            "progress": 100.0,
            "provider": "Direct",
            "provider_id": "direct",
        },
    ]

    page.route(
        f"{BASE_TEST_URL}/",
        lambda route: route.fulfill(status=200, content_type="text/html", body=html_content),
    )
    page.route(
        f"{BASE_TEST_URL}/static/js/*.js",
        lambda route: route.fulfill(status=200, content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")),
    )
    page.route(
        f"{BASE_TEST_URL}/api/queue",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "tasks": tasks_state,
                "providers": [],
                "max_concurrent": 3,
            }),
        ),
    )
    page.route(
        f"{BASE_TEST_URL}/api/cancel/*",
        lambda route: (
            cancel_called.append(route.request.url),
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"success": True})),
        ),
    )
    page.route(
        f"{BASE_TEST_URL}/api/open-file/*",
        lambda route: (
            open_called.append(route.request.url),
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"success": True})),
        ),
    )

    page.goto(f"{BASE_TEST_URL}/")
    page.wait_for_selector('.task-item[data-id="task-running"]', timeout=5000)

    # Reconcile multiple times
    for _ in range(3):
        page.evaluate("window.__testFetchQueue()")

    # Click cancel on task-running
    with page.expect_response(f"{BASE_TEST_URL}/api/cancel/*"):
        page.locator('.task-item[data-id="task-running"] .btn-cancel').click()
    assert any("task-running" in url for url in cancel_called)

    assert page.locator('.task-item[data-id="task-done"] .task-file-size').inner_text() == "50.0 MB"
    assert page.locator('.task-item[data-id="task-running"] .task-file-size').count() == 0

    # Click play on task-done
    with page.expect_response(f"{BASE_TEST_URL}/api/open-file/*"):
        page.locator('.task-item[data-id="task-done"] .btn-open-file').click()
    assert any("task-done" in url for url in open_called)

    page.close()


@pytest.mark.parametrize('selector', ['.task-title', '.task-url', '.task-metrics', '.task-error-text'])
def test_selection_survives_queue_refresh(browser_context, selector):
    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)
    task = {
        'id': 'selected-task',
        'title': 'A title to copy',
        'url': 'https://example.com/video.mp4',
        'status': 'failed' if selector == '.task-error-text' else 'downloading',
        'error_message': 'An error to copy',
        'progress': 10,
        'downloaded_str': '10MB',
    }
    other_task = {**task, 'id': 'other-task', 'status': 'downloading'}
    page.route('**/*', lambda route: route.abort())
    page.route(
        f'{BASE_TEST_URL}/',
        lambda route: route.fulfill(content_type='text/html', body=INDEX_HTML_PATH.read_text(encoding='utf-8')),
    )
    page.route(
        f'{BASE_TEST_URL}/static/js/*.js',
        lambda route: route.fulfill(content_type='application/javascript', body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")),
    )
    page.route(
        f'{BASE_TEST_URL}/api/queue',
        lambda route: route.fulfill(json={'tasks': [task, other_task]}),
    )
    # Control refreshes explicitly to avoid timing-dependent assertions.
    page.add_init_script('window.setInterval = () => 0;')
    try:
        page.goto(f'{BASE_TEST_URL}/')
        page.wait_for_selector('.task-item')
        selected_text = page.evaluate('''selector => {
            const node = document.querySelector('.task-item ' + selector);
            const range = document.createRange();
            range.selectNodeContents(node);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            return selection.toString();
        }''', selector)
        assert selected_text

        # An unchanged poll must not move cards and destroy the selection.
        page.evaluate('window.__testFetchQueue()')
        assert page.evaluate('window.getSelection().toString()') == selected_text

        task['progress'] = 85
        task['downloaded_str'] = '85MB'
        other_task['progress'] = 60
        page.evaluate('window.__testFetchQueue()')
        assert page.evaluate('window.getSelection().toString()') == selected_text
        assert '60%' in page.locator('[data-id="other-task"] .progress-bar-fill').get_attribute('style')

        # The selected card catches up on the first refresh after deselection.
        page.evaluate('window.getSelection().removeAllRanges()')
        page.evaluate('window.__testFetchQueue()')
        assert '85%' in page.locator('[data-id="selected-task"] .progress-bar-fill').get_attribute('style')
    finally:
        page.close()


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_clear_individual_task(browser_context, status):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)
    tasks = [
        {"id": "target", "title": "Finished", "status": status, "progress": 100},
        {"id": "other", "title": "Running", "status": "downloading", "progress": 25},
    ]
    requests = []
    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(
        content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={"tasks": tasks}))

    def clear(route):
        requests.append((route.request.url, route.request.method))
        tasks.pop(0)
        route.fulfill(json={"success": True})

    page.route(f"{BASE_TEST_URL}/api/clear/target", clear)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator('[data-id="other"] .btn-clear-task')).to_have_count(0)
        page.get_by_role("button", name="Clear task", exact=True).click()
        expect(page.locator('.task-item[data-id="target"]')).to_have_count(0)
        expect(page.locator('.task-item[data-id="other"]')).to_be_visible()
        assert requests == [(f"{BASE_TEST_URL}/api/clear/target", "POST")]
    finally:
        page.close()


def test_pause_resume_dashboard_controls(browser_context):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)
    task = {
        "id": "pause-test", "title": "Pause Test", "url": "https://example.com/video.mp4",
        "quality": "best", "format": "mp4", "status": "downloading", "progress": 25,
        "downloaded_str": "25MB", "total_str": "100MB", "speed": "1MB/s", "eta": "75s",
    }
    actions = []
    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(
        content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(
        content_type="application/json", body=json.dumps({"tasks": [task], "providers": [], "max_concurrent": 1})))

    def control(route):
        action = route.request.url.split("/")[-2]
        actions.append((action, route.request.method))
        task["status"] = {"pause": "paused", "resume": "queued", "start": "downloading"}[action]
        route.fulfill(content_type="application/json", body=json.dumps({"success": True}))

    page.route(f"{BASE_TEST_URL}/api/pause/*", control)
    page.route(f"{BASE_TEST_URL}/api/resume/*", control)
    page.route(f"{BASE_TEST_URL}/api/start/*", control)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.get_by_role("button", name="Pause download", exact=True).click()
        expect(page.locator(".badge-paused")).to_have_text("Paused")
        expect(page.get_by_role("button", name="Cancel download", exact=True)).to_be_visible()
        page.locator('[data-filter="active"]').click()
        expect(page.get_by_role("button", name="Resume download", exact=True)).to_be_visible()
        page.get_by_role("button", name="Resume download", exact=True).click()
        expect(page.locator(".badge-queued")).to_have_text("Queued #1")
        page.get_by_role("button", name="Start download now", exact=True).click()
        expect(page.locator(".badge-downloading")).to_have_text("Downloading")
        expect(page.get_by_role("button", name="Pause download", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Start download now", exact=True)).to_have_count(0)
        assert actions == [("pause", "POST"), ("resume", "POST"), ("start", "POST")]
    finally:
        page.close()


@pytest.mark.parametrize("interaction", ["pointer", "keyboard", "pending-request"])
def test_pause_control_survives_progress_refresh(browser_context, interaction):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)
    task = {
        "id": "stable-button", "title": "Running download", "url": "https://example.com/video.mp4",
        "status": "downloading", "progress": 10, "downloaded_str": "10MB", "total_str": "100MB",
    }
    requests = []
    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(
        content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={"tasks": [task]}))
    page.route(f"{BASE_TEST_URL}/api/pause/*", lambda route: requests.append(route))
    page.add_init_script("window.setInterval = () => 0;")
    try:
        page.goto(f"{BASE_TEST_URL}/")
        button = page.get_by_role("button", name="Pause download", exact=True)
        expect(button).to_be_visible()
        page.evaluate("window.originalPause = document.querySelector('.btn-pause')")
        if interaction == "pointer":
            button.hover()
            page.mouse.down()
        elif interaction == "keyboard":
            button.focus()
        else:
            button.click()
            expect(button).to_be_disabled()

        for progress in (25, 50, 75):
            task["progress"] = progress
            task["downloaded_str"] = f"{progress}MB"
            page.evaluate("window.__testFetchQueue()")
            expect(page.locator(".progress-bar-fill")).to_have_attribute("style", f"width: {progress}%;")
            assert page.evaluate("window.originalPause === document.querySelector('.btn-pause')")
            if interaction == "pointer":
                assert button.evaluate("node => node.matches(':hover')")
            elif interaction == "keyboard":
                expect(button).to_be_focused()
            else:
                expect(button).to_be_disabled()

        if interaction == "pointer":
            page.mouse.up()
        elif interaction == "keyboard":
            page.keyboard.press("Enter")
        expect(button).to_be_disabled()
        assert len(requests) == 1
        requests[0].fulfill(json={"success": True})
        expect(button).to_be_enabled()
    finally:
        page.close()


def test_dashboard_settings_mapping_and_download_workflow(browser_context):
    """Exercise the module boundaries with the real module loader and mocked API."""
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)
    settings = saved_settings(download_dir="test-downloads")
    downloads = []
    task = {
        "id": "mapping-task", "title": "Sample", "url": "https://example.com/video.mp4",
        "status": "queued", "provider_id": "example.com", "provider": "example.com",
    }

    def settings_response(route):
        if route.request.method == "POST":
            settings.update(route.request.post_data_json)
        route.fulfill(json={"success": True, "settings": settings})

    def download_response(route):
        downloads.append(route.request.post_data_json)
        route.fulfill(json={"success": True})

    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(
        content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript",
        body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={
        "tasks": [task], "providers": settings["providers"], "max_concurrent": settings["max_concurrent"],
    }))
    page.route(f"{BASE_TEST_URL}/api/settings", settings_response)
    page.route(f"{BASE_TEST_URL}/api/download", download_response)
    page.add_init_script("window.setInterval = () => 0;")
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(".btn-map-provider").click()
        expect(page.locator("#modal-map-provider")).to_have_class("modal-backdrop open")
        page.locator("#input-new-provider-name").fill("Example")
        page.locator("#btn-submit-new-provider").click()
        expect(page.locator("#modal-map-provider")).not_to_have_class("modal-backdrop open")
        assert settings["providers"][0]["patterns"] == ["*example.com*"]
        # A blank limit inherits the global per-provider default.
        assert settings["providers"][0]["max_concurrent"] is None

        # A fresh queue response supplies providers to the mapping controller.
        page.locator(".btn-map-provider").click()
        expect(page.locator("#select-existing-provider option")).to_have_text("Example (default limit: 1)")
        page.keyboard.press("Escape")
        expect(page.locator("#modal-map-provider")).not_to_have_class("modal-backdrop open")

        page.locator("#btn-open-settings").click()
        expect(page.locator(".provider-name-input")).to_have_value("Example")
        page.locator("#setting-folder").fill("updated-downloads")
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#modal-settings")).not_to_have_class("modal-backdrop open")
        assert settings["download_dir"] == "updated-downloads"
        assert settings["providers"][0]["max_concurrent"] is None

        page.locator('.tab-btn[data-filter="completed"]').click()
        expect(page.locator(".task-item")).to_have_count(0)
        page.locator('.tab-btn[data-filter="all"]').click()
        expect(page.locator(".task-item")).to_have_count(1)
        page.locator("#input-url").fill("https://example.com/new.mp4")
        page.locator('#form-download button[type="submit"]').click()
        expect(page.locator("#input-url")).to_have_value("")
        assert downloads == [{"url": "https://example.com/new.mp4", "quality": "best", "format": "mp4"}]
    finally:
        page.close()


def test_dashboard_download_form_uses_saved_default_quality_and_format(browser_context):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.add_init_script("""
        window.EventSource = class { constructor() {} addEventListener() {} close() {} };
        window.setInterval = () => 0;
    """)
    settings = saved_settings(default_quality="720p", default_format="mkv")
    downloads = []

    def settings_response(route):
        if route.request.method == "POST":
            settings.update(route.request.post_data_json)
        route.fulfill(json={"success": True, "settings": settings})

    def download_response(route):
        downloads.append(route.request.post_data_json)
        route.fulfill(json={"success": True})

    page.route("**/*", lambda route: route.abort())
    rendered = Environment(loader=FileSystemLoader(INDEX_HTML_PATH.parent), autoescape=True).get_template(
        INDEX_HTML_PATH.name
    ).render(settings=settings, limits=FORM_LIMITS)
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(content_type="text/html", body=rendered))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript",
        body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={"tasks": [], "providers": []}))
    page.route(f"{BASE_TEST_URL}/api/settings", settings_response)
    page.route(f"{BASE_TEST_URL}/api/download", download_response)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator("#select-quality")).to_have_value("720p")
        expect(page.locator("#select-format")).to_have_value("mkv")

        page.locator("#input-url").fill("https://example.com/a.mp4")
        page.locator('#form-download button[type="submit"]').click()
        expect(page.locator("#input-url")).to_have_value("")
        assert downloads[-1] == {"url": "https://example.com/a.mp4", "quality": "720p", "format": "mkv"}

        # Saving new defaults in the settings modal updates the download form.
        page.locator("#select-quality").select_option("best")
        page.locator("#btn-open-settings").click()
        # The modal opens only after its fields are filled from /api/settings.
        expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")
        page.locator("#setting-quality").select_option("480p")
        page.locator("#setting-format").select_option("mp4")
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#modal-settings")).not_to_have_class("modal-backdrop open")
        expect(page.locator("#select-quality")).to_have_value("480p")
        expect(page.locator("#select-format")).to_have_value("mp4")
    finally:
        page.close()


def test_sse_status_reconnect_lifecycle_and_stale_refresh(browser_context):
    page = browser_context.new_page()
    page.route('**/*', lambda route: route.abort())
    page.route(f'{BASE_TEST_URL}/', lambda route: route.fulfill(content_type='text/html', body=INDEX_HTML_PATH.read_text(encoding='utf-8')))
    page.route(f'{BASE_TEST_URL}/static/js/*.js', lambda route: route.fulfill(content_type='application/javascript', body=(APP_JS_PATH.parent / route.request.url.rsplit('/', 1)[-1]).read_text(encoding='utf-8')))
    page.add_init_script("""
        window.__sources = [];
        window.EventSource = class {
            constructor(url) { this.handlers = {}; this.closed = false; window.__sources.push(this); }
            addEventListener(name, callback) { this.handlers[name] = callback; }
            close() { this.closed = true; }
        };
        window.__emit = data => window.__sources.at(-1).handlers.queue({data: JSON.stringify(data)});
        window.__refreshes = 0;
        window.fetch = () => {
            window.__refreshes++;
            return new Promise(resolve => window.__resolveRefresh = data => resolve({ok:true, json:async () => data}));
        };
    """)
    try:
        page.goto(BASE_TEST_URL)
        page.wait_for_function('window.__sources.length === 1')
        assert page.locator('#server-status-text').inner_text() == 'Connecting'
        assert page.evaluate('window.__refreshes') == 0
        page.evaluate("window.__emit({tasks:[], providers:[]})")
        assert page.locator('#server-status-text').inner_text() == 'Connected'
        page.evaluate("window.__sources[0].onerror()")
        assert page.locator('#server-status-text').inner_text() == 'Reconnecting'
        page.evaluate("window.__testFetchQueue(); window.__emit({tasks:[{id:'fresh',title:'Fresh SSE',status:'queued'}],providers:[]}); window.__resolveRefresh({tasks:[],providers:[]})")
        page.wait_for_selector('.task-item[data-id="fresh"]')
        assert page.locator('#server-status-text').inner_text() == 'Connected'
        assert page.locator('.task-item').count() == 1
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
        assert page.evaluate('window.__sources[0].closed')
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow'))")
        assert page.evaluate('window.__sources.length') == 2
        assert page.locator('#server-status-text').inner_text() == 'Reconnecting'
        page.evaluate("window.__sources[1].handlers.queue({data:'invalid'})")
        assert page.locator('#server-status-text').inner_text() == 'Reconnecting'
        assert page.locator('.task-item').count() == 1
        page.evaluate("window.__emit({tasks:[],providers:[]})")
        assert page.locator('#server-status-text').inner_text() == 'Connected'
    finally:
        page.close()


def test_sse_status_pill_states_and_retry_after_http_error(browser_context):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.clock.install()
    page.route('**/*', lambda route: route.abort())
    page.route(f'{BASE_TEST_URL}/', lambda route: route.fulfill(content_type='text/html', body=INDEX_HTML_PATH.read_text(encoding='utf-8')))
    page.route(f'{BASE_TEST_URL}/static/js/*.js', lambda route: route.fulfill(content_type='application/javascript', body=(APP_JS_PATH.parent / route.request.url.rsplit('/', 1)[-1]).read_text(encoding='utf-8')))
    page.add_init_script("""
        window.__sources = [];
        window.EventSource = class {
            constructor(url) { this.handlers = {}; this.readyState = 0; window.__sources.push(this); }
            addEventListener(name, callback) { this.handlers[name] = callback; }
            close() { this.readyState = 2; }
        };
        window.__emit = data => window.__sources.at(-1).handlers.queue({data: JSON.stringify(data)});
        window.__fail = readyState => { const s = window.__sources.at(-1); s.readyState = readyState; s.onerror(); };
        window.fetch = () => new Promise(() => {});
    """)
    pill = page.locator('#server-status-pill')
    try:
        page.goto(BASE_TEST_URL)
        page.wait_for_function('window.__sources.length === 1')
        assert pill.get_attribute('role') == 'status'
        expect(pill).to_have_class('status-indicator connecting')
        page.evaluate("window.__emit({tasks:[], providers:[]})")
        expect(pill).to_have_class('status-indicator online')
        assert 'Live' in pill.get_attribute('title')
        # A dropped connection is first a blip; a failed browser retry means the server is down.
        page.evaluate("window.__fail(0)")
        expect(pill).to_have_class('status-indicator reconnecting')
        page.evaluate("window.__fail(0)")
        expect(pill).to_have_class('status-indicator offline')
        assert page.locator('#server-status-text').inner_text() == 'Offline'
        assert 'out of date' in pill.get_attribute('title')
        # An HTTP error response ends the browser's own retries; the dashboard opens a new stream.
        page.evaluate("window.__fail(2)")
        page.clock.run_for(2900)
        assert page.evaluate('window.__sources.length') == 1
        page.clock.run_for(200)
        assert page.evaluate('window.__sources.length') == 2
        page.evaluate("window.__emit({tasks:[], providers:[]})")
        expect(pill).to_have_class('status-indicator online')
    finally:
        page.close()


@pytest.mark.parametrize(("body", "expected"), [
    (None, "Fallback"),
    ({"error": "Domain error"}, "Domain error"),
    ({"detail": "Request error"}, "Request error"),
    ({"detail": [{"loc": ["body", "providers", 0, "name"], "msg": "Required", "input": "secret", "ctx": {"secret": "hidden"}}]}, "providers.0.name: Required"),
])
def test_dashboard_validation_errors_exclude_inputs(browser_context, body, expected):
    page = browser_context.new_page()
    page.route('**/*', lambda route: route.abort())
    page.route(f'{BASE_TEST_URL}/', lambda route: route.fulfill(content_type='text/html', body='<html></html>'))
    page.route(f'{BASE_TEST_URL}/static/js/ui.js', lambda route: route.fulfill(content_type='application/javascript', body=(APP_JS_PATH.parent / 'ui.js').read_text(encoding='utf-8')))
    try:
        page.goto(BASE_TEST_URL)
        result = page.evaluate("""async body => {
            const {apiError} = await import('/static/js/ui.js');
            return apiError(body, 'Fallback');
        }""", body)
        assert result == expected
        assert 'secret' not in result
    finally:
        page.close()


def test_retry_failed_task_dashboard_control(browser_context):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.route("https://**/*", lambda route: route.abort())
    page.add_init_script("""
        window.__eventSources = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.closed = false; window.__eventSources.push(this); }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() { this.closed = true; }
        };
    """)
    tasks: list[dict[str, object]] = [
        {"id": "broken", "title": "Broken", "status": "failed", "progress": 40, "error_message": "connection reset"},
        {"id": "done", "title": "Done", "status": "completed", "progress": 100},
        {"id": "gone", "title": "Gone", "status": "cancelled", "progress": 10},
    ]
    requests = []
    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(
        content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={"tasks": tasks}))

    def retry(route):
        requests.append((route.request.url, route.request.method))
        tasks[0] = {"id": "broken", "title": "Broken", "status": "queued", "progress": 0, "error_message": None}
        route.fulfill(json={"success": True})

    page.route(f"{BASE_TEST_URL}/api/retry/*", retry)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator('[data-id="broken"] .task-error-text')).to_be_visible()
        expect(page.locator('[data-id="done"] .btn-retry')).to_have_count(0)
        expect(page.locator('[data-id="gone"] .btn-retry')).to_have_count(0)
        page.get_by_role("button", name="Retry download", exact=True).click()
        expect(page.locator('[data-id="broken"] .badge-queued')).to_have_text("Queued #1")
        expect(page.locator('[data-id="broken"] .task-error-text')).to_have_count(0)
        expect(page.locator('.btn-retry')).to_have_count(0)
        assert requests == [(f"{BASE_TEST_URL}/api/retry/broken", "POST")]
    finally:
        page.close()


def test_failed_tab_shows_only_failed_tasks(browser_context):
    from playwright.sync_api import expect

    page = browser_context.new_page()
    page.add_init_script("""
        window.EventSource = class {
            constructor(url) { this.url = url; }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() {}
        };
    """)
    base = {"url": "https://example.com/v.mp4", "quality": "best", "format": "mp4", "progress": 0}
    tasks = [
        {**base, "id": "done", "title": "Done", "status": "completed", "progress": 100},
        {**base, "id": "broken", "title": "Broken", "status": "failed", "error_message": "HTTP 404"},
        {**base, "id": "stopped", "title": "Stopped", "status": "cancelled"},
        {**base, "id": "busy", "title": "Busy", "status": "downloading"},
    ]
    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(
        content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript", body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(
        content_type="application/json", body=json.dumps({"tasks": tasks, "providers": [], "max_concurrent": 1})))
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator(".task-item")).to_have_count(4)
        expect(page.locator("#count-failed")).to_have_text("1")

        page.locator('.tab-btn[data-filter="failed"]').click()
        expect(page.locator('.tab-btn[data-filter="failed"]')).to_have_class("tab-btn active")
        expect(page.locator(".task-item")).to_have_count(1)
        expect(page.locator('.task-item[data-id="broken"] .task-error-text')).to_contain_text("HTTP 404")
        expect(page.get_by_role("button", name="Retry download", exact=True)).to_be_visible()

        page.locator('.tab-btn[data-filter="completed"]').click()
        expect(page.locator(".task-item")).to_have_count(1)
        expect(page.locator('.task-item[data-id="done"]')).to_be_visible()

        expect(page.locator("#count-cancelled")).to_have_text("1")
        page.locator('.tab-btn[data-filter="cancelled"]').click()
        expect(page.locator(".task-item")).to_have_count(1)
        expect(page.locator('.task-item[data-id="stopped"]')).to_be_visible()
    finally:
        page.close()


def test_filter_tabs_switch_without_the_server(browser_context):
    """A tab click re-renders from the last snapshot, marks the pressed tab, and names the
    filter in the empty state; Clear Finished is enabled only while it has work to do."""
    from playwright.sync_api import expect

    base = {"url": "https://example.com/v.mp4", "quality": "best", "format": "mp4", "progress": 0}
    tasks = [
        {**base, "id": "busy", "title": "Busy", "status": "downloading"},
        {**base, "id": "done", "title": "Done", "status": "completed", "progress": 100},
    ]
    page = open_rendered_dashboard(browser_context, tasks)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator(".task-item")).to_have_count(2)
        clear = page.locator("#btn-clear-completed")
        expect(clear).to_be_enabled()

        page.unroute(f"{BASE_TEST_URL}/api/queue")
        page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.abort())

        completed = page.locator('.tab-btn[data-filter="completed"]')
        completed.click()
        expect(completed).to_have_attribute("aria-pressed", "true")
        expect(page.locator('.tab-btn[data-filter="all"]')).to_have_attribute("aria-pressed", "false")
        expect(page.locator(".task-item")).to_have_count(1)
        expect(page.locator('.task-item[data-id="done"]')).to_be_visible()

        page.locator('.tab-btn[data-filter="failed"]').click()
        expect(page.locator(".task-item")).to_have_count(0)
        expect(page.locator("#empty-state")).to_be_visible()
        expect(page.locator("#empty-state-title")).to_have_text("No failed downloads")

        page.locator('.tab-btn[data-filter="cancelled"]').click()
        expect(page.locator(".task-item")).to_have_count(0)
        expect(page.locator("#empty-state-title")).to_have_text("No cancelled downloads")

        page.locator('.tab-btn[data-filter="active"]').click()
        expect(page.locator(".task-item")).to_have_count(1)
        expect(page.locator('.task-item[data-id="busy"]')).to_be_visible()
    finally:
        page.close()

    page = open_rendered_dashboard(browser_context, [tasks[0]])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator(".task-item")).to_have_count(1)
        expect(page.locator("#btn-clear-completed")).to_be_disabled()
    finally:
        page.close()


def open_rendered_dashboard(browser_context, tasks, settings=None):
    """Serves the template rendered as the server does, with mock queue and settings APIs."""
    page = browser_context.new_page()
    page.add_init_script("""
        window.EventSource = class {
            constructor(url) { this.url = url; }
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
            }
            close() {}
        };
        window.setInterval = () => 0;
    """)
    settings = settings if settings is not None else saved_settings()

    def settings_response(route):
        if route.request.method == "POST":
            settings.update(route.request.post_data_json)
        route.fulfill(json={"success": True, "settings": settings})

    rendered = Environment(loader=FileSystemLoader(INDEX_HTML_PATH.parent), autoescape=True).get_template(
        INDEX_HTML_PATH.name
    ).render(settings=settings, limits=FORM_LIMITS)
    page.route("**/*", lambda route: route.abort())
    page.route(f"{BASE_TEST_URL}/", lambda route: route.fulfill(content_type="text/html", body=rendered))
    page.route(f"{BASE_TEST_URL}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript",
        body=(APP_JS_PATH.parent / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={"tasks": tasks, "providers": settings["providers"]}))
    page.route(f"{BASE_TEST_URL}/api/settings", settings_response)
    return page


CSS_PATH = APP_JS_PATH.parent.parent / "css" / "style.css"


@pytest.mark.parametrize("width", [360, 390])
def test_phone_width_has_no_sideways_scroll_or_split_readings(browser_context, width):
    tasks = [
        {"id": "dl", "title": "Downloading", "url": "https://example.com/a.m3u8", "status": "downloading",
         "quality": "1080p", "format": "mp4", "progress": 42, "downloaded_str": "168 MB", "total_str": "400 MB",
         "speed": "3.1 MB/s", "eta": "01:15"},
        {"id": "q", "title": "Queued", "url": "https://example.com/b.m3u8", "status": "queued",
         "quality": "1080p", "format": "mp4", "progress": 0, "estimated_bytes": 432013312,
         "estimated_str": "412 MB", "estimate_kind": "bitrate"},
        {"id": "done", "title": "Done", "url": "https://example.com/c.mp4", "status": "completed",
         "quality": "best", "format": "mp4", "progress": 100, "filename": "c.mp4", "file_size_str": "1.2 GB"},
    ]
    page = open_rendered_dashboard(browser_context, tasks)
    page.route(f"{BASE_TEST_URL}/static/css/*.css", lambda route: route.fulfill(
        content_type="text/css", body=CSS_PATH.read_text(encoding="utf-8")))
    page.set_viewport_size({"width": width, "height": 800})
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.wait_for_selector(".task-size-estimate")
        # Compared with the body, as the reserved scrollbar gutter takes part of the viewport.
        assert page.evaluate("document.documentElement.scrollWidth - document.body.getBoundingClientRect().width") == 0
        # The header actions share one line under the brand.
        centers = page.evaluate("""[...document.querySelectorAll('.nav-actions > *')]
            .map(e => { const r = e.getBoundingClientRect(); return (r.top + r.bottom) / 2; })""")
        assert max(centers) - min(centers) < 2
        # Short readings move to the next line whole instead of breaking inside.
        split = page.evaluate("""() => [...document.querySelectorAll('.task-metrics > span')]
            .filter(e => e.textContent.trim().length < 20 && e.getClientRects().length > 1)
            .map(e => e.textContent.trim())""")
        assert split == []
        single_line = page.evaluate("""() => [...document.querySelectorAll('.task-metrics > span')]
            .filter(e => e.textContent.trim().length < 20)
            .every(e => e.getBoundingClientRect().height < 1.5 * parseFloat(getComputedStyle(e).lineHeight))""")
        assert single_line
    finally:
        page.close()


@pytest.mark.parametrize(
    ("open_button", "dialog", "close_button"),
    [
        ("#btn-open-settings", "#modal-settings", "#btn-close-settings"),
        (".btn-map-provider", "#modal-map-provider", "#btn-close-map-provider"),
    ],
    ids=["settings", "map-provider"],
)
def test_open_dialog_keeps_the_dashboard_from_scrolling(browser_context, open_button, dialog, close_button):
    from playwright.sync_api import expect

    tasks = [{"id": f"t{i}", "title": f"T{i}", "url": "https://example.com/v.mp4", "status": "queued",
              "provider_id": "example.com", "provider": "example.com"} for i in range(20)]
    page = open_rendered_dashboard(browser_context, tasks)
    page.route(f"{BASE_TEST_URL}/static/css/*.css", lambda route: route.fulfill(
        content_type="text/css", body=CSS_PATH.read_text(encoding="utf-8")))
    page.set_viewport_size({"width": 1000, "height": 500})

    def wheel_down():
        page.mouse.wheel(0, 300)
        page.wait_for_timeout(200)  # Wheel scrolling is asynchronous and fires nothing when it is blocked.
        return page.evaluate("window.scrollY")

    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(open_button).first.click()
        expect(page.locator(dialog)).to_be_visible()
        before = page.evaluate("window.scrollY")
        body = page.locator(f"{dialog} .modal-body")
        body.evaluate("e => { e.scrollTop = e.scrollHeight; }")
        for target in (body, page.locator(f"{dialog} .modal-header")):
            target.hover()
            assert wheel_down() == before
        page.mouse.move(5, 250)  # The backdrop beside the dialog.
        assert wheel_down() == before

        page.locator(close_button).click()
        expect(page.locator(dialog)).to_be_hidden()
        page.mouse.move(500, 250)
        assert wheel_down() > before
    finally:
        page.close()


@pytest.mark.parametrize(
    ("button", "status", "action"),
    [
        (".btn-cancel", "downloading", "cancel"),
        (".btn-open-file", "completed", "open-file"),
        (".btn-retry", "failed", "retry"),
    ],
    ids=["cancel", "open-file", "retry"],
)
def test_task_action_encodes_id_and_shows_server_failure(browser_context, button, status, action):
    from playwright.sync_api import expect

    task = {"id": "odd/id?x", "title": "Odd", "url": "https://example.com/v.mp4", "status": status,
            "quality": "best", "format": "mp4", "progress": 0, "filepath": "v.mp4", "error_message": "boom"}
    page = open_rendered_dashboard(browser_context, [task])
    requests = []

    def refuse(route):
        requests.append(route.request.url)
        route.fulfill(status=409, json={"success": False, "error": "Task cannot do that now"})

    page.route(f"{BASE_TEST_URL}/api/{action}/*", refuse)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(f'.task-item[data-id="odd/id?x"] {button}').click()
        expect(page.locator("#toast-container .toast.error")).to_have_text("Task cannot do that now")
        assert requests == [f"{BASE_TEST_URL}/api/{action}/odd%2Fid%3Fx"]
    finally:
        page.close()


@pytest.mark.parametrize(("entered", "saved"), [(str(FORM_LIMITS["concurrent"]["max"] + 5), FORM_LIMITS["concurrent"]["max"]), ("0", 1), ("4", 4), ("", None)])
def test_new_provider_limit_clamped_to_rendered_bounds(browser_context, entered, saved):
    from playwright.sync_api import expect

    task = {"id": "t", "title": "T", "url": "https://example.com/v.mp4", "status": "queued",
            "provider_id": "example.com", "provider": "example.com"}
    settings = saved_settings()
    page = open_rendered_dashboard(browser_context, [task], settings)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(".btn-map-provider").click()
        page.locator("#input-new-provider-name").fill("My Site!")
        page.locator("#input-new-provider-limit").fill(entered)
        page.locator("#btn-submit-new-provider").click()
        expect(page.locator("#modal-map-provider")).not_to_have_class("modal-backdrop open")
        assert settings["providers"] == [
            {"id": "mysite", "name": "My Site!", "patterns": ["*example.com*"], "max_concurrent": saved}
        ]
    finally:
        page.close()


def test_settings_form_saves_provider_id_and_clamped_values(browser_context):
    from playwright.sync_api import expect

    settings = saved_settings(providers=[{"id": "mysite", "name": "My Site!", "patterns": ["*example.com*"]}])
    page = open_rendered_dashboard(browser_context, [], settings)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator("#btn-open-settings").click()
        limit = page.locator(".provider-limit-input")
        expect(limit).to_have_attribute("max", str(FORM_LIMITS["concurrent"]["max"]))
        expect(page.locator(".provider-fragments-input")).to_have_attribute("max", str(FORM_LIMITS["fragments"]["max"]))
        limit.fill("3")
        delay = page.locator(".provider-delay-input")
        expect(delay).to_have_attribute("max", str(FORM_LIMITS["request_delay_ms"]["max"]))
        delay.fill(str(FORM_LIMITS["request_delay_ms"]["max"] + 5))
        # The form's own validation would block an out-of-range submit, so bypass it.
        page.locator("#setting-min-free-space").fill("-5")
        page.evaluate("document.getElementById('form-settings').noValidate = true")
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#modal-settings")).not_to_have_class("modal-backdrop open")
        assert settings["providers"] == [{"id": "mysite", "name": "My Site!", "patterns": ["*example.com*"],
                                          "max_concurrent": 3, "max_fragments": None,
                                          "request_delay_ms": FORM_LIMITS["request_delay_ms"]["max"]}]
        assert settings["min_free_space_mb"] == FORM_LIMITS["free_space_mb"]["min"]
    finally:
        page.close()


def test_provider_dialog_saves_only_the_provider_list(browser_context):
    """Saving every setting would overwrite changes another tab made after the dialog's read."""
    from playwright.sync_api import expect

    task = {"id": "t", "title": "T", "url": "https://example.com/v.mp4", "status": "queued",
            "provider_id": "example.com", "provider": "example.com"}
    settings = saved_settings(providers=[{"id": "site", "name": "Site", "patterns": ["*site.com*"], "max_concurrent": 2}])
    page = open_rendered_dashboard(browser_context, [task], settings)
    posted = []
    page.on("request", lambda request: posted.append(request.post_data_json)
            if request.method == "POST" and request.url.endswith("/api/settings") else None)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(".btn-map-provider").click()
        page.locator("#btn-submit-add-domain").click()
        expect(page.locator("#modal-map-provider")).not_to_have_class("modal-backdrop open")
        expect(page.locator("#toast-container .toast.success")).to_have_text("Added *example.com* to Site!")
        assert posted == [{
            "providers": [
                {"id": "site", "name": "Site", "patterns": ["*site.com*", "*example.com*"], "max_concurrent": 2}
            ],
            # The list it was edited from, so the server can refuse a stale save.
            "expected_providers": [{"id": "site", "name": "Site", "patterns": ["*site.com*"], "max_concurrent": 2}],
        }]
    finally:
        page.close()


@pytest.mark.parametrize(
    ("method", "status", "body", "toast"),
    [
        ("GET", 500, {"success": False, "error": "Settings unavailable"}, "Settings unavailable"),
        ("GET", 502, None, "Failed to load settings"),
        ("POST", 500, {"success": False, "error": "Could not save settings"}, "Could not save settings"),
        ("POST", 422, {"detail": [{"type": "value_error", "loc": ["body", "download_dir"],
                                   "msg": "Value error, Download directory must not be blank"}]},
         "Download directory must not be blank"),
    ],
    ids=["load-error", "load-not-json", "save-error", "save-invalid"],
)
def test_settings_dialog_reports_api_failures(browser_context, method, status, body, toast):
    from playwright.sync_api import expect

    page = open_rendered_dashboard(browser_context, [])
    settings = saved_settings()

    def settings_response(route):
        if route.request.method != method:
            route.fulfill(json={"success": True, "settings": settings})
        elif body is None:
            route.fulfill(status=status, content_type="text/html", body="<html>Bad Gateway</html>")
        else:
            route.fulfill(status=status, json=body)

    page.route(f"{BASE_TEST_URL}/api/settings", settings_response)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator("#btn-open-settings").click()
        if method == "POST":
            # Opens only after its fields are filled.
            expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")
            page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#toast-container .toast.error")).to_have_text(toast)
        # A failed load never opens the dialog; a failed save keeps it open for another try.
        if method == "GET":
            expect(page.locator("#modal-settings")).not_to_have_class("modal-backdrop open")
        else:
            expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")
    finally:
        page.close()


def test_queue_move_buttons_reorder_queued_tasks(browser_context):
    from playwright.sync_api import expect

    def task(task_id, status):
        return {"id": task_id, "title": task_id, "url": f"https://example.com/{task_id}.mp4", "status": status,
                "quality": "best", "format": "mp4", "progress": 0}

    tasks = [task("running", "downloading"), task("q1", "queued"), task("q2", "queued"),
             task("q3", "queued"), task("done", "completed")]
    page = open_rendered_dashboard(browser_context, tasks)
    requests = []

    def move(route):
        requests.append(route.request.url)
        # The mocked /api/queue serves this same list, so the refresh shows the new order.
        tasks.insert(1, tasks.pop(3))
        route.fulfill(json={"success": True, "task": tasks[1]})

    page.route(f"{BASE_TEST_URL}/api/move/*", move)

    def card(task_id):
        return page.locator(f'.task-item[data-id="{task_id}"]')

    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(card("q3")).to_be_visible()
        assert card("running").locator(".btn-move").count() == 0
        assert card("done").locator(".btn-move").count() == 0
        for task_id, disabled in [("q1", ["top", "up"]), ("q2", []), ("q3", ["down", "bottom"])]:
            moves = card(task_id).locator(".btn-move")
            assert moves.evaluate_all("bs => bs.map(b => b.dataset.to)") == ["top", "up", "down", "bottom"]
            assert moves.evaluate_all("bs => bs.filter(b => b.disabled).map(b => b.dataset.to)") == disabled
        expect(card("q3").get_by_role("button", name="Move to top of queue")).to_be_enabled()

        card("q3").get_by_role("button", name="Move to top of queue").click()
        expect(card("q3").locator(".badge-queued")).to_have_text("Queued #1")
        assert requests == [f"{BASE_TEST_URL}/api/move/q3?to=top"]
        assert page.locator(".task-item").evaluate_all("cs => cs.map(c => c.dataset.id)") == \
            ["running", "q3", "q1", "q2", "done"]
        expect(card("q2").locator(".badge-queued")).to_have_text("Queued #3")
        expect(card("q3").get_by_role("button", name="Move up in queue")).to_be_disabled()
        expect(card("q2").get_by_role("button", name="Move to bottom of queue")).to_be_disabled()
        expect(page.locator("#toast-container .toast")).to_have_count(0)
    finally:
        page.close()


def test_single_queued_task_has_no_move_buttons(browser_context):
    from playwright.sync_api import expect

    task = {"id": "only", "title": "Only", "url": "https://example.com/only.mp4", "status": "queued",
            "quality": "best", "format": "mp4", "progress": 0}
    page = open_rendered_dashboard(browser_context, [task])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator('.task-item[data-id="only"] .btn-start')).to_be_visible()
        assert page.locator(".btn-move").count() == 0
    finally:
        page.close()



def open_queue_with_moves(browser_context, ids):
    """A dashboard of queued tasks whose mocked /api/move reorders them; returns (page, tasks, requests)."""
    tasks = [{"id": task_id, "title": task_id, "url": f"https://example.com/{task_id}.mp4", "status": "queued",
              "quality": "best", "format": "mp4", "progress": 0} for task_id in ids]
    page = open_rendered_dashboard(browser_context, tasks)
    requests = []

    def move(route):
        task_id, to = route.request.url.rsplit("/", 1)[-1].split("?to=")
        requests.append((task_id, to))
        index = next(i for i, task in enumerate(tasks) if task["id"] == task_id)
        task = tasks.pop(index)
        tasks.insert({"top": 0, "up": max(0, index - 1), "down": index + 1, "bottom": len(tasks)}[to], task)
        route.fulfill(json={"success": True, "task": task})

    page.route(f"{BASE_TEST_URL}/api/move/*", move)
    return page, tasks, requests


def card_order(page):
    return page.locator(".task-item").evaluate_all("cs => cs.map(c => c.dataset.id)")


def test_keyboard_move_keeps_focus_on_the_moved_task(browser_context):
    """Disabling the pressed button and re-rendering the card must not drop focus to the page."""
    from playwright.sync_api import expect

    page, _tasks, requests = open_queue_with_moves(browser_context, ["q1", "q2", "q3"])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        up = page.locator('.task-item[data-id="q3"] .btn-move[data-to="up"]')
        up.focus()
        page.keyboard.press("Enter")
        expect(page.locator('.task-item[data-id="q3"] .badge-queued')).to_have_text("Queued #2")
        expect(up).to_be_focused()

        # At the top "Move up" is disabled; focus goes to the card, never to "Move down",
        # where the next Enter would undo the move.
        page.keyboard.press("Enter")
        expect(page.locator('.task-item[data-id="q3"] .badge-queued')).to_have_text("Queued #1")
        expect(up).to_be_disabled()
        expect(page.locator('.task-item[data-id="q3"]')).to_be_focused()
        page.keyboard.press("Enter")
        assert requests == [("q3", "up"), ("q3", "up")]
        assert card_order(page) == ["q3", "q1", "q2"]
    finally:
        page.close()


def test_repeated_click_on_the_same_spot_moves_the_same_task(browser_context):
    """Once the card moves, a neighbour's controls slide under the pointer; a quick second click is still this task's."""
    from playwright.sync_api import expect

    page, _tasks, requests = open_queue_with_moves(browser_context, ["q1", "q2", "q3", "q4"])
    try:
        # The real layout, in a window tall enough that the page cannot scroll to keep the
        # moved card under the pointer: the case the same-spot rule is for.
        page.route(f"{BASE_TEST_URL}/static/css/style.css", lambda route: route.fulfill(
            content_type="text/css", body=CSS_PATH.read_text(encoding="utf-8")))
        page.set_viewport_size({"width": 1280, "height": 2000})
        page.goto(f"{BASE_TEST_URL}/")
        assert page.evaluate("document.documentElement.scrollHeight <= innerHeight")
        box = page.locator('.task-item[data-id="q4"] .btn-move[data-to="up"]').bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.click(x, y)
        expect(page.locator('.task-item[data-id="q4"] .badge-queued')).to_have_text("Queued #3")
        page.mouse.click(x, y)
        expect(page.locator('.task-item[data-id="q4"] .badge-queued')).to_have_text("Queued #2")
        assert requests == [("q4", "up"), ("q4", "up")]
        assert card_order(page) == ["q1", "q4", "q2", "q3"]
        expect(page.locator(".task-item.task-moved")).to_have_count(1)
    finally:
        page.close()


STUB_CLIPBOARD_JS = """
    window.__copied = [];
    Object.defineProperty(navigator, 'clipboard', { value: {
        writeText: async text => {
            if (window.__clipboardBroken) throw new Error('denied');
            window.__copied.push(text);
        },
    } });
    document.execCommand = () => !window.__clipboardBroken;
"""


def test_task_page_link_and_copy_buttons(browser_context):
    from playwright.sync_api import expect

    stream = "https://cdn.example.com/hls/master.m3u8?token=a&b=1"
    base = {"title": "T", "status": "downloading", "quality": "best", "format": "mp4", "progress": 5}
    tasks = [
        {**base, "id": "with-page", "url": stream, "page_url": "https://site.example.com/watch?v=1&t=2"},
        {**base, "id": "page-is-stream", "url": "https://site.example.com/watch", "page_url": "https://site.example.com/watch"},
        {**base, "id": "no-page", "url": "https://example.com/v.mp4"},
        {**base, "id": "bad-page", "url": "https://example.com/w.mp4", "page_url": "javascript:alert(1)"},
    ]
    page = open_rendered_dashboard(browser_context, tasks)
    page.add_init_script(STUB_CLIPBOARD_JS)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        card = page.locator('.task-item[data-id="with-page"]')
        link = card.locator(".task-url-page a.task-url-text")
        assert link.get_attribute("href") == "https://site.example.com/watch?v=1&t=2"
        assert link.get_attribute("target") == "_blank"
        assert link.get_attribute("rel") == "noopener noreferrer"
        assert card.locator(".task-url-stream .task-url-text").inner_text() == stream
        assert card.locator(".task-url-stream a").count() == 0

        # A page that is the stream itself, a missing page and a non-http page show no page line.
        for task_id in ["page-is-stream", "no-page", "bad-page"]:
            other = page.locator(f'.task-item[data-id="{task_id}"]')
            assert other.locator(".task-url-page").count() == 0
            assert other.locator(".task-url-stream .btn-copy").count() == 1
        assert page.locator("a.task-url-text").count() == 1

        card.locator(".task-url-page .btn-copy").click()
        expect(page.locator("#toast-container .toast").last).to_have_text("Page URL copied")
        card.locator(".task-url-stream .btn-copy").click()
        expect(page.locator("#toast-container .toast").last).to_have_text("Stream URL copied")
        assert page.evaluate("window.__copied") == ["https://site.example.com/watch?v=1&t=2", stream]

        # With the Clipboard API refusing and the fallback failing too, the user is told.
        page.evaluate("window.__clipboardBroken = true")
        card.locator(".task-url-stream .btn-copy").click()
        expect(page.locator("#toast-container .toast.error").last).to_have_text("Could not copy to the clipboard")
    finally:
        page.close()


def test_paused_and_cancelled_cards_say_where_they_stopped(browser_context):
    """A paused card mentions a partial file only when one exists; a cancelled bar leaves the running colours."""
    from playwright.sync_api import expect

    base = {"url": "https://example.com/v.mp4", "quality": "best", "format": "mp4", "provider": "Direct", "provider_id": "direct"}
    tasks = [
        {**base, "id": "never", "title": "Never started", "status": "paused", "progress": 0, "downloaded_bytes": 0},
        {**base, "id": "partial", "title": "Partial", "status": "paused", "progress": 40, "downloaded_bytes": 4096},
        {**base, "id": "stopped", "title": "Stopped", "status": "cancelled", "progress": 30},
    ]
    page = open_rendered_dashboard(browser_context, tasks)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator('[data-id="never"] .task-metrics')).to_have_text("Paused - not started yet")
        expect(page.locator('[data-id="partial"] .task-metrics')).to_have_text("Paused - partial download saved")
        fill = page.locator('[data-id="stopped"] .progress-bar-fill')
        expect(fill).to_have_class("progress-bar-fill cancelled")
        expect(fill).to_have_attribute("style", "width: 30%;")
    finally:
        page.close()


PROGRESS_BASE = {"url": "https://example.com/v.mp4", "quality": "best", "format": "mp4",
                 "provider": "Direct", "provider_id": "direct"}


@pytest.mark.parametrize(
    ("task", "fill_class", "valuenow", "shows_percent"),
    [
        ({"status": "downloading", "progress": 40, "total_bytes": 1000}, "progress-bar-fill ", "40", True),
        # Nothing to fill to yet: a sweeping bar, and no "0.0%" reading.
        ({"status": "downloading", "progress": 0, "total_bytes": 0, "downloaded_str": "12 MB", "total_str": "Unknown"},
         "progress-bar-fill indeterminate", None, False),
        ({"status": "paused", "progress": 52, "downloaded_bytes": 4096}, "progress-bar-fill paused", "52", False),
        ({"status": "pausing", "progress": 64}, "progress-bar-fill paused", "64", False),
        ({"status": "completed", "progress": 99}, "progress-bar-fill completed", "100", False),
    ],
)
def test_progress_bar_states(browser_context, task, fill_class, valuenow, shows_percent):
    """The bar's colour follows the status, and assistive tech reads it as a progressbar."""
    from playwright.sync_api import expect

    page = open_rendered_dashboard(browser_context, [{**PROGRESS_BASE, "id": "t", "title": "T", **task}])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        bar = page.get_by_role("progressbar", name="Download progress")
        expect(bar).to_have_count(1)
        expect(page.locator(".progress-bar-fill")).to_have_class(fill_class)
        assert bar.get_attribute("aria-valuenow") == valuenow
        assert ("%" in page.locator(".task-metrics").inner_text()) == shows_percent
    finally:
        page.close()


@pytest.mark.parametrize(
    ("running", "max_concurrent", "expected"),
    [
        ([], 3, "Waiting in queue for next available slot..."),
        # Every global slot is busy; a stopping task still holds one.
        ([("a", "downloading"), ("b", "processing"), ("c", "pausing")], 3, "Waiting for a free download slot (all 3 in use)"),
        # The provider's own limit is reached; a processing task has handed its provider slot on.
        ([("a", "downloading")], 3, "Waiting for ExampleTube (limit 1 at a time)"),
        ([("a", "processing")], 3, "Waiting in queue for next available slot..."),
    ],
)
def test_queued_card_says_why_it_waits(browser_context, running, max_concurrent, expected):
    from playwright.sync_api import expect

    base = {**PROGRESS_BASE, "provider": "ExampleTube", "provider_id": "exampletube", "provider_limit": 1, "progress": 0}
    tasks = [{**base, "id": task_id, "title": task_id, "status": status} for task_id, status in running]
    tasks.append({**base, "id": "waiting", "title": "Waiting", "status": "queued"})
    page = open_rendered_dashboard(browser_context, tasks)
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(
        json={"tasks": tasks, "providers": [], "max_concurrent": max_concurrent}))
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator('[data-id="waiting"] .task-wait')).to_have_text(expected)
    finally:
        page.close()


@pytest.mark.parametrize(
    ("rate_limited", "shown", "hidden"),
    [(True, "Retrying in 00:05", "ETA"), (False, "ETA: 00:05", "Retrying")],
    ids=["rate-limited", "downloading"],
)
def test_rate_limited_card_counts_down_to_the_retry(browser_context, rate_limited, shown, hidden):
    from playwright.sync_api import expect

    task = {"id": "held", "title": "Held", "url": "https://example.com/a.m3u8", "status": "downloading",
            "quality": "best", "format": "mp4", "progress": 30, "downloaded_str": "3 MB", "total_str": "10 MB",
            "speed": "Rate limited" if rate_limited else "1 MB/s", "eta": "00:05", "rate_limited": rate_limited}
    page = open_rendered_dashboard(browser_context, [task])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        metrics = page.locator('[data-id="held"] .task-metrics')
        expect(metrics).to_contain_text(shown)
        expect(metrics).not_to_contain_text(hidden)
    finally:
        page.close()
