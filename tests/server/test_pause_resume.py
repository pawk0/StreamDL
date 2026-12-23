import contextlib
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import override

import pytest
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP
from yt_dlp.utils import PostProcessingError

from server.config import save_settings
from server.downloader import DuplicateTaskError
from server.engine import execute_download
from server.task import DownloadTask
from server.utils import STAGING_DIR_NAME
from tests.media import needs_ffmpeg, serve_directory, wrap_hooks
from tests.waiting import wait_until


def test_pause_releases_slot_resume_requeues_start_bypasses_limits(manager, monkeypatch, client):
    save_settings({"max_concurrent": 1, "max_concurrent_per_provider": 1})
    runs = []
    finish = set()

    def execute(task, report_status, claim_name=None):
        runs.append(task.id)
        while not task.pause_requested and not task.cancel_requested and task.id not in finish:
            time.sleep(0.01)
        if task.id in finish:
            report_status(task, "completed", None)

    monkeypatch.setattr("server.downloader.execute_download", execute)
    first = manager.add_task("https://example.com/first.mp4", title="First")
    second = manager.add_task("https://example.com/second.mp4")
    third = manager.add_task("https://example.com/third.mp4")
    try:
        wait_until(lambda: first.id in runs)
        assert manager.pause_task(first.id)
        wait_until(lambda: first.status == "paused" and second.id in runs)
        assert first.id not in manager._active_threads
        assert first.id in manager._reservations
        assert third.status == "queued"

        # Resume re-queues at the end of the queue instead of exceeding the limit.
        assert manager.resume_task(first.id)
        assert first.status == "queued"
        assert manager.task_order == [second.id, third.id, first.id]
        assert not manager.resume_task(first.id)
        time.sleep(0.1)
        assert runs.count(first.id) == 1
        assert len(manager._active_threads) == 1

        # Pausing and resuming a never-started task cannot jump the queue either.
        assert client.post(f"/api/pause/{third.id}").status_code == 200
        assert third.status == "paused"
        assert client.post(f"/api/resume/{third.id}").status_code == 200
        assert third.status == "queued"
        assert manager.task_order == [second.id, first.id, third.id]
        assert client.post(f"/api/start/{second.id}").status_code == 409

        # The freed slot goes to the earliest queued task: first, resumed before third.
        finish.add(second.id)
        wait_until(lambda: runs.count(first.id) == 2)
        assert first.status == "downloading"
        assert third.status == "queued"

        # Start now is the explicit bypass.
        response = client.post(f"/api/start/{third.id}")
        assert response.status_code == 200
        assert response.json()["task"]["status"] == "downloading"
        wait_until(lambda: third.id in runs)
        assert len(manager._active_threads) == 2
        assert client.post(f"/api/start/{third.id}").status_code == 409
        assert client.post("/api/start/missing").status_code == 409
    finally:
        for task in (first, second, third):
            manager.cancel_task(task.id)


@pytest.mark.parametrize("cancel", [False, True], ids=["resume-after-unwind", "cancel-during-unwind"])
def test_resume_during_pause_never_overlaps_workers(manager, monkeypatch, cancel):
    entered = threading.Event()
    release = threading.Event()
    runs = []

    def execute(task, report_status, claim_name=None):
        runs.append(task.id)
        entered.set()
        assert release.wait(5)
        if len(runs) == 2:
            report_status(task, "completed", None)

    monkeypatch.setattr("server.downloader.execute_download", execute)
    task = manager.add_task("https://example.com/a.mp4")
    try:
        assert entered.wait(5)
        assert manager.pause_task(task.id)
        assert manager.resume_task(task.id)
        assert not manager.resume_task(task.id)
        assert task.to_dict()["status"] == "resuming"
        assert len(runs) == 1
        if cancel:
            manager.cancel_task(task.id)
        release.set()
        wait_until(lambda: task.id not in manager._active_threads)
        assert len(runs) == (1 if cancel else 2)
        assert task.status == ("cancelled" if cancel else "completed")
    finally:
        release.set()
        manager.cancel_task(task.id)


def test_queued_pause_duplicate_clear_and_cancel(client, manager, isolated_env):
    task = DownloadTask("paused", "https://example.com/a.mp4", title="Video")
    with manager._lock:
        manager.tasks[task.id] = task
        manager.task_order.append(task.id)
        task.status = "paused"
        task.pause_requested = True
    path = isolated_env["download_dir"] / "Video.mp4.part"
    path.write_bytes(b"partial")
    task.tracked_files.add(str(path))
    with pytest.raises(DuplicateTaskError):
        manager.add_task(task.url, title=task.title)
    manager.clear_finished()
    assert manager.get_task(task.id)["status"] == "paused"
    assert client.post(f"/api/pause/{task.id}").status_code == 409
    assert client.post(f"/api/cancel/{task.id}").status_code == 200
    assert task.status == "cancelled"
    assert not path.exists()
    assert client.post(f"/api/resume/{task.id}").status_code == 409


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("action", ["pause", "resume"])
def test_terminal_tasks_reject_controls(client, manager, status, action):
    task = DownloadTask("terminal", "https://example.com/a.mp4")
    task.status = status
    manager.tasks[task.id] = task
    assert client.post(f"/api/{action}/{task.id}").status_code == 409
    assert client.post(f"/api/{action}/missing").status_code == 409
    assert task.status == status


def test_pause_before_engine_start(monkeypatch, isolated_env):
    task = DownloadTask("startup", "https://example.com/a.mp4")
    task.pause_requested = True
    monkeypatch.setattr("server.engine.yt_dlp.YoutubeDL", lambda *_: pytest.fail("Paused task started"))
    execute_download(task, str(isolated_env["download_dir"]))
    assert task.status == "pausing"
    assert task.started_at is None
    assert task.completed_at is None


@pytest.mark.parametrize("supports_range", [True, False], ids=["resume-range", "restart-no-range"])
def test_http_partial_download_resumes_or_restarts(monkeypatch, isolated_env, supports_range):
    """Exercise real yt-dlp against loopback only, with and without HTTP Range support."""
    payload = bytes(range(256)) * 2048
    ranges = []

    class Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format, *args):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()

        def do_GET(self):
            requested = self.headers.get("Range")
            ranges.append(requested)
            start = int(requested.split("=")[1].split("-")[0]) if requested and supports_range else 0
            self.send_response(206 if start else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(payload) - start))
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(payload)-1}/{len(payload)}")
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.wfile.write(payload[start:])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    from server.engine import build_ydl_options

    task = DownloadTask("range", f"http://127.0.0.1:{server.server_port}/video.mp4", title="Range Clip")
    pause_once = True

    def options(**kwargs):
        opts = build_ydl_options(**kwargs)
        original = opts["progress_hooks"][0]

        def hook(data):
            nonlocal pause_once
            original(data)
            if pause_once and data.get("downloaded_bytes", 0) > 0:
                pause_once = False
                task.pause_requested = True
                original(data)

        opts["progress_hooks"] = [hook]
        return opts

    monkeypatch.setattr("server.engine.build_ydl_options", options)
    directory = isolated_env["download_dir"]
    try:
        execute_download(task, str(directory), resolver=lambda *_: None)
        assert task.status == "pausing"
        partial = directory / STAGING_DIR_NAME / "Range Clip.mp4.part"
        assert 0 < partial.stat().st_size < len(payload)
        assert not (directory / "Range Clip.mp4.part").exists()
        started_at = task.started_at
        task.pause_requested = False
        execute_download(task, str(directory), resolver=lambda *_: None)
        assert task.status == "completed", task.error_message
        assert task.started_at == started_at
        assert (directory / "Range Clip.mp4").read_bytes() == payload
        assert not partial.exists()
        assert not (directory / "Range Clip (1).mp4").exists()
        assert any(value and value != "bytes=0-" for value in ranges)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


VIDEO_INPUT = ("-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10")
AUDIO_INPUT = ("-f", "lavfi", "-i", "sine=duration=2")
# Each source needs a different post-processing step: a merge, an HLS remux, an MP3 conversion.
MEDIA_ARGS = {
    "dash.mpd": (*VIDEO_INPUT, *AUDIO_INPUT, "-map", "0:v", "-map", "1:a",
                 "-c:v", "mpeg4", "-c:a", "aac", "-f", "dash", "-seg_duration", "1"),
    "hls.m3u8": (*VIDEO_INPUT, *AUDIO_INPUT, "-c:v", "mpeg2video", "-c:a", "aac",
                 "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod"),
    "song.m4a": (*AUDIO_INPUT, "-c:a", "aac"),
}


@pytest.fixture
def media_url(tmp_path):
    """Build one of the MEDIA_ARGS sources and return its loopback URL."""
    media = tmp_path / "media"
    media.mkdir()
    with serve_directory(media) as base:
        def build(name: str) -> str:
            # A bare name inside cwd: ffmpeg's DASH muxer misplaces segments for Windows paths.
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", *MEDIA_ARGS[name], name],
                cwd=media, check=True, timeout=60,
            )
            return f"{base}/{name}"

        yield build


def pause_at(monkeypatch, manager, step: str, status: str) -> list[str]:
    """Request a pause at the first hook call for `step` ("stream" for a download) with `status`.

    The request skips pause_task's own check, like a pause accepted just before this point or
    one made by a server shutdown. Returns the list of post-processing steps that ran.
    """
    steps: list[str] = []
    requested = False

    def on_call(name, d):
        nonlocal requested
        if not requested and (name, d.get("status")) == (step, status):
            requested = True
            with manager._lock:
                manager._request_pause_locked(next(iter(manager.tasks.values())))

    def on_postprocess(d):
        if d.get("status") == "started":
            steps.append(d["postprocessor"])
        on_call(d["postprocessor"], d)

    wrap_hooks(monkeypatch, on_progress=lambda d: on_call("stream", d), on_postprocess=on_postprocess)
    return steps


@needs_ffmpeg
@pytest.mark.manual_dispatch
@pytest.mark.parametrize(("source", "quality", "step", "status", "needed_step"), [
    ("dash.mpd", "best", "Merger", "started", "Merger"),
    ("dash.mpd", "best", "Merger", "finished", "Merger"),
    ("hls.m3u8", "best", "stream", "finished", "FixupM3u8"),
    ("hls.m3u8", "best", "FixupM3u8", "started", "FixupM3u8"),
    ("song.m4a", "audio", "ExtractAudio", "finished", "ExtractAudio"),
    ("song.m4a", "audio", "MoveFiles", "finished", "ExtractAudio"),
])
def test_pause_after_the_last_stream_lets_the_task_complete(
    manager, isolated_env, monkeypatch, media_url, source, quality, step, status, needed_step,
):
    """yt-dlp cannot continue post-processing, so a pause that comes too late must not stop it."""
    url = media_url(source)
    steps = pause_at(monkeypatch, manager, step, status)
    task = manager.add_task(url, title="Clip", quality=quality)
    manager._execute_download(task)

    assert task.status == "completed", task.error_message
    assert (task.pause_requested, task.completed_at is not None) == (False, True)
    assert needed_step in steps
    # Only the finished file is left: no separate streams, no staging folder.
    output = isolated_env["download_dir"] / ("Clip.mp3" if quality == "audio" else "Clip.mp4")
    assert list(isolated_env["download_dir"].iterdir()) == [output]
    assert task.filepath == str(output)
    if quality != "audio":
        # A real MP4, not the MPEG-TS data an HLS download has before its remux.
        assert output.read_bytes()[4:8] == b"ftyp"


@needs_ffmpeg
@pytest.mark.manual_dispatch
def test_late_pause_does_not_hide_a_post_processing_error(manager, monkeypatch, media_url):
    def broken_merge(self, info):
        raise PostProcessingError("no space for the merged file")

    monkeypatch.setattr(FFmpegMergerPP, "run", PostProcessor.run_wrapper(broken_merge))
    url = media_url("dash.mpd")
    pause_at(monkeypatch, manager, "Merger", "started")
    task = manager.add_task(url, title="Clip")
    manager._execute_download(task)

    assert task.status == "failed"
    assert "no space for the merged file" in (task.error_message or "")
    assert not task.pause_requested


@needs_ffmpeg
@pytest.mark.manual_dispatch
def test_pause_between_streams_stops_before_the_next_one(manager, isolated_env, monkeypatch, media_url):
    url = media_url("dash.mpd")
    steps = pause_at(monkeypatch, manager, "stream", "finished")
    task = manager.add_task(url, title="Clip")
    manager._execute_download(task)

    assert task.status == "paused"
    assert steps == []
    staging = isolated_env["download_dir"] / STAGING_DIR_NAME
    assert len([p for p in staging.iterdir() if p.suffix in {".mp4", ".m4a"}]) == 1

    assert manager.resume_task(task.id)
    manager._execute_download(task)
    assert task.status == "completed", task.error_message
    assert "Merger" in steps
    assert [p.name for p in isolated_env["download_dir"].iterdir()] == ["Clip.mp4"]


@pytest.mark.parametrize(("status", "post_processing", "accepted"), [
    ("downloading", False, True),
    # Between two streams a task reads as processing, but still has something to download.
    ("processing", False, True),
    ("processing", True, False),
    # Left over from an earlier run; a queued task can always be paused.
    ("queued", True, True),
])
@pytest.mark.manual_dispatch
def test_pause_is_refused_once_post_processing(client, manager, status, post_processing, accepted):
    task = manager.add_task("https://example.com/video.mp4", title="Video")
    task.status = status
    task.post_processing = post_processing

    assert manager.get_task(task.id)["post_processing"] is post_processing
    response = client.post(f"/api/pause/{task.id}")
    assert response.status_code == (200 if accepted else 409)
    assert task.pause_requested is accepted
    assert task.status == ("paused" if accepted else status)
    # Cancel always works.
    assert client.post(f"/api/cancel/{task.id}").status_code == 200
    assert task.status == "cancelled"
