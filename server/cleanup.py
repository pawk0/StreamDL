import gc
import io
import logging
import re
import stat
import time
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

from server.config import load_settings
from server.task import DownloadTask
from server.utils import FORMAT_STREAM_SUFFIX, staging_dir, title_stem

logger = logging.getLogger("video_dl.cleanup")

# Extensions yt-dlp gives the separately downloaded format streams it later merges.
_STREAM_EXTENSIONS = r"(?:mp4|m4a|webm|mkv|mp3|ogg|wav|aac|flv|ts)"

# File times can be coarser than the clock a task's start is taken from.
_MTIME_TOLERANCE_SECONDS = 2


def _is_format_stream_of(stem: str, filename: str) -> bool:
    """Whether a lower-cased filename is a format stream of `stem` (stem.f137.mp4, stem.fhls-1.mp4.part)."""
    return re.match(re.escape(stem) + FORMAT_STREAM_SUFFIX + r"\." + _STREAM_EXTENSIONS + r"(?:\.|$)", filename) is not None


def _is_stream_variant_of(stem: str, filename: str) -> bool:
    """Whether a lower-cased filename is a format stream or a merge or fixup output (stem.temp.mp4) of `stem`."""
    return filename == f"{stem}.temp" or filename.startswith(f"{stem}.temp.") or _is_format_stream_of(stem, filename)


def _is_partial_of_title(stem: str, filename: str, recent: bool) -> bool:
    """Whether a lower-cased filename is an unfinished file of a task known only by its title's `stem`.

    Never matches a finished file: "show.s01e01.mp4" may belong to another download than "show".
    A partial file with an unusual extension counts only when it is `recent`.
    """
    if _is_stream_variant_of(stem, filename):
        return True
    name = re.escape(stem)
    if re.match(rf"{name}\.{_STREAM_EXTENSIONS}\.(?:part|ytdl|temp)(?:-frag\d+\.part)?$", filename):
        return True
    return recent and re.match(rf"{name}\.[a-z0-9]{{2,5}}\.(?:part|ytdl)", filename) is not None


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
        if t_lower.stem and _is_stream_variant_of(t_lower.stem, cand_fn):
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


class _Candidate(NamedTuple):
    """A file found in the download or staging folder."""

    path: Path
    # The absolute, lower-cased path, as targets are compared.
    key: Path
    mtime: float
    # In the staging folder, where every file is unfinished.
    staged: bool


def _task_targets(task: DownloadTask, download_abs: Path, staging_abs: Path) -> set[Path]:
    """The absolute paths a task is known to have written, in both folders its files can be in.

    The title is not one: as a filename it would match every "<title>.*" file, such as
    "Show.S01E01.mp4" for "Show" (see _is_partial_of_title).
    """
    targets = {_absolute(f) for f in task.tracked_files if f}
    if task.filepath:
        targets.add(_absolute(task.filepath))
    elif task.filename:
        targets.add(_absolute(download_abs / task.filename))

    # The same names may sit in the staging folder (unfinished) or the download folder
    # (finished, or left there by versions without a staging folder).
    # Path equality and hashing follow the platform's case rules, as os.path.normcase did.
    folders = (download_abs, staging_abs)
    names = {f.name for f in targets if f.parent in folders}
    return targets | {folder / name for folder in folders for name in names}


def _list_candidates(download_path: Path, staging: Path) -> Iterator[_Candidate]:
    """The files in both folders. Each one is examined only when it is reached; subfolders are skipped."""
    try:
        entries = [(path, download_path.resolve(), False) for path in download_path.iterdir()]
    except OSError:
        logger.exception("Failed to list download directory %s", download_path)
        return
    try:
        entries += [(path, staging.resolve(), True) for path in staging.iterdir()]
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Failed to list staging directory %s", staging)

    for path, folder_abs, staged in entries:
        # lstat() reads the entry itself, so a symlink is judged by the link (including one
        # whose target is gone), not by the file it points to.
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) or (stat.S_ISLNK(st.st_mode) and not path.is_dir()):
            yield _Candidate(path, _lower(folder_abs / path.name), st.st_mtime, staged)


def _should_remove(
    candidate: _Candidate, targets: Collection[Path], title: str | None, started_at: float,
) -> bool:
    """Whether a file belongs to a stopped task and is not a finished file from before it.

    `targets` are the task's paths, lower-cased. `title` is its lower-cased title stem when
    no output file is known, else None.
    """
    recent = candidate.mtime >= started_at - _MTIME_TOLERANCE_SECONDS
    if _is_task_file(candidate.key, targets):
        # Only the output's exact name in the download folder can be a finished file that
        # predates this task. Suffixed names (.part, .ytdl, -Frag*.part, .temp, .f<fmt>.)
        # and anything in the staging folder are unfinished.
        may_predate_task = candidate.key in targets and not candidate.staged
        return recent or not may_predate_task
    return title is not None and _is_partial_of_title(title, candidate.key.name, recent)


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
    download_path = Path(download_dir or load_settings()["download_dir"])
    if not download_path.exists():
        return []
    staging = Path(staging_dir(str(download_path)))
    targets = _task_targets(task, download_path.resolve(), staging.resolve())

    # Close Python file streams belonging to THIS task that its finished worker leaked.
    release_file_handles(targets)

    targets_lower = {_lower(t) for t in targets}
    clean_title = title_stem(task.title)
    output_known = bool(task.filename or task.filepath)
    title = clean_title.lower() if clean_title and not output_known else None
    started_at = task.started_at or task.created_at

    deleted = [
        str(candidate.path)
        for candidate in _list_candidates(download_path, staging)
        if _should_remove(candidate, targets_lower, title, started_at)
        and remove_file_with_retry(candidate.path, scan_heap=False)
    ]

    gc.collect()
    if deleted:
        names = [Path(f).name for f in deleted]
        logger.info("Task %s cleanup deleted %d file(s): %s", task.id, len(deleted), names)
    return deleted
