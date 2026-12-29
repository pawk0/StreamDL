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

from server.errors import is_tls_cert_error
from server.hosts import host_matches_pattern, registrable_domain
from server.utils import effective_download_dir

logger = logging.getLogger("video_dl.config")

# The choices for these settings; the API models (server/models.py) validate against them.
Quality = Literal["best", "2160p", "1440p", "1080p", "720p", "480p", "audio"]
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
    # Least time between requests to one host, in milliseconds; None sends them unpaced.
    request_delay_ms: int | None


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
    # Decode every finished download to find damaged data, which is slow (see server/patches/decode.py).
    deep_verify: bool
    # Debug logging and verbose yt-dlp output, switched on and off while the server runs.
    debug_logging: bool
    # Replace hosts, IDs, titles and personal folders in the console log (see server/log_privacy.py).
    redact_logs: bool


_settings_lock = threading.RLock()
_cached_settings: Settings | None = None
_cached_path: Path | None = None
_cached_mtime: float | None = None


class SettingsSaveError(OSError):
    """settings.json could not be written; the previous settings stay in effect."""


class SettingsConflictError(Exception):
    """The providers changed since the caller loaded them; nothing was saved."""


def _set_cache(settings: Settings | None, path: Path | None, mtime: float | None) -> None:
    """Cache a private copy of `settings` as the contents of `path` at modification time `mtime`."""
    global _cached_settings, _cached_path, _cached_mtime
    with _settings_lock:
        _cached_settings = copy.deepcopy(settings)
        _cached_path = path
        _cached_mtime = mtime


def clear_settings_cache() -> None:
    """Clears in-memory settings cache, forcing the next load_settings() to read from disk."""
    _set_cache(None, None, None)


def get_settings_file() -> Path:
    env_override = os.environ.get("VIDEO_DL_SETTINGS_FILE")
    if env_override:
        return Path(env_override)
    return Path(__file__).parent.parent / "settings.json"


DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads" / "VideoDL")

# Built-in Doodstream domains. Each also covers its subdomains. The Doodstream resolver
# (server/providers/doodstream.py) and the browser extension (DOODSTREAM_DOMAINS in extension/utils.js,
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
        "request_delay_ms": None,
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

# Codec (also the file extension) and bitrate (kbit/s) audio-only downloads are converted to.
AUDIO_CODEC = "mp3"
MP3_QUALITY_KBPS = 192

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


def clamp_concurrent_fragments(value: object, default: int = DEFAULT_CONCURRENT_FRAGMENTS) -> int:
    """Coerce a stored value to a fragment thread count, falling back to `default`."""
    return _clamp_int(value, MIN_CONCURRENT_FRAGMENTS, MAX_CONCURRENT_FRAGMENTS, default)


# Free space (MB) every download must leave in the download folder; 0 disables the reserve
# but downloads are still refused when their estimated size does not fit.
MIN_FREE_SPACE_MB = 0
MAX_FREE_SPACE_MB = 1024 * 1024
DEFAULT_MIN_FREE_SPACE_MB = 500


def clamp_min_free_space_mb(value: object, default: int = DEFAULT_MIN_FREE_SPACE_MB) -> int:
    """Coerce a stored free-space reserve to whole megabytes, falling back to `default`."""
    return _clamp_int(value, MIN_FREE_SPACE_MB, MAX_FREE_SPACE_MB, default)


def min_free_space_bytes(settings: Settings) -> int:
    """The configured free-space reserve in bytes."""
    return settings["min_free_space_mb"] * 1024 * 1024


def clamp_provider_fragments(value: object) -> int | None:
    """Coerce a provider's optional `max_fragments`; None means "inherit the global setting"."""
    if _coerce_int(value) is None:
        return None
    return clamp_concurrent_fragments(value)


# Least time between a provider's requests to one host (see server/ratelimit.py). Hosts that
# rate-limit per IP address count the requests of every download from it together.
MIN_REQUEST_DELAY_MS = 0
MAX_REQUEST_DELAY_MS = 10_000


def clamp_request_delay_ms(value: object) -> int | None:
    """Coerce a provider's optional `request_delay_ms`; None (or 0) sends requests unpaced."""
    if _coerce_int(value) is None:
        return None
    return _clamp_int(value, MIN_REQUEST_DELAY_MS, MAX_REQUEST_DELAY_MS, MIN_REQUEST_DELAY_MS) or None


def _provider_patterns(raw: object) -> list[str]:
    """Provider patterns as a list of non-blank strings; a string is split on commas."""
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _provider_id(raw_id: object, name: str) -> str:
    """The stored ID, else one from the name as providerId() in static/js/ui.js derives it; never blank."""
    pid = str(raw_id).strip().lower() if raw_id is not None else ""
    lowered = name.lower()
    return pid or re.sub(r"[^\w-]", "", lowered) or lowered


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
        "request_delay_ms": clamp_request_delay_ms(raw.get("request_delay_ms")),
    }


def normalize_providers(providers: list[Any]) -> list[ProviderConfig]:
    """Repair provider entries from a hand-edited settings.json or a settings update.

    Matching and the dispatcher rely on this shape. Entries without a usable name are dropped.
    """
    return [p for p in map(_normalize_provider, providers) if p is not None]


# Provider lookups read only the keys they need, so they also take a partial settings mapping.
def _configured_providers(settings: Mapping[str, Any]) -> list[Any]:
    """The settings' provider list; the built-in providers when it is missing or not a list."""
    providers = settings.get("providers")
    if not isinstance(providers, list):
        return DEFAULT_PROVIDERS
    return providers


def _provider_by_id(settings: Mapping[str, Any], provider_id: str | None) -> Mapping[str, Any] | None:
    """The configured provider with this id, or None for unconfigured hosts and a missing id."""
    if not provider_id:
        return None
    return next(
        (p for p in _configured_providers(settings) if isinstance(p, dict) and p.get("id") == provider_id),
        None,
    )


def resolve_fragment_limit(settings: Mapping[str, Any], provider_id: str | None) -> int:
    """Parallel fragment requests for a provider: its `max_fragments`, else the global setting."""
    provider = _provider_by_id(settings, provider_id)
    if provider is not None:
        override = clamp_provider_fragments(provider.get("max_fragments"))
        if override is not None:
            return override
    return clamp_concurrent_fragments(settings.get("concurrent_fragment_downloads"))


def resolve_request_delay(settings: Mapping[str, Any], provider_id: str | None) -> float:
    """Seconds between a provider's requests to one host; 0 for unconfigured hosts and no delay."""
    provider = _provider_by_id(settings, provider_id)
    delay_ms = clamp_request_delay_ms(provider.get("request_delay_ms")) if provider is not None else None
    return (delay_ms or 0) / 1000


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
    "deep_verify": False,
    "debug_logging": False,
    "redact_logs": False,
}


def _choice[T: str](value: object, choices: tuple[T, ...], default: T) -> T:
    """`value` if it is one of `choices`, else `default`."""
    return next((choice for choice in choices if choice == value), default)


def choose_output(quality: Quality | None, fmt: MediaFormat | None, settings: Settings) -> tuple[Quality, MediaFormat]:
    """The quality and format to download in, from a request's choices and the saved defaults.

    Audio is always saved as MP3 and MP3 is always audio, so either one means both. A default
    that contradicts an explicit choice of video gives way to it.
    """
    chosen = (quality, fmt) if quality or fmt else (settings["default_quality"], settings["default_format"])
    if "audio" in chosen or "mp3" in chosen:
        return "audio", "mp3"
    default_quality = settings["default_quality"] if settings["default_quality"] != "audio" else "best"
    default_format = settings["default_format"] if settings["default_format"] != "mp3" else "mp4"
    return quality or default_quality, fmt or default_format


def _legacy_tls_mode(stored: Mapping[str, Any]) -> TlsMode | None:
    """The tls_mode an older boolean (tls_verify, or the check_certificate alias) stands for.

    Only a real boolean counts: a malformed value such as null must not turn certificate
    checks off.
    """
    for key in ("tls_verify", "check_certificate"):
        value = stored.get(key)
        if isinstance(value, bool):
            return "auto" if value else "permissive"
    return None


def _settings_from_stored(stored: Mapping[str, Any], fallback: Settings = DEFAULT_SETTINGS) -> Settings:
    """Settings from a parsed settings.json or a settings update, repairing values the API rejects.

    Every missing or invalid value keeps its `fallback` value: the defaults for a settings.json,
    which can be edited by hand, so a bad value cannot crash the dispatcher or the settings
    endpoints; the current settings for an update. Keys Settings does not define (such as the
    obsolete "port" and "allowed_origins") are dropped, so the next save removes them.
    """
    download_dir = stored.get("download_dir")
    if isinstance(download_dir, str) and download_dir.strip():
        download_dir = effective_download_dir(download_dir)
    else:
        download_dir = fallback["download_dir"]

    # A missing or malformed list keeps the fallback; an explicitly empty list clears every provider.
    providers = stored.get("providers")
    if not isinstance(providers, list):
        providers = fallback["providers"]

    deep_verify = stored.get("deep_verify")
    if not isinstance(deep_verify, bool):
        deep_verify = fallback["deep_verify"]

    debug_logging = stored.get("debug_logging")
    if not isinstance(debug_logging, bool):
        debug_logging = fallback["debug_logging"]

    redact_logs = stored.get("redact_logs")
    if not isinstance(redact_logs, bool):
        redact_logs = fallback["redact_logs"]

    tls_mode = stored.get("tls_mode")
    if isinstance(tls_mode, str):
        tls_mode = tls_mode.strip().lower()

    return {
        "download_dir": download_dir,
        "max_concurrent": clamp_concurrency(stored.get("max_concurrent"), fallback["max_concurrent"]),
        "max_concurrent_per_provider": clamp_concurrency(
            stored.get("max_concurrent_per_provider"), fallback["max_concurrent_per_provider"]
        ),
        "providers": normalize_providers(providers),
        "default_quality": _choice(stored.get("default_quality"), VALID_QUALITIES, fallback["default_quality"]),
        "default_format": _choice(stored.get("default_format"), VALID_FORMATS, fallback["default_format"]),
        "tls_mode": _choice(tls_mode, VALID_TLS_MODES, _legacy_tls_mode(stored) or fallback["tls_mode"]),
        "concurrent_fragment_downloads": clamp_concurrent_fragments(
            stored.get("concurrent_fragment_downloads"), fallback["concurrent_fragment_downloads"]
        ),
        "min_free_space_mb": clamp_min_free_space_mb(stored.get("min_free_space_mb"), fallback["min_free_space_mb"]),
        "deep_verify": deep_verify,
        "debug_logging": debug_logging,
        "redact_logs": redact_logs,
    }


def _ensure_download_dir(download_dir: str) -> None:
    try:
        Path(download_dir).mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning("Could not create download directory %s: %s", download_dir, e)


def load_settings(force_reload: bool = False) -> Settings:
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
        _ensure_download_dir(settings["download_dir"])
        _set_cache(settings, settings_file, file_mtime)
        return copy.deepcopy(settings)


def save_settings(new_settings: Mapping[str, Any], expected_providers: list[Any] | None = None) -> Settings:
    """Apply a partial update and write it; invalid values keep the current setting.

    An update replaces the whole provider list. A caller that edited a list it loaded earlier
    passes that list as `expected_providers`, and SettingsConflictError is raised if the saved
    one has changed since, so the update cannot drop someone else's change.
    """
    with _settings_lock:
        current = load_settings()
        if expected_providers is not None and normalize_providers(expected_providers) != current["providers"]:
            raise SettingsConflictError("The providers changed since they were loaded")
        settings = _settings_from_stored(new_settings, fallback=current)
        _ensure_download_dir(settings["download_dir"])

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

        _set_cache(settings, settings_file, new_mtime)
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


def _find_provider(hosts: list[str], providers: list[Any]) -> dict[str, Any] | None:
    """Returns the first configured provider whose patterns match any of the hosts."""
    for p in providers:
        if not isinstance(p, dict):
            continue
        if any(host_matches_pattern(host, pattern) for pattern in p.get("patterns", []) for host in hosts):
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
    return _provider_limit(_provider_by_id(settings, provider_id), settings)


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

