"""Optional redaction of the console log, so it can be shared without editing it by hand.

Works on finished log lines (see PrivateLogFormatter), so tracebacks and other libraries' output
are covered too. Hosts, IDs, titles and file names become aliases such as "site-3fa2c1". A value
keeps its alias until the server restarts, so lines can still be compared with each other.

URLs and paths are recognised by their form. Titles, file names, provider names and hosts outside
a URL are not, so the code that learns one reports it here (see remember_task and remember_file).
yt-dlp's video IDs are recognised by where it prints them, and reported once it has returned them.

The latest lines are also kept in memory, always redacted, so a problem that already happened can
be shared whether or not the console was being redacted (see recent_log).
"""

import hashlib
import hmac
import logging
import re
import secrets
import threading
import urllib.parse
from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, override
from weakref import WeakKeyDictionary

from server.diagnostics import strip_terminal_codes
from server.hosts import registrable_domain, site_label
from server.utils import is_generic_title

logger = logging.getLogger("video_dl.log_privacy")

# Aliases are keyed with a value that is never logged, so they cannot be reversed by guessing.
_KEY = secrets.token_bytes(16)
# How many names no listed task owns are looked for in each line; the least recently seen are dropped.
_MAX_NAMES = 500
_MIN_NAME_LENGTH = 3
# How many log records recent_log goes back; debug logging writes several for each request.
_MAX_RECENT = 5000
# Site names and IDs are taken from addresses rather than given by anyone, so short ones,
# which could match ordinary words, are left alone.
_MIN_ID_LENGTH = 5
_MIN_SITE_LENGTH = 4

# Names that are also ordinary words of the log.
_LOG_WORDS = frozenset({
    "debug", "download", "error", "file", "generic", "http", "https", "info", "python", "server",
    "stream", "task", "video", "warning", "yt-dlp",
})

_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_URL_END = re.compile(r"[.,;:!?)\]}]+$")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# yt-dlp's own links, such as the one it asks bugs to be reported at.
_PUBLIC_URL = re.compile(r"https://github\.com/yt-dlp/", re.IGNORECASE)

# The video ID in yt-dlp's "[site] ID: message", which it prints before anyone can report the ID
# here, and which can be too short to look for elsewhere. The other words it and the server print
# in that place are left out: log levels, "[debug] Encodings:", "[ExtractAudio] Destination:".
_PRINTED_ID = re.compile(
    r"\[(?!(?:debug|download|DEBUG|INFO|WARNING|ERROR|CRITICAL)\])[\w:.+-]+\] (?!Destination:)((?:(?!://)\S)+?): "
)

_EXTENSION = re.compile(r"\.[a-z][a-z0-9]{1,4}$", re.IGNORECASE)
# Path parts that say how a stream is served, not which one it is: "hls2", "master",
# "index-v1-a1", "seg-12-v1-a1", "720p", and page words such as "embed".
_PLAIN_SEGMENT = re.compile(
    r"(?:[a-z]{1,2}|\d{1,2}|\d{3,4}p|api|dl|embed|file|files|get_file|media|player|stream|video|videos|watch"
    r"|(?:audio|chunk|chunklist|dash|encryption|frag|fragment|hls|index|init|key|manifest|master|playlist"
    r"|seg|segment|tracks)\d*(?:[-_](?:[a-z]\d{0,3}|\d{1,6}|\d{3,4}p))*)",
    re.IGNORECASE,
)

# Reentrant: a line is redacted and stored in one step (see PrivateLogFormatter).
_lock = threading.RLock()
_enabled = False
# Lowercase text to replace -> what replaces it.
_names: OrderedDict[str, str] = OrderedDict()
# The names each task can still be logged by, kept for as long as the task itself exists.
_task_names: WeakKeyDictionary[object, dict[str, str]] = WeakKeyDictionary()
_paths: dict[str, str] = {}
# The latest log records, already redacted.
_recent: deque[str] = deque(maxlen=_MAX_RECENT)


def apply_log_redaction(enabled: bool, download_dir: str) -> None:
    """Follow the redact_logs setting from the next log line on; names are remembered either way."""
    global _enabled
    with _lock:
        for path, alias in ((str(Path.home()), "~"), (download_dir, "<download folder>")):
            if len(path) > _MIN_NAME_LENGTH:
                _paths[path.lower()] = alias
                # As a Windows path appears inside a quoted list or dict.
                _paths[path.lower().replace("\\", "\\\\")] = alias
    if enabled != _enabled:
        _enabled = enabled
        logger.info("Log redaction %s", "enabled" if enabled else "disabled")


def _alias(kind: str, value: str) -> str:
    return f"{kind}-{hmac.new(_KEY, value.lower().encode(errors='replace'), hashlib.sha256).hexdigest()[:6]}"


def _remember(text: str, alias: str, task: object = None) -> None:
    text = text.lower()
    if text in _LOG_WORDS:
        return
    with _lock:
        if task is not None:
            _task_names.setdefault(task, {})[text] = alias
        # Also kept here, for lines logged after the task was removed from the list.
        _names[text] = alias
        _names.move_to_end(text)
        dropped: dict[str, str] = {}
        while len(_names) > _MAX_NAMES:
            name, replacement = _names.popitem(last=False)
            dropped[name] = replacement
        if dropped:
            # recent_log can no longer apply these to lines logged before they were learned.
            for i, line in enumerate(_recent):
                redacted = _replace_names(line, dropped)
                if redacted != line:
                    _recent[i] = redacted


def _remember_name(kind: str, name: str | None, task: object) -> None:
    # The log collapses whitespace.
    name = " ".join((name or "").split())
    if len(name) >= _MIN_NAME_LENGTH and not is_generic_title(name):
        _remember(name, _alias(kind, name), task)


def _host_alias(host: str, task: object = None) -> str:
    """The alias of a URL's host, which is remembered for lines that name it without a URL."""
    host = host.lower().rstrip(".")
    if host in _LOCAL_HOSTS:
        return host
    domain = registrable_domain(host)
    label = site_label(host)
    alias = _alias("site" if label else "ip", domain)
    if len(label) >= _MIN_SITE_LENGTH:
        _remember(label, alias, task)
    _remember(domain, alias, task)
    if host != domain:
        alias = f"{_alias('sub', host.removesuffix(domain))}.{alias}"
        _remember(host, alias, task)
    return alias


def _split_extension(segment: str) -> tuple[str, str]:
    match = _EXTENSION.search(segment)
    return (segment[: match.start()], match.group()) if match else (segment, "")


def _segment_alias(segment: str) -> str:
    stem, extension = _split_extension(segment)
    if not stem or _PLAIN_SEGMENT.fullmatch(stem):
        return segment
    return _alias("id", stem) + extension


def _redact_url(match: re.Match[str]) -> str:
    text = match.group()
    if _PUBLIC_URL.match(text):
        # Readable, but a query or fragment can still hold something private.
        return re.sub(r"[?#].*", "?<redacted>", text)
    end = _URL_END.search(text)
    tail = end.group() if end else ""
    try:
        parts = urllib.parse.urlsplit(text.removesuffix(tail))
        host, port = parts.hostname, parts.port
    except ValueError:
        return "<invalid URL>"
    if not host:
        return "<invalid URL>"
    path = "/".join(_segment_alias(segment) for segment in parts.path.split("/"))
    query = "?<redacted>" if parts.query else ""
    return f"{parts.scheme}://{_host_alias(host)}{f':{port}' if port else ''}{path}{query}{tail}"


def _known_names() -> dict[str, str]:
    """A copy of all text to replace, which stays complete when names are dropped meanwhile.

    Call with _lock held.
    """
    known: dict[str, str] = {}
    for names in (*_task_names.values(), _names, _paths):
        known.update(names)
    return known


def _replace_names(text: str, known: Mapping[str, str]) -> str:
    lowered = text.lower()
    found = {name: alias for name, alias in known.items() if name in lowered}
    if not found:
        return text
    # Longest first: a file name before the title it starts with, a folder before its parent.
    pattern = "|".join(re.escape(name) for name in sorted(found, key=len, reverse=True))
    # A character whose lowercase form differs from what re matched has no entry of its own.
    return re.sub(
        rf"(?<!\w)(?:{pattern})(?!\w)", lambda m: found.get(m.group().lower(), "<redacted>"), text, flags=re.IGNORECASE,
    )


def redact_line(text: str) -> str:
    """The log text with URLs, known names and personal folders replaced by aliases."""
    with _lock:
        known = _known_names()
    # Aliased first, so a host named earlier in the text than its URL is known too.
    aliased = [(match.span(1), _segment_alias(match.group(1))) for match in _PRINTED_ID.finditer(text)]
    for match in _URL.finditer(text):
        aliased.append((match.span(), _redact_url(match)))
        # Added to the names from before, which this URL's own names can have pushed out.
        with _lock:
            known.update(_known_names())
    result: list[str] = []
    position = 0
    for (start, end), alias in sorted(aliased):
        result += [_replace_names(text[position:start], known), alias]
        position = end
    return "".join([*result, _replace_names(text[position:], known)])


def remember_title(task: object, title: str | None) -> None:
    _remember_name("title", title, task)


def _remember_ids(task: object, values: Iterable[str]) -> None:
    for value in values:
        # Short numbers are more likely sizes or counts.
        if len(value) >= _MIN_ID_LENGTH + value.isdigit() and not _PLAIN_SEGMENT.fullmatch(value):
            _remember(value, _alias("id", value), task)


def remember_extracted_ids(task: object, info: Mapping[str, Any]) -> None:
    """Remember the IDs yt-dlp found, which can be a part of the link's path or not in it at all."""
    _remember_ids(task, [value for key in ("id", "display_id") if isinstance(value := info.get(key), str)])


def remember_provider(task: object, name: str | None) -> None:
    _remember_name("provider", name, task)


def remember_file(task: object, path: str) -> None:
    """Remember a download's file name; its partial and temporary files start with the same one."""
    _remember_name("file", Path(path).stem, task)


def remember_task(task: object, url: str, title: str | None, provider: str | None) -> None:
    """Remember what a task's log lines can name: its title, provider, host and the IDs in its URL."""
    host: str | None = None
    values: list[str] = []
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        values += [value for _, value in urllib.parse.parse_qsl(parts.query)]
        values += [_split_extension(segment)[0] for segment in parts.path.split("/")]
    except ValueError:
        logger.debug("Could not read a task's address to redact it")
    # yt-dlp logs a video's ID on its own.
    _remember_ids(task, values)
    # Later entries win: a provider or title that equals the site's name keeps its own alias.
    if host:
        _host_alias(host, task)
    remember_provider(task, provider)
    remember_title(task, title)


class PrivateLogFormatter(logging.Formatter):
    """Formats with another formatter, then redacts the result while redaction is enabled.

    Every record is redacted for recent_log, even while the console shows it as it is: by the
    time someone asks for the log, the names of removed tasks may have been dropped.
    """

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    @override
    def format(self, record: logging.LogRecord) -> str:
        text = self.inner.format(record)
        # In one step, so no name can be learned and dropped again before the line is stored.
        with _lock:
            redacted = redact_line(text)
            # uvicorn colors its lines on a terminal.
            _recent.append(strip_terminal_codes(redacted))
        return redacted if _enabled else text


def recent_log() -> str:
    """The latest log lines, redacted whatever the redact_logs setting says."""
    with _lock:
        lines = list(_recent)
        # Copied together with the lines, as names can be dropped while these are redacted.
        known = _known_names()
    # Again, for names that were only learned after the line was logged.
    return "".join(f"{_replace_names(line, known)}\n" for line in lines)


def redact_handlers(*names: str) -> None:
    """Route every handler of the named loggers through PrivateLogFormatter."""
    for name in names:
        for handler in logging.getLogger(name).handlers:
            if not isinstance(handler.formatter, PrivateLogFormatter):
                handler.setFormatter(PrivateLogFormatter(handler.formatter or logging.Formatter()))
