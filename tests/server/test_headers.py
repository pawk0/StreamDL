from typing import Any, cast

import pytest
from yt_dlp import YoutubeDL

from server.config import match_provider, save_settings
from server.task import DownloadTask
from server.utils import fetch_site, url_origin
from server.ydl_options import DEFAULT_HTTP_HEADERS, build_ydl_options

# A provider the user adds in Settings; only providers with their own code ship as defaults.
LULUSTREAM_PROVIDER = {
    "id": "lulustream",
    "name": "LuluStream",
    "patterns": ["*cdn-tnmr.org*", "*lulustream.com*", "*luluvdo.com*", "*luluvid.com*", "*lulu.st*"],
    "max_concurrent": 1,
}
LULUSTREAM_SETTINGS = {"providers": [LULUSTREAM_PROVIDER]}


def test_lulustream_is_not_a_default_provider():
    pid, _, _ = match_provider("https://lulustream.com/d/xyz", settings={})
    assert pid == "lulustream.com"


def test_lulustream_provider_matching():
    # URL matching
    url = "https://cdn1018.cdn-tnmr.org/hls2/04/02464/aaa_h/master.m3u8?t=token&s=123"
    pid, pname, limit = match_provider(url, settings=LULUSTREAM_SETTINGS)
    assert pid == "lulustream"
    assert pname == "LuluStream"
    assert limit == 1

    # Alternative Lulu domains
    for alt_url in [
        "https://luluvdo.com/e/abc12345",
        "https://lulustream.com/d/xyz",
        "https://lulu.st/v/444",
        "https://luluvid.com/file",
    ]:
        pid, pname, _ = match_provider(alt_url, settings=LULUSTREAM_SETTINGS)
        assert pid == "lulustream"

    # Referer matching
    pid, pname, _ = match_provider(
        url="https://direct-storage-99.net/hls/master.m3u8",
        referer="https://luluvdo.com/e/123",
        settings=LULUSTREAM_SETTINGS,
    )
    assert pid == "lulustream"


def test_build_ydl_options_default_browser_headers():
    task = DownloadTask(
        task_id="test1",
        url="https://example.com/stream.m3u8",
        title="Test Video"
    )
    opts = build_ydl_options(
        task=task,
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
    )

    headers = opts["http_headers"]
    assert "User-Agent" in headers
    assert "Chrome" in headers["User-Agent"]
    assert headers["Accept"] == "*/*"
    assert headers["Sec-Fetch-Mode"] == "cors"
    assert headers["Sec-Fetch-Dest"] == "empty"
    assert opts["concurrent_fragment_downloads"] == 1


@pytest.mark.parametrize(
    ("custom_headers", "expected_language"),
    [
        pytest.param(None, "", id="no-captured-headers"),
        pytest.param({}, "", id="empty-captured-headers"),
        pytest.param({"Referer": "https://example.com/player"}, "", id="no-language"),
        pytest.param({"Accept-Language": ""}, "", id="explicit-empty"),
        pytest.param({"accept-language": ""}, "", id="lowercase-empty"),
        pytest.param({"Accept-Language": "pl-PL,pl;q=0.9"}, "pl-PL,pl;q=0.9", id="captured"),
        pytest.param({"accept-language": "en-US,en;q=0.9"}, "en-US,en;q=0.9", id="lowercase"),
        pytest.param({"ACCEPT-LANGUAGE": "de-DE"}, "de-DE", id="uppercase"),
        pytest.param({"Accept-Language": "en-GB,en;q=0.9"}, "en-GB,en;q=0.9", id="captured-firefox"),
    ],
)
def test_build_ydl_options_language_header(custom_headers, expected_language, tmp_path):
    task = DownloadTask(task_id="language-header", url="https://example.com/stream.m3u8")
    opts = build_ydl_options(
        task=task,
        download_dir=str(tmp_path),
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        custom_headers=custom_headers,
    )

    headers = opts["http_headers"]
    assert {k: v for k, v in headers.items() if k.lower() == "accept-language"} == {
        "Accept-Language": expected_language,
    }
    # Exercise yt-dlp's real default merge without making a network request.
    with YoutubeDL(cast(Any, opts)) as ydl:
        merged_headers = ydl.params["http_headers"]
        assert merged_headers is not None
        assert merged_headers["Accept-Language"] == expected_language


def test_build_ydl_options_origin_derivation_from_referer():
    task = DownloadTask(
        task_id="test2",
        url="https://storage.example.com/stream.m3u8",
        title="Test Video"
    )
    custom_headers = {
        "Referer": "https://embedplayer.org/video/12345?autoplay=1"
    }
    opts = build_ydl_options(
        task=task,
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        custom_headers=custom_headers
    )

    headers = opts["http_headers"]
    assert headers["Referer"] == "https://embedplayer.org/video/12345?autoplay=1"
    assert headers["Origin"] == "https://embedplayer.org"


@pytest.mark.parametrize(("url", "expected"), [
    ("https://embedplayer.org/video/1?a=1#t", "https://embedplayer.org"),
    ("https://user:pw@a.example.com:8443/x", "https://a.example.com:8443"),
    ("https://user@a.example.com/x", "https://a.example.com"),
    ("HTTPS://A.Example.COM/x", "https://a.example.com"),
    ("https://a.example.com:443/x", "https://a.example.com"),
    ("http://a.example.com:80/x", "http://a.example.com"),
    ("http://a.example.com:443/x", "http://a.example.com:443"),
    ("http://[::1]:8080/x", "http://[::1]:8080"),
    ("https://a.example.com:99999/x", None),
    ("chrome-extension://abcdef/popup.html", None),
    ("file:///C:/video.html", None),
    ("about:blank", None),
    ("not a url", None),
    ("", None),
    (None, None),
], ids=["path-query-fragment", "credentials-and-port", "user-only", "uppercase", "https-default-port",
        "http-default-port", "other-scheme-default-port", "ipv6", "bad-port", "extension", "file",
        "about-blank", "not-a-url", "empty", "none"])
def test_url_origin(url, expected):
    assert url_origin(url) == expected


@pytest.mark.parametrize(("url", "initiator", "expected"), [
    ("https://cdn.example.com/a.m3u8", "https://cdn.example.com/watch", "same-origin"),
    ("https://cdn.example.com:443/a.m3u8", "https://CDN.example.com", "same-origin"),
    ("https://cdn.example.com/a.m3u8", "https://www.example.com/", "same-site"),
    ("https://cdn.example.com:8443/a.m3u8", "https://cdn.example.com", "same-site"),
    ("https://cdn.example.co.uk/a.m3u8", "https://www.other.co.uk", "cross-site"),
    ("https://cdn.example.com/a.m3u8", "http://www.example.com", "cross-site"),
    ("https://cdn.example.net/a.m3u8", "https://www.example.com", "cross-site"),
    ("https://cdn.example.com/a.m3u8", "null", None),
    ("https://cdn.example.com/a.m3u8", None, None),
], ids=["same-origin", "default-port", "subdomains", "other-port", "country-domains", "other-scheme",
        "other-domain", "opaque-origin", "no-page"])
def test_fetch_site(url, initiator, expected):
    assert fetch_site(url, initiator) == expected


def test_build_ydl_options_derived_origin_omits_credentials():
    referer = "https://user:secret@player.example.com/embed/1"
    opts = build_ydl_options(
        task=DownloadTask(task_id="creds", url="https://cdn.example.com/v.m3u8"),
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        custom_headers={"Referer": referer},
    )

    headers = opts["http_headers"]
    assert headers["Referer"] == referer
    assert headers["Origin"] == "https://player.example.com"


def test_build_ydl_options_case_insensitive_and_custom_origin():
    task = DownloadTask(
        task_id="test3",
        url="https://example.com/stream.m3u8",
    )
    custom_headers = {
        "referer": "https://site.org/page",
        "origin": "https://custom-origin.org",
        "user-agent": "MyCustomBrowser/2.0",
        "cookie": "session=xyz123"
    }
    opts = build_ydl_options(
        task=task,
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        custom_headers=custom_headers
    )

    headers = opts["http_headers"]
    assert headers["Referer"] == "https://site.org/page"
    assert headers["Origin"] == "https://custom-origin.org"
    assert headers["User-Agent"] == "MyCustomBrowser/2.0"
    # Cookies travel through the scoped cookie jar, not the deprecated yt-dlp header option.
    assert "Cookie" not in headers


def test_build_ydl_options_keeps_other_headers_and_skips_empty_ones():
    task = DownloadTask("other-headers", "https://example.com/stream.m3u8")
    captured = {"x-token": "abc", "USER-AGENT": "", "Referer": "", "Cookie": "a=1"}

    headers = build_ydl_options(task, "d", lambda d: None, lambda d: None, custom_headers=captured)["http_headers"]

    assert headers == {**DEFAULT_HTTP_HEADERS, "x-token": "abc"}


def test_api_download_headers_propagation(client, manager):
    save_settings(LULUSTREAM_SETTINGS)
    payload = {
        "url": "https://cdn1018.cdn-tnmr.org/hls2/test/master.m3u8",
        "title": "Lulu Video",
        "headers": {
            "Referer": "https://luluvdo.com/e/123",
            "Origin": "https://luluvdo.com",
            "User-Agent": "BrowserAgent/1.0"
        }
    }
    res = client.post("/api/download", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    task_id = data["task"]["id"]

    task = manager.tasks.get(task_id)
    assert task.headers["Referer"] == "https://luluvdo.com/e/123"
    assert task.headers["Origin"] == "https://luluvdo.com"
    assert task.headers["User-Agent"] == "BrowserAgent/1.0"
    assert task.provider_id == "lulustream"
    assert task.provider_name == "LuluStream"


@pytest.mark.parametrize(
    ("captured", "expected"),
    [
        ({"User-Agent": "Browser/1.0"}, "pl-PL,pl;q=0.9"),
        ({"user-agent": "Browser/1.0", "accept-language": "de-DE"}, None),
        ({}, None),
    ],
    ids=["unplayed-stream", "keeps-captured", "not-from-a-browser-capture"],
)
def test_api_download_fills_language_from_browser_request(client, manager, captured, expected):
    """A stream queued before it was played gets the language the extension's own request carries."""
    res = client.post(
        "/api/download",
        json={"url": "https://cdn.example.com/hls/master.m3u8", "title": "Unplayed", "headers": captured},
        headers={"Accept-Language": "pl-PL,pl;q=0.9"},
    )
    assert res.status_code == 200
    task = manager.tasks.get(res.json()["task"]["id"])
    assert task.headers == captured | ({"Accept-Language": expected} if expected else {})


def test_api_download_referer_fallback(client, manager):
    save_settings(LULUSTREAM_SETTINGS)
    payload = {
        "url": "https://cdn1018.cdn-tnmr.org/hls2/test/master.m3u8",
        "title": "Fallback Video",
        "referer": "https://luluvdo.com/e/fallback"
    }
    res = client.post("/api/download", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    task_id = data["task"]["id"]

    task = manager.tasks.get(task_id)
    assert task.headers.get("Referer") == "https://luluvdo.com/e/fallback"
    assert task.provider_id == "lulustream"
