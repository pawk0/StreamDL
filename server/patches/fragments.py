"""yt-dlp patches for parallel and resumed fragment downloads (applied by server/patches/__init__.py)."""

import json
import logging
import os
import threading
from collections.abc import Iterator, Mapping, MutableMapping
from functools import wraps
from pathlib import Path
from typing import Any, cast

from yt_dlp.downloader.fragment import FragmentFD

from server.patches.once import patch_once

logger = logging.getLogger("video_dl.patches")

# The fragment context whose fragment the current thread is downloading.
_fragment_download = threading.local()


class _ResumePointGuard(MutableMapping[str, Any]):
    """A fragment download's context as its progress hook sees it.

    The hook records each finished fragment as ctx["fragment_index"], the resume point
    _write_ytdl_file saves after each append. With concurrent_fragment_downloads > 1 the
    hook runs on worker threads, which finish fragments out of order and past a stalled
    one, while the main thread appends them in order. A worker's write landing between
    the main thread setting the index and saving it recorded fragments that were never
    appended, so the next run skipped them and finished a file with holes. Workers
    download from a copy of the context and the main thread sets the index before each
    append, so their writes are dropped; sequential downloads keep the stock behaviour.
    """

    def __init__(self, ctx: dict[str, Any]) -> None:
        self._ctx = ctx

    def __getitem__(self, key: str) -> Any:
        return self._ctx[key]

    def __setitem__(self, key: str, value: Any) -> None:
        downloading = getattr(_fragment_download, "ctx", None)
        if key == "fragment_index" and downloading is not None and downloading is not self._ctx:
            return
        self._ctx[key] = value

    def __delitem__(self, key: str) -> None:
        del self._ctx[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._ctx)

    def __len__(self) -> int:
        return len(self._ctx)


@patch_once
def patch_fragment_resume_point() -> None:
    """Keep parallel fragment workers from moving the saved resume point (see _ResumePointGuard)."""
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_start = fragment_type._start_frag_download
    original_download = fragment_type._download_fragment

    @wraps(original_start)
    def start_frag_download(self: Any, ctx: dict[str, Any], info_dict: Any) -> Any:
        # The progress hook created here keeps whichever context it is given.
        return original_start(self, _ResumePointGuard(ctx), info_dict)

    @wraps(original_download)
    def download_fragment(self: Any, ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        outer = getattr(_fragment_download, "ctx", None)
        _fragment_download.ctx = ctx
        try:
            return original_download(self, ctx, *args, **kwargs)
        finally:
            _fragment_download.ctx = outer

    fragment_type._start_frag_download = start_frag_download
    fragment_type._download_fragment = download_fragment


class _FragmentOutput:
    """The file a fragment download appends to, shared by every thread of the download.

    yt-dlp closes it when a fragment gives up, to release the file before the error
    propagates. With concurrent_fragment_downloads > 1 that happens on a worker thread
    while the appending thread may still be writing earlier fragments, which then failed
    with "write to closed file". Only the appending thread closes it while fragments are
    appended; a close from another thread waits until download_and_append_fragments ends.
    A write that fails is noted, so the append does not save its fragment as done.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        # Thread running download_and_append_fragments for this file, if one is.
        self.appender: int | None = None
        self.close_deferred = False
        self.write_failed = False

    def write(self, data: Any) -> Any:
        try:
            return self._stream.write(data)
        except BaseException:
            self.write_failed = True
            raise

    def flush(self) -> None:
        try:
            self._stream.flush()
        except BaseException:
            self.write_failed = True
            raise

    def close(self) -> None:
        if self.appender is not None and self.appender != threading.get_ident():
            self.close_deferred = True
            return
        self._stream.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


# Key in the .ytdl file's extra_state: the partial file's size when the resume point was saved.
PART_SIZE_STATE_KEY = "video_dl_part_size"


def _saved_part_size(ytdl_path: str) -> int | None:
    """The size the partial file should have, by the .ytdl file; None when it is unknown.

    yt-dlp writes the .ytdl file before opening the partial file, so without one (or with an
    unreadable one, which yt-dlp restarts from) nothing was appended, as at fragment 0.
    """
    try:
        downloader = json.loads(Path(ytdl_path).read_text(encoding="utf-8"))["downloader"]
        index = downloader["current_fragment"]["index"]
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    if not index:
        return 0
    size = (downloader.get("extra_state") or {}).get(PART_SIZE_STATE_KEY)
    # Written before this patch: the size is unknown.
    return size if isinstance(size, int) and size >= 0 else None


def _trim_partial_fragment_file(downloader: Any, ctx: Mapping[str, Any]) -> None:
    """Make a fragment download's partial file match its resume point before yt-dlp resumes.

    yt-dlp resumes after the fragment its .ytdl file names and appends to the partial file as
    it is. A write that failed partway (disk full, a FAT32 drive's 4 GB limit, a dropped
    network drive) or a process killed between writing a fragment and saving the resume point
    leaves extra bytes, which the resumed file kept as a broken or repeated segment. Extra
    bytes are cut off; a file shorter than its resume point is emptied, which yt-dlp restarts.
    """
    if ctx.get("live") is True or not downloader.params.get("continuedl", True):
        return
    if downloader.params.get("_no_ytdl_file"):
        return
    part = downloader.temp_name(ctx["filename"])
    if part == "-":
        return
    try:
        size = Path(part).stat().st_size
    except OSError:
        return
    saved = _saved_part_size(downloader.ytdl_filename(ctx["filename"]))
    if saved is None or size == saved:
        return
    target = saved if size > saved else 0
    try:
        os.truncate(part, target)
    except OSError as err:
        logger.warning("Could not cut %s back to its last appended fragment: %s", part, err)
        return
    if size > saved:
        logger.warning("Discarded %d bytes of %s past its last appended fragment", size - saved, part)
    else:
        logger.warning("%s holds %d of the %d bytes its resume point saved; restarting it", part, size, saved)


@patch_once
def patch_fragment_output() -> None:
    """Share a fragment download's output file safely between its threads (see _FragmentOutput)."""
    # Private downloader methods are missing from the third-party type stubs.
    fragment_type = cast(Any, FragmentFD)
    original_prepare = fragment_type._prepare_frag_download
    original_append_all = fragment_type.download_and_append_fragments
    original_write_ytdl = fragment_type._write_ytdl_file

    @wraps(original_prepare)
    def prepare_frag_download(self: Any, ctx: dict[str, Any]) -> Any:
        _trim_partial_fragment_file(self, ctx)
        result = original_prepare(self, ctx)
        if ctx.get("dest_stream") is not None:
            ctx["dest_stream"] = _FragmentOutput(ctx["dest_stream"])
        return result

    @wraps(original_append_all)
    def download_and_append_fragments(self: Any, ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        output = ctx.get("dest_stream")
        if not isinstance(output, _FragmentOutput):
            return original_append_all(self, ctx, *args, **kwargs)
        output.appender = threading.get_ident()
        try:
            return original_append_all(self, ctx, *args, **kwargs)
        finally:
            output.appender = None
            if output.close_deferred:
                output.close()

    @wraps(original_write_ytdl)
    def write_ytdl_file(self: Any, ctx: dict[str, Any]) -> Any:
        # _append_fragment saves the resume point even when its write raised; the fragment
        # was not appended, so the next run must download it again.
        output = ctx.get("dest_stream")
        if isinstance(output, _FragmentOutput):
            if output.write_failed:
                return None
            # Called after an append, which flushed the file.
            try:
                ctx.setdefault("extra_state", {})[PART_SIZE_STATE_KEY] = os.fstat(output.fileno()).st_size
            except (OSError, ValueError):
                ctx.get("extra_state", {}).pop(PART_SIZE_STATE_KEY, None)
        return original_write_ytdl(self, ctx)

    fragment_type._prepare_frag_download = prepare_frag_download
    fragment_type.download_and_append_fragments = download_and_append_fragments
    fragment_type._write_ytdl_file = write_ytdl_file
