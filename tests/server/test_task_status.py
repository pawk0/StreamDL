import ast
from pathlib import Path
from typing import get_args

import pytest

from server.task import (
    ACTIVE_STATUSES,
    CLEARABLE_STATUSES,
    FINAL_STATUSES,
    LIVE_STATUSES,
    PAUSABLE_STATUSES,
    WORKER_STATUSES,
    DownloadTask,
    TaskStatus,
    apply_worker_status,
)


def make_task(status: TaskStatus, *, cancel=False, pause=False, resume=False) -> DownloadTask:
    task = DownloadTask("t", "https://example.com/a.mp4")
    task.status = status
    task.cancel_requested = cancel
    task.pause_requested = pause
    task.resume_requested = resume
    return task


@pytest.mark.parametrize(("current", "flags", "reported", "expected_status", "accepted"), [
    # Normal progress through a download.
    ("queued", {}, "downloading", "downloading", True),
    ("downloading", {}, "processing", "processing", True),
    ("processing", {}, "downloading", "downloading", True),
    ("processing", {}, "completed", "completed", True),
    ("downloading", {}, "failed", "failed", True),
    # A requested pause outranks progress reports; the worker's own stop keeps "resuming".
    ("pausing", {"pause": True}, "downloading", "pausing", True),
    ("resuming", {"pause": True, "resume": True}, "processing", "resuming", True),
    ("downloading", {"pause": True}, "pausing", "pausing", True),
    ("resuming", {"pause": True, "resume": True}, "pausing", "resuming", True),
    # A download that finished as the pause arrived is complete, not paused.
    ("pausing", {"pause": True}, "completed", "completed", True),
    # A requested cancellation overrules everything but "cancelled".
    ("cancelled", {"cancel": True}, "downloading", "cancelled", False),
    ("cancelled", {"cancel": True}, "completed", "cancelled", False),
    ("cancelled", {"cancel": True}, "failed", "cancelled", False),
    ("cancelled", {"cancel": True}, "pausing", "cancelled", False),
    ("downloading", {"cancel": True}, "completed", "downloading", False),
    ("cancelled", {"cancel": True}, "cancelled", "cancelled", True),
    ("downloading", {"cancel": True}, "cancelled", "cancelled", True),
    # Final statuses are never replaced.
    ("completed", {}, "downloading", "completed", False),
    ("failed", {}, "completed", "failed", False),
    ("completed", {}, "cancelled", "completed", False),
    ("failed", {}, "cancelled", "failed", False),
])
def test_worker_status_transitions(current, flags, reported, expected_status, accepted):
    task = make_task(current, **flags)
    assert apply_worker_status(task, reported, "boom" if reported == "failed" else None) is accepted
    assert task.status == expected_status
    # to_dict reports the stored status as is; no request flag rewrites it.
    assert task.to_dict()["status"] == expected_status


def test_final_report_records_outcome_and_clears_requests():
    task = make_task("pausing", pause=True, resume=True)
    assert apply_worker_status(task, "completed") is True
    assert task.completed_at is not None
    assert (task.pause_requested, task.resume_requested) == (False, False)

    failed = make_task("downloading")
    assert apply_worker_status(failed, "failed", "HTTP 404") is True
    assert failed.error_message == "HTTP 404"
    assert failed.completed_at is not None

    pausing = make_task("downloading", pause=True)
    assert apply_worker_status(pausing, "pausing") is True
    assert pausing.completed_at is None


def test_reset_for_retry_clears_the_attempt_but_keeps_the_output():
    task = make_task("failed", cancel=True, pause=True, resume=True)
    task.error_message = "HTTP 500"
    task.progress = 42.0
    task.speed, task.speed_raw, task.eta = "1 MB/s", 1_000_000, "00:10"
    task.started_at, task.completed_at, task.file_size = 1.0, 2.0, 123
    task.output_template = "/downloads/video.%(ext)s"
    task.tracked_files = {"/downloads/video.mp4.part"}
    task.downloaded_bytes = 500

    task.reset_for_retry()

    assert (task.cancel_requested, task.pause_requested, task.resume_requested) == (False, False, False)
    assert task.error_message is None
    assert task.progress == 0.0
    assert (task.speed, task.speed_raw, task.eta) == ("0 B/s", 0, "--:--")
    assert (task.started_at, task.completed_at, task.file_size) == (None, None, None)
    # The retry writes to the same file and may continue the partial download.
    assert task.output_template == "/downloads/video.%(ext)s"
    assert task.tracked_files == {"/downloads/video.mp4.part"}
    assert task.downloaded_bytes == 500
    # Status belongs to the manager.
    assert task.status == "failed"


def test_reset_for_run_clears_what_the_last_run_showed():
    task = DownloadTask("again", "https://site.example/v")
    left_behind = {
        "speed": "1.0 MB/s", "speed_raw": 1, "eta": "00:09", "rate_limited": True, "active_fragments": 2,
        "post_processing": True, "verifying": True, "verify_progress": 40.0,
        "processing_step": "merging", "processing_progress": 50.0, "warning": "Shorter than the site says.",
    }
    fresh = {name: getattr(task, name) for name in left_behind}
    for name, value in left_behind.items():
        setattr(task, name, value)

    task.reset_for_run()

    assert {name: getattr(task, name) for name in left_behind} == fresh


def test_clear_pause_requests_leaves_cancellation():
    task = make_task("resuming", cancel=True, pause=True, resume=True)
    task.clear_pause_requests()
    assert (task.cancel_requested, task.pause_requested, task.resume_requested) == (True, False, False)


@pytest.mark.parametrize("status", ["queued", "paused", "resuming", "bogus"])
def test_workers_cannot_report_manager_statuses(status):
    with pytest.raises(ValueError, match="cannot report"):
        apply_worker_status(make_task("downloading"), status)


def test_status_sets_partition_every_status():
    every = set(get_args(TaskStatus))
    # Each status is either final or live, never both.
    assert every == FINAL_STATUSES | LIVE_STATUSES
    assert FINAL_STATUSES.isdisjoint(LIVE_STATUSES)
    assert CLEARABLE_STATUSES.issubset(FINAL_STATUSES)
    assert ACTIVE_STATUSES.issubset(LIVE_STATUSES)
    assert PAUSABLE_STATUSES.issubset(LIVE_STATUSES)
    assert WORKER_STATUSES.issubset(every)


def _is_task_status(node: ast.expr) -> bool:
    """A `status` name, a `.status` attribute or a `["status"]` lookup: in server/, always a task status."""
    return (
        (isinstance(node, ast.Name) and node.id == "status")
        or (isinstance(node, ast.Attribute) and node.attr == "status")
        or (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "status")
    )


def compared_status_strings(source: str) -> list[tuple[int, str]]:
    """Every string a task status is compared with, e.g. `task.status != "queued"` or `status in {...}`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        if not any(_is_task_status(o) for o in operands):
            continue
        for operand in operands:
            if _is_task_status(operand):
                continue
            found += [
                (c.lineno, c.value) for c in ast.walk(operand) if isinstance(c, ast.Constant) and isinstance(c.value, str)
            ]
    return found


def test_status_comparisons_use_known_statuses():
    # pyrefly checks status assignments and arguments, but not `task.status == "queud"`:
    # both sides are str to it. This catches typos in comparisons instead.
    every = set(get_args(TaskStatus))
    server = Path(__file__).parents[2] / "server"
    compared = [
        (f"{path.name}:{line}", value)
        for path in sorted(server.glob("*.py"))
        for line, value in compared_status_strings(path.read_text(encoding="utf-8"))
    ]
    assert compared, "found no status comparisons; did the scan stop matching?"
    assert [(where, value) for where, value in compared if value not in every] == []


@pytest.mark.parametrize(("source", "expected"), [
    ('task.status == "queud"', [(1, "queud")]),
    ('t["status"] != "paused"', [(1, "paused")]),
    ('status in {"downloading", "procesing"}', [(1, "downloading"), (1, "procesing")]),
    ('task.status in LIVE - {"paused"}', [(1, "paused")]),
    ('task.title == "queud"', []),
    ('d.get("status") == "finished"', []),
])
def test_status_comparison_scan(source, expected):
    assert sorted(compared_status_strings(source)) == sorted(expected)
