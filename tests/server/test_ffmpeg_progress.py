"""How far ffmpeg is with a merge, conversion or remux: server/patches/progress.py."""

import subprocess
from pathlib import Path

import pytest
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

from server.engine import _DownloadJob, execute_download
from server.patches.progress import _follow
from server.task import DownloadTask
from tests.media import needs_ffmpeg


def test_each_new_position_is_reported_once():
    seconds: list[float] = []
    values = ("N/A", "500000", "500000", "1500000", "1000000", "2000000")
    _follow([line for v in values for line in (f"out_time_us={v}\n", "progress=continue\n")], seconds.append)
    assert seconds == [0.5, 1.5, 2.0]


@pytest.fixture
def reported(monkeypatch) -> list[tuple[str | None, float]]:
    """The step and percentage of each report."""
    reports: list[tuple[str | None, float]] = []
    original = _DownloadJob._report_processed

    def record(self, percent):
        original(self, percent)
        assert self.task.processing_progress == percent
        reports.append((self.task.processing_step, percent))

    monkeypatch.setattr(_DownloadJob, "_report_processed", record)
    return reports


def _run(url: str, folder: Path, quality: str, fmt: str) -> DownloadTask:
    task = DownloadTask("progress", url, title="Clip", quality=quality, fmt=fmt)
    execute_download(task, download_dir=str(folder), resolver=lambda *_: None)
    return task


@needs_ffmpeg
@pytest.mark.parametrize(("source", "quality", "fmt", "step"), [
    ("dash.mpd", "best", "mp4", "merging"),
    ("song.m4a", "audio", "mp3", "converting"),
    ("hls.m3u8", "best", "mkv", "remuxing"),
    # yt-dlp's own repair of an HLS file, which has no name on the dashboard.
    ("hls.m3u8", "best", "mp4", None),
])
def test_steps_report_how_far_they_are(isolated_env, media_url, reported, source, quality, fmt, step):
    task = _run(media_url(source), isolated_env["download_dir"], quality, fmt)
    assert task.status == "completed", task.error_message
    assert {name for name, _ in reported} == {step}
    percentages = [percent for _, percent in reported]
    assert percentages == sorted(percentages)
    # ffmpeg always prints where it ended.
    assert percentages[-1] == pytest.approx(100, abs=6)
    # Nothing is left over once the task is done.
    assert (task.processing_step, task.processing_progress) == (None, None)


@needs_ffmpeg
def test_progress_is_unknown_without_ffprobe(isolated_env, media_url, monkeypatch, reported):
    url = media_url("dash.mpd")
    monkeypatch.setattr(FFmpegPostProcessor, "probe_available", False)
    task = _run(url, isolated_env["download_dir"], "best", "mp4")
    assert task.status == "completed", task.error_message
    assert reported == []


@needs_ffmpeg
def test_other_ffmpeg_runs_are_left_alone(tmp_path):
    """Without the option nothing is followed, and ffmpeg's messages still reach the caller."""
    source, target = tmp_path / "a.wav", tmp_path / "b.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", str(source)], check=True, timeout=60)
    messages = FFmpegPostProcessor().run_ffmpeg(str(source), str(target), ["-c", "copy"])
    assert target.stat().st_size > 0
    assert "Output #0" in messages
