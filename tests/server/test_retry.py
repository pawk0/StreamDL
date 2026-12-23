import threading
import time
from pathlib import Path

import pytest
from yt_dlp.postprocessor.ffmpeg import FFmpegFixupM3u8PP, FFmpegPostProcessorError

from server.task import DownloadTask
from tests.media import needs_ffmpeg
from tests.waiting import wait_until


def test_retry_requeues_failed_task_with_same_output(client, manager, monkeypatch, isolated_env):
    partial = isolated_env["download_dir"] / "Retry Me.mp4.part"
    runs = []

    def execute(task, report_status, claim_name=None):
        runs.append((task.output_template, task.error_message, task.started_at))
        task.started_at = time.time()
        if len(runs) == 1:
            task.output_template = str(isolated_env["download_dir"] / "Retry Me.%(ext)s")
            partial.write_bytes(b"partial")
            task.tracked_files.add(str(partial))
            task.progress = 42.0
            report_status(task, "failed", "connection reset")
        else:
            task.progress = 100.0
            report_status(task, "completed", None)

    monkeypatch.setattr("server.downloader.execute_download", execute)
    task = manager.add_task("https://example.com/retry.mp4", title="Retry Me")
    wait_until(lambda: task.status == "failed" and task.id not in manager._active_threads)
    assert manager._reservations.get(task.id) == "retry me"
    first_template = task.output_template

    response = client.post(f"/api/retry/{task.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["task"]["id"] == task.id

    wait_until(lambda: task.status == "completed")
    assert len(runs) == 2
    # The second run starts clean but writes to the same name next to the partial file.
    assert runs[1] == (first_template, None, None)
    assert partial.exists()
    assert task.error_message is None
    assert task.progress == 100.0
    assert task.completed_at is not None
    assert manager.task_order.count(task.id) == 1
    assert client.post(f"/api/retry/{task.id}").status_code == 409


@pytest.mark.manual_dispatch
def test_retry_waits_for_a_free_slot_at_the_end_of_the_queue(manager):
    task = DownloadTask("failed", "https://example.com/a.mp4", title="My Clip", page_url="https://example.com/watch")
    task.status = "failed"
    task.error_message = "boom"
    task.completed_at = time.time()
    task.file_size = 1024
    manager.tasks[task.id] = task
    manager.task_order.append(task.id)
    later = manager.add_task("https://example.com/b.mp4")

    assert manager.retry_task(task.id)
    assert manager.task_order == [later.id, task.id]
    assert task.to_dict()["status"] == "queued"
    assert task.to_dict()["page_url"] == "https://example.com/watch"
    assert task.completed_at is None
    assert task.file_size is None
    assert manager._reservations.get(task.id) == "my clip"
    assert task.id not in manager._active_threads


@pytest.mark.parametrize(
    "status",
    ["queued", "downloading", "processing", "pausing", "paused", "resuming", "completed", "cancelled"],
)
@pytest.mark.manual_dispatch
def test_retry_rejects_tasks_that_have_not_failed(client, manager, status):
    task = DownloadTask("target", "https://example.com/a.mp4")
    task.status = status
    manager.tasks[task.id] = task
    response = client.post(f"/api/retry/{task.id}")
    assert response.status_code == 409
    assert response.json()["success"] is False
    assert task.status == status
    assert client.post("/api/retry/missing").status_code == 409


@pytest.mark.manual_dispatch
def test_retry_rejects_a_live_copy_that_got_a_counter(client, manager):
    """The same download added again after a failure is a duplicate despite its " (1)"."""
    failed = manager.add_task("https://example.com/a.mp4", title="My Clip")
    failed.status = "failed"
    again = manager.add_task(failed.url, title="My Clip")
    assert again.title == "My Clip (1)"

    assert client.post(f"/api/retry/{failed.id}").status_code == 409
    assert failed.status == "failed"

    assert manager.cancel_task(again.id)
    assert client.post(f"/api/retry/{failed.id}").status_code == 200
    assert failed.status == "queued"


@pytest.mark.parametrize("conflict", ["same-task", "same-filename"])
@pytest.mark.manual_dispatch
def test_retry_rejects_live_duplicates(client, manager, conflict):
    failed = DownloadTask("failed", "https://example.com/a.mp4", title="My Clip")
    failed.status = "failed"
    failed.error_message = "boom"
    manager.tasks[failed.id] = failed
    manager.task_order.append(failed.id)
    if conflict == "same-task":
        manager.add_task(failed.url, title=failed.title)
    else:
        other = DownloadTask("other", "https://example.com/b.mp4", title="Other")
        manager.tasks[other.id] = other
        manager._reservations.reserve(other.id, "my clip")

    response = client.post(f"/api/retry/{failed.id}")
    assert response.status_code == 409
    assert response.json()["error"] == "Another download with the same name or URL is already queued or downloading"
    assert failed.status == "failed"
    assert failed.error_message == "boom"
    assert failed.id not in manager._reservations


def test_retry_refused_while_failed_worker_is_stuck(manager, monkeypatch):
    monkeypatch.setattr("server.downloader.WORKER_EXIT_WAIT_SECONDS", 0.05)
    failed = threading.Event()
    release = threading.Event()
    runs = []

    def execute(task, report_status, claim_name=None):
        runs.append(task.id)
        if len(runs) == 1:
            report_status(task, "failed", "boom")
            failed.set()
            assert release.wait(5)
        else:
            report_status(task, "completed", None)

    monkeypatch.setattr("server.downloader.execute_download", execute)
    task = manager.add_task("https://example.com/a.mp4")
    try:
        assert failed.wait(5)
        assert not manager.retry_task(task.id)
        assert task.status == "failed"
    finally:
        release.set()
    wait_until(lambda: task.id not in manager._active_threads)
    assert manager.retry_task(task.id)
    wait_until(lambda: task.status == "completed")
    assert runs == [task.id, task.id]


def test_retry_right_after_failure_waits_for_the_worker(manager, monkeypatch):
    failed = threading.Event()
    release = threading.Event()
    runs = []

    def execute(task, report_status, claim_name=None):
        runs.append(task.id)
        if len(runs) == 1:
            report_status(task, "failed", "boom")
            failed.set()
            assert release.wait(5)
        else:
            report_status(task, "completed", None)

    monkeypatch.setattr("server.downloader.execute_download", execute)
    monkeypatch.setattr("server.downloader.WORKER_EXIT_WAIT_SECONDS", 5)
    task = manager.add_task("https://example.com/a.mp4")
    assert failed.wait(5)
    # The worker exits only once the retry is already waiting for it.
    timer = threading.Timer(0.1, release.set)
    timer.start()
    try:
        assert manager.retry_task(task.id)
    finally:
        release.set()
        timer.join()
    wait_until(lambda: task.status == "completed")
    assert runs == [task.id, task.id]


def test_retry_refused_after_shutdown(manager):
    task = DownloadTask("failed", "https://example.com/a.mp4")
    task.status = "failed"
    manager.tasks[task.id] = task
    manager.stop()
    assert not manager.retry_task(task.id)
    assert task.status == "failed"


@pytest.mark.manual_dispatch
def test_failed_task_keeps_its_name_from_later_tasks(manager, monkeypatch, isolated_env):
    """A listed failed task keeps its output name, so its retry and its cleanup never reach another task's file."""
    download_dir = isolated_env["download_dir"]

    def execute(task, report_status, claim_name):
        # Like the engine: claim and pin a name unless a retry kept one, then fail before writing.
        if not task.output_template:
            stem = claim_name(task, str(download_dir), task.title)
            task.output_template = f"{stem}.%(ext)s"
            task.set_output(str(download_dir / f"{stem}.mp4"))
            task.track(task.filepath)
        task.started_at = time.time()
        if task.url.endswith("/fails.mp4"):
            report_status(task, "failed", "not enough disk space")
            return
        Path(task.filepath).write_bytes(b"finished video")
        report_status(task, "completed", None)

    monkeypatch.setattr("server.downloader.execute_download", execute)
    failed = manager.add_task("https://example.com/fails.mp4", title="My Clip")
    manager._execute_download(failed)
    assert failed.status == "failed"
    assert manager._reservations.get(failed.id) == "my clip"

    other = manager.add_task("https://example.com/works.mp4", title="My Clip")
    manager._execute_download(other)
    assert other.status == "completed"
    assert other.title == "My Clip (1)"
    assert other.filepath != failed.filepath

    assert manager.retry_task(failed.id)
    manager._execute_download(failed)
    assert failed.status == "failed"
    assert failed.title == "My Clip"
    assert failed.output_template == "My Clip.%(ext)s"

    assert manager.clear_task(failed.id)
    assert failed.id not in manager._reservations
    assert Path(other.filepath).read_bytes() == b"finished video"


@needs_ffmpeg
@pytest.mark.manual_dispatch
def test_retry_after_a_failed_hls_remux_remuxes_the_file(manager, isolated_env, monkeypatch, media_url):
    """The retry finds the whole MPEG-TS download on disk and must still turn it into an MP4."""
    url = media_url("hls.m3u8")
    task = manager.add_task(url, title="Clip")

    def disk_full(self, msg, filename, options):
        raise FFmpegPostProcessorError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(FFmpegFixupM3u8PP, "_fixup", disk_full)
        manager._execute_download(task)
    assert task.status == "failed"
    assert "No space left on device" in (task.error_message or "")

    assert manager.retry_task(task.id)
    manager._execute_download(task)

    assert task.status == "completed", task.error_message
    output = isolated_env["download_dir"] / "Clip.mp4"
    assert list(isolated_env["download_dir"].iterdir()) == [output]
    # MPEG-TS data would start with a 0x47 sync byte instead.
    assert output.read_bytes()[4:8] == b"ftyp"
