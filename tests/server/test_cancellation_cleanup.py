import functools
import http.server
import os
import shutil
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from typing import override

import pytest
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessorError
from yt_dlp.utils import DownloadError

from server.cleanup import (
    cleanup_task_files,
    release_file_handles,
    remove_file_with_retry,
)
from server.config import save_settings
from server.task import DownloadTask
from server.utils import STAGING_DIR_NAME
from tests.server.test_mock_downloader import MockYoutubeDL
from tests.waiting import wait_until


def _names(folder: str | Path) -> list[str]:
    """The entry names in a folder, like os.listdir."""
    return [p.name for p in Path(folder).iterdir()]


def test_cleanup_task_files_removes_part_ytdl_and_frag(tmp_path):
    download_dir = str(tmp_path)
    save_settings({"download_dir": download_dir})

    # Create dummy files for "My Video"
    video_files = [
        "My Video.mp4.part",
        "My Video.mp4.ytdl",
        "My Video.mp4.part-Frag29.part",
        "My Video.mp4.part-Frag1.part",
        "My Video.f137.mp4.part",
        "My Video.f140.m4a.part",
        "My Video.temp.mp4",
    ]
    for fn in video_files:
        p = str(Path(download_dir) / fn)
        Path(p).write_bytes(b"partial video data")

    # Create unrelated files that should NOT be deleted
    unrelated_files = [
        "Other Video.mp4.part",
        "Other Video.mp4.ytdl",
        "My Video Already Completed.mp4",
    ]
    for fn in unrelated_files:
        p = str(Path(download_dir) / fn)
        Path(p).write_bytes(b"unrelated file data")

    # Set up task
    task = DownloadTask(
        task_id="test1234",
        url="https://example.com/video",
        title="My Video",
    )
    task.filename = "My Video.mp4"
    task.filepath = str(Path(download_dir) / "My Video.mp4")
    task.status = "cancelled"
    task.started_at = time.time()

    deleted = cleanup_task_files(task, download_dir)

    # Verify all "My Video" partial files were deleted
    for fn in video_files:
        p = str(Path(download_dir) / fn)
        assert not Path(p).exists(), f"Expected {fn} to be removed, but it still exists!"

    # Verify unrelated files remain intact
    for fn in unrelated_files:
        p = str(Path(download_dir) / fn)
        assert Path(p).exists(), f"Expected {fn} to be preserved, but it was deleted!"

    assert len(deleted) == len(video_files)


def test_release_file_handles_allows_locked_file_deletion(tmp_path):
    download_dir = str(tmp_path)
    locked_file = str(Path(download_dir) / "stream.mp4.part")

    # Open a file and intentionally leave stream open in Python memory
    f = Path(locked_file).open("wb")  # noqa: SIM115 - intentionally kept unclosed to test handle release
    f.write(b"locked fragment data")
    f.flush()

    # On Windows, deleting an open file raises PermissionError
    if os.name == "nt":
        with pytest.raises(PermissionError):
            Path(locked_file).unlink()

    # Calling release_file_handles should close the handle and collect gc
    closed = release_file_handles([locked_file])
    assert closed >= 1 or f.closed

    # Now deletion must succeed
    assert remove_file_with_retry(locked_file) is True
    assert not Path(locked_file).exists()


@pytest.mark.manual_dispatch
def test_mock_ytdlp_cancellation_cleans_up_disk_files(manager, tmp_path, monkeypatch):
    download_dir = str(tmp_path / "stream_downloads")
    Path(download_dir).mkdir(exist_ok=True, parents=True)
    save_settings({"download_dir": download_dir})

    class CancellingMockYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                # Simulate yt-dlp creating temporary partial and fragment files on disk
                target_base = str(Path(download_dir) / "Cancelling Stream.mp4")
                for suffix in [".part", ".ytdl", ".part-Frag29.part"]:
                    Path(target_base + suffix).write_bytes(b"data")

                task.cancel_requested = True
                for hook in self.opts.get("progress_hooks", []):
                    hook({
                        "status": "downloading",
                        "filename": target_base,
                        "tmpfilename": target_base + ".part",
                    })
            return {}

    monkeypatch.setattr("yt_dlp.YoutubeDL", CancellingMockYDL)

    task = manager.add_task(
        url="https://example.com/stream",
        title="Cancelling Stream"
    )

    manager._execute_download(task)

    assert task.status == "cancelled"
    assert task.completed_at is not None

    # Check that download directory has no leftover .part or .ytdl files
    remaining = _names(download_dir)
    assert remaining == [], f"Expected download dir to be clean, found: {remaining}"


@pytest.mark.manual_dispatch
def test_cancel_task_method_and_clear_finished(manager, tmp_path):
    download_dir = str(tmp_path)
    save_settings({"download_dir": download_dir})

    task = manager.add_task(url="https://example.com/queued_video", title="Queued Video")
    # Simulate partial files created somehow
    part_path = str(Path(download_dir) / "Queued Video.mp4.part")
    Path(part_path).write_bytes(b"temp")

    task.filename = "Queued Video.mp4"
    task.filepath = str(Path(download_dir) / "Queued Video.mp4")

    # Cancel queued task
    success = manager.cancel_task(task.id)
    assert success is True
    assert task.status == "cancelled"
    assert not Path(part_path).exists()

    # Clear finished tasks
    manager.clear_finished()
    assert manager.get_task(task.id) is None


@pytest.mark.manual_dispatch
def test_clearing_failed_task_removes_all_its_files(manager, tmp_path, monkeypatch):
    download_dir = tmp_path / "failed_downloads"
    download_dir.mkdir()
    save_settings({"download_dir": str(download_dir)})
    target_base = download_dir / "Broken Stream.mp4"
    # The finished output is there too, as when a post-processing step fails after the download.
    leftovers = [target_base.name + suffix for suffix in ("", ".part", ".ytdl", ".part-Frag3.part")]
    (download_dir / "Unrelated.mp4.part").write_bytes(b"other task")

    class FailingMockYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                for name in leftovers:
                    (download_dir / name).write_bytes(b"partial")
                for hook in self.opts.get("progress_hooks", []):
                    hook({
                        "status": "downloading",
                        "filename": str(target_base),
                        "tmpfilename": f"{target_base}.part",
                    })
                raise RuntimeError("ERROR: HTTP Error 404: Not Found")
            return {}

    monkeypatch.setattr("yt_dlp.YoutubeDL", FailingMockYDL)
    task = manager.add_task(url="https://example.com/broken", title="Broken Stream")
    manager._execute_download(task)

    # While the failed task is listed, its files stay so a retry can resume.
    assert task.status == "failed"
    assert sorted(_names(download_dir)) == sorted([*leftovers, "Unrelated.mp4.part"])

    # Bulk clearing skips failed tasks, so they stay retryable with their files intact.
    manager.clear_finished()
    assert manager.get_task(task.id)["status"] == "failed"
    assert sorted(_names(download_dir)) == sorted([*leftovers, "Unrelated.mp4.part"])

    assert manager.clear_task(task.id) is True
    assert manager.get_task(task.id) is None
    assert _names(download_dir) == ["Unrelated.mp4.part"]


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
@pytest.mark.manual_dispatch
def test_half_written_audio_conversion_is_cleaned_up(manager, tmp_path, monkeypatch, outcome):
    download_dir = tmp_path / "audio_downloads"
    download_dir.mkdir()
    save_settings({"download_dir": str(download_dir)})
    source = download_dir / "Tone.m4a"
    converted = download_dir / "Tone.mp3"

    class ConvertingMockYDL(MockYoutubeDL):
        # Mirrors yt-dlp: ffmpeg writes Tone.mp3 in place and leaves it behind if it fails.
        @override
        def extract_info(self, url, download=True):
            if download:
                source.write_bytes(b"complete audio")
                for hook in self.opts["progress_hooks"]:
                    hook({"status": "finished", "filename": str(source)})
                pp_info = {"filepath": str(source), "ext": "m4a"}
                for hook in self.opts["postprocessor_hooks"]:
                    hook({"status": "started", "postprocessor": "ExtractAudio", "info_dict": pp_info})
                converted.write_bytes(b"half-written mp3")
                if outcome == "cancelled":
                    task.cancel_requested = True
                    for hook in self.opts["postprocessor_hooks"]:
                        hook({"status": "finished", "postprocessor": "ExtractAudio", "info_dict": pp_info})
                raise DownloadError("ERROR: Postprocessing: Conversion failed!")
            return {}

    monkeypatch.setattr("yt_dlp.YoutubeDL", ConvertingMockYDL)
    task = manager.add_task(url="https://example.com/tone", title="Tone", quality="audio")
    manager._execute_download(task)

    assert task.status == outcome
    assert str(converted) in task.tracked_files
    if outcome == "failed":
        assert sorted(_names(download_dir)) == ["Tone.m4a", "Tone.mp3"]
        assert manager.clear_task(task.id) is True
    assert _names(download_dir) == []


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe")
@pytest.mark.parametrize("conversion", ["succeeds", "fails"])
@pytest.mark.manual_dispatch
def test_real_ytdlp_audio_conversion_output_is_tracked(manager, tmp_path, monkeypatch, conversion):
    server_dir = tmp_path / "audio_server"
    server_dir.mkdir()
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:a", "aac", str(server_dir / "tone.m4a")],
        check=True,
    )
    download_dir = tmp_path / "audio_downloads"
    download_dir.mkdir()
    save_settings({"download_dir": str(download_dir)})
    converted = download_dir / "Tone.mp3"

    if conversion == "fails":
        def half_written_conversion(self, path, out_path, codec, more_opts):
            Path(out_path).write_bytes(b"half-written mp3")
            raise FFmpegPostProcessorError("Conversion failed!")

        monkeypatch.setattr(FFmpegExtractAudioPP, "run_ffmpeg", half_written_conversion)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        @override
        def log_message(self, format, *args):
            pass

    handler = functools.partial(QuietHandler, directory=str(server_dir))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        task = manager.add_task(
            url=f"http://127.0.0.1:{httpd.server_address[1]}/tone.m4a", title="Tone", quality="audio",
        )
        manager._execute_download(task)
    finally:
        httpd.shutdown()
        httpd.server_close()

    if conversion == "succeeds":
        # The task reports the MP3 yt-dlp converted to, not the deleted source download.
        assert task.status == "completed"
        assert task.filepath == str(converted)
        assert task.filename == "Tone.mp3"
        assert task.file_size == converted.stat().st_size
        assert _names(download_dir) == ["Tone.mp3"]
    else:
        # The failed conversion never left the staging folder, and clearing the task removes
        # its files along with the then-empty folder.
        assert task.status == "failed"
        assert _names(download_dir) == [STAGING_DIR_NAME]
        assert sorted(_names(download_dir / STAGING_DIR_NAME)) == ["Tone.m4a", "Tone.mp3"]
        assert manager.clear_task(task.id) is True
        assert _names(download_dir) == []


@pytest.mark.manual_dispatch
def test_real_ytdlp_hls_cancellation_cleans_up_and_unlocks(manager, tmp_path):
    """
    End-to-end integration test with real yt-dlp HlsFD downloading a multi-segment stream.
    Tests that cancelling mid-stream cleans up *.mp4.part, *.ytdl, and *.part-Frag*.part files,
    releases all Python handles, and leaves no locked or leftover files on disk.
    """
    server_dir = tmp_path / "mock_hls_server"
    server_dir.mkdir(parents=True, exist_ok=True)

    # Write dummy m3u8 playlist and segments
    m3u8 = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n#EXT-X-MEDIA-SEQUENCE:0\n"
    for i in range(1, 6):
        m3u8 += f"#EXTINF:5.0,\nseg{i}.ts\n"
        Path(server_dir / f"seg{i}.ts").write_bytes(b"0" * 400000)
    m3u8 += "#EXT-X-ENDLIST\n"

    with Path(server_dir / "stream.m3u8").open("w", encoding="utf-8") as mf:
        mf.write(m3u8)

    cancel_seen = threading.Event()

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(server_dir), **kwargs)

        @override
        def do_GET(self):
            # Hold every segment after the first until the cancel is requested, so the cancel
            # always lands mid-stream however fast the loopback is.
            if self.path.endswith(".ts") and not self.path.endswith("/seg1.ts"):
                cancel_seen.wait(5)
            super().do_GET()

        @override
        def log_message(self, format, *args):
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    server_th = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_th.start()

    download_dir = str(tmp_path / "hls_downloads")
    Path(download_dir).mkdir(exist_ok=True, parents=True)
    save_settings({"download_dir": download_dir})

    try:
        task = manager.add_task(
            url=f"http://127.0.0.1:{port}/stream.m3u8",
            title="Real HLS Cancellation Test",
            quality="best",
            fmt="mp4",
        )

        # Let the download start in background thread via manager
        download_thread = threading.Thread(target=manager._execute_download, args=(task,), daemon=True)
        download_thread.start()

        # Wait until task enters downloading status or partial files appear
        start_t = time.time()
        while time.time() - start_t < 5:
            if task.status == "downloading" and (len(_names(download_dir)) > 0 or task.downloaded_bytes > 0):
                break
            time.sleep(0.05)

        # Cancel the task; release held segments once the request is visible so the engine's
        # progress hook observes it and unwinds.
        releaser = threading.Thread(
            target=lambda: (wait_until(lambda: task.cancel_requested), cancel_seen.set()), daemon=True
        )
        releaser.start()
        manager.cancel_task(task.id)

        # Wait for thread to finish
        download_thread.join(timeout=3.0)

        assert task.status == "cancelled"

        # Verify download directory has no leftover files
        remaining = _names(download_dir)
        assert remaining == [], f"Expected download dir to be empty after cancellation, found: {remaining}"

    finally:
        cancel_seen.set()
        httpd.shutdown()
        httpd.server_close()


def test_cancellation_does_not_interrupt_concurrent_downloads(tmp_path):
    """
    Cancelling one active download must NOT close open file handles of other
    concurrent downloads running in the same download directory.
    """
    download_dir = str(tmp_path)
    save_settings({"download_dir": download_dir})

    # Task A: cancelled task
    task_a = DownloadTask(task_id="task_a", url="https://example.com/a", title="Task A")
    task_a.filename = "Task A.mp4"
    task_a.filepath = str(Path(download_dir) / "Task A.mp4")
    task_a.tracked_files.add(str(Path(download_dir) / "Task A.mp4.part"))
    task_a.status = "cancelled"
    task_a.started_at = time.time()

    # Create Task A partial file
    task_a_part = str(Path(download_dir) / "Task A.mp4.part")
    Path(task_a_part).write_bytes(b"data_a")

    # Task B: concurrent active download with an open file stream
    task_b_part = str(Path(download_dir) / "Concurrent Task B.mp4.part")
    concurrent_handle = Path(task_b_part).open("wb")  # noqa: SIM115 - intentionally kept open to verify concurrent handle preservation
    concurrent_handle.write(b"initial_data_b")
    concurrent_handle.flush()

    try:
        # Run cleanup for Task A
        deleted = cleanup_task_files(task_a, download_dir)

        # Task A files should be deleted
        assert not Path(task_a_part).exists()
        assert task_a_part in deleted

        # Concurrent task's handle MUST still be open and writable
        assert not concurrent_handle.closed, "Concurrent task handle was closed by Task A cleanup!"
        # Writing to the concurrent handle must succeed and not raise 'write to closed file'
        concurrent_handle.write(b"more_data_b")
        concurrent_handle.flush()

        # Concurrent task's file must still exist
        assert Path(task_b_part).exists()
    finally:
        concurrent_handle.close()


@pytest.mark.parametrize(
    ("cancelled_name", "similar_name"),
    [
        ("2025.mp4", "2025_1.mp4"),
        ("2025.mp4", "2025_2.mp4"),
        ("2025.mp4", "2025.1.mp4"),
        ("2025.mp4", "2025.special.mp4"),
        ("2025.mp4", "2025.final.mp4"),
        ("2025.mp4", "2025 Episode 1.mp4"),
        ("2025.mp4", "2025-01.mp4"),
        ("2025.mp4", "202501.mp4"),
        ("Video.mp4", "Video 2.mp4"),
        ("Video.mp4", "Video.Season1.mp4"),
    ],
)
def test_cancellation_does_not_affect_files_with_similar_names(tmp_path, cancelled_name, similar_name):
    """
    Cancelling a download (e.g. 2025.mp4) must NOT close handles or delete
    files of similarly named downloads (e.g. 2025_1.mp4, 2025_2.mp4, 2025.1.mp4).
    """
    download_dir = str(tmp_path)
    save_settings({"download_dir": download_dir})

    base_title = Path(cancelled_name).stem
    task = DownloadTask(task_id="test_cancel", url=f"https://example.com/{base_title}", title=base_title)
    task.filename = cancelled_name
    task.filepath = str(Path(download_dir) / cancelled_name)
    task.status = "cancelled"
    task.started_at = time.time()

    # Create cancelled task partial files
    files_to_cancel = [
        str(Path(download_dir) / f"{cancelled_name}.part"),
        str(Path(download_dir) / f"{cancelled_name}.ytdl"),
        str(Path(download_dir) / f"{cancelled_name}.part-Frag2.part"),
    ]
    for f in files_to_cancel:
        task.tracked_files.add(f)
        Path(f).write_bytes(b"cancelled_task_data")

    # Create similarly named active file and keep an open file handle
    similar_part = str(Path(download_dir) / f"{similar_name}.part")
    similar_handle = Path(similar_part).open("wb")  # noqa: SIM115 - intentionally kept open to verify handle preservation
    similar_handle.write(b"active_similar_data")
    similar_handle.flush()

    try:
        # Run cleanup on the cancelled task
        deleted = cleanup_task_files(task, download_dir)

        # Cancelled files must be removed
        for f in files_to_cancel:
            assert not Path(f).exists(), f"Expected {f} to be deleted!"
            assert f in deleted

        # Similarly named file MUST NOT be deleted
        assert Path(similar_part).exists(), f"Similar file {similar_name}.part was wrongly deleted!"
        assert similar_part not in deleted

        # Handle for similarly named task MUST still be open and writable
        assert not similar_handle.closed, f"Handle for {similar_name}.part was closed by cleanup!"

        similar_handle.write(b"_additional_bytes")
        similar_handle.flush()
    finally:
        similar_handle.close()


def test_cleanup_nonexistent_directory(tmp_path):
    task = DownloadTask("t_ghost", "https://example.com/v")
    assert cleanup_task_files(task, download_dir=str(tmp_path / "ghost_dir_123")) == []


def test_release_file_handles_empty():
    assert release_file_handles(task_filepaths=[]) == 0
    assert release_file_handles(task_filepaths=None) == 0


def test_cleanup_with_tracked_files(tmp_path):
    download_dir = str(tmp_path / "tracked_dir")
    Path(download_dir).mkdir(exist_ok=True, parents=True)
    task = DownloadTask("t_tracked", "https://example.com/tracked")
    p1 = str(Path(download_dir) / "frag1.part")
    Path(p1).write_bytes(b"data")
    task.tracked_files.add(p1)
    task.status = "cancelled"
    deleted = cleanup_task_files(task, download_dir)
    assert p1 in deleted
    assert not Path(p1).exists()


def test_remove_file_with_retry_without_heap_scan(tmp_path, monkeypatch):
    """Cleanup releases handles once up front, so its deletion retries only collect garbage."""
    import gc

    test_file = tmp_path / "locked_retry.part"
    test_file.write_bytes(b"data")
    monkeypatch.setattr(gc, "get_objects", lambda: pytest.fail("retries must not scan the heap"))

    # Emulate Windows sharing semantics: the first two removals fail as if the file were locked.
    real_unlink = Path.unlink
    attempts = []

    def locked_unlink(path, *args, **kwargs):
        attempts.append(path)
        if len(attempts) <= 2:
            raise PermissionError(32, "The process cannot access the file because it is being used", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_unlink)

    assert remove_file_with_retry(str(test_file), max_retries=3, delay=0.01, scan_heap=False) is True
    assert not test_file.exists()
    assert len(attempts) == 3


class BlockingEngine:
    """Stands in for the engine: holds a partial file open until released, then finishes."""

    def __init__(self, download_dir, outcome="completed"):
        self.download_dir = download_dir
        self.outcome = outcome
        self.started = threading.Event()
        self.release = threading.Event()
        self.handle = None
        self.reports: list[bool] = []
        self.write_error: Exception | None = None

    def __call__(self, task, report_status, claim_name=None):
        report_status(task, "downloading", None)
        partial = str(Path(self.download_dir) / f"{task.title}.mp4.part")
        task.tracked_files.add(partial)
        self.handle = Path(partial).open("wb")  # noqa: SIM115 - stays open across calls, like yt-dlp's writer
        self.handle.write(b"first chunk")
        self.started.set()
        assert self.release.wait(5)
        try:
            # Still writing after the user cancelled, as a worker blocked on the network does.
            self.handle.write(b"second chunk")
            self.handle.flush()
        except ValueError as err:
            self.write_error = err
        self.handle.close()
        self.reports.append(report_status(task, self.outcome, "boom" if self.outcome == "failed" else None))


@pytest.mark.parametrize("outcome", ["completed", "failed"])
@pytest.mark.manual_dispatch
def test_cancel_leaves_running_worker_files_until_it_exits(manager, isolated_env, monkeypatch, outcome):
    download_dir = isolated_env["download_dir"]
    engine = BlockingEngine(str(download_dir), outcome)
    monkeypatch.setattr("server.downloader.execute_download", engine)
    monkeypatch.setattr("server.downloader.WORKER_EXIT_WAIT_SECONDS", 0.05)

    task = manager.add_task("https://example.com/slow.mp4", title="Slow")
    with manager._lock:
        manager._start_task_locked(task)
        worker = manager._active_threads[task.id]
    try:
        assert engine.started.wait(5)
        assert manager.cancel_task(task.id) is True

        # The worker outlived the wait: its file stays open and on disk while it runs.
        assert task.status == "cancelled"
        assert task.id in manager._active_threads
        assert engine.handle is not None
        assert not engine.handle.closed
        assert (download_dir / "Slow.mp4.part").exists()
    finally:
        engine.release.set()

    worker.join(5)
    assert not worker.is_alive()
    # Its late report is overruled, and it cleans up once it has stopped writing.
    assert engine.write_error is None
    assert engine.reports == [False]
    assert task.status == "cancelled"
    assert task.completed_at is not None
    assert task.error_message is None
    assert _names(download_dir) == []


@pytest.mark.manual_dispatch
def test_clear_during_worker_unwind_defers_cleanup_to_worker(manager, monkeypatch):
    cleaned = []
    monkeypatch.setattr("server.downloader.cleanup_task_files", lambda task: cleaned.append(task.id))
    reported = threading.Event()
    release = threading.Event()

    def engine(task, report_status, claim_name=None):
        report_status(task, "failed", "boom")
        reported.set()
        assert release.wait(5)

    monkeypatch.setattr("server.downloader.execute_download", engine)
    task = manager.add_task("https://example.com/broken.mp4", title="Broken")
    with manager._lock:
        manager._start_task_locked(task)
        worker = manager._active_threads[task.id]
    try:
        assert reported.wait(5)
        assert manager.clear_task(task.id) is True
        assert manager.get_task(task.id) is None
        assert cleaned == []
    finally:
        release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert cleaned == [task.id]


@pytest.mark.parametrize("stop", ["cancel", "clear_failed"])
@pytest.mark.manual_dispatch
def test_name_stays_reserved_until_stopped_worker_is_cleaned_up(manager, isolated_env, monkeypatch, stop):
    # A task re-added meanwhile must not share the name whose files are about to be deleted.
    monkeypatch.setattr("server.downloader.WORKER_EXIT_WAIT_SECONDS", 0.05)
    started, release = threading.Event(), threading.Event()

    def engine(task, report_status, claim_name=None):
        report_status(task, "downloading", None)
        if stop == "clear_failed":
            report_status(task, "failed", "boom")
        started.set()
        assert release.wait(5)

    monkeypatch.setattr("server.downloader.execute_download", engine)
    url = "https://example.com/again.mp4"
    old = manager.add_task(url, title="Again")
    assert manager.start_task(old.id) is True
    worker = manager._active_threads[old.id]
    try:
        assert started.wait(5)
        assert (manager.cancel_task if stop == "cancel" else manager.clear_task)(old.id) is True
        if stop == "cancel":
            # Clearing the entry early must not free the name either.
            assert manager.clear_task(old.id) is True

        new = manager.add_task(url, title="Again")
        assert new.title == "Again (1)"
        partial = isolated_env["download_dir"] / f"{new.title}.mp4.part"
        partial.write_bytes(b"new download")
    finally:
        release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert partial.read_bytes() == b"new download"
    assert old.id not in manager._reservations


@pytest.mark.parametrize("clear", ["one", "all"])
@pytest.mark.manual_dispatch
def test_clearing_cancelled_task_keeps_a_later_download_of_the_same_name(manager, isolated_env, clear):
    url = "https://example.com/again.mp4"
    old = manager.add_task(url, title="Again")
    # As after a run that had started: its output path is known.
    output = isolated_env["download_dir"] / "Again.mp4"
    old.started_at = time.time()
    old.set_output(str(output))
    old.track(str(output))
    assert manager.cancel_task(old.id) is True

    new = manager.add_task(url, title="Again")
    assert new.title == "Again"
    output.write_bytes(b"finished video")

    if clear == "one":
        assert manager.clear_task(old.id) is True
    else:
        manager.clear_finished()
    assert old.id not in manager.tasks
    assert output.read_bytes() == b"finished video"
    assert new.id in manager._reservations


@pytest.mark.manual_dispatch
def test_cancelling_a_task_that_never_started_keeps_files_sharing_its_title_prefix(manager, isolated_env):
    download_dir = isolated_env["download_dir"]
    names = ["Show.S01E01.mp4", "Show.S01E02.mp4.part", "Show.notes.txt"]
    for name in names:
        (download_dir / name).write_bytes(b"unrelated")

    task = manager.add_task("https://example.com/show.mp4", title="Show")
    assert task.title == "Show"
    assert manager.cancel_task(task.id) is True
    assert sorted(_names(download_dir)) == names


@pytest.mark.manual_dispatch
def test_worker_that_reports_cancelled_itself_is_cleaned_up(manager, monkeypatch):
    # Nothing cleans a cancelled task later, so its worker must even without a user's request.
    cleaned = []
    monkeypatch.setattr("server.downloader.cleanup_task_files", lambda task: cleaned.append(task.id))
    monkeypatch.setattr(
        "server.downloader.execute_download",
        lambda task, report_status, claim_name=None: report_status(task, "cancelled", None),
    )
    task = manager.add_task("https://example.com/stopped.mp4", title="Stopped")
    manager._execute_download(task)
    assert task.status == "cancelled"
    assert cleaned == [task.id]
    assert task.id not in manager._reservations


def test_cleanup_removes_a_tracked_symlink_not_its_target(tmp_path):
    """A tracked path that is a symlink is removed itself; the file it points to stays."""
    user_file = tmp_path / "Holiday.mp4"
    user_file.write_bytes(b"user file")
    link = tmp_path / "Clip.mp4.part"
    try:
        link.symlink_to(user_file)
    except OSError:
        pytest.skip("creating symlinks is not permitted here")
    task = DownloadTask(task_id="symlinked", url="https://example.com/clip", title="Clip")
    task.filename = "Clip.mp4"
    task.started_at = time.time() - 10
    task.track(str(link))

    deleted = cleanup_task_files(task, str(tmp_path))

    assert [Path(p).name for p in deleted] == ["Clip.mp4.part"]
    assert not link.is_symlink()
    assert user_file.read_bytes() == b"user file"


def test_cleanup_removes_a_tracked_dangling_symlink(tmp_path):
    """A tracked symlink whose target is gone is still the task's file, so it is removed."""
    link = tmp_path / "Clip.mp4.part"
    try:
        link.symlink_to(tmp_path / "gone.mp4")
    except OSError:
        pytest.skip("creating symlinks is not permitted here")
    task = DownloadTask(task_id="dangling", url="https://example.com/clip", title="Clip")
    task.filename = "Clip.mp4"
    task.started_at = time.time() - 10
    task.track(str(link))

    deleted = cleanup_task_files(task, str(tmp_path))

    assert [Path(p).name for p in deleted] == ["Clip.mp4.part"]
    assert not link.is_symlink()


def test_remove_file_with_retry_treats_a_missing_file_as_removed(tmp_path):
    assert remove_file_with_retry(tmp_path / "missing.part") is True
