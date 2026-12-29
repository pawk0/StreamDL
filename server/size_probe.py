"""Looks up how large a queued task's download will be, without downloading it."""

import logging
from collections.abc import Mapping
from typing import Any

from yt_dlp.networking import HEADRequest
from yt_dlp.networking.exceptions import RequestError

from server.config import load_settings, tls_fallback_provider
from server.diagnostics import redact_message, redact_url
from server.diskspace import SpaceEstimate, best_estimate
from server.engine import estimate_task_space, hinted_estimate, resolve_stream, single_http_format_url
from server.providers import resolve_url
from server.ratelimit import group_held
from server.resolvers import UrlResolver
from server.streams import stream_type_from_info
from server.task import DownloadTask, raise_if_interrupted
from server.ydl_options import open_ydl, task_ydl_options

logger = logging.getLogger("video_dl.size_probe")


def _ignore_hook(_d: Mapping[str, Any]) -> None:
    """Progress and post-processing hook for runs that download nothing."""


def _head_estimate(ydl: Any, info: Mapping[str, Any]) -> SpaceEstimate | None:
    """The Content-Length of a single plain-HTTP format, read with a HEAD request.

    Direct media links carry no size in yt-dlp's metadata. None when the format is not
    one plain-HTTP file or the server does not answer with a usable length.
    """
    url = single_http_format_url(info)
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
    url, headers = resolve_stream(task, resolver or resolve_url)
    opts = task_ydl_options(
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
