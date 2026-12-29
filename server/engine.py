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
from yt_dlp.utils import ContentTooShortError, DownloadError, ReExtractInfo, replace_extension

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
    error_chain,
    estimate_required_space,
    find_space_error,
    is_disk_full_error,
)
from server.log_privacy import remember_extracted_ids, remember_title
from server.patches import apply_ytdlp_patches
from server.patches.completeness import EXPECTED_SIZE_PARAM
from server.patches.decode import DECODE_CHECK_PARAM, DecodeCheck, DecodeCheckPP
from server.patches.http import find_refused_redirect
from server.patches.playable import LENGTH_WARNING_PARAM
from server.patches.progress import FFMPEG_PROGRESS_PARAM
from server.patches.stream_guard import FINISHED_STREAMS_PARAM
from server.providers import resolve_url
from server.ratelimit import REQUEST_GATE_PARAM, WAIT_POLL_SECONDS, RequestGate, group_held, parse_retry_after
from server.remux import MKV, MKV_REMUXER, MkvRemuxerPP, needs_mkv_remux
from server.resolvers import UrlResolver
from server.streams import stream_type_from_info
from server.task import DownloadTask, ProcessingStep, WorkerStatus, apply_worker_status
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
    read_media_container_ext,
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
# Extra attempts at reading the metadata while the server answers HTTP 5xx, and the longest
# wait its Retry-After header can ask for between two of them.
EXTRACTION_RETRIES = 4
MAX_EXTRACTION_WAIT_SECONDS = 60.0

# Codec (also the file extension) and bitrate (kbit/s) audio-only downloads are converted to.
AUDIO_CODEC = "mp3"
MP3_QUALITY_KBPS = 192

# How often a running download re-checks that free space is still above the reserve.
DISK_CHECK_INTERVAL_SECONDS = 2.0


def retry_backoff(n: int) -> float:
    """Exponential backoff for the n-th (0-based) retry, capped at MAX_RETRY_SLEEP_SECONDS."""
    return min(float(2 ** n), MAX_RETRY_SLEEP_SECONDS)


def file_access_backoff(n: int) -> float:
    """Seconds before the n-th (0-based) retry at opening, renaming or removing a file in use."""
    return 0.1 * float(2 ** n)


def find_server_error(err: BaseException) -> HTTPError | None:
    """The HTTP 5xx response behind `err`, if any (yt-dlp wraps it in a DownloadError)."""
    return next((e for e in error_chain(err) if isinstance(e, HTTPError) and 500 <= e.status < 600), None)


def extraction_retry_wait(n: int, err: HTTPError) -> float:
    """Seconds before the n-th (0-based) metadata retry: the backoff, or a longer Retry-After."""
    asked = parse_retry_after(err.response.headers.get("Retry-After")) or 0.0
    return max(retry_backoff(n), min(asked, MAX_EXTRACTION_WAIT_SECONDS))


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


class DownloadPausedError(Exception):
    """Stop the worker while preserving partial files for a later attempt."""


class DownloadCancelledError(Exception):
    """Raised when a download task is cancelled by user."""


class NotASingleVideoError(Exception):
    """The link leads to several videos, or to none, but a task saves exactly one file."""


# Applies a status the worker reports (see apply_worker_status); False means it was cancelled.
StatusReporter = Callable[[DownloadTask, WorkerStatus, str | None], bool]

# Returns a collision-free stem for the task's output in download_dir and claims it for that task.
NameClaimer = Callable[[DownloadTask, str, str], str]


def apply_info_metadata(task: DownloadTask, info: Mapping[str, Any]) -> None:
    """Adopt the title (only over a placeholder), thumbnail and stream type yt-dlp extracted."""
    remember_extracted_ids(task, info)
    extracted = info.get("title")
    if isinstance(extracted, str):
        remember_title(task, extracted)
    if extracted and not is_generic_title(extracted) and is_generic_title(task.title):
        task.title = extracted
    task.thumbnail = info.get("thumbnail") or task.thumbnail
    task.stream_type = stream_type_from_info(info) or task.stream_type


def wants_mkv(task: DownloadTask) -> bool:
    """Whether the task's video is to be saved as MKV; audio-only downloads become MP3."""
    return task.format.lower() == MKV and task.quality.lower() != "audio"


def estimate_task_space(task: DownloadTask, info: Any) -> SpaceEstimate | None:
    """The disk space yt-dlp's selected format(s) need for this task's quality and format."""
    return estimate_required_space(
        info,
        MP3_QUALITY_KBPS if task.quality.lower() == "audio" else None,
        remux=wants_mkv(task) and isinstance(info, dict) and needs_mkv_remux(info.get("ext")),
    )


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


def raise_if_cancelled(task: DownloadTask) -> None:
    """Raise once the user has asked to cancel the task."""
    if task.cancel_requested:
        raise DownloadCancelledError("Download cancelled by user.")


def raise_if_interrupted(task: DownloadTask) -> None:
    """Raise once the user has asked to cancel or pause the task.

    Only for points a later run can continue from: before and while a stream downloads. Once
    a stream is complete, use raise_if_cancelled. Stopping there would save nothing (ffmpeg
    runs to its end anyway), and yt-dlp cannot continue post-processing: it skips the HLS
    remux, leaves merged streams behind, or downloads again a file already delivered.
    """
    raise_if_cancelled(task)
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

# yt-dlp's names for the post-processors the dashboard has a text for.
PROCESSING_STEPS: dict[str, ProcessingStep] = {
    "Merger": "merging", "ExtractAudio": "converting", MKV_REMUXER: "remuxing",
}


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
        # Whether an unfragmented stream passed its previous byte count since the last saved_new_data call.
        self._new_bytes = False
        # Fragmented stream files by .part path: the finished file's path and the most
        # data seen saved in either.
        self._fragmented: dict[str, tuple[str | None, int]] = {}
        self._clock = clock
        # Last progress call per fragment worker thread, by thread ident.
        self._fragment_workers: dict[int, float] = {}

    def saved_new_data(self) -> bool:
        """Whether a stream file holds more data than at the previous call, or than when first seen.

        An unfragmented download writes each byte it reports. yt-dlp's counter for a fragmented
        one also counts fragments still in flight, fragments finished behind a stalled one and
        partial attempts at a fragment, so only fragments appended to the file count there.
        """
        with self._lock:
            grew = self._new_bytes
            self._new_bytes = False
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

            if hook_status == "downloading":
                raise_if_interrupted(task)
                if self._check_disk is not None:
                    self._check_disk()
                self._apply_progress(d, tmpfn or fn, fn)
            elif hook_status == "finished":
                # A pause waits: this may be the last stream. If another one follows, its
                # first request or progress call pauses the task.
                raise_if_cancelled(task)
                self._fragment_workers.clear()
                task.active_fragments = None
                self._report_status(task, "processing", None)
                task.progress = 100.0
                task.speed = "Finalizing..."
                task.speed_raw = 0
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
            task.verifying = d.get("status") == "started" and d.get("postprocessor") == DecodeCheckPP.pp_key()
            task.verify_progress = None
            task.processing_step = (
                PROCESSING_STEPS.get(str(d.get("postprocessor"))) if d.get("status") == "started" else None
            )
            task.processing_progress = None
            if isinstance(fn, str):
                task.track(fn)
                converted_ext = {"ExtractAudio": AUDIO_CODEC, MKV_REMUXER: MKV}.get(str(d.get("postprocessor")))
                if d.get("status") == "started" and converted_ext:
                    # ffmpeg writes the converted file in place and leaves it half-written if it
                    # fails, so track it before it exists for cleanup to find.
                    task.track(replace_extension(fn, converted_ext, info.get("ext")))

            # Too late to pause: the download is complete, so the task finishes instead.
            raise_if_cancelled(task)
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
                    self._new_bytes = True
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


def _is_staged(path: str, staging: str) -> bool:
    """True when path is directly inside the (absolute) staging folder."""
    # Path equality follows the platform's case rules, as os.path.normcase did.
    return Path(path).absolute().parent == Path(staging)


def _only_video(info: Mapping[str, Any]) -> Mapping[str, Any]:
    """The result of the one video in a finished run; many extractors wrap it in a playlist."""
    while info.get("_type", "video") in {"playlist", "multi_video"}:
        entry = next(iter(info.get("entries") or ()), None)
        if not entry:
            break
        info = entry
    return info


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


def _require_single_video(info: Mapping[str, Any]) -> None:
    """Refuse a playlist unless it has exactly one entry, as many extractors wrap a single video.

    Every entry would get the task's one file name, so yt-dlp would take the later ones for
    already downloaded and report success with only the first saved. A second entry counts even
    when it is unavailable or empty: only two are looked up, so more videos may follow it.
    """
    while info.get("_type", "video") in {"playlist", "multi_video"}:
        entries = list(info.get("entries") or ())
        if len(entries) > 1:
            raise NotASingleVideoError(
                "This link leads to several videos (a playlist, channel or page with more than one). "
                "StreamDL downloads one video per task; add each video's own link instead."
            )
        if not entries or not entries[0]:
            raise NotASingleVideoError("This link leads to a playlist with no video that can be downloaded.")
        info = entries[0]


# Extensions that say "video" without naming a container, so players and Open File cannot use them.
# yt-dlp uses the second when the link names no extension it knows (as for an upper-case .VID).
_VAGUE_VIDEO_EXTS = frozenset({".vid", ".unknown_video"})


def _name_by_container(task: DownloadTask) -> None:
    """Rename a finished file with a vague extension (clip.vid) to the one its content calls for.

    The file keeps its name when the container is not recognized, when another file already
    has the new name, or when it cannot be renamed: the download itself is complete.
    """
    if not task.filepath:
        return
    path = Path(task.filepath)
    if path.suffix.lower() not in _VAGUE_VIDEO_EXTS:
        return
    try:
        ext = read_media_container_ext(path)
        if ext is None:
            logger.info("Task %s: container not recognized; keeping the %s extension", task.id, path.suffix)
            return
        target = path.with_suffix(f".{ext}")
        if target.exists():
            logger.warning("Task %s: keeping the %s extension; a .%s file has that name", task.id, path.suffix, ext)
            return
        path.rename(target)
    except OSError as err:
        logger.warning("Task %s: could not rename the finished file: %s", task.id, redact_message(str(err)))
        return
    task.set_output(str(target))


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
        self.staging = str(Path(staging_dir(download_dir)).absolute())
        # Kept from an earlier run when a later pre-extraction yields no estimate.
        self.space_estimate: SpaceEstimate | None = None
        # The length the browser saw for the selected file, when it is that very file.
        self.expected_size: int | None = None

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

        Each run resumes from the .part file (continuedl), or restarts it if the fresh
        extraction leads to a different stream (server/patches/stream_guard.py), so a flaky server only fails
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
        task.reset_transfer_stats()
        task.post_processing = False
        task.verifying = False
        task.verify_progress = None
        task.processing_step = None
        task.processing_progress = None
        task.warning = None
        opts[LENGTH_WARNING_PARAM] = self._warn
        opts[FFMPEG_PROGRESS_PARAM] = self._report_processed
        if self.settings["deep_verify"]:
            # Not raise_if_interrupted: post-processing cannot be paused.
            opts[DECODE_CHECK_PARAM] = DecodeCheck(
                lambda: raise_if_cancelled(task), self._warn_too, self._report_verified,
            )
        with open_ydl(opts, self.url, self.headers) as ydl:
            if wants_mkv(task):
                ydl.add_post_processor(MkvRemuxerPP())
            extracted = self._prepare(ydl)
            raise_if_interrupted(task)
            # yt-dlp keeps the dict it is given, so its downloaders see this.
            opts[EXPECTED_SIZE_PARAM] = self.expected_size

            # Keep the same naming policy even if no name could be planned.
            if not task.output_template:
                task.output_template = opts["outtmpl"]

            # Refuse to start when the estimated output (or, if unknown, the reserve) does not fit.
            SPACE_LEDGER.claim(task.id, self.download_dir, self.space_estimate, task.tracked_files, self.min_free_bytes)

            info = self._download(ydl, extracted)
            if info:
                apply_info_metadata(task, info)
                _settle_output(task, _only_video(info), self.staging)
            _name_by_container(task)

    def _warn(self, message: str) -> None:
        """Show a length warning on the finished task. The first one is the most specific."""
        self.task.warning = self.task.warning or message

    def _warn_too(self, message: str) -> None:
        """Show a warning on the finished task after the one it may have already."""
        self.task.warning = f"{self.task.warning} {message}" if self.task.warning else message

    def _report_verified(self, percent: float) -> None:
        """Show how much of the finished download the damage check has decoded."""
        self.task.verify_progress = percent

    def _report_processed(self, percent: float) -> None:
        """Show how much of the running merge, conversion or remux ffmpeg has done."""
        self.task.processing_progress = percent

    def _download(self, ydl: Any, extracted: dict[str, Any] | None) -> Any:
        """Download from the pre-extraction result; extract again only when it cannot be used.

        Extracting again would repeat every page and manifest request, which hosts that
        rate-limit count against the download. The result is reused the way yt-dlp's
        --load-info-json does: without its selection keys, so the formats are selected again
        from the stored list, against the output template _prepare pinned.
        """
        if extracted and extracted.get("_type", "video") == "video":
            reusable = ydl.sanitize_info(dict(extracted), remove_private_keys=True)
            try:
                return ydl.process_ie_result(reusable, download=True)
            except ReExtractInfo as err:
                # yt-dlp asks for fresh data, as its own extract_info loop would provide.
                logger.info("Task %s: yt-dlp asked to extract again: %s", self.task.id, redact_message(str(err)))
        return ydl.extract_info(self.url, download=True)

    def _prepare(self, ydl: Any) -> dict[str, Any] | None:
        """Extract the metadata before downloading; try again if that fails or finds nothing.

        A server error (HTTP 5xx) is often over within seconds, so it gets up to
        EXTRACTION_RETRIES more attempts with growing waits. Anything else gets one more, at once.

        A playlist found by a later attempt is refused too, before anything is saved. The
        last attempt's error ends the run. No name has been settled by then, so a later
        retry of the task still claims one.
        """
        attempt = 0
        while True:
            wait = None
            try:
                info = self._extract(ydl)
                if info or attempt > 0:
                    return info
                logger.warning("Task %s metadata pre-extraction found nothing; trying again", self.task.id)
            except (DownloadCancelledError, DownloadPausedError, NotASingleVideoError):
                # A cancel or pause while a request waited for a host's cooldown, or a playlist.
                raise
            except Exception as extract_err:
                reason = redact_message(str(extract_err))
                server_error = find_server_error(extract_err)
                if server_error is not None and attempt < EXTRACTION_RETRIES:
                    wait = extraction_retry_wait(attempt, server_error)
                    logger.warning(
                        "Task %s metadata pre-extraction failed; retry %d of %d in %ds: %s",
                        self.task.id, attempt + 1, EXTRACTION_RETRIES, math.ceil(wait), reason,
                    )
                elif attempt == 0:
                    logger.warning("Task %s metadata pre-extraction failed; trying again: %s", self.task.id, reason)
                else:
                    raise
            if wait is not None:
                self._wait_for_server(wait)
            attempt += 1

    def _wait_for_server(self, seconds: float) -> None:
        """Wait before asking a failing server again; a cancel or pause ends the wait by raising."""
        task = self.task
        task.speed = "Server error, retrying"
        deadline = time.monotonic() + seconds
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                raise_if_interrupted(task)
                time.sleep(min(remaining, WAIT_POLL_SECONDS))
            raise_if_interrupted(task)
        finally:
            task.reset_transfer_stats()

    def _extract(self, ydl: Any) -> dict[str, Any] | None:
        """Extract metadata without downloading: title, thumbnail, space estimate and name.

        Returns the extraction result for the download to reuse, or None when there is none.
        """
        task = self.task
        info = ydl.extract_info(self.url, download=False)
        if not info:
            return None
        apply_info_metadata(task, info)
        _require_single_video(info)
        # Only yt-dlp's own estimate counts towards the disk-space check.
        estimate = estimate_task_space(task, info)
        if estimate is not None:
            self.space_estimate = estimate
        hint = hinted_estimate(task, info)
        self.expected_size = hint.download if hint else None
        for found in (estimate, hint):
            if found is not None:
                task.offer_estimate(found.download, found.kind)
        task.size_checked = True
        self._claim_planned_name(ydl, info)
        return info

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
    opts[FINISHED_STREAMS_PARAM] = task.finished_streams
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


def _head_estimate(ydl: Any, info: Mapping[str, Any]) -> SpaceEstimate | None:
    """The Content-Length of a single plain-HTTP format, read with a HEAD request.

    Direct media links carry no size in yt-dlp's metadata. None when the format is not
    one plain-HTTP file or the server does not answer with a usable length.
    """
    url = _single_http_format_url(info)
    if url is None:
        return None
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
    task: DownloadTask, opts: dict[str, Any], url: str, headers: Mapping[str, str],
) -> SpaceEstimate | None:
    with open_ydl(opts, url, headers) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            return None
        task.stream_type = stream_type_from_info(info) or task.stream_type
        estimate = estimate_task_space(task, info)
        if estimate is not None and estimate.kind == "exact":
            return estimate
        # A response length beats an approximation; the hint saves the HEAD request.
        return best_estimate(estimate, hinted_estimate(task, info) or _head_estimate(ydl, info))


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
    The only change to the task is its stream type, which is display only; the caller owns
    the task and offers the estimate to it.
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
        return _probe_once(task, opts, url, headers)
    except Exception as err:
        # A lookup that already ran without certificate checks has nothing to fall back to.
        if opts.get("nocheckcertificate") or tls_fallback_provider(err, url, settings["tls_mode"], settings) is None:
            raise
        return _probe_once(task, {**opts, "nocheckcertificate": True}, url, headers)


def _report_completed(task: DownloadTask, report_status: StatusReporter) -> None:
    """Fill in the finished task's final stats and report it completed, even if a pause came late.

    Raises DownloadError when the output file is not there, whatever yt-dlp reported.
    """
    raise_if_cancelled(task)
    if not task.record_file_size():
        raise DownloadError(
            f"The download finished, but its file is missing: {task.filepath or 'no file was saved'}. "
            "Another program, such as antivirus software, may have moved or deleted it. Retry the download."
        )
    if is_generic_title(task.title):
        task.title = task.filename or f"Video {time.strftime('%Y-%m-%d %H:%M')}"

    task.progress = 100.0
    task.speed = "0 B/s"
    task.eta = "00:00"
    if not report_status(task, "completed", None):
        raise DownloadCancelledError("Download cancelled by user.")
    logger.info("Task %s completed successfully: %s", task.id, task.filename)


def _stopped_by(err: BaseException, reason: type[DownloadCancelledError | DownloadPausedError]) -> bool:
    """Whether `reason` ended the download. Its type tells, not its text: errors can quote a server's reply."""
    return any(isinstance(e, reason) for e in error_chain(err))


def _report_error(
    task: DownloadTask, err: Exception, download_dir: str, report_status: StatusReporter,
) -> None:
    """Report how a download that raised err ended: cancelled, paused or failed."""
    is_cancelled = task.cancel_requested or _stopped_by(err, DownloadCancelledError)
    is_paused = _stopped_by(err, DownloadPausedError)
    # A pause no longer applies once post-processing runs, so an error there is a real failure.
    if not is_cancelled and (is_paused or (task.pause_requested and not task.post_processing)):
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
        elif (refused := find_refused_redirect(err)) is not None:
            error_message = (
                f"The site redirected the request to a different address, which answered HTTP {refused.status}, "
                "instead of serving the video. The link may have expired: reload the page, play the video and "
                f"queue it again. If a new link fails too, the site refuses requests from StreamDL. ({err})"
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

    download_url, download_headers = _resolve_stream(task, resolver or resolve_url)
    tracker = ProgressTracker(
        task, report_status, DiskReserveCheck(download_dir, min_free_space_bytes(settings)),
    )
    ydl_opts = _task_ydl_options(
        task, settings, download_dir, download_headers, tracker.on_progress, tracker.on_postprocess,
        on_cooldown=lambda remaining: _show_cooldown(task, remaining),
    )
    job = _DownloadJob(task, download_dir, download_url, download_headers, settings, claim_name, tracker)

    try:
        raise_if_interrupted(task)
        job.run_with_tls_fallback(ydl_opts)
        _report_completed(task, report_status)
    except Exception as e:  # noqa: BLE001 - top-level thread boundary catches all errors to prevent hung tasks
        _report_error(task, e, download_dir, report_status)
        del e
        gc.collect()
    finally:
        SPACE_LEDGER.release(task.id)
