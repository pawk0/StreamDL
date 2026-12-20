import json
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from server.engine import apply_info_metadata
from server.streams import stream_type_from_info, stream_type_from_url
from server.task import DownloadTask

INDEX_HTML_PATH = Path(__file__).resolve().parent.parent.parent / "server" / "templates" / "index.html"
JS_DIR = Path(__file__).resolve().parent.parent.parent / "server" / "static" / "js"
BASE_TEST_URL = "http://localhost:17921"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.test/hls/master.m3u8", "hls"),
        ("https://cdn.test/hls/MASTER.M3U8?token=abc", "hls"),
        ("https://cdn.test/dash/manifest.mpd", "dash"),
        ("https://cdn.test/clip_720p.mp4", "direct"),
        ("https://cdn.test/clip.webm#t=10", "direct"),
        ("https://cdn.test/get_file/1/clip.mp4/?download=true", None),
        ("https://site.test/watch?v=abc", None),
        ("https://site.test/e/abc123", None),
        ("https://site.test/page.html", None),
        ("https://site.test/stream.m3u8.html", None),
        ("", None),
        (None, None),
    ],
)
def test_stream_type_from_url(url, expected):
    assert stream_type_from_url(url) == expected


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ({"protocol": "m3u8_native"}, "hls"),
        ({"protocol": "m3u8"}, "hls"),
        ({"protocol": "http_dash_segments"}, "dash"),
        ({"protocol": "https"}, "direct"),
        ({"protocol": "m3u8_native+m3u8_native"}, "hls"),
        ({"protocol": "https+https"}, "direct"),
        ({"protocol": "rtmp"}, None),
        ({}, None),
        # Merged formats: a fragmented part makes the download fragmented.
        ({"protocol": "ignored", "requested_formats": [{"protocol": "https"}, {"protocol": "https"}]}, "direct"),
        ({"requested_formats": [{"protocol": "http_dash_segments"}, {"protocol": "https"}]}, "dash"),
        ({"requested_formats": [{"protocol": "https"}, {"protocol": "m3u8_native"}]}, "hls"),
        # Direct only when every part is: an unnamed protocol leaves the type unknown.
        ({"requested_formats": [{"protocol": "https"}, {"protocol": "f4m"}]}, None),
        ({"requested_formats": [{"protocol": "https"}, "junk"]}, None),
        (None, None),
    ],
)
def test_stream_type_from_info(info, expected):
    assert stream_type_from_info(info) == expected


def test_task_type_starts_from_url_and_follows_extracted_info(isolated_env):
    task = DownloadTask("typed", "https://cdn.test/video.mp4")
    assert task.to_dict()["stream_type"] == "direct"

    # yt-dlp found the link serves an HLS playlist.
    apply_info_metadata(task, {"protocol": "m3u8_native"})
    assert task.to_dict()["stream_type"] == "hls"

    # Info that does not tell the type keeps the last known one.
    apply_info_metadata(task, {"protocol": "rtmp"})
    assert task.stream_type == "hls"

    page_task = DownloadTask("page", "https://site.test/watch?v=abc")
    assert page_task.stream_type is None
    apply_info_metadata(page_task, {"requested_formats": [{"protocol": "https"}, {"protocol": "https"}]})
    assert page_task.stream_type == "direct"


def _task(task_id: str, stream_type: object) -> dict:
    return {
        "id": task_id,
        "title": task_id,
        "url": f"https://example.com/{task_id}",
        "quality": "best",
        "format": "mp4",
        "status": "queued",
        "progress": 0.0,
        "provider": "Direct",
        "provider_id": "direct",
        "stream_type": stream_type,
    }


def test_dashboard_shows_stream_type_badge():
    tasks = [
        _task("t-hls", "hls"),
        _task("t-dash", "dash"),
        _task("t-direct", "direct"),
        _task("t-unknown", None),
        _task("t-proto", "constructor"),
        _task("t-xss", '"><img src=x onerror="window.__xss_stream = true">'),
    ]
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("https://**/*", lambda route: route.abort())
        page.add_init_script("""
            window.EventSource = class {
                constructor(url) { this.url = url; }
                addEventListener(name, callback) {
                    if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
                }
                close() {}
            };
        """)
        page.route(
            f"{BASE_TEST_URL}/",
            lambda route: route.fulfill(
                status=200, content_type="text/html", body=INDEX_HTML_PATH.read_text(encoding="utf-8"),
            ),
        )
        page.route(
            f"{BASE_TEST_URL}/static/js/*.js",
            lambda route: route.fulfill(
                status=200, content_type="application/javascript",
                body=(JS_DIR / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8"),
            ),
        )
        page.route(
            f"{BASE_TEST_URL}/api/queue",
            lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"tasks": tasks, "providers": [], "max_concurrent": 3}),
            ),
        )
        page.goto(f"{BASE_TEST_URL}/")
        page.wait_for_selector(".task-item", timeout=5000)
        page.wait_for_function("document.querySelectorAll('.task-item').length === 6", timeout=5000)

        badges = page.evaluate("""
            () => Object.fromEntries([...document.querySelectorAll('.task-item')].map(card => {
                const badge = card.querySelector('.badge-stream');
                return [card.querySelector('.task-title').textContent, badge ? badge.textContent : null];
            }))
        """)
        xss = page.evaluate("window.__xss_stream")
        browser.close()

    assert badges == {
        "t-hls": "HLS",
        "t-dash": "DASH",
        "t-direct": "File",
        "t-unknown": None,
        "t-proto": None,
        "t-xss": None,
    }
    assert xss is None
