"""The yt-dlp options a task runs with, and the YoutubeDL made from them."""

import http.cookiejar
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, cast

import yt_dlp
from yt_dlp.cookies import LenientSimpleCookie

from server.config import (
    AUDIO_CODEC,
    MP3_QUALITY_KBPS,
    Settings,
    clamp_concurrent_fragments,
    load_settings,
    resolve_fragment_limit,
    resolve_request_delay,
)
from server.diagnostics import YtdlpLogger, verbose_ytdlp
from server.patches import apply_ytdlp_patches
from server.patches.stream_guard import FINISHED_STREAMS_PARAM
from server.ratelimit import REQUEST_GATE_PARAM, RequestGate
from server.task import DownloadTask, raise_if_interrupted
from server.utils import FALLBACK_USER_AGENT, STAGING_DIR_NAME, get_header, title_stem, url_origin

# Apply yt-dlp compatibility patches immediately on module load
apply_ytdlp_patches()

DEFAULT_HTTP_HEADERS: dict[str, str] = {
    "User-Agent": FALLBACK_USER_AGENT,
    "Accept": "*/*",
    # Override yt-dlp's language default for media requests without a captured value.
    "Accept-Language": "",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    # Corrected for each request by patch_http_headers when the Origin or Referer shows otherwise.
    "Sec-Fetch-Site": "cross-site",
}

# Resolution caps for the capped video quality presets; any other video quality means "best".
MAX_RESOLUTION_BY_QUALITY: dict[str, int] = {
    "2160p": 2160, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480,
}

# yt-dlp's CLI defaults to 10 retries, but the embedded API defaults to 0, so a
# single dropped connection would abort a large download instead of resuming it.
DOWNLOAD_RETRIES = 10
MAX_RETRY_SLEEP_SECONDS = 30.0
# Retries for a file another program holds open, such as a virus scanner on Windows. With
# file_access_backoff they wait about 3 seconds in total.
FILE_ACCESS_RETRIES = 5


def retry_backoff(n: int) -> float:
    """Exponential backoff for the n-th (0-based) retry, capped at MAX_RETRY_SLEEP_SECONDS."""
    return min(float(2 ** n), MAX_RETRY_SLEEP_SECONDS)


def file_access_backoff(n: int) -> float:
    """Seconds before the n-th (0-based) retry at opening, renaming or removing a file in use."""
    return 0.1 * float(2 ** n)


def scope_cookie_header(cookiejar: http.cookiejar.CookieJar, cookie_header: str | None, url: str) -> int:
    """
    Load a captured Cookie header into yt-dlp's cookie jar, scoped to the download URL's host.

    yt-dlp deprecates cookies passed through ``http_headers`` and logs a warning for each one,
    then applies the same host scoping itself. Loading the jar directly keeps the cookies on the
    wire unchanged for that host (and its subdomains) without the deprecation noise.
    Returns the number of cookies loaded.
    """
    if not cookie_header:
        return 0
    try:
        hostname = urllib.parse.urlsplit(url).hostname
    except ValueError:
        hostname = None
    if not hostname:
        return 0

    count = 0
    for morsel in LenientSimpleCookie(cookie_header).values():
        cookiejar.set_cookie(http.cookiejar.Cookie(
            version=0, name=morsel.key, value=morsel.value, port=None, port_specified=False,
            domain=f".{hostname}", domain_specified=True, domain_initial_dot=True,
            path="/", path_specified=False, secure=False, expires=None, discard=True,
            comment=None, comment_url=None, rest={},
        ))
        count += 1
    return count


def build_ydl_options(
    task: DownloadTask,
    download_dir: str,
    progress_hook: Callable[[dict[str, Any]], None],
    postprocessor_hook: Callable[[dict[str, Any]], None],
    custom_headers: dict[str, str] | None = None,
    tls_mode: str | None = None,
    concurrent_fragments: int | None = None,
) -> dict[str, Any]:
    """Builds yt-dlp configuration options based on task quality, target format, TLS policy
    and the number of parallel HLS/DASH fragment requests."""
    clean_base = title_stem(task.title)

    # Relative to paths["home"]: an absolute template would make yt-dlp ignore the staging folder.
    out_template = f"{clean_base}.%(ext)s" if clean_base else "%(title).150s.%(ext)s"

    if tls_mode is None or concurrent_fragments is None:
        settings = load_settings()
        if tls_mode is None:
            tls_mode = settings["tls_mode"]
        if concurrent_fragments is None:
            concurrent_fragments = settings["concurrent_fragment_downloads"]
    concurrent_fragments = clamp_concurrent_fragments(concurrent_fragments)
    nocheckcertificate = (tls_mode == "permissive")

    ydl_opts: dict[str, Any] = {
        "outtmpl": task.output_template or out_template,
        # Unfinished files stay in the staging folder; yt-dlp moves the finished file into
        # the download folder in one rename (same drive), so it never shows half-written files.
        "paths": {"home": download_dir, "temp": STAGING_DIR_NAME},
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "quiet": True,
        "no_warnings": True,
        # yt-dlp colors its "ERROR:" prefix when the console supports it, and that prefix is
        # part of the raised error's text, which the dashboard shows.
        "color": "never",
        # Also sanitizes paths["home"]; effective_download_dir (server/utils.py) mirrors it.
        "windowsfilenames": True,
        "restrictfilenames": False,
        "nocheckcertificate": nocheckcertificate,
        # Trust the system's certificates, as browsers do, not the list in the certifi package: a
        # company network or virus scanner that inspects HTTPS adds its own certificate only there.
        "compat_opts": ["no-certifi"],
        "overwrites": False,
        "continuedl": True,
        # A task saves one file. A link that names both a video and a playlist means the video;
        # for a real playlist, two entries are enough for _require_single_video to refuse it.
        "noplaylist": True,
        "playlistend": 2,
        # Truncated responses resume from the .part file via a Range request.
        "retries": DOWNLOAD_RETRIES,
        "fragment_retries": DOWNLOAD_RETRIES,
        # yt-dlp skips a fragment once its retries run out (any HLS fragment, any DASH fragment
        # but the first) and still reports success, so an expired segment URL would leave a
        # truncated file marked completed. Failing instead lets run_resuming re-run or fail it.
        "skip_unavailable_fragments": False,
        # By default yt-dlp repairs only files it downloaded in the same run. A retry after a failed
        # HLS remux finds the whole file on disk, so it would deliver MPEG-TS data named .mp4.
        # A file that needs no remux is left alone (FFmpegFixupM3u8PP checks its container).
        "fixup": "force",
        # Without a sleep function yt-dlp uses up its file retries within a few hundredths of a second.
        "file_access_retries": FILE_ACCESS_RETRIES,
        "retry_sleep_functions": {
            "http": retry_backoff, "fragment": retry_backoff, "file_access": file_access_backoff,
        },
    }
    ydl_opts["logger"] = YtdlpLogger(task.id)
    ydl_opts["verbose"] = verbose_ytdlp()
    # Keep UI progress hooks active while avoiding a console line for each update.
    ydl_opts["noprogress"] = True

    # Format / Quality configuration
    q = task.quality.lower()
    target_fmt = task.format.lower()

    if q == "audio":
        ydl_opts["format"] = "bestaudio/best"
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": AUDIO_CODEC,
            "preferredquality": str(MP3_QUALITY_KBPS),
        }]
    else:
        ydl_opts["format"] = "bestvideo*+bestaudio/best"
        max_resolution = MAX_RESOLUTION_BY_QUALITY.get(q)
        if max_resolution is not None:
            # Sorting prefers the best format within the cap, then the smallest above it, so a
            # preset never leaves nothing to download, as a height filter does. "res" is the
            # smaller dimension: a portrait 720x1280 video counts as 720p. "lang" stays ahead of
            # it, as in yt-dlp's default order, so the cap does not switch to a dubbed version.
            ydl_opts["format_sort"] = ["lang", f"res:{max_resolution}"]
        if target_fmt in ["mp4", "mkv"]:
            ydl_opts["merge_output_format"] = target_fmt

    # Prepare HTTP headers with modern browser defaults and CORS player semantics
    headers = dict(DEFAULT_HTTP_HEADERS)
    if custom_headers:
        for k, v in custom_headers.items():
            if not v:
                continue
            k_lower = k.lower()
            if k_lower == "user-agent":
                headers["User-Agent"] = v
            elif k_lower == "referer":
                headers["Referer"] = v
            elif k_lower == "origin":
                headers["Origin"] = v
            elif k_lower == "cookie":
                # Loaded into the cookie jar by scope_cookie_header(); yt-dlp deprecates the header.
                continue
            elif k_lower == "accept-language":
                headers["Accept-Language"] = v
            else:
                headers[k] = v

    # Derive a missing Origin from the Referer, as a browser forms it: never with credentials.
    referer_val = headers.get("Referer")
    if referer_val and not headers.get("Origin"):
        origin = url_origin(referer_val)
        if origin:
            headers["Origin"] = origin

    ydl_opts["http_headers"] = headers
    ydl_opts["concurrent_fragment_downloads"] = concurrent_fragments

    return ydl_opts


def task_ydl_options(
    task: DownloadTask,
    settings: Settings,
    download_dir: str,
    headers: dict[str, str],
    progress_hook: Callable[[dict[str, Any]], None],
    postprocessor_hook: Callable[[dict[str, Any]], None],
    on_cooldown: Callable[[float | None], None] | None = None,
    check: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """The yt-dlp options a task runs with under the current settings.

    Its requests pass a RequestGate that paces them by the provider's request delay and
    holds them while a host cools down after a 429; a 429 also holds the task's provider.
    `check` runs before each request and ends a wait by raising; by default it raises once
    the task is cancelled or paused.
    """
    opts = build_ydl_options(
        task=task,
        download_dir=download_dir,
        progress_hook=progress_hook,
        postprocessor_hook=postprocessor_hook,
        custom_headers=headers or None,
        tls_mode=settings["tls_mode"],
        concurrent_fragments=resolve_fragment_limit(settings, task.provider_id),
    )
    opts[REQUEST_GATE_PARAM] = RequestGate(
        task.id,
        resolve_request_delay(settings, task.provider_id),
        check=check or (lambda: raise_if_interrupted(task)),
        on_cooldown=on_cooldown,
        group=task.provider_id,
    )
    opts[FINISHED_STREAMS_PARAM] = task.finished_streams
    return opts


@contextmanager
def open_ydl(opts: dict[str, Any], url: str, headers: Mapping[str, str]) -> Iterator[Any]:
    """A YoutubeDL for `opts` whose cookie jar holds the captured Cookie header, scoped to `url`."""
    with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
        cookie_header = get_header(headers, "Cookie")
        if cookie_header:
            scope_cookie_header(ydl.cookiejar, cookie_header, url)
        yield ydl
