"""Doodstream: recognises its page and embed URLs and resolves them to a direct stream."""

import logging
import random
import re
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

from server.config import DOODSTREAM_DOMAINS, match_provider
from server.diagnostics import redact_url
from server.hosts import is_domain_or_subdomain
from server.resolvers import DEFAULT_RESOLVER_USER_AGENT, ResolvedStream, open_url_with_tls_policy
from server.utils import get_header, is_valid_http_url

logger = logging.getLogger("video_dl.providers.doodstream")


def is_doodstream_url(url: str | None, settings: Mapping[str, Any] | None = None) -> bool:
    """
    Checks whether the URL is on a Doodstream host: a built-in Doodstream domain, or a
    mirror the user added to the "doodstream" provider in Settings. The built-in list
    keeps the resolver working when that provider is renamed or deleted.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        host = urllib.parse.urlparse(url).hostname
    except ValueError:
        return False
    if any(is_domain_or_subdomain(host, d) for d in DOODSTREAM_DOMAINS):
        return True
    return match_provider(url, settings=settings).id == "doodstream"


def is_doodstream_embed_url(url: str | None, settings: Mapping[str, Any] | None = None) -> bool:
    """
    Checks whether a URL is a Doodstream page/embed URL requiring stream resolution.
    Direct stream URLs (containing /pass_md5/ or query parameters) do not require resolution.
    """
    if not url or not is_doodstream_url(url, settings=settings):
        return False
    return "/pass_md5/" not in url and "?" not in url


def _forwarded_headers(custom_headers: dict[str, str] | None, own: dict[str, str]) -> dict[str, str]:
    """The resolver's own headers plus the captured ones, except Referer and Host, which it sets itself."""
    headers = dict(own)
    headers.update(
        {name: value for name, value in (custom_headers or {}).items() if value and name.lower() not in ("referer", "host")}
    )
    return headers


# A pass_md5 path keeps every segment: players request /pass_md5/<id>-...-<hash>/<token>,
# and the path without its last segment answers 404.
_PASS_MD5_PATH = r"/pass_md5/[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)*"  # noqa: S105 - URL regex, not a password
_PASS_MD5_GET_CALL = re.compile(r"\$\.get\(\s*['\"](" + _PASS_MD5_PATH + r")['\"]")
_PASS_MD5_ANYWHERE = re.compile("(" + _PASS_MD5_PATH + ")")


def find_pass_md5_path(html: str) -> str | None:
    """The pass_md5 path the embed page's player requests; None if the page has none."""
    # The player's own $.get call comes first, so other pass_md5 text in the page can't win.
    match = _PASS_MD5_GET_CALL.search(html) or _PASS_MD5_ANYWHERE.search(html)
    return match.group(1) if match else None


def _fetch_text(req: urllib.request.Request, what: str, safe_url: str) -> str | None:
    """A Doodstream response body as text, or None (logged) when the request fails."""
    try:
        with open_url_with_tls_policy(req, timeout=12) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        logger.warning("Doodstream HTTP %s (%s) fetching %s for %s", e.code, e.reason, what, safe_url)
    except urllib.error.URLError as e:
        logger.warning("Doodstream network error fetching %s for %s: %s", what, safe_url, e.reason)
    except TimeoutError:
        logger.warning("Doodstream timeout fetching %s for %s", what, safe_url)
    except OSError as e:
        logger.warning("Doodstream OS/socket error fetching %s for %s: %s", what, safe_url, e)
    return None


def resolve_doodstream(
    url: str,
    custom_headers: dict[str, str] | None = None,
) -> ResolvedStream | None:
    """
    Resolves a Doodstream page/embed URL (e.g. /e/xxx or /d/xxx) into the direct streaming media URL.
    Returns None if resolution fails.
    """
    # Logs name the page URL without its query; the pass_md5 path and stream URL are tokens.
    safe_url = redact_url(url)
    if not is_valid_http_url(url):
        logger.warning("Doodstream resolver received invalid embed URL: '%s'", safe_url)
        return None

    try:
        # Convert /d/ (download) to /e/ (embed)
        embed_url = re.sub(r'/(d)/', '/e/', url)
        parsed_embed = urllib.parse.urlparse(embed_url)
        scheme = parsed_embed.scheme.lower() if parsed_embed.scheme else "https"
        domain = parsed_embed.netloc
        base_domain = f"{scheme}://{domain}"

        user_agent = get_header(custom_headers, "User-Agent") or DEFAULT_RESOLVER_USER_AGENT

        headers = _forwarded_headers(custom_headers, {"User-Agent": user_agent, "Referer": embed_url})

        # 1. Fetch embed page HTML
        html = _fetch_text(
            urllib.request.Request(embed_url, headers=headers),  # noqa: S310 - url validated as http(s) above
            "embed page",
            safe_url,
        )
        if html is None:
            return None

        # 2. Find pass_md5 path: /pass_md5/...
        pass_path = find_pass_md5_path(html)
        if pass_path is None:
            logger.warning("Doodstream resolver failed to find pass_md5 path in embed HTML for %s", safe_url)
            return None

        pass_url = f"{base_domain}{pass_path}"
        if not is_valid_http_url(pass_url):
            logger.warning("Doodstream resolver derived an invalid pass URL for %s", safe_url)
            return None

        # 3. Fetch pass_url to get base stream URL prefix
        pass_body = _fetch_text(
            urllib.request.Request(pass_url, headers=headers),  # noqa: S310 - pass_url validated as http(s) above
            "pass URL",
            safe_url,
        )
        if pass_body is None:
            return None
        stream_base = pass_body.strip()

        # 4. Validate stream_base scheme (SSRF prevention)
        if not is_valid_http_url(stream_base):
            logger.warning("Doodstream resolver received an invalid stream base URI for %s", safe_url)
            return None

        # 5. Extract token from JS
        token_match = re.search(r"token=['\"]?([a-zA-Z0-9]+)", html)
        token = token_match.group(1) if token_match else "undefined"

        # 6. Generate random 10 characters as required by Doodstream player
        rand_chars = ''.join(random.choices(string.ascii_letters + string.digits, k=10))  # noqa: S311 - player nonce, not a secret
        expiry = int(time.time() * 1000)

        direct_url = f"{stream_base}{rand_chars}?token={token}&expiry={expiry}"
        if not is_valid_http_url(direct_url):
            logger.warning("Doodstream resolver constructed an invalid direct stream URL for %s", safe_url)
            return None

        # 7. Construct stream headers
        stream_headers = _forwarded_headers(custom_headers, {"User-Agent": user_agent, "Referer": f"{base_domain}/"})

        stream_host = urllib.parse.urlsplit(direct_url).hostname
        logger.info("Resolved Doodstream embed URL %s to a direct stream on %s", safe_url, stream_host)
        return ResolvedStream(direct_url, stream_headers)

    except (ValueError, IndexError) as e:
        logger.warning("Doodstream resolver exception for %s: %s", safe_url, e)
        return None
