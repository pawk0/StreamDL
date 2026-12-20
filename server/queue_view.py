"""The queue as the dashboard sees it: counters, limits, free space and the task list.

Shared by /api/status, /api/queue and the event publisher's snapshots.
"""

from collections import Counter
from typing import Any

from server.config import Settings, load_settings, min_free_space_bytes
from server.diskspace import disk_summary
from server.downloader import DownloadManager
from server.models import QueueResponse
from server.task import ACTIVE_STATUSES, TaskStatus, remaining_bytes
from server.utils import format_bytes


def queue_summary(settings: Settings, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Counters, limits and free space shared by /api/status and the queue snapshot."""
    statuses: Counter[TaskStatus] = Counter(t["status"] for t in tasks)
    remaining = [remaining_bytes(t) for t in tasks]
    left = sum(r for r in remaining if r)
    return {
        "active_count": sum(statuses[s] for s in ACTIVE_STATUSES),
        "queued_count": statuses["queued"],
        "remaining_bytes": left,
        "remaining_size_str": format_bytes(left) if left else None,
        "remaining_unknown_count": remaining.count(None),
        "max_concurrent": settings["max_concurrent"],
        "max_concurrent_per_provider": settings["max_concurrent_per_provider"],
        "download_dir": settings["download_dir"],
        "disk": disk_summary(settings["download_dir"], min_free_space_bytes(settings)),
    }


def queue_snapshot(manager: DownloadManager) -> dict[str, Any]:
    """The full queue view served by /api/queue and published to event subscribers."""
    settings = load_settings()
    tasks = manager.get_all_tasks()
    return QueueResponse.model_validate(
        {"tasks": tasks, "providers": settings["providers"], **queue_summary(settings, tasks)}
    ).model_dump()
