import copy
import json
import logging
import os
import re
import threading
import urllib.parse
from pathlib import Path

from server.utils import is_domain_or_subdomain, site_label

logger = logging.getLogger("video_dl.config")

_settings_lock = threading.RLock()
_cached_settings: dict | None = None
_cached_path: Path | None = None
_cached_mtime: float | None = None
_cached_port_env: str | None = None


def clear_settings_cache() -> None:
    """Clears in-memory settings cache, forcing the next load_settings() to read from disk."""
    global _cached_settings, _cached_path, _cached_mtime, _cached_port_env
    with _settings_lock:
        _cached_settings = None
        _cached_path = None
        _cached_mtime = None
        _cached_port_env = None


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

# Default patterns name exact domains (each also matches its subdomains). Wildcards without
# a dot, such as *dood*, would also match unrelated sites whose name starts with that word,
# and matched hosts get the auto-mode TLS fallback, so add new mirror domains explicitly.
DEFAULT_PROVIDERS: list[dict] = [
    {
        "id": "doodstream",
        "name": "Doodstream",
        "patterns": [
            "*doodstream.com*",
            "*dood.cx*",
            "*dood.la*",
            "*dood.pm*",
            "*dood.re*",
            "*dood.sh*",
            "*dood.so*",
            "*dood.to*",
            "*dood.video*",
            "*dood.watch*",
            "*dood.wf*",
            "*dood.ws*",
            "*cloudatacdn.com*",
        ],
        "max_concurrent": 1
    },
    {
        "id": "lulustream",
        "name": "LuluStream",
        "patterns": ["*cdn-tnmr.org*", "*lulustream.com*", "*luluvdo.com*", "*luluvid.com*", "*lulu.st*"],
        "max_concurrent": 1
    }
]

DEFAULT_ALLOWED_ORIGIN_PATTERNS: list[str] = [
    r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    r"^chrome-extension://.*",
    r"^moz-extension://.*",
    r"^extension://.*",
]

# The server binds to loopback only; rejecting any other Host header blocks
# DNS-rebinding pages from gaining same-origin access to the API.
ALLOWED_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1")

VALID_TLS_MODES: tuple[str, ...] = ("auto", "strict", "permissive")

# Parallel fragment requests per HLS/DASH download (yt-dlp's concurrent_fragment_downloads).
# Defaults to 1 because many CDNs rate-limit bursts of fragment requests.
MIN_CONCURRENT_FRAGMENTS = 1
MAX_CONCURRENT_FRAGMENTS = 16
DEFAULT_CONCURRENT_FRAGMENTS = 1


def clamp_concurrent_fragments(value: object) -> int:
    """Coerce a stored value to a fragment thread count, falling back to the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return DEFAULT_CONCURRENT_FRAGMENTS
    try:
        count = int(value)
    except (ValueError, OverflowError):
        return DEFAULT_CONCURRENT_FRAGMENTS
    return max(MIN_CONCURRENT_FRAGMENTS, min(MAX_CONCURRENT_FRAGMENTS, count))


# Free space (MB) every download must leave in the download folder; 0 disables the reserve
# but downloads are still refused when their estimated size does not fit.
MIN_FREE_SPACE_MB = 0
MAX_FREE_SPACE_MB = 1024 * 1024
DEFAULT_MIN_FREE_SPACE_MB = 500


def clamp_min_free_space_mb(value: object) -> int:
    """Coerce a stored free-space reserve to whole megabytes, falling back to the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return DEFAULT_MIN_FREE_SPACE_MB
    try:
        mb = int(value)
    except (ValueError, OverflowError):
        return DEFAULT_MIN_FREE_SPACE_MB
    return max(MIN_FREE_SPACE_MB, min(MAX_FREE_SPACE_MB, mb))


def min_free_space_bytes(settings: dict) -> int:
    """The configured free-space reserve in bytes."""
    return clamp_min_free_space_mb(settings.get("min_free_space_mb")) * 1024 * 1024


def clamp_provider_fragments(value: object) -> int | None:
    """Coerce a provider's optional `max_fragments`; None means "inherit the global setting"."""
    if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        int(value)
    except (ValueError, OverflowError):
        return None
    return clamp_concurrent_fragments(value)


def resolve_fragment_limit(settings: dict, provider_id: str | None) -> int:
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


DEFAULT_SETTINGS = {
    "download_dir": DEFAULT_DOWNLOAD_DIR,
    "max_concurrent": 3,
    "max_concurrent_per_provider": 1,
    "providers": DEFAULT_PROVIDERS,
    "default_quality": "best",
    "default_format": "mp4",
    "port": 7921,
    "tls_mode": "auto",
    "concurrent_fragment_downloads": DEFAULT_CONCURRENT_FRAGMENTS,
    "min_free_space_mb": DEFAULT_MIN_FREE_SPACE_MB,
}


def load_settings(force_reload: bool = False) -> dict:
    global _cached_settings, _cached_path, _cached_mtime, _cached_port_env
    with _settings_lock:
        settings_file = get_settings_file()
        current_port_env = os.environ.get("VIDEO_DL_PORT")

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
            and _cached_port_env == current_port_env
        ):
            return copy.deepcopy(_cached_settings)

        settings = dict(DEFAULT_SETTINGS)
        # Deep copy default providers
        settings["providers"] = [dict(p) for p in DEFAULT_PROVIDERS]

        if file_exists:
            try:
                with open(settings_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    settings.update(data)
            except (OSError, json.JSONDecodeError) as e:
                logger.error(f"Error loading settings: {e}")

        # Environment port override
        if current_port_env is not None:
            try:
                settings["port"] = int(current_port_env)
            except (ValueError, TypeError):
                pass

        # Ensure providers list exists and is well-formed (preserves explicitly configured empty list)
        if settings.get("providers") is None or not isinstance(settings.get("providers"), list):
            settings["providers"] = [dict(p) for p in DEFAULT_PROVIDERS]
        if "max_concurrent_per_provider" not in settings:
            settings["max_concurrent_per_provider"] = 1
        # Legacy key: CORS origins are fixed (DEFAULT_ALLOWED_ORIGIN_PATTERNS), so drop any
        # saved value instead of keeping a setting that has no effect.
        settings.pop("allowed_origins", None)

        # Ensure download directory exists
        download_dir = settings.get("download_dir")
        if isinstance(download_dir, str):
            try:
                os.makedirs(download_dir, exist_ok=True)
            except OSError as e:
                logger.warning(f"Could not create download directory {download_dir}: {e}")

        # Validate tls_mode
        raw_tls_mode = settings.get("tls_mode")
        if raw_tls_mode not in VALID_TLS_MODES:
            raw_tls_verify = settings.get("tls_verify")
            if isinstance(raw_tls_verify, bool):
                settings["tls_mode"] = "auto" if raw_tls_verify else "permissive"
            else:
                settings["tls_mode"] = "auto"

        settings["concurrent_fragment_downloads"] = clamp_concurrent_fragments(
            settings.get("concurrent_fragment_downloads")
        )
        settings["min_free_space_mb"] = clamp_min_free_space_mb(settings.get("min_free_space_mb"))
        for p in settings["providers"]:
            if isinstance(p, dict) and "max_fragments" in p:
                p["max_fragments"] = clamp_provider_fragments(p["max_fragments"])

        _cached_settings = copy.deepcopy(settings)
        _cached_path = settings_file
        _cached_mtime = file_mtime
        _cached_port_env = current_port_env

        return copy.deepcopy(settings)


def save_settings(new_settings: dict) -> dict:
    global _cached_settings, _cached_path, _cached_mtime, _cached_port_env
    with _settings_lock:
        settings = load_settings()
        for k in ["download_dir", "max_concurrent", "max_concurrent_per_provider", "default_quality", "default_format", "port"]:
            if k in new_settings:
                val = new_settings[k]
                if k in ["max_concurrent", "max_concurrent_per_provider"]:
                    try:
                        val = max(1, min(10, int(val)))
                    except (ValueError, TypeError):
                        continue
                elif k == "download_dir":
                    val = str(val).strip()
                    if not val:
                        continue
                    try:
                        os.makedirs(val, exist_ok=True)
                    except OSError as e:
                        logger.warning(f"Could not create download directory {val}: {e}")
                settings[k] = val

        if "tls_mode" in new_settings:
            mode_val = str(new_settings["tls_mode"]).strip().lower()
            if mode_val in VALID_TLS_MODES:
                settings["tls_mode"] = mode_val
            else:
                settings["tls_mode"] = "auto"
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

        if "providers" in new_settings and isinstance(new_settings["providers"], list):
            cleaned_providers = []
            for p in new_settings["providers"]:
                if not isinstance(p, dict):
                    continue
                name = str(p.get("name", "")).strip()
                if not name:
                    continue
                pid = str(p.get("id", "")).strip().lower() or re.sub(r'[^a-zA-Z0-9_-]', '', name.lower())
                raw_patterns = p.get("patterns", [])
                if isinstance(raw_patterns, str):
                    patterns = [x.strip() for x in raw_patterns.split(",") if x.strip()]
                elif isinstance(raw_patterns, list):
                    patterns = [str(x).strip() for x in raw_patterns if str(x).strip()]
                else:
                    patterns = []

                max_c = p.get("max_concurrent")
                if max_c is not None:
                    try:
                        max_c = max(1, min(10, int(max_c)))
                    except (ValueError, TypeError):
                        max_c = settings.get("max_concurrent_per_provider", 1)
                else:
                    max_c = settings.get("max_concurrent_per_provider", 1)

                cleaned_providers.append({
                    "id": pid,
                    "name": name,
                    "patterns": patterns,
                    "max_concurrent": max_c,
                    "max_fragments": clamp_provider_fragments(p.get("max_fragments")),
                })
            # Always assign cleaned_providers if "providers" is in new_settings, allowing clearance to []
            settings["providers"] = cleaned_providers

        settings_file = get_settings_file()
        temp_file = settings_file.parent / f".{settings_file.name}.{os.getpid()}_{threading.get_ident()}.tmp"
        try:
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
            os.replace(temp_file, settings_file)
            new_mtime = settings_file.stat().st_mtime
        except OSError as e:
            logger.error(f"Error saving settings: {e}")
            new_mtime = None
            if temp_file.exists():
                try:
                    temp_file.unlink()
                except OSError:
                    pass

        settings["concurrent_fragment_downloads"] = clamp_concurrent_fragments(
            settings.get("concurrent_fragment_downloads")
        )

        _cached_settings = copy.deepcopy(settings)
        _cached_path = settings_file
        _cached_mtime = new_mtime
        _cached_port_env = os.environ.get("VIDEO_DL_PORT")

        return copy.deepcopy(settings)


def match_provider(url: str, referer: str | None = None, settings: dict | None = None) -> tuple[str, str, int]:
    """
    Matches a URL and referer against configured providers using exact suffix matching.
    Returns (provider_id, provider_name, provider_concurrency_limit).
    """
    if settings is None:
        settings = load_settings()

    default_limit = settings.get("max_concurrent_per_provider", 1)
    providers = settings.get("providers")
    if providers is None or not isinstance(providers, list):
        providers = DEFAULT_PROVIDERS

    candidates: list[str] = []
    if url:
        candidates.append(url)
    if referer:
        candidates.append(referer)

    # Extract hostnames for each candidate
    candidate_hosts: list[str] = []
    for c in candidates:
        try:
            parsed = urllib.parse.urlparse(c)
            host = (parsed.hostname or parsed.netloc.split(":")[0]).lower()
            if host:
                candidate_hosts.append(host)
        except (ValueError, AttributeError):
            pass

    for p in providers:
        p_patterns = p.get("patterns", [])
        for pattern in p_patterns:
            pat = pattern.strip().lower()
            if not pat:
                continue

            core_domain = pat.strip("*").lstrip(".").rstrip(".")
            for host in candidate_hosts:
                # 1. Exact domain or subdomain match (e.g. doodstream.com, cloudatacdn.com)
                if core_domain and is_domain_or_subdomain(host, core_domain):
                    limit = p.get("max_concurrent") or default_limit
                    return p.get("id", "provider"), p.get("name", "Provider"), limit

                # 2. Site-name matching for non-dotted wildcard patterns (e.g. "*dood*" matches
                # dood.to, cdn.dood.re and doodstream.com). Only the site's own label counts:
                # labels to its left are chosen by the site owner (dood.to.attacker.net).
                if core_domain and "." not in core_domain:
                    label = site_label(host)
                    if label == core_domain or (len(core_domain) >= 3 and label.startswith(core_domain)):
                        limit = p.get("max_concurrent") or default_limit
                        return p.get("id", "provider"), p.get("name", "Provider"), limit

    # Fallback: extract root domain from candidate hosts
    domain = "Direct"
    for host in candidate_hosts:
        parts = host.split(".")
        if len(parts) >= 2:
            domain = ".".join(parts[-2:])
        else:
            domain = host
        break

    return domain.lower(), domain, default_limit

