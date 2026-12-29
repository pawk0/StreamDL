"""Finished .vid downloads are named after the container they really hold."""

import subprocess

import pytest

from server.app import SAFE_MEDIA_EXTENSIONS
from server.engine import execute_download
from server.file_type import media_container_ext
from server.task import DownloadTask
from tests.media import AUDIO_INPUT, VIDEO_INPUT, needs_ffmpeg, serve_directory

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256
UNKNOWN = b"\x00\x01\x02\x03" * 64


@pytest.mark.parametrize(("head", "expected"), [
    pytest.param(MP4, "mp4", id="mp4"),
    pytest.param(b"\x00\x00\x00\x14ftypqt  ", "mov", id="quicktime"),
    pytest.param(b"\x00\x00\x00\x14ftypM4A ", "m4a", id="m4a"),
    pytest.param(b"\x00\x00\x00\x14ftypavif", None, id="avif-image"),
    pytest.param((b"\x47" + b"\x00" * 187) * 3, "ts", id="mpeg-ts"),
    pytest.param((b"\x00" * 4 + b"\x47" + b"\x00" * 187) * 3, "m2ts", id="m2ts"),
    pytest.param(b"\x47" + b"\x00" * 600, None, id="lone-sync-byte"),
    pytest.param(b"RIFF\x00\x00\x00\x00WAVE", None, id="wav"),
    pytest.param(b"MZ" + b"\x00" * 600, None, id="executable"),
    pytest.param(UNKNOWN, None, id="unknown"),
    pytest.param(b"", None, id="empty"),
])
def test_media_container_ext(head, expected):
    assert media_container_ext(head) == expected


@needs_ffmpeg
@pytest.mark.parametrize(("muxer", "codec", "expected"), [
    ("mp4", "mpeg4", "mp4"), ("mov", "mpeg4", "mov"), ("mpegts", "mpeg2video", "ts"),
    ("matroska", "mpeg4", "mkv"), ("webm", "libvpx", "webm"), ("avi", "mpeg4", "avi"),
    ("flv", "flv", "flv"), ("asf", "wmv2", "wmv"), ("vob", "mpeg2video", "mpg"),
])
def test_media_container_ext_of_real_files(tmp_path, muxer, codec, expected):
    path = tmp_path / "clip.vid"
    subprocess.run(
        ["ffmpeg", "-v", "error", *VIDEO_INPUT, "-r", "25", "-c:v", codec, "-f", muxer, str(path)], check=True, timeout=60,
    )
    assert media_container_ext(path.read_bytes()[:4096]) == expected
    assert expected in SAFE_MEDIA_EXTENSIONS


def _download(tmp_path, isolated_env, content, name="clip.vid", quality="best"):
    source = tmp_path / "site"
    source.mkdir()
    (source / name).write_bytes(content)
    with serve_directory(source) as base:
        task = DownloadTask("vid", f"{base}/{name}", title="Clip", quality=quality)
        execute_download(task, download_dir=str(isolated_env["download_dir"]))
    return task


@pytest.mark.parametrize(("content", "name", "expected"), [
    pytest.param(MP4, "clip.vid", "Clip.mp4", id="recognized"),
    pytest.param(MP4, "clip.VID", "Clip.mp4", id="upper-case"),
    pytest.param(UNKNOWN, "clip.vid", "Clip.vid", id="unrecognized-kept"),
    pytest.param(MP4, "clip.mkv", "Clip.mkv", id="other-extensions-untouched"),
])
def test_download_is_named_after_its_content(tmp_path, isolated_env, content, name, expected):
    task = _download(tmp_path, isolated_env, content, name)

    output = isolated_env["download_dir"] / expected
    assert task.status == "completed"
    assert (task.filename, task.filepath) == (expected, str(output))
    assert task.file_size == len(content)
    assert [p.name for p in isolated_env["download_dir"].iterdir() if p.is_file()] == [expected]
    assert output.read_bytes() == content


def test_existing_file_is_never_replaced(tmp_path, isolated_env, monkeypatch):
    existing = isolated_env["download_dir"] / "Clip.mp4"

    def appears_late(path):
        existing.write_bytes(b"mine")
        return "mp4"

    monkeypatch.setattr("server.engine.read_media_container_ext", appears_late)
    task = _download(tmp_path, isolated_env, MP4)

    assert task.status == "completed"
    assert task.filename == "Clip.vid"
    assert existing.read_bytes() == b"mine"


@needs_ffmpeg
def test_audio_download_of_vid_still_becomes_mp3(tmp_path, isolated_env):
    song = tmp_path / "song.m4a"
    subprocess.run(["ffmpeg", "-v", "error", *AUDIO_INPUT, "-c:a", "aac", str(song)], check=True, timeout=60)
    task = _download(tmp_path, isolated_env, song.read_bytes(), quality="audio")

    assert task.status == "completed"
    assert task.filename == "Clip.mp3"
