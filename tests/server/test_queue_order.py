import time

import pytest

from server.config import save_settings
from server.task import DownloadTask, TaskStatus
from tests.waiting import run_dispatch_pass, wait_until


def build_queue(manager, statuses: dict[str, TaskStatus]) -> dict[str, DownloadTask]:
    """Add one task per name, in order, and give each the status listed for it."""
    tasks = {}
    for name, task_status in statuses.items():
        task = manager.add_task(f"https://example.com/{name}.mp4", title=name)
        task.status = task_status
        tasks[name] = task
    return tasks


def order(manager, tasks: dict[str, DownloadTask]) -> list[str]:
    names = {task.id: name for name, task in tasks.items()}
    return [names[tid] for tid in manager.task_order]


# Finished and running tasks sit between the queued ones; moves count queued tasks only.
MIXED_QUEUE: dict[str, TaskStatus] = {
    "done": "completed",
    "q1": "queued",
    "running": "downloading",
    "q2": "queued",
    "q3": "queued",
    "failed": "failed",
}


@pytest.mark.manual_dispatch
@pytest.mark.parametrize(
    ("name", "to", "expected"),
    [
        ("q2", "top", ["done", "q2", "q1", "running", "q3", "failed"]),
        ("q2", "up", ["done", "q2", "running", "q1", "q3", "failed"]),
        ("q2", "down", ["done", "q1", "running", "q3", "q2", "failed"]),
        ("q2", "bottom", ["done", "q1", "running", "q3", "failed", "q2"]),
        ("q3", "top", ["done", "q3", "q1", "running", "q2", "failed"]),
        ("q1", "bottom", ["done", "running", "q2", "q3", "failed", "q1"]),
        # Moving past either end changes nothing but still succeeds.
        ("q1", "top", list(MIXED_QUEUE)),
        ("q1", "up", list(MIXED_QUEUE)),
        ("q3", "down", list(MIXED_QUEUE)),
        ("q3", "bottom", list(MIXED_QUEUE)),
    ],
)
def test_move_counts_queued_tasks_only(manager, name, to, expected):
    tasks = build_queue(manager, MIXED_QUEUE)
    assert manager.move_task(tasks[name].id, to)
    assert order(manager, tasks) == expected
    assert tasks[name].status == "queued"


@pytest.mark.manual_dispatch
@pytest.mark.parametrize(
    "name",
    ["done", "running", "failed", "paused", "resuming", "cancelled", "missing"],
)
def test_move_rejects_tasks_that_are_not_queued(client, manager, name):
    tasks = build_queue(manager, {**MIXED_QUEUE, "paused": "paused", "resuming": "resuming", "cancelled": "cancelled"})
    before = list(manager.task_order)
    task_id = tasks[name].id if name in tasks else name

    assert not manager.move_task(task_id, "top")
    response = client.post(f"/api/move/{task_id}", params={"to": "top"})
    assert response.status_code == 409
    assert response.json() == {"success": False, "error": "Task not found or not queued"}
    assert manager.task_order == before


@pytest.mark.manual_dispatch
def test_move_api_returns_task_and_validates_position(client, manager):
    tasks = build_queue(manager, {"q1": "queued", "q2": "queued"})

    response = client.post(f"/api/move/{tasks['q2'].id}", params={"to": "top"})
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["task"]["id"] == tasks["q2"].id
    assert order(manager, tasks) == ["q2", "q1"]

    assert client.post(f"/api/move/{tasks['q2'].id}", params={"to": "sideways"}).status_code == 422
    assert client.post(f"/api/move/{tasks['q2'].id}").status_code == 422
    assert order(manager, tasks) == ["q2", "q1"]


class GatedEngine:
    """Fake engine whose downloads run until paused, cancelled or told to finish."""

    def __init__(self):
        self.started: list[str] = []
        self.finish: set[str] = set()

    def __call__(self, task, report_status, claim_name=None):
        self.started.append(task.id)
        report_status(task, "downloading", None)
        while not task.pause_requested and not task.cancel_requested and task.id not in self.finish:
            time.sleep(0.01)
        if task.id in self.finish:
            report_status(task, "completed", None)


def test_top_gets_next_slot_and_resume_cannot_jump_ahead(manager, monkeypatch):
    save_settings({"max_concurrent": 1, "max_concurrent_per_provider": 1})
    engine = GatedEngine()
    monkeypatch.setattr("server.downloader.execute_download", engine)
    first = manager.add_task("https://example.com/first.mp4", title="First")
    second = manager.add_task("https://example.com/second.mp4", title="Second")
    urgent = manager.add_task("https://example.com/urgent.mp4", title="Urgent")
    try:
        wait_until(lambda: engine.started == [first.id])
        assert manager.move_task(urgent.id, "top")
        assert manager.task_order == [first.id, urgent.id, second.id]

        # Pausing frees the slot for the task moved to the top, not the older one.
        assert manager.pause_task(first.id)
        wait_until(lambda: engine.started == [first.id, urgent.id])
        assert first.status == "paused"

        # The resumed task goes to the end, behind the task that was already waiting.
        assert manager.resume_task(first.id)
        assert manager.task_order == [urgent.id, second.id, first.id]
        run_dispatch_pass(manager)
        assert engine.started == [first.id, urgent.id]

        engine.finish.add(urgent.id)
        wait_until(lambda: engine.started == [first.id, urgent.id, second.id])
        assert urgent.status == "completed"
        assert first.status == "queued"
    finally:
        for task in (first, second, urgent):
            manager.cancel_task(task.id)


def test_top_does_not_override_a_full_provider(manager, monkeypatch):
    save_settings({
        "max_concurrent": 2,
        "max_concurrent_per_provider": 1,
        "providers": [{"id": "busy", "name": "Busy", "patterns": ["*busy.example*"], "max_concurrent": 1}],
    })
    engine = GatedEngine()
    monkeypatch.setattr("server.downloader.execute_download", engine)
    running = manager.add_task("https://busy.example/a.mp4", title="Running")
    other = manager.add_task("https://other.example/b.mp4", title="Other")
    waiting = manager.add_task("https://busy.example/c.mp4", title="Waiting")
    try:
        wait_until(lambda: len(engine.started) == 2)
        assert engine.started == [running.id, other.id]
        assert manager.move_task(waiting.id, "top")
        engine.finish.add(other.id)

        # The global slot is free, but the moved task's provider is still at its limit.
        wait_until(lambda: other.status == "completed" and other.id not in manager._active_threads)
        run_dispatch_pass(manager)
        assert waiting.status == "queued"
        assert engine.started == [running.id, other.id]

        engine.finish.add(running.id)
        wait_until(lambda: waiting.id in engine.started)
    finally:
        for task in (running, other, waiting):
            manager.cancel_task(task.id)
