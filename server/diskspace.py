"""Free-space probing and admission checks for the download folder.

Downloads are refused before they start when the folder's filesystem cannot hold the
estimated output plus the configured reserve, and stopped when free space drops below
the reserve mid-download. A ledger keeps concurrent downloads from each counting the
same free bytes.
"""

import errno
import logging
import shutil
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from server.utils import format_bytes

logger = logging.getLogger("video_dl.diskspace")

MIB = 1024 * 1024

# Dashboard snapshots are taken several times a second; reuse a recent reading.
DASHBOARD_CACHE_SECONDS = 2.0

_DISK_FULL_ERRNOS = frozenset(
    code for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if code is not None
)
_DISK_FULL_MARKERS = (
    "no space left on device",
    "there is not enough space on the disk",
    "disk quota exceeded",
)


class InsufficientDiskSpaceError(Exception):
    """The download folder lacks the free space a download needs."""


@dataclass(frozen=True)
class DiskUsage:
    free: int
    total: int
    device: int


# How a size estimate was found, best first:
#   exact     the source's reported size of the selected format(s)
#   measured  a response length for the selected format's own URL
#   approx    the source's approximate size
#   bitrate   bitrate x duration
#   hint      a length the browser saw, maybe for another version of the media
#   stated    a size the page states for the file, such as a download button's "72.33 Mb"
EstimateKind = Literal["exact", "measured", "approx", "bitrate", "hint", "stated"]
ESTIMATE_RANK: dict[EstimateKind, int] = {"exact": 0, "measured": 1, "approx": 2, "bitrate": 3, "hint": 4, "stated": 5}


def replaces_estimate(current: EstimateKind | None, new: EstimateKind) -> bool:
    """Whether an estimate of kind `new` replaces one of kind `current`: the same or better wins."""
    return current is None or ESTIMATE_RANK[new] <= ESTIMATE_RANK[current]


@dataclass(frozen=True)
class SpaceEstimate:
    """Bytes a download will write, plus the peak extra a post-processing copy needs."""

    download: int
    peak_extra: int = 0
    kind: EstimateKind = "exact"


def best_estimate(*estimates: SpaceEstimate | None) -> SpaceEstimate | None:
    """The best-ranked of the given estimates; the earliest wins a tie."""
    found = [e for e in estimates if e is not None]
    return min(found, key=lambda e: ESTIMATE_RANK[e.kind]) if found else None


def _existing_ancestor(path: str) -> Path | None:
    """The path itself, or its closest existing parent (the folder may not exist yet)."""
    current = Path(path).absolute()
    while not current.is_dir():
        if current.parent == current:
            return None
        current = current.parent
    return current


def probe_disk(path: str) -> DiskUsage | None:
    """Free and total bytes of the filesystem holding `path`, or None when unreadable."""
    if not path:
        return None
    target = _existing_ancestor(path)
    if target is None:
        return None
    try:
        usage = shutil.disk_usage(target)
        device = target.stat().st_dev
    except OSError as err:
        logger.debug("Could not read disk usage for %s: %s", target, err)
        return None
    return DiskUsage(free=usage.free, total=usage.total, device=device)


_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, DiskUsage | None]] = {}


def cached_probe_disk(path: str, max_age: float = DASHBOARD_CACHE_SECONDS) -> DiskUsage | None:
    """probe_disk() reused for `max_age` seconds, so frequent snapshots stay identical."""
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(path)
        if hit and now - hit[0] < max_age:
            return hit[1]
    usage = probe_disk(path)
    with _cache_lock:
        _cache[path] = (now, usage)
    return usage


def clear_disk_cache() -> None:
    with _cache_lock:
        _cache.clear()


def disk_summary(path: str | None, min_free_bytes: int) -> dict[str, Any] | None:
    """Dashboard view of the download folder's free space, or None when it cannot be read."""
    usage = cached_probe_disk(path) if path else None
    if usage is None:
        return None
    used = max(0, usage.total - usage.free)
    return {
        "path": path,
        "free_bytes": usage.free,
        "total_bytes": usage.total,
        "free_str": format_bytes(usage.free),
        "total_str": format_bytes(usage.total),
        "used_percent": round(used / usage.total * 100, 1) if usage.total else 0.0,
        "min_free_bytes": min_free_bytes,
        "min_free_str": format_bytes(min_free_bytes),
        "low": usage.free < min_free_bytes,
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _format_size(fmt: Mapping[str, Any], duration: float | None) -> tuple[int, EstimateKind] | None:
    """A format's size and how it was found: exact, then approximate, then bitrate x duration."""
    size = _number(fmt.get("filesize"))
    if size:
        return int(size), "exact"
    size = _number(fmt.get("filesize_approx"))
    if size:
        return int(size), "approx"
    tbr = _number(fmt.get("tbr"))
    length = _number(fmt.get("duration")) or duration
    if tbr and length:
        # tbr is in kbit/s.
        return int(tbr * 1000 / 8 * length), "bitrate"
    return None


def _writes_copy(fmt: Mapping[str, Any]) -> bool:
    # HLS output is remuxed by ffmpeg (FixupM3u8), which writes a full second copy.
    return str(fmt.get("protocol") or "").startswith("m3u8")


def estimate_required_space(
    info: Any, extract_audio_kbps: float | None = None, remux: bool = False,
) -> SpaceEstimate | None:
    """Estimate the disk space a download of yt-dlp's selected format(s) needs at peak.

    Merging separate video and audio streams, and remuxing HLS, write the output while
    the downloaded parts still exist, so those cases need the output size again.
    Audio extraction (`extract_audio_kbps`, the target bitrate) likewise writes the
    converted file next to the source: bitrate x duration, or the source size when the
    duration is unknown. So does moving a single file into another container (`remux`);
    a merge or an HLS remux writes that container directly, so its copy is not counted twice.
    Returns None when the size cannot be estimated.
    """
    estimate = _estimate_download(info)
    if estimate is not None and remux and not estimate.peak_extra:
        estimate = replace(estimate, peak_extra=estimate.download)
    if estimate is None or not extract_audio_kbps:
        return estimate
    duration = _number(info.get("duration")) if isinstance(info, dict) else None
    extracted = int(extract_audio_kbps * 1000 / 8 * duration) if duration else estimate.download
    return SpaceEstimate(
        download=estimate.download, peak_extra=estimate.peak_extra + extracted, kind=estimate.kind,
    )


def _estimate_download(info: Any) -> SpaceEstimate | None:
    """Bytes the selected format(s) download, plus any merge or HLS remux copy."""
    if not isinstance(info, dict):
        return None
    duration = _number(info.get("duration"))
    parts = info.get("requested_formats")
    if isinstance(parts, list) and parts:
        formats = [p for p in parts if isinstance(p, dict)]
        sizes = [s for p in formats if (s := _format_size(p, duration)) is not None]
        if formats and len(sizes) == len(formats):
            total = sum(size for size, _ in sizes)
            # A sum is only as good as its roughest part.
            kind = max((k for _, k in sizes), key=ESTIMATE_RANK.__getitem__)
            needs_copy = len(formats) > 1 or any(_writes_copy(p) for p in formats)
            return SpaceEstimate(download=total, peak_extra=total if needs_copy else 0, kind=kind)
    found = _format_size(info, None)
    if found is None:
        return None
    size, kind = found
    return SpaceEstimate(download=size, peak_extra=size if _writes_copy(info) else 0, kind=kind)


def bytes_on_disk(paths: Iterable[str]) -> int:
    """Combined size of the files in `paths` that currently exist."""
    total = 0
    for path in list(paths):
        try:
            total += Path(path).stat().st_size
        except OSError:
            continue
    return total


@dataclass
class _Claim:
    device: int
    need: int
    baseline: int
    files: set[str]

    def outstanding(self) -> int:
        """Bytes this download is still expected to write."""
        written = max(0, bytes_on_disk(self.files) - self.baseline)
        return max(0, self.need - written)


class SpaceLedger:
    """Tracks space promised to running downloads so admission checks do not double-count it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claims: dict[str, _Claim] = {}

    def claim(
        self,
        task_id: str,
        directory: str,
        estimate: SpaceEstimate | None,
        files: set[str],
        min_free_bytes: int,
    ) -> None:
        """Reserve space for a download or raise InsufficientDiskSpaceError.

        `files` is the task's live tracked-file set; bytes already in it (a resumed
        partial download) count towards the estimate. An unknown estimate only has
        to leave the reserve free. When free space cannot be read the check is skipped.
        """
        with self._lock:
            self._claims.pop(task_id, None)
            usage = probe_disk(directory)
            if usage is None:
                logger.debug("Skipping disk-space check for task %s: %s unreadable", task_id, directory)
                return
            existing = bytes_on_disk(files)
            need = 0
            if estimate is not None:
                need = max(0, estimate.download - existing) + estimate.peak_extra
            committed = sum(
                c.outstanding() for c in self._claims.values() if c.device == usage.device
            )
            available = max(0, usage.free - committed)
            if available < need + min_free_bytes:
                raise InsufficientDiskSpaceError(
                    insufficient_space_message(directory, need if estimate is not None else None, min_free_bytes, available, committed)
                )
            self._claims[task_id] = _Claim(usage.device, need, existing, files)

    def release(self, task_id: str) -> None:
        with self._lock:
            self._claims.pop(task_id, None)


SPACE_LEDGER = SpaceLedger()


def insufficient_space_message(
    directory: str,
    need: int | None,
    min_free_bytes: int,
    available: int,
    committed: int = 0,
) -> str:
    if need is not None:
        wanted = f"about {format_bytes(need)}"
        if min_free_bytes:
            wanted += f" plus the {format_bytes(min_free_bytes)} free-space reserve"
    else:
        wanted = f"the {format_bytes(min_free_bytes)} free-space reserve"
    message = f"Not enough disk space in {directory}: needs {wanted}, but only {format_bytes(available)} is available"
    if committed:
        message += f" ({format_bytes(committed)} is set aside for other running downloads)"
    return message + ". Free up space, then retry."


def ensure_reserve(directory: str, min_free_bytes: int) -> None:
    """Raise InsufficientDiskSpaceError when free space has dropped below the reserve."""
    if min_free_bytes <= 0:
        return
    usage = probe_disk(directory)
    if usage is not None and usage.free < min_free_bytes:
        raise InsufficientDiskSpaceError(
            f"Download stopped: free space in {directory} fell to {format_bytes(usage.free)}, "
            f"below the {format_bytes(min_free_bytes)} reserve. Free up space, then retry to resume."
        )


def error_chain(err: BaseException | None) -> Iterator[BaseException]:
    """`err` and the errors it wraps: yt-dlp's DownloadError.exc_info, then __cause__/__context__."""
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        yield err
        exc_info = getattr(err, "exc_info", None)
        wrapped = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
        err = wrapped if isinstance(wrapped, BaseException) else (err.__cause__ or err.__context__)


def find_space_error(err: BaseException | None) -> InsufficientDiskSpaceError | None:
    """The InsufficientDiskSpaceError behind `err`, if any (yt-dlp may wrap hook errors)."""
    return next((e for e in error_chain(err) if isinstance(e, InsufficientDiskSpaceError)), None)


def is_disk_full_error(err: BaseException | None) -> bool:
    """True when `err` (or an error it wraps) reports a full disk or exhausted quota."""
    for e in error_chain(err):
        if isinstance(e, OSError) and e.errno in _DISK_FULL_ERRNOS:
            return True
        if any(marker in str(e).lower() for marker in _DISK_FULL_MARKERS):
            return True
    return False
