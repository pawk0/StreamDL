"""Opens the real dashboard in a browser with its API mocked, for tests of what the page does."""

import copy
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from server.app import FORM_LIMITS
from server.config import DEFAULT_SETTINGS

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
INDEX_HTML_PATH = SERVER_DIR / "templates" / "index.html"
JS_DIR = SERVER_DIR / "static" / "js"
CSS_PATH = SERVER_DIR / "static" / "css" / "style.css"
BASE_TEST_URL = "http://localhost:17921"

# Stands in for the live queue connection: each new one answers its "queue" listener once, with
# whatever the test serves at /api/queue. Later updates come from window.__testFetchQueue()
# (server/static/js/app.js).
QUEUE_EVENTS_JS = """
window.EventSource = class {
    addEventListener(name, callback) {
        if (name !== 'queue') return;
        fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify(data) }));
    }
    close() {}
};
"""


def saved_settings(**overrides):
    """Settings as /api/settings returns them: complete, so the dashboard needs no fallbacks."""
    return {**copy.deepcopy(DEFAULT_SETTINGS), "providers": [], "download_dir": "d", **overrides}


def open_rendered_dashboard(browser, tasks, settings=None, *, queue=None, styled=False, events_js=QUEUE_EVENTS_JS):
    """A new page serving the template rendered as the server does, with mock queue and settings APIs.

    The test loads it with page.goto(f"{BASE_TEST_URL}/") and closes it. Every other request is
    aborted unless the test routes it; its own page.route calls win over the ones here. Changes the
    test makes to tasks and settings show in the next response.

    queue: more fields for the /api/queue response.
    styled: serve the real style.css too, for tests that depend on the layout.
    events_js: the fake EventSource, for tests of the connection itself.
    """
    page = browser.new_page()
    page.add_init_script(events_js)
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
        body=(JS_DIR / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    if styled:
        page.route(f"{BASE_TEST_URL}/static/css/style.css", lambda route: route.fulfill(
            content_type="text/css", body=CSS_PATH.read_text(encoding="utf-8")))
    page.route(f"{BASE_TEST_URL}/api/queue", lambda route: route.fulfill(json={
        "tasks": tasks, "providers": settings["providers"], "max_concurrent": settings["max_concurrent"],
        **(queue or {}),
    }))
    page.route(f"{BASE_TEST_URL}/api/settings", settings_response)
    return page
