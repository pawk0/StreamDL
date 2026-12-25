"""Dashboard form feedback, provider naming, and the sizes and contrast of small controls."""
import re

import pytest
from playwright.sync_api import expect

from server.config import load_settings, save_settings
from tests.contrast import CONTRAST_JS
from tests.dashboard import BASE_TEST_URL, CSS_PATH, open_rendered_dashboard, saved_settings

TASK = {"id": "t", "title": "T", "url": "https://example.com/v.mp4", "page_url": "https://example.com/watch",
        "status": "queued", "provider_id": "example.com", "provider": "example.com", "size_checked": True}


def open_settings(page):
    """Open the dialog and wait until it is filled: edits made before that are overwritten."""
    page.locator("#btn-open-settings").click()
    expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")


def open_settings_with_cards(page, cards):
    page.goto(f"{BASE_TEST_URL}/")
    open_settings(page)
    for i, (name, patterns) in enumerate(cards):
        page.locator("#btn-add-provider").click()
        page.locator(".provider-name-input").nth(i).fill(name)
        page.locator(".provider-patterns-input").nth(i).fill(patterns)


@pytest.mark.parametrize(
    ("cards", "error"),
    [
        ([("", "*lost.com*")], "Enter a name for the provider, or delete it"),
        ([("Foo", "*a.com*"), ("Foo", "*b.com*")], 'Provider "Foo" is listed twice; rename or delete one'),
        ([("Foo Bar", "*a.com*"), ("foobar", "*b.com*")],
         'Provider names "Foo Bar" and "foobar" are too similar; rename or delete one'),
    ],
    ids=["blank-name", "same-name", "same-id"],
)
def test_settings_refuse_providers_that_would_be_lost(browser, cards, error):
    settings = saved_settings()
    page = open_rendered_dashboard(browser, [], settings)
    try:
        open_settings_with_cards(page, cards)
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#toast-container .toast.error")).to_have_text(error)
        expect(page.locator(".provider-name-input").last).to_be_focused()
        expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")
        assert settings["providers"] == []
    finally:
        page.close()


def test_settings_save_names_in_any_script_and_skip_blank_cards(browser):
    settings = saved_settings()
    page = open_rendered_dashboard(browser, [], settings)
    names = ["日本 1", "中文 1", "🎬"]
    try:
        open_settings_with_cards(page, [(name, "*a.com*") for name in names] + [("", "")])
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#toast-container .toast.success")).to_be_visible()
        saved = settings["providers"]
        assert [p["name"] for p in saved] == names
        assert [p["id"] for p in saved] == ["日本1", "中文1", "🎬"]
    finally:
        page.close()

    # The server derives the same IDs when none (or, from older versions, a blank one) is stored.
    save_settings({"providers": [{"name": name, "id": ""} for name in names]})
    assert [p["id"] for p in load_settings()["providers"]] == [p["id"] for p in saved]


def test_mapping_dialog_says_what_it_did(browser):
    settings = saved_settings(providers=[
        {"id": "site", "name": "Site", "patterns": ["*example.com*"], "max_concurrent": None}])
    page = open_rendered_dashboard(browser, [TASK], settings)
    toasts = page.locator("#toast-container .toast.success")
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(".btn-map-provider").click()
        page.locator("#btn-submit-add-domain").click()
        expect(toasts.last).to_have_text("Site already includes *example.com*")
        page.locator(".btn-map-provider").click()
        page.locator("#input-new-provider-name").fill("SITE")
        page.locator("#input-new-provider-pattern").fill("*other.com*")
        page.locator("#btn-submit-new-provider").click()
        expect(toasts.last).to_have_text('Updated existing provider "Site"')
        assert [p["patterns"] for p in settings["providers"]] == [["*example.com*", "*other.com*"]]
    finally:
        page.close()


@pytest.mark.parametrize(
    ("opener", "button", "api"),
    [
        (None, "#btn-submit-download", "download"),
        ("#btn-open-settings", '#form-settings button[type="submit"]', "settings"),
        (".btn-map-provider", "#btn-submit-add-domain", "settings"),
        (".btn-map-provider", "#btn-submit-new-provider", "settings"),
    ],
    ids=["download", "settings", "add-domain", "new-provider"],
)
def test_submit_buttons_ignore_a_second_click_while_saving(browser, opener, button, api):
    settings = saved_settings(providers=[{"id": "site", "name": "Site", "patterns": [], "max_concurrent": None}])
    page = open_rendered_dashboard(browser, [TASK], settings)
    held = []

    def hold_posts(route):
        if route.request.method == "POST":
            held.append(route)
        else:
            route.fallback()

    page.route(f"{BASE_TEST_URL}/api/{api}", hold_posts)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator("#input-url").fill("https://example.com/v")
        expect(page.locator(".btn-map-provider")).to_be_visible()
        if opener:
            page.locator(opener).click()
            # The settings dialog opens only once it is filled.
            expect(page.locator(".modal-backdrop.open")).to_have_count(1)
        with page.expect_request(lambda r: r.method == "POST"):
            page.locator(button).evaluate("b => { b.click(); b.click(); }")
        expect(page.locator(button)).to_be_disabled()
        # An unhandled server error is plain text; the dashboard still names what failed.
        held[0].fulfill(status=500, content_type="text/plain", body="Internal Server Error")
        expect(page.locator(button)).to_be_enabled()
        expect(page.locator("#toast-container .toast.error")).to_contain_text("Failed to")
        assert len(held) == 1
    finally:
        page.close()


ALREADY_DOWNLOADED = "You already downloaded this in the same quality and format"


def open_with_download_warning(browser):
    """The dashboard after submitting a link that was already downloaded, and the requests it sent."""
    page = open_rendered_dashboard(browser, [], styled=True)
    sent = []

    def answer(route):
        sent.append(route.request.post_data_json)
        if sent[-1].get("warn_if_downloaded"):
            route.fulfill(status=409, json={
                "success": False, "error": ALREADY_DOWNLOADED, "already_downloaded": True})
        else:
            route.fulfill(json={"success": True})

    page.route(f"{BASE_TEST_URL}/api/download", answer)
    page.goto(f"{BASE_TEST_URL}/")
    expect(page.locator("#download-again")).to_be_hidden()
    page.locator("#input-url").fill("https://example.com/v")
    page.locator("#input-url").press("Enter")
    expect(page.locator("#download-again")).to_be_visible()
    return page, sent


def test_downloaded_link_can_be_downloaded_again(browser):
    page, sent = open_with_download_warning(browser)
    try:
        notice = page.locator("#download-again")
        expect(page.locator("#download-again-text")).to_have_text(ALREADY_DOWNLOADED)
        expect(page.locator("#toast-container .toast")).to_have_count(0)
        expect(page.locator("#input-url")).to_have_value("https://example.com/v")
        assert page.locator("#download-again-text").evaluate(CONTRAST_JS) >= 4.5

        page.locator("#btn-download-again").click()
        expect(page.locator("#toast-container .toast.success")).to_be_visible()
        expect(notice).to_be_hidden()
        expect(page.locator("#input-url")).to_have_value("")
        expect(page.locator("#input-url")).to_be_focused()
        assert sent == [{**sent[0], "warn_if_downloaded": True}, {**sent[0], "warn_if_downloaded": False}]
    finally:
        page.close()


@pytest.mark.parametrize("edit", [
    lambda page: page.locator("#input-url").fill("https://example.com/other"),
    lambda page: page.locator("#select-quality").select_option("720p"),
    lambda page: page.locator("#select-format").select_option("mkv"),
], ids=["url", "quality", "format"])
def test_editing_the_form_withdraws_the_download_warning(browser, edit):
    page, sent = open_with_download_warning(browser)
    try:
        edit(page)
        expect(page.locator("#download-again")).to_be_hidden()
        assert len(sent) == 1
    finally:
        page.close()


def test_saving_settings_withdraws_the_download_warning(browser):
    """Saved defaults replace the form's quality and format, so the warning no longer fits them."""
    page, _ = open_with_download_warning(browser)
    try:
        open_settings(page)
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#toast-container .toast.success")).to_be_visible()
        expect(page.locator("#download-again")).to_be_hidden()
    finally:
        page.close()


def test_reopened_mapping_dialog_stays_locked_while_saving(browser):
    """Each save rewrites the whole provider list, so a second one started early would drop the first."""
    settings = saved_settings(providers=[{"id": "site", "name": "Site", "patterns": [], "max_concurrent": None}])
    page = open_rendered_dashboard(browser, [TASK], settings)
    held = []
    page.route(f"{BASE_TEST_URL}/api/settings",
               lambda route: held.append(route) if route.request.method == "POST" else route.fallback())
    add, create = page.locator("#btn-submit-add-domain"), page.locator("#btn-submit-new-provider")
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(".btn-map-provider").click()
        with page.expect_request(lambda r: r.method == "POST"):
            create.click()
        page.locator("#btn-close-map-provider").click()
        page.locator(".btn-map-provider").click()
        expect(add).to_be_disabled()
        expect(create).to_be_disabled()
        held[0].fulfill(status=500, json={"success": False, "error": "Disk full"})
        expect(add).to_be_enabled()
        expect(create).to_be_enabled()
    finally:
        page.close()


def test_broken_thumbnail_shows_the_play_icon(browser):
    page = open_rendered_dashboard(browser, [{**TASK, "thumbnail": "https://example.com/gone.jpg"}])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        expect(page.locator(".task-thumb svg")).to_be_visible()
        expect(page.locator(".task-thumb img")).to_have_count(0)
    finally:
        page.close()


def test_thumbnails_load_lazily_and_send_no_referrer(browser):
    tasks = [{**TASK, "id": f"t{i}", "thumbnail": f"https://example.com/{i}.jpg"} for i in range(100)]
    page = open_rendered_dashboard(browser, tasks)
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'
    requested = []
    page.on("request", lambda request: requested.append(request.url))
    page.route("https://example.com/*.jpg", lambda route: route.fulfill(content_type="image/svg+xml", body=svg))
    try:
        with page.expect_request("https://example.com/0.jpg") as first:
            page.goto(f"{BASE_TEST_URL}/")
        assert "referer" not in first.value.all_headers()
        # Give eager loading time to show up, or this would pass without lazy loading.
        page.wait_for_timeout(500)
        assert "https://example.com/99.jpg" not in requested
        with page.expect_request("https://example.com/99.jpg"):
            page.locator(".task-item").last.scroll_into_view_if_needed()
    finally:
        page.close()


def test_small_text_contrast_and_target_sizes(browser):
    tasks = [{**TASK, "id": s, "status": s, "error_message": "Broke"} for s in ("queued", "processing", "failed")]
    page = open_rendered_dashboard(browser, tasks)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.add_style_tag(path=str(CSS_PATH))
        page.add_style_tag(content="*, *::before { transition: none !important; animation: none !important; }")
        page.locator(".task-item").first.wait_for()
        for selector in (".stat-footer", ".task-url", ".task-url-label", ".task-size-unknown",
                         ".badge-processing", ".badge-failed", ".task-error-text", "#btn-submit-download"):
            assert page.locator(selector).first.evaluate(CONTRAST_JS) >= 4.5, selector
        # Icons need 3:1.
        assert page.locator(".btn-copy").first.evaluate(CONTRAST_JS) >= 3

        open_settings(page)
        assert page.locator("#modal-settings .form-hint").first.evaluate(CONTRAST_JS) >= 4.5
        for selector in (".btn-map-provider", ".btn-copy", "#btn-close-settings"):
            box = page.locator(selector).first.bounding_box()
            assert box is not None, selector
            assert min(box["width"], box["height"]) >= 24, selector
    finally:
        page.close()


@pytest.mark.parametrize("width", [360, 390, 1280])
def test_provider_card_controls_share_one_line(browser, width):
    page = open_rendered_dashboard(browser, [])
    page.set_viewport_size({"width": width, "height": 844})
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.add_style_tag(path=str(CSS_PATH))
        open_settings(page)
        add = page.locator("#btn-add-provider")
        add.click()
        assert add.evaluate("b => getComputedStyle(b).whiteSpace") == "nowrap"
        bottoms = page.locator(".provider-limit-input, .provider-delay-input, .btn-remove-provider").evaluate_all(
            "els => els.map(e => e.getBoundingClientRect().bottom)")
        assert max(bottoms) - min(bottoms) < 3
        assert page.locator(".provider-card-header .provider-field-label").evaluate_all(
            "els => els.every(e => e.scrollWidth <= e.parentElement.clientWidth)")
    finally:
        page.close()


def test_dashboard_loads_nothing_from_third_parties(client):
    html = client.get("/").text
    assert re.findall(r'(?:href|src)="((?:https?:)?//[^"]+)"', html) == []
    fonts = re.findall(r"url\(\.\./(fonts/[^)]+)\)", client.get("/static/css/fonts.css").text)
    assert fonts
    for font in fonts:
        response = client.get(f"/static/{font}")
        assert response.status_code == 200, font
        assert response.content.startswith(b"wOF2"), font


def test_card_text_keeps_domain_case_whole_words_and_icons(browser):
    task = {**TASK, "status": "failed", "error_message": "First problem"}
    page = open_rendered_dashboard(browser, [task])
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.add_style_tag(path=str(CSS_PATH))
        assert page.locator(".badge-provider > span").inner_text().strip() == "example.com"
        error = page.locator(".task-error-text")
        expect(error).to_have_css("word-break", "normal")
        expect(error).to_have_css("overflow-wrap", "anywhere")
        expect(error.locator("svg")).to_have_count(1)

        # A changed message updates the element in place and must keep its icon.
        task["error_message"] = "Second <b>problem</b>"
        page.evaluate("window.__testFetchQueue()")
        expect(error).to_have_text("Second <b>problem</b>")
        expect(error.locator("svg")).to_have_count(1)
    finally:
        page.close()


@pytest.mark.parametrize("width", [360, 768])
def test_quality_and_format_share_a_row(browser, width):
    page = open_rendered_dashboard(browser, [TASK])
    page.set_viewport_size({"width": width, "height": 844})
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.add_style_tag(path=str(CSS_PATH))
        # Applying the stylesheet late animates the controls into place; measure them at rest.
        page.add_style_tag(content="* { transition: none !important; }")
        boxes = [page.locator(s).bounding_box() for s in ("#input-url", "#select-quality", "#select-format", "#btn-submit-download")]
        url, quality, fmt, button = (box or {} for box in boxes)
        assert quality["y"] == fmt["y"]
        assert url["y"] + url["height"] <= quality["y"]
        assert quality["y"] + quality["height"] <= button["y"]
        assert url["width"] == button["width"]

        page.locator(".btn-map-provider").click()
        page.wait_for_function("document.querySelector('#modal-map-provider .modal-card').getAnimations().length === 0")
        heights = page.locator("#select-existing-provider, #btn-submit-add-domain").evaluate_all("els => els.map(e => e.offsetHeight)")
        assert heights[0] == heights[1]
    finally:
        page.close()


def test_reduced_motion_stops_entrances_and_transitions(browser):
    page = open_rendered_dashboard(browser, [TASK])
    page.emulate_media(reduced_motion="reduce")
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.add_style_tag(path=str(CSS_PATH))
        expect(page.locator("#modal-settings .modal-card")).to_have_css("animation-name", "none")
        for selector in ("#btn-submit-download", ".progress-bar-fill", ".disk-meter-fill"):
            expect(page.locator(selector)).to_have_css("transition-duration", "0s")
        page.locator(".task-item").evaluate("card => card.classList.add('task-moved')")
        expect(page.locator(".task-item")).to_have_css("animation-timing-function", "steps(1)")
    finally:
        page.close()


@pytest.mark.parametrize(("width", "digits"), [(390, "normal"), (1280, "tabular-nums")])
def test_tab_counts_use_narrow_digits_only_on_phones(browser, width, digits):
    """Equal-width digits stop the tabs shifting, but at phone width they cost an extra line."""
    page = open_rendered_dashboard(browser, [TASK])
    page.set_viewport_size({"width": width, "height": 844})
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.add_style_tag(path=str(CSS_PATH))
        expect(page.locator(".tab-btn").first).to_have_css("font-variant-numeric", digits)
    finally:
        page.close()


CONFLICT = {"success": False, "error": "The providers were changed elsewhere"}


def test_settings_save_sends_only_what_changed(browser):
    provider = {"id": "old-id", "name": "Site", "patterns": ["*site.com*"], "max_concurrent": 2,
                "max_fragments": None, "request_delay_ms": None}
    page = open_rendered_dashboard(browser, [], saved_settings(providers=[provider]))
    posted = []
    page.on("request", lambda r: posted.append(r.post_data_json) if r.method == "POST" else None)
    save, dialog = page.locator('#form-settings button[type="submit"]'), page.locator("#modal-settings")
    try:
        page.goto(f"{BASE_TEST_URL}/")
        open_settings(page)
        page.locator("#setting-quality").select_option("480p")
        save.click()
        expect(dialog).not_to_have_class("modal-backdrop open")
        assert posted == [{"default_quality": "480p"}]

        open_settings(page)
        page.locator(".provider-limit-input").fill("3")
        save.click()
        expect(dialog).not_to_have_class("modal-backdrop open")
        assert set(posted[1]) == {"providers", "expected_providers"}
        assert posted[1]["providers"][0]["max_concurrent"] == 3
        assert posted[1]["expected_providers"] == [provider]
    finally:
        page.close()


def test_settings_dialog_stays_open_when_providers_changed_elsewhere(browser):
    page = open_rendered_dashboard(browser, [], saved_settings())
    page.route(f"{BASE_TEST_URL}/api/settings", lambda route: route.fulfill(status=409, json=CONFLICT)
               if route.request.method == "POST" else route.fallback())
    try:
        open_settings_with_cards(page, [("Mine", "*mine.com*")])
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#toast-container .toast.error")).to_have_text(CONFLICT["error"])
        expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")
        expect(page.locator(".provider-name-input")).to_have_value("Mine")
    finally:
        page.close()


@pytest.mark.parametrize("conflicts", [1, 3], ids=["once", "every-time"])
def test_mapping_starts_over_when_providers_changed_elsewhere(browser, conflicts):
    site = {"id": "site", "name": "Site", "patterns": [], "max_concurrent": None}
    other = {"id": "other", "name": "Other", "patterns": ["*other.com*"], "max_concurrent": None}
    settings = saved_settings(providers=[site])
    page = open_rendered_dashboard(browser, [TASK], settings)
    posts = []

    def conflict(route):
        if route.request.method != "POST":
            return route.fallback()
        posts.append(route.request.post_data_json)
        if len(posts) > conflicts:
            return route.fallback()
        # Another tab added a provider between this save's load and its post.
        settings["providers"] = [site, other]
        return route.fulfill(status=409, json=CONFLICT)

    page.route(f"{BASE_TEST_URL}/api/settings", conflict)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        page.locator(".btn-map-provider").click()
        page.locator("#btn-submit-add-domain").click()
        if conflicts == 1:
            expect(page.locator("#toast-container .toast.success")).to_have_text("Added *example.com* to Site!")
            assert settings["providers"] == [{**site, "patterns": ["*example.com*"]}, other]
            assert len(posts) == 2
        else:
            expect(page.locator("#toast-container .toast.error")).to_have_text(CONFLICT["error"])
            assert len(posts) == 3
    finally:
        page.close()


@pytest.mark.parametrize("key", ["redact_logs", "deep_verify"])
def test_toggle_loads_and_saves(browser, key):
    toggle = f"#setting-{key.replace('_', '-')}"
    settings = saved_settings(**{key: True})
    page = open_rendered_dashboard(browser, [], settings)
    try:
        page.goto(f"{BASE_TEST_URL}/")
        open_settings(page)
        expect(page.locator(toggle)).to_be_checked()
        page.locator(toggle).uncheck()
        page.locator('#form-settings button[type="submit"]').click()
        expect(page.locator("#toast-container .toast.success")).to_be_visible()
        assert settings[key] is False
    finally:
        page.close()


@pytest.mark.parametrize(
    ("response", "toast", "text"),
    [
        ({"body": "line 1\nline 2\n"}, "Redacted log copied", "line 1\nline 2\n"),
        ({"body": ""}, "The log is empty", None),
        ({"status": 500}, "Failed to load the log", None),
    ],
    ids=["copied", "empty", "failed"],
)
def test_copy_redacted_log(browser, response, toast, text):
    page = open_rendered_dashboard(browser, [], saved_settings())
    page.add_init_script("""
        window.copied = null;
        Object.defineProperty(navigator, 'clipboard', { value: { writeText: async t => { window.copied = t; } } });
        Object.defineProperty(window, 'isSecureContext', { value: true });
    """)
    page.route(f"{BASE_TEST_URL}/api/logs", lambda route: route.fulfill(content_type="text/plain", **response))
    try:
        page.goto(f"{BASE_TEST_URL}/")
        open_settings(page)
        page.locator("#btn-copy-log").click()
        expect(page.locator("#toast-container .toast")).to_have_text(toast)
        assert page.evaluate("window.copied") == text
        # Copying neither saves nor closes the dialog.
        expect(page.locator("#modal-settings")).to_have_class("modal-backdrop open")
        expect(page.locator("#btn-copy-log")).to_be_enabled()
    finally:
        page.close()
