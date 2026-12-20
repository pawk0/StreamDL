"""The provider-agnostic resolver machinery: what a resolver returns, how resolvers are
registered and chosen, and the TLS-policy-aware opener they fetch pages with.

Resolvers for specific hosts live in server/providers/.
"""

import logging
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.config import load_settings, tls_fallback_provider
from server.diagnostics import redact_url
from server.utils import FALLBACK_USER_AGENT, is_valid_http_url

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
      - 'auto': tries verified SSL context first; when tls_fallback_provider allows a
        fallback for the failure, logs a loud warning and retries with a scoped
        unverified SSL context.
      - 'strict': uses verified SSL context with zero fallback.
    Never monkeypatches process-wide SSL contexts.
    """
    # urlopen also serves file:, ftp: and data: URLs; only web requests may leave this helper.
    if not is_valid_http_url(req.full_url):
        raise urllib.error.URLError(f"unsupported URL scheme for {redact_url(req.full_url)}")
    if tls_mode is None:
        tls_mode = load_settings()["tls_mode"]

    def _safe_urlopen(r: urllib.request.Request, to: int, ctx: ssl.SSLContext) -> Any:
        return urllib.request.urlopen(r, timeout=to, context=ctx)  # noqa: S310 - scheme checked by open_url_with_tls_policy

    # 1. Permissive mode: scoped unverified context
    if tls_mode == "permissive":
        ctx = ssl._create_unverified_context()  # noqa: S323 - the user opted into tls_mode "permissive"
        return _safe_urlopen(req, timeout, ctx)

    # 2. Auto or Strict mode: try verified context first
    verified_ctx = ssl.create_default_context()
    try:
        return _safe_urlopen(req, timeout, verified_ctx)
    except (urllib.error.URLError, ssl.SSLError, OSError) as e:
        pname = tls_fallback_provider(e, req.full_url, tls_mode)
        if pname is None:
            raise
        logger.warning(
            "TLS certificate verification failed for %s (%s); "
            "falling back to unverified TLS for matched provider '%s' rotating domain.",
            redact_url(req.full_url),
            e,
            pname,
        )
        unverified_ctx = ssl._create_unverified_context()  # noqa: S323 - auto mode, matched provider only
        return _safe_urlopen(req, timeout, unverified_ctx)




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

    def __init__(self, builtins: Iterable[StreamResolver] = ()) -> None:
        # What reset() restores: the registry's resolvers before any (un)registration.
        self._builtins = tuple(builtins)
        self._resolvers: list[StreamResolver] = []
        self._lock = threading.RLock()
        self.reset()

    def _add(self, resolver: StreamResolver) -> None:
        self._resolvers = [r for r in self._resolvers if r.name != resolver.name]
        self._resolvers.append(resolver)
        self._resolvers.sort(key=lambda r: r.priority, reverse=True)

    def register(
        self,
        name: str,
        matcher: UrlMatcher,
        resolver: UrlResolver,
        priority: int = 100,
    ) -> None:
        with self._lock:
            self._add(StreamResolver(name, matcher, resolver, priority))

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
        """Back to the built-in resolvers the registry was created with."""
        with self._lock:
            self._resolvers.clear()
            for resolver in self._builtins:
                self._add(resolver)
