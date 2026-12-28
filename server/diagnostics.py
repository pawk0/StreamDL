"""Redacted download diagnostics shared by the engine and compatibility shims."""

import logging
import os
import re
import urllib.parse
from collections.abc import Iterable, Mapping
from http.cookiejar import Cookie

logger = logging.getLogger("video_dl.http")

# Every server logger is a child of this one, so its level switches debug output for all of them.
_SERVER_LOGGER = "video_dl"


def debug_forced() -> bool:
    """Whether VIDEO_DL_DEBUG keeps debug logging on, whatever the debug_logging setting says."""
    return os.environ.get("VIDEO_DL_DEBUG", "").lower() in {"1", "true", "yes"}


def apply_debug_logging(enabled: bool) -> None:
    """Set the server's log level from the debug_logging setting, or VIDEO_DL_DEBUG when it is set.

    Takes effect for the next log record; downloads already running keep the yt-dlp verbosity
    they started with (see verbose_ytdlp).
    """
    server_logger = logging.getLogger(_SERVER_LOGGER)
    level = logging.DEBUG if enabled or debug_forced() else logging.INFO
    previous = server_logger.level
    if previous == level:
        return
    server_logger.setLevel(level)
    # Only a switch while the server runs is news; the first call just sets the startup level.
    if previous != logging.NOTSET:
        server_logger.info("Debug logging %s", "enabled" if level == logging.DEBUG else "disabled")


def verbose_ytdlp() -> bool:
    """Whether yt-dlp should produce verbose output: only when its debug records are logged."""
    return logger.isEnabledFor(logging.DEBUG)


def redact_url(url: str) -> str:
    """The URL without its credentials, query values and fragment.

    A query is replaced by a marker, not dropped: whether a signed link still had one matters
    when a site refuses it.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.netloc.rsplit("@", 1)[-1]
        query = "<redacted>" if parsed.query else ""
        return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, query, ""))
    except ValueError:
        return "<invalid URL>"


def redact_message(message: str) -> str:
    # External downloader command lines may serialize cookies and arbitrary headers.
    if re.search(r"(?:^|\s)-(?:headers|cookies)\b", message):
        return "External downloader command: <HTTP arguments redacted>"
    # Verbose yt-dlp dumps its options, request headers included; the engine logs a redacted summary.
    if message.startswith("[debug] params: "):
        return "[debug] params: <redacted; see the task's effective headers>"
    # yt-dlp also includes query strings in bare extractor IDs, without a URL scheme.
    # The marker of a URL that was already redacted is matched too, so it stays as it is.
    message = re.sub(r"https?://[^\s<>\"']+(?:(?<=\?)<redacted>)?", lambda m: redact_url(m.group()), message)
    return re.sub(r"\?[^\s\]\)\"']+", "?<redacted>", message)


def summarize_headers(headers: Mapping[str, str]) -> dict[str, str]:
    visible = {
        "user-agent", "accept", "accept-language", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-site",
        "server", "content-type", "retry-after",
    }
    result = {}
    for name, value in headers.items():
        key = name.lower()
        if key in {"referer", "origin", "location"}:
            result[name] = redact_url(value)
        elif key in visible:
            result[name] = value
        else:
            result[name] = "<present>" if value else "<empty>"
    return result


# Characters a cookie name may show in a log line; anything else becomes "?".
_COOKIE_NAME_UNSAFE = re.compile(r"[^\x21-\x7e]")
_COOKIE_NAME_MAX = 64


def summarize_cookies(cookies: Iterable[Cookie], now: float) -> str:
    """The names of the cookies a request sends, with each one's remaining lifetime; never values.

    Shows whether short-lived session cookies (such as an anti-bot service's) were still sent,
    e.g. "[__ddg1_ 31535999s, __ddg8_ 412s, sid session]".
    """
    parts = []
    for cookie in sorted(cookies, key=lambda c: c.name):
        name = _COOKIE_NAME_UNSAFE.sub("?", cookie.name[:_COOKIE_NAME_MAX])
        lifetime = "session" if cookie.expires is None else f"{max(int(cookie.expires - now), 0)}s"
        parts.append(f"{name} {lifetime}")
    return f"[{', '.join(parts)}]"


# yt-dlp reports retry exhaustion through error() before raising; the engine decides the outcome.
_RETRIES_EXHAUSTED = re.compile(r"\[download\] Got error: .*Giving up after \d+ retries", re.DOTALL)


# ANSI escape sequences: CSI (colors, cursor moves) and OSC (window titles, hyperlinks).
_TERMINAL_CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")


def strip_terminal_codes(message: str) -> str:
    """The message without terminal escape sequences, such as yt-dlp's colored "ERROR:"."""
    return _TERMINAL_CODES.sub("", message)


def console_safe(message: str) -> str:
    # yt-dlp embeds "\r" in some errors, which would overwrite the log prefix on a console.
    return " ".join(redact_message(strip_terminal_codes(message)).split())


class YtdlpLogger:
    def __init__(self, task_id: str):
        self.task_id = task_id

    def debug(self, message: str) -> None:
        # yt-dlp sends both routine output and verbose diagnostics through debug().
        logger.debug("Task %s yt-dlp: %s", self.task_id, console_safe(message))

    def warning(self, message: str) -> None:
        logger.warning("Task %s yt-dlp: %s", self.task_id, console_safe(message))

    def error(self, message: str) -> None:
        # yt-dlp's deprecated_feature() sends the same notice to warning() and then error().
        # Retry exhaustion is re-raised, and the engine logs a resume warning or the task failure.
        if message.startswith("Deprecated Feature:") or _RETRIES_EXHAUSTED.search(message):
            logger.debug("Task %s yt-dlp: %s", self.task_id, console_safe(message))
            return
        logger.error("Task %s yt-dlp: %s", self.task_id, console_safe(message))
