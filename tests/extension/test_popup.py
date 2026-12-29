import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from server.config import VALID_FORMATS, VALID_QUALITIES
from tests.contrast import CONTRAST_JS

POPUP_HTML = Path(__file__).resolve().parent.parent.parent / "extension" / "popup" / "popup.html"
SERVER_URL = "http://streamdl.test"

STREAMS = [
    {
        "url": "https://gateway.example.com/remote_control.php?file=24220.mp4&token=abc",
        "type": "Direct MP4 Stream",
        "isMaster": True,
        "referer": "https://player.example.com/embed",
        "headers": {},
        "title": "Video",
    },
    {
        "url": "https://cdn.example.com/media/24220.mp4",
        "type": "MP4 Video",
        "isMaster": True,
        "referer": "https://player.example.com/embed",
        "headers": {"User-Agent": "CapturedUA"},
        "title": "Video",
        "size": 734003200,
    },
]

PLAYLIST = {
    "url": "https://cdn.example.com/hls/master.m3u8",
    "type": "HLS (.m3u8)",
    "isMaster": True,
    "referer": "https://player.example.com/embed",
    "headers": {},
    "title": "Video",
}

MOCK_CHROME_JS = """
(() => {
    const config = %s;
    window.__sentDownloads = [];
    window.__sentTabIds = [];
    window.__clearedTabs = [];
    window.__answerDownload = null;
    window.chrome = {
        runtime: {
            lastError: null,
            sendMessage: (message, cb) => {
                if (message.action === "GET_TAB_STREAMS") {
                    if (config.workerSilent) return;
                    cb(config.workerDown ? undefined : { streams: config.streams });
                } else if (message.action === "SEND_DOWNLOAD") {
                    window.__sentDownloads.push(message.payload);
                    window.__sentTabIds.push(message.tabId);
                    const answer = () => cb((message.payload.warn_if_downloaded && config.warnResponse) || config.sendResponse || { success: true, task: { title: "Video", status: "queued" } });
                    if (config.holdDownloads) window.__answerDownload = answer;
                    else answer();
                } else if (message.action === "CLEAR_TAB_STREAMS") {
                    window.__clearedTabs.push(message.tabId);
                    cb({ success: true });
                }
            }
        },
        storage: {
            local: {
                get: (keys, cb) => cb({ serverUrl: config.serverUrl, cachedProviders: config.providers }),
                set: (obj, cb) => { if (cb) cb(); }
            }
        },
        tabs: {
            query: (q, cb) => cb(config.tabs || [{ id: 1, title: config.tabTitle || "Video Page", url: "https://site.example.com/watch" }]),
            create: () => {}
        }
    };
})();
"""


def open_popup(browser, providers, settings=None, streams=STREAMS, paused_clock=False, status=None, **config_overrides):
    """Load the popup against a mock extension API and server.

    With `paused_clock`, the page's timers stand still until the test moves them
    (page.clock.run_for), so a banner stays up however slow the browser is.
    `status` replaces the /api/status route handler.
    """
    page = browser.new_page()
    if paused_clock:
        page.clock.install(time=FAKE_EPOCH)
        page.clock.pause_at(FAKE_EPOCH + 1)
    config = {"streams": streams, "serverUrl": SERVER_URL, "providers": providers, **config_overrides}
    page.add_init_script(MOCK_CHROME_JS % json.dumps(config))
    page.route(f"{SERVER_URL}/api/status", status or (lambda route: route.fulfill(json={"active_count": 0})))
    page.route(
        f"{SERVER_URL}/api/settings",
        lambda route: route.fulfill(json={"settings": {"providers": providers, **(settings or {})}}),
    )
    page.goto(POPUP_HTML.as_uri())
    page.wait_for_function(f"document.getElementById('select-stream-choice').options.length === {len(streams)}")
    return page


def show_other_options(page):
    """Opens the collapsed section that holds the page download."""
    page.click("#other-options summary")
    expect(page.locator("#btn-download-page")).to_be_visible()


@pytest.mark.parametrize(
    "providers",
    [[], [{"id": "gateway", "name": "Gateway", "patterns": ["*remote_control.php*"]}]],
    ids=["no-providers", "with-providers"],
)
def test_download_keeps_selected_stream(browser, providers):
    page = open_popup(browser, providers)
    try:
        chosen = STREAMS[1]["url"]
        page.select_option("#select-stream-choice", chosen)
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")

        payload = page.evaluate("window.__sentDownloads[0]")
        assert payload["url"] == chosen
        assert payload["page_url"] == "https://site.example.com/watch"
        assert payload["headers"]["User-Agent"] == "CapturedUA"
        assert payload["size_hint"] == 734003200
        assert page.input_value("#select-stream-choice") == chosen
        assert page.text_content("#stream-url-text") == chosen
    finally:
        page.close()


def test_stream_list_and_preview_show_captured_size(browser):
    page = open_popup(browser, [])
    try:
        labels = page.eval_on_selector_all("#select-stream-choice option", "opts => opts.map(o => o.textContent)")
        assert not labels[0].endswith("MB")
        assert labels[1].endswith(" · 700.0 MB")

        # The first stream has no size, so its badge stays hidden until a measured one is picked.
        badge = page.locator("#stream-size-badge")
        assert not badge.is_visible()
        page.select_option("#select-stream-choice", STREAMS[1]["url"])
        assert badge.is_visible()
        assert badge.text_content() == "700.0 MB"
        page.select_option("#select-stream-choice", STREAMS[0]["url"])
        assert not badge.is_visible()
    finally:
        page.close()


@pytest.mark.parametrize(("select_id", "choices"), [
    ("select-quality", VALID_QUALITIES),
    ("select-format", VALID_FORMATS),
])
def test_popup_choices_match_server(select_id, choices):
    html = POPUP_HTML.read_text(encoding="utf-8")
    select = re.search(rf'<select id="{select_id}">(.*?)</select>', html, re.DOTALL)
    assert select, select_id
    assert tuple(re.findall(r'<option value="([^"]+)"', select.group(1))) == choices


def test_popup_preselects_server_default_quality_and_format(browser):
    page = open_popup(browser, [], {"default_quality": "720p", "default_format": "mkv"}, streams=[PLAYLIST, STREAMS[1]])
    try:
        page.wait_for_function("document.getElementById('select-quality').value === '720p'")
        assert page.input_value("#select-format") == "mkv"

        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        payload = page.evaluate("window.__sentDownloads[0]")
        assert payload["quality"] == "720p"
        assert payload["format"] == "mkv"
    finally:
        page.close()


def enabled_qualities(page, selector="#select-quality"):
    return tuple(page.eval_on_selector_all(f"{selector} option:enabled", "opts => opts.map(o => o.value)"))


def test_single_file_offers_only_its_own_quality(browser):
    page = open_popup(browser, [], {"default_quality": "720p"}, streams=[PLAYLIST, STREAMS[1]])
    quality, page_quality = page.locator("#select-quality"), page.locator("#select-page-quality")
    try:
        expect(quality).to_have_value("720p")
        expect(page_quality).to_be_hidden()
        assert enabled_qualities(page) == VALID_QUALITIES

        # A single file: only its own resolution, or its sound.
        page.select_option("#select-stream-choice", STREAMS[1]["url"])
        assert enabled_qualities(page) == ("best", "audio")
        expect(quality).to_have_value("best")
        expect(quality.locator("option:checked")).to_have_text("Original Quality")

        # The page download keeps the choice, and every quality to choose from.
        show_other_options(page)
        expect(page_quality).to_be_visible()
        expect(page_quality).to_have_value("720p")
        container = page.locator(".popup-container").bounding_box()
        assert container is not None
        assert container["height"] <= POPUP_MAX_HEIGHT
        assert enabled_qualities(page, "#select-page-quality") == VALID_QUALITIES
        page.select_option("#select-page-quality", "1080p")
        expect(quality).to_have_value("best")
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        page.click("#btn-download-page")
        page.wait_for_function("window.__sentDownloads.length === 2")
        assert page.evaluate("window.__sentDownloads.map(d => d.quality)") == ["best", "1080p"]

        # Back on a playlist, the choice applies to it again.
        page.select_option("#select-stream-choice", PLAYLIST["url"])
        assert enabled_qualities(page) == VALID_QUALITIES
        expect(quality).to_have_value("1080p")
        expect(quality.locator("option[value=best]")).to_have_text("Best Quality")
        expect(page_quality).to_be_hidden()
    finally:
        page.close()


def test_download_uses_the_default_quality_of_a_server_that_just_came_up(browser):
    server = {"up": False}

    def status(route):
        if server["up"]:
            route.fulfill(json={"active_count": 0})
        else:
            route.abort()

    # The clock stands still, so only the click asks the server again.
    page = open_popup(browser, [], {"default_quality": "720p"}, streams=[PLAYLIST, STREAMS[1]], paused_clock=True, status=status)
    try:
        expect(page.locator("#server-status-text")).to_have_text("Offline")
        assert page.input_value("#select-quality") == "best"
        server["up"] = True
        page.click("#btn-download-stream")
        expect(page.locator("#message-banner")).to_have_text("Queued: Video (queued)")
        assert page.evaluate("window.__sentDownloads[0].quality") == "720p"
    finally:
        page.close()


def test_single_file_can_be_saved_as_audio(browser):
    page = open_popup(browser, [])
    try:
        page.select_option("#select-quality", "audio")
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        assert page.evaluate("window.__sentDownloads[0].quality") == "audio"
    finally:
        page.close()


@pytest.mark.parametrize(
    ("tab_title", "expected"),
    [("Spider-Man - Example", "Spider-Man"), ("Show - S01E02", "Show - S01E02")],
    ids=["site-name-removed", "episode-kept"],
)
def test_file_name_drops_only_the_tabs_site_name(browser, tab_title, expected):
    page = open_popup(browser, [], tabTitle=tab_title)
    try:
        assert page.input_value("#input-video-title") == expected
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        assert page.evaluate("window.__sentDownloads[0].title") == expected
    finally:
        page.close()


def test_page_download_leaves_header_filling_to_background(browser):
    page = open_popup(browser, [])
    try:
        show_other_options(page)
        page.click("#btn-download-page")
        page.wait_for_function("window.__sentDownloads.length === 1")
        payload = page.evaluate("window.__sentDownloads[0]")
        assert payload["url"] == "https://site.example.com/watch"
        assert payload["referer"] == "https://site.example.com/watch"
        assert payload["page_url"] == "https://site.example.com/watch"
        assert payload["headers"] == {}
        # The page URL was never measured, so it carries no size.
        assert payload.get("size_hint") is None
        assert page.text_content("#message-banner") == "Queued: Video (queued)"
    finally:
        page.close()


@pytest.fixture(scope="module", params=["chromium", "firefox"])
def any_browser(request, playwright):
    engine = getattr(playwright, request.param)
    if not Path(engine.executable_path).exists():
        pytest.skip(f"Playwright's {request.param} is not installed: run `uv run playwright install {request.param}`")
    browser = engine.launch(headless=True)
    yield browser
    browser.close()


LONG_URL = "https://cdn.example.com/hls/" + "segment-path/" * 20 + "master.m3u8?" + "q" * 600
LONG_STREAMS = [
    {**STREAMS[0], "url": LONG_URL},
    {**STREAMS[1], "url": "https://cdn.example.com/" + "a" * 600 + ".mp4"},
]
LONG_TITLE = "An Extremely Long Video Title That Goes On And On " * 6
BANNER_SHOWN_MS = 4500  # How long popup.js shows a banner before hiding it.
FAKE_EPOCH = 1_700_000_000  # Start of the paused clock some tests use (any fixed time works).
POPUP_MAX_HEIGHT = 600  # Chrome and Firefox cap popups here; content past it has to be scrolled to.


def banner_box(page):
    box = page.locator("#message-banner").bounding_box()
    assert box is not None
    assert box["y"] >= 0
    # Over the header and page title only, which hold nothing to click.
    stream_section = page.locator("#stream-section").bounding_box()
    assert stream_section is not None
    assert box["y"] + box["height"] <= stream_section["y"]
    return box


@pytest.mark.parametrize("title", ["Video", LONG_TITLE], ids=["short-title", "long-title"])
def test_queued_banner_shows_without_scrolling(any_browser, title):
    page = open_popup(
        any_browser,
        [],
        streams=LONG_STREAMS,
        tabTitle=title,
        sendResponse={"success": True, "task": {"title": title, "status": "queued"}},
        paused_clock=True,
    )
    try:
        page.set_viewport_size({"width": 430, "height": POPUP_MAX_HEIGHT})
        size_before = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")

        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")

        banner = page.locator("#message-banner")
        assert banner.text_content() == f"Queued: {title} (queued)"
        assert banner.get_attribute("title") == f"Queued: {title} (queued)"
        # Showing the banner must not grow the popup into scrolling.
        assert page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]") == size_before
        # A long title is cut to one line.
        assert page.locator(".banner-line").evaluate("e => e.clientHeight < 2 * parseFloat(getComputedStyle(e).lineHeight)")
        banner_box(page)

        banner.click()
        assert banner.is_hidden()
    finally:
        page.close()


@pytest.mark.parametrize("selected", [0, 1], ids=["playlist", "single-file"])
def test_fullest_popup_fits_without_scrolling(any_browser, selected):
    page = open_popup(any_browser, [], streams=[{**PLAYLIST, "url": LONG_URL}, LONG_STREAMS[1]])
    try:
        page.select_option("#select-stream-choice", index=selected)
        show_other_options(page)
        container = page.locator(".popup-container").bounding_box()
        assert container is not None
        # Some room is left for systems whose fonts and menus are a little taller.
        assert container["height"] <= POPUP_MAX_HEIGHT - 15
        # A long URL is cut to two lines; the tooltip has all of it.
        url = page.locator("#stream-url-text")
        assert url.evaluate("e => e.clientHeight <= 2 * parseFloat(getComputedStyle(e).lineHeight) + 1")
        expect(url).to_have_attribute("title", [LONG_URL, LONG_STREAMS[1]["url"]][selected])
    finally:
        page.close()


def test_banner_hides_itself_after_a_while(any_browser):
    page = open_popup(any_browser, [], paused_clock=True)
    try:
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        banner = page.locator("#message-banner")
        page.clock.run_for(BANNER_SHOWN_MS - 100)
        assert banner.is_visible()
        page.clock.run_for(200)
        assert banner.is_hidden()
    finally:
        page.close()


def test_long_error_banner_wraps_to_three_lines(any_browser):
    error = "yt-dlp failed: HTTP Error 403: Forbidden for " + LONG_URL
    page = open_popup(
        any_browser, [], streams=LONG_STREAMS, sendResponse={"success": False, "error": error}, paused_clock=True,
    )
    try:
        page.set_viewport_size({"width": 430, "height": POPUP_MAX_HEIGHT})
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")

        assert page.get_attribute("#message-banner", "title") == error
        line_height = page.evaluate("parseFloat(getComputedStyle(document.querySelector('.banner-text')).lineHeight)")
        text_height = page.evaluate("document.querySelector('.banner-text').getBoundingClientRect().height")
        assert text_height <= 3 * line_height + 1
        banner_box(page)
        assert page.evaluate("document.documentElement.scrollWidth") == 430
    finally:
        page.close()


ALREADY_DOWNLOADED = {
    "success": False, "error": "You already downloaded this in the same quality and format", "alreadyDownloaded": True,
}


@pytest.mark.parametrize("button", ["#btn-download-stream", "#btn-download-page"])
def test_downloaded_stream_can_be_downloaded_again(any_browser, button):
    page = open_popup(any_browser, [], paused_clock=True, warnResponse=ALREADY_DOWNLOADED)
    try:
        page.set_viewport_size({"width": 430, "height": POPUP_MAX_HEIGHT})
        show_other_options(page)
        page.click(button)
        banner, again = page.locator("#message-banner"), page.locator(".banner-action")
        expect(page.locator(".banner-text")).to_have_text(ALREADY_DOWNLOADED["error"])
        # A question waits for its answer instead of timing out.
        page.clock.run_for(BANNER_SHOWN_MS * 2)
        expect(again).to_be_visible()
        banner_box(page)
        box = again.bounding_box()
        assert box is not None
        assert min(box["width"], box["height"]) >= 24

        again.click()
        expect(banner).to_have_text("Queued: Video (queued)")
        first, second = page.evaluate("window.__sentDownloads")
        assert first == {**second, "warn_if_downloaded": True}
        assert "warn_if_downloaded" not in second
    finally:
        page.close()


@pytest.mark.parametrize("withdraw", [
    lambda page: page.select_option("#select-stream-choice", STREAMS[1]["url"]),
    lambda page: page.fill("#input-video-title", "Other"),
    lambda page: page.select_option("#select-quality", "audio"),
    lambda page: page.select_option("#select-page-quality", "720p"),
    lambda page: page.locator(".banner-text").click(),
], ids=["stream", "title", "quality", "page-quality", "dismissed"])
def test_download_again_offer_is_withdrawn(browser, withdraw):
    page = open_popup(browser, [], warnResponse=ALREADY_DOWNLOADED)
    try:
        show_other_options(page)
        page.click("#btn-download-stream")
        expect(page.locator(".banner-action")).to_be_visible()
        withdraw(page)
        expect(page.locator("#message-banner")).to_be_hidden()
        assert page.evaluate("window.__sentDownloads.length") == 1
    finally:
        page.close()


def test_clear_button_forgets_tab_streams(browser):
    page = open_popup(browser, [])
    try:
        page.click("#btn-clear-streams")
        page.wait_for_function("window.__clearedTabs.length === 1")

        assert page.evaluate("window.__clearedTabs") == [1]
        assert page.text_content("#stream-filename") == "No stream"
        assert page.is_hidden("#group-other-streams")
        assert page.is_disabled("#btn-download-stream")
        assert page.is_disabled("#btn-clear-streams")
        # Only the page is left to download, in any quality.
        assert enabled_qualities(page) == VALID_QUALITIES
        show_other_options(page)
        assert page.is_hidden("#select-page-quality")
    finally:
        page.close()


def download_link(name, label, label_size=None):
    return {
        "url": f"https://site.example.com/get_file/3/0517/56000/56297/{name}/?download=true",
        "type": "Download Link",
        "isDownloadLink": True,
        "isMaster": False,
        "label": label,
        **({"labelSize": label_size} if label_size else {}),
        "referer": "https://site.example.com/watch",
        "headers": {},
        "title": "Video",
    }


def test_download_links_preselect_best_quality_and_send_tab(browser):
    streams = [
        STREAMS[1],
        download_link("56297_preview.mp4", "MP4 Preview, 70.54 Kb"),
        download_link("56297_720p.mp4", "MP4 720p, 73.54 Mb"),
        download_link("56297_1080p.mp4", "MP4 1080p, 117.00 Mb", label_size=122683392),
    ]
    page = open_popup(browser, [], streams=streams)
    try:
        labels = page.eval_on_selector_all("#select-stream-choice option", "opts => opts.map(o => o.textContent)")
        assert labels[:3] == [
            "[Download] MP4 1080p, 117.00 Mb (example.com)",
            "[Download] MP4 720p, 73.54 Mb (example.com)",
            "[Download] MP4 Preview, 70.54 Kb (example.com)",
        ]
        assert page.text_content("#stream-filename") == "MP4 1080p, 117.00 Mb"
        assert page.text_content("#stream-type-text") == "Download Link"

        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        payload = page.evaluate("window.__sentDownloads[0]")
        assert payload["url"] == streams[3]["url"]
        # The size the button states goes as a rough estimate, never as the measured size_hint.
        assert payload["size_estimate"] == streams[3]["labelSize"]
        assert payload.get("size_hint") is None
        assert payload["referer"] == "https://site.example.com/watch"
        assert page.evaluate("window.__sentTabIds") == [1]
    finally:
        page.close()


def test_qualities_are_offered_by_name_best_first(browser):
    def quality(label):
        return {**STREAMS[1], "url": f"https://cdn.example.com/v/clip_{label}.mp4", "type": "MP4 Video",
                "isMaster": True, "label": label, "qualityGroup": "https://cdn.example.com/v/clip_480p.mp4"}

    page = open_popup(browser, [], streams=[quality("480p"), quality("1080p"), quality("720p")])
    try:
        labels = page.eval_on_selector_all("#select-stream-choice option", "opts => opts.map(o => o.textContent)")
        assert [label.split(" (")[0] for label in labels] == [
            "[1080p] clip_1080p.mp4", "[720p] clip_720p.mp4", "[480p] clip_480p.mp4",
        ]
        assert page.text_content("#stream-filename") == "1080p · clip_1080p.mp4"
        assert page.text_content("#stream-type-text") == "MP4 Video"

        page.select_option("#select-stream-choice", quality("720p")["url"])
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        assert page.evaluate("window.__sentDownloads[0].url") == quality("720p")["url"]
    finally:
        page.close()


def test_server_status_follows_server_while_popup_is_open(browser):
    server = {"up": True, "settings_reads": 0}

    def status(route):
        if server["up"]:
            route.fulfill(json={"active_count": 2, "queued_count": 1, "version": "9.9"})
        else:
            route.abort()

    page = open_popup(browser, [], paused_clock=True, status=status)

    def count_settings_read(request):
        if request.url.endswith("/api/settings"):
            server["settings_reads"] += 1

    page.on("request", count_settings_read)
    pill = page.locator("#server-status")
    try:
        assert pill.get_attribute("role") == "status"
        page.wait_for_function("document.getElementById('server-status-text').textContent === 'Online · 2 active'")
        assert pill.get_attribute("class") == "server-status online"
        title = pill.get_attribute("title")
        assert SERVER_URL in title
        assert "v9.9" in title

        server["up"] = False
        page.clock.run_for(3100)
        page.wait_for_function("document.getElementById('server-status-text').textContent === 'Offline'")
        assert pill.get_attribute("class") == "server-status offline"
        assert SERVER_URL in pill.get_attribute("title")

        server["up"] = True
        page.clock.run_for(3100)
        page.wait_for_function("document.getElementById('server-status-text').textContent === 'Online · 2 active'")
        # Settings were read when the popup opened; polling does not read them again.
        assert server["settings_reads"] == 0
    finally:
        page.close()


def test_slow_server_does_not_hold_up_stream_list(browser):
    held = []
    # The status request never answers; the stream list must not wait for it.
    page = open_popup(browser, [], paused_clock=True, status=held.append)
    try:
        assert page.locator("#server-status-text").inner_text() == "Checking…"
        assert page.locator("#server-status").get_attribute("class") == "server-status checking"
        assert held
    finally:
        page.close()


def test_small_text_contrast(browser):
    providers = [{"id": "gateway", "name": "Gateway", "patterns": ["*gateway.example.com*"]}]
    page = open_popup(browser, providers)
    try:
        expect(page.locator("#server-status")).to_have_class("server-status online")
        show_other_options(page)
        page.add_style_tag(content="* { transition: none !important; animation: none !important; }")
        ratios = {selector: page.locator(selector).first.evaluate(CONTRAST_JS) for selector in (
            ".page-url", ".select-group label", ".section-title", ".badge-type", ".badge-provider",
            ".stream-filename", ".stream-url-text", ".btn-text-ghost", "#btn-download-stream",
            "#other-options summary", "#btn-download-page", ".footer-link",
        )}
        for state in ("checking", "online", "offline"):
            ratios[state] = page.locator("#server-status").evaluate(
                f"(el, _) => {{ el.className = 'server-status {state}'; return ({CONTRAST_JS})(el); }}")
        for kind in ("success", "error", "warning"):
            ratios[f"{kind} banner"] = page.locator("#message-banner").evaluate(
                f"(el, _) => {{ el.className = 'message-banner {kind}'; return ({CONTRAST_JS})(el); }}")
        assert {name: round(ratio, 2) for name, ratio in ratios.items() if ratio < 4.5} == {}
    finally:
        page.close()


def test_small_buttons_are_at_least_24px(any_browser):
    page = open_popup(any_browser, [], streams=LONG_STREAMS)
    try:
        for selector in ("#btn-copy-url", "#btn-clear-streams", "#other-options summary"):
            box = page.locator(selector).bounding_box()
            assert box is not None, selector
            assert min(box["width"], box["height"]) >= 24, (selector, box)
    finally:
        page.close()


@pytest.mark.parametrize("button", ["#btn-download-stream", "#btn-download-page"])
def test_second_click_does_not_queue_twice(browser, button):
    page = open_popup(browser, [])
    try:
        page.locator(button).evaluate("b => { b.click(); b.click(); }")
        expect(page.locator("#message-banner")).to_contain_text("Queued:")
        expect(page.locator(button)).to_be_enabled()
        assert page.evaluate("window.__sentDownloads.length") == 1
    finally:
        page.close()


def test_settings_loaded_mid_click_do_not_allow_a_second_send(browser):
    server = {"up": False}

    def status(route):
        if server["up"]:
            route.fulfill(json={"active_count": 0})
        else:
            route.abort()

    # The clock stands still, so only the click finds the server up, and then loads its settings,
    # which renders the streams again while the download is being sent.
    page = open_popup(browser, [], paused_clock=True, status=status, holdDownloads=True)
    button = page.locator("#btn-download-stream")
    try:
        expect(page.locator("#server-status-text")).to_have_text("Offline")
        server["up"] = True
        button.click()
        page.wait_for_function("window.__answerDownload !== null")
        expect(button).to_be_disabled()
        expect(button).to_have_text("Queuing...")
        # Neither does picking another stream.
        page.select_option("#select-stream-choice", STREAMS[1]["url"])
        expect(button).to_be_disabled()

        page.evaluate("window.__answerDownload()")
        expect(button).to_be_enabled()
        expect(button).to_have_text("Download Stream")
        assert page.evaluate("window.__sentDownloads.length") == 1
    finally:
        page.close()


def test_streams_cleared_while_sending_leave_nothing_to_download(browser):
    page = open_popup(browser, [], holdDownloads=True)
    try:
        page.click("#btn-download-stream")
        page.wait_for_function("window.__answerDownload !== null")
        page.click("#btn-clear-streams")
        page.evaluate("window.__answerDownload()")
        expect(page.locator("#btn-download-stream-label")).to_have_text("Download Stream")
        expect(page.locator("#btn-download-stream")).to_be_disabled()
        expect(page.locator("#btn-copy-url")).to_be_disabled()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("config", "badge", "filename", "message"),
    [({"workerDown": True}, "Error", "No stream", "Could not reach the extension's background worker"),
     ({"tabs": []}, "Error", "No stream", "Could not find the active tab"),
     ({}, "None", "No stream", "No stream captured yet")],
    ids=["worker-down", "no-tab", "no-streams"],
)
def test_nothing_to_show_says_why(browser, config, badge, filename, message):
    page = open_popup(browser, [], streams=[], **config)
    try:
        text = page.locator("#stream-url-text")
        expect(text).to_contain_text(message)
        # A sentence breaks between words, a URL anywhere.
        expect(text).to_have_css("word-break", "normal")
        expect(page.locator("#stream-type-text")).to_have_text(badge)
        expect(page.locator("#stream-filename")).to_have_text(filename)
        for button in ("#btn-copy-url", "#btn-clear-streams", "#btn-download-stream"):
            expect(page.locator(button)).to_be_disabled()
    finally:
        page.close()


def test_stream_url_can_be_copied_and_breaks_anywhere(browser):
    page = open_popup(browser, [])
    try:
        expect(page.locator("#btn-copy-url")).to_be_enabled()
        expect(page.locator("#stream-url-text")).to_have_css("word-break", "break-all")
    finally:
        page.close()


@pytest.mark.parametrize("url", ["chrome://extensions/", "about:blank", "file:///C:/video.html", None])
def test_only_web_pages_can_be_downloaded(browser, url):
    tab = {"id": 1, "title": "Page", **({"url": url} if url else {})}
    # A local file can still play a stream from the web.
    page = open_popup(browser, [], tabs=[tab])
    try:
        show_other_options(page)
        button = page.locator("#btn-download-page")
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("title", "Only http and https pages can be downloaded.")
        expect(page.locator("#select-page-quality")).to_be_disabled()
        expect(page.locator("#btn-download-stream")).to_be_enabled()

        page.click("#btn-clear-streams")
        expect(page.locator("#stream-url-text")).to_have_text("No stream captured yet. Play video on the page.")
    finally:
        page.close()


def test_audio_and_mp3_are_chosen_together(browser):
    page = open_popup(browser, [], {"default_quality": "720p", "default_format": "mkv"}, streams=[PLAYLIST, STREAMS[1]])
    quality, fmt = page.locator("#select-quality"), page.locator("#select-format")

    def expect_choice(expected_quality, expected_format):
        expect(quality).to_have_value(expected_quality)
        expect(fmt).to_have_value(expected_format)

    try:
        expect_choice("720p", "mkv")
        fmt.select_option("mp3")
        expect_choice("audio", "mp3")
        # Leaving audio by either field brings back the other's video choice.
        fmt.select_option("mp4")
        expect_choice("720p", "mp4")
        quality.select_option("audio")
        expect_choice("audio", "mp3")
        quality.select_option("1080p")
        expect_choice("1080p", "mp4")

        # The same for a single file, whose page download has a quality field of its own.
        page.select_option("#select-stream-choice", STREAMS[1]["url"])
        show_other_options(page)
        fmt.select_option("mp3")
        expect_choice("audio", "mp3")
        expect(page.locator("#select-page-quality")).to_have_value("audio")
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        page.select_option("#select-page-quality", "480p")
        expect_choice("best", "mp4")
        page.click("#btn-download-page")
        page.wait_for_function("window.__sentDownloads.length === 2")
        assert page.evaluate("window.__sentDownloads.map(d => [d.quality, d.format])") == [["audio", "mp3"], ["480p", "mp4"]]
    finally:
        page.close()


def test_page_quality_starts_at_the_chosen_quality(browser):
    # Neither the worker nor the server has answered, so nothing has rendered the choices again.
    page = open_popup(browser, [], streams=[], workerSilent=True, status=lambda route: None)
    try:
        expect(page.locator("#btn-download-page")).to_be_enabled()
        assert page.input_value("#select-quality") == "best"
        assert page.input_value("#select-page-quality") == "best"
    finally:
        page.close()


@pytest.mark.parametrize("defaults", [("best", "mp3"), ("audio", "mp4")], ids=["mp3-format", "audio-quality"])
def test_default_of_audio_sets_both_fields(browser, defaults):
    page = open_popup(browser, [], {"default_quality": defaults[0], "default_format": defaults[1]})
    try:
        expect(page.locator("#select-quality")).to_have_value("audio")
        expect(page.locator("#select-format")).to_have_value("mp3")
    finally:
        page.close()


def test_defaults_that_load_late_do_not_override_a_choice_of_video(browser):
    server = {"up": False}

    def status(route):
        if server["up"]:
            route.fulfill(json={"active_count": 0})
        else:
            route.abort()

    page = open_popup(
        browser, [], {"default_quality": "audio", "default_format": "mp3"}, streams=[PLAYLIST, STREAMS[1]],
        paused_clock=True, status=status,
    )
    try:
        expect(page.locator("#server-status-text")).to_have_text("Offline")
        page.select_option("#select-quality", "720p")
        server["up"] = True
        page.click("#btn-download-stream")
        page.wait_for_function("window.__sentDownloads.length === 1")
        assert page.evaluate("window.__sentDownloads.map(d => [d.quality, d.format])") == [["720p", "mp4"]]
    finally:
        page.close()


@pytest.mark.parametrize(
    ("write", "banner"),
    [("async () => {}", "Stream URL copied to clipboard!"),
     ("async () => { throw new Error('denied'); }", "Could not copy the stream URL.")],
    ids=["copied", "refused"],
)
def test_copy_reports_what_happened(browser, write, banner):
    page = open_popup(browser, [])
    try:
        page.evaluate(f"Object.defineProperty(navigator, 'clipboard', {{ value: {{ writeText: {write} }} }})")
        page.click("#btn-copy-url")
        expect(page.locator("#message-banner")).to_have_text(banner)
    finally:
        page.close()


def test_badges_and_layout(browser):
    # A video file is no master playlist, though its capture ranks as one.
    dash = {**PLAYLIST, "url": "https://cdn.example.com/dash/manifest.mpd", "type": "DASH (.mpd)"}
    streams = [PLAYLIST, STREAMS[1], dash]
    page = open_popup(browser, [], streams=streams)
    try:
        assert page.locator("#stream-provider-badge").inner_text() == "example.com"
        star = page.locator("#stream-type-badge svg")
        expect(page.locator("#stream-type-text")).to_have_text("HLS Master")
        expect(star).to_be_visible()
        page.select_option("#select-stream-choice", dash["url"])
        expect(page.locator("#stream-type-text")).to_have_text("DASH Master")
        expect(star).to_be_visible()
        page.select_option("#select-stream-choice", streams[1]["url"])
        expect(page.locator("#stream-type-text")).to_have_text("MP4 Video")
        expect(star).to_be_hidden()

        # The page download is an alternative, out of the way until asked for.
        expect(page.locator("#btn-download-page")).to_be_hidden()
        show_other_options(page)
        card, button = page.locator("#stream-section").bounding_box(), page.locator("#btn-download-page").bounding_box()
        assert card is not None
        assert button is not None
        assert button["y"] > card["y"] + card["height"]
    finally:
        page.close()


def test_long_provider_name_leaves_room_for_file_name_and_size(any_browser):
    name = "A very long provider name that somebody typed in the settings"
    page = open_popup(any_browser, [{"id": "long", "name": name, "patterns": ["*example.com*"]}])
    try:
        page.select_option("#select-stream-choice", STREAMS[1]["url"])
        provider = page.locator("#stream-provider-badge")
        expect(provider).to_have_text(name)
        expect(provider).to_have_attribute("title", name)
        assert provider.evaluate("e => e.scrollWidth > e.clientWidth")

        # The file name is whole, and the size ends before the copy button.
        assert page.locator("#stream-filename").evaluate("e => e.scrollWidth <= e.clientWidth")
        size, copy = page.locator("#stream-size-badge").bounding_box(), page.locator("#btn-copy-url").bounding_box()
        assert size is not None
        assert copy is not None
        assert size["x"] + size["width"] <= copy["x"]
    finally:
        page.close()


def test_reduced_motion_stops_popup_animations(browser):
    page = open_popup(browser, [], paused_clock=True)
    page.emulate_media(reduced_motion="reduce")
    try:
        show_other_options(page)
        page.click("#btn-download-page")
        expect(page.locator("#message-banner")).to_have_css("animation-name", "none")
        expect(page.locator("#btn-download-page")).to_have_css("transition-duration", "0s")
    finally:
        page.close()
