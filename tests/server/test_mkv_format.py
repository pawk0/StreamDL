"""Choosing MKV gives an MKV file, whatever container the site uses."""

import json
import subprocess
from pathlib import Path

import pytest
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessorError

from server.cleanup import cleanup_task_files
from server.engine import estimate_task_space, execute_download
from server.file_type import read_media_container_ext
from server.remux import MkvRemuxerPP
from server.task import DownloadTask
from tests.media import AUDIO_INPUT, VIDEO_INPUT, needs_ffmpeg, serve_directory

MIB = 1024 * 1024


def ffmpeg(*args: object) -> None:
    subprocess.run(["ffmpeg", "-v", "error", *map(str, args)], check=True, timeout=60)


def streams(path: Path) -> list[str]:
    """The codec of each stream; every packet is read, so damaged data fails."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-count_packets", "-show_entries", "stream=codec_name,nb_read_packets",
         "-of", "json", str(path)], check=True, capture_output=True, text=True, timeout=60,
    )
    assert not result.stderr
    found = json.loads(result.stdout)["streams"]
    assert all(int(s["nb_read_packets"]) > 0 for s in found)
    return [s["codec_name"] for s in found]


@pytest.fixture
def download(tmp_path, isolated_env):
    """Serve files from a folder and download one of them as MKV."""
    site = tmp_path / "site"
    site.mkdir()

    def run(name: str, quality: str = "best") -> DownloadTask:
        with serve_directory(site) as base:
            task = DownloadTask("mkv", f"{base}/{name}", title="Clip", fmt="mkv", quality=quality)
            execute_download(task, download_dir=str(isolated_env["download_dir"]))
        return task

    return site, run


def files_in(folder: Path) -> list[Path]:
    """Every file, the staging folder's included."""
    return [p for p in folder.rglob("*") if p.is_file()]


def assert_only_output(isolated_env, task, name):
    output = isolated_env["download_dir"] / name
    assert task.status == "completed", task.error_message
    assert (task.filename, task.filepath) == (name, str(output))
    assert task.file_size == output.stat().st_size
    # The original is gone.
    assert files_in(isolated_env["download_dir"]) == [output]
    return output


@needs_ffmpeg
@pytest.mark.parametrize(("source", "codecs"), [
    ("hls.m3u8", ["mpeg2video", "aac"]),
    ("dash.mpd", ["mpeg4", "aac"]),
])
def test_streams_become_mkv(isolated_env, media_url, source, codecs):
    task = DownloadTask("mkv", media_url(source), title="Clip", fmt="mkv")
    execute_download(task, download_dir=str(isolated_env["download_dir"]))

    output = assert_only_output(isolated_env, task, "Clip.mkv")
    assert read_media_container_ext(output) == "mkv"
    assert streams(output) == codecs


@needs_ffmpeg
@pytest.mark.parametrize(("name", "codec"), [("a.mp4", "mpeg4"), ("a.webm", "libvpx"), ("a.vid", "mpeg4")])
def test_direct_files_become_mkv(download, isolated_env, name, codec):
    site, run = download
    muxer = "webm" if name.endswith("webm") else "mp4"
    ffmpeg(*VIDEO_INPUT, "-c:v", codec, "-f", muxer, site / name)

    output = assert_only_output(isolated_env, run(name), "Clip.mkv")
    assert read_media_container_ext(output) == "mkv"


@needs_ffmpeg
def test_mp4_subtitles_are_converted(download, isolated_env, tmp_path):
    """MKV has no counterpart of MP4's text subtitles, so copying them as they are fails."""
    site, run = download
    subtitles = tmp_path / "s.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    ffmpeg(*VIDEO_INPUT, "-i", subtitles, "-c:v", "mpeg4", "-c:s", "mov_text", site / "a.mp4")

    output = assert_only_output(isolated_env, run("a.mp4"), "Clip.mkv")
    assert streams(output) == ["mpeg4", "subrip"]


@needs_ffmpeg
@pytest.mark.parametrize(("quality", "expected"), [("best", "Clip.m4a"), ("audio", "Clip.mp3")])
def test_audio_is_not_put_into_mkv(download, isolated_env, quality, expected):
    site, run = download
    ffmpeg(*AUDIO_INPUT, "-c:a", "aac", site / "song.m4a")

    assert_only_output(isolated_env, run("song.m4a", quality), expected)


def fail_remux(self, path, out_path, opts, **kwargs):
    Path(out_path).write_bytes(b"half-written")
    raise FFmpegPostProcessorError("Conversion failed!")


@needs_ffmpeg
def test_file_ffmpeg_cannot_remux_keeps_its_container(download, isolated_env, monkeypatch):
    site, run = download
    ffmpeg(*VIDEO_INPUT, "-c:v", "mpeg4", site / "a.mp4")
    monkeypatch.setattr(MkvRemuxerPP, "run_ffmpeg", fail_remux)

    output = assert_only_output(isolated_env, run("a.mp4"), "Clip.mp4")
    assert output.read_bytes() == (site / "a.mp4").read_bytes()


@needs_ffmpeg
@pytest.mark.parametrize(("details", "kept"), [
    pytest.param({"protocol": "http_dash_segments"}, True, id="one-period"),
    pytest.param({"protocol": "http_dash_segments", "is_dash_periods": True}, False, id="several-periods"),
    pytest.param({"protocol": "http_dash_segments", "is_live": True}, False, id="live"),
    pytest.param({"protocol": "https", "is_live": True}, True, id="not-dash"),
])
def test_failed_remux_never_delivers_an_unrepaired_dash_file(tmp_path, monkeypatch, details, kept):
    """yt-dlp leaves repairing these files to the remuxer, so without it they are not complete."""
    folder = tmp_path / "staging"
    folder.mkdir()
    source = folder / "Clip.mp4"
    source.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    monkeypatch.setattr(MkvRemuxerPP, "run_ffmpeg", fail_remux)
    info = {"filepath": str(source), "ext": "mp4", **details}

    if kept:
        assert MkvRemuxerPP().run(info) == ([], info)
    else:
        with pytest.raises(FFmpegPostProcessorError, match="Conversion failed!"):
            MkvRemuxerPP().run(info)
    # The download stays for a retry; the half-written MKV does not.
    assert files_in(folder) == [source]


@needs_ffmpeg
def test_failed_hls_remux_fails_and_a_retry_completes_it(isolated_env, media_url, monkeypatch):
    """The HLS download is MPEG-TS data named .mp4, which must not be delivered."""
    download_dir = isolated_env["download_dir"]
    task = DownloadTask("mkv", media_url("hls.m3u8"), title="Clip", fmt="mkv")
    with monkeypatch.context() as patch:
        patch.setattr(MkvRemuxerPP, "run_ffmpeg", fail_remux)
        execute_download(task, download_dir=str(download_dir))
    assert task.status == "failed"
    assert "Conversion failed!" in (task.error_message or "")
    assert not [p for p in download_dir.iterdir() if p.is_file()]

    task.status = "queued"
    execute_download(task, download_dir=str(download_dir))
    output = assert_only_output(isolated_env, task, "Clip.mkv")
    assert streams(output) == ["mpeg2video", "aac"]


@needs_ffmpeg
def test_cancel_during_remux_leaves_no_files(download, isolated_env, monkeypatch):
    site, run = download
    ffmpeg(*VIDEO_INPUT, "-c:v", "mpeg4", site / "a.mp4")
    original = MkvRemuxerPP.run_ffmpeg
    tasks: list[DownloadTask] = []
    track = DownloadTask.track

    def remember(self, path):
        tasks.append(self)
        track(self, path)

    def cancelled(self, *args, **kwargs):
        tasks[0].cancel_requested = True
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DownloadTask, "track", remember)
    monkeypatch.setattr(MkvRemuxerPP, "run_ffmpeg", cancelled)
    task = run("a.mp4")
    assert task.status == "cancelled"

    cleanup_task_files(task)
    assert not files_in(isolated_env["download_dir"])


def test_text_reply_is_still_reported(download, isolated_env):
    site, run = download
    (site / "a.vid").write_text("File not found")

    task = run("a.vid")

    assert task.status == "failed"
    assert "text response instead of the video" in (task.error_message or "")


@pytest.mark.parametrize(("fmt", "quality", "info", "extra"), [
    pytest.param("mkv", "best", {"ext": "mp4"}, 5 * MIB, id="remuxed"),
    pytest.param("mkv", "best", {"ext": "mkv"}, 0, id="already-mkv"),
    pytest.param("mkv", "best", {"ext": "mp4", "protocol": "m3u8_native"}, 5 * MIB, id="hls-copied-once"),
    pytest.param("mkv", "audio", {"ext": "m4a"}, 5 * MIB, id="mp3-only"),
    pytest.param("mp4", "best", {"ext": "webm"}, 0, id="mp4-keeps-container"),
])
def test_space_estimate_counts_the_remux_copy(fmt, quality, info, extra):
    task = DownloadTask("mkv", "https://site.example/a", fmt=fmt, quality=quality)
    estimate = estimate_task_space(task, {"filesize": 5 * MIB, **info})
    assert estimate is not None
    assert (estimate.download, estimate.peak_extra) == (5 * MIB, extra)
