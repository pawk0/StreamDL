import contextlib
import copy
import json
import logging
import os
import re
import threading
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict, get_args

from server.utils import (
    effective_download_dir,
    is_domain_or_subdomain,
    is_tls_cert_error,
    registrable_domain,
    site_label,
)

logger = logging.getLogger("video_dl.config")

# The choices for these settings; the API models (server/models.py) validate against them.
Quality = Literal["best", "1080p", "720p", "480p", "audio"]
MediaFormat = Literal["mp4", "mkv", "mp3"]
TlsMode = Literal["auto", "strict", "permissive"]
VALID_QUALITIES: tuple[Quality, ...] = get_args(Quality)
VALID_FORMATS: tuple[MediaFormat, ...] = get_args(MediaFormat)
VALID_TLS_MODES: tuple[TlsMode, ...] = get_args(TlsMode)


class ProviderConfig(TypedDict):
    """A provider entry in settings.json, as normalize_providers() leaves it."""

    id: str
    name: str
    patterns: list[str]
    # Simultaneous downloads; None inherits max_concurrent_per_provider.
    max_concurrent: int | None
    # Parallel fragment requests; None inherits concurrent_fragment_downloads.
    max_fragments: int | None


class ProviderMatch(NamedTuple):
    """The provider a download is grouped under, and how many of its downloads may run at once."""

    id: str
    name: str
    limit: int


class Settings(TypedDict):
    """The validated settings load_settings() and save_settings() return."""

    download_dir: str
    max_concurrent: int
    max_concurrent_per_provider: int
    providers: list[ProviderConfig]
    default_quality: Quality
    default_format: MediaFormat
    tls_mode: TlsMode
    concurrent_fragment_downloads: int
    min_free_space_mb: int


_settings_lock = threading.RLock()
_cached_settings: Settings | None = None
_cached_path: Path | None = None
_cached_mtime: float | None = None


class SettingsSaveError(OSError):
    """settings.json could not be written; the previous settings stay in effect."""


def clear_settings_cache() -> None:
    """Clears in-memory settings cache, forcing the next load_settings() to read from disk."""
    global _cached_settings, _cached_path, _cached_mtime
    with _settings_lock:
        _cached_settings = None
        _cached_path = None
        _cached_mtime = None


def get_settings_file() -> Path:
    env_override = os.environ.get("VIDEO_DL_SETTINGS_FILE")
    if env_override:
        return Path(env_override)
    return Path(__file__).parent.parent / "settings.json"


def __getattr__(name: str):
    if name == "SETTINGS_FILE":
        return get_settings_file()
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads" / "VideoDL")

# Built-in Doodstream domains. Each also covers its subdomains. The Doodstream resolver
# (server/resolvers.py) and the browser extension (DOODSTREAM_DOMAINS in extension/utils.js,
# kept equal by tests/extension/test_utils.py) read this list, so a mirror added here
# reaches every component.
DOODSTREAM_DOMAINS: tuple[str, ...] = (
    "doodstream.com",
    "dood.cx",
    "dood.la",
    "dood.pm",
    "dood.re",
    "dood.sh",
    "dood.so",
    "dood.to",
    "dood.video",
    "dood.watch",
    "dood.wf",
    "dood.ws",
    "playmogo.com",
    "cloudatacdn.com",
)

# Only providers with code of their own (a resolver) ship as defaults; any other site is
# grouped by adding it in Settings (see settings.json.example).
# Default patterns name exact domains (each also matches its subdomains). Wildcards without
# a dot, such as *dood*, would also match unrelated sites whose name starts with that word,
# and matched hosts get the auto-mode TLS fallback, so add new mirror domains explicitly.
DEFAULT_PROVIDERS: list[ProviderConfig] = [
    {
        "id": "doodstream",
        "name": "Doodstream",
        "patterns": [f"*{d}*" for d in DOODSTREAM_DOMAINS],
        "max_concurrent": 1,
        "max_fragments": None,
    }
]

DEFAULT_ALLOWED_ORIGIN_PATTERNS: list[str] = [
    r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    r"^chrome-extension://.*",
    r"^moz-extension://.*",
    r"^extension://.*",
]

# Fixed server port. The browser extension's default server URL and host_permissions
# (extension/utils.js, extension/manifest.json) use the same port.
SERVER_PORT = 7921

# The server binds to loopback only; rejecting any other Host header blocks
# DNS-rebinding pages from gaining same-origin access to the API.
ALLOWED_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1")

# Bounds for the global and per-provider download slot limits.
MIN_CONCURRENT = 1
MAX_CONCURRENT = 20
DEFAULT_MAX_CONCURRENT = 3
DEFAULT_MAX_CONCURRENT_PER_PROVIDER = 1


def _coerce_int(value: object) -> int | None:
    """An int from a stored number or numeric string; None for anything else (bools included)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return int(value)
    except (ValueError, OverflowError):
        return None


def _clamp_int(value: object, low: int, high: int, default: int) -> int:
    """`value` as an int clamped to low..high; `default` when it is not a number."""
    number = _coerce_int(value)
    return default if number is None else max(low, min(high, number))


def clamp_concurrency(value: object, default: int) -> int:
    """Coerce a stored slot limit into MIN_CONCURRENT..MAX_CONCURRENT, falling back to `default`."""
    return _clamp_int(value, MIN_CONCURRENT, MAX_CONCURRENT, default)


def clamp_provider_concurrency(value: object) -> int | None:
    """Coerce a provider's optional `max_concurrent`; None means "inherit max_concurrent_per_provider"."""
    if _coerce_int(value) is None:
        return None
    return clamp_concurrency(value, DEFAULT_MAX_CONCURRENT_PER_PROVIDER)

# Parallel fragment requests per HLS/DASH download (yt-dlp's concurrent_fragment_downloads).
# Defaults to 1 because many CDNs rate-limit bursts of fragment requests.
MIN_CONCURRENT_FRAGMENTS = 1
MAX_CONCURRENT_FRAGMENTS = 16
DEFAULT_CONCURRENT_FRAGMENTS = 1


def clamp_concurrent_fragments(value: object) -> int:
    """Coerce a stored value to a fragment thread count, falling back to the default."""
    return _clamp_int(value, MIN_CONCURRENT_FRAGMENTS, MAX_CONCURRENT_FRAGMENTS, DEFAULT_CONCURRENT_FRAGMENTS)


# Free space (MB) every download must leave in the download folder; 0 disables the reserve
# but downloads are still refused when their estimated size does not fit.
MIN_FREE_SPACE_MB = 0
MAX_FREE_SPACE_MB = 1024 * 1024
DEFAULT_MIN_FREE_SPACE_MB = 500


def clamp_min_free_space_mb(value: object) -> int:
    """Coerce a stored free-space reserve to whole megabytes, falling back to the default."""
    return _clamp_int(value, MIN_FREE_SPACE_MB, MAX_FREE_SPACE_MB, DEFAULT_MIN_FREE_SPACE_MB)


def min_free_space_bytes(settings: Settings) -> int:
    """The configured free-space reserve in bytes."""
    return settings["min_free_space_mb"] * 1024 * 1024


def clamp_provider_fragments(value: object) -> int | None:
    """Coerce a provider's optional `max_fragments`; None means "inherit the global setting"."""
    if _coerce_int(value) is None:
        return None
    return clamp_concurrent_fragments(value)


def _provider_patterns(raw: object) -> list[str]:
    """Provider patterns as a list of non-blank strings; a string is split on commas."""
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _provider_id(raw_id: object, name: str) -> str:
    pid = str(raw_id).strip().lower() if raw_id is not None else ""
    return pid or re.sub(r'[^a-zA-Z0-9_-]', '', name.lower())


def _normalize_provider(raw: object) -> ProviderConfig | None:
    """A provider entry in its stored shape, or None when it has no usable name."""
    if not isinstance(raw, dict):
        logger.warning("Ignoring provider entry that is not an object: %r", raw)
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        logger.warning("Ignoring provider entry without a name: %r", raw)
        return None
    name = name.strip()
    return {
        "id": _provider_id(raw.get("id"), name),
        "name": name,
        "patterns": _provider_patterns(raw.get("patterns")),
        "max_concurrent": clamp_provider_concurrency(raw.get("max_concurrent")),
        "max_fragments": clamp_provider_fragments(raw.get("max_fragments")),
    }


def normalize_providers(providers: list[Any]) -> list[ProviderConfig]:
    """Repair provider entries from a hand-edited settings.json or a settings update.

    Matching and the dispatcher rely on this shape. Entries without a usable name are dropped.
    """
    return [p for p in map(_normalize_provider, providers) if p is not None]


# Provider lookups read only the keys they need, so they also take a partial settings mapping.
def resolve_fragment_limit(settings: Mapping[str, Any], provider_id: str | None) -> int:
    """Parallel fragment requests for a provider: its `max_fragments`, else the global setting."""
    providers = settings.get("providers")
    if provider_id and isinstance(providers, list):
        for p in providers:
            if isinstance(p, dict) and p.get("id") == provider_id:
                override = clamp_provider_fragments(p.get("max_fragments"))
                if override is not None:
                    return override
                break
    return clamp_concurrent_fragments(settings.get("concurrent_fragment_downloads"))


DEFAULT_SETTINGS: Settings = {
    "download_dir": DEFAULT_DOWNLOAD_DIR,
    "max_concurrent": DEFAULT_MAX_CONCURRENT,
    "max_concurrent_per_provider": DEFAULT_MAX_CONCURRENT_PER_PROVIDER,
    "providers": DEFAULT_PROVIDERS,
    "default_quality": "best",
    "default_format": "mp4",
    "tls_mode": "auto",
    "concurrent_fragment_downloads": DEFAULT_CONCURRENT_FRAGMENTS,
    "min_free_space_mb": DEFAULT_MIN_FREE_SPACE_MB,
}


def _choice[T: str](value: object, choices: tuple[T, ...], default: T) -> T:
    """`value` if it is one of `choices`, else `default`."""
    return next((choice for choice in choices if choice == value), default)


def _settings_from_stored(stored: Mapping[str, Any]) -> Settings:
    """Settings from a parsed settings.json, repairing values the API would have rejected.

    settings.json can be edited by hand, so a bad value falls back to its default instead of
    crashing the dispatcher or the settings endpoints. Keys Settings does not define (such
    as the obsolete "port" and "allowed_origins") are dropped, so the next save removes them.
    """
    download_dir = stored.get("download_dir")
    if not isinstance(download_dir, str) or not download_dir.strip():
        download_dir = DEFAULT_DOWNLOAD_DIR
    download_dir = effective_download_dir(download_dir)

    providers = stored.get("providers", DEFAULT_PROVIDERS)
    # A missing or malformed list gets the defaults; an explicitly empty list stays empty.
    if not isinstance(providers, list):
        providers = DEFAULT_PROVIDERS

    # Older versions stored a tls_verify boolean instead of tls_mode.
    legacy_tls_mode = "permissive" if stored.get("tls_verify") is False else "auto"

    return {
        "download_dir": download_dir,
        "max_concurrent": clamp_concurrency(stored.get("max_concurrent"), DEFAULT_MAX_CONCURRENT),
        "max_concurrent_per_provider": clamp_concurrency(
            stored.get("max_concurrent_per_provider"), DEFAULT_MAX_CONCURRENT_PER_PROVIDER
        ),
        "providers": normalize_providers(providers),
        "default_quality": _choice(stored.get("default_quality"), VALID_QUALITIES, DEFAULT_SETTINGS["default_quality"]),
        "default_format": _choice(stored.get("default_format"), VALID_FORMATS, DEFAULT_SETTINGS["default_format"]),
        "tls_mode": _choice(stored.get("tls_mode"), VALID_TLS_MODES, legacy_tls_mode),
        "concurrent_fragment_downloads": clamp_concurrent_fragments(stored.get("concurrent_fragment_downloads")),
        "min_free_space_mb": clamp_min_free_space_mb(stored.get("min_free_space_mb")),
    }


def load_settings(force_reload: bool = False) -> Settings:
    global _cached_settings, _cached_path, _cached_mtime
    with _settings_lock:
        settings_file = get_settings_file()

        file_mtime: float | None = None
        file_exists = settings_file.exists()
        if file_exists:
            try:
                file_mtime = settings_file.stat().st_mtime
            except OSError:
                file_mtime = None

        if (
            not force_reload
            and _cached_settings is not None
            and _cached_path == settings_file
            and _cached_mtime == file_mtime
        ):
            return copy.deepcopy(_cached_settings)

        stored: dict[str, Any] = {}
        if file_exists:
            try:
                with settings_file.open(encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    stored = data
                else:
                    logger.error("Error loading settings: %s must contain a JSON object", settings_file)
            except (OSError, json.JSONDecodeError):
                logger.exception("Error loading settings")

        settings = _settings_from_stored(stored)

        # Ensure download directory exists
        download_dir = settings["download_dir"]
        try:
            Path(download_dir).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning("Could not create download directory %s: %s", download_dir, e)

        _cached_settings = copy.deepcopy(settings)
        _cached_path = settings_file
        _cached_mtime = file_mtime

        return copy.deepcopy(settings)


def save_settings(new_settings: Mapping[str, Any]) -> Settings:
    """Apply a partial update and write it; invalid values keep the current setting."""
    global _cached_settings, _cached_path, _cached_mtime
    with _settings_lock:
        settings = load_settings()
        if "download_dir" in new_settings:
            folder = str(new_settings["download_dir"]).strip()
            if folder:
                folder = effective_download_dir(folder)
                try:
                    Path(folder).mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    logger.warning("Could not create download directory %s: %s", folder, e)
                settings["download_dir"] = folder
        if _coerce_int(new_settings.get("max_concurrent")) is not None:
            settings["max_concurrent"] = clamp_concurrency(new_settings["max_concurrent"], MIN_CONCURRENT)
        if _coerce_int(new_settings.get("max_concurrent_per_provider")) is not None:
            settings["max_concurrent_per_provider"] = clamp_concurrency(
                new_settings["max_concurrent_per_provider"], MIN_CONCURRENT
            )
        settings["default_quality"] = _choice(
            new_settings.get("default_quality"), VALID_QUALITIES, settings["default_quality"]
        )
        settings["default_format"] = _choice(
            new_settings.get("default_format"), VALID_FORMATS, settings["default_format"]
        )

        if "tls_mode" in new_settings:
            settings["tls_mode"] = _choice(str(new_settings["tls_mode"]).strip().lower(), VALID_TLS_MODES, "auto")
        elif "tls_verify" in new_settings:
            settings["tls_mode"] = "auto" if bool(new_settings["tls_verify"]) else "permissive"
        elif "check_certificate" in new_settings:
            settings["tls_mode"] = "auto" if bool(new_settings["check_certificate"]) else "permissive"

        if "concurrent_fragment_downloads" in new_settings:
            settings["concurrent_fragment_downloads"] = clamp_concurrent_fragments(
                new_settings["concurrent_fragment_downloads"]
            )

        if "min_free_space_mb" in new_settings:
            settings["min_free_space_mb"] = clamp_min_free_space_mb(new_settings["min_free_space_mb"])

        # An empty list clears every provider.
        if isinstance(new_settings.get("providers"), list):
            settings["providers"] = normalize_providers(new_settings["providers"])

        settings_file = get_settings_file()
        temp_file = settings_file.parent / f".{settings_file.name}.{os.getpid()}_{threading.get_ident()}.tmp"
        try:
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            with temp_file.open("w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
                # Reach the disk before the rename, so a power cut cannot leave an empty file.
                f.flush()
                os.fsync(f.fileno())
            temp_file.replace(settings_file)
        except OSError as e:
            logger.exception("Error saving settings")
            with contextlib.suppress(OSError):
                temp_file.unlink(missing_ok=True)
            # Leave the cache alone: callers must not see values that never reached disk.
            raise SettingsSaveError(f"Could not save settings: {e}") from e

        try:
            new_mtime: float | None = settings_file.stat().st_mtime
        except OSError:
            # The file was written; a None mtime only forces the next load to re-read it.
            new_mtime = None

        _cached_settings = copy.deepcopy(settings)
        _cached_path = settings_file
        _cached_mtime = new_mtime

        return copy.deepcopy(settings)


def _candidate_hosts(*urls: str | None) -> list[str]:
    hosts: list[str] = []
    for c in urls:
        if not c:
            continue
        try:
            parsed = urllib.parse.urlparse(c)
            host = (parsed.hostname or parsed.netloc.split(":")[0]).lower()
            if host:
                hosts.append(host)
        except (ValueError, AttributeError):
            pass
    return hosts


def _configured_providers(settings: Mapping[str, Any]) -> list[Any]:
    providers = settings.get("providers")
    if providers is None or not isinstance(providers, list):
        return DEFAULT_PROVIDERS
    return providers


def _find_provider(hosts: list[str], providers: list[Any]) -> dict[str, Any] | None:
    """Returns the first configured provider whose patterns match any of the hosts."""
    for p in providers:
        if not isinstance(p, dict):
            continue
        p_patterns = p.get("patterns", [])
        for pattern in p_patterns:
            pat = pattern.strip().lower()
            if not pat:
                continue

            core_domain = pat.strip("*").lstrip(".").rstrip(".")
            for host in hosts:
                # 1. Exact domain or subdomain match (e.g. doodstream.com, cloudatacdn.com)
                if core_domain and is_domain_or_subdomain(host, core_domain):
                    return p

                # 2. Site-name matching for non-dotted wildcard patterns (e.g. "*dood*" matches
                # dood.to, cdn.dood.re and doodstream.com). Only the site's own label counts:
                # labels to its left are chosen by the site owner (dood.to.attacker.net).
                if core_domain and "." not in core_domain:
                    label = site_label(host)
                    if label == core_domain or (len(core_domain) >= 3 and label.startswith(core_domain)):
                        return p
    return None


def tls_fallback_provider_name(url: str, settings: Mapping[str, Any] | None = None) -> str | None:
    """
    Returns the name of the configured provider whose patterns match the host of `url`
    itself, or None. Auto TLS mode retries only these hosts without certificate checks.
    The Referer and the task's provider are deliberately ignored: a media host embedded
    on a provider page is not a provider host.
    """
    if settings is None:
        settings = load_settings()
    provider = _find_provider(_candidate_hosts(url), _configured_providers(settings))
    if provider is None:
        return None
    return str(provider.get("name", "Provider"))


def tls_fallback_provider(
    err: BaseException,
    url: str,
    tls_mode: str,
    settings: Mapping[str, Any] | None = None,
) -> str | None:
    """
    The name of the provider whose host `url` is on, when the verified request to it that
    raised `err` may be retried once with certificate checks off; None when it may not.

    The one rule for every request StreamDL makes: only "auto" TLS mode falls back, only
    after a certificate verification failure, and only for a host that a configured provider
    matches (see tls_fallback_provider_name). Callers retry only requests that verified
    certificates, so a retry without checks is never retried again.
    """
    if tls_mode != "auto" or not is_tls_cert_error(err):
        return None
    return tls_fallback_provider_name(url, settings=settings)


def _provider_limit(provider: Mapping[str, Any] | None, settings: Mapping[str, Any]) -> int:
    """A provider's own max_concurrent, else the max_concurrent_per_provider every provider inherits."""
    default_limit = settings.get("max_concurrent_per_provider", 1)
    if provider is None:
        return default_limit
    return provider.get("max_concurrent") or default_limit


def resolve_provider_limit(provider_id: str, settings: Mapping[str, Any]) -> int:
    """Concurrency limit for the provider with this id; ids of unconfigured hosts get the default."""
    provider = next(
        (p for p in _configured_providers(settings) if isinstance(p, dict) and p.get("id") == provider_id),
        None,
    )
    return _provider_limit(provider, settings)


def match_provider(
    url: str, referer: str | None = None, settings: Mapping[str, Any] | None = None
) -> ProviderMatch:
    """
    Matches a URL and referer against configured providers using exact suffix matching.
    Hosts no provider matches are grouped by site, with the per-provider default limit.
    """
    if settings is None:
        settings = load_settings()

    candidate_hosts = _candidate_hosts(url, referer)

    p = _find_provider(candidate_hosts, _configured_providers(settings))
    if p is not None:
        return ProviderMatch(p.get("id", "provider"), p.get("name", "Provider"), _provider_limit(p, settings))

    # Unconfigured hosts are grouped by the site the download URL (else the Referer) is on.
    domain = registrable_domain(candidate_hosts[0]) if candidate_hosts else ""
    domain = domain or "Direct"
    return ProviderMatch(domain.lower(), domain, _provider_limit(None, settings))

