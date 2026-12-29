import os
import subprocess
import time
from pathlib import Path
from typing import Any, cast

import pytest
import yt_dlp

from server.cleanup import cleanup_task_files
from server.config import save_settings
from server.engine import _settle_output
from server.task import DownloadTask
from server.utils import STAGING_DIR_NAME, effective_download_dir, get_unique_base, staging_dir
from server.ydl_options import build_ydl_options
from tests.media import needs_ffmpeg, serve_directory, wrap_hooks


@needs_ffmpeg
@pytest.mark.manual_dispatch
def test_merged_download_only_shows_finished_file(manager, tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    # Separate video and audio streams make yt-dlp download .f<format> files, then merge
    # them through a .temp.mp4 file before the result exists.
    # ffmpeg's DASH muxer finds the segment folder by searching the output path for "/" only,
    # so a Windows path would put the segments in the current directory and the download
    # would retry missing fragments for minutes. A bare name inside cwd avoids paths entirely.
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10",
         "-f", "lavfi", "-i", "sine=duration=2", "-map", "0:v", "-map", "1:a",
         "-c:v", "mpeg4", "-c:a", "aac", "-f", "dash", "-seg_duration", "1", "manifest.mpd"],
        cwd=media,
        check=True,
        timeout=60,
    )
    assert any(media.glob("chunk-stream*.m4s")), "ffmpeg wrote no DASH segments next to the manifest"
    download_dir = tmp_path / "library"
    download_dir.mkdir()
    staging = download_dir / STAGING_DIR_NAME
    save_settings({"download_dir": str(download_dir)})

    visible: set[str] = set()
    staged_before_merge: list[str] = []

    def snapshot(d):
        visible.update(p.name for p in download_dir.iterdir())
        if d.get("postprocessor") == "Merger" and d.get("status") == "started":
            staged_before_merge.extend(sorted(p.name for p in staging.iterdir()) if staging.exists() else [])

    wrap_hooks(monkeypatch, on_progress=snapshot, on_postprocess=snapshot)
    with serve_directory(media) as base:
        task = manager.add_task(url=f"{base}/manifest.mpd", title="Merged Clip", fmt="mp4")
        manager._execute_download(task)

    final = download_dir / "Merged Clip.mp4"
    assert task.status == "completed", task.error_message
    assert task.filepath == str(final)
    assert task.file_size == final.stat().st_size > 0
    # Both streams waited in the staging folder; the download folder never showed them.
    assert len(staged_before_merge) == 2
    assert all(name.startswith("Merged Clip.f") for name in staged_before_merge)
    assert visible <= {STAGING_DIR_NAME, "Merged Clip.mp4"}
    # Once nothing else is downloading, the empty staging folder is removed.
    assert [p.name for p in download_dir.iterdir()] == ["Merged Clip.mp4"]


@pytest.mark.manual_dispatch
def test_finished_file_blocked_by_existing_name_fails_the_task(manager, tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    payload = b"\0" * 4096
    (media / "clip.mp4").write_bytes(payload)
    download_dir = tmp_path / "library"
    download_dir.mkdir()
    save_settings({"download_dir": str(download_dir)})
    final = download_dir / "Clash.mp4"

    def occupy_final_name(d):
        # Another program creates the same name after the download started.
        if d.get("status") == "finished" and not final.exists():
            final.write_bytes(b"someone else's file")

    wrap_hooks(monkeypatch, on_progress=occupy_final_name)
    with serve_directory(media) as base:
        task = manager.add_task(url=f"{base}/clip.mp4", title="Clash")
        manager._execute_download(task)

    assert task.status == "failed"
    assert "already exists" in (task.error_message or "")
    assert final.read_bytes() == b"someone else's file"
    # The finished download is kept in the staging folder instead of being lost.
    assert (download_dir / STAGING_DIR_NAME / "Clash.mp4").read_bytes() == payload


def test_cleanup_removes_staged_files_and_keeps_others(tmp_path):
    download_dir = tmp_path / "library"
    staging = download_dir / STAGING_DIR_NAME
    staging.mkdir(parents=True)
    own = [
        "My Video.f137.mp4", "My Video.f140.m4a.part", "My Video.f140.m4a.ytdl",
        "My Video.f140.m4a.part-Frag3.part", "My Video.temp.mp4", "My Video.mp4",
    ]
    for name in own:
        (staging / name).write_bytes(b"partial")
    (staging / "Other Video.mp4.part").write_bytes(b"other task")
    # A finished file from an earlier download with the same name stays untouched.
    earlier = download_dir / "My Video.mp4"
    earlier.write_bytes(b"finished earlier")
    old = time.time() - 3600
    os.utime(earlier, (old, old))

    task = DownloadTask("staged", "https://example.com/v", title="My Video")
    task.started_at = time.time()
    # Only the planned final path is known, as when cancelling before any progress report.
    task.filepath = str(download_dir / "My Video.mp4")
    task.filename = "My Video.mp4"

    deleted = cleanup_task_files(task, str(download_dir))

    assert sorted(Path(p).name for p in deleted) == sorted(own)
    assert [p.name for p in staging.iterdir()] == ["Other Video.mp4.part"]
    assert earlier.read_bytes() == b"finished earlier"


@pytest.mark.parametrize(
    ("staged_name", "expected"),
    [
        ("Clip.mp4.part", "Clip (1)"),
        ("Clip.f137.mp4", "Clip (1)"),
        ("Clip.temp.mp4", "Clip (1)"),
        ("Clip.mp4.part-Frag2.part", "Clip (1)"),
        ("Clip.mp4.ytdl", "Clip (1)"),
        ("CLIP.MP4.PART", "Clip (1)"),
        ("Clip.fhls-1080.mp4.part", "Clip (1)"),
        ("Clip Two.mp4.part", "Clip"),
    ],
)
def test_unique_name_avoids_staged_partials(tmp_path, staged_name, expected):
    staging = tmp_path / STAGING_DIR_NAME
    staging.mkdir()
    (staging / staged_name).write_bytes(b"partial")

    assert get_unique_base(str(tmp_path), "Clip") == expected


@pytest.mark.parametrize(
    "folder",
    [
        "~/Videos",
        "$STREAMDL_TEST_HOME/Videos",
        "  ~/Videos  ",
        "~/Movies: 2024/new.",
        "~/a?b*c",
        "~/x/../Videos",
    ],
)
def test_effective_download_dir_is_where_yt_dlp_writes(tmp_path, monkeypatch, folder):
    """Staging, cleanup and the open-file checks must use the folder yt-dlp really writes to."""
    home = tmp_path / "home"
    for var in ("HOME", "USERPROFILE", "STREAMDL_TEST_HOME"):
        monkeypatch.setenv(var, str(home))
    task = DownloadTask(task_id="paths", url="https://example.com/clip", title="Clip")
    opts = build_ydl_options(task, folder, lambda _: None, lambda _: None, tls_mode="auto", concurrent_fragments=1)

    effective = effective_download_dir(folder)

    with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
        assert effective == ydl.get_output_path()
        assert str(Path(staging_dir(effective)) / "Clip.mp4") == ydl.get_output_path("temp", "Clip.mp4")
    assert Path(effective).is_relative_to(home)
    assert effective_download_dir(effective) == effective


@pytest.mark.parametrize(("seen", "planned", "downloads", "expected"), [
    # The file after post-processing outranks every other name.
    (f"{STAGING_DIR_NAME}/a.webm", "a.webm", [{"_filename": "a.webm", "filepath": "a.mp3"}], "a.mp3"),
    ("a.webm", "a.webm", [{"filepath": "a.mp3"}], "a.mp3"),
    # Without it, a file seen in the download folder stays the result.
    ("seen.mp4", "a.mp4", [{"_filename": "a.mp4"}], "seen.mp4"),
    # A staged path is not a result: the planned name is, the video's own first.
    (f"{STAGING_DIR_NAME}/a.mp4", "a.mp4", [{"_filename": "b.mp4"}], "a.mp4"),
    (f"{STAGING_DIR_NAME}/a.mp4", None, [{"_filename": "b.mp4"}], "b.mp4"),
    (None, "a.mp4", None, "a.mp4"),
    # Nothing usable reported.
    (f"{STAGING_DIR_NAME}/a.mp4", None, [{"_filename": None, "filepath": None}], None),
    (f"{STAGING_DIR_NAME}/a.mp4", None, [], None),
])
def test_settled_output_file(tmp_path, seen, planned, downloads, expected):
    def path(name):
        return name and str(tmp_path / name)

    task = DownloadTask("settle", "https://site.example/v")
    if seen:
        task.set_output(path(seen))
    info = {
        "_filename": path(planned),
        "requested_downloads": downloads and [{k: path(v) for k, v in entry.items()} for entry in downloads],
    }

    _settle_output(task, info, str(tmp_path / STAGING_DIR_NAME))

    assert task.filepath == path(expected)
    if expected:
        assert task.filename == expected
    # Cleanup must find every reported file, not only the result.
    reported = {planned, *(name for entry in downloads or () for name in entry.values())} - {None}
    assert task.tracked_files == {path(name) for name in reported}
