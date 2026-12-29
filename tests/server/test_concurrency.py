import time

import pytest

from server.config import save_settings
from server.progress import ProgressTracker
from server.task import DownloadTask
from tests.waiting import run_dispatch_pass, wait_until


class FakeEngine:
    """Stands in for the download engine: idles until cancelled, paused or told to finish.

    Each task gets the real ProgressTracker, so tests can feed it yt-dlp's hook calls.
    """

    def __init__(self):
        self.started: list[str] = []
        self.finish: set[str] = set()
        self.trackers: dict[str, ProgressTracker] = {}

    def __call__(self, task: DownloadTask, report_status, claim_name=None):
        self.trackers[task.id] = ProgressTracker(task, report_status)
        self.started.append(task.id)
        report_status(task, "downloading", None)
        while not task.cancel_requested and not task.pause_requested and task.id not in self.finish:
            time.sleep(0.01)
        if task.id in self.finish:
            report_status(task, "completed", None)

    def complete(self, manager, task: DownloadTask):
        """Finish ``task`` and wait until its worker has released the slot."""
        self.finish.add(task.id)
        wait_until(lambda: task.id not in manager._active_threads, message=f"{task.id} did not release its slot")

    def post_process(self, task: DownloadTask):
        """Start yt-dlp's post-processing (e.g. merging video and audio) for ``task``."""
        self.trackers[task.id].on_postprocess({"status": "started", "postprocessor": "Merger", "info_dict": {}})

    def download_again(self, task: DownloadTask):
        """Report new download progress for ``task``, as a playlist's next entry would."""
        self.trackers[task.id].on_progress({
            "status": "downloading", "filename": f"{task.id}.mp4", "downloaded_bytes": 1, "total_bytes": 10,
        })


@pytest.fixture
def engine(monkeypatch):
    fake = FakeEngine()
    # Patch the engine rather than manager._execute_download so the manager's worker wrapper
    # still runs and wakes the dispatcher as soon as a slot frees.
    monkeypatch.setattr("server.downloader.execute_download", fake)
    return fake


def status(manager, task: DownloadTask) -> str:
    return manager.get_task(task.id)["status"]


def test_queue_and_concurrency_limit(manager, engine):
    save_settings({"max_concurrent": 2, "max_concurrent_per_provider": 2})

    t1 = manager.add_task("https://example.com/1")
    t2 = manager.add_task("https://example.com/2")
    t3 = manager.add_task("https://example.com/3")
    t4 = manager.add_task("https://example.com/4")

    wait_until(lambda: len(engine.started) == 2)
    run_dispatch_pass(manager)

    assert engine.started == [t1.id, t2.id]
    assert status(manager, t3) == "queued"
    assert status(manager, t4) == "queued"

    # Cancel task 1 -> slot frees up
    manager.cancel_task(t1.id)
    wait_until(lambda: len(engine.started) == 3)
    run_dispatch_pass(manager)

    assert t3.id in engine.started
    assert status(manager, t4) == "queued"

    # Increase concurrency from 2 to 4
    save_settings({"max_concurrent": 4, "max_concurrent_per_provider": 4})
    run_dispatch_pass(manager)

    wait_until(lambda: len(engine.started) == 4)
    assert t4.id in engine.started

    for t in [t1, t2, t3, t4]:
        manager.cancel_task(t.id)


def test_post_processing_hands_provider_slot_to_next_task(manager, engine):
    save_settings({"max_concurrent": 3, "max_concurrent_per_provider": 1})

    t1 = manager.add_task("https://example.com/1")
    t2 = manager.add_task("https://example.com/2")
    t3 = manager.add_task("https://example.com/3")

    wait_until(lambda: len(engine.started) == 1)
    run_dispatch_pass(manager)
    assert status(manager, t2) == "queued"

    # The provider is no longer contacted, so its next download starts at once.
    engine.post_process(t1)
    wait_until(lambda: len(engine.started) == 2)
    assert engine.started == [t1.id, t2.id]
    assert status(manager, t1) == "processing"
    assert status(manager, t2) == "downloading"

    # t1 downloads again and counts against the provider once more: t2 finishing frees nothing.
    engine.download_again(t1)
    engine.complete(manager, t2)
    run_dispatch_pass(manager)
    assert status(manager, t1) == "downloading"
    assert status(manager, t3) == "queued"

    for t in [t1, t2, t3]:
        manager.cancel_task(t.id)


def test_post_processing_keeps_its_global_slot(manager, engine):
    save_settings({"max_concurrent": 1, "max_concurrent_per_provider": 1})

    t1 = manager.add_task("https://example.com/1")
    t2 = manager.add_task("https://other.example.org/2")

    wait_until(lambda: len(engine.started) == 1)
    engine.post_process(t1)
    run_dispatch_pass(manager)

    assert engine.started == [t1.id]
    assert status(manager, t2) == "queued"

    engine.complete(manager, t1)
    wait_until(lambda: len(engine.started) == 2)
    manager.cancel_task(t2.id)


def test_per_provider_concurrency_independent(manager, engine):
    save_settings({
        "max_concurrent": 4,
        "max_concurrent_per_provider": 1,
        "providers": [
            {
                "id": "doodstream",
                "name": "Doodstream",
                "patterns": ["*dood*", "*cloudatacdn.com*"],
                "max_concurrent": 1
            },
            {
                "id": "elliotintel",
                "name": "ElliotIntel",
                "patterns": ["*elliot*", "*sprintcdn*", "*r66nv9ed.com*"],
                "max_concurrent": 1
            }
        ]
    })

    t1 = manager.add_task("https://dw572mm.cloudatacdn.com/video1.mp4")
    t2 = manager.add_task("https://r1148gsx.cloudatacdn.com/video2.mp4")
    t3 = manager.add_task("https://edge2-waw-sprintcdn.r66nv9ed.com/stream.m3u8")
    t4 = manager.add_task("https://anotheroption.tv/video4.m3u8")

    assert t1.provider_name == "Doodstream"
    assert t2.provider_name == "Doodstream"
    assert t3.provider_name == "ElliotIntel"
    assert "anotheroption" in t4.provider_name.lower()

    wait_until(lambda: len(engine.started) == 3)
    run_dispatch_pass(manager)

    assert sorted(engine.started) == sorted([t1.id, t3.id, t4.id])

    # t2 throttled because Doodstream limit is 1
    assert status(manager, t2) == "queued"

    # Cancel t1
    manager.cancel_task(t1.id)
    wait_until(lambda: len(engine.started) == 4)

    assert t2.id in engine.started

    for t in [t1, t2, t3, t4]:
        manager.cancel_task(t.id)


def test_decrease_global_concurrency_below_active_downloads(manager, engine):
    save_settings({"max_concurrent": 3, "max_concurrent_per_provider": 3})

    t1 = manager.add_task("https://example.com/1")
    t2 = manager.add_task("https://example.com/2")
    t3 = manager.add_task("https://example.com/3")
    t4 = manager.add_task("https://example.com/4")

    wait_until(lambda: len(engine.started) == 3)
    run_dispatch_pass(manager)

    assert engine.started == [t1.id, t2.id, t3.id]
    assert status(manager, t4) == "queued"

    # Dynamically decrease max_concurrent from 3 down to 1
    save_settings({"max_concurrent": 1, "max_concurrent_per_provider": 3})
    run_dispatch_pass(manager)

    # Active downloads must NOT be cancelled or interrupted
    assert status(manager, t1) == "downloading"
    assert status(manager, t2) == "downloading"
    assert status(manager, t3) == "downloading"

    # t4 must STILL be queued
    assert len(engine.started) == 3
    assert status(manager, t4) == "queued"

    # Complete task 1: active drops to 2 (still > 1)
    engine.complete(manager, t1)
    run_dispatch_pass(manager)
    assert status(manager, t1) == "completed"
    assert len(engine.started) == 3
    assert status(manager, t4) == "queued"

    # Complete task 2: active drops to 1 (still >= 1)
    engine.complete(manager, t2)
    run_dispatch_pass(manager)
    assert status(manager, t2) == "completed"
    assert len(engine.started) == 3
    assert status(manager, t4) == "queued"

    # Complete task 3: active drops to 0 (< 1)
    engine.complete(manager, t3)
    assert status(manager, t3) == "completed"

    # Now task 4 starts!
    wait_until(lambda: len(engine.started) == 4)
    assert t4.id in engine.started
    assert status(manager, t4) == "downloading"

    engine.complete(manager, t4)


def test_decrease_provider_concurrency_below_active_downloads(manager, engine):
    save_settings({
        "max_concurrent": 4,
        "max_concurrent_per_provider": 2,
        "providers": [
            {
                "id": "restricted_prov",
                "name": "RestrictedProvider",
                "patterns": ["*restricted-host.com*"],
                "max_concurrent": 2
            }
        ]
    })

    p1 = manager.add_task("https://stream1.restricted-host.com/vid1.mp4")
    p2 = manager.add_task("https://stream2.restricted-host.com/vid2.mp4")
    p3 = manager.add_task("https://stream3.restricted-host.com/vid3.mp4")

    assert p1.provider_id == "restricted_prov"
    assert p2.provider_id == "restricted_prov"
    assert p3.provider_id == "restricted_prov"

    wait_until(lambda: len(engine.started) == 2)
    run_dispatch_pass(manager)

    assert engine.started == [p1.id, p2.id]
    assert status(manager, p3) == "queued"

    # Dynamically reduce restricted_prov max_concurrent from 2 down to 1
    updated_settings = {
        "max_concurrent": 4,
        "max_concurrent_per_provider": 1,
        "providers": [
            {
                "id": "restricted_prov",
                "name": "RestrictedProvider",
                "patterns": ["*restricted-host.com*"],
                "max_concurrent": 1
            }
        ]
    }
    save_settings(updated_settings)
    manager.rematch_providers(updated_settings)
    run_dispatch_pass(manager)

    assert status(manager, p1) == "downloading"
    assert status(manager, p2) == "downloading"

    assert len(engine.started) == 2
    assert status(manager, p3) == "queued"

    # Complete p1: active for provider is 1 (== limit 1)
    engine.complete(manager, p1)
    run_dispatch_pass(manager)
    assert status(manager, p1) == "completed"
    assert len(engine.started) == 2
    assert status(manager, p3) == "queued"

    # Complete p2: active for provider is 0 (< 1)
    engine.complete(manager, p2)
    assert status(manager, p2) == "completed"

    # Now p3 starts!
    wait_until(lambda: len(engine.started) == 3)
    assert p3.id in engine.started
    assert status(manager, p3) == "downloading"

    engine.complete(manager, p3)
