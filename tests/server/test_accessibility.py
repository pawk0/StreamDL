import re
from html.parser import HTMLParser
from pathlib import Path
from typing import override


class ButtonAttrParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.buttons: list[dict[str, str]] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        if tag == "button":
            attr_dict = {k: v for k, v in attrs if v is not None}
            self.buttons.append(attr_dict)


def test_dashboard_buttons_have_aria_labels(client):
    """Ensure key icon and action buttons in index.html have aria-label attributes."""
    res = client.get("/")
    assert res.status_code == 200
    html = res.text

    parser = ButtonAttrParser()
    parser.feed(html)

    buttons_by_id = {b["id"]: b for b in parser.buttons if "id" in b}

    assert "btn-open-settings" in buttons_by_id
    assert buttons_by_id["btn-open-settings"].get("aria-label") == "Settings"

    assert "btn-open-folder" in buttons_by_id
    assert buttons_by_id["btn-open-folder"].get("aria-label") == "Open Downloads Directory"

    assert "btn-clear-completed" in buttons_by_id
    assert buttons_by_id["btn-clear-completed"].get("aria-label") == "Clear completed and cancelled tasks"

    assert "btn-close-settings" in buttons_by_id
    assert buttons_by_id["btn-close-settings"].get("aria-label") == "Close Settings"

    assert "btn-close-map-provider" in buttons_by_id
    assert buttons_by_id["btn-close-map-provider"].get("aria-label") == "Close Map Provider"


def test_extension_popup_buttons_have_aria_labels():
    """Ensure icon buttons in extension/popup/popup.html have aria-label attributes."""
    popup_path = Path(__file__).parent.parent.parent / "extension" / "popup" / "popup.html"
    assert popup_path.exists(), f"File not found: {popup_path}"

    html = popup_path.read_text(encoding="utf-8")

    parser = ButtonAttrParser()
    parser.feed(html)

    buttons_by_id = {b["id"]: b for b in parser.buttons if "id" in b}
    assert "btn-copy-url" in buttons_by_id
    assert buttons_by_id["btn-copy-url"].get("aria-label") == "Copy stream URL"


def test_app_js_dynamic_buttons_have_aria_labels():
    """Ensure dynamically generated buttons in dashboard modules have aria-label attributes."""
    js_dir = Path(__file__).resolve().parents[2] / "server" / "static" / "js"
    js_content = "\n".join(path.read_text(encoding="utf-8") for path in js_dir.glob("*.js"))

    # Verify btn-remove-provider has aria-label
    assert re.search(r'class="btn-remove-provider"[^>]*aria-label="Delete Provider"', js_content)

    # Verify btn-cancel has aria-label
    assert re.search(r'class="[^"]*btn-cancel[^"]*"[^>]*aria-label="Cancel download"', js_content)

    # Verify btn-open-file has aria-label
    assert re.search(r'class="[^"]*btn-open-file[^"]*"[^>]*aria-label="Open Video File"', js_content)

    # Verify btn-retry has aria-label
    assert re.search(r'class="[^"]*btn-retry[^"]*"[^>]*aria-label="Retry download"', js_content)

    # Verify the task URL copy buttons have aria-label
    assert re.search(r'class="btn-copy"[^>]*aria-label="Copy \$\{', js_content)
