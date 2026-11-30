import logging
import random
import re
import ssl
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.config import (
    DOODSTREAM_DOMAINS,
    load_settings,
    match_provider,
    tls_fallback_provider_name,
)
from server.diagnostics import redact_url
from server.utils import (
    FALLBACK_USER_AGENT,
    get_header,
    is_domain_or_subdomain,
    is_tls_cert_error,
    is_valid_http_url,
)

logger = logging.getLogger("video_dl.resolvers")

DEFAULT_RESOLVER_USER_AGENT = FALLBACK_USER_AGENT



class ResolvedStream(NamedTuple):
    """A direct stream URL and the headers to request it with."""

    url: str
    headers: dict[str, str]


# Resolvers may return a plain (url, headers) tuple; the registry hands back a ResolvedStream.
UrlResolver = Callable[[str, dict[str, str] | None], tuple[str, dict[str, str]] | None]
UrlMatcher = Callable[[str], bool]


def open_url_with_tls_policy(
    req: urllib.request.Request,
    timeout: int = 12,
    tls_mode: str | None = None,
) -> Any:
    """
    Opens a urllib Request respecting the configured tls_mode policy:
      - 'permissive': uses scoped unverified SSL context.
      - 'auto': tries verified SSL context first; if an SSL certificate verification
        error occurs on a domain matching a configured provider, logs a loud warning
        and retries with a scoped unverified SSL context.
      - 'strict': uses verified SSL context with zero fallback.
    Never monkeypatches process-wide SSL contexts.
    """
    # urlopen also serves file:, ftp: and data: URLs; only web requests may leave this helper.
    if not is_valid_http_url(req.full_url):
        raise urllib.error.URLError(f"unsupported URL scheme for {redact_url(req.full_url)}")
    if tls_mode is None:
        tls_mode = load_settings()["tls_mode"]

    def _safe_urlopen(r: urllib.request.Request, to: int, ctx: ssl.SSLContext | None) -> Any:
        try:
            if ctx is not None:
                return urllib.request.urlopen(r, timeout=to, context=ctx)  # noqa: S310 - scheme checked by open_url_with_tls_policy
            return urllib.request.urlopen(r, timeout=to)  # noqa: S310 - scheme checked by open_url_with_tls_policy
        except TypeError as te:
            if "context" in str(te):
                return urllib.request.urlopen(r, timeout=to)  # noqa: S310 - scheme checked by open_url_with_tls_policy
            raise

    # 1. Permissive mode: scoped unverified context
    if tls_mode == "permissive":
        ctx = ssl._create_unverified_context()  # noqa: S323 - the user opted into tls_mode "permissive"
        return _safe_urlopen(req, timeout, ctx)

    # 2. Auto or Strict mode: try verified context first
    verified_ctx = ssl.create_default_context()
    try:
        return _safe_urlopen(req, timeout, verified_ctx)
    except (urllib.error.URLError, ssl.SSLError, OSError) as e:
        if is_tls_cert_error(e) and tls_mode == "auto":
            req_url = req.full_url if hasattr(req, "full_url") else str(req)
            pname = tls_fallback_provider_name(req_url)
            if pname is not None:
                logger.warning(
                    "TLS certificate verification failed for %s (%s); "
                    "falling back to unverified TLS for matched provider '%s' rotating domain.",
                    redact_url(req_url),
                    e,
                    pname,
                )
                unverified_ctx = ssl._create_unverified_context()  # noqa: S323 - auto mode, matched provider only
                return _safe_urlopen(req, timeout, unverified_ctx)
        raise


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


@dataclass(frozen=True)
class StreamResolver:
    """A registered resolver: the URLs it handles, how it resolves them, and its precedence."""

    name: str
    matcher: UrlMatcher
    resolver: UrlResolver
    # Resolvers with a higher priority are tried first.
    priority: int = 100

    def can_resolve(self, url: str) -> bool:
        try:
            return bool(self.matcher(url))
        except Exception as e:  # noqa: BLE001 - third-party resolver matcher plugins may raise arbitrary exceptions
            logger.debug("Resolver matcher error for '%s' on %s: %s", self.name, redact_url(url), e)
            return False

    def resolve(
        self, url: str, custom_headers: dict[str, str] | None = None
    ) -> tuple[str, dict[str, str]] | None:
        return self.resolver(url, custom_headers)


class ResolverRegistry:
    """Thread-safe registry of stream resolvers matching and resolving host embeds to direct streams."""

    def __init__(self) -> None:
        self._resolvers: list[StreamResolver] = []
        self._lock = threading.RLock()
        self._init_defaults()

    def _init_defaults(self) -> None:
        self.register(
            name="doodstream",
            matcher=is_doodstream_embed_url,
            # Looked up on each call, so replacing resolve_doodstream (e.g. in tests) takes effect.
            resolver=lambda url, headers=None: resolve_doodstream(url, headers),
            priority=100,
        )

    def register(
        self,
        name: str,
        matcher: UrlMatcher,
        resolver: UrlResolver,
        priority: int = 100,
    ) -> None:
        with self._lock:
            self._resolvers = [r for r in self._resolvers if r.name != name]
            self._resolvers.append(StreamResolver(name, matcher, resolver, priority))
            self._resolvers.sort(key=lambda r: r.priority, reverse=True)

    def unregister(self, name: str) -> bool:
        with self._lock:
            orig_len = len(self._resolvers)
            self._resolvers = [r for r in self._resolvers if r.name != name]
            return len(self._resolvers) < orig_len

    def get(self, name: str) -> StreamResolver | None:
        with self._lock:
            for r in self._resolvers:
                if r.name == name:
                    return r
        return None

    def find_resolver(self, url: str) -> StreamResolver | None:
        with self._lock:
            resolvers = list(self._resolvers)
        for r in resolvers:
            if r.can_resolve(url):
                return r
        return None

    def resolve(
        self, url: str, custom_headers: dict[str, str] | None = None
    ) -> ResolvedStream | None:
        """The first result of the matching resolvers, in priority order; None if none resolves `url`."""
        with self._lock:
            resolvers = list(self._resolvers)
        for r in resolvers:
            if r.can_resolve(url):
                try:
                    res = r.resolve(url, custom_headers)
                    if res is not None:
                        return ResolvedStream(*res)
                except Exception as e:  # noqa: BLE001 - third-party resolver plugins may raise arbitrary exceptions during resolution
                    logger.warning("Resolver '%s' error resolving %s: %s", r.name, redact_url(url), e)
        return None

    def clear(self) -> None:
        with self._lock:
            self._resolvers.clear()

    def reset(self) -> None:
        with self._lock:
            self._resolvers.clear()
            self._init_defaults()


default_resolver_registry = ResolverRegistry()


def register_resolver(
    name: str,
    matcher: UrlMatcher,
    resolver: UrlResolver,
    priority: int = 100,
) -> None:
    default_resolver_registry.register(name, matcher, resolver, priority)


def unregister_resolver(name: str) -> bool:
    return default_resolver_registry.unregister(name)


def resolve_url(
    url: str,
    custom_headers: dict[str, str] | None = None,
) -> ResolvedStream | None:
    return default_resolver_registry.resolve(url, custom_headers)
