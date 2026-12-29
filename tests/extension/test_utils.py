from pathlib import Path
from typing import Any

import pytest

from server.config import DEFAULT_PROVIDERS, DOODSTREAM_DOMAINS, match_provider
from server.hosts import url_origin
from server.utils import format_bytes
from tests.host_cases import (
    DOMAIN_OR_SUBDOMAIN_CASES,
    HOST_PATTERN_CASES,
    REGISTRABLE_DOMAIN_CASES,
    SITE_LABEL_CASES,
)

EXTENSION_DIR = Path(__file__).resolve().parent.parent.parent / "extension"
UTILS_JS = (EXTENSION_DIR / "utils.js").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def browser_page(browser):
    """A page with mock Chrome storage and utils.js loaded; reports its V8 JS coverage at the end."""
    page = browser.new_page()

    # Start V8 JavaScript coverage via Chrome DevTools Protocol
    cdp = page.context.new_cdp_session(page)
    cdp.send("Profiler.enable")
    cdp.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True})

    # Inject Chrome mock storage environment
    page.evaluate("""
        window.__mockStorage = {};
        window.chrome = {
            runtime: {},
            storage: {
                local: {
                    get: (keys, cb) => {
                        const result = {};
                        for (const k of keys) {
                            if (window.__mockStorage[k] !== undefined) {
                                result[k] = window.__mockStorage[k];
                            }
                        }
                        if (cb) cb(result);
                        return Promise.resolve(result);
                    },
                    set: (obj, cb) => {
                        Object.assign(window.__mockStorage, obj);
                        if (cb) cb();
                        return Promise.resolve();
                    }
                }
            }
        };
    """)

    # Evaluate utils.js
    page.evaluate(UTILS_JS)
    yield page

    # Collect and report V8 coverage
    cov_data = cdp.send("Profiler.takePreciseCoverage")
    cdp.send("Profiler.stopPreciseCoverage")
    cdp.send("Profiler.disable")

    for entry in cov_data.get("result", []):
        funcs = [f for f in entry.get("functions", []) if f.get("functionName")]
        if any(f["functionName"] == "analyzeStreamUrl" for f in funcs):
            total = len(funcs)
            covered = sum(1 for f in funcs if any(r["count"] > 0 for r in f["ranges"]))
            pct = (covered / total) * 100 if total else 0
            print(f"\n[Extension JS Coverage] utils.js functions: {covered}/{total} ({pct:.1f}%)")
            break

    page.close()


@pytest.mark.parametrize(
    ("url", "expected_type", "expected_master", "expected_variant"),
    [
        ("https://cdn.example.com/video/master.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/video/playlist.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/video/index.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/video/main.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/video/manifest.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/video/index-f2-v1-a1.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/1080p.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/720p.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/chunklist.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/rendition.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/tracks-v1a1/mono.m3u8", "HLS (.m3u8)", False, False),
        ("https://cdn.example.com/video/tracks-main.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/360p.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/240p.m3u8", "HLS (.m3u8)", False, True),
        ("https://cdn.example.com/video/hls_master.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/video/video.m3u8?token=abc", "HLS (.m3u8)", False, False),
        ("https://dood.video/d/xyz123", "Doodstream Video", True, False),
        ("https://doodstream.com/e/abc456", "Doodstream Video", True, False),
        ("https://dood.so/pass_md5/xyz", "Doodstream Video", True, False),
        ("https://dood.watch/e/xyz", "Doodstream Video", True, False),
        ("https://node7.cloudatacdn.com/u/abc", "Doodstream Video", True, False),
        ("https://evil.example/files/movie.mp4?next=dood.to", "MP4 Video", True, False),
        ("https://cdn.example.com/doodstream/clip.webm", "WebM Video", True, False),
        ("https://player.org/remote_control.php?file=123", "Direct MP4 Stream", True, False),
        ("https://cdn.example.com/dash/stream.mpd", "DASH (.mpd)", True, False),
        ("https://cdn.example.com/files/movie.mp4", "MP4 Video", True, False),
        ("https://cdn.example.com/files/clip.webm", "WebM Video", True, False),
        # Exclusion markers outside the file name must not drop a stream
        ("https://cdn.tsunami.example/hls/master.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/segment-reel/master.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/seg-archive/master.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/fragments/movie.mp4", "MP4 Video", True, False),
        ("https://cdn.example.com/v.ts/master.m3u8", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/hls/master.m3u8?token=abc.ts9", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/hls/master.m3u8?src=foo.aac", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/hls/master.m3u8?poster=a.jpg", "HLS (.m3u8)", True, False),
        ("https://cdn.example.com/hls/master.m3u8#t=segment-2", "HLS (.m3u8)", True, False),
        ("https://food.example/clip.mp4?ref=goodood.net", "MP4 Video", True, False),
    ],
)
def test_analyze_stream_url_valid_streams(
    browser_page, url: str, expected_type: str, expected_master: bool, expected_variant: bool
):
    res: dict[str, Any] = browser_page.evaluate(
        "(url) => StreamDLUtils.analyzeStreamUrl(url)", url
    )
    assert res is not None, f"Expected valid stream info for {url}"
    assert res["type"] == expected_type
    assert res["isMaster"] is expected_master
    assert res["isVariant"] is expected_variant


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn.example.com/hls/segment-1.ts",
        "https://cdn.example.com/hls/chunk_0.m4s",
        "https://cdn.example.com/audio/track.aac",
        "https://cdn.example.com/hls/seg-5-v1.ts",
        "https://cdn.example.com/hls/fragment.mp4",
        "https://cdn.example.com/thumbnails/preview.jpg",
        "https://cdn.example.com/icons/play.png",
        "https://cdn.example.com/subtitles/en.vtt",
        "https://cdn.example.com/styles/player.css",
        "https://cdn.example.com/scripts/bundle.js",
        "https://cdn.example.com/images/poster.gif",
        "https://cdn.example.com/images/logo.svg",
        "https://cdn.example.com/subtitles/en.srt",
        "https://example.com/watch/page.html",
        # Exclusions still apply with a query string or fragment after the file name
        "https://cdn.example.com/hls/segment-1.ts?token=abc",
        "https://cdn.example.com/hls/chunk_0.m4s#t=1",
        "https://cdn.example.com/thumbnails/preview.jpg?w=320",
        "https://cdn.example.com/hls/SEGMENT-7.mp4",
        "https://cdn.example.com/hls/video_segment-3.mp4",
        "",
        None,
    ],
)
def test_analyze_stream_url_excluded_segments_and_assets(browser_page, url: str | None):
    res = browser_page.evaluate("(url) => StreamDLUtils.analyzeStreamUrl(url)", url)
    assert res is None


@pytest.mark.parametrize(
    ("url", "content_type", "expected_type"),
    [
        ("https://cdn.example.com/stream/abc", "video/MP2T", None),
        ("https://cdn.example.com/stream/abc", "video/mp4", "MP4 Video"),
        ("https://cdn.example.com/stream/abc", "application/vnd.apple.mpegurl", "HLS (.m3u8)"),
        ("https://cdn.example.com/stream/abc", "application/dash+xml", "DASH (.mpd)"),
        ("https://cdn.tsunami.example/stream/abc", "video/x-matroska", "Direct Media Stream"),
    ],
)
def test_analyze_stream_url_content_type(
    browser_page, url: str, content_type: str, expected_type: str | None
):
    res = browser_page.evaluate(
        "([url, ct]) => StreamDLUtils.analyzeStreamUrl(url, '', ct)", [url, content_type]
    )
    assert (res and res["type"]) == expected_type


PROXY = "https://proxy.example/proxy"


@pytest.mark.parametrize(
    ("url", "type_hint", "content_type", "expected_type"),
    [
        # Segments behind a proxy are judged by the upstream URL in the query
        (f"{PROXY}?url=https://cdn.example/hls/segment-1.m4s", "", "video/mp4", None),
        (f"{PROXY}?url=https%3A%2F%2Fcdn.example%2Fhls%2Fseg1.m4s", "", "video/mp4", None),
        (f"{PROXY}.php?id=7&src=https://cdn.example/hls/chunk_3.ts", "media", "", None),
        (f"{PROXY}?url=https://cdn.example/a/seg-4.mp4?sig=x", "", "video/mp4", None),
        # Playlists and media behind a proxy are still offered
        (f"{PROXY}?url=https://cdn.example/hls/master.m3u8", "", "", "HLS (.m3u8)"),
        (f"{PROXY}?url=https://cdn.example/files/movie.mp4", "", "video/mp4", "MP4 Video"),
        (f"{PROXY}?ref=https://site.example/watch&id=1", "media", "", "Direct Media Stream"),
        # A stream file's own name wins over unrelated URLs in its query
        ("https://cdn.example/hls/master.m3u8?poster=https://cdn.example/a.jpg", "", "",
         "HLS (.m3u8)"),
        ("https://cdn.example/files/movie.mp4?sub=https://cdn.example/en.vtt", "", "",
         "MP4 Video"),
    ],
)
def test_analyze_stream_url_proxied_upstream(
    browser_page, url: str, type_hint: str, content_type: str, expected_type: str | None
):
    res = browser_page.evaluate(
        "([url, hint, ct]) => StreamDLUtils.analyzeStreamUrl(url, hint, ct)",
        [url, type_hint, content_type],
    )
    assert (res and res["type"]) == expected_type


def test_get_stream_key_groups_variants(browser_page):
    key1 = browser_page.evaluate(
        "() => StreamDLUtils.getStreamKey('https://cdn.example.com/hls/live/master.m3u8')"
    )
    key2 = browser_page.evaluate(
        "() => StreamDLUtils.getStreamKey('https://cdn.example.com/hls/live/index-f1.m3u8')"
    )
    key3 = browser_page.evaluate(
        "() => StreamDLUtils.getStreamKey('https://cdn.example.com/hls/other/master.m3u8')"
    )
    assert key1 == "https://cdn.example.com/hls/live"
    assert key1 == key2
    assert key1 != key3


def test_extract_headers(browser_page):
    headers_input = [
        {"name": "referer", "value": "https://referer.example.com/watch"},
        {"name": "Origin", "value": "https://referer.example.com"},
        {"name": "USER-AGENT", "value": "Mozilla/5.0 TestBrowser"},
        {"name": "cookie", "value": "session=xyz123"},
        {"name": "accept", "value": "*/*"},
        {"name": "x-custom", "value": "ignore-me"},
    ]
    res = browser_page.evaluate(
        "(headers) => StreamDLUtils.extractHeaders(headers)", headers_input
    )
    assert res == {
        "Referer": "https://referer.example.com/watch",
        "Origin": "https://referer.example.com",
        "User-Agent": "Mozilla/5.0 TestBrowser",
        "Cookie": "session=xyz123",
    }


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Accept-Language", "en-GB,en;q=0.9"),
        ("accept-language", "pl-PL,pl;q=0.9"),
        ("ACCEPT-LANGUAGE", "en-US,en;q=0.9"),
    ],
)
def test_extract_headers_preserves_browser_language(browser_page, name, value):
    result = browser_page.evaluate(
        "headers => StreamDLUtils.extractHeaders(headers)", [{"name": name, "value": value}],
    )
    assert result == {"Accept-Language": value}


REFERER_ORIGINS = [
    ("https://player.example.com:8443/embed/video?id=1", "https://player.example.com:8443"),
    ("http://localhost:3000/test", "http://localhost:3000"),
    ("https://user:secret@player.example.com:8443/embed", "https://player.example.com:8443"),
    ("http://user@player.example.com:80/embed", "http://player.example.com"),
    ("https://cdn.example.com:443/v", "https://cdn.example.com"),
    ("HTTPS://Player.EXAMPLE.com/Embed", "https://player.example.com"),
    ("http://[::1]:8080/embed", "http://[::1]:8080"),
    ("https://[2001:db8::1]/embed", "https://[2001:db8::1]"),
    ("file:///C:/videos/page.html", ""),
    ("about:blank", ""),
    ("data:text/html,<video></video>", ""),
    ("chrome-extension://abcdefghijklmnop/popup.html", ""),
    ("null", ""),
    ("not-a-valid-url", ""),
    ("https://player.example.com:99999/", ""),
    ("", ""),
    (None, ""),
]


@pytest.mark.parametrize(("referer", "expected_origin"), REFERER_ORIGINS)
def test_derive_origin_from_referer(browser_page, referer: str | None, expected_origin: str):
    res = browser_page.evaluate(
        "(ref) => StreamDLUtils.deriveOriginFromReferer(ref)", referer
    )
    assert res == expected_origin


@pytest.mark.parametrize("referer", [referer for referer, _ in REFERER_ORIGINS])
def test_derive_origin_matches_server_url_origin(browser_page, referer: str | None):
    res = browser_page.evaluate(
        "(ref) => StreamDLUtils.deriveOriginFromReferer(ref)", referer
    )
    assert res == (url_origin(referer) or "")


@pytest.mark.parametrize(
    ("captured", "referer", "expected"),
    [
        ({}, "https://p.example.com/embed?id=1",
         {"Referer": "https://p.example.com/", "Origin": "https://p.example.com", "User-Agent": "UA"}),
        ({"referer": "https://a.example.com/x"}, "https://b.example.com/y",
         {"referer": "https://a.example.com/x", "Origin": "https://a.example.com", "User-Agent": "UA"}),
        ({"Origin": "https://o.example.com", "user-agent": "Captured"}, "https://p.example.com/",
         {"Origin": "https://o.example.com", "user-agent": "Captured", "Referer": "https://p.example.com/"}),
        ({}, "", {"User-Agent": "UA"}),
        (None, "not a url", {"User-Agent": "UA"}),
        ({}, "file:///home/user/page.html", {"User-Agent": "UA"}),
        ({}, "about:blank", {"User-Agent": "UA"}),
        ({}, "chrome://newtab/", {"User-Agent": "UA"}),
        ({"Referer": "about:blank"}, "", {"Referer": "about:blank", "User-Agent": "UA"}),
        ({"referer": "null"}, "https://p.example.com/", {"referer": "null", "User-Agent": "UA"}),
        ({}, "https://user:pw@P.Example.com:443/embed",
         {"Referer": "https://p.example.com/", "Origin": "https://p.example.com", "User-Agent": "UA"}),
        ({}, "https://user:pw@cdn.example.net/embed?id=1#t=5",
         {"Referer": "https://cdn.example.net/embed?id=1", "Origin": "https://cdn.example.net", "User-Agent": "UA"}),
    ],
    ids=["fills-all", "keeps-captured-referer", "keeps-captured-origin-and-ua", "no-referer", "bad-referer",
         "file-referer", "about-blank-tab", "chrome-tab", "captured-about-blank-referer", "captured-null-referer",
         "credentials-and-default-port", "same-origin-keeps-path"],
)
def test_fill_request_headers(browser_page, captured, referer, expected):
    result = browser_page.evaluate(
        "([captured, referer]) => StreamDLUtils.fillRequestHeaders("
        "captured, {url: 'https://cdn.example.net/hls/master.m3u8?t=1', referer, userAgent: 'UA'})",
        [captured, referer],
    )
    assert result == expected


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        # Players fetch in ranges: the total after "/" is the file's length.
        (206, {"Content-Range": "bytes 0-1048575/734003200", "Content-Length": "1048576"}, 734003200),
        (206, {"content-range": "bytes 1048576-2097151/734003200"}, 734003200),
        (206, {"Content-Range": "bytes 0-1048575/*"}, None),
        (416, {"Content-Range": "bytes */734003200"}, 734003200),
        (200, {"Content-Length": "734003200", "Content-Type": "video/mp4"}, 734003200),
        (200, {"Content-Length": "734003200", "Content-Encoding": "identity"}, 734003200),
        # A compressed body or a partial response does not give the file's length.
        (200, {"Content-Length": "1000", "Content-Encoding": "gzip"}, None),
        (206, {"Content-Length": "1048576"}, None),
        # A manifest's length is the playlist's, not the video's.
        (200, {"Content-Length": "2048", "Content-Type": "application/vnd.apple.mpegurl"}, None),
        (206, {"Content-Range": "bytes 0-99/2048", "Content-Type": "application/dash+xml"}, None),
        (200, {"Content-Length": "0"}, None),
        (200, {"Content-Length": "-5"}, None),
        (200, {"Content-Length": "12abc"}, None),
        (200, {"Content-Length": "99999999999999999999"}, None),
        (200, {}, None),
    ],
    ids=["range", "range-lowercase", "range-unknown-total", "unsatisfiable-range", "full-body", "identity",
         "gzip", "partial-without-range", "hls-manifest", "dash-manifest", "zero", "negative", "garbage",
         "unsafe-integer", "no-headers"],
)
def test_media_size_from_headers(browser_page, status, headers, expected):
    response_headers = [{"name": name, "value": value} for name, value in headers.items()]
    result = browser_page.evaluate(
        "([status, headers]) => StreamDLUtils.mediaSizeFromHeaders(status, headers)", [status, response_headers],
    )
    assert result == expected


LULUSTREAM_PROVIDER = {"id": "lulustream", "name": "LuluStream", "patterns": ["*cdn-tnmr.org*", "*lulustream.com*"]}


@pytest.mark.parametrize(
    ("url", "extra_providers", "expected"),
    [
        ("https://doodstream.com/d/12345", [], "Doodstream"),
        ("https://cdn-tnmr.org/video/index.m3u8", [LULUSTREAM_PROVIDER], "LuluStream"),
        (
            "https://cdn.media.server.org/remote_control.php?token=abc",
            [{"id": "custom", "name": "Custom Provider", "patterns": ["*media.server.org*"]}],
            "Custom Provider",
        ),
        ("https://cdn.sub.unknownsite.org/stream.m3u8", [], "unknownsite.org"),
    ],
    ids=["default-provider", "added-provider", "custom-pattern", "site-fallback"],
)
def test_detect_provider_labels(browser_page, url: str, extra_providers: list[dict[str, Any]], expected: str):
    """detectProvider labels a URL with the matching provider's name, or its site when none match."""
    providers = [*[dict(p) for p in DEFAULT_PROVIDERS], *extra_providers]
    result = browser_page.evaluate(
        """([url, providers]) => StreamDLUtils.detectProvider(url, '', providers)""",
        [url, providers],
    )
    assert result == expected


PARITY_PROVIDERS = [
    *[dict(p) for p in DEFAULT_PROVIDERS],
    {"id": "wild", "name": "Wild", "patterns": ["*example*"]},
    {"id": "path", "name": "Path", "patterns": ["*remote_control.php*"]},
]


@pytest.mark.parametrize(
    ("url", "referer"),
    [
        ("https://dood.to/e/abc", ""),
        ("https://cdn.dood.re/e/abc", ""),
        ("https://dood.watch/e/abc", ""),
        ("https://node7.cloudatacdn.com/u/abc", ""),
        ("https://DOOD.TO./e/abc", ""),
        ("https://evil.example.net/?next=dood.to", ""),
        ("https://dood.to.attacker.net/e/abc", ""),
        ("https://evildood.to/e/abc", ""),
        ("https://cdn.example/video.m3u8", "https://dood.so/e/abc"),
        ("https://lulu.st/v/abc", ""),
        ("https://cdn.example.co.uk/a.m3u8", ""),
        ("https://www.examplehost.com/a.m3u8", ""),
        ("https://example.attacker.net/a.m3u8", ""),
        ("https://media.server.org/remote_control.php?file=1", ""),
        ("http://127.0.0.1:8000/video.mp4", ""),
        ("https://unknownsite.org/stream.m3u8", ""),
    ],
)
def test_detect_provider_matches_server(browser_page, url: str, referer: str):
    """The popup labels a stream with the provider the server will assign it."""
    pid, name, _ = match_provider(url, referer, settings={"providers": PARITY_PROVIDERS})
    expected = name if any(p["id"] == pid for p in PARITY_PROVIDERS) else None
    res = browser_page.evaluate(
        """([url, referer, providers]) => StreamDLUtils.detectProvider(url, referer, providers)""",
        [url, referer, PARITY_PROVIDERS],
    )
    if expected is not None:
        assert res == expected
    else:
        assert res not in {p["name"] for p in PARITY_PROVIDERS}


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn.sub.unknownsite.org/stream.m3u8",
        "https://media.bbc.co.uk/a.m3u8",
        "https://CDN.Example.COM./v.mp4",
        "http://127.0.0.1:8000/video.mp4",
        "http://[::1]:8000/video.mp4",
        "http://localhost:7000/video.mp4",
    ],
)
def test_detect_provider_fallback_matches_server(browser_page, url: str):
    """Hosts no provider matches get the same site grouping in the popup as on the server."""
    _, name, _ = match_provider(url, settings={"providers": []})
    res = browser_page.evaluate(
        """([url]) => StreamDLUtils.detectProvider(url, '', [])""",
        [url],
    )
    assert res == name


@pytest.mark.parametrize(("hostname", "domain", "expected"), DOMAIN_OR_SUBDOMAIN_CASES)
def test_is_domain_or_subdomain_matches_server(browser_page, hostname, domain, expected):
    res = browser_page.evaluate("([h, d]) => StreamDLUtils.isDomainOrSubdomain(h, d)", [hostname, domain])
    assert res is expected


@pytest.mark.parametrize(("hostname", "expected"), SITE_LABEL_CASES)
def test_site_label_matches_server(browser_page, hostname, expected):
    assert browser_page.evaluate("(h) => StreamDLUtils.siteLabel(h)", hostname) == expected


@pytest.mark.parametrize(("hostname", "expected"), REGISTRABLE_DOMAIN_CASES)
def test_registrable_domain_matches_server(browser_page, hostname, expected):
    assert browser_page.evaluate("(h) => StreamDLUtils.registrableDomain(h)", hostname) == expected


@pytest.mark.parametrize(("hostname", "pattern", "expected"), HOST_PATTERN_CASES)
def test_host_matches_pattern_matches_server(browser_page, hostname, pattern, expected):
    res = browser_page.evaluate("([h, p]) => StreamDLUtils.hostMatchesPattern(h, p)", [hostname, pattern])
    assert res is expected


@pytest.mark.parametrize(
    ("pattern", "url", "expected"),
    [
        ("*dood.to*", "https://dood.to/e/abc", True),
        ("*dood.to*", "https://evil.example/?next=dood.to", False),
        ("*dood.to*", "https://evil.example/dood.to/e/abc", False),
        ("*dood.to*", "https://DOOD.TO./e/abc", True),
        ("*::1*", "http://[::1]:8000/video.mp4", True),
        ("*dood.to*", "not a url", False),
        ("*dood.to*", None, False),
        (None, "https://dood.to/", False),
    ],
)
def test_match_pattern_uses_host_only(browser_page, pattern: str, url: str, expected: bool):
    res = browser_page.evaluate(
        "([pattern, url]) => StreamDLUtils.matchPattern(pattern, url)", [pattern, url]
    )
    assert res is expected


def test_doodstream_domains_match_server(browser_page):
    assert browser_page.evaluate("() => StreamDLUtils.DOODSTREAM_DOMAINS") == list(DOODSTREAM_DOMAINS)
    filters = browser_page.evaluate("() => StreamDLUtils.doodstreamRequestFilters()")
    assert filters == [f"*://*.{d}/*" for d in DOODSTREAM_DOMAINS]
    background = (EXTENSION_DIR / "background.js").read_text(encoding="utf-8")
    assert "...doodstreamRequestFilters()" in background
    assert "dood." not in background.lower().replace("doodstreamrequestfilters", "")


@pytest.mark.parametrize(
    ("raw_title", "page_url", "expected_clean"),
    [
        # The page's own site name or address, however it is written
        ("Awesome Movie - SiteName", "https://www.sitename.com/watch", "Awesome Movie"),
        ("Documentary Part 1 | VideoHost", "https://videohost.co.uk/v/1", "Documentary Part 1"),
        ("Documentary Part 1|VideoHost", "https://videohost.com/v/1", "Documentary Part 1"),
        ("Movie Night \u2013 Site Name", "https://site-name.com/", "Movie Night"),
        ("Movie Night \u2014 Sit\u00e9name", "https://sitename.com/", "Movie Night"),
        ("Trailer - Example.com", "https://m.example.com/", "Trailer"),
        ("Trailer - www.example.com", None, "Trailer"),
        ("Artist - Song Name - SiteName", "https://sitename.com/", "Artist - Song Name"),
        ("Catch-22 | SiteName", "https://sitename.com/", "Catch-22"),
        # Hyphens inside words and numbers are not separators
        ("Spider-Man", "https://sitename.com/", "Spider-Man"),
        ("Movie (Blu-ray)", "https://sitename.com/", "Movie (Blu-ray)"),
        ("News 2024-05-12", "https://sitename.com/", "News 2024-05-12"),
        ("Visit-SiteName", "https://sitename.com/", "Visit-SiteName"),
        # Endings that belong to the title
        ("Show - S01E02", "https://sitename.com/", "Show - S01E02"),
        ("Artist - Song Name", "https://sitename.com/", "Artist - Song Name"),
        ("Talk | Node.js", "https://sitename.com/", "Talk | Node.js"),
        ("Part One - A Rather Long Subtitle Kept Intact", "https://sitename.com/",
         "Part One - A Rather Long Subtitle Kept Intact"),
        ("Movie - \u2605", "https://192.168.0.1/", "Movie - \u2605"),
        ("Movie - SiteName", None, "Movie - SiteName"),
        ("Movie - SiteName", "not a url", "Movie - SiteName"),
        # Nothing to remove
        ("Just A Normal Title", "https://sitename.com/", "Just A Normal Title"),
        ("SiteName", "https://sitename.com/", "SiteName"),
        ("- SiteName", "https://sitename.com/", "- SiteName"),
        ("  Padded Title  ", "https://sitename.com/", "Padded Title"),
        ("", "https://sitename.com/", ""),
        (None, None, ""),
    ],
)
def test_clean_video_title(browser_page, raw_title: str | None, page_url: str | None, expected_clean: str):
    res = browser_page.evaluate(
        "([title, url]) => StreamDLUtils.cleanVideoTitle(title, url)", [raw_title, page_url]
    )
    assert res == expected_clean


def test_extract_filename(browser_page):
    res1 = browser_page.evaluate(
        "() => StreamDLUtils.extractFilename('https://example.com/path/to/stream.m3u8?token=xyz')"
    )
    assert res1 == "stream.m3u8"

    res2 = browser_page.evaluate(
        "() => StreamDLUtils.extractFilename('https://example.com/')"
    )
    assert res2 == "stream"


def test_server_url_storage_configuration(browser_page):
    # Default without storage config
    browser_page.evaluate("() => { window.__mockStorage = {}; }")
    default_url = browser_page.evaluate("() => StreamDLUtils.getServerUrl()")
    assert default_url == "http://localhost:7921"

    # Custom port
    browser_page.evaluate("() => { window.__mockStorage = { serverPort: 17921 }; }")
    port_url = browser_page.evaluate("() => StreamDLUtils.getServerUrl()")
    assert port_url == "http://localhost:17921"

    # A full URL outranks the port and loses its trailing slash
    browser_page.evaluate("() => { window.__mockStorage.serverUrl = 'http://127.0.0.1:8888/'; }")
    custom_url = browser_page.evaluate("() => StreamDLUtils.getServerUrl()")
    assert custom_url == "http://127.0.0.1:8888"


def test_format_stream_label(browser_page):
    providers_list = [*[dict(p) for p in DEFAULT_PROVIDERS], LULUSTREAM_PROVIDER]

    master_stream = {
        "url": "https://cdn-tnmr.org/video/master.m3u8",
        "type": "HLS (.m3u8)",
        "isMaster": True,
        "referer": "https://lulustream.com/e/123",
    }
    label1 = browser_page.evaluate(
        "([s, p]) => StreamDLUtils.formatStreamLabel(s, p)",
        [master_stream, providers_list],
    )
    assert "[Master]" in label1
    assert "master.m3u8" in label1
    assert "LuluStream" in label1

    variant_stream = {
        "url": "https://example.com/hls/1080p.m3u8",
        "type": "HLS (.m3u8)",
        "isMaster": False,
        "referer": "",
    }
    label2 = browser_page.evaluate(
        "([s, p]) => StreamDLUtils.formatStreamLabel(s, p)",
        [variant_stream, providers_list],
    )
    assert "[Master]" not in label2
    assert "1080p.m3u8" in label2
    assert "example.com" in label2


@pytest.mark.parametrize(
    ("stream", "master_playlist", "single_file"),
    [
        ({"type": "HLS (.m3u8)", "isMaster": True}, True, False),
        ({"type": "HLS (.m3u8)", "isMaster": False}, False, False),
        ({"type": "DASH (.mpd)", "isMaster": True}, True, False),
        ({"type": "HLS (.m3u8)", "isMaster": True, "qualityGroup": "https://a.example/1.m3u8"}, False, False),
        ({"type": "MP4 Video", "isMaster": True}, False, True),
        ({"type": "WebM Video", "isMaster": True}, False, True),
        ({"type": "Direct MP4 Stream", "isMaster": True}, False, True),
        ({"type": "Doodstream Video", "isMaster": True}, False, True),
        ({"type": "Direct Media Stream", "isMaster": True}, False, False),
        ({"type": "Direct Media Stream", "isMaster": True, "size": 1024}, False, True),
        ({"type": "Embedded Player", "isEmbed": True}, False, False),
        ({"type": "Download Link", "isDownloadLink": True, "url": "https://a.example/clip.mp4/?download=true"}, False, True),
        ({"type": "Download Link", "isDownloadLink": True, "url": "https://a.example/master.m3u8"}, False, False),
    ],
    ids=[
        "hls-master", "hls-variant", "dash", "hls-quality-choice", "mp4", "webm", "direct-mp4", "doodstream",
        "unknown-media", "media-with-file-size", "embed", "download-link-file", "download-link-playlist",
    ],
)
def test_stream_kind(browser_page, stream, master_playlist, single_file):
    kind = browser_page.evaluate("s => [StreamDLUtils.isMasterPlaylist(s), StreamDLUtils.isSingleFile(s)]", stream)
    assert kind == [master_playlist, single_file]


@pytest.mark.parametrize(
    "size", [1, 1023, 1024, 1536, 734003200, 1024 ** 3 - 1, 5 * 1024 ** 4, 3 * 1024 ** 5, 2048.5],
)
def test_format_bytes_matches_server(browser_page, size):
    assert browser_page.evaluate("s => StreamDLUtils.formatBytes(s)", size) == format_bytes(size)


@pytest.mark.parametrize("size", [None, 0, -1, "734003200", True])
def test_format_bytes_rejects_non_sizes(browser_page, size):
    assert browser_page.evaluate("s => StreamDLUtils.formatBytes(s)", size) is None


@pytest.mark.parametrize(
    ("size", "suffix"),
    [(734003200, " · 700.0 MB"), (None, ""), (0, ""), ("big", "")],
    ids=["measured", "missing", "zero", "not-a-number"],
)
def test_format_stream_label_shows_captured_size(browser_page, size, suffix):
    stream = {
        "url": "https://cdn.example.com/v/clip.mp4", "type": "MP4 Video", "isMaster": True, "referer": "", "size": size,
    }
    label = browser_page.evaluate("s => StreamDLUtils.formatStreamLabel(s, [])", stream)
    assert label == f"clip.mp4 (example.com){suffix}"


@pytest.mark.parametrize(
    ("src", "attrs", "expected"),
    [
        ("https://voe.sx/e/abc123", {"allowFullscreen": True, "width": 560, "height": 315}, True),
        ("https://player.example.net/embed/xyz", {}, True),
        ("https://player.example.net/v/xyz", {}, True),
        ("https://player.example.net/watch-xyz", {}, True),
        ("https://host.example.net/abc", {"allow": "autoplay; fullscreen"}, True),
        ("https://host.example.net/abc", {"allowFullscreen": True}, True),
        ("https://host.example.net/abc", {}, False),
        ("https://host.example.net/evening/abc", {}, False),
        ("https://ads.example.net/embed/banner", {"allowFullscreen": True, "width": 300, "height": 50}, False),
        ("https://ads.example.net/embed/pixel", {"width": 1, "height": 1}, False),
        ("https://site.example.com/embed/page", {"pageUrl": "https://site.example.com/embed/page#top"}, False),
        ("about:blank", {"allowFullscreen": True}, False),
        ("javascript:alert(1)", {"allowFullscreen": True}, False),
        ("", {"allowFullscreen": True}, False),
    ],
    ids=[
        "voe-example", "embed-path", "v-path", "watch-path", "allow-fullscreen", "allowfullscreen-attr",
        "plain-frame", "path-word-is-not-segment", "banner-size", "tracking-pixel", "page-itself",
        "about-blank", "javascript", "empty",
    ],
)
def test_is_likely_player_embed(browser_page, src, attrs, expected):
    result = browser_page.evaluate("([src, attrs]) => StreamDLUtils.isLikelyPlayerEmbed(src, attrs)", [src, attrs])
    assert result is expected


def test_order_streams_for_display_puts_embeds_last(browser_page):
    streams = [
        {"url": "https://voe.sx/e/a", "isEmbed": True},
        {"url": "https://cdn.example.com/v/master.m3u8", "isMaster": True},
        {"url": "https://cdn.example.com/v/720p.m3u8"},
    ]
    ordered = browser_page.evaluate("s => StreamDLUtils.orderStreamsForDisplay(s).map(x => x.url)", streams)
    assert ordered == [streams[1]["url"], streams[2]["url"], streams[0]["url"]]
    assert browser_page.evaluate("() => StreamDLUtils.orderStreamsForDisplay(undefined)") == []


def test_format_stream_label_marks_embeds(browser_page):
    stream = {"url": "https://voe.sx/e/abc123", "isEmbed": True, "isMaster": False, "referer": ""}
    assert browser_page.evaluate("s => StreamDLUtils.formatStreamLabel(s, [])", stream) == "[Embed] abc123 (voe.sx)"


@pytest.mark.parametrize(
    ("embed", "referer", "expected"),
    [
        ("https://voe.sx/e/abc123", "https://voe.sx/e/abc123", True),
        ("https://voe.sx/e/abc123", "https://voe.sx/e/abc123#t=1", True),
        ("https://voe.sx/e/abc123", "https://mirror.example.net/e/abc123", True),
        ("https://voe.sx/e/abc123", "https://voe.sx/e/def456", False),
        ("https://voe.sx/e/abc123?x=1", "https://voe.sx/e/abc123?x=2", False),
        ("https://player.example.net/abc", "https://player.example.net/abc", True),
        ("https://player.example.net/abc", "https://other.example.net/abc", False),
        ("https://voe.sx/e/abc123", "", False),
        ("https://voe.sx/e/abc123", "about:blank", False),
    ],
    ids=["same", "hash-ignored", "mirror-host", "other-id", "other-query", "short-path-same-host",
         "short-path-other-host", "no-referer", "opaque-referer"],
)
def test_is_stream_from_embed(browser_page, embed, referer, expected):
    assert browser_page.evaluate("([e, r]) => StreamDLUtils.isStreamFromEmbed(e, r)", [embed, referer]) is expected


# --- A site's own download buttons (data-href) ---

KVS_LINK = (
    "https://www.example.com/get_file/3/6fd27f54bbe80d25959dff623ec43a14/56000/56297/56297_720p.mp4/"
    "?v-acctoken=wIKGA2&download=true&download_filename=sample-clip_720p.mp4"
)


@pytest.mark.parametrize(
    ("value", "base", "expected"),
    [
        (KVS_LINK, "", KVS_LINK),
        ("/media/clip.webm", "https://site.example.com/watch/1", "https://site.example.com/media/clip.webm"),
        (" https://cdn.example.com/hls/master.m3u8?t=1 ", "", "https://cdn.example.com/hls/master.m3u8?t=1"),
        ("https://cdn.example.com/dash/manifest.mpd", "", "https://cdn.example.com/dash/manifest.mpd"),
        ("https://site.example.com/videos/clip-mp4/", "", ""),
        ("https://site.example.com/watch?file=clip.mp4", "", ""),
        ("https://site.example.com/members/login/", "", ""),
        ("https://cdn.example.com/hls/seg-1.ts", "", ""),
        ("https://cdn.example.com/poster.jpg", "", ""),
        ("javascript:location='/clip.mp4'", "", ""),
        ("/clip.mp4", "", ""),
        ("", "https://site.example.com/", ""),
        (None, "https://site.example.com/", ""),
    ],
    ids=[
        "trailing-slash-file", "relative", "trimmed-hls", "dash", "name-not-file", "file-in-query",
        "page-link", "segment", "image", "javascript", "relative-without-base", "empty", "missing",
    ],
)
def test_download_link_url_accepts_stream_files_only(browser_page, value, base, expected):
    assert browser_page.evaluate("([v, b]) => StreamDLUtils.downloadLinkUrl(v, b || undefined)", [value, base]) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MP4  720p, 73.54 Mb", "MP4 720p, 73.54 Mb"),
        ("\n   MP4 Preview,\t70.54 Kb  \n", "MP4 Preview, 70.54 Kb"),
        ("x" * 150, "x" * 100),
        ("", ""),
        (None, ""),
    ],
    ids=["collapsed-spaces", "trimmed", "capped", "empty", "missing"],
)
def test_clean_link_label(browser_page, text, expected):
    assert browser_page.evaluate("t => StreamDLUtils.cleanLinkLabel(t)", text) == expected


@pytest.mark.parametrize(
    ("label", "url", "expected"),
    [
        ("MP4  1080p, 117.00 Mb", "https://e.com/get_file/a/56297_1080p.mp4/", 1080),
        ("MP4  480p, 46.02 Mb", "https://e.com/get_file/a/56297.mp4/", 480),
        ("", "https://e.com/get_file/a/56297_720p.mp4/", 720),
        ("Download", "https://e.com/v/2160p.mp4", 2160),
        ("MP4 Preview, 70.54 Kb", "https://e.com/get_file/a/56297_preview.mp4/", -1),
        ("", "https://e.com/v/clip_preview.mp4", -1),
        ("Download MP4", "https://e.com/v/clip.mp4", 0),
        ("Episode 1080", "https://e.com/v/mp4p.mp4", 0),
        ("1080p60", "https://e.com/v/clip.mp4", 1080),
        ("4K", "https://e.com/v/clip.mp4", 2160),
    ],
    ids=["label-1080", "label-480", "filename-720", "filename-2160", "preview-label", "preview-filename",
         "unknown", "no-height", "frame-rate", "4k"],
)
def test_download_link_height(browser_page, label, url, expected):
    stream = {"url": url, "label": label, "isDownloadLink": True}
    assert browser_page.evaluate("s => StreamDLUtils.downloadLinkHeight(s)", stream) == expected


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (["720p", None, None, "1080"], "720p"),
        ([None, " ", None, "1080"], "1080p"),
        (["  Full \n HD "], "Full HD"),
        ([None, ""], ""),
    ],
    ids=["first-set", "bare-height", "one-line", "none"],
)
def test_quality_label(browser_page, values, expected):
    assert browser_page.evaluate("v => StreamDLUtils.qualityLabel(v)", values) == expected


def test_qualities_of_one_video_are_ordered_together(browser_page):
    def quality(group, label):
        return {"url": f"https://e.com/{group}/{label}.mp4", "label": label, "qualityGroup": group}

    streams = [
        {"url": "https://e.com/hls/master.m3u8"}, quality("a", "480p"), quality("b", "720p"),
        quality("a", "1080p"), {"url": "https://e.com/x/clip.mp4"}, quality("b", "1440p"),
    ]
    ordered = browser_page.evaluate("s => StreamDLUtils.orderStreamsForDisplay(s).map(x => x.url)", streams)
    assert [url.removeprefix("https://e.com/") for url in ordered] == [
        "hls/master.m3u8", "a/1080p.mp4", "a/480p.mp4", "b/1440p.mp4", "b/720p.mp4", "x/clip.mp4",
    ]


@pytest.mark.parametrize(
    ("cookies", "expected"),
    [
        (
            [{"name": "PHPSESSID", "value": "s1", "path": "/"}, {"name": "member_id", "value": "m", "path": "/"}],
            "PHPSESSID=s1; member_id=m",
        ),
        (
            [{"name": "a", "value": "1", "path": "/"}, {"name": "b", "value": "2", "path": "/get_file/"}],
            "b=2; a=1",
        ),
        ([{"name": "", "value": "bare", "path": "/"}, {"name": "x", "value": "", "path": "/"}], "bare; x="),
        ([{"name": "", "value": ""}, None, {"name": 1, "value": "v"}], ""),
        ([], ""),
        (None, ""),
    ],
    ids=["browser-order", "longer-path-first", "nameless-and-empty-value", "invalid-skipped", "none", "missing"],
)
def test_format_cookie_header(browser_page, cookies, expected):
    assert browser_page.evaluate("c => StreamDLUtils.formatCookieHeader(c)", cookies) == expected


def test_download_links_lead_display_order_by_quality(browser_page):
    def link(name, label):
        return {"url": f"https://e.com/get_file/{name}/", "label": label, "isDownloadLink": True}

    streams = [
        {"url": "https://voe.sx/e/abc123", "isEmbed": True},
        {"url": "https://cdn.example.com/hls/master.m3u8", "isMaster": True},
        link("56297_preview.mp4", "MP4 Preview, 70.54 Kb"),
        link("56297_720p.mp4", "MP4 720p, 73.54 Mb"),
        link("56297_1080p.mp4", "MP4 1080p, 117.00 Mb"),
        link("56297.mp4", "MP4 480p, 46.02 Mb"),
        link("other.mp4", "Download"),
    ]
    ordered = browser_page.evaluate("s => StreamDLUtils.orderStreamsForDisplay(s).map(x => x.url)", streams)
    assert ordered == [
        "https://e.com/get_file/56297_1080p.mp4/",
        "https://e.com/get_file/56297_720p.mp4/",
        "https://e.com/get_file/56297.mp4/",
        "https://e.com/get_file/other.mp4/",
        "https://e.com/get_file/56297_preview.mp4/",
        "https://cdn.example.com/hls/master.m3u8",
        "https://voe.sx/e/abc123",
    ]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("MP4 720p, 73.54 Mb", "[Download] MP4 720p, 73.54 Mb (example.com)"),
        ("", "[Download] 56297_720p.mp4 (example.com)"),
        ("Download MP4 (2160p, AV1, 615.71 MB)", "[Download] MP4 (2160p, AV1, 615.71 MB) (example.com)"),
        ("DOWNLOAD: 720p", "[Download] 720p (example.com)"),
        ("Download", "[Download] 56297_720p.mp4 (example.com)"),
        ("Downloadable 720p", "[Download] Downloadable 720p (example.com)"),
    ],
    ids=["button-text", "no-text", "repeated-word", "repeated-with-colon", "only-the-word", "longer-word"],
)
def test_format_stream_label_names_download_links(browser_page, label, expected):
    stream = {"url": KVS_LINK, "isDownloadLink": True, "isMaster": False, "label": label, "referer": ""}
    assert browser_page.evaluate("s => StreamDLUtils.formatStreamLabel(s, [])", stream) == expected
    # The preview shows the same name.
    name = browser_page.evaluate("s => StreamDLUtils.streamDisplayName(s)", stream)
    assert expected.startswith(f"[Download] {name} (")


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ({"url": "https://cdn.example.com/v/clip.mp4?token=a"}, "clip.mp4"),
        ({"url": "https://cdn.example.com/v/clip.mp4", "label": "720p", "qualityGroup": "g"}, "720p · clip.mp4"),
        # A page name alone does not say where the player is from.
        ({"url": "https://voe.sx/e/abc123", "isEmbed": True}, "voe.sx/abc123"),
        ({"url": "https://dood.to/e/abc123"}, "dood.to/abc123"),
        ({"url": "https://node7.cloudatacdn.com/u/abc?token=a"}, "node7.cloudatacdn.com/abc"),
    ],
    ids=["file", "quality", "embed", "doodstream-embed", "doodstream-cdn"],
)
def test_stream_display_name(browser_page, stream, expected):
    assert browser_page.evaluate("s => StreamDLUtils.streamDisplayName(s)", stream) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MP4  720p, 64.18 Mb", round(64.18 * 1024**2)),
        ("MP4 Preview, 87.05 Kb", round(87.05 * 1024)),
        ("MP4 1080p, 1,234.5 MB", round(1234.5 * 1024**2)),
        ("1,5 GB", round(1.5 * 1024**3)),
        ("2.1 GiB", round(2.1 * 1024**3)),
        ("Size: 812 B", 812),
        ("0.5 TB", round(0.5 * 1024**4)),
        ("Download (10 MB) or stream (20 MB)", 20 * 1024**2),
        ("MP4 720p, 64.18 Mb (H.264)", round(64.18 * 1024**2)),
        ("MP4 1080p", None),
        ("HD 1080p 60fps", None),
        ("4 Kbps stream", None),
        ("0 MB", None),
        ("", None),
        (None, None),
    ],
    ids=["mb", "kb", "thousands-separator", "decimal-comma", "gib", "bytes", "tb", "last-size-counts",
         "trailing-text", "no-size", "no-unit", "bitrate", "zero", "empty", "missing"],
)
def test_label_size_bytes(browser_page, text, expected):
    assert browser_page.evaluate("t => StreamDLUtils.labelSizeBytes(t)", text) == expected
