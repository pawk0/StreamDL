"""
Live probe: does Doodstream care whether Origin matches Referer?

The resolver replaces the captured Referer with Doodstream's own but passes the captured
Origin through, so a link queued from another site reaches Doodstream with an Origin naming
that site. These tests send each Doodstream request with no Origin, a same-site Origin and
a cross-site Origin, one variant per test, so a failure names the request and the variant
that was refused.

Run on your own machine with a working embed or download URL (/e/... or /d/...):

    STREAMDL_LIVE_DOOD_URL=https://<doodstream host>/e/<id> uv run pytest -m live -n 0 -rA \
        tests/server/test_live_doodstream_origin.py
"""

import logging
import os
import urllib.parse

import pytest
import yt_dlp
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, RequestError

from server.engine import build_ydl_options
from server.resolvers import is_doodstream_embed_url, resolve_doodstream
from server.task import DownloadTask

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


@pytest.mark.parametrize("variant", ORIGIN_VARIANTS)
def test_resolver_requests_accept_origin(embed_url, variant, caplog):
    """The embed page and pass_md5 requests, made by the resolver, with the given Origin."""
    caplog.set_level(logging.WARNING, logger="video_dl.resolvers")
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
