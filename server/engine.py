import gc
import http.cookiejar
import logging
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any, cast

import yt_dlp
from yt_dlp.cookies import LenientSimpleCookie
from yt_dlp.networking.exceptions import SSLError, TransportError
from yt_dlp.utils import ContentTooShortError, DownloadError, replace_extension

from server.cleanup import release_file_handles
from server.config import (
    clamp_concurrent_fragments,
    load_settings,
    min_free_space_bytes,
    resolve_fragment_limit,
    tls_fallback_provider_name,
)
from server.diagnostics import (
    YtdlpLogger,
    console_safe,
    redact_message,
    redact_url,
    summarize_headers,
)
from server.diskspace import (
    SPACE_LEDGER,
    SpaceEstimate,
    ensure_reserve,
    estimate_required_space,
    find_space_error,
    is_disk_full_error,
)
from server.patches import apply_ytdlp_patches
from server.resolvers import resolve_url
from server.task import DownloadTask, apply_worker_status
from server.utils import (
    FALLBACK_USER_AGENT,
    STAGING_DIR_NAME,
    format_bytes,
    format_eta,
    get_unique_base,
    is_generic_title,
    is_tls_cert_error,
    sanitize_filename,
    staging_dir,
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


def get_cookie_header(headers: dict[str, str] | None) -> str | None:
    """Return the captured Cookie header value, matching the name case-insensitively."""
    for name, value in (headers or {}).items():
        if name.lower() == "cookie" and value:
            return value
    return None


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
    clean_base = None
    if task.title and not is_generic_title(task.title):
        clean_base = sanitize_filename(task.title)

    # Relative to paths["home"]: an absolute template would make yt-dlp ignore the staging folder.
    if clean_base:
        out_template = f"{clean_base}.%(ext)s"
    else:
        out_template = "%(title).150s.%(ext)s"

    if tls_mode is None or concurrent_fragments is None:
        settings = load_settings()
        if tls_mode is None:
            tls_mode = str(settings.get("tls_mode", "auto")).lower()
        if concurrent_fragments is None:
            concurrent_fragments = settings.get("concurrent_fragment_downloads")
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
        "windowsfilenames": True,
        "restrictfilenames": False,
        "nocheckcertificate": nocheckcertificate,
        "overwrites": False,
        "continuedl": True,
        # Truncated responses resume from the .part file via a Range request.
        "retries": DOWNLOAD_RETRIES,
        "fragment_retries": DOWNLOAD_RETRIES,
        "file_access_retries": 3,
        "retry_sleep_functions": {"http": retry_backoff, "fragment": retry_backoff},
    }
    verbose = os.environ.get("VIDEO_DL_DEBUG", "").lower() in {"1", "true", "yes"}
    ydl_opts["logger"] = YtdlpLogger(task.id)
    ydl_opts["verbose"] = verbose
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

    # Auto-derive Origin from Referer if missing
    referer_val = headers.get("Referer")
    if referer_val and not headers.get("Origin"):
        try:
            parsed_ref = urllib.parse.urlparse(referer_val)
            if parsed_ref.scheme and parsed_ref.netloc:
                headers["Origin"] = f"{parsed_ref.scheme}://{parsed_ref.netloc}"
        except (ValueError, AttributeError) as e:
            logger.debug(f"Failed to derive Origin from Referer {redact_url(referer_val)}: {e}")

    ydl_opts["http_headers"] = headers
    ydl_opts["concurrent_fragment_downloads"] = concurrent_fragments

    return ydl_opts


class DownloadPausedError(Exception):
    """Stop the worker while preserving partial files for a later attempt."""


class DownloadCancelledError(Exception):
    """Raised when a download task is cancelled by user."""


# Applies a status the worker reports (see apply_worker_status); False means it was cancelled.
StatusReporter = Callable[[DownloadTask, str, str | None], bool]

# Returns a collision-free stem for the task's output in download_dir and claims it for that task.
NameClaimer = Callable[[DownloadTask, str, str], str]


def claim_unreserved_name(task: DownloadTask, download_dir: str, stem: str) -> str:
    """Default NameClaimer for a task run outside a manager: only files on disk are checked."""
    return get_unique_base(download_dir, stem)


def execute_download(
    task: DownloadTask,
    download_dir: str | None = None,
    resolver: Callable[[str, dict[str, str] | None], tuple[str, dict[str, str]] | None] | None = None,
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
    if not download_dir:
        settings = load_settings()
        download_dir = str(settings.get("download_dir") or "")
    else:
        settings = load_settings()
    tls_mode = str(settings.get("tls_mode", "auto")).lower()
    min_free_bytes = min_free_space_bytes(settings)
    os.makedirs(download_dir, exist_ok=True)
    staging = os.path.abspath(staging_dir(download_dir))

    def is_staged(path: str) -> bool:
        return os.path.normcase(os.path.dirname(os.path.abspath(path))) == os.path.normcase(staging)

    # Verify cancellation state before transitioning to downloading to prevent
    # thread startup race conditions from overwriting user cancellation.
    if task.cancel_requested or task.status == "cancelled":
        logger.info(f"Task {task.id} was cancelled before download began.")
        report_status(task, "cancelled", None)
        return

    if task.pause_requested:
        report_status(task, "pausing", None)
        return

    if not report_status(task, "downloading", None):
        logger.info(f"Task {task.id} was cancelled before download began.")
        report_status(task, "cancelled", None)
        return
    task.started_at = task.started_at or time.time()
    logger.info("Starting download for task %s: %s", task.id, redact_url(task.url))
    logger.debug("Task %s captured headers: %s", task.id, summarize_headers(task.headers))

    download_url = task.url
    download_headers = dict(task.headers)

    # Automatic stream resolution via resolver registry (or explicit resolver)
    resolution_fn = resolver or resolve_url
    try:
        resolved = resolution_fn(download_url, download_headers)
        if resolved:
            download_url, extra_headers = resolved
            download_headers.update(extra_headers)
    except Exception as resolve_err:  # noqa: BLE001 - non-fatal resolver failure falls back to original URL
        logger.warning(
            "Stream resolution non-fatal warning for task %s (%s): %s",
            task.id, redact_url(task.url), redact_message(str(resolve_err)),
        )

    def check_interruption():
        if task.cancel_requested:
            raise DownloadCancelledError("Download cancelled by user.")
        if task.pause_requested:
            raise DownloadPausedError("Download paused by user.")

    # Highest byte count and percentage seen per stream file. Separate video/audio downloads
    # each report their own counters, so progress is only comparable within the same file.
    stream_high_water: dict[str, int] = {}
    stream_progress: dict[str, float] = {}
    progress_events = 0
    # With concurrent_fragment_downloads > 1 yt-dlp calls this hook from every fragment
    # worker at once, all sharing one mutable state dict.
    progress_lock = threading.Lock()
    space_estimate: SpaceEstimate | None = None
    last_space_check = time.monotonic()

    def check_disk_reserve() -> None:
        """Stop the download once free space drops below the reserve (throttled)."""
        nonlocal last_space_check
        now = time.monotonic()
        if now - last_space_check < DISK_CHECK_INTERVAL_SECONDS:
            return
        last_space_check = now
        ensure_reserve(download_dir, min_free_bytes)

    def report_progress(d: dict[str, Any], stream_key: str | None) -> None:
        nonlocal progress_events
        report_status(task, "downloading", None)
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
                logger.debug(f"Failed to parse percent string {d.get('_percent_str')}: {e}")

        if stream_key:
            if downloaded > stream_high_water.get(stream_key, 0):
                stream_high_water[stream_key] = downloaded
                progress_events += 1
            downloaded = stream_high_water.get(stream_key, downloaded)
            # yt-dlp re-estimates fragmented totals as fragments land (faster with parallel
            # fragments), so a raw ratio can dip; the bar only moves forward within a file.
            if progress is not None:
                progress = max(progress, stream_progress.get(stream_key, 0.0))
                stream_progress[stream_key] = progress

        if progress is not None:
            task.progress = min(progress, 100.0)
        task.downloaded_bytes = downloaded
        task.speed_raw = speed
        task.speed = f"{format_bytes(speed)}/s" if speed else "Calculating..."
        task.eta = format_eta(eta)

    def progress_hook(d):
        # Snapshot first: other fragment threads keep mutating yt-dlp's shared dict.
        d = dict(d)
        status = d.get("status")
        fn = d.get("filename")
        tmpfn = d.get("tmpfilename")
        with progress_lock:
            if fn:
                task.tracked_files.add(os.path.abspath(fn))
                if not task.filename:
                    task.filepath = os.path.abspath(fn)
                    task.filename = os.path.basename(fn)
            if tmpfn:
                task.tracked_files.add(os.path.abspath(tmpfn))

            check_interruption()
            if status == "downloading":
                check_disk_reserve()
                report_progress(d, tmpfn or fn)
            elif status == "finished":
                report_status(task, "processing", None)
                task.progress = 100.0
                task.speed = "Finalizing..."
                task.eta = "00:00"
                if fn:
                    task.filepath = os.path.abspath(fn)
                    task.filename = os.path.basename(fn)

    def postprocessor_hook(d):
        # yt-dlp passes the file a post-processor works on in info_dict. Its "finished" call
        # reuses the info from before the run, so the final path comes from extract_info.
        info = d.get("info_dict") or {}
        fn = info.get("filepath")
        if isinstance(fn, str):
            with progress_lock:
                task.tracked_files.add(os.path.abspath(fn))
                if d.get("status") == "started" and d.get("postprocessor") == "ExtractAudio":
                    # ffmpeg writes the converted file in place and leaves it half-written if it
                    # fails, so track it before it exists for cleanup to find.
                    converted = replace_extension(fn, AUDIO_CODEC, info.get("ext"))
                    task.tracked_files.add(os.path.abspath(converted))

        check_interruption()

    ydl_opts = build_ydl_options(
        task=task,
        download_dir=download_dir,
        progress_hook=progress_hook,
        postprocessor_hook=postprocessor_hook,
        custom_headers=download_headers if download_headers else None,
        tls_mode=tls_mode,
        concurrent_fragments=resolve_fragment_limit(settings, task.provider_id),
    )

    def _run_ydl(opts: dict[str, Any]) -> None:
        nonlocal space_estimate
        logger.debug(
            "Task %s effective headers: %s; TLS mode=%s; fragment threads=%s",
            task.id, summarize_headers(opts["http_headers"]), tls_mode, opts["concurrent_fragment_downloads"],
        )
        with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
            cookie_header = get_cookie_header(download_headers)
            if cookie_header:
                scope_cookie_header(ydl.cookiejar, cookie_header, download_url)
            # First extract info (without re-downloading if we can fetch title/thumbnail)
            try:
                info = ydl.extract_info(download_url, download=False)
                if info:
                    extracted = info.get("title")
                    if extracted and not is_generic_title(extracted) and is_generic_title(task.title):
                        task.title = extracted
                    task.thumbnail = info.get("thumbnail") or task.thumbnail
                    space_estimate = estimate_required_space(
                        info, MP3_QUALITY_KBPS if task.quality.lower() == "audio" else None
                    ) or space_estimate

                    # Check planned filename and disambiguate if colliding on disk
                    try:
                        planned_fn = ydl.prepare_filename(info)
                        if planned_fn:
                            planned_stem = os.path.splitext(os.path.basename(planned_fn))[0]
                            unique_stem = (
                                planned_stem if task.output_template
                                else claim_name(task, download_dir, planned_stem)
                            )
                            if unique_stem != planned_stem:
                                task.title = unique_stem
                                if "outtmpl" in ydl.params and isinstance(ydl.params["outtmpl"], dict):
                                    ydl.params["outtmpl"]["default"] = f"{sanitize_filename(unique_stem)}.%(ext)s"
                                planned_fn = ydl.prepare_filename(info)

                            # Pin the resolved name; relative so the staging folder still applies.
                            task.output_template = (
                                os.path.splitext(os.path.basename(planned_fn))[0].replace("%", "%%") + ".%(ext)s"
                            )
                            if isinstance(ydl.params.get("outtmpl"), dict):
                                ydl.params["outtmpl"]["default"] = task.output_template
                            task.tracked_files.add(os.path.abspath(planned_fn))
                            if not task.filepath:
                                task.filepath = os.path.abspath(planned_fn)
                                task.filename = os.path.basename(planned_fn)
                    except (KeyError, ValueError, TypeError, AttributeError, OSError) as plan_err:
                        logger.debug(f"Planned filename estimation non-fatal warning: {plan_err}")
            except Exception as extract_err:  # noqa: BLE001 - non-fatal pre-extraction failure should not abort download
                logger.warning("Task %s metadata pre-extraction failed; retrying download: %s", task.id, redact_message(str(extract_err)))

            check_interruption()

            # Keep the same naming policy even if metadata pre-extraction failed.
            if not task.output_template:
                task.output_template = opts["outtmpl"]

            # Refuse to start when the estimated output (or, if unknown, the reserve) does not fit.
            SPACE_LEDGER.claim(task.id, download_dir, space_estimate, task.tracked_files, min_free_bytes)

            # Perform actual download
            info = ydl.extract_info(download_url, download=True)
            if info:
                extracted = info.get("title")
                if extracted and not is_generic_title(extracted) and is_generic_title(task.title):
                    task.title = extracted
                task.thumbnail = info.get("thumbnail") or task.thumbnail

                # Track files from info dict
                main_fn = info.get("_filename")
                if isinstance(main_fn, str):
                    task.tracked_files.add(os.path.abspath(main_fn))
                req_downloads = info.get("requested_downloads")
                final_fn = None
                if isinstance(req_downloads, list):
                    for req in req_downloads:
                        if isinstance(req, dict):
                            req_fn = req.get("_filename")
                            if isinstance(req_fn, str):
                                task.tracked_files.add(os.path.abspath(req_fn))
                            # "filepath" is the output after post-processing (e.g. the MP3).
                            post_fn = req.get("filepath")
                            if isinstance(post_fn, str):
                                task.tracked_files.add(os.path.abspath(post_fn))
                                final_fn = post_fn

                # Paths seen while downloading point into the staging folder, not at the result.
                if task.filepath and is_staged(task.filepath):
                    task.filepath = None
                # Prefer the post-processed output; otherwise keep the file detected while downloading
                if final_fn:
                    task.filepath = os.path.abspath(final_fn)
                    task.filename = os.path.basename(final_fn)
                elif not task.filepath and isinstance(main_fn, str):
                    task.filepath = os.path.abspath(main_fn)
                    task.filename = os.path.basename(main_fn)
                elif not task.filepath and isinstance(req_downloads, list) and req_downloads:
                    req = req_downloads[0]
                    if isinstance(req, dict):
                        req_fn = req.get("_filename")
                        if isinstance(req_fn, str):
                            task.filepath = os.path.abspath(req_fn)
                            task.filename = os.path.basename(req_fn)

                # yt-dlp only warns when it cannot move the result out of the staging folder
                # (a file with that name appeared in the download folder meanwhile).
                if task.filepath:
                    left_behind = os.path.join(staging, os.path.basename(task.filepath))
                    if os.path.exists(left_behind):
                        raise DownloadError(
                            f"Finished file was kept in {staging} because "
                            f"{task.filepath} already exists. Move or rename one of them."
                        )

    def _run_ydl_resuming(opts: dict[str, Any]) -> None:
        """Re-run yt-dlp after retry exhaustion as long as the previous run made progress.

        Each run resumes from the .part file (continuedl), so a flaky server only fails
        the task once a whole run of retries passes without receiving any new bytes.
        """
        while True:
            events_before = progress_events
            try:
                _run_ydl(opts)
                return
            except Exception as err:
                if task.cancel_requested or task.pause_requested or not is_resumable_transfer_error(err):
                    raise
                # A run made progress if any stream file grew past its previous high-water mark.
                if progress_events == events_before:
                    raise
                logger.warning(
                    "Task %s exhausted retries after receiving new data; resuming: %s",
                    task.id, console_safe(str(err)),
                )
            check_interruption()

    try:
        try:
            check_interruption()
            _run_ydl_resuming(ydl_opts)
        except Exception as first_err:
            if task.cancel_requested or task.pause_requested or isinstance(first_err, (DownloadCancelledError, DownloadPausedError)):
                raise
            if is_tls_cert_error(first_err):
                if tls_mode == "auto" and not ydl_opts.get("nocheckcertificate"):
                    provider_display = tls_fallback_provider_name(download_url, settings=settings)
                    if provider_display is not None:
                        logger.warning(
                            f"TLS certificate verification failed for task {task.id} ({download_url}): {first_err}. "
                            f"Retrying with TLS verification bypassed for matched provider '{provider_display}' rotating domain."
                        )
                        retry_opts = dict(ydl_opts)
                        retry_opts["nocheckcertificate"] = True
                        _run_ydl_resuming(retry_opts)
                    else:
                        raise ValueError(
                            f"SSL_ERROR: SSL Certificate Verification Failed for {download_url} ({first_err}). "
                            "suggested_fix: Try Permissive Mode in Settings or add domain to Providers if trusted."
                        ) from first_err
                elif tls_mode == "strict":
                    raise ValueError(
                        f"SSL_ERROR: SSL Certificate Verification Failed in strict mode for {download_url} ({first_err}). "
                        "suggested_fix: Try Permissive Mode in Settings or add domain to Providers if trusted."
                    ) from first_err
                else:
                    raise
            else:
                raise

        check_interruption()
        if is_generic_title(task.title):
            task.title = task.filename or f"Video {time.strftime('%Y-%m-%d %H:%M')}"

        task.record_file_size()
        task.progress = 100.0
        task.speed = "0 B/s"
        task.eta = "00:00"
        if not report_status(task, "completed", None):
            raise DownloadCancelledError("Download cancelled by user.")
        logger.info(f"Task {task.id} completed successfully: {task.filename}")

    except Exception as e:  # noqa: BLE001 - top-level thread boundary catches all errors to prevent hung tasks
        is_cancelled = task.cancel_requested or isinstance(e, DownloadCancelledError) or "cancelled by user" in str(e).lower()
        if not is_cancelled and (task.pause_requested or isinstance(e, DownloadPausedError)):
            release_file_handles(download_dir, task.tracked_files)
            task.speed = "0 B/s"
            task.speed_raw = 0
            task.eta = "--:--"
            is_cancelled = not report_status(task, "pausing", None)
        elif not is_cancelled:
            space_err = find_space_error(e)
            if space_err is not None:
                error_message = str(space_err)
            elif is_disk_full_error(e):
                error_message = (
                    f"Disk full: no space left in {download_dir}. Free up space, then retry to resume. ({e})"
                )
            else:
                error_message = str(e)
            is_cancelled = not report_status(task, "failed", error_message)
            if not is_cancelled:
                logger.error("Task %s failed: %s", task.id, console_safe(error_message))
        if is_cancelled:
            report_status(task, "cancelled", None)
            logger.info(f"Task {task.id} was cancelled; its temporary files are removed once the worker exits.")
        del e
        gc.collect()
    finally:
        SPACE_LEDGER.release(task.id)
