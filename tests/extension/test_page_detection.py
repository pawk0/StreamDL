"""content.js and page_hooks.js on real pages: embedded players and player sources found before play."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

EXTENSION_DIR = Path(__file__).resolve().parent.parent.parent / "extension"
UTILS_JS = (EXTENSION_DIR / "utils.js").read_text(encoding="utf-8")
CONTENT_JS = (EXTENSION_DIR / "content.js").read_text(encoding="utf-8")
PAGE_HOOKS_JS = (EXTENSION_DIR / "page_hooks.js").read_text(encoding="utf-8")

PAGE_URL = "https://site.example.com/watch/clip"
EMBED_URL = "https://voe.sx/e/abc123"

MOCK_RUNTIME_JS = """
window.__messages = [];
window.chrome = { runtime: {
  sendMessage: (m) => { window.__messages.push(m); return Promise.resolve(); },
  onMessage: { addListener: (cb) => { window.__ask = (m) => { let r; cb(m, {}, (v) => { r = v; }); return r; }; } },
} };
"""

# A player library shaped like JW Player: jwplayer(id) returns one API object per id.
FAKE_JWPLAYER_JS = """
(function () {
  const players = {};
  function Api(id) { this.id = id; }
  Api.prototype.setup = function (config) { this.config = config; return this; };
  Api.prototype.load = function (playlist) { this.playlist = playlist; return this; };
  window.jwplayer = function (id) { return players[id] || (players[id] = new Api(id)); };
  window.jwplayer.version = "8.0";
})();
"""

JW_SETUP_JS = """
jwplayer.key = "license";
jwplayer("vplayer").setup({
  sources: [
    { file: "https://cdn.example.net/hls/abc/master.m3u8?t=1", type: "hls" },
    { file: "/v/abc", type: "video/mp4" },
    { file: "local/master.m3u8" },
    { file: "data:video/mp4;base64,AAAA", type: "video/mp4" }
  ],
  image: "https://cdn.example.net/poster.jpg",
  tracks: [{ file: "https://cdn.example.net/sub.vtt", kind: "captions" }],
  advertising: { tag: "https://ads.example.net/vast.xml" }
});
window.__pageOk = jwplayer("vplayer").config.sources.length === 4
  && jwplayer.key === "license" && jwplayer.version === "8.0";
"""

EMBED_PAGE_HTML = f"""<!DOCTYPE html><html><head><title>Clip</title></head><body>
<header class="entry-header">
<div class="video-player">
<div class="responsive-player"><iframe src="{EMBED_URL}" width="560" height="315" scrolling="no" frameborder="0" allowfullscreen=""></iframe></div></div>
</header>
<iframe src="" data-src="https://player.example.net/embed/xyz" width="640" height="360"></iframe>
<iframe src="https://ads.example.net/embed/banner" width="300" height="50" allowfullscreen></iframe>
<iframe src="https://social.example.net/like-button" width="600" height="400"></iframe>
<script>
  setTimeout(() => {{
    const late = document.createElement("iframe");
    late.src = "https://player.example.net/e/late";
    late.setAttribute("allowfullscreen", "");
    late.width = 640; late.height = 360;
    document.body.appendChild(late);
  }}, 50);
</script>
</body></html>"""


def open_page(browser, pages, init_scripts):
    """Opens PAGE_URL with the given init scripts; routes answer every URL from `pages`."""
    page = browser.new_page()
    for script in init_scripts:
        page.add_init_script(script)

    def fulfill(route):
        url = route.request.url
        route.fulfill(status=200, content_type="text/html", body=pages.get(url, "<!DOCTYPE html><title>x</title>"))

    page.route("**/*", fulfill)
    page.goto(PAGE_URL)
    return page


def frame_for(page, url):
    return next(f for f in page.frames if f.url == url)


EXTENSION_SCRIPTS = [MOCK_RUNTIME_JS, PAGE_HOOKS_JS, UTILS_JS, CONTENT_JS]


def test_embedded_players_are_listed_without_playing(browser):
    page = open_page(browser, {PAGE_URL: EMBED_PAGE_HTML}, EXTENSION_SCRIPTS)
    page.wait_for_function("() => window.__messages.some(m => m.url === 'https://player.example.net/e/late')")
    embeds = page.evaluate("() => window.__messages.filter(m => m.action === 'REGISTER_EMBED')")
    assert sorted(m["url"] for m in embeds) == [
        "https://player.example.net/e/late",
        "https://player.example.net/embed/xyz",
        EMBED_URL,
    ]
    first = next(m for m in embeds if m["url"] == EMBED_URL)
    assert first["referer"] == PAGE_URL
    assert first["title"] == "Clip"
    page.close()


def test_player_setup_inside_embed_reports_sources(browser):
    embed_html = f"<!DOCTYPE html><title>VOE</title><script>{FAKE_JWPLAYER_JS}</script><script>{JW_SETUP_JS}</script>"
    page = open_page(browser, {PAGE_URL: EMBED_PAGE_HTML, EMBED_URL: embed_html}, EXTENSION_SCRIPTS)
    frame = frame_for(page, EMBED_URL)
    frame.wait_for_function("() => window.__pageOk !== undefined")
    assert frame.evaluate("() => window.__pageOk") is True
    sources = frame.evaluate("""() => window.__messages
        .filter(m => m.action === 'REGISTER_PLAYER_SOURCE')
        .map(m => [m.url, m.contentType, m.referer])""")
    assert sorted(sources) == [
        ["https://cdn.example.net/hls/abc/master.m3u8?t=1", "application/x-mpegurl", EMBED_URL],
        ["https://voe.sx/e/local/master.m3u8", "", EMBED_URL],
        ["https://voe.sx/v/abc", "video/mp4", EMBED_URL],
    ]
    page.close()


def test_sources_seen_before_content_script_are_replayed(browser):
    # page_hooks.js and content.js run in different worlds with no set order; here the
    # player is set up before content.js listens.
    scripts = [MOCK_RUNTIME_JS, PAGE_HOOKS_JS, FAKE_JWPLAYER_JS, JW_SETUP_JS, UTILS_JS, CONTENT_JS]
    page = open_page(browser, {PAGE_URL: "<!DOCTYPE html><title>Clip</title>"}, scripts)
    urls = page.evaluate("() => window.__messages.filter(m => m.action === 'REGISTER_PLAYER_SOURCE').map(m => m.url)")
    assert sorted(urls) == [
        "https://cdn.example.net/hls/abc/master.m3u8?t=1",
        "https://site.example.com/v/abc",
        "https://site.example.com/watch/local/master.m3u8",
    ]
    page.close()


def test_videojs_and_clappr_sources_are_reported(browser):
    html = """<!DOCTYPE html><title>Clip</title><video id="v"></video><script>
      window.videojs = function (el, opts) { return { el, opts, src(s) { this.current = s; } }; };
      const p = videojs(document.getElementById("v"),
        { sources: [{ src: "https://cdn.example.net/a/index.m3u8", type: "application/x-mpegURL" }] });
      p.src({ src: "https://cdn.example.net/b/stream", type: "video/mp4" });
      window.Clappr = { Player: class { constructor(o) { this.o = o; } load(s) { this.s = s; } } };
      const c = new Clappr.Player({ source: "https://cdn.example.net/c/playlist.m3u8", parentId: "#v" });
      c.load("https://cdn.example.net/d/master.m3u8");
      window.__pageOk = c instanceof Clappr.Player && c.o.parentId === "#v" && c.s.endsWith("master.m3u8")
        && p.current.type === "video/mp4" && p.el.id === "v";
    </script>"""
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)
    assert page.evaluate("() => window.__pageOk") is True
    sources = page.evaluate("""() => window.__messages
        .filter(m => m.action === 'REGISTER_PLAYER_SOURCE').map(m => [m.url, m.contentType])""")
    assert sorted(sources) == [
        ["https://cdn.example.net/a/index.m3u8", "application/x-mpegurl"],
        ["https://cdn.example.net/b/stream", "video/mp4"],
        ["https://cdn.example.net/c/playlist.m3u8", ""],
        ["https://cdn.example.net/d/master.m3u8", ""],
    ]
    page.close()


def quality_messages(page):
    return page.evaluate("""() => window.__messages.filter(m => m.action === 'REGISTER_QUALITY')
        .map(m => [m.url, m.label, m.group, m.referer])""")


def test_labelled_sources_of_a_video_are_reported_as_qualities(browser):
    # Fluid Player builds its quality menu from the title of each <source>.
    html = """<!DOCTYPE html><title>Clip</title><video id="v">
      <source src="https://cdn.example.net/v/clip_1080p.mp4?t=1" title="1080p" type="video/mp4">
      <source src="https://cdn.example.net/v/clip_720p.mp4?t=1" title="720p" type="video/mp4">
      <source src="https://cdn.example.net/v/clip_480p.mp4?t=1" size="480" type="video/mp4">
    </video>"""
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)
    group = "https://cdn.example.net/v/clip_1080p.mp4?t=1"
    assert quality_messages(page) == [
        [f"https://cdn.example.net/v/clip_{label}.mp4?t=1", label, group, PAGE_URL]
        for label in ("1080p", "720p", "480p")
    ]
    page.close()


def test_page_tells_whether_a_quality_is_still_on_it(browser):
    def video(name):
        return "".join(f'<source src="https://cdn.example.net/{name}/{q}.mp4" title="{q}p">' for q in (720, 360))

    html = f'<!DOCTYPE html><title>Clip</title><video id="a">{video("a")}</video><video id="b">{video("b")}</video>'
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)

    def on_page(*names):
        return [page.evaluate("url => window.__ask({action: 'IS_QUALITY_ON_PAGE', url})",
                              f"https://cdn.example.net/{name}/720.mp4") for name in names]

    assert on_page("a", "b", "unknown") == [True, True, False]
    # New sources in one player, the other player removed.
    page.evaluate("html => { document.getElementById('a').innerHTML = html; }", video("a2"))
    page.evaluate("() => document.getElementById('b').remove()")
    page.wait_for_function("() => window.__messages.some(m => m.url.includes('/a2/'))")
    assert on_page("a", "a2", "b") == [False, True, False]
    # A player that takes its <source> elements away once it has read them still has the video.
    page.evaluate("() => document.getElementById('a').replaceChildren()")
    assert on_page("a2") == [True]
    page.close()


def test_sources_without_a_choice_of_quality_stay_plain_media(browser):
    # One labelled source is no choice, and unlabelled ones are the same video in other formats.
    html = """<!DOCTYPE html><title>Clip</title>
      <video><source src="https://cdn.example.net/a/clip.mp4" title="720p"></video>
      <video><source src="https://cdn.example.net/b/clip.webm"><source src="https://cdn.example.net/b/clip.mp4"></video>"""
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)
    assert quality_messages(page) == []
    urls = page.evaluate("() => window.__messages.filter(m => m.action === 'REGISTER_DOM_MEDIA').map(m => m.url)")
    assert sorted(urls) == [f"https://cdn.example.net/{name}" for name in ("a/clip.mp4", "b/clip.mp4", "b/clip.webm")]
    page.close()


def player_qualities(page):
    return page.evaluate("""() => window.__messages.filter(m => m.action === 'REGISTER_PLAYER_SOURCE')
        .map(m => [m.url, m.label, m.group])""")


@pytest.mark.parametrize("setup", [
    'jwplayer("v").setup({ playlist: [{ title: "Clip", sources: SOURCES("file") }] })',
    'jwplayer("v").load([{ sources: SOURCES("file") }])',
    'videojs("v", { sources: SOURCES("src") })',
    'videojs("v").src(SOURCES("src"))',
    'flowplayer("#v", { clip: { sources: SOURCES("src") } })',
    'new Clappr.Player({ sources: SOURCES("source") })',
], ids=["jw-setup", "jw-load", "videojs", "videojs-src", "flowplayer", "clappr"])
def test_labelled_player_sources_are_reported_as_qualities(browser, setup):
    html = f"""<!DOCTYPE html><title>Clip</title><script>{FAKE_JWPLAYER_JS}
      window.videojs = () => ({{ src() {{}} }});
      window.flowplayer = () => ({{ load() {{}} }});
      window.Clappr = {{ Player: class {{ load() {{}} }} }};
      const SOURCES = (key) => [
        {{ [key]: "/v/master.m3u8", type: "hls" }},
        {{ [key]: "/v/clip_1080.mp4", label: "1080p HD", type: "video/mp4" }},
        {{ [key]: "/v/clip_720.mp4", label: "720", type: "video/mp4" }},
        {{ [key]: "/v/clip_480.mp4", res: 480, type: "video/mp4" }},
      ];
      {setup};
    </script>"""
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)
    base = "https://site.example.com/v/"
    group = f"{base}clip_1080.mp4"
    assert player_qualities(page) == [
        [f"{base}master.m3u8", "", ""],
        [group, "1080p HD", group],
        [f"{base}clip_720.mp4", "720p", group],
        [f"{base}clip_480.mp4", "480p", group],
    ]
    asked = page.evaluate("""urls => urls.map(url => window.__ask({action: "IS_QUALITY_ON_PAGE", url}))""",
                          [group, f"{base}other.mp4"])
    assert asked == [True, False]
    page.close()


def test_player_playlists_and_single_sources_are_no_qualities(browser):
    # The videos of a playlist each have a title, and a lone label offers no choice.
    html = f"""<!DOCTYPE html><title>Clip</title><script>{FAKE_JWPLAYER_JS}
      jwplayer("v").setup({{ playlist: [
        {{ title: "Part 1", file: "/v/part1.mp4" }}, {{ title: "Part 2", file: "/v/part2.mp4" }},
        {{ title: "Part 3", sources: [{{ file: "/v/part3.mp4", label: "720p" }}, {{ file: "/v/part3.webm" }}] }},
      ] }});
    </script>"""
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)
    assert [quality[1:] for quality in player_qualities(page)] == [["", ""]] * 4
    page.close()


def test_pages_without_players_are_untouched(browser):
    html = """<!DOCTYPE html><title>Plain</title><script>
      window.__before = typeof jwplayer + "," + typeof videojs;
      var jwplayer = 5;
      window.__after = jwplayer;
    </script>"""
    page = open_page(browser, {PAGE_URL: html}, EXTENSION_SCRIPTS)
    assert page.evaluate("() => [window.__before, window.__after]") == ["undefined,undefined", 5]
    assert page.evaluate("() => window.__messages") == []
    page.close()


PREVIEW_LINK = (
    "https://site.example.com/get_file/3/8a70/56000/56297/56297_preview.mp4/"
    "?v-acctoken=CTrM&download=true&download_filename=sample-clip_preview.mp4"
)
LINK_720 = (
    "https://site.example.com/get_file/3/4fbc/56000/56297/56297_720p.mp4/"
    "?v-acctoken=HTxq&download=true&download_filename=sample-clip_720p.mp4"
)

DOWNLOAD_BUTTONS_HTML = """<!DOCTYPE html><html><head><title>Sample clip</title></head><body>
<div class="download-video-tab">Download
    <ul class="download-list">
        <li><span class="download-link"
                  data-href="https://site.example.com/get_file/3/8a70/56000/56297/56297_preview.mp4/?v-acctoken=CTrM&amp;download=true&amp;download_filename=sample-clip_preview.mp4"
                  data-attach-session="PHPSESSID">MP4 Preview, 70.54 Kb</span></li>
        <li><span class="download-link"
                  data-href="https://site.example.com/get_file/3/4fbc/56000/56297/56297_720p.mp4/?v-acctoken=HTxq&amp;download=true&amp;download_filename=sample-clip_720p.mp4"
                  data-attach-session="PHPSESSID">MP4  720p, 73.54 Mb</span></li>
        <li><span class="download-link" data-href="/get_file/3/dbde/56000/56297/56297.mp4/?download=true"
                  data-attach-session="PHPSESSID">MP4  480p, 46.02 Mb</span></li>
    </ul>
</div>
<nav><span data-href="/members/login/">Log in</span><div data-href="https://site.example.com/videos/latest/">Latest</div></nav>
<script>
  setTimeout(() => {
    const late = document.createElement("span");
    late.textContent = "MP4 1080p, 117.00 Mb";
    late.dataset.href = "https://site.example.com/get_file/3/8d2c/56000/56297/56297_1080p.mp4/?download=true";
    document.querySelector(".download-list").appendChild(late);
  }, 50);
</script>
</body></html>"""


def test_download_buttons_are_listed_with_their_text(browser):
    page = open_page(browser, {PAGE_URL: DOWNLOAD_BUTTONS_HTML}, EXTENSION_SCRIPTS)
    page.wait_for_function("() => window.__messages.some(m => m.url && m.url.includes('_1080p.mp4'))")
    links = page.evaluate("""() => window.__messages
        .filter(m => m.action === 'REGISTER_DOWNLOAD_LINK')
        .map(m => [m.url, m.label, m.referer, m.title])""")
    assert links == [
        [PREVIEW_LINK, "MP4 Preview, 70.54 Kb", PAGE_URL, "Sample clip"],
        [LINK_720, "MP4 720p, 73.54 Mb", PAGE_URL, "Sample clip"],
        ["https://site.example.com/get_file/3/dbde/56000/56297/56297.mp4/?download=true",
         "MP4 480p, 46.02 Mb", PAGE_URL, "Sample clip"],
        ["https://site.example.com/get_file/3/8d2c/56000/56297/56297_1080p.mp4/?download=true",
         "MP4 1080p, 117.00 Mb", PAGE_URL, "Sample clip"],
    ]
    assert [m["action"] for m in page.evaluate("() => window.__messages")] == ["REGISTER_DOWNLOAD_LINK"] * 4
    page.close()


def test_download_button_text_split_by_a_slow_page_is_read_whole(browser):
    rest_may_go = threading.Event()

    class SlowPage(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b'<!DOCTYPE html><title>Clip</title><span data-href="/get_file/clip_720p.mp4/">MP4  72')
            self.wfile.flush()
            rest_may_go.wait(10)
            self.wfile.write(b"0p, 73.54 Mb</span>")

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowPage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = browser.new_page()
    try:
        for script in EXTENSION_SCRIPTS:
            page.add_init_script(script)
        page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="commit")
        page.wait_for_function("() => document.querySelector('[data-href]')?.textContent.includes('72')")
        rest_may_go.set()
        page.wait_for_load_state()
        labels = "() => window.__messages.filter(m => m.action === 'REGISTER_DOWNLOAD_LINK').map(m => m.label)"
        assert page.evaluate(labels) == ["MP4 720p, 73.54 Mb"]
    finally:
        rest_may_go.set()
        page.close()
        server.shutdown()
        server.server_close()


def dload_button(height, codec, size):
    suffix = "-av1" if codec == "AV1" else ""
    return (f'<a href="/dload/ABCDEFGHi1p/{height}/12345678-{height}p{suffix}.mp4" onclick="return false;">'
            f"\n MP4 ({height}p, {codec}, {size} MB)</a>")


# Download buttons that are ordinary links, beside links that are not downloads.
LINK_BUTTONS_HTML = f"""<!DOCTYPE html><html class="downloads-on"><head><title>Sample clip</title></head>
<body class="has-downloads">
<div class="buttons">
<u>240p:</u> <span>{dload_button(240, "AV1", "33.03")}</span> <span> or {dload_button(240, "h264", "53.91")}</span><br>
<u>2160p(4K) HD:</u> <span>{dload_button(2160, "h264", "2766.46")}</span>
</div>
<a href="/f/attribute.mp4" download>Save</a>
<a href="/f/text.webm">Download</a>
<a href="/f/address.MP4?download=1">Save</a>
<a href="/f/quality.mp4">1080p</a>
<a href="/f/size.mp4">12 MB</a>
<div id="videoDownloads"><p><a href="/f/area.mp4">MP4</a></p></div>
<a href="#" id="late">Download</a>
<a href="/wiki/File:Clip.webm">Clip</a>
<a href="/watch/clip.mp4">Watch</a>
<a href="/download/clip-mp4/">Download MP4</a>
<a href="/login?next=/f/hidden.mp4">Download 720p</a>
<a href="javascript:save('/f/script.mp4')">Download</a>
<script>setTimeout(() => {{ document.getElementById("late").href = "/f/late.mp4"; }}, 50);</script>
</body></html>"""


def test_ordinary_links_offered_as_downloads_are_listed(browser):
    page = open_page(browser, {PAGE_URL: LINK_BUTTONS_HTML}, EXTENSION_SCRIPTS)
    page.wait_for_function("() => window.__messages.some(m => m.url && m.url.endsWith('/f/late.mp4'))")
    messages = page.evaluate("() => window.__messages.map(m => [m.action, m.url, m.label])")
    dload = "https://site.example.com/dload/ABCDEFGHi1p"
    files = "https://site.example.com/f"
    assert messages == [["REGISTER_DOWNLOAD_LINK", url, label] for url, label in [
        (f"{dload}/240/12345678-240p-av1.mp4", "MP4 (240p, AV1, 33.03 MB)"),
        (f"{dload}/240/12345678-240p.mp4", "MP4 (240p, h264, 53.91 MB)"),
        (f"{dload}/2160/12345678-2160p.mp4", "MP4 (2160p, h264, 2766.46 MB)"),
        (f"{files}/attribute.mp4", "Save"),
        (f"{files}/text.webm", "Download"),
        (f"{files}/address.MP4?download=1", "Save"),
        (f"{files}/quality.mp4", "1080p"),
        (f"{files}/size.mp4", "12 MB"),
        (f"{files}/area.mp4", "MP4"),
        (f"{files}/late.mp4", "Download"),
    ]]
    page.close()


# What a Firefox content script sees of a page's URLSearchParams: its iterators are not
# iterable through the Xray wrapper, so for...of over them throws; forEach still works.
XRAY_ITERATORS_JS = """
for (const name of ["values", "keys", "entries"]) {
  URLSearchParams.prototype[name] = function () { return { next: () => ({ done: true }) }; };
}
delete URLSearchParams.prototype[Symbol.iterator];
"""


def test_download_buttons_are_listed_through_firefox_xray_wrappers(browser):
    scripts = [MOCK_RUNTIME_JS, XRAY_ITERATORS_JS, PAGE_HOOKS_JS, UTILS_JS, CONTENT_JS]
    page = open_page(browser, {PAGE_URL: DOWNLOAD_BUTTONS_HTML}, scripts)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.wait_for_function("() => window.__messages.some(m => m.url && m.url.includes('_1080p.mp4'))")
    urls = page.evaluate("() => window.__messages.filter(m => m.action === 'REGISTER_DOWNLOAD_LINK').map(m => m.url)")
    assert urls[:2] == [PREVIEW_LINK, LINK_720]
    assert len(urls) == 4
    assert errors == []
    page.close()
