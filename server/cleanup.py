import gc
import io
import logging
import re
import stat
import time
from collections.abc import Iterable
from pathlib import Path

from server.config import load_settings
from server.task import DownloadTask
from server.utils import FORMAT_STREAM_SUFFIX, staging_dir, title_stem

logger = logging.getLogger("video_dl.cleanup")

# Extensions yt-dlp gives the separately downloaded format streams it later merges.
_STREAM_EXTENSIONS = r"(?:mp4|m4a|webm|mkv|mp3|ogg|wav|aac|flv|ts)"


def _is_format_stream_of(stem: str, filename: str) -> bool:
    """Whether a lower-cased filename is a format stream of `stem` (stem.f137.mp4, stem.fhls-1.mp4.part)."""
    return re.match(re.escape(stem) + FORMAT_STREAM_SUFFIX + r"\." + _STREAM_EXTENSIONS + r"(?:\.|$)", filename) is not None


def _absolute(path: str | Path) -> Path:
    """
    An absolute path with its folder resolved but its final name kept, so a symlink is
    matched (and removed) as itself rather than as the file it points to.
    """
    p = Path(path)
    return p.parent.resolve() / p.name


def _lower(path: str | Path) -> Path:
    """The lower-cased form of a path, for case-insensitive comparisons."""
    return Path(str(path).lower())


def _is_task_file(cand: Path, targets: Iterable[Path]) -> bool:
    """
    Checks whether a candidate path strictly matches any tracked target path or its
    partial/format variants. Both sides must already be absolute and lower-cased.
    """
    cand_fn = cand.name

    for t_lower in targets:
        if cand.parent != t_lower.parent:
            continue
        t_fn = t_lower.name

        # 1. Exact match
        if cand_fn == t_fn:
            return True

        # 2. Suffix / fragment match: target.mp4.part, target.mp4.ytdl, target.mp4.part-Frag*.part
        if cand_fn.startswith((t_fn + ".", t_fn + "-")):
            return True

        # 3. Base stream variants (e.g. format streams target.f137.mp4.part or target.temp.mp4)
        base_fn = t_lower.stem
        if base_fn and cand_fn.startswith(base_fn + "."):
            if cand_fn.startswith(base_fn + ".temp.") or cand_fn == (base_fn + ".temp"):
                return True
            if _is_format_stream_of(base_fn, cand_fn):
                return True

    return False


def release_file_handles(
    task_filepaths: Iterable[str | Path] | None = None,
    scan_heap: bool = True,
) -> int:
    """
    Closes open Python file streams matching tracked task filepaths,
    and forces cyclic garbage collection.

    Windows File Lock / Exception Unwinding Rationale:
    When aborting downloads via exceptions in callbacks/hooks (e.g. yt-dlp progress hooks),
    third-party engines often skip cleanup routines like _finish_frag_download.
    Unhandled exception tracebacks retain frame locals and closures in cyclic memory,
    keeping underlying file handles (io.BufferedWriter / _io.FileIO) open and locking files
    on Windows ([WinError 32]).

    yt-dlp opens these files itself, so they can only be found by scanning the heap
    (gc.get_objects()). Only call this once the task's worker has stopped: closing a
    running worker's files under it breaks its writes. With scan_heap=False only the
    garbage collection runs.
    """
    closed_count = 0
    if not scan_heap:
        gc.collect()
        return closed_count

    targets = {_lower(_absolute(p)) for p in task_filepaths or () if p}

    if not targets:
        gc.collect()
        return closed_count

    for obj in gc.get_objects():
        try:
            if isinstance(obj, io.IOBase) and not obj.closed:
                name = getattr(obj, "name", None)
                if name and isinstance(name, str) and _is_task_file(_lower(_absolute(name)), targets):
                    try:
                        obj.close()
                        closed_count += 1
                    except (OSError, ValueError) as close_err:
                        logger.debug("Failed to close handle %s: %s", name, close_err)
        except (AttributeError, TypeError, ValueError, OSError) as inspect_err:
            logger.debug("Handle inspection skipped object: %s", inspect_err)

    gc.collect()
    return closed_count


def remove_file_with_retry(
    filepath: str | Path,
    max_retries: int = 5,
    delay: float = 0.1,
    scan_heap: bool = True,
) -> bool:
    """
    Attempts to remove a file, retrying with bounded backoff if temporarily locked
    by the Windows filesystem.

    NTFS Latency Rationale:
    On Windows NTFS, file handle release by the OS can experience brief latency after
    Python stream close and garbage collection. Bounded retries (default 5 attempts with
    100ms backoff) tolerate this delay before logging warnings or failing.
    Callers that already released the file's handles pass scan_heap=False, so retries
    only collect garbage instead of scanning the heap again.
    """
    for attempt in range(max_retries):
        try:
            # unlink() removes a symlink itself, even one whose target is gone.
            Path(filepath).unlink()
            logger.info("Removed temporary file: %s", filepath)
            return True
        except FileNotFoundError:
            return True
        except OSError as e:
            if attempt < max_retries - 1:
                time.sleep(delay)
                release_file_handles([filepath], scan_heap=scan_heap)
            else:
                logger.warning("Could not remove file %s: %s", filepath, e)
                return False
    return True


def cleanup_task_files(task: DownloadTask, download_dir: str | None = None) -> list[str]:
    """
    Identifies and removes all incomplete, temporary, and fragment files for a cancelled task
    or a failed task that is being cleared, in the download folder and its staging folder.

    Comprehensive Cleanup Matrix:
    Cancellation sweeps purge the following task-associated artifacts:
      - Main output file (if incomplete or cancelled mid-stream)
      - Partial files (*.part)
      - yt-dlp resume state files (*.ytdl)
      - Stream fragments (*-Frag*.part)
      - Intermediate format streams matching strict .f<fmt>. boundaries
        (e.g., .f(\\d+|ba|bv|...).part or format-specific extensions)
      - Temporary outputs modified during the task's lifetime.
    All sweeps are strictly scoped to the task's stems or tracked paths to prevent
    colliding with legitimate user files or concurrent tasks.

    Never call this while a worker is running the task: it closes the task's open files
    and deletes the files the worker is writing.
    """
    if not download_dir:
        settings = load_settings()
        download_dir = settings.get("download_dir")

    if not download_dir or not Path(download_dir).exists():
        return []
    download_path = Path(download_dir)

    target_filename = task.filename or (Path(task.filepath).name if task.filepath else None)
    clean_title = title_stem(task.title)
    task_started_at = task.started_at or task.created_at

    # Build comprehensive target paths for this task
    all_tracked: set[Path] = {_absolute(f) for f in task.tracked_files if f}
    if task.filepath:
        all_tracked.add(_absolute(task.filepath))
    elif target_filename:
        all_tracked.add(_absolute(download_path / target_filename))
    # A title alone is not a target: as a filename it would match every "<title>.*" file, such
    # as "Show.S01E01.mp4" for "Show". The title fallback below matches only partial files.

    # The same names may sit in the staging folder (unfinished) or the download folder
    # (finished, or left there by versions without a staging folder).
    staging = Path(staging_dir(download_dir))
    download_abs, staging_abs = download_path.resolve(), staging.resolve()
    # Path equality and hashing follow the platform's case rules, as os.path.normcase did.
    task_dirs = {download_abs, staging_abs}
    for f in list(all_tracked):
        if f.parent in task_dirs:
            all_tracked.add(download_abs / f.name)
            all_tracked.add(staging_abs / f.name)

    # Close Python file streams belonging to THIS task that its finished worker leaked.
    release_file_handles(all_tracked)

    tracked_lower = {_lower(t) for t in all_tracked}

    deleted: list[str] = []
    try:
        entries = [(fp, download_abs, False) for fp in download_path.iterdir()]
    except OSError:
        logger.exception("Failed to list download directory %s", download_dir)
        return []
    try:
        entries += [(fp, staging_abs, True) for fp in staging.iterdir()]
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Failed to list staging directory %s", staging)

    for fp, folder_abs, staged in entries:
        # lstat() reads the entry itself, so a symlink is judged by the link (including one
        # whose target is gone), not by the file it points to.
        try:
            st = fp.lstat()
        except OSError:
            continue
        if not (stat.S_ISREG(st.st_mode) or (stat.S_ISLNK(st.st_mode) and not fp.is_dir())):
            continue

        should_remove = False
        fp_lower = _lower(folder_abs / fp.name)
        fn_lower = fp_lower.name
        mtime = st.st_mtime

        # Check if the file strictly belongs to this task
        if _is_task_file(fp_lower, tracked_lower):
            # If it is the exact finished output file, only delete if modified during this task run
            # to avoid deleting pre-existing completed files.
            is_exact_output = fp_lower in tracked_lower

            # Anything in the staging folder is unfinished, so only the download folder
            # can hold a completed file that predates this task.
            if is_exact_output and not staged:
                if mtime >= (task_started_at - 2):
                    should_remove = True
            else:
                # Suffixes (.part, .ytdl, -Frag*.part, .temp, .f<fmt>.) belonging to this task
                should_remove = True

        # Fallback: if filename was not known and title was used
        elif not target_filename and clean_title:
            ct_lower = clean_title.lower()
            if fn_lower.startswith(ct_lower + "."):
                is_temp_or_part = any(ext in fn_lower for ext in [".part", ".ytdl", ".temp"])
                is_format_stream = _is_format_stream_of(ct_lower, fn_lower)
                is_title_temp_media = bool(re.search(
                    r"^" + re.escape(ct_lower) + r"\." + _STREAM_EXTENSIONS + r"(\.(part|ytdl|temp))(-frag\d+\.part)?$",
                    fn_lower
                ))
                if (
                    is_format_stream
                    or is_title_temp_media
                    or fn_lower.startswith(ct_lower + ".temp.")
                    or fn_lower == (ct_lower + ".temp")
                    or (
                        is_temp_or_part
                        and mtime >= (task_started_at - 2)
                        and re.match(r"^" + re.escape(ct_lower) + r"\.[a-zA-Z0-9]{2,5}\.(part|ytdl)", fn_lower)
                    )
                ):
                    should_remove = True

        if should_remove and remove_file_with_retry(fp, scan_heap=False):
            deleted.append(str(fp))

    gc.collect()
    if deleted:
        names = [Path(f).name for f in deleted]
        logger.info("Task %s cleanup deleted %d file(s): %s", task.id, len(deleted), names)
    return deleted

