import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

from yt_dlp.utils import expand_path, sanitize_path
from yt_dlp.utils.networking import std_headers

# Fallback User-Agent for requests that arrive without a captured one. yt-dlp keeps this
# on a recent Chrome release and setup.bat upgrades yt-dlp often, so it does not go stale.
FALLBACK_USER_AGENT: str = std_headers["User-Agent"]

# Subfolder of the download folder that holds unfinished files (.part, .ytdl, fragments,
# .f<format> streams and .temp merge outputs), so the download folder only shows finished files.
STAGING_DIR_NAME = ".streamdl-incomplete"

# Suffix yt-dlp gives each separately downloaded format stream of an output name, e.g.
# "name.f137", "name.fhls-720p" or "name.faudio-1". Cleanup and name picking must agree on it.
FORMAT_STREAM_SUFFIX = r"\.f(?:\d+|ba|bv|hls|dash|audio|video)[a-zA-Z0-9_-]*"


def effective_download_dir(folder: str) -> str:
    """The folder yt-dlp actually writes to when given `folder` as its "home" path.

    yt-dlp strips the path, expands `~` and environment variables, and, because the engine
    sets `windowsfilenames`, replaces characters such as `:` `?` `*` and trailing dots in
    folder names on every platform. Normalizing the setting with the same helpers keeps
    staging, cleanup, disk checks and the open-file checks on the folder yt-dlp uses.
    """
    return sanitize_path(expand_path(folder.strip()), force=True)


def staging_dir(download_dir: str) -> str:
    """Return the folder that holds a download folder's unfinished files."""
    return str(Path(download_dir) / STAGING_DIR_NAME)


def format_bytes(b: float | None) -> str:
    """Formats a byte value into human-readable representation (B, KB, MB, GB, TB, PB)."""
    if not b or b <= 0:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024.0:
            return f"{b:.1f} {unit}"
        b /= 1024.0
    return f"{b:.1f} PB"


def format_eta(seconds: float | None) -> str:
    """Formats remaining seconds into mm:ss or hh:mm:ss format."""
    if seconds is None or seconds < 0:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def sanitize_filename(title: str, max_length: int = 150) -> str:
    """Removes invalid characters for Windows and Unix filesystems, and truncates length."""
    if not title:
        return "video"
    # Remove Windows illegal characters: < > : " / \ | ? *
    cleaned = re.sub(r'[<>:"/\\|?*]', '', title)
    # Control characters (tabs, newlines, NUL) separate words, so they become spaces.
    cleaned = re.sub(r'[\x00-\x1f]', ' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip('. ')
    if not cleaned:
        return "video"
    return cleaned[:max_length].strip('. ')


def get_header(headers: Mapping[str, str] | None, name: str) -> str | None:
    """The first non-empty value of header `name`, matching the name case-insensitively."""
    wanted = name.lower()
    for key, value in (headers or {}).items():
        if key.lower() == wanted and value:
            return value
    return None


def is_generic_title(title: str | None) -> bool:
    """Checks whether the given title is generic or an uninformative placeholder."""
    if not title:
        return True
    t = title.strip().lower()
    if not t or not re.search(r'[\w]', t):
        return True
    base = t.rsplit(".", 1)[0] if "." in t else t
    generic_names = {
        "master", "index", "manifest", "playlist", "stream",
        "video", "fetching info...", "fetching info", "undefined", "unknown", "null",
        "remote_control", "remote control", "download", "player"
    }
    return t in generic_names or base in generic_names or t.startswith(("index-f", "master-"))


def title_stem(title: str | None) -> str | None:
    """The output filename stem a task title gives, or None when the title is a placeholder."""
    if not title or is_generic_title(title):
        return None
    stem = sanitize_filename(title)
    return None if is_generic_title(stem) else stem


def normalize_url(url: str) -> str:
    """Normalizes a URL for comparison: lowercases scheme and host, strips trailing slash from path."""
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urllib.parse.urlunparse((scheme, netloc, path, parsed.params, parsed.query, parsed.fragment))


def get_unique_base(
    download_dir: str | None,
    base_name: str,
    reserved_names: set[str] | None = None,
    max_length: int = 150,
) -> str:
    """
    Computes a collision-free base name using sanitize_filename.
    Checks against:
      1. Case-insensitive in-memory reserved names (from other active/queued tasks).
      2. Files and intermediate format streams in download_dir and its staging folder
         (case-insensitively).
    Guarantees the output length does not exceed max_length (preserving the counter suffix).
    Treats base_name as immutable, appending ' (1)', ' (2)', etc. upon collision without mutating title numbers.
    """
    clean_base = sanitize_filename(base_name, max_length=max_length)
    reserved_set = {r.lower() for r in reserved_names} if reserved_names else set()

    disk_entries: set[str] = set()
    if download_dir:
        for directory in (download_dir, staging_dir(download_dir)):
            try:
                disk_entries.update(f.name.lower() for f in Path(directory).iterdir())
            except OSError:
                continue

    def conflicts(candidate: str) -> bool:
        c_lower = candidate.lower()
        if c_lower in reserved_set:
            return True
        for f_lower in disk_entries:
            if f_lower == c_lower:
                return True
            # Strip fragment suffixes like -Frag0.part or .part-Frag0.part
            base_f = re.sub(r"-frag\d+.*$", "", f_lower, flags=re.IGNORECASE)
            # Strip by the last dot: a bare ".part" has no stem, so splitting it would loop forever.
            while base_f.endswith((".part", ".ytdl", ".temp")):
                base_f = base_f[: base_f.rfind(".")]
            stem = Path(base_f).stem
            # Merge and fixup outputs: name.temp.mp4
            stem = stem.removesuffix(".temp")
            if stem == c_lower:
                return True
            if re.fullmatch(re.escape(c_lower) + FORMAT_STREAM_SUFFIX, stem):
                return True
        return False

    if not conflicts(clean_base):
        return clean_base

    counter = 1
    while True:
        suffix = f" ({counter})"
        max_stem = max_length - len(suffix)
        trimmed_stem = clean_base[:max_stem].rstrip('. ')
        candidate = f"{trimmed_stem}{suffix}"
        if not conflicts(candidate):
            return candidate
        counter += 1


def is_valid_http_url(url: str | None) -> bool:
    """Validates that a URL is a non-empty string with an http or https scheme and network host."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)
    except (ValueError, AttributeError):
        return False
