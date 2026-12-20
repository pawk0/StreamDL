"""Resolvers for specific video hosts, and the registry the download engine resolves through.

Each provider module recognises its host's page or embed URLs and turns them into a direct
stream. The generic machinery they build on is in server/resolvers.py.
"""

from server.providers import doodstream
from server.resolvers import (
    ResolvedStream,
    ResolverRegistry,
    StreamResolver,
    UrlMatcher,
    UrlResolver,
)

BUILTIN_RESOLVERS: tuple[StreamResolver, ...] = (
    StreamResolver(
        name="doodstream",
        matcher=doodstream.is_doodstream_embed_url,
        # Looked up on each call, so replacing resolve_doodstream (e.g. in tests) takes effect.
        resolver=lambda url, headers=None: doodstream.resolve_doodstream(url, headers),
        priority=100,
    ),
)

default_resolver_registry = ResolverRegistry(BUILTIN_RESOLVERS)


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
