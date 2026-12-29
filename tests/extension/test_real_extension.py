"""The unpacked extension loaded into real Chromium and Firefox: what its background lists for a page.

The other extension tests drive each script with mock browser APIs. Only a real browser shows
behaviour of its own, such as the Xray wrappers through which a Firefox content script sees
page objects. Firefox gets the extension as a temporary add-on over its remote debugging
protocol, as about:debugging and web-ext install it; these tests are skipped where Playwright's
Firefox is not installed (uv run playwright install firefox).
"""

import contextlib
import json
import socket
import tempfile
import time
from collections.abc import Callable, Iterator
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import BrowserContext, Route, sync_playwright

EXTENSION_DIR = Path(__file__).resolve().parent.parent.parent / "extension"
EXTENSION_ID = "streamdl@local"
PAGE_URL = "https://site.example.com/video/sample-clip"

LINK_720 = (
    "https://site.example.com/get_file/3/4fbc/56000/56297/56297_720p.mp4/"
    "?v-acctoken=HTxq&download=true&download_filename=sample-clip_720p.mp4"
)
LINK_480 = "https://site.example.com/get_file/3/dbde/56000/56297/56297.mp4/?download=true"
LINK_240 = "https://site.example.com/dload/ABCDEFGHi1p/240/12345678-240p.mp4"

PAGE_HTML = f"""<!DOCTYPE html><html><head><title>Sample clip</title></head><body>
<video src="https://cdn.example.net/media/clip.webm"></video>
<ul class="download-list">
  <li><span class="download-link" data-href="{LINK_720.replace("&", "&amp;")}"
            data-attach-session="PHPSESSID">MP4  720p, 73.54 Mb</span></li>
  <li><span class="download-link" data-href="/get_file/3/dbde/56000/56297/56297.mp4/?download=true"
            data-attach-session="PHPSESSID">MP4  480p, 46.02 Mb</span></li>
</ul>
<span class="download-h264"> or <a href="/dload/ABCDEFGHi1p/240/12345678-240p.mp4"> MP4 (240p, h264, 53.91 MB)</a></span>
<span data-href="/members/login/">Log in</span>
</body></html>"""

# What the background lists for every tab, in a form both browsers return as a string.
READ_STREAMS_JS = "JSON.stringify([...streamsByTab.values()].flat().map(s => [s.type, s.label || '', s.url]))"

EXPECTED = [
    ["WebM Video", "", "https://cdn.example.net/media/clip.webm"],
    ["Download Link", "MP4 720p, 73.54 Mb", LINK_720],
    ["Download Link", "MP4 480p, 46.02 Mb", LINK_480],
    ["Download Link", "MP4 (240p, h264, 53.91 MB)", LINK_240],
]

EMBED_URL = "https://player.example.net/embed/abc"
EMBEDDING_PAGE_URL = "https://site.example.com/watch/"
QUALITIES = ("1080p", "720p", "360p")

# Loads a second time shortly after the first, like a player that sets a cookie on a first visit.
RELOAD_ONCE_JS = """<script>if (!sessionStorage.seen) {
  sessionStorage.seen = 1; setTimeout(() => location.reload(), 300);
}</script>"""

# Shaped like JW Player: jwplayer(id).setup(config).
JWPLAYER_JS = "<script>window.jwplayer = () => ({ setup() {} });</script>"


def source_elements(folder: str) -> str:
    sources = (f'<source src="https://cdn.example.net/{folder}/{q}.mp4" title="{q}">' for q in QUALITIES)
    return f"<video>{''.join(sources)}</video>"


def player_setup(folder: str) -> str:
    sources = [{"file": f"https://cdn.example.net/{folder}/{q}.mp4", "label": q} for q in QUALITIES]
    return f"<script>jwplayer('v').setup({json.dumps({'sources': sources})});</script>"


ReadStreams = Callable[[], list[list[str]]]


class FirefoxDebugger:
    """A client for Firefox's remote debugging protocol: JSON packets, each prefixed by its length."""

    def __init__(self, port: int) -> None:
        deadline = time.monotonic() + 15
        while True:
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=15)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        self.buffer = b""
        self.read()  # The server's greeting.

    def read(self) -> dict[str, Any]:
        while b":" not in self.buffer:
            self.buffer += self.sock.recv(65536)
        size, _, rest = self.buffer.partition(b":")
        while len(rest) < int(size):
            rest += self.sock.recv(65536)
        packet, self.buffer = rest[: int(size)], rest[int(size) :]
        return json.loads(packet)

    def close(self) -> None:
        self.sock.close()

    def send(self, packet: dict[str, Any]) -> None:
        data = json.dumps(packet).encode()
        self.sock.sendall(str(len(data)).encode() + b":" + data)

    def request(self, packet: dict[str, Any], until: Callable[[dict[str, Any]], bool] = lambda reply: True) -> dict[str, Any]:
        self.send(packet)
        while True:
            reply = self.read()
            if reply.get("from") == packet["to"] and until(reply):
                return reply

    def install_temporary_addon(self, path: Path) -> None:
        addons_actor = self.request({"to": "root", "type": "getRoot"})["addonsActor"]
        reply = self.request({"to": addons_actor, "type": "installTemporaryAddon", "addonPath": str(path)})
        assert reply.get("addon", {}).get("id") == EXTENSION_ID, reply

    def background_console(self) -> str:
        """The console actor of the add-on's background page, as about:debugging's Inspect opens it."""
        addons = self.request({"to": "root", "type": "listAddons"})["addons"]
        descriptor = next(a["actor"] for a in addons if a["id"] == EXTENSION_ID)
        watcher = self.request({"to": descriptor, "type": "getWatcher", "isServerTargetSwitchingEnabled": True})
        self.send({"to": watcher["actor"], "type": "watchTargets", "targetType": "frame"})
        while True:
            packet = self.read()
            if packet.get("type") == "target-available-form" and "_generated_background_page" in packet["target"].get("url", ""):
                return packet["target"]["consoleActor"]

    def evaluate(self, console: str, text: str) -> Any:
        result_id = self.request(
            {"to": console, "type": "evaluateJSAsync", "text": text}, until=lambda r: "resultID" in r
        )["resultID"]
        reply = self.request({"to": console}, until=lambda r: r.get("resultID") == result_id and "result" in r)
        assert "exceptionMessage" not in reply, reply["exceptionMessage"]
        return reply["result"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve_page(route: Route) -> None:
    """Answers PAGE_URL with PAGE_HTML and every other web request with a 404, offline."""
    if route.request.url.startswith(PAGE_URL):
        route.fulfill(status=200, content_type="text/html", body=PAGE_HTML)
    else:
        route.fulfill(status=404, body="")


def launch_chromium(playwright: Any, profile: str, cleanup: contextlib.ExitStack) -> tuple[BrowserContext, ReadStreams]:
    # No network prediction: Chromium would otherwise preconnect to PAGE_URL's host on navigation,
    # outside the routes that keep this test offline.
    preferences = Path(profile) / "Default" / "Preferences"
    preferences.parent.mkdir(parents=True, exist_ok=True)
    preferences.write_text(json.dumps({"net": {"network_prediction_options": 2}}))
    # The full Chromium build: the headless shell Playwright uses by default runs no extensions.
    context = playwright.chromium.launch_persistent_context(
        profile, headless=True, channel="chromium",
        args=[f"--disable-extensions-except={EXTENSION_DIR}", f"--load-extension={EXTENSION_DIR}"],
    )
    cleanup.callback(context.close)
    worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
    return context, lambda: json.loads(worker.evaluate(READ_STREAMS_JS))


def launch_firefox(playwright: Any, profile: str, cleanup: contextlib.ExitStack) -> tuple[BrowserContext, ReadStreams]:
    if not Path(playwright.firefox.executable_path).exists():
        pytest.skip("Playwright's Firefox is not installed: run `uv run playwright install firefox`")
    port = free_port()
    context = playwright.firefox.launch_persistent_context(
        profile, headless=True, args=["-start-debugger-server", str(port)],
        firefox_user_prefs={
            "devtools.debugger.remote-enabled": True,
            "devtools.chrome.enabled": True,
            "devtools.debugger.prompt-connection": False,
        },
    )
    cleanup.callback(context.close)
    debugger = FirefoxDebugger(port)
    cleanup.callback(debugger.close)
    debugger.install_temporary_addon(EXTENSION_DIR)
    console = debugger.background_console()
    return context, lambda: json.loads(debugger.evaluate(console, READ_STREAMS_JS))


@pytest.fixture(scope="module", params=["chromium", "firefox"])
def extension_browser(request: pytest.FixtureRequest) -> Iterator[tuple[BrowserContext, ReadStreams]]:
    """A browser with the unpacked extension loaded, and a reader of what its background lists."""
    launch = launch_chromium if request.param == "chromium" else launch_firefox
    with sync_playwright() as playwright, tempfile.TemporaryDirectory() as profile, contextlib.ExitStack() as cleanup:
        context, read_streams = launch(playwright, profile, cleanup)
        context.route(lambda url: url.startswith(("http://", "https://")), serve_page)
        yield context, read_streams


def test_page_media_and_download_buttons_reach_background(extension_browser):
    context, read_streams = extension_browser
    page = context.new_page()
    errors: list[str] = []
    # Script errors, such as a content script that throws; the 404s this offline page gets are not.
    page.on("console", lambda message: message.type == "error"
            and not message.text.startswith("Failed to load resource") and errors.append(message.text))
    try:
        page.goto(PAGE_URL)

        deadline = time.monotonic() + 10
        streams = read_streams()
        while len(streams) < len(EXPECTED) and time.monotonic() < deadline:
            time.sleep(0.1)
            streams = read_streams()

        assert sorted(streams) == sorted(EXPECTED)
        assert errors == []
    finally:
        page.close()  # Its streams would otherwise stay listed in the next test.


@pytest.mark.parametrize("video", [source_elements, player_setup], ids=["source-elements", "player-setup"])
@pytest.mark.parametrize(("reloads", "folders"), [(True, ["visit2"]), (False, ["visit1", "visit1-other"])],
                         ids=["player-loads-twice", "two-videos"])
def test_embedded_player_lists_each_quality_once(extension_browser, video, reloads, folders):
    context, read_streams = extension_browser
    visits = count(1)

    # Each load of the player gets newly signed links, here a new folder.
    def serve_player(route: Route) -> None:
        folder = f"visit{next(visits)}"
        body = video(folder) + (RELOAD_ONCE_JS if reloads else video(f"{folder}-other"))
        route.fulfill(status=200, content_type="text/html", body=f"<!DOCTYPE html>{JWPLAYER_JS}{body}")

    page = context.new_page()
    try:
        page.route(EMBED_URL, serve_player)
        page.route(EMBEDDING_PAGE_URL, lambda route: route.fulfill(
            status=200, content_type="text/html",
            body=f'<!DOCTYPE html><title>Clip</title><iframe src="{EMBED_URL}" width="640" height="360"></iframe>'))
        page.goto(EMBEDDING_PAGE_URL)

        expected = sorted(["MP4 Video", q, f"https://cdn.example.net/{folder}/{q}.mp4"] for folder in folders for q in QUALITIES)
        deadline = time.monotonic() + 10
        while sorted(read_streams()) != expected and time.monotonic() < deadline:
            page.wait_for_timeout(100)  # Unlike time.sleep, lets the routes answer.
        # Two reads apart, so a list that only passes through the expected state does not count.
        page.wait_for_timeout(500)
        assert sorted(read_streams()) == expected
    finally:
        page.close()  # Its streams would otherwise stay listed in the next test.
