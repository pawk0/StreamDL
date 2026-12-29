"""
Live probe: does Doodstream care whether Origin matches Referer?

The resolver replaces the captured Referer with Doodstream's own but passes the captured
Origin through, so a link queued from another site reaches Doodstream with an Origin naming
that site. These tests send each Doodstream request with no Origin, a same-site Origin and
a cross-site Origin, one variant per test, so a failure names the request and the variant
that was refused.

test_pass_md5_diagnostics runs first and only reports: how the embed page's pass_md5 path
is shaped and which request for it Doodstream answers. It prints shapes (lengths and
separators), never tokens or video IDs, so its output is safe to share.

Run on your own machine with a working embed or download URL (/e/... or /d/...):

    STREAMDL_LIVE_DOOD_URL=https://<doodstream host>/e/<id> uv run pytest -m live -n 0 -rA \
        tests/server/test_live_doodstream_origin.py
"""

import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message

import pytest
import yt_dlp
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, RequestError

from server.providers.doodstream import (
    find_pass_md5_path,
    is_doodstream_embed_url,
    resolve_doodstream,
)
from server.resolvers import open_url_with_tls_policy
from server.task import DownloadTask
from server.utils import is_valid_http_url
from server.ydl_options import build_ydl_options

pytestmark = pytest.mark.live

URL_ENV = "STREAMDL_LIVE_DOOD_URL"
CROSS_SITE_ORIGIN = "https://www.example.com"
# A current desktop Chrome, so the probe isn't refused for its User-Agent alone.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PROBE_BYTES = 1024
ORIGIN_VARIANTS = ["absent", "same-site", "cross-site"]

# Only the path's first segment: what the resolver used to request, which Doodstream answers 404.
FIRST_SEGMENT_PATTERN = re.compile(r"(/pass_md5/[a-zA-Z0-9_\-]+)")
# The token pattern resolve_doodstream uses (server/providers/doodstream.py, step 5).
RESOLVER_TOKEN_PATTERN = re.compile(r"token=['\"]?([a-zA-Z0-9]+)")
# Every pass_md5 path in the page, whatever quotes or call surround it.
ANY_PASS_PATH = re.compile(r"/pass_md5/[^'\"\s<>()]+")


@pytest.fixture
def embed_url() -> str:
    url = os.environ.get(URL_ENV, "").strip()
    if not url:
        pytest.skip(f"set {URL_ENV} to a Doodstream /e/ or /d/ URL")
    if not is_doodstream_embed_url(url):
        pytest.fail(f"{URL_ENV} is not a Doodstream embed or download URL")
    return url


def _origin(variant: str, embed_url: str) -> str | None:
    """The Origin header value for a variant; None means no Origin header at all."""
    if variant == "same-site":
        parts = urllib.parse.urlsplit(embed_url)
        return f"{parts.scheme}://{parts.netloc}"
    if variant == "cross-site":
        return CROSS_SITE_ORIGIN
    return None


def _captured_headers(origin: str | None) -> dict[str, str]:
    """Headers as the extension would capture them, with the Origin under test."""
    headers = {"User-Agent": USER_AGENT}
    if origin:
        headers["Origin"] = origin
    return headers


def _shape(value: str) -> str:
    """A value with each run of letters and digits replaced by its length, e.g. "<8>-<2>/<10>"."""
    return re.sub(r"[A-Za-z0-9]+", lambda m: f"<{len(m.group())}>", value)


def _path_shape(path: str) -> str:
    return "/pass_md5/" + _shape(path.removeprefix("/pass_md5/"))


def _fetch(url: str, headers: dict[str, str]) -> tuple[int, str, Message, bytes]:
    """Status, final URL, response headers and body; HTTP errors are returned, not raised."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with open_url_with_tls_policy(req, timeout=15) as resp:
            return resp.status, resp.url, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.url, e.headers, e.read()


def _base(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def test_pass_md5_diagnostics(embed_url):
    """Reports how pass_md5 answers each candidate path, host and cookie set, without asserting."""
    page_url = re.sub(r"/d/", "/e/", embed_url)  # as resolve_doodstream does
    status, final_url, headers, body = _fetch(page_url, {"User-Agent": USER_AGENT, "Referer": page_url})
    html = body.decode("utf-8", errors="ignore")
    redirected = _base(final_url) != _base(page_url)
    cookies = [c.split(";", 1)[0].strip() for c in headers.get_all("Set-Cookie") or []]
    lines = [
        f"embed page: HTTP {status}, {len(body)} bytes, "
        + (f"redirected to {urllib.parse.urlsplit(final_url).hostname}" if redirected else "no redirect"),
        f"embed page cookies: {[c.split('=', 1)[0] for c in cookies]}",
        f"page markers: makePlay={'makePlay' in html}, challenge page={'Just a moment' in html or 'cf-chl' in html}",
        f"pass_md5 paths in page: {[_path_shape(p) for p in dict.fromkeys(ANY_PASS_PATH.findall(html))]}",
    ]

    resolver_path = find_pass_md5_path(html)
    first = FIRST_SEGMENT_PATTERN.search(html)
    token = RESOLVER_TOKEN_PATTERN.search(html)
    lines.append(f"resolver takes: {_path_shape(resolver_path) if resolver_path else None}")
    lines.append(f"first segment only: {_path_shape(first.group(1)) if first else None}")
    lines.append(f"token= value: {_shape(token.group(1)) if token else None}")
    if resolver_path and token:
        lines.append(f"resolver's path ends with the token= value: {resolver_path.endswith('/' + token.group(1))}")

    paths = {"resolver": resolver_path, "first-segment": first.group(1) if first else None}
    pages = {"original host": page_url, "redirect host": final_url if redirected else None}
    cookie_modes = {"no cookies": "", "embed cookies": "; ".join(cookies) if cookies else None}
    tried: set[tuple[str, str, str]] = set()
    for path_name, path in paths.items():
        for page_name, page in pages.items():
            for cookie_name, cookie in cookie_modes.items():
                if path is None or page is None or cookie is None or (path, page, cookie) in tried:
                    continue
                tried.add((path, page, cookie))
                req_headers = {"User-Agent": USER_AGENT, "Referer": page}
                if cookie:
                    req_headers["Cookie"] = cookie
                p_status, _, _, p_body = _fetch(_base(page) + path, req_headers)
                answer = p_body.decode("utf-8", errors="ignore").strip()
                outcome = (
                    f"stream base on {urllib.parse.urlsplit(answer).hostname}"
                    if is_valid_http_url(answer) else f"{len(p_body)} bytes, not a URL"
                )
                lines.append(f"pass_md5 [{path_name}, {page_name}, {cookie_name}]: HTTP {p_status}, {outcome}")

    print("\n" + "\n".join(lines))


@pytest.mark.parametrize("variant", ORIGIN_VARIANTS)
def test_resolver_requests_accept_origin(embed_url, variant, caplog):
    """The embed page and pass_md5 requests, made by the resolver, with the given Origin."""
    caplog.set_level(logging.WARNING, logger="video_dl.providers.doodstream")
    resolved = resolve_doodstream(embed_url, _captured_headers(_origin(variant, embed_url)))
    assert resolved is not None, f"Origin {variant}: resolution failed: {caplog.text.strip()}"


@pytest.mark.parametrize("variant", ORIGIN_VARIANTS)
def test_stream_request_accepts_origin(embed_url, variant, tmp_path):
    """The stream request, made through yt-dlp with production headers, with the given Origin."""
    # Resolve with no Origin, so only the stream request differs between variants.
    resolved = resolve_doodstream(embed_url, _captured_headers(None))
    if resolved is None:
        pytest.fail("resolution failed with no Origin; see test_resolver_requests_accept_origin")

    opts = build_ydl_options(
        task=DownloadTask(task_id="live-dood-origin", url=resolved.url),
        download_dir=str(tmp_path),
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        custom_headers=resolved.headers,
    )
    # build_ydl_options derives a same-site Origin from the resolver's Referer; set the variant's.
    headers = {k: v for k, v in opts["http_headers"].items() if k.lower() != "origin" and v}
    origin = _origin(variant, embed_url)
    if origin:
        headers["Origin"] = origin

    ydl_params = {
        "http_headers": headers,
        "nocheckcertificate": opts["nocheckcertificate"],
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(ydl_params) as ydl:
        try:
            probe = Request(resolved.url, headers={"Range": f"bytes=0-{PROBE_BYTES - 1}"})
            resp = ydl.urlopen(probe)  # pyrefly: ignore [bad-argument-type] - yt-dlp's hint omits its own Request, which urlopen accepts
        except HTTPError as e:
            pytest.fail(f"Origin {variant}: stream refused with HTTP {e.status} {e.reason}")
        except RequestError as e:
            pytest.fail(f"Origin {variant}: stream request failed: {e}")
        with resp:
            body = resp.read(PROBE_BYTES)
            status = resp.status
            content_type = resp.headers.get("Content-Type", "")
            final_host = urllib.parse.urlsplit(resp.url).hostname

    summary = (
        f"Origin {variant}: HTTP {status}, Content-Type {content_type!r}, "
        f"{len(body)} bytes, served by {final_host}, starts {body[:12]!r}"
    )
    print(summary)
    assert status in (200, 206), summary
    # MP4 files start with a box whose type ("ftyp") is at offset 4; a refusal page does not.
    looks_like_media = content_type.startswith("video/") or body[4:8] == b"ftyp"
    assert looks_like_media, summary
