import ipaddress
import re
import ssl
import urllib.error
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


_DEFAULT_PORTS = {"http": 80, "https": 443}


def url_origin(url: str | None) -> str | None:
    """
    The Origin a browser forms for an http(s) URL: lowercase scheme and host, the port only
    when it isn't the scheme's default, and never the URL's user name or password.
    None for anything else.
    """
    if not url or not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def fetch_site(url: str, initiator: str | None) -> str | None:
    """The Sec-Fetch-Site value a browser sends when a page at `initiator` requests `url`.

    None when either is not an http(s) address. "Same site" needs the same scheme too. It goes by
    registrable_domain, so two users of shared hosting (a.github.io, b.github.io) count as one site.
    """
    target, source = url_origin(url), url_origin(initiator)
    if not target or not source:
        return None
    if target == source:
        return "same-origin"
    a, b = urllib.parse.urlsplit(target), urllib.parse.urlsplit(source)
    same_site = a.scheme == b.scheme and registrable_domain(a.hostname) == registrable_domain(b.hostname)
    return "same-site" if same_site else "cross-site"


def is_domain_or_subdomain(hostname: str | None, domain: str) -> bool:
    """
    Checks if a hostname exactly matches a domain or is a valid subdomain of it.
    Prevents suffix injection attacks (e.g. evil-doodstream.com.attacker.net).
    """
    if not hostname or not domain:
        return False
    h = hostname.lower().strip().rstrip(".")  # "dood.to." is the same host as "dood.to"
    d = domain.lower().strip().lstrip(".").rstrip(".")
    if not h or not d:
        return False
    return h == d or h.endswith("." + d)


# Second-level labels that commonly sit under a two-letter country TLD (example.co.uk).
_COUNTRY_SECOND_LEVEL_LABELS = frozenset({"ac", "co", "com", "edu", "gov", "net", "or", "org"})


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def registrable_domain(hostname: str | None) -> str:
    """
    Returns the domain a hostname's site is registered under, e.g. "example.com" for
    "cdn.example.com" and "example.co.uk" for "www.example.co.uk". IP addresses and
    single-label hosts are returned as they are; "" for empty input.
    """
    if not hostname:
        return ""
    host = hostname.lower().strip().rstrip(".")
    if not host or _is_ip_address(host):
        return host
    labels = host.split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _COUNTRY_SECOND_LEVEL_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def site_label(hostname: str | None) -> str:
    """
    Returns the label that names the site a hostname belongs to, e.g. "example" for
    "cdn.example.com" and "www.example.co.uk". Labels further left are chosen by whoever
    owns that site, so "example.com.attacker.net" belongs to "attacker".
    Returns "" for IP addresses and empty input.
    """
    domain = registrable_domain(hostname)
    if not domain or _is_ip_address(domain):
        return ""
    return domain.split(".")[0]


def host_matches_pattern(hostname: str | None, pattern: str) -> bool:
    """
    Whether a provider pattern matches a hostname. "*dood.to*" matches dood.to and its
    subdomains; a pattern without a dot, such as "*dood*", matches by site name (see
    site_label), also as a prefix of three or more characters ("*dood*" matches
    doodstream.com). Labels left of the site name never count: they are chosen by
    whoever owns the site, so "dood.to.attacker.net" is not a dood site.
    """
    core = pattern.strip().lower().strip("*").lstrip(".").rstrip(".")
    if not hostname or not core:
        return False
    if is_domain_or_subdomain(hostname, core):
        return True
    if "." in core:
        return False
    label = site_label(hostname)
    return label == core or (len(core) >= 3 and label.startswith(core))


# Messages that name a certificate verification failure in any error.
_CERT_FAILURE_MARKERS = (
    "certificate verify failed",
    "certificate_verify_failed",
    "ssl: certificate",
    "certificateverifyerror",
)
# Certificate problems recognized only in errors already known to come from TLS or a URL fetch.
_CERT_DETAIL_MARKERS = ("self signed", "self-signed", "expired", "hostname mismatch")


def _mentions_any(err: object, markers: tuple[str, ...]) -> bool:
    text = str(err).lower()
    return any(marker in text for marker in markers)


def is_tls_cert_error(err: BaseException | None) -> bool:
    """Checks whether an exception represents an SSL/TLS certificate verification failure."""
    if err is None:
        return False
    if isinstance(err, ssl.SSLCertVerificationError):
        return True
    if isinstance(err, urllib.error.URLError):
        if isinstance(err.reason, BaseException) and is_tls_cert_error(err.reason):
            return True
        if _mentions_any(err.reason, _CERT_FAILURE_MARKERS + _CERT_DETAIL_MARKERS):
            return True
    if isinstance(err, ssl.SSLError) and _mentions_any(err, ("certificate", *_CERT_DETAIL_MARKERS)):
        return True
    return _mentions_any(err, _CERT_FAILURE_MARKERS)



# How much of a finished file is read to tell a media file from a text response.
MEDIA_SNIFF_BYTES = 4096
# Control bytes allowed in text: tab, newline, vertical tab, form feed, carriage return.
_TEXT_CONTROL_BYTES = frozenset(b"\t\n\x0b\x0c\r")


# How an HTML or XML page in a legacy (non-UTF-8) encoding still starts.
_MARKUP_STARTS = (b"<!doctype", b"<html", b"<head", b"<?xml")


def text_payload(head: bytes) -> str | None:
    """`head`, the start of a file or response, as text, or None if it is binary (media).

    Every audio and video container starts with binary headers within its first bytes, while
    the error pages and messages servers send instead of a stream ("File not found", HTML,
    JSON) are plain text. Empty data counts as text and returns "".
    """
    head = head[:MEDIA_SNIFF_BYTES]
    if any(b < 0x20 and b not in _TEXT_CONTROL_BYTES for b in head):
        return None
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError as err:
        # A multi-byte character cut off by the read limit still counts as text.
        if err.start >= len(head) - 3:
            return head[:err.start].decode("utf-8")
    if head.lstrip().lower().startswith(_MARKUP_STARTS):
        return head.decode("latin-1")
    return None


def read_text_payload(path: str | Path) -> str | None:
    """The start of a file that holds text rather than media, or None (see text_payload)."""
    with Path(path).open("rb") as f:
        return text_payload(f.read(MEDIA_SNIFF_BYTES))


# ISO media files name their brand right after "ftyp". Still images (HEIC, AVIF) use the same container.
_ISO_BRAND_EXTS = {b"qt  ": "mov", b"M4A ": "m4a", b"M4B ": "m4a"}
_ISO_IMAGE_BRANDS = frozenset({b"avif", b"avis", b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_CONTAINER_STARTS = (
    (re.compile(rb"\x47[\s\S]{187}\x47[\s\S]{187}\x47"), "ts"),
    # Blu-ray style: each packet follows a 4-byte timestamp.
    (re.compile(rb"[\s\S]{4}\x47[\s\S]{191}\x47[\s\S]{191}\x47"), "m2ts"),
    (re.compile(rb"\x1a\x45\xdf\xa3[\s\S]{0,64}?\x42\x82[\s\S]{1,8}?webm"), "webm"),
    (re.compile(rb"\x1a\x45\xdf\xa3[\s\S]{0,64}?\x42\x82[\s\S]{1,8}?matroska"), "mkv"),
    (re.compile(rb"RIFF[\s\S]{4}AVI "), "avi"),
    (re.compile(rb"FLV\x01"), "flv"),
    (re.compile(rb"\x30\x26\xb2\x75\x8e\x66\xcf\x11"), "wmv"),
    (re.compile(rb"\x00\x00\x01\xba"), "mpg"),
)


def media_container_ext(head: bytes) -> str | None:
    """The usual extension for the media container `head`, the start of a file, belongs to, or None."""
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        return None if brand in _ISO_IMAGE_BRANDS else _ISO_BRAND_EXTS.get(brand, "mp4")
    return next((ext for start, ext in _CONTAINER_STARTS if start.match(head)), None)


def read_media_container_ext(path: str | Path) -> str | None:
    """The extension that fits a file's content (see media_container_ext)."""
    with Path(path).open("rb") as f:
        return media_container_ext(f.read(MEDIA_SNIFF_BYTES))


# How files that servers send in place of a video start. JPEG's fourth byte is listed, because
# the first three alone are too likely in encrypted data.
_FOREIGN_STARTS = (
    (re.compile(rb"GIF8[79]a"), "GIF image"),
    (re.compile(rb"\x89PNG\r\n\x1a\n"), "PNG image"),
    (re.compile(rb"\xff\xd8\xff[\xdb\xe0-\xef\xfe]"), "JPEG image"),
    (re.compile(rb"RIFF[\s\S]{4}WEBP"), "WebP image"),
    (re.compile(rb"\x1f\x8b\x08[\x00-\x1f]"), "compressed file"),
)
_FOREIGN_START_BYTES = 12
# Three MPEG-TS packets in a row, or the box that starts an MP4 fragment or file.
_HIDDEN_MEDIA = re.compile(rb"\x47[\s\S]{187}\x47[\s\S]{187}\x47|ftyp|styp|moof")
_HIDDEN_MEDIA_BYTES = 2 * 188 + 1
_SCAN_CHUNK_BYTES = 256 * 1024


def _foreign_kind(head: bytes) -> str | None:
    return next((name for start, name in _FOREIGN_STARTS if start.match(head)), None)


def foreign_payload(data: bytes) -> str | None:
    """What `data` is ("GIF image") if it is a known kind of file other than media, else None.

    Some hosts put a small image in front of real video segments; those count as media.
    """
    kind = _foreign_kind(data)
    return None if kind is None or _HIDDEN_MEDIA.search(data) else kind


def read_foreign_payload(path: str | Path) -> str | None:
    """What a file is if it is not media (see foreign_payload). Holds only a part of it in memory."""
    with Path(path).open("rb") as f:
        window = f.read(_FOREIGN_START_BYTES)
        kind = _foreign_kind(window)
        if kind is None:
            return None
        while chunk := f.read(_SCAN_CHUNK_BYTES):
            # Keep enough of the last chunk to find a match that spans both.
            window = window[-(_HIDDEN_MEDIA_BYTES - 1):] + chunk
            if _HIDDEN_MEDIA.search(window):
                return None
    return kind
