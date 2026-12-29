import threading
import time
from pathlib import Path

import pytest

from server.engine import _show_cooldown
from server.progress import ACTIVE_FRAGMENT_WINDOW_SECONDS, ProgressTracker
from server.remux import MkvRemuxerPP
from server.task import DownloadCancelledError, DownloadPausedError, DownloadTask, WorkerStatus


class StatusLog:
    """A StatusReporter that records every report and accepts them all."""

    def __init__(self) -> None:
        self.reports: list[WorkerStatus] = []

    def __call__(self, task: DownloadTask, status: WorkerStatus, error: str | None) -> bool:
        self.reports.append(status)
        return True


@pytest.fixture
def task(isolated_env):
    return DownloadTask("tracker", "https://media.test/video.mp4", title="Tracker")


def downloading(downloaded: int, total: int | None = None, name: str = "video.mp4.part", **extra) -> dict:
    return {
        "status": "downloading", "filename": "video.mp4", "tmpfilename": name,
        "downloaded_bytes": downloaded, "total_bytes": total, **extra,
    }


def test_progress_never_moves_backwards_within_a_file(task):
    tracker = ProgressTracker(task, StatusLog())

    tracker.on_progress(downloading(50, 100))
    assert (task.progress, task.downloaded_bytes) == (50.0, 50)

    # A grown size estimate would put the ratio at 30%; the bar and byte count stay put.
    tracker.on_progress(downloading(60, 200))
    assert (task.progress, task.downloaded_bytes, task.total_bytes) == (50.0, 60, 200)

    # A late callback with fewer bytes neither lowers the count nor the bar.
    tracker.on_progress(downloading(40, 200))
    assert (task.progress, task.downloaded_bytes) == (50.0, 60)

    tracker.on_progress(downloading(180, 200))
    assert (task.progress, task.downloaded_bytes) == (90.0, 180)


def test_each_stream_file_starts_from_its_own_baseline(task):
    tracker = ProgressTracker(task, StatusLog())

    tracker.on_progress(downloading(90, 100, name="video.f1.mp4.part"))
    tracker.on_progress(downloading(10, 100, name="video.f2.m4a.part"))

    assert (task.progress, task.downloaded_bytes) == (10.0, 10)


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        pytest.param([downloading(10), downloading(20), downloading(30)], 3, id="growing"),
        pytest.param([downloading(10), downloading(10), downloading(5)], 1, id="repeated-or-smaller"),
        pytest.param([downloading(0)], 0, id="no-bytes"),
        pytest.param(
            [downloading(10, name="a.part"), downloading(10, name="b.part")], 2, id="separate-files",
        ),
        pytest.param(
            [{"status": "downloading", "downloaded_bytes": 10}], 0, id="no-file-name",
        ),
        pytest.param([{"status": "finished", "filename": "video.mp4"}], 0, id="finished"),
    ],
)
def test_new_data_is_saved_only_by_calls_that_received_new_bytes(task, calls, expected):
    tracker = ProgressTracker(task, StatusLog())
    saved = 0
    for call in calls:
        tracker.on_progress(call)
        saved += tracker.saved_new_data()
    assert saved == expected


def test_unfragmented_stream_saves_each_byte_it_reports(task):
    tracker = ProgressTracker(task, StatusLog())

    tracker.on_progress(downloading(10))
    assert tracker.saved_new_data()
    # Already counted, and a repeated offset is nothing new.
    assert not tracker.saved_new_data()
    tracker.on_progress(downloading(10))
    assert not tracker.saved_new_data()


def test_fragmented_stream_saves_only_appended_fragments(task, tmp_path):
    part, final = tmp_path / "video.mp4.part", tmp_path / "video.mp4"
    part.write_bytes(b"x" * 100)
    tracker = ProgressTracker(task, StatusLog())

    def call(downloaded: int) -> dict:
        return {
            "status": "downloading", "filename": str(final), "tmpfilename": str(part),
            "downloaded_bytes": downloaded, "fragment_index": 2, "fragment_count": 4,
        }

    # The counter includes fragments in flight; the file holds what an earlier run appended.
    tracker.on_progress(call(250))
    assert not tracker.saved_new_data()
    part.write_bytes(b"x" * 200)
    assert tracker.saved_new_data()
    assert not tracker.saved_new_data()
    # Once finished, the stream's data is in the renamed file.
    part.rename(final)
    assert not tracker.saved_new_data()
    final.write_bytes(b"x" * 300)
    assert tracker.saved_new_data()


def test_concurrent_progress_calls_are_serialized(task):
    active = 0
    overlaps = 0
    guard = threading.Lock()

    def report_status(task, status, error):
        nonlocal active, overlaps
        with guard:
            active += 1
            overlaps += active > 1
        time.sleep(0.0005)
        with guard:
            active -= 1
        return True

    tracker = ProgressTracker(task, report_status)
    threads_count, calls_per_thread = 8, 50
    start = threading.Barrier(threads_count)

    def worker(offset: int) -> None:
        start.wait()
        for step in range(calls_per_thread):
            tracker.on_progress(downloading(offset + step * threads_count, 10_000))

    threads = [threading.Thread(target=worker, args=(offset,)) for offset in range(1, threads_count + 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    highest = threads_count + (calls_per_thread - 1) * threads_count
    assert overlaps == 0
    assert task.downloaded_bytes == highest
    assert task.progress == round(highest / 10_000 * 100, 1)
    assert tracker.saved_new_data()


def fragment(index: int, count: int = 100) -> dict:
    return downloading(index * 10, fragment_index=index, fragment_count=count)


def report_from_workers(tracker: ProgressTracker, calls: list[dict]) -> None:
    """Make each progress call from its own thread, as yt-dlp's fragment workers do.

    The threads stay alive until all have reported, as pool threads do, because an
    ended thread's ident can be reused.
    """
    done = threading.Barrier(len(calls))

    def worker(call: dict) -> None:
        tracker.on_progress(call)
        done.wait(timeout=10)

    threads = [threading.Thread(target=worker, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)


def test_active_fragments_count_workers_that_reported_recently(task):
    now = [100.0]
    tracker = ProgressTracker(task, StatusLog(), clock=lambda: now[0])

    report_from_workers(tracker, [fragment(index) for index in range(3)])
    assert task.active_fragments == 3
    assert task.to_dict()["active_fragments"] == 3

    # Repeated calls from one worker count once.
    tracker.on_progress(fragment(3))
    tracker.on_progress(fragment(4))
    assert task.active_fragments == 4

    # Workers that went quiet (pool winding down, fragments used up) drop out.
    now[0] += ACTIVE_FRAGMENT_WINDOW_SECONDS + 0.1
    tracker.on_progress(fragment(5))
    assert task.active_fragments == 1

    tracker.on_progress({"status": "finished", "filename": "video.mp4"})
    assert task.active_fragments is None


def test_active_fragments_absent_for_download_without_fragments(task):
    tracker = ProgressTracker(task, StatusLog())
    tracker.on_progress(downloading(10, 100))
    assert task.active_fragments is None


def test_reset_transfer_stats_clears_active_fragments(task):
    tracker = ProgressTracker(task, StatusLog())
    tracker.on_progress(fragment(1))
    assert task.active_fragments == 1
    task.reset_transfer_stats()
    assert task.active_fragments is None


@pytest.mark.parametrize("call", [
    downloading(10, 100),
    fragment(1),
    {"status": "finished", "filename": "video.mp4"},
], ids=["bytes", "fragment", "finished"])
def test_progress_reading_replaces_cooldown_countdown(task, call):
    _show_cooldown(task, 5.0)
    ProgressTracker(task, StatusLog()).on_progress(call)
    assert task.rate_limited is False
    assert task.speed != "Rate limited"


def test_finished_call_reports_processing_and_sets_output(task, tmp_path):
    reports = StatusLog()
    tracker = ProgressTracker(task, reports)
    output = str(tmp_path / "video.mp4")

    tracker.on_progress(downloading(10, 100, speed=1_000_000))
    assert task.speed_raw == 1_000_000
    tracker.on_progress({"status": "finished", "filename": output})

    assert reports.reports == ["downloading", "processing"]
    # The dashboard adds up speed_raw, so a stream that is done must not leave its last speed.
    assert (task.progress, task.speed, task.speed_raw, task.eta) == (100.0, "Finalizing...", 0, "00:00")
    assert task.filepath == str(Path(output).absolute())
    assert str(Path(output).absolute()) in task.tracked_files


def test_disk_check_runs_only_for_downloading_calls(task):
    checks: list[None] = []
    tracker = ProgressTracker(task, StatusLog(), check_disk=lambda: checks.append(None))

    tracker.on_progress(downloading(10, 100))
    tracker.on_progress({"status": "finished", "filename": "video.mp4"})

    assert len(checks) == 1


@pytest.mark.parametrize(
    ("flag", "error"),
    [("cancel_requested", DownloadCancelledError), ("pause_requested", DownloadPausedError)],
)
def test_progress_raises_once_interrupted(task, flag, error):
    reports = StatusLog()
    tracker = ProgressTracker(task, reports)
    setattr(task, flag, True)

    with pytest.raises(error):
        tracker.on_progress(downloading(10, 100))

    # The files seen are still tracked for cleanup, but no progress is reported.
    assert str(Path("video.mp4.part").absolute()) in task.tracked_files
    assert reports.reports == []
    assert not tracker.saved_new_data()


FINISHED_STREAM = {"status": "finished", "filename": "video.mp4"}


def test_completed_stream_and_post_processing_stop_only_for_a_cancel(task):
    reports = StatusLog()
    tracker = ProgressTracker(task, reports)
    task.pause_requested = True

    tracker.on_progress(FINISHED_STREAM)
    for status in ("started", "finished"):
        tracker.on_postprocess({"status": status, "postprocessor": "Merger", "info_dict": {}})
    assert reports.reports == ["processing", "processing"]

    task.cancel_requested = True
    with pytest.raises(DownloadCancelledError):
        tracker.on_progress(FINISHED_STREAM)
    for status in ("started", "finished"):
        with pytest.raises(DownloadCancelledError):
            tracker.on_postprocess({"status": status, "postprocessor": "Merger", "info_dict": {}})
    assert reports.reports == ["processing", "processing"]


@pytest.mark.parametrize(("postprocessor", "converted"), [
    ("ExtractAudio", "song.mp3"), (MkvRemuxerPP.pp_key(), "song.mkv"),
])
def test_conversion_tracks_converted_file_before_it_exists(task, tmp_path, postprocessor, converted):
    tracker = ProgressTracker(task, StatusLog())
    source = str(tmp_path / "song.webm")

    tracker.on_postprocess({
        "status": "started", "postprocessor": postprocessor,
        "info_dict": {"filepath": source, "ext": "webm"},
    })

    assert task.tracked_files == {source, str(tmp_path / converted)}


def test_post_processing_starts_with_the_first_postprocessor_and_ends_on_new_downloads(task):
    reports = StatusLog()
    tracker = ProgressTracker(task, reports)

    # The video stream finishing is not the end: a separate audio stream may follow.
    tracker.on_progress({"status": "finished", "filename": "video.f1.mp4"})
    assert not task.post_processing

    tracker.on_postprocess({"status": "started", "postprocessor": "Merger", "info_dict": {}})
    assert task.processing_step == "merging"
    task.processing_progress = 100.0
    tracker.on_postprocess({"status": "finished", "postprocessor": "Merger", "info_dict": {}})
    assert (task.processing_step, task.processing_progress) == (None, None)
    tracker.on_postprocess({"status": "started", "postprocessor": "MoveFiles", "info_dict": {}})
    assert task.post_processing
    # Reported once, when post-processing begins.
    assert reports.reports == ["processing", "processing"]

    # A later download (e.g. a playlist's next entry) contacts the provider again.
    tracker.on_progress(downloading(10, 100))
    assert not task.post_processing
    assert reports.reports[-1] == "downloading"


def test_post_processing_stops_when_its_report_is_overruled(task):
    tracker = ProgressTracker(task, lambda _task, _status, _error: False)

    with pytest.raises(DownloadCancelledError):
        tracker.on_postprocess({"status": "started", "info_dict": {}})
