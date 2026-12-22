from tests.dashboard import BASE_TEST_URL, open_rendered_dashboard


def test_dashboard_xss_sanitization(browser):
    # Set up mock queue response containing malicious XSS payloads across all user/remote-controlled fields
    malicious_tasks = [
        {
            "id": "task-downloading",
            "title": '<img src=x onerror="window.__xss_title = true"> Malicious Title',
            "url": '"><img src=x onerror="window.__xss_url = true">https://example.com/stream',
            "page_url": 'https://example.com/"><img src=x onerror="window.__xss_page = true">',
            "thumbnail": 'x" onerror="window.__xss_thumb = true"',
            "quality": "1080p",
            "format": "mp4",
            "status": "downloading",
            "downloaded_str": "10MB",
            "total_str": "100MB",
            "speed": "2MB/s",
            "eta": "45s",
            "progress": 10.0,
            "provider": '<img src=x onerror="window.__xss_provider = true">MaliciousProvider',
            "provider_id": "direct",
        },
        {
            "id": "task-failed",
            "title": "Failed Task",
            "url": "https://example.com/fail",
            "page_url": "javascript:window.__xss_page_js = true",
            "thumbnail": "javascript:window.__xss_js_url = true",
            "quality": "720p",
            "format": "mkv",
            "status": "failed",
            "error_message": '<img src=x onerror="window.__xss_error = true">Server Error',
            "progress": 0.0,
            "provider": "Direct",
            "provider_id": "direct",
        },
        {
            "id": "task-completed",
            "title": "Completed Task",
            "url": "https://example.com/done",
            "quality": "best",
            "format": "mp4",
            "status": "completed",
            "filename": '<img src=x onerror="window.__xss_filename = true">video.mp4',
            "progress": 100.0,
            "provider": "Direct",
            "provider_id": "direct",
        },
    ]

    page = open_rendered_dashboard(browser, malicious_tasks)

    page.goto(f"{BASE_TEST_URL}/")

    # Wait for queue fetching and DOM rendering to finish
    page.wait_for_selector(".task-item", timeout=5000)
    page.wait_for_timeout(500)

    # Assert that no XSS payload executed in window scope
    assert page.evaluate("window.__xss_title") is None, "XSS executed via task.title!"
    assert page.evaluate("window.__xss_url") is None, "XSS executed via task.url!"
    assert page.evaluate("window.__xss_thumb") is None, "XSS executed via task.thumbnail onerror breakout!"
    assert page.evaluate("window.__xss_js_url") is None, "XSS executed via task.thumbnail javascript: scheme!"
    assert page.evaluate("window.__xss_error") is None, "XSS executed via task.error_message!"
    assert page.evaluate("window.__xss_filename") is None, "XSS executed via task.filename!"
    assert page.evaluate("window.__xss_provider") is None, "XSS executed via task.provider!"
    assert page.evaluate("window.__xss_page") is None, "XSS executed via task.page_url!"
    assert page.evaluate("window.__xss_page_js") is None, "XSS executed via task.page_url javascript: scheme!"
    assert page.locator('a[href^="javascript:"]').count() == 0

    # Verify that the text is rendered as safe text content rather than unescaped HTML tags
    title_text = page.locator(".task-title").first.inner_text()
    assert "<img" in title_text

    error_text = page.locator(".task-error-text").first.inner_text()
    assert "<img" in error_text

    page.close()
