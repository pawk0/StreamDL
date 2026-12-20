"""The dashboard's apiError (server/static/js/ui.js) and the extension's apiErrorMessage
(extension/utils.js) ship separately but must format server errors the same way."""

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent.parent
UTILS_JS = (ROOT / "extension" / "utils.js").read_text(encoding="utf-8")
UI_JS = (ROOT / "server" / "static" / "js" / "ui.js").read_text(encoding="utf-8")
ORIGIN = "http://streamdl.test"
FALLBACK = "Something failed"


@pytest.fixture(scope="module")
def formatters():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.route(f"{ORIGIN}/", lambda route: route.fulfill(content_type="text/html", body="<!doctype html>"))
        page.route(f"{ORIGIN}/ui.js", lambda route: route.fulfill(content_type="application/javascript", body=UI_JS))
        page.goto(f"{ORIGIN}/")
        page.evaluate(UTILS_JS)
        page.evaluate("async () => { window.__ui = await import('/ui.js'); }")

        def run(body):
            return page.evaluate(
                """([body, fallback]) => ({
                    dashboard: window.__ui.apiError(body, fallback),
                    extension: StreamDLUtils.apiErrorMessage(body, fallback),
                })""",
                [body, FALLBACK],
            )

        yield run
        browser.close()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"success": False, "error": "Task not found"}, "Task not found"),
        ({"error": "First", "detail": "Second"}, "First"),
        ({"detail": "Invalid request"}, "Invalid request"),
        (
            {"detail": [{"loc": ["body", "providers", 0, "max_concurrent"], "msg": "Too high", "input": "secret"}]},
            "providers.0.max_concurrent: Too high",
        ),
        ({"detail": [{"loc": ["body"], "msg": "Bad"}, {"msg": "Worse"}, {"loc": "x"}]}, "Bad; Worse"),
        (
            {"detail": [{"type": "value_error", "loc": ["body", "url"], "msg": "Value error, URL must not be blank"}]},
            "URL must not be blank",
        ),
        (
            {"detail": [
                {"type": "value_error", "loc": ["body", "url"], "msg": "Value error, Bad URL"},
                {"type": "missing", "loc": ["body", "format"], "msg": "Field required"},
            ]},
            "Bad URL; format: Field required",
        ),
        ({"detail": [{"loc": ["body", "url"]}]}, FALLBACK),
        ({"error": 404}, FALLBACK),
        ({}, FALLBACK),
        (None, FALLBACK),
        ("plain text", FALLBACK),
        ([{"error": "in a list"}], FALLBACK),
    ],
)
def test_formatters_agree(formatters, body, expected):
    assert formatters(body) == {"dashboard": expected, "extension": expected}


def test_only_extension_reads_message(formatters):
    # The one intended difference: the extension also shows a bare `message` field.
    assert formatters({"message": "From message"}) == {"dashboard": FALLBACK, "extension": "From message"}
