"""yt-dlp patches that keep foreign data out of a download's file.

Three things yt-dlp does not check are checked here (applied by server/patches/__init__.py):

1. A partial file is only continued from the stream it came from. yt-dlp resumes by position
   alone, a byte offset or a fragment index, so after a fresh extraction it would join
   whatever the page now offers to the data saved earlier. Before resuming, a small sample of
   the saved data is requested again and compared. The content decides, not the URL: signed
   URLs change on every extraction. A stream that differs is downloaded from the start.

2. A reply to a fragment request that is not media (an error page or a placeholder image sent
   with HTTP 200) is a failed fragment, so the usual fragment retries apply, instead of being
   appended as if it were media.

3. A finished file that holds a server's text reply fails the download (see reject_text_file).
"""

import glob
import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial, wraps
from pathlib import Path
from typing import Any, cast

from yt_dlp.downloader.common import FileDownloader
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.fragment import FragmentFD, HttpQuietDownloader
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.common import Request
from yt_dlp.networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    IncompleteRead,
    TransportError,
)
from yt_dlp.utils import DownloadError, RetryManager, int_or_none, parse_http_range

from server.diagnostics import redact_message
from server.file_type import foreign_payload, read_foreign_payload, read_text_payload, text_payload
from server.utils import format_bytes

logger = logging.getLogger("video_dl.stream_guard")

# YoutubeDL param: a dict, kept across a task's runs, that records its finished fragmented
# video or audio streams (see _record_finished_stream).
FINISHED_STREAMS_PARAM = "video_dl_finished_streams"

# How much saved data is compared with the server's before a download is resumed.
SAMPLE_BYTES = 16 * 1024

# Key in the .ytdl file's extra_state: describes the last fragment appended.
LAST_FRAGMENT_STATE_KEY = "video_dl_last_fragment"
# Key in a fragment download's context: the resume point until the stream has been checked.
_RESUME_AT = "video_dl_resume_at"

# Formats whose fragments are not audio or video: subtitles, chat and storyboards.
_UNCHECKED_FORMAT_EXTS = frozenset({
    "vtt", "srt", "ass", "ssa", "lrc", "ttml", "tt", "dfxp", "ismt", "sbv", "scc",
    "json", "json3", "srv1", "srv2", "srv3", "xml",
    "mhtml",
})

# How much of a text response a failure message quotes.
TEXT_RESPONSE_QUOTE_CHARS = 120


def quote_text_response(text: str) -> str:
    """The start of a server's text response, redacted, as the end of an error message."""
    quote = " ".join(text.split())[:TEXT_RESPONSE_QUOTE_CHARS]
    return f": {redact_message(quote)!r}" if quote else ""


def reject_text_file(downloader: Any, path: Path) -> None:
    """Fail a download whose finished file is a server's text reply instead of media, and delete it.

    yt-dlp saves any response it cannot recognize as a "direct video link", so a dead stream
    URL that answers 200 with an error message (e.g. after a connection drop) would otherwise
    become a tiny file marked completed. Called before the file is merged, converted or moved
    into the download folder (see server/patches/playable.py).
    """
    try:
        text = read_text_payload(path)
        size = path.stat().st_size
    except OSError as err:
        logger.debug("Could not inspect finished file %s: %s", path, err)
        return
    if text is None:
        return
    path.unlink()
    downloader.report_error(
        f"The server sent a {format_bytes(size)} text response instead of the video{quote_text_response(text)}. "
        "The stream link has probably expired; retry the download to fetch a fresh one."
    )


class NotMediaError(IncompleteRead):
    """The server answered a media request with something else. An IncompleteRead, which yt-dlp retries."""

    def __init__(self, text: str | None, kind: str | None) -> None:
        super().__init__(partial=len(text or ""))
        if text:
            self.msg = f"The server sent a text response instead of the video{quote_text_response(text)}"
        else:
            self.msg = f"The server sent a {kind} instead of the video"
        self.args = (self.msg,)


def apply_stream_guard() -> None:
    """Install the checks. Call once, after the other fragment patches: these wrap them."""
    _patch_fragment_content_check()
    _patch_fragment_resume()
    _patch_file_resume()
    _patch_finished_streams()


@dataclass(frozen=True)
class _Reply:
    """The start of a server's reply to a range request."""

    data: bytes
    # Whether the server honoured the range; otherwise data is the start of the whole resource.
    ranged: bool
    # Size of the whole resource, when the server states it.
    total: int | None


def request_sample(
    downloader: Any, info: Mapping[str, Any], url: str, start: int, end: int | None,
) -> _Reply | None:
    """Up to SAMPLE_BYTES of `url` from `start` (to `end`, exclusive); None if out of range."""
    headers = {
        **{k: v for k, v in (info.get("http_headers") or {}).items() if k.lower() not in ("range", "accept-encoding")},
        "Accept-Encoding": "identity",
        "Range": f"bytes={start}-{'' if end is None else end - 1}",
    }
    extensions = {}
    target = downloader._get_impersonate_target(info) if hasattr(downloader, "_get_impersonate_target") else None
    if target is not None:
        extensions["impersonate"] = target
    try:
        response = downloader.ydl.urlopen(Request(url, info.get("request_data"), headers, extensions=extensions))
    except HTTPError as err:
        err.close()
        if err.status == 416:
            return None
        raise
    try:
        range_start, _, total = parse_http_range(response.headers.get("Content-Range"))
        ranged = range_start == start
        if not ranged and not response.headers.get("Content-Encoding"):
            total = int_or_none(response.headers.get("Content-Length"))
        wanted = SAMPLE_BYTES if end is None else min(SAMPLE_BYTES, end - start)
        data = b""
        while len(data) < wanted and (block := response.read(wanted - len(data))):
            data += block
    finally:
        response.close()
    return _Reply(data, ranged, total)


def _reject_non_media(info: Mapping[str, Any], data: bytes) -> None:
    if info.get("ext") in _UNCHECKED_FORMAT_EXTS:
        return
    text, kind = text_payload(data), foreign_payload(data)
    if text or kind:
        raise NotMediaError(text, kind)


def _with_retries(downloader: Any, check: Callable[[], bool], fragment: int | None = None) -> bool:
    """Run a check that sends a request, retrying as yt-dlp does for a file or a fragment.

    Failing keeps the saved data: nothing shows that it is from another stream.
    """
    if fragment is None:
        retries, report = downloader.params.get("retries"), downloader.report_retry
    else:
        retries = downloader.params.get("fragment_retries")
        report = partial(downloader.report_retry, frag_index=fragment)
    last: Exception | None = None
    for retry in cast(Any, RetryManager)(retries, report):
        try:
            return check()
        except CertificateVerifyError:
            raise
        except (HTTPError, TransportError) as err:
            if fragment is None and (
                isinstance(err, NotMediaError) or (isinstance(err, HTTPError) and err.status < 500)
            ):
                raise
            retry.error = last = err
    # Reached only with ignoreerrors: report_retry raises otherwise.
    raise DownloadError(f"Could not check the partial download: {last}")


def _file_matches(downloader: Any, path: Path, info: Mapping[str, Any]) -> bool:
    """Whether the file the server offers holds, at the same offset, the data `path` ends with."""
    size = path.stat().st_size
    offset = max(0, size - SAMPLE_BYTES)
    with path.open("rb") as f:
        f.seek(offset)
        saved = f.read()
    headers = {k.lower(): v for k, v in (info.get("http_headers") or {}).items()}
    # A format may itself be a range of a larger file.
    range_start, range_end, _ = parse_http_range(headers.get("range"))

    def check() -> bool:
        reply = request_sample(
            downloader, info, info["url"], (range_start or 0) + offset,
            None if range_end is None else range_end + 1,
        )
        if reply is None:
            return False
        if not reply.ranged:
            _reject_non_media(info, reply.data)
            if range_start or offset:
                # The server cannot resume, so yt-dlp would start over as well.
                return False
        return reply.data[:len(saved)] == saved

    return _with_retries(downloader, check)


def _fragments_match(
    downloader: Any, ctx: Mapping[str, Any], info: Mapping[str, Any], fragments: list[dict[str, Any]], resume_at: int,
) -> bool:
    """Whether the stream still has, in the same place, the last fragment that was appended."""
    saved = (ctx.get("extra_state") or {}).get(LAST_FRAGMENT_STATE_KEY)
    fragment = next((f for f in fragments if f["frag_index"] == resume_at), None)
    if (
        fragment is None or not isinstance(saved, dict)
        or saved.get("index") != resume_at or saved.get("total") != ctx.get("total_frags")
    ):
        return False
    byte_range = fragment.get("byte_range")
    start = byte_range["start"] if byte_range else 0
    end = start + SAMPLE_BYTES
    if byte_range:
        end = min(end, byte_range["end"])

    def check() -> bool:
        reply = request_sample(downloader, info, fragment["url"], start, end)
        if reply is None:
            return False
        _reject_non_media(info, reply.data)
        size = byte_range["end"] - start if byte_range and reply.ranged else reply.total
        if size is not None and size != saved.get("size"):
            return False
        return hashlib.sha256(reply.data).hexdigest() == saved.get("sha256")

    return _with_retries(downloader, check, fragment=resume_at)


def _remove_fragment_files(part: str) -> None:
    """Delete the separate fragment files (finished or partial) next to a partial file."""
    path = Path(part)
    for leftover in path.parent.glob(glob.escape(path.name) + "-Frag*"):
        leftover.unlink(missing_ok=True)


def _patch_fragment_content_check() -> None:
    """Fail a fragment that turns out not to be media, before it counts as downloaded."""
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_start = fragment_type._start_frag_download

    @wraps(original_start)
    def start_frag_download(self: Any, ctx: dict[str, Any], info_dict: Mapping[str, Any]) -> Any:
        # The raw reply is checked, before decryption, and by content: hosts do send real
        # video with a text Content-Type. Runs before yt-dlp's own hook, which counts the
        # fragment as done and would move the resume point past it.
        def reject_non_media_fragment(status: Mapping[str, Any]) -> None:
            if status.get("status") != "finished":
                return
            path = Path(status["filename"])
            try:
                text, kind = read_text_payload(path), read_foreign_payload(path)
            except OSError as err:
                logger.debug("Could not inspect fragment %s: %s", path, err)
                return
            if text or kind:
                # Left in place, it would pass for an already downloaded fragment.
                path.unlink()
                raise NotMediaError(text, kind)

        if info_dict.get("ext") not in _UNCHECKED_FORMAT_EXTS:
            ctx["dl"].add_progress_hook(reject_non_media_fragment)
        return original_start(self, ctx, info_dict)

    fragment_type._start_frag_download = start_frag_download


def _patch_fragment_resume() -> None:
    """Check an HLS or DASH stream against its partial file before appending to it.

    The downloaders skip the fragments before the resume point while they read the manifest.
    They are shown a resume point of 0 instead, so that the fragment to compare is listed, and
    the fragments already appended are dropped here once the stream is known to be the same.
    That also avoids two yt-dlp faults when resuming HLS: it appended the initialization
    fragment (EXT-X-MAP) again, and it numbered the remaining fragments from the wrong media
    sequence, which is the IV of AES-128 streams that do not state one.
    """
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_begin = fragment_type._prepare_and_start_frag_download
    original_append_all = fragment_type.download_and_append_fragments
    original_read = fragment_type._read_fragment

    @wraps(original_begin)
    def prepare_and_start_frag_download(self: Any, ctx: dict[str, Any], info_dict: Any) -> None:
        original_begin(self, ctx, info_dict)
        if not isinstance(self, (HlsFD, DashSegmentsFD)) or ctx.get("live") or ctx["tmpfilename"] == "-":
            return
        if ctx["fragment_index"]:
            ctx[_RESUME_AT] = ctx["fragment_index"]
            ctx["fragment_index"] = 0
        else:
            # Nothing was appended, so nothing tells which stream these came from.
            _remove_fragment_files(ctx["tmpfilename"])

    @wraps(original_append_all)
    def download_and_append_fragments(self: Any, ctx: dict[str, Any], fragments: Any, info_dict: Any, **kwargs: Any) -> Any:
        resume_at = ctx.pop(_RESUME_AT, None)
        if resume_at is None:
            return original_append_all(self, ctx, fragments, info_dict, **kwargs)
        fragments = list(fragments)
        try:
            matches = _fragments_match(self, ctx, info_dict, fragments, resume_at)
        except BaseException:
            ctx["dest_stream"].close()
            raise
        if matches:
            ctx["fragment_index"] = resume_at
            fragments = [f for f in fragments if f["frag_index"] > resume_at]
        else:
            logger.warning("%s is from a different stream; restarting it", ctx["tmpfilename"])
            ctx["dest_stream"].close()
            Path(ctx["tmpfilename"]).unlink(missing_ok=True)
            Path(self.ytdl_filename(ctx["filename"])).unlink(missing_ok=True)
            # Emptied in place: the subtitle packer keeps a reference to it.
            ctx.get("extra_state", {}).clear()
            prepare_and_start_frag_download(self, ctx, info_dict)
        return original_append_all(self, ctx, fragments, info_dict, **kwargs)

    @wraps(original_read)
    def read_fragment(self: Any, ctx: dict[str, Any]) -> Any:
        # Called right before the fragment is decrypted and appended; the resume point, with
        # extra_state, is saved right after.
        content = original_read(self, ctx)
        if content:
            ctx.setdefault("extra_state", {})[LAST_FRAGMENT_STATE_KEY] = {
                "index": ctx["fragment_index"],
                "total": ctx.get("total_frags"),
                "size": len(content),
                "sha256": hashlib.sha256(content[:SAMPLE_BYTES]).hexdigest(),
            }
        return content

    fragment_type._prepare_and_start_frag_download = prepare_and_start_frag_download
    fragment_type.download_and_append_fragments = download_and_append_fragments
    fragment_type._read_fragment = read_fragment


def _patch_file_resume() -> None:
    """Check a single file against its partial file before continuing it."""
    http_type = cast(Any, HttpFD)
    original_download = http_type.real_download

    @wraps(original_download)
    def real_download(self: Any, filename: str, info_dict: Any) -> Any:
        part = self.temp_name(filename)
        # A fragment's own partial file belongs to a stream that was checked as a whole.
        if not isinstance(self, HttpQuietDownloader) and self.params.get("continuedl", True) and part != filename:
            # The same name may have been an HLS or DASH download until now.
            Path(self.ytdl_filename(filename)).unlink(missing_ok=True)
            _remove_fragment_files(part)
            path = Path(part)
            if path.is_file() and path.stat().st_size and not _file_matches(self, path, info_dict):
                logger.warning("%s cannot be continued from this source; restarting it", part)
                path.unlink()
        return original_download(self, filename, info_dict)

    http_type.real_download = real_download


def _is_stream_part(filename: str, info: Mapping[str, Any]) -> bool:
    """Whether a file is one of the separate streams (name.f<format>.ext) yt-dlp merges later."""
    format_id = info.get("format_id")
    return bool(format_id) and Path(filename).stem.endswith(f".f{format_id}")


def _patch_finished_streams() -> None:
    """Check separate video and audio streams that finished in an earlier run.

    yt-dlp takes such a file as it is and merges it with the other stream, which a later run
    may have extracted from a different video. A single file is complete on its own and is
    left alone.
    """
    downloader_type = cast(Any, FileDownloader)
    fragment_type = cast(Any, FragmentFD)
    original_download = downloader_type.download
    original_finish = fragment_type._finish_frag_download

    @wraps(original_finish)
    def finish_frag_download(self: Any, ctx: dict[str, Any], info_dict: Any) -> Any:
        # Finishing deletes the .ytdl file; it still describes what the finished file holds.
        finished = self.params.get(FINISHED_STREAMS_PARAM)
        filename = ctx["filename"]
        state = None
        if isinstance(finished, dict) and _is_stream_part(filename, info_dict):
            try:
                state = Path(self.ytdl_filename(filename)).read_text(encoding="utf-8")
            except OSError as err:
                logger.debug("No resume state for %s: %s", filename, err)
        result = original_finish(self, ctx, info_dict)
        if result and state is not None and isinstance(finished, dict):
            finished[filename] = (state, Path(filename).stat().st_size)
        return result

    @wraps(original_download)
    def download(self: Any, filename: Any, info_dict: Any, *args: Any, **kwargs: Any) -> Any:
        finished = self.params.get(FINISHED_STREAMS_PARAM)
        if isinstance(finished, dict) and isinstance(filename, str) and _is_stream_part(filename, info_dict):
            path = Path(filename)
            if path.is_file():
                if isinstance(self, HttpFD):
                    if not _file_matches(self, path, info_dict):
                        logger.warning("%s is from a different stream; downloading it again", filename)
                        path.unlink()
                elif isinstance(self, (HlsFD, DashSegmentsFD)):
                    state, size = finished.pop(filename, (None, None))
                    if state is not None and path.stat().st_size == size:
                        # Unfinish it: resuming checks it, and then has nothing left to download.
                        Path(self.ytdl_filename(filename)).write_text(state, encoding="utf-8")
                        path.replace(self.temp_name(filename))
                    else:
                        path.unlink()
        return original_download(self, filename, info_dict, *args, **kwargs)

    fragment_type._finish_frag_download = finish_frag_download
    downloader_type.download = download
