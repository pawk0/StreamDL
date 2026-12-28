import json
from pathlib import Path

import pytest

EXTENSION_DIR = Path(__file__).resolve().parent.parent.parent / "extension"
UTILS_JS = (EXTENSION_DIR / "utils.js").read_text(encoding="utf-8")
BACKGROUND_JS = (EXTENSION_DIR / "background.js").read_text(encoding="utf-8")


MOCK_CHROME_JS = """sessionSeed => {
    window.__mockStorage = {};
    window.__sessionStorage = JSON.parse(JSON.stringify(sessionSeed || {}));
    window.__messageListeners = [];
    window.__contextMenus = [];
    window.__menuClickListeners = [];
    window.__requestListeners = [];
    window.__responseListeners = [];
    window.__sendHeadersListeners = [];
    window.__sendHeadersFilters = [];
    window.__tabRemovedListeners = [];
    window.__tabUpdatedListeners = [];
    const clone = value => JSON.parse(JSON.stringify(value));
    window.chrome = {
        runtime: {
            getURL: (path) => "chrome-extension://streamdl-test/" + path,
            onMessage: {
                addListener: (cb) => window.__messageListeners.push(cb)
            },
            onInstalled: { addListener: () => {} }
        },
        storage: {
            local: {
                get: (keys, cb) => {
                    const res = {};
                    for (const k of keys) {
                        if (window.__mockStorage[k] !== undefined) res[k] = window.__mockStorage[k];
                    }
                    if (cb) cb(res);
                    return Promise.resolve(res);
                },
                set: (obj, cb) => {
                    Object.assign(window.__mockStorage, obj);
                    if (cb) cb();
                    return Promise.resolve();
                }
            },
            session: {
                // Resolve on a later task, like the real API, so events that
                // arrive while the worker is waking race the restore.
                get: () => new Promise(resolve => setTimeout(() => resolve(clone(window.__sessionStorage)), 0)),
                set: (obj) => {
                    Object.assign(window.__sessionStorage, clone(obj));
                    return Promise.resolve();
                },
                remove: (keys) => {
                    for (const k of [].concat(keys)) delete window.__sessionStorage[k];
                    return Promise.resolve();
                }
            }
        },
        webRequest: {
            onBeforeRequest: { addListener: cb => window.__requestListeners.push(cb) },
            onBeforeSendHeaders: { addListener: (cb, filter) => {
                window.__sendHeadersListeners.push(cb);
                window.__sendHeadersFilters.push(filter);
            } },
            onSendHeaders: { addListener: () => {} },
            onHeadersReceived: { addListener: cb => window.__responseListeners.push(cb) }
        },
        tabs: {
            onRemoved: { addListener: cb => window.__tabRemovedListeners.push(cb) },
            onUpdated: { addListener: cb => window.__tabUpdatedListeners.push(cb) }
        },
        contextMenus: {
            create: (menu) => window.__contextMenus.push(menu),
            onClicked: { addListener: cb => window.__menuClickListeners.push(cb) }
        },
        action: {
            setBadgeText: () => {},
            setBadgeBackgroundColor: () => {}
        }
    };
    window.__getStreams = tabId => new Promise(resolve =>
        window.__messageListeners[0]({action: "GET_TAB_STREAMS", tabId}, window.__POPUP_SENDER, r => resolve(r.streams)));
    window.__POPUP_SENDER = {id: "streamdl-test", url: "chrome-extension://streamdl-test/popup/popup.html"};
}"""


def load_background(page, session_seed=None):
    """Loads the background script into a page with mock extension APIs, like a fresh worker start."""
    page.evaluate(MOCK_CHROME_JS, session_seed or {})
    page.evaluate(UTILS_JS)
    page.evaluate(BACKGROUND_JS)


@pytest.fixture(scope="module")
def extension_page(browser):
    """A background script instance with mock Chrome APIs, shared across tests in this module."""
    page = browser.new_page()
    load_background(page)
    yield page
    page.close()


@pytest.fixture
def fresh_worker(browser):
    """Returns a factory that starts a new background instance, optionally seeded with session storage."""
    pages = []

    def start(session_seed=None):
        page = browser.new_page()
        pages.append(page)
        load_background(page, session_seed)
        return page

    yield start
    for page in pages:
        page.close()


@pytest.mark.parametrize(
    ("initial_path", "next_path", "expected_path"),
    [
        ("master.m3u8?t=old", "master.m3u8?t=fresh", "master.m3u8?t=fresh"),
        ("master.m3u8?t=old", "720p.m3u8?t=child", "master.m3u8?t=old"),
        ("720p.m3u8?t=old", "master.m3u8?t=fresh", "master.m3u8?t=fresh"),
        ("720p.m3u8?t=old", "720p.m3u8?t=fresh", "720p.m3u8?t=fresh"),
        ("video.mp4?t=old", "video.mp4?t=fresh", "video.mp4?t=fresh"),
        ("master.m3u8?t=old", "master-final.m3u8?t=other", "master.m3u8?t=old"),
    ],
    ids=["refresh-master", "keep-master-over-child", "prefer-master", "refresh-child", "refresh-mp4", "keep-distinct-master"],
)
def test_stream_registration_refreshes_signed_urls(extension_page, initial_path, next_path, expected_path):
    result = extension_page.evaluate("""async ([initialPath, nextPath]) => {
        const tabId = window.__nextStreamTestTab = (window.__nextStreamTestTab || 100) + 1;
        const base = "https://cdn.example.com/video/";
        registerStream(tabId, base + initialPath, {
            referer: "https://player.example.com/", title: "Video", headers: {"User-Agent": "Captured"}});
        registerStream(tabId, base + nextPath);
        return await window.__getStreams(tabId);
    }""", [initial_path, next_path])
    assert len(result) == 1
    assert result[0]["url"] == "https://cdn.example.com/video/" + expected_path
    assert result[0]["headers"]["User-Agent"] == "Captured"
    assert result[0]["referer"] == "https://player.example.com/"


@pytest.mark.parametrize("late_source", ["response", "dom"])
def test_late_discovery_cannot_restore_old_token(extension_page, late_source):
    streams = extension_page.evaluate("""async source => {
        const tabId = window.__nextStreamTestTab = (window.__nextStreamTestTab || 100) + 1;
        const oldUrl = "https://cdn.example.com/video/master.m3u8?t=old";
        const newUrl = "https://cdn.example.com/video/master.m3u8?t=new";
        const request = url => window.__requestListeners[0]({tabId, url, type: "media"});
        request(oldUrl);
        request(newUrl);
        if (source === "response") {
            window.__responseListeners[0]({tabId, url: oldUrl, type: "media",
                responseHeaders: [{name: "Content-Type", value: "application/vnd.apple.mpegurl"}]});
        } else {
            window.__messageListeners[0]({action: "REGISTER_DOM_MEDIA", url: oldUrl}, {tab: {id: tabId}}, () => {});
        }
        return await window.__getStreams(tabId);
    }""", late_source)
    assert len(streams) == 1
    assert streams[0]["url"].endswith("?t=new")


def test_response_can_discover_unregistered_stream(extension_page):
    streams = extension_page.evaluate("""async () => {
        const tabId = window.__nextStreamTestTab = (window.__nextStreamTestTab || 100) + 1;
        window.__responseListeners[0]({tabId, url: "https://cdn.example.com/video/stream",
            type: "xmlhttprequest", responseHeaders: [{name: "Content-Type", value: "video/mp4"}]});
        return await window.__getStreams(tabId);
    }""")
    assert len(streams) == 1
    assert streams[0]["url"] == "https://cdn.example.com/video/stream"


def test_responses_record_media_size_for_known_streams(fresh_worker):
    streams = fresh_worker().evaluate("""async () => {
        const tabId = 31;
        const mp4 = "https://cdn.example.com/v/clip.mp4?t=1";
        const hls = "https://cdn.example.com/w/master.m3u8";
        const dood = "https://cdn.example.com/x/stream";
        const respond = (url, statusCode, headers) => window.__responseListeners[0]({tabId, url, statusCode,
            type: "media", responseHeaders: Object.entries(headers).map(([name, value]) => ({name, value}))});
        for (const url of [mp4, hls, dood]) window.__requestListeners[0]({tabId, url, type: "media"});
        respond(mp4, 206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-1023/734003200"});
        // A manifest served without a manifest content type still gets no size.
        respond(hls, 200, {"Content-Type": "text/plain", "Content-Length": "2048"});
        // Media answered as octet-stream is not registered by type, but its known stream gets the size.
        respond(dood, 206, {"Content-Type": "application/octet-stream", "Content-Range": "bytes 0-1/52428800"});
        // A response for a URL no stream has records nothing.
        respond("https://cdn.example.com/y/unknown.bin", 200, {"Content-Length": "999"});
        return await window.__getStreams(tabId);
    }""")
    sizes = {s["url"]: s.get("size") for s in streams}
    assert sizes == {
        "https://cdn.example.com/v/clip.mp4?t=1": 734003200,
        "https://cdn.example.com/w/master.m3u8": None,
        "https://cdn.example.com/x/stream": 52428800,
    }


def test_refreshed_signed_url_drops_the_old_size(fresh_worker):
    """A size belongs to the URL it was measured on; a refreshed URL waits for its own response."""
    streams = fresh_worker().evaluate("""async () => {
        const tabId = 32;
        const old = "https://cdn.example.com/v/clip.mp4?t=old";
        window.__requestListeners[0]({tabId, url: old, type: "media"});
        window.__responseListeners[0]({tabId, url: old, statusCode: 200, type: "media",
            responseHeaders: [{name: "Content-Type", value: "video/mp4"}, {name: "Content-Length", value: "1000"}]});
        window.__requestListeners[0]({tabId, url: "https://cdn.example.com/v/clip.mp4?t=fresh", type: "media"});
        return await window.__getStreams(tabId);
    }""")
    assert [(s["url"], s.get("size")) for s in streams] == [("https://cdn.example.com/v/clip.mp4?t=fresh", None)]


def test_download_request_forwards_size_hint(extension_page):
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    extension_page.route("**/api/download", capture_download)
    extension_page.evaluate("""async () => {
        await sendDownloadRequest({url: "https://cdn.example.com/v/clip.mp4", size_hint: 734003200});
        await sendDownloadRequest({url: "https://cdn.example.com/v/other.mp4"});
    }""")
    extension_page.unroute("**/api/download")
    assert payloads[0]["size_hint"] == 734003200
    assert "size_hint" not in payloads[1]


def test_streams_survive_background_restart(fresh_worker):
    first = fresh_worker()
    session = first.evaluate("""async () => {
        const tabId = 7;
        const url = "https://cdn.example.com/video/master.m3u8?t=abc";
        window.__requestListeners[0]({tabId, url, type: "media", initiator: "https://player.example.com"});
        window.__sendHeadersListeners[0]({tabId, url, requestHeaders: [
            {name: "User-Agent", value: "CapturedUA"},
            {name: "Cookie", value: "session=1"}
        ]});
        await window.__getStreams(tabId);
        return window.__sessionStorage;
    }""")

    # A new instance has an empty Map and must rebuild it from storage.session.
    restored = fresh_worker(session).evaluate("() => window.__getStreams(7)")
    assert [s["url"] for s in restored] == ["https://cdn.example.com/video/master.m3u8?t=abc"]
    assert restored[0]["headers"] == {"User-Agent": "CapturedUA", "Cookie": "session=1"}
    assert restored[0]["referer"] == "https://player.example.com"


@pytest.mark.parametrize(
    ("source", "expected_referer"),
    [
        ({"initiator": "https://player.example.com"}, "https://player.example.com"),
        ({"initiator": "null", "documentUrl": "https://page.example.com/watch"}, "https://page.example.com/watch"),
        ({"initiator": "null", "originUrl": "https://o.example.com/x", "documentUrl": "https://d.example.com/"},
         "https://o.example.com/x"),
        ({"originUrl": "about:blank", "documentUrl": "https://page.example.com/"}, "https://page.example.com/"),
        ({"initiator": "null"}, ""),
        ({"originUrl": "file:///home/user/v.html", "documentUrl": "file:///home/user/v.html"}, ""),
        ({"originUrl": "data:text/html,<video></video>"}, ""),
        ({}, ""),
    ],
    ids=["chrome-initiator", "null-initiator-document", "null-initiator-origin-url", "about-blank-origin-url",
         "null-initiator-only", "file-page", "data-page", "no-source"],
)
def test_request_source_skips_opaque_pages(extension_page, source, expected_referer):
    streams = extension_page.evaluate("""async source => {
        const tabId = window.__nextStreamTestTab = (window.__nextStreamTestTab || 100) + 1;
        const url = "https://cdn.example.com/video/master.m3u8";
        window.__requestListeners[0]({tabId, url, type: "media", ...source});
        return await window.__getStreams(tabId);
    }""", source)
    assert len(streams) == 1
    assert streams[0]["referer"] == expected_referer


def test_event_during_restore_keeps_both_streams(fresh_worker):
    seed = {"tabStreams:7": [{"url": "https://cdn.example.com/a/master.m3u8", "type": "hls", "isMaster": True,
                              "filename": "master.m3u8", "referer": "", "headers": {}, "title": "", "timestamp": 1}]}
    page = fresh_worker(seed)
    streams = page.evaluate("""async () => {
        // Fires synchronously after load, before the session read resolves.
        window.__requestListeners[0]({tabId: 7, url: "https://cdn.example.com/b/video.mp4", type: "media"});
        return await window.__getStreams(7);
    }""")
    assert {s["url"] for s in streams} == {"https://cdn.example.com/a/master.m3u8", "https://cdn.example.com/b/video.mp4"}
    assert len(page.evaluate("() => window.__sessionStorage")["tabStreams:7"]) == 2


def test_navigation_while_worker_wakes_leaves_no_badge(fresh_worker):
    page = fresh_worker()
    result = page.evaluate("""async () => {
        const badges = [];
        chrome.action.setBadgeText = ({text}) => badges.push(text);
        // Both fire before the session read resolves.
        window.__requestListeners[0]({tabId: 7, url: "https://cdn.example.com/v/master.m3u8", type: "media"});
        window.__tabUpdatedListeners[0](7, {status: "loading"});
        return {streams: await window.__getStreams(7), badges};
    }""")
    assert result == {"streams": [], "badges": ["1", ""]}


def test_request_reported_after_tab_closed_is_ignored(fresh_worker):
    page = fresh_worker()
    result = page.evaluate("""async () => {
        const badges = [];
        chrome.action.setBadgeText = ({text}) => badges.push(text);
        const request = (tabId) => window.__requestListeners[0](
            {tabId, url: "https://cdn.example.com/v/clip.webm", type: "media"});
        window.__tabRemovedListeners[0](9, {});
        request(9);
        request(10);
        const closed = await window.__getStreams(9);
        const open = await window.__getStreams(10);
        return {closed, open: open.length, stored: Object.keys(window.__sessionStorage), badges};
    }""")
    assert result == {"closed": [], "open": 1, "stored": ["tabStreams:10"], "badges": ["1"]}


@pytest.mark.parametrize(
    "event_js",
    [
        "window.__tabRemovedListeners[0](tabId, {})",
        "window.__tabUpdatedListeners[0](tabId, {status: 'loading'})",
        "window.__tabUpdatedListeners[0](tabId, {url: 'https://site.example.com/watch?v=2'})",
        (
            "await new Promise(r => window.__messageListeners[0]({action: 'CLEAR_TAB_STREAMS', tabId}, "
            "window.__POPUP_SENDER, r))"
        ),
    ],
    ids=["tab-closed", "tab-navigated", "spa-navigated", "popup-cleared"],
)
def test_tab_lifecycle_clears_persisted_streams(fresh_worker, event_js):
    page = fresh_worker()
    result = page.evaluate(f"""async () => {{
        const tabId = 9;
        window.__requestListeners[0]({{tabId, url: "https://cdn.example.com/v/master.m3u8", type: "media"}});
        await window.__getStreams(tabId);
        const before = Object.keys(window.__sessionStorage);
        {event_js};
        return {{before, streams: await window.__getStreams(tabId), after: Object.keys(window.__sessionStorage)}};
    }}""")
    assert result["before"] == ["tabStreams:9"]
    assert result["streams"] == []
    assert result["after"] == []


def test_spa_navigation_keeps_streams_on_fragment_change(fresh_worker):
    counts = fresh_worker().evaluate("""async () => {
        const tabId = 9;
        const register = url => window.__requestListeners[0]({tabId, url, type: "media"});
        const navigate = url => window.__tabUpdatedListeners[0](tabId, {url});
        const count = async () => (await window.__getStreams(tabId)).length;
        navigate("https://site.example.com/watch?v=1");
        register("https://cdn.example.com/v1/master.m3u8");
        const counts = [await count()];
        navigate("https://site.example.com/watch?v=1#comments");
        counts.push(await count());
        navigate("https://site.example.com/watch?v=2");
        counts.push(await count());
        register("https://cdn.example.com/v2/master.m3u8");
        counts.push(await count());
        return counts;
    }""")
    assert counts == [1, 1, 0, 1]


def test_stream_cap_evicts_oldest_not_newest(fresh_worker):
    urls = fresh_worker().evaluate("""async () => {
        const tabId = 9;
        let now = 1000;
        Date.now = () => now++;
        for (let i = 0; i <= 20; i++) {
            window.__requestListeners[0]({tabId, url: `https://cdn.example.com/v${i}/clip.mp4`, type: "media"});
        }
        return (await window.__getStreams(tabId)).map(s => s.url);
    }""")
    assert len(urls) == 20
    assert "https://cdn.example.com/v0/clip.mp4" not in urls
    assert "https://cdn.example.com/v20/clip.mp4" in urls


def test_repeated_segment_headers_do_not_rewrite_storage(fresh_worker):
    writes = fresh_worker().evaluate("""async () => {
        const tabId = 5;
        const url = "https://cdn.example.com/v/master.m3u8";
        window.__requestListeners[0]({tabId, url, type: "media"});
        await window.__getStreams(tabId);
        let count = 0;
        const realSet = chrome.storage.session.set;
        chrome.storage.session.set = obj => { count++; return realSet(obj); };
        const segment = {tabId, url: "https://cdn.example.com/v/seg1.ts",
                         requestHeaders: [{name: "User-Agent", value: "UA"}]};
        for (let i = 0; i < 5; i++) window.__sendHeadersListeners[0](segment);
        await window.__getStreams(tabId);
        return count;
    }""")
    assert writes == 1


def test_captured_language_reaches_download_api(extension_page):
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    extension_page.route("**/api/download", capture_download)
    result = extension_page.evaluate("""async () => {
        const headers = extractHeaders([
            {name: "accept-language", value: "en-GB,en;q=0.9"},
            {name: "User-Agent", value: "CapturedFirefox"},
            {name: "Referer", value: "https://player.example.com/"},
            {name: "Cookie", value: "session=original"}
        ]);
        return await sendDownloadRequest({url: "https://cdn.example.com/master.m3u8?t=original", headers});
    }""")
    assert result["success"] is True
    assert len(payloads) == 1
    assert payloads[0]["url"] == "https://cdn.example.com/master.m3u8?t=original"
    assert payloads[0]["headers"] == {
        "Accept-Language": "en-GB,en;q=0.9",
        "User-Agent": "CapturedFirefox",
        "Referer": "https://player.example.com/",
        "Origin": "https://player.example.com",
        "Cookie": "session=original",
    }


def test_download_request_fills_missing_headers(extension_page):
    """The popup and context menu send only what they have; the background fills in the rest."""
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    extension_page.route("**/api/download", capture_download)
    user_agent = extension_page.evaluate("""async () => {
        await sendDownloadRequest({url: "https://site.example.com/watch?v=1", referer: "https://site.example.com/watch?v=1"});
        return navigator.userAgent;
    }""")
    extension_page.unroute("**/api/download")
    assert payloads[0]["headers"] == {
        "Referer": "https://site.example.com/watch?v=1",
        "Origin": "https://site.example.com",
        "User-Agent": user_agent,
    }


def test_send_download_duplicate_task_error_propagated(extension_page):
    """Verify that HTTP 400 with DuplicateTaskError JSON message is propagated verbatim."""
    duplicate_msg = "Task with name 'My Video' and URL 'https://example.com/vid' is already queued or downloading"

    extension_page.route(
        "**/api/download",
        lambda route: route.fulfill(
            status=400,
            content_type="application/json",
            body=json.dumps({"error": duplicate_msg, "success": False}),
        ),
    )

    result = extension_page.evaluate("""
        async () => {
            try {
                await sendDownloadRequest({
                    url: 'https://example.com/vid',
                    title: 'My Video'
                });
                return { success: true };
            } catch (err) {
                return { success: false, error: err.message };
            }
        }
    """)

    assert result["success"] is False
    assert duplicate_msg in result["error"]
    assert "Local server is offline" not in result["error"]


def test_send_download_validation_error_propagated(extension_page):
    """Verify that 400 validation error message is returned to the user."""
    validation_msg = "Invalid URL: must be http or https"

    extension_page.route(
        "**/api/download",
        lambda route: route.fulfill(
            status=400,
            content_type="application/json",
            body=json.dumps({"error": validation_msg, "success": False}),
        ),
    )

    result = extension_page.evaluate("""
        async () => {
            try {
                await sendDownloadRequest({
                    url: 'invalid://scheme'
                });
                return { success: true };
            } catch (err) {
                return { success: false, error: err.message };
            }
        }
    """)

    assert result["success"] is False
    assert validation_msg in result["error"]


def test_send_download_offline_server_error(extension_page):
    """Verify that actual network failure throws the server offline message."""
    extension_page.route(
        "**/api/download",
        lambda route: route.abort("failed"),
    )

    result = extension_page.evaluate("""
        async () => {
            try {
                await sendDownloadRequest({
                    url: 'https://example.com/offline'
                });
                return { success: true };
            } catch (err) {
                return { success: false, error: err.message };
            }
        }
    """)

    assert result["success"] is False
    assert "Local server is offline or unreachable" in result["error"]


def test_send_download_message_listener_error_propagation(extension_page):
    """Verify that SEND_DOWNLOAD runtime message listener returns { success: false, error: ... } with exact error."""
    custom_error = "Download rejected: provider concurrency limit exceeded"

    extension_page.route(
        "**/api/download",
        lambda route: route.fulfill(
            status=429,
            content_type="application/json",
            body=json.dumps({"error": custom_error, "success": False}),
        ),
    )

    result = extension_page.evaluate("""
        new Promise((resolve) => {
            const listener = window.__messageListeners.find(l => typeof l === 'function');
            listener(
                { action: 'SEND_DOWNLOAD', payload: { url: 'https://example.com/stream.m3u8' } },
                window.__POPUP_SENDER,
                (response) => resolve(response)
            );
        })
    """)

    assert result["success"] is False
    assert custom_error in result["error"]


def test_already_downloaded_answer_reaches_popup_and_menu_never_asks(fresh_worker):
    page = fresh_worker()
    sent = []

    def answer(route):
        sent.append(route.request.post_data_json)
        route.fulfill(status=409, json={"success": False, "error": "Already there", "already_downloaded": True})

    page.route("**/api/download", answer)
    payload = {"url": "https://example.com/v.mp4", "warn_if_downloaded": True}
    result = page.evaluate("""payload => new Promise(resolve =>
        window.__messageListeners[0]({action: "SEND_DOWNLOAD", payload}, window.__POPUP_SENDER, resolve))""", payload)
    assert result == {"success": False, "error": "Already there", "alreadyDownloaded": True}

    page.evaluate("""() => window.__menuClickListeners[0](
        {menuItemId: "streamdl-download", linkUrl: "https://example.com/v.mp4"},
        {id: 7, title: "V", url: "https://example.com/"}).catch(() => {})""")
    assert ["warn_if_downloaded" in body for body in sent] == [True, False]


@pytest.mark.parametrize(("detail", "expected"), [("Invalid request", "Invalid request"), ([{"loc": ["body", "quality"], "msg": "Invalid", "input": "secret-cookie", "ctx": {"value": "secret-cookie"}}], "quality: Invalid")])
def test_fastapi_error_detail_never_echoes_raw_inputs(extension_page, detail, expected):
    extension_page.route("**/api/download", lambda route: route.fulfill(status=422, json={"detail": detail}))
    result = extension_page.evaluate("""async () => {
        try { await sendDownloadRequest({url:'https://example.com/stream'}); }
        catch (error) { return error.message; }
    }""")
    assert result == expected
    assert "secret-cookie" not in result


CONTENT_SCRIPT_SENDER = {"id": "streamdl-test", "url": "https://site.example.com/watch", "tab": {"id": 9}}


@pytest.mark.parametrize(
    "message",
    [
        {"action": "GET_TAB_STREAMS", "tabId": 7},
        {"action": "CLEAR_TAB_STREAMS", "tabId": 7},
        {"action": "SEND_DOWNLOAD", "payload": {"url": "https://cdn.example.com/a.mp4"}},
    ],
    ids=["get-streams", "clear-streams", "send-download"],
)
def test_privileged_messages_rejected_from_content_scripts(fresh_worker, message):
    page = fresh_worker()
    downloads = []
    page.route("**/api/download", lambda route: (downloads.append(route.request.url), route.fulfill(status=200, body="{}")))
    result = page.evaluate("""async ([message, sender]) => {
        window.__requestListeners[0]({tabId: 7, url: "https://cdn.example.com/a/master.m3u8", type: "media"});
        await window.__getStreams(7);
        const result = await new Promise(resolve => window.__messageListeners[0](message, sender, resolve));
        return {result, streams: await window.__getStreams(7)};
    }""", [message, CONTENT_SCRIPT_SENDER])
    assert result["result"]["success"] is False
    assert "streams" not in result["result"]
    assert len(result["streams"]) == 1
    assert downloads == []


def test_content_scripts_can_still_register_dom_media(fresh_worker):
    streams = fresh_worker().evaluate("""async sender => {
        window.__messageListeners[0]({action: "REGISTER_DOM_MEDIA", url: "https://cdn.example.com/v.mp4"}, sender, () => {});
        return await window.__getStreams(9);
    }""", CONTENT_SCRIPT_SENDER)
    assert [s["url"] for s in streams] == ["https://cdn.example.com/v.mp4"]


@pytest.mark.parametrize(
    ("frame_referer", "tab_url", "expected_referer"),
    [
        ("https://player.example.com/embed", "https://site.example.com/watch", "https://player.example.com/embed"),
        ("about:blank", "https://site.example.com/watch", "https://site.example.com/watch"),
        ("data:text/html,<video></video>", "https://site.example.com/watch", "https://site.example.com/watch"),
        (None, "https://site.example.com/watch", "https://site.example.com/watch"),
        ("file:///home/user/v.html", "file:///home/user/v.html", ""),
    ],
    ids=["http-frame", "about-blank-frame", "data-frame", "no-frame-url", "file-page"],
)
def test_dom_media_referer_is_http_only(fresh_worker, frame_referer, tab_url, expected_referer):
    streams = fresh_worker().evaluate("""async ([referer, tabUrl]) => {
        const message = {action: "REGISTER_DOM_MEDIA", url: "https://cdn.example.com/v.mp4"};
        if (referer !== null) message.referer = referer;
        window.__messageListeners[0](message, {id: "streamdl-test", url: tabUrl, tab: {id: 9, url: tabUrl}}, () => {});
        return await window.__getStreams(9);
    }""", [frame_referer, tab_url])
    assert len(streams) == 1
    assert streams[0]["referer"] == expected_referer


@pytest.mark.parametrize(
    ("tab_url", "expected_referer"),
    [
        ("https://site.example.com/watch", {"Referer": "https://site.example.com/", "Origin": "https://site.example.com"}),
        ("file:///home/user/v.html", {}),
        ("chrome://newtab/", {}),
    ],
    ids=["http-tab", "file-tab", "chrome-tab"],
)
def test_context_menu_download_sends_http_referer_only(fresh_worker, tab_url, expected_referer):
    page = fresh_worker()
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    page.route("**/api/download", capture_download)
    page.evaluate("""async tabUrl => {
        await window.__menuClickListeners[0](
            {menuItemId: "streamdl-download", srcUrl: "https://cdn.example.com/v.mp4", pageUrl: tabUrl},
            {id: 9, url: tabUrl, title: "Video"});
    }""", tab_url)
    assert len(payloads) == 1
    headers = payloads[0]["headers"]
    assert {k: v for k, v in headers.items() if k in ("Referer", "Origin")} == expected_referer
    assert headers["User-Agent"]


def test_header_capture_limited_to_stream_request_types(extension_page):
    filters = extension_page.evaluate("() => window.__sendHeadersFilters")
    assert filters == [{"urls": ["<all_urls>"], "types": ["media", "xmlhttprequest", "other"]}]


# --- Embedded player frames and player-configured sources ---

EMBED_SEND_JS = """async ([messages, tabUrl]) => {
    const sender = {tab: {id: 7, url: tabUrl}};
    for (const m of messages) window.__messageListeners[0](m, sender, () => {});
    return await window.__getStreams(7);
}"""

PAGE = "https://site.example.com/watch/clip"


def send(page, *messages, tab_url=PAGE):
    return page.evaluate(EMBED_SEND_JS, [list(messages), tab_url])


def test_embed_is_listed_with_parent_page_as_referer(fresh_worker):
    streams = send(
        fresh_worker(),
        {"action": "REGISTER_EMBED", "url": "https://voe.sx/e/abc123", "referer": PAGE, "title": "Clip"},
    )
    assert len(streams) == 1
    embed = streams[0]
    assert embed["url"] == "https://voe.sx/e/abc123"
    assert embed["isEmbed"] is True
    assert embed["isMaster"] is False
    assert embed["type"] == "Embedded Player"
    assert embed["referer"] == PAGE
    assert embed["title"] == "Clip"
    assert embed["headers"] == {}


def test_embeds_from_one_host_are_kept_apart_and_deduplicated(fresh_worker):
    streams = send(
        fresh_worker(),
        {"action": "REGISTER_EMBED", "url": "https://voe.sx/e/abc123"},
        {"action": "REGISTER_EMBED", "url": "https://voe.sx/e/def456"},
        {"action": "REGISTER_EMBED", "url": "https://voe.sx/e/abc123"},
    )
    assert [s["url"] for s in streams] == ["https://voe.sx/e/abc123", "https://voe.sx/e/def456"]


def test_stream_in_embed_directory_does_not_replace_embed(fresh_worker):
    page = fresh_worker()
    send(page, {"action": "REGISTER_EMBED", "url": "https://host.example.net/e/abc123"})
    streams = page.evaluate("""async () => {
        window.__requestListeners[0]({tabId: 7, url: "https://host.example.net/e/master.m3u8", type: "xmlhttprequest"});
        return await window.__getStreams(7);
    }""")
    assert sorted((s["url"], bool(s.get("isEmbed"))) for s in streams) == [
        ("https://host.example.net/e/abc123", True),
        ("https://host.example.net/e/master.m3u8", False),
    ]


def test_embed_headers_are_not_captured(fresh_worker):
    page = fresh_worker()
    send(page, {"action": "REGISTER_EMBED", "url": "https://host.example.net/e/abc123"})
    streams = page.evaluate("""async () => {
        window.__sendHeadersListeners[0]({tabId: 7, url: "https://host.example.net/e/abc123",
            requestHeaders: [{name: "Cookie", value: "session=1"}, {name: "User-Agent", value: "UA"}]});
        return await window.__getStreams(7);
    }""")
    assert streams[0]["headers"] == {}


def test_frame_that_is_a_stream_file_is_registered_as_stream(fresh_worker):
    streams = send(fresh_worker(), {"action": "REGISTER_EMBED", "url": "https://cdn.example.com/v/clip.mp4"})
    assert len(streams) == 1
    assert streams[0]["type"] == "MP4 Video"
    assert not streams[0].get("isEmbed")


@pytest.mark.parametrize(
    ("url", "content_type", "expected_type"),
    [
        ("https://cdn.example.com/hls/abc/", "application/x-mpegurl", "HLS (.m3u8)"),
        ("https://cdn.example.com/v/master.m3u8?t=1", "", "HLS (.m3u8)"),
        ("https://cdn.example.com/stream/abc", "video/mp4", "MP4 Video"),
        ("https://cdn.example.com/dash/abc", "application/dash+xml", "DASH (.mpd)"),
        ("https://cdn.example.com/api/v1/media/abc", "", None),
        ("https://cdn.example.com/img/poster.jpg", "video/mp4", None),
    ],
    ids=["typed-hls", "hls-by-extension", "typed-mp4", "typed-dash", "untyped-api-url", "image"],
)
def test_player_source_needs_stream_url_or_type(fresh_worker, url, content_type, expected_type):
    streams = send(
        fresh_worker(),
        {"action": "REGISTER_PLAYER_SOURCE", "url": url, "contentType": content_type,
         "referer": "https://voe.sx/e/abc123"},
    )
    if expected_type is None:
        assert streams == []
    else:
        assert [(s["url"], s["type"], s["referer"]) for s in streams] == [(url, expected_type, "https://voe.sx/e/abc123")]


@pytest.mark.parametrize("action", ["REGISTER_EMBED", "REGISTER_PLAYER_SOURCE"])
def test_content_messages_ignore_non_http_urls(fresh_worker, action):
    streams = send(
        fresh_worker(),
        {"action": action, "url": "javascript:alert(1)"},
        {"action": action, "url": {"href": "https://voe.sx/e/abc123"}},
    )
    assert streams == []


def test_context_menu_in_frame_sends_frame_url(fresh_worker):
    page = fresh_worker()
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    page.route("**/api/download", capture_download)
    page.evaluate("""async tabUrl => {
        await window.__menuClickListeners[0](
            {menuItemId: "streamdl-download", frameUrl: "https://voe.sx/e/abc123", pageUrl: tabUrl},
            {id: 9, url: tabUrl, title: "Video"});
    }""", PAGE)
    assert len(payloads) == 1
    assert payloads[0]["url"] == "https://voe.sx/e/abc123"
    assert payloads[0]["headers"]["Referer"] == "https://site.example.com/"
    assert payloads[0]["page_url"] == PAGE


@pytest.mark.parametrize(
    "stream_referer", ["https://voe.sx/e/abc123", "https://mirror.example.net/e/abc123"], ids=["same-host", "mirror"],
)
def test_stream_from_embed_replaces_the_embed(fresh_worker, stream_referer):
    streams = send(
        fresh_worker(),
        {"action": "REGISTER_EMBED", "url": "https://voe.sx/e/abc123", "referer": PAGE},
        {"action": "REGISTER_EMBED", "url": "https://other.example.net/embed/xyz", "referer": PAGE},
        {"action": "REGISTER_PLAYER_SOURCE", "url": "https://cdn.example.net/hls/abc/master.m3u8",
         "referer": stream_referer},
    )
    assert [(s["url"], bool(s.get("isEmbed"))) for s in streams] == [
        ("https://cdn.example.net/hls/abc/master.m3u8", False),
        ("https://other.example.net/embed/xyz", True),
    ]


def test_embed_is_not_listed_after_its_stream(fresh_worker):
    streams = send(
        fresh_worker(),
        {"action": "REGISTER_PLAYER_SOURCE", "url": "https://cdn.example.net/hls/abc/master.m3u8",
         "referer": "https://voe.sx/e/abc123"},
        {"action": "REGISTER_EMBED", "url": "https://voe.sx/e/abc123", "referer": PAGE},
    )
    assert [s["url"] for s in streams] == ["https://cdn.example.net/hls/abc/master.m3u8"]


# --- A site's own download buttons ---

LINK_720 = "https://site.example.com/get_file/3/4fbc/56000/56297/56297_720p.mp4/?v-acctoken=HTxq&download=true"
LINK_480 = "https://site.example.com/get_file/3/dbde/56000/56297/56297.mp4/?v-acctoken=kLkw&download=true"


def link_message(url, label="MP4 720p, 73.54 Mb"):
    return {"action": "REGISTER_DOWNLOAD_LINK", "url": url, "label": label, "referer": PAGE, "title": "Clip"}


def test_download_links_are_listed_apart_and_deduplicated(fresh_worker):
    streams = send(
        fresh_worker(),
        link_message(LINK_720, "  MP4\n 720p,   73.54 Mb "),
        link_message(LINK_480, "MP4 480p, 46.02 Mb"),
        link_message(LINK_720),
        link_message("https://site.example.com/members/login/", "Log in"),
        link_message("javascript:alert(1)"),
    )
    assert [(s["url"], s["label"]) for s in streams] == [
        (LINK_720, "MP4 720p, 73.54 Mb"),
        (LINK_480, "MP4 480p, 46.02 Mb"),
    ]
    link = streams[0]
    assert link["isDownloadLink"] is True
    assert link["isMaster"] is False
    assert link["type"] == "Download Link"
    assert link["filename"] == "56297_720p.mp4"
    assert link["referer"] == PAGE
    assert link["title"] == "Clip"
    assert link["headers"] == {}
    # The size the button states, kept apart from `size`, the length the browser saw.
    assert link["labelSize"] == round(73.54 * 1024**2)
    assert "size" not in link


def test_many_download_links_keep_the_captured_stream(fresh_worker):
    captured = "https://cdn.example.net/hls/abc/master.m3u8"
    links = [f"https://site.example.com/f/{i}.mp4" for i in range(30)]
    streams = send(fresh_worker(), {"action": "REGISTER_DOM_MEDIA", "url": captured}, *map(link_message, links))
    assert [s["url"] for s in streams] == [captured, *links[-19:]]


def test_download_link_without_stated_size_has_no_label_size(fresh_worker):
    streams = send(fresh_worker(), link_message(LINK_720, "Download 720p"))
    assert "labelSize" not in streams[0]


def test_download_request_forwards_size_estimate(extension_page):
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    extension_page.route("**/api/download", capture_download)
    extension_page.evaluate("""() => sendDownloadRequest(
        {url: "https://cdn.example.com/v.mp4", size_hint: 75839012, size_estimate: 75842273})""")
    extension_page.evaluate("""() => sendDownloadRequest({url: "https://cdn.example.com/w.mp4"})""")
    extension_page.unroute("**/api/download")
    assert (payloads[0]["size_hint"], payloads[0]["size_estimate"]) == (75839012, 75842273)
    assert "size_estimate" not in payloads[1]


def test_captured_streams_keep_download_links_intact(fresh_worker):
    page = fresh_worker()
    send(page, {"action": "REGISTER_DOM_MEDIA", "url": LINK_480})
    send(page, link_message(LINK_720))
    streams = page.evaluate("""async ([same, sibling]) => {
        window.__requestListeners[0]({tabId: 7, url: same, type: "media"});
        window.__requestListeners[0]({tabId: 7, url: sibling, type: "media"});
        window.__sendHeadersListeners[0]({tabId: 7, url: same,
            requestHeaders: [{name: "Cookie", value: "stale=1"}, {name: "User-Agent", value: "UA"}]});
        return await window.__getStreams(7);
    }""", [LINK_720, "https://site.example.com/get_file/3/4fbc/56000/56297/56297_1080p.mp4/?t=1"])
    by_url = {s["url"]: s for s in streams}
    assert len(streams) == 3
    assert by_url[LINK_720]["isDownloadLink"] is True
    assert by_url[LINK_720]["headers"] == {}
    assert by_url[LINK_480]["type"] == "MP4 Video"

    # A link for an address already captured takes its place.
    streams = send(page, link_message(LINK_480, "MP4 480p, 46.02 Mb"))
    assert [s["url"] for s in streams if s["url"] == LINK_480] == [LINK_480]
    assert next(s for s in streams if s["url"] == LINK_480)["isDownloadLink"] is True


MOCK_COOKIES_JS = """cookies => {
    window.__cookieQueries = [];
    window.chrome.cookies = {
        getAllCookieStores: () => Promise.resolve([
            {id: "0", tabIds: [3]},
            {id: "private", tabIds: [7]},
        ]),
        getAll: (details) => {
            window.__cookieQueries.push(details);
            return Promise.resolve(details.storeId === "private" ? cookies : [{name: "other", value: "store"}]);
        },
    };
}"""

SEND_POPUP_DOWNLOAD_JS = """([payload, tabId]) => new Promise(resolve =>
    window.__messageListeners[0]({action: "SEND_DOWNLOAD", payload, tabId}, window.__POPUP_SENDER, resolve))"""


def queue_from_popup(page, url, tab_id=7, headers=None):
    payloads = []

    def capture_download(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body='{"success": true}')

    page.route("**/api/download", capture_download)
    payload = {"url": url, "referer": PAGE, "page_url": PAGE, "headers": headers or {}}
    result = page.evaluate(SEND_POPUP_DOWNLOAD_JS, [payload, tab_id])
    page.unroute("**/api/download")
    assert result["success"] is True
    assert len(payloads) == 1
    return payloads[0]["headers"]


def test_download_link_is_queued_with_the_tabs_cookies(fresh_worker):
    page = fresh_worker()
    send(page, link_message(LINK_720))
    page.evaluate(MOCK_COOKIES_JS, [
        {"name": "PHPSESSID", "value": "sess", "path": "/"},
        {"name": "member_id", "value": "member", "path": "/"},
    ])
    headers = queue_from_popup(page, LINK_720, headers={"cookie": "old=1"})
    assert headers["Cookie"] == "PHPSESSID=sess; member_id=member"
    assert "cookie" not in headers
    assert headers["Referer"] == PAGE
    assert page.evaluate("() => window.__cookieQueries") == [{"url": LINK_720, "storeId": "private"}]


@pytest.mark.parametrize(
    ("url", "tab_id", "cookies_api"),
    [
        (LINK_480, 7, True),
        (LINK_720, 3, True),
        (LINK_720, None, True),
        (LINK_720, 7, False),
    ],
    ids=["not-a-link", "other-tab", "no-tab", "no-cookies-api"],
)
def test_only_listed_download_links_get_cookies(fresh_worker, url, tab_id, cookies_api):
    page = fresh_worker()
    send(page, link_message(LINK_720))
    if cookies_api:
        page.evaluate(MOCK_COOKIES_JS, [{"name": "PHPSESSID", "value": "sess", "path": "/"}])
    headers = queue_from_popup(page, url, tab_id=tab_id, headers={"Cookie": "captured=1"})
    assert headers["Cookie"] == "captured=1"


@pytest.mark.parametrize(
    ("page_url", "link_url", "gets_cookies"),
    [
        ("https://site.example.com/watch/clip", "https://site.example.com/v/clip.mp4", True),
        ("http://site.example.com/watch/clip", "https://site.example.com/v/clip.mp4", True),
        ("https://Site.Example.com./watch/clip", "https://site.example.com/v/clip.mp4", True),
        ("https://attacker.github.io/page", "https://victim.github.io/v/clip.mp4", False),
        ("https://www.example.com/watch/clip", "https://cdn.example.com/v/clip.mp4", False),
        ("https://example.com/watch/clip", "https://www.example.com/v/clip.mp4", False),
        ("https://site.example.com/watch/clip", "https://bank.example.org/statements/2026.mp4", False),
    ],
    ids=["same-host", "other-scheme", "case-and-trailing-dot", "shared-hosting-neighbour",
         "sibling-subdomain", "parent-domain", "other-site"],
)
def test_cookies_only_for_links_on_the_page_host(fresh_worker, page_url, link_url, gets_cookies):
    page = fresh_worker()
    send(page, {"action": "REGISTER_DOWNLOAD_LINK", "url": link_url, "label": "MP4", "referer": page_url},
         tab_url=page_url)
    page.evaluate(MOCK_COOKIES_JS, [{"name": "PHPSESSID", "value": "sess", "path": "/"}])
    headers = queue_from_popup(page, link_url)
    assert headers.get("Cookie") == ("PHPSESSID=sess" if gets_cookies else None)


def test_unreadable_cookies_leave_download_unchanged(fresh_worker):
    page = fresh_worker()
    send(page, link_message(LINK_720))
    page.evaluate("""() => {
        window.chrome.cookies = {
            getAllCookieStores: () => Promise.resolve([]),
            getAll: () => Promise.reject(new Error("firstPartyDomain is required")),
        };
    }""")
    headers = queue_from_popup(page, LINK_720)
    assert "Cookie" not in headers
    assert headers["Referer"] == PAGE


QUALITY_LAYOUTS = {
    "same-directory": "https://cdn.example.net/v/abc/clip_{}.mp4?t=1",
    "query-only": "https://cdn.example.net/get?id=1&q={}",
    "own-directory": "https://cdn.example.net/v/{}/clip.mp4",
    "playlists": "https://cdn.example.net/v/abc/{}.m3u8",
}


def quality_messages(layout, labels=("1080p", "720p", "480p")):
    urls = [QUALITY_LAYOUTS[layout].format(label) for label in labels]
    return [
        {"action": "REGISTER_QUALITY", "url": url, "label": label, "group": urls[0], "referer": PAGE, "title": "Clip"}
        for url, label in zip(urls, labels, strict=True)
    ]


REQUEST_JS = """async url => {
    window.__requestListeners[0]({tabId: 7, url, type: "media"});
    window.__sendHeadersListeners[0]({tabId: 7, url, requestHeaders: [{name: "User-Agent", value: "UA"}]});
    return await window.__getStreams(7);
}"""


@pytest.mark.parametrize("request_first", [True, False], ids=["requested-first", "requested-later"])
@pytest.mark.parametrize("layout", QUALITY_LAYOUTS)
def test_every_quality_of_a_video_is_listed(fresh_worker, layout, request_first):
    page = fresh_worker()
    messages = quality_messages(layout)
    playing = messages[1]["url"]
    if request_first:
        page.evaluate(REQUEST_JS, playing)
    send(page, *messages)
    streams = page.evaluate(REQUEST_JS, playing)
    assert {s["url"]: s["label"] for s in streams} == {m["url"]: m["label"] for m in messages}
    assert len(streams) == 3
    assert {s["qualityGroup"] for s in streams} == {messages[0]["url"]}
    assert next(s for s in streams if s["url"] == playing)["headers"] == {"User-Agent": "UA"}


def test_quality_takes_headers_captured_in_its_directory(fresh_worker):
    page = fresh_worker()
    messages = quality_messages("same-directory")
    page.evaluate(REQUEST_JS, messages[0]["url"])
    assert [s["headers"] for s in send(page, *messages)] == [{"User-Agent": "UA"}] * 3


def test_other_requests_leave_listed_qualities_alone(fresh_worker):
    page = fresh_worker()
    messages = quality_messages("same-directory")
    send(page, *messages)
    # A new token refreshes its own quality; another file in the directory is not listed.
    page.evaluate(REQUEST_JS, "https://cdn.example.net/v/abc/clip_720p.mp4?t=2")
    streams = page.evaluate(REQUEST_JS, "https://cdn.example.net/v/abc/init.mp4")
    assert [(s["label"], s["url"]) for s in streams] == [
        ("1080p", messages[0]["url"]),
        ("720p", "https://cdn.example.net/v/abc/clip_720p.mp4?t=2"),
        ("480p", messages[2]["url"]),
    ]


def test_token_refresh_of_an_unknown_quality_replaces_none(fresh_worker):
    page = fresh_worker()
    messages = quality_messages("query-only")
    send(page, *messages)
    streams = page.evaluate(REQUEST_JS, "https://cdn.example.net/get?id=1&s=9")
    assert [s["url"] for s in streams] == [m["url"] for m in messages]


def test_master_playlist_is_listed_beside_quality_playlists(fresh_worker):
    page = fresh_worker()
    messages = quality_messages("playlists")
    send(page, *messages)
    page.evaluate(REQUEST_JS, "https://cdn.example.net/v/abc/chunklist_1.m3u8")
    streams = page.evaluate(REQUEST_JS, "https://cdn.example.net/v/abc/master.m3u8")
    assert [s["url"] for s in streams] == ["https://cdn.example.net/v/abc/master.m3u8", *(m["url"] for m in messages)]


COOKIE_REQUEST_JS = """async ([url, cookie]) => {
    window.__requestListeners[0]({tabId: 7, url, type: "media"});
    window.__sendHeadersListeners[0]({tabId: 7, url, requestHeaders: [{name: "Cookie", value: cookie}]});
    return await window.__getStreams(7);
}"""


def cookies_by_label(streams):
    return {s["label"]: s["headers"].get("Cookie") for s in streams}


@pytest.mark.parametrize("request_first", [True, False], ids=["requested-first", "requested-later"])
def test_qualities_in_other_directories_share_captured_cookies(fresh_worker, request_first):
    page = fresh_worker()
    messages = quality_messages("own-directory")
    request = [messages[1]["url"], "session=1"]
    if request_first:
        page.evaluate(COOKIE_REQUEST_JS, request)
        streams = send(page, *messages)
    else:
        send(page, *messages)
        streams = page.evaluate(COOKIE_REQUEST_JS, request)
    assert cookies_by_label(streams) == dict.fromkeys(("1080p", "720p", "480p"), "session=1")
    stored = page.evaluate("() => window.__sessionStorage")["tabStreams:7"]
    assert cookies_by_label(stored) == cookies_by_label(streams)


def test_captured_cookies_stay_on_their_origin_and_video(fresh_worker):
    page = fresh_worker()
    messages = quality_messages("own-directory")
    messages[2]["url"] = "https://other-cdn.example.org/v/480p/clip.mp4"
    other_video = "https://cdn.example.net/other/240p/clip.mp4"
    send(page, *messages, {**messages[0], "url": other_video, "label": "240p", "group": other_video})
    streams = page.evaluate(COOKIE_REQUEST_JS, [messages[0]["url"], "session=1"])
    assert cookies_by_label(streams) == {"1080p": "session=1", "720p": "session=1", "480p": None, "240p": None}


def test_quality_keeps_the_cookies_of_its_own_request(fresh_worker):
    page = fresh_worker()
    messages = quality_messages("own-directory")
    send(page, *messages)
    page.evaluate(COOKIE_REQUEST_JS, [messages[0]["url"], "signed=1080"])
    page.evaluate(COOKIE_REQUEST_JS, [messages[1]["url"], "signed=720"])
    streams = page.evaluate(COOKIE_REQUEST_JS, [messages[0]["url"], "signed=1080b"])
    cookies = cookies_by_label(streams)
    assert (cookies["1080p"], cookies["720p"]) == ("signed=1080b", "signed=720")


RELOADED_PLAYER_JS = """async ([first, second, onPage]) => {
    const asked = [];
    chrome.tabs.sendMessage = (tabId, message, options) => {
        asked.push([tabId, message.action, options.frameId]);
        return onPage === null ? Promise.reject(new Error("no such frame")) : Promise.resolve(onPage);
    };
    const report = (messages, frameId) => messages.forEach(m =>
        window.__messageListeners[0](m, {tab: {id: 7, url: m.referer}, frameId}, () => {}));
    report(first, 3);
    report(second, 4);
    await window.__getStreams(7);
    await new Promise(r => setTimeout(r, 50));
    return {asked, streams: await window.__getStreams(7)};
}"""


@pytest.mark.parametrize("template", ["https://cdn.example.net/{}/v/{{}}.mp4", "https://cdn.example.net/v/{{}}.mp4?t={}",
                                      "https://{}.example.net/v/{{}}.mp4"], ids=["path", "query", "host"])
@pytest.mark.parametrize("on_page", [None, False, True], ids=["frame-gone", "source-gone", "still-there"])
def test_newly_signed_qualities_replace_those_no_longer_on_the_page(fresh_worker, template, on_page):
    labels = ("1080p", "720p", "360p")

    def report(token):
        urls = [template.format(token).format(label) for label in labels]
        return [{"action": "REGISTER_QUALITY", "url": url, "label": label, "group": urls[0], "referer": PAGE}
                for url, label in zip(urls, labels, strict=True)]

    old, new = report("tok1"), report("tok2")
    result = fresh_worker().evaluate(RELOADED_PLAYER_JS, [old, new, on_page])
    listed = [*old, *new] if on_page else new
    assert [s["url"] for s in result["streams"]] == [m["url"] for m in listed]
    assert result["asked"] == [[7, "IS_QUALITY_ON_PAGE", 3]] * 3


def test_qualities_of_other_pages_and_files_are_never_replaced(fresh_worker):
    old = quality_messages("own-directory")
    other_page = [{**m, "url": m["url"].replace("/v/", "/w/"), "group": "https://cdn.example.net/w",
                   "referer": f"{PAGE}-2"} for m in old]
    other_file = [{**m, "url": m["url"].replace("clip", "next"), "group": "https://cdn.example.net/n"} for m in old]
    result = fresh_worker().evaluate(RELOADED_PLAYER_JS, [old, [*other_page, *other_file], False])
    assert len(result["streams"]) == 9
    assert result["asked"] == []


@pytest.mark.parametrize("request_first", [True, False], ids=["requested-first", "requested-later"])
def test_labelled_player_sources_are_listed_as_qualities(fresh_worker, request_first):
    page = fresh_worker()
    messages = [{**m, "action": "REGISTER_PLAYER_SOURCE", "contentType": "video/mp4"}
                for m in quality_messages("same-directory")]
    playing = messages[2]["url"]
    if request_first:
        page.evaluate(REQUEST_JS, playing)
    send(page, *messages)
    streams = page.evaluate(REQUEST_JS, playing)
    assert {s["url"]: s["label"] for s in streams} == {m["url"]: m["label"] for m in messages}
    assert {s["qualityGroup"] for s in streams} == {messages[0]["url"]}


def test_labelled_player_source_still_needs_a_stream(fresh_worker):
    message = {"action": "REGISTER_PLAYER_SOURCE", "url": "https://cdn.example.net/get?id=1", "label": "720p",
               "group": "https://cdn.example.net/get?id=1", "referer": PAGE, "contentType": ""}
    assert send(fresh_worker(), message) == []


def test_reloaded_player_replaces_its_listed_qualities(fresh_worker):
    old, new = ([{**m, "action": "REGISTER_PLAYER_SOURCE", "url": m["url"].replace("t=1", token), "contentType": "",
                  "group": token_group} for m in quality_messages("same-directory")]
                for token, token_group in (("t=1", "https://cdn.example.net/1"), ("t=2", "https://cdn.example.net/2")))
    result = fresh_worker().evaluate(RELOADED_PLAYER_JS, [old, new, None])
    assert [s["url"] for s in result["streams"]] == [m["url"] for m in new]


@pytest.mark.parametrize(("on_page", "replaced"), [(None, True), (False, True), (True, False)],
                         ids=["frame-gone", "source-gone", "still-there"])
def test_stale_qualities_are_replaced_when_the_first_address_is_unchanged(fresh_worker, on_page, replaced):
    # The first quality's address names the group, so both sets have the same one here.
    old = quality_messages("same-directory")
    new = [old[0], *({**m, "url": m["url"].replace("t=1", "t=2")} for m in old[1:])]
    result = fresh_worker().evaluate(RELOADED_PLAYER_JS, [old, new, on_page])
    listed = new if replaced else [*old, *new[1:]]
    assert [s["url"] for s in result["streams"]] == [m["url"] for m in listed]
