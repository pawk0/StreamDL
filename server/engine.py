import gc
import http.cookiejar
import logging
import math
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import yt_dlp
from yt_dlp.cookies import LenientSimpleCookie
from yt_dlp.networking import HEADRequest
from yt_dlp.networking.exceptions import HTTPError, RequestError, SSLError, TransportError
from yt_dlp.utils import (
    ContentTooShortError,
    DownloadError,
    ReExtractInfo,
    UnsupportedError,
    replace_extension,
)

from server.cleanup import release_file_handles
from server.config import (
    Settings,
    clamp_concurrent_fragments,
    load_settings,
    min_free_space_bytes,
    resolve_fragment_limit,
    resolve_request_delay,
    tls_fallback_provider,
)
from server.diagnostics import (
    YtdlpLogger,
    console_safe,
    redact_message,
    redact_url,
    strip_terminal_codes,
    summarize_headers,
    verbose_ytdlp,
)
from server.diskspace import (
    SPACE_LEDGER,
    SpaceEstimate,
    best_estimate,
    ensure_reserve,
    estimate_required_space,
    find_space_error,
    is_disk_full_error,
)
from server.log_privacy import remember_title
from server.patches import apply_ytdlp_patches
from server.providers import resolve_url
from server.ratelimit import REQUEST_GATE_PARAM, RequestGate, group_held
from server.recent_lookup import RecentLookup
from server.resolvers import UrlResolver
from server.response_memo import response_memo
from server.streams import stream_type_from_info
from server.task import DownloadTask, WorkerStatus, apply_worker_status
from server.utils import (
    FALLBACK_USER_AGENT,
    STAGING_DIR_NAME,
    format_bytes,
    format_eta,
    get_header,
    get_unique_base,
    is_generic_title,
    is_tls_cert_error,
    normalize_url,
    read_text_payload,
    sanitize_filename,
    staging_dir,
    title_stem,
    url_origin,
)

logger = logging.getLogger("video_dl.engine")

# Apply yt-dlp compatibility patches immediately on module load
apply_ytdlp_patches()

DEFAULT_HTTP_HEADERS: dict[str, str] = {
    "User-Agent": FALLBACK_USER_AGENT,
    "Accept": "*/*",
    # Override yt-dlp's language default for media requests without a captured value.
    "Accept-Language": "",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Site": "cross-site",
}

# Height caps for the capped video quality presets; any other video quality means "best".
MAX_HEIGHT_BY_QUALITY: dict[str, int] = {"1080p": 1080, "720p": 720, "480p": 480}

# yt-dlp's CLI defaults to 10 retries, but the embedded API defaults to 0, so a
# single dropped connection would abort a large download instead of resuming it.
DOWNLOAD_RETRIES = 10
MAX_RETRY_SLEEP_SECONDS = 30.0

# Codec (also the file extension) and bitrate (kbit/s) audio-only downloads are converted to.
AUDIO_CODEC = "mp3"
MP3_QUALITY_KBPS = 192

# How often a running download re-checks that free space is still above the reserve.
DISK_CHECK_INTERVAL_SECONDS = 2.0


def retry_backoff(n: int) -> float:
    """Exponential backoff for the n-th (0-based) retry, capped at MAX_RETRY_SLEEP_SECONDS."""
    return min(float(2 ** n), MAX_RETRY_SLEEP_SECONDS)


def is_resumable_transfer_error(err: BaseException) -> bool:
    """True when yt-dlp gave up on a dropped or truncated transfer that a fresh run could resume.

    yt-dlp's retry budget is shared by the whole download and never resets on progress,
    so servers that drop connections every few hundred KB exhaust it on large files.
    """
    if not isinstance(err, DownloadError):
        return False
    cause = err.exc_info[1] if err.exc_info else None
    # TLS failures go straight to the TLS-mode handling instead of another run.
    if isinstance(cause, SSLError) or is_tls_cert_error(err):
        return False
    if isinstance(cause, (ContentTooShortError, TransportError)):
        return True
    return "giving up after" in str(err).lower()


# Refusals that asking again at once does not change. 429 and 5xx are left out: those pass.
PERMANENT_HTTP_ERRORS = frozenset({401, 403, 404, 410, 451})


def is_permanent_extraction_error(err: BaseException) -> bool:
    """True when extracting the same URL again right away would only repeat the failure."""
    if not isinstance(err, DownloadError):
        return False
    # yt-dlp wraps the extractor's error, which in turn names the HTTP error as its cause.
    inner = err.exc_info[1] if err.exc_info else None
    if isinstance(inner, UnsupportedError):
        return True
    cause = getattr(inner, "cause", None) or inner
    return isinstance(cause, HTTPError) and cause.status in PERMANENT_HTTP_ERRORS


class TextResponseError(DownloadError):
    """The server answered with text instead of the video, as many do for an expired link."""


_PERMANENT_HTTP_ERROR_TEXT = re.compile(
    rf"HTTP Error (?:{'|'.join(str(status) for status in sorted(PERMANENT_HTTP_ERRORS))})\b"
)


def may_be_expired_link(err: BaseException) -> bool:
    """True when a download failed the way it does once its stream link has expired."""
    if isinstance(err, TextResponseError):
        return True
    # By text: a fragment that gives up reports its HTTP error only in the message.
    return isinstance(err, DownloadError) and _PERMANENT_HTTP_ERROR_TEXT.search(str(err)) is not None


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
        "overwrites": False,
        "continuedl": True,
        # Truncated responses resume from the .part file via a Range request.
        "retries": DOWNLOAD_RETRIES,
        "fragment_retries": DOWNLOAD_RETRIES,
        # yt-dlp skips a fragment once its retries run out (any HLS fragment, any DASH fragment
        # but the first) and still reports success, so an expired segment URL would leave a
        # truncated file marked completed. Failing instead lets run_resuming re-run or fail it.
        "skip_unavailable_fragments": False,
        "file_access_retries": 3,
        "retry_sleep_functions": {"http": retry_backoff, "fragment": retry_backoff},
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
        max_height = MAX_HEIGHT_BY_QUALITY.get(q)
        if max_height is None:  # "best"
            ydl_opts["format"] = "bestvideo*+bestaudio/best"
        else:
            ydl_opts["format"] = (
                f"bestvideo[height<={max_height}]+bestaudio/best[height<={max_height}]/best"
            )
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


class DownloadPausedError(Exception):
    """Stop the worker while preserving partial files for a later attempt."""


class DownloadCancelledError(Exception):
    """Raised when a download task is cancelled by user."""


# Applies a status the worker reports (see apply_worker_status); False means it was cancelled.
StatusReporter = Callable[[DownloadTask, WorkerStatus, str | None], bool]

# Returns a collision-free stem for the task's output in download_dir and claims it for that task.
NameClaimer = Callable[[DownloadTask, str, str], str]


def apply_info_metadata(task: DownloadTask, info: Mapping[str, Any]) -> None:
    """Adopt the title (only over a placeholder), thumbnail and stream type yt-dlp extracted."""
    extracted = info.get("title")
    if isinstance(extracted, str):
        remember_title(task, extracted)
    if extracted and not is_generic_title(extracted) and is_generic_title(task.title):
        task.title = extracted
    task.thumbnail = info.get("thumbnail") or task.thumbnail
    task.stream_type = stream_type_from_info(info) or task.stream_type


def estimate_task_space(task: DownloadTask, info: Any) -> SpaceEstimate | None:
    """The disk space yt-dlp's selected format(s) need for this task's quality."""
    return estimate_required_space(info, MP3_QUALITY_KBPS if task.quality.lower() == "audio" else None)


def _single_http_format_url(info: Mapping[str, Any]) -> str | None:
    """The URL of the selected format when it is one plain-HTTP file, else None.

    Merged formats and manifests (HLS, DASH) have no single response length.
    """
    url = info.get("url")
    if info.get("requested_formats") or info.get("protocol") not in ("http", "https") or not url:
        return None
    return str(url)


def hinted_estimate(task: DownloadTask, info: Mapping[str, Any]) -> SpaceEstimate | None:
    """The extension's size hint as a measured size, when it is about the selected file.

    The hint is the length the browser saw for the task's URL. It describes what the
    download fetches only when yt-dlp selected that very URL as a single plain-HTTP file.
    """
    url = _single_http_format_url(info)
    if not task.size_hint or url is None or normalize_url(url) != normalize_url(task.url):
        return None
    return SpaceEstimate(download=task.size_hint, kind="measured")


@contextmanager
def open_ydl(opts: dict[str, Any], url: str, headers: Mapping[str, str]) -> Iterator[Any]:
    """A YoutubeDL for `opts` whose cookie jar holds the captured Cookie header, scoped to `url`."""
    with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
        cookie_header = get_header(headers, "Cookie")
        if cookie_header:
            scope_cookie_header(ydl.cookiejar, cookie_header, url)
        yield ydl


def tls_verification_error(url: str, err: BaseException, strict: bool) -> ValueError:
    """The error a task fails with when TLS verification fails and no fallback applies."""
    mode = " in strict mode" if strict else ""
    return ValueError(
        f"SSL_ERROR: SSL Certificate Verification Failed{mode} for {url} ({err}). "
        "suggested_fix: Try Permissive Mode in Settings or add domain to Providers if trusted."
    )


def claim_unreserved_name(task: DownloadTask, download_dir: str, stem: str) -> str:
    """Default NameClaimer for a task run outside a manager: only files on disk are checked."""
    return get_unique_base(download_dir, stem)


def raise_if_interrupted(task: DownloadTask) -> None:
    """Raise once the user has asked to cancel or pause the task."""
    if task.cancel_requested:
        raise DownloadCancelledError("Download cancelled by user.")
    if task.pause_requested:
        raise DownloadPausedError("Download paused by user.")


class DiskReserveCheck:
    """Stops a running download once free space drops below the reserve.

    Checks at most once every DISK_CHECK_INTERVAL_SECONDS; calls in between return at once.
    """

    def __init__(self, directory: str, min_free_bytes: int) -> None:
        self._directory = directory
        self._min_free_bytes = min_free_bytes
        self._last_check = time.monotonic()

    def __call__(self) -> None:
        now = time.monotonic()
        if now - self._last_check < DISK_CHECK_INTERVAL_SECONDS:
            return
        self._last_check = now
        ensure_reserve(self._directory, self._min_free_bytes)


# How recently a fragment worker must have reported to count as downloading a fragment.
# yt-dlp reports each block read; blocks are sized for about a second of transfer.
ACTIVE_FRAGMENT_WINDOW_SECONDS = 3.0


class ProgressTracker:
    """Applies yt-dlp's progress and post-processor hook calls to a task.

    on_progress and on_postprocess are the hooks handed to yt-dlp. With
    concurrent_fragment_downloads > 1, yt-dlp calls on_progress from every fragment worker
    at once, so the tracker changes its own state and the task's only under one lock.

    yt-dlp does not report how many fragments are in flight, only the configured thread
    cap, and it uses fewer threads than that cap (one per stream when it splits the cap
    between simultaneous streams, none once the fragments run out, one for ffmpeg or a
    progressive file). Each fragment worker calls the hook from its own thread, so the
    tracker counts the threads that reported within ACTIVE_FRAGMENT_WINDOW_SECONDS.

    saved_new_data tells whether a failed run made progress worth another run.
    """

    def __init__(
        self,
        task: DownloadTask,
        report_status: StatusReporter,
        check_disk: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._task = task
        self._report_status = report_status
        self._check_disk = check_disk
        self._lock = threading.Lock()
        # Highest byte count and percentage seen per stream file. Separate video/audio downloads
        # each report their own counters, so progress is only comparable within the same file.
        self._high_water: dict[str, int] = {}
        self._progress: dict[str, float] = {}
        self._events = 0
        # events at the last saved_new_data call.
        self._events_checked = 0
        # Fragmented stream files by .part path: the finished file's path and the most
        # data seen saved in either.
        self._fragmented: dict[str, tuple[str | None, int]] = {}
        self._clock = clock
        # Last progress call per fragment worker thread, by thread ident.
        self._fragment_workers: dict[int, float] = {}

    @property
    def events(self) -> int:
        """How many progress calls so far moved an unfragmented stream past its previous byte count."""
        with self._lock:
            return self._events

    def saved_new_data(self) -> bool:
        """Whether a stream file holds more data than at the previous call, or than when first seen.

        An unfragmented download writes each byte it reports. yt-dlp's counter for a fragmented
        one also counts fragments still in flight, fragments finished behind a stalled one and
        partial attempts at a fragment, so only fragments appended to the file count there.
        """
        with self._lock:
            grew = self._events != self._events_checked
            self._events_checked = self._events
            for part, (final, most) in self._fragmented.items():
                size = _saved_size(part, final)
                if size > most:
                    self._fragmented[part] = (final, size)
                    grew = True
            return grew

    def on_progress(self, d: Mapping[str, Any]) -> None:
        # Snapshot first: other fragment threads keep mutating yt-dlp's shared dict.
        d = dict(d)
        task = self._task
        hook_status = d.get("status")
        fn = d.get("filename")
        tmpfn = d.get("tmpfilename")
        with self._lock:
            if fn:
                task.track(fn)
                if not task.filename:
                    task.set_output(fn)
            if tmpfn:
                task.track(tmpfn)

            raise_if_interrupted(task)
            if hook_status == "downloading":
                if self._check_disk is not None:
                    self._check_disk()
                self._apply_progress(d, tmpfn or fn, fn)
            elif hook_status == "finished":
                self._fragment_workers.clear()
                task.active_fragments = None
                self._report_status(task, "processing", None)
                task.progress = 100.0
                task.speed = "Finalizing..."
                task.eta = "00:00"
                task.rate_limited = False
                if fn:
                    task.set_output(fn)

    def on_postprocess(self, d: Mapping[str, Any]) -> None:
        # yt-dlp passes the file a post-processor works on in info_dict. Its "finished" call
        # reuses the info from before the run, so the final path comes from extract_info.
        info = d.get("info_dict") or {}
        fn = info.get("filepath")
        task = self._task
        with self._lock:
            if isinstance(fn, str):
                task.track(fn)
                if d.get("status") == "started" and d.get("postprocessor") == "ExtractAudio":
                    # ffmpeg writes the converted file in place and leaves it half-written if it
                    # fails, so track it before it exists for cleanup to find.
                    converted = replace_extension(fn, AUDIO_CODEC, info.get("ext"))
                    task.track(converted)

            raise_if_interrupted(task)
            # Post-processors run once every stream is downloaded. The progress hook's
            # "finished" call cannot tell this: it comes once per stream, so a separate
            # audio stream may still follow it.
            if d.get("status") == "started" and not task.post_processing:
                task.post_processing = True
                # Already "processing"; the report lets the manager hand the provider slot on.
                if not self._report_status(task, "processing", None):
                    raise DownloadCancelledError("Download cancelled by user.")

    def _apply_progress(self, d: Mapping[str, Any], stream_key: str | None, final: str | None) -> None:
        """Copy one "downloading" call onto the task. The caller holds the lock."""
        task = self._task
        # A playlist's next entry, for one, downloads again after post-processing.
        task.post_processing = False
        self._report_status(task, "downloading", None)
        downloaded = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        speed = d.get("speed") or 0
        eta = d.get("eta")

        # Handle HLS fragments progress if byte count isn't available
        frag_index = d.get("fragment_index")
        frag_count = d.get("fragment_count")

        progress: float | None = None
        if total > 0:
            progress = round((downloaded / total) * 100, 1)
            task.total_bytes = total
        elif frag_count and frag_count > 0:
            progress = round(((frag_index or 0) / frag_count) * 100, 1)
        elif "_percent_str" in d:
            try:
                progress = float(re.sub(r'[^\d.]', '', d["_percent_str"]))
            except (ValueError, TypeError) as e:
                logger.debug("Failed to parse percent string %s: %s", d.get("_percent_str"), e)

        if stream_key:
            fragmented = frag_index is not None or frag_count is not None
            if fragmented and stream_key not in self._fragmented:
                # Nothing is appended before a run's first call, so this is the run's starting point.
                self._fragmented[stream_key] = (final, _saved_size(stream_key, final))
            if downloaded > self._high_water.get(stream_key, 0):
                self._high_water[stream_key] = downloaded
                if not fragmented:
                    self._events += 1
            downloaded = self._high_water.get(stream_key, downloaded)
            # yt-dlp re-estimates fragmented totals as fragments land (faster with parallel
            # fragments), so a raw ratio can dip; the bar only moves forward within a file.
            if progress is not None:
                progress = max(progress, self._progress.get(stream_key, 0.0))
                self._progress[stream_key] = progress

        if progress is not None:
            task.progress = min(progress, 100.0)
        task.downloaded_bytes = downloaded
        task.speed_raw = speed
        task.speed = f"{format_bytes(speed)}/s" if speed else "Calculating..."
        task.eta = format_eta(eta)
        # yt-dlp's reading replaces the cooldown countdown; a held request shows it again.
        task.rate_limited = False
        task.active_fragments = self._count_fragment_workers(frag_index, frag_count)

    def _count_fragment_workers(self, frag_index: object, frag_count: object) -> int | None:
        """Fragment worker threads that reported lately; None for a download without fragments.

        The caller holds the lock.
        """
        if frag_index is None and frag_count is None:
            return None
        now = self._clock()
        self._fragment_workers[threading.get_ident()] = now
        cutoff = now - ACTIVE_FRAGMENT_WINDOW_SECONDS
        self._fragment_workers = {k: t for k, t in self._fragment_workers.items() if t >= cutoff}
        return len(self._fragment_workers)


def _saved_size(part: str, final: str | None) -> int:
    """Bytes saved for a stream: its partial file, or once that is renamed, its finished file."""
    for path in (part, final):
        if path:
            try:
                return Path(path).stat().st_size
            except OSError:
                continue
    return 0


def _has_saved_data(task: DownloadTask) -> bool:
    """Whether any file the task wrote holds data."""
    return any(_saved_size(path, None) > 0 for path in task.tracked_files)


def _is_staged(path: str, staging: str) -> bool:
    """True when path is directly inside the (absolute) staging folder."""
    # Path equality follows the platform's case rules, as os.path.normcase did.
    return Path(path).absolute().parent == Path(staging)


def _settle_output(task: DownloadTask, info: Mapping[str, Any], staging: str) -> None:
    """Track the files a finished run reports and point the task at its final output.

    Raises DownloadError when yt-dlp left the result in the staging folder.
    """
    # Track files from info dict
    main_fn = info.get("_filename")
    if isinstance(main_fn, str):
        task.track(main_fn)
    req_downloads = info.get("requested_downloads")
    final_fn = None
    if isinstance(req_downloads, list):
        for req in req_downloads:
            if isinstance(req, dict):
                req_fn = req.get("_filename")
                if isinstance(req_fn, str):
                    task.track(req_fn)
                # "filepath" is the output after post-processing (e.g. the MP3).
                post_fn = req.get("filepath")
                if isinstance(post_fn, str):
                    task.track(post_fn)
                    final_fn = post_fn

    # Paths seen while downloading point into the staging folder, not at the result.
    if task.filepath and _is_staged(task.filepath, staging):
        task.filepath = None
    # Prefer the post-processed output; otherwise keep the file detected while downloading
    if final_fn:
        task.set_output(final_fn)
    elif not task.filepath and isinstance(main_fn, str):
        task.set_output(main_fn)
    elif not task.filepath and isinstance(req_downloads, list) and req_downloads:
        req = req_downloads[0]
        if isinstance(req, dict):
            req_fn = req.get("_filename")
            if isinstance(req_fn, str):
                task.set_output(req_fn)

    # yt-dlp only warns when it cannot move the result out of the staging folder
    # (a file with that name appeared in the download folder meanwhile).
    if task.filepath:
        left_behind = Path(staging) / Path(task.filepath).name
        if left_behind.exists():
            raise DownloadError(
                f"Finished file was kept in {staging} because "
                f"{task.filepath} already exists. Move or rename one of them."
            )


# How much of a text response a failure message quotes.
TEXT_RESPONSE_QUOTE_CHARS = 120


def _reject_text_output(task: DownloadTask) -> None:
    """Fail a run whose finished file is a server's text reply instead of media, and delete it.

    yt-dlp saves any response it cannot recognize as a "direct video link", so a dead stream
    URL that answers 200 with an error message (e.g. after a connection drop) would otherwise
    become a tiny file marked completed.
    """
    if not task.filepath:
        return
    path = Path(task.filepath)
    try:
        text = read_text_payload(path)
    except OSError as err:
        logger.debug("Could not inspect finished file %s: %s", path, err)
        return
    if text is None:
        return
    size = path.stat().st_size
    path.unlink()
    task.filepath = None
    quote = " ".join(text.split())[:TEXT_RESPONSE_QUOTE_CHARS]
    detail = f": {redact_message(quote)!r}" if quote else ""
    raise TextResponseError(
        f"The server sent a {format_bytes(size)} text response instead of the video{detail}. "
        "The stream link has probably expired; retry the download to fetch a fresh one."
    )


class _DownloadJob:
    """The yt-dlp runs for one task: what they share and the state carried between them."""

    def __init__(
        self,
        task: DownloadTask,
        download_dir: str,
        url: str,
        headers: dict[str, str],
        settings: Settings,
        claim_name: NameClaimer,
        tracker: ProgressTracker,
        lookup: RecentLookup | None = None,
    ) -> None:
        self.task = task
        self.download_dir = download_dir
        self.url = url
        self.headers = headers
        self.settings = settings
        self.tls_mode = settings["tls_mode"]
        self.min_free_bytes = min_free_space_bytes(settings)
        self.claim_name = claim_name
        self.tracker = tracker
        # Replaces the extraction of the first run only; later runs need fresh links.
        self.lookup = lookup
        self.staging = str(Path(staging_dir(download_dir)).absolute())
        # Kept from an earlier run when a later pre-extraction yields no estimate.
        self.space_estimate: SpaceEstimate | None = None

    def run_with_tls_fallback(self, opts: dict[str, Any]) -> None:
        """Run the download; on a certificate failure apply the configured TLS mode.

        When tls_fallback_provider allows it, the run is repeated once with verification
        off; otherwise the failure becomes a TLS verification error.
        """
        task = self.task
        try:
            self.run_resuming(opts)
        except Exception as first_err:
            if (
                task.cancel_requested or task.pause_requested
                or isinstance(first_err, (DownloadCancelledError, DownloadPausedError))
                or not is_tls_cert_error(first_err)
            ):
                raise
            if self.tls_mode == "strict":
                raise tls_verification_error(self.url, first_err, strict=True) from first_err
            if opts.get("nocheckcertificate"):
                # Permissive mode: verification was already off, so there is nothing to relax.
                raise
            provider_display = tls_fallback_provider(first_err, self.url, self.tls_mode, self.settings)
            if provider_display is None:
                raise tls_verification_error(self.url, first_err, strict=False) from first_err
            logger.warning(
                "TLS certificate verification failed for task %s (%s): %s. "
                "Retrying with TLS verification bypassed for matched provider '%s' rotating domain.",
                task.id, redact_url(self.url), redact_message(str(first_err)), provider_display,
            )
            retry_opts = dict(opts)
            retry_opts["nocheckcertificate"] = True
            self.run_resuming(retry_opts)

    def run_resuming(self, opts: dict[str, Any]) -> None:
        """Re-run yt-dlp after retry exhaustion as long as the previous run made progress.

        Each run resumes from the .part file (continuedl), so a flaky server only fails
        the task once a whole run of retries passes without saving any new data: new bytes
        for a single file, a whole new fragment for HLS and DASH (see saved_new_data).
        """
        task = self.task
        while True:
            # Count only what this run saves.
            self.tracker.saved_new_data()
            try:
                self.run(opts)
                return
            except Exception as err:
                # yt-dlp can leave the stream file open when a fragment gives up. A next run
                # appends to it and renames it, and a retry or cleanup removes or reuses it,
                # all of which Windows refuses while it is open. The run's threads have ended.
                release_file_handles(task.tracked_files)
                if task.cancel_requested or task.pause_requested or not is_resumable_transfer_error(err):
                    raise
                if not self.tracker.saved_new_data():
                    raise
                logger.warning(
                    "Task %s exhausted retries after saving new data; resuming: %s",
                    task.id, console_safe(str(err)),
                )
            raise_if_interrupted(task)

    def run(self, opts: dict[str, Any]) -> None:
        """One yt-dlp run: pre-extract and claim the name, download, then settle the output."""
        task = self.task
        logger.debug(
            "Task %s effective headers: %s; TLS mode=%s; fragment threads=%s",
            task.id, summarize_headers(opts["http_headers"]), self.tls_mode, opts["concurrent_fragment_downloads"],
        )
        # A run repeated after a failure extracts and downloads again.
        task.post_processing = False
        with open_ydl(opts, self.url, self.headers) as ydl:
            lookup, self.lookup = self.lookup, None
            if lookup is not None:
                lookup.restore(ydl)
            extracted = self._prepare(ydl, lookup)
            raise_if_interrupted(task)

            # Keep the same naming policy even if metadata pre-extraction failed.
            if not task.output_template:
                task.output_template = opts["outtmpl"]

            # Refuse to start when the estimated output (or, if unknown, the reserve) does not fit.
            SPACE_LEDGER.claim(task.id, self.download_dir, self.space_estimate, task.tracked_files, self.min_free_bytes)

            info = self._download(ydl, extracted)
            if info:
                apply_info_metadata(task, info)
                _settle_output(task, info, self.staging)
            _reject_text_output(task)

    def _download(self, ydl: Any, extracted: dict[str, Any] | None) -> Any:
        """Download from the pre-extraction result; extract again only when there is none.

        Extracting again would repeat every page and manifest request, which hosts that
        rate-limit count against the download. The result is reused the way yt-dlp's
        --load-info-json does: without its selection keys, so the formats are selected again
        from the stored list, against the output template _prepare pinned.
        """
        if extracted is not None and extracted.get("_type", "video") == "video":
            reusable = ydl.sanitize_info(dict(extracted), remove_private_keys=True)
            try:
                return ydl.process_ie_result(reusable, download=True)
            except ReExtractInfo as err:
                # yt-dlp asks for fresh data, as its own extract_info loop would provide.
                logger.info("Task %s: yt-dlp asked to extract again: %s", self.task.id, redact_message(str(err)))
        return ydl.extract_info(self.url, download=True)

    def _prepare(self, ydl: Any, lookup: RecentLookup | None = None) -> dict[str, Any] | None:
        """Extract metadata without downloading: title, thumbnail, space estimate and name.

        A recent size lookup, when given, stands in for the extraction.

        Returns the extraction result for the download to reuse, or None when it failed in a
        way another try may fix. A permanent failure is raised, so it is not requested twice.
        """
        task = self.task
        try:
            info = lookup.info if lookup is not None else ydl.extract_info(self.url, download=False)
            if info:
                apply_info_metadata(task, info)
                # Only yt-dlp's own estimate counts towards the disk-space check.
                estimate = estimate_task_space(task, info)
                if estimate is not None:
                    self.space_estimate = estimate
                for found in (estimate, hinted_estimate(task, info)):
                    if found is not None:
                        task.offer_estimate(found.download, found.kind)
                task.size_checked = True
                self._claim_planned_name(ydl, info)
            return info or None
        except (DownloadCancelledError, DownloadPausedError):
            # A cancel or pause while a request waited for a host's cooldown.
            raise
        except Exception as extract_err:
            if is_permanent_extraction_error(extract_err):
                raise
            logger.warning("Task %s metadata pre-extraction failed; retrying download: %s", task.id, redact_message(str(extract_err)))
            return None

    def _claim_planned_name(self, ydl: Any, info: Mapping[str, Any]) -> None:
        """Claim a collision-free name for the planned file and pin it in the output template."""
        task = self.task
        try:
            planned_fn = ydl.prepare_filename(info)
            if not planned_fn:
                return
            planned_stem = Path(planned_fn).stem
            unique_stem = (
                planned_stem if task.output_template
                else self.claim_name(task, self.download_dir, planned_stem)
            )
            if unique_stem != planned_stem:
                task.title = unique_stem
                if "outtmpl" in ydl.params and isinstance(ydl.params["outtmpl"], dict):
                    ydl.params["outtmpl"]["default"] = f"{sanitize_filename(unique_stem)}.%(ext)s"
                planned_fn = ydl.prepare_filename(info)

            # Pin the resolved name; relative so the staging folder still applies.
            task.output_template = (
                Path(planned_fn).stem.replace("%", "%%") + ".%(ext)s"
            )
            if isinstance(ydl.params.get("outtmpl"), dict):
                ydl.params["outtmpl"]["default"] = task.output_template
            task.track(planned_fn)
            if not task.filepath:
                task.set_output(planned_fn)
        except (KeyError, ValueError, TypeError, AttributeError, OSError) as plan_err:
            logger.debug("Planned filename estimation non-fatal warning: %s", plan_err)


def _begin(task: DownloadTask, report_status: StatusReporter) -> bool:
    """Report the task as downloading unless it was cancelled or paused before it started."""
    # Verify cancellation state before transitioning to downloading to prevent
    # thread startup race conditions from overwriting user cancellation.
    if task.cancel_requested or task.status == "cancelled":
        logger.info("Task %s was cancelled before download began.", task.id)
        report_status(task, "cancelled", None)
        return False

    if task.pause_requested:
        report_status(task, "pausing", None)
        return False

    if not report_status(task, "downloading", None):
        logger.info("Task %s was cancelled before download began.", task.id)
        report_status(task, "cancelled", None)
        return False
    return True


def _resolve_stream(task: DownloadTask, resolver: UrlResolver) -> tuple[str, dict[str, str]]:
    """The URL and headers to download, after the resolver had a chance to replace them."""
    download_url = task.url
    download_headers = dict(task.headers)
    try:
        resolved = resolver(download_url, download_headers)
        if resolved:
            download_url, extra_headers = resolved
            download_headers.update(extra_headers)
    except Exception as resolve_err:  # noqa: BLE001 - non-fatal resolver failure falls back to original URL
        logger.warning(
            "Stream resolution non-fatal warning for task %s (%s): %s",
            task.id, redact_url(task.url), redact_message(str(resolve_err)),
        )
    return download_url, download_headers


def _task_ydl_options(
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
    return opts


def _show_cooldown(task: DownloadTask, remaining: float | None) -> None:
    """Show a running task held by a host's 429 cooldown, and clear it once requests resume."""
    if remaining is None:
        task.reset_transfer_stats()
        return
    task.speed = "Rate limited"
    task.speed_raw = 0
    task.rate_limited = True
    # Rounded up, as countdowns are: 00:00 would claim the wait is over while it still holds.
    task.eta = format_eta(math.ceil(remaining))


def _ignore_hook(_d: Mapping[str, Any]) -> None:
    """Progress and post-processing hook for runs that download nothing."""


def _length_estimate(ydl: Any, info: Mapping[str, Any]) -> SpaceEstimate | None:
    """The Content-Length of a single plain-HTTP format.

    Taken from the response extraction already got for that URL, else read with a HEAD request.
    Direct media links carry no size in yt-dlp's metadata. None when the format is not
    one plain-HTTP file or the server does not answer with a usable length.
    """
    url = _single_http_format_url(info)
    if url is None:
        return None
    known = response_memo(ydl).length(url)
    if known is not None:
        return SpaceEstimate(download=known, kind="measured")
    try:
        response = ydl.urlopen(HEADRequest(url, headers=dict(info.get("http_headers") or {})))
        try:
            length = response.headers.get("Content-Length")
        finally:
            response.close()
    except (RequestError, OSError, ValueError) as err:
        logger.debug("HEAD size lookup failed for %s: %s", redact_url(url), redact_message(str(err)))
        return None
    if not length or not length.isdigit() or int(length) <= 0:
        return None
    return SpaceEstimate(download=int(length), kind="measured")


def _probe_once(
    task: DownloadTask, opts: dict[str, Any], url: str, headers: dict[str, str], tls_mode: str,
) -> SpaceEstimate | None:
    with open_ydl(opts, url, headers) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            return None
        task.stream_type = stream_type_from_info(info) or task.stream_type
        if info.get("_type", "video") == "video":
            task.recent_lookup = RecentLookup.capture(ydl, url, headers, tls_mode, info)
        estimate = estimate_task_space(task, info)
        if estimate is not None and estimate.kind == "exact":
            return estimate
        # A response length beats an approximation; the hint saves the HEAD request.
        return best_estimate(estimate, hinted_estimate(task, info) or _length_estimate(ydl, info))


class SizeProbeDeferred(Exception):  # noqa: N818 - a deferral the caller retries, not an error
    """A size lookup stopped because its provider answered 429 lately; try it again later."""


def _probe_check(task: DownloadTask) -> None:
    """Stop a size lookup that waits for the task, or for a provider held after a 429."""
    raise_if_interrupted(task)
    if group_held(task.provider_id):
        raise SizeProbeDeferred(f"provider {task.provider_id} answered HTTP 429 lately")


def probe_download_size(task: DownloadTask, resolver: UrlResolver | None = None) -> SpaceEstimate | None:
    """Estimate how many bytes a task will download, without downloading.

    Uses the resolver, options, cookies and TLS fallback the download itself would, so the
    estimate matches the format the download picks. Returns the best-ranked estimate found
    (its `download` and `kind`), None when the size cannot be told, and raises when
    extraction fails. Raises SizeProbeDeferred, before or between its requests, while the
    task's provider is held after a 429: the lookup is optional, and the host is sensitive.
    The only changes to the task are its stream type, which is display only, and its
    recent_lookup, which a download starting soon reuses; the caller owns the task and offers
    the estimate to it.
    """
    # Before the resolver too: its requests do not pass the request gate.
    _probe_check(task)
    settings = load_settings()
    url, headers = _resolve_stream(task, resolver or resolve_url)
    opts = _task_ydl_options(
        task, settings, settings["download_dir"], headers, _ignore_hook, _ignore_hook,
        check=lambda: _probe_check(task),
    )
    try:
        return _probe_once(task, opts, url, headers, settings["tls_mode"])
    except Exception as err:
        # A lookup that already ran without certificate checks has nothing to fall back to.
        if opts.get("nocheckcertificate") or tls_fallback_provider(err, url, settings["tls_mode"], settings) is None:
            raise
        return _probe_once(task, {**opts, "nocheckcertificate": True}, url, headers, settings["tls_mode"])


def _report_completed(task: DownloadTask, report_status: StatusReporter) -> None:
    """Fill in the finished task's final stats and report it completed."""
    raise_if_interrupted(task)
    if is_generic_title(task.title):
        task.title = task.filename or f"Video {time.strftime('%Y-%m-%d %H:%M')}"

    task.record_file_size()
    task.progress = 100.0
    task.speed = "0 B/s"
    task.eta = "00:00"
    if not report_status(task, "completed", None):
        raise DownloadCancelledError("Download cancelled by user.")
    logger.info("Task %s completed successfully: %s", task.id, task.filename)


def _report_error(
    task: DownloadTask, err: Exception, download_dir: str, report_status: StatusReporter,
) -> None:
    """Report how a download that raised err ended: cancelled, paused or failed."""
    is_cancelled = task.cancel_requested or isinstance(err, DownloadCancelledError) or "cancelled by user" in str(err).lower()
    if not is_cancelled and (task.pause_requested or isinstance(err, DownloadPausedError)):
        release_file_handles(task.tracked_files)
        task.reset_transfer_stats()
        is_cancelled = not report_status(task, "pausing", None)
    elif not is_cancelled:
        space_err = find_space_error(err)
        if space_err is not None:
            error_message = str(space_err)
        elif is_disk_full_error(err):
            error_message = (
                f"Disk full: no space left in {download_dir}. Free up space, then retry to resume. ({err})"
            )
        else:
            error_message = str(err)
        is_cancelled = not report_status(task, "failed", strip_terminal_codes(error_message))
        if not is_cancelled:
            logger.error("Task %s failed: %s", task.id, console_safe(error_message))
    if is_cancelled:
        report_status(task, "cancelled", None)
        logger.info("Task %s was cancelled; its temporary files are removed once the worker exits.", task.id)


def execute_download(
    task: DownloadTask,
    download_dir: str | None = None,
    resolver: UrlResolver | None = None,
    report_status: StatusReporter = apply_worker_status,
    claim_name: NameClaimer = claim_unreserved_name,
) -> None:
    """
    Executes a single DownloadTask using yt-dlp, handling progress tracking,
    embed resolution, pre-extraction, and handle release on failure or cancellation.

    Status Ownership:
    The engine never writes task.status. It reports every change through report_status,
    which the manager applies under its lock, so a cancellation or pause requested by the
    user outranks what the worker reports. When a report comes back overruled by a
    cancellation, the engine stops and reports "cancelled".
    Deleting a cancelled task's files is left to the caller, which does it once this
    function has returned, so cleanup never runs while the worker still writes.

    Name Ownership:
    The output name is picked through claim_name, which the manager answers under its lock
    against the names other tasks have reserved as well as files on disk. Two workers that
    resolve the same title therefore never write to the same file.

    Cancellation & Exception Unwinding Rationale:
    When aborting downloads via exceptions in callbacks/hooks (e.g. yt-dlp progress hooks),
    third-party engines often skip internal cleanup routines like _finish_frag_download.
    Unhandled exception tracebacks retain frame locals and closures in cyclic memory,
    keeping underlying file handles (io.BufferedWriter / _io.FileIO) open and locking files
    on Windows ([WinError 32]).
    To release handles safely on cancellation/failure, execution engines must:
      1. Break exception references explicitly (`del e`).
      2. Invoke `gc.collect()` to finalize underlying OS file descriptors before returning.
      3. Close task-scoped streams that are still open (release_file_handles on pause; the
         caller's cleanup_task_files on cancellation) before any file is deleted or reused.
    """
    settings = load_settings()
    download_dir = download_dir or settings["download_dir"]
    Path(download_dir).mkdir(parents=True, exist_ok=True)

    if not _begin(task, report_status):
        return
    task.started_at = task.started_at or time.time()
    logger.info("Starting download for task %s: %s", task.id, redact_url(task.url))
    logger.debug("Task %s captured headers: %s", task.id, summarize_headers(task.headers))

    def attempt(lookup: RecentLookup | None) -> None:
        if lookup is not None:
            url, headers = lookup.url, lookup.headers
        else:
            url, headers = _resolve_stream(task, resolver or resolve_url)
        tracker = ProgressTracker(
            task, report_status, DiskReserveCheck(download_dir, min_free_space_bytes(settings)),
        )
        ydl_opts = _task_ydl_options(
            task, settings, download_dir, headers, tracker.on_progress, tracker.on_postprocess,
            on_cooldown=lambda remaining: _show_cooldown(task, remaining),
        )
        job = _DownloadJob(task, download_dir, url, headers, settings, claim_name, tracker, lookup)
        raise_if_interrupted(task)
        job.run_with_tls_fallback(ydl_opts)

    try:
        lookup = task.take_recent_lookup(settings["tls_mode"])
        try:
            attempt(lookup)
        except Exception as err:
            # Once data is saved, a fresh link must not continue it unasked: it can lead to
            # another encode of the video, and the joined file would still read as completed.
            if lookup is None or not may_be_expired_link(err) or _has_saved_data(task):
                raise
            raise_if_interrupted(task)
            release_file_handles(task.tracked_files)
            logger.info(
                "Task %s: the link from its size lookup was refused; looking it up again: %s",
                task.id, redact_message(str(err)),
            )
            refused = True
        else:
            refused = False
        if refused:
            # Outside the handler, so the failed attempt's traceback holds no files open.
            attempt(None)
        _report_completed(task, report_status)
    except Exception as e:  # noqa: BLE001 - top-level thread boundary catches all errors to prevent hung tasks
        _report_error(task, e, download_dir, report_status)
        del e
        gc.collect()
    finally:
        SPACE_LEDGER.release(task.id)
