"""A finished download plays as long as it should: server/patches/playable.py."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP
from yt_dlp.postprocessor.movefilesafterdownload import MoveFilesAfterDownloadPP
from yt_dlp.utils import DownloadError

from server.engine import execute_download
from server.patches import playable
from server.patches.playable import parse_packets
from server.task import DownloadTask
from tests.media import needs_ffmpeg, serve_directory

VIDEO = ("-f", "lavfi", "-i", "testsrc=duration=20:size=160x120:rate=10")
AUDIO = ("-f", "lavfi", "-i", "sine=duration=20")
CODECS = {".webm": ("-c:v", "libvpx", "-deadline", "realtime", "-c:a", "libopus"), ".flv": ("-c:v", "flv", "-c:a", "aac")}


def ffmpeg(*args: object) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True, timeout=60)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    """Whole 20-second files, built once."""
    folder = tmp_path_factory.mktemp("playable")

    def build(name: str) -> Path:
        path = folder / name
        if not path.exists():
            codecs = CODECS.get(path.suffix, ("-c:v", "mpeg4", "-g", "10", "-c:a", "aac"))
            flags = ("-movflags", "+faststart") if path.suffix == ".mp4" else ()
            ffmpeg(*VIDEO, *AUDIO, *codecs, *flags, path)
        return path

    return build


@pytest.fixture
def download(tmp_path, isolated_env):
    site = tmp_path / "site"
    site.mkdir()

    def run(name: str, task: DownloadTask | None = None, *, quality: str = "best", fmt: str = "mp4") -> DownloadTask:
        with serve_directory(site) as base:
            task = task or DownloadTask("length", f"{base}/{name}", title="Clip", quality=quality, fmt=fmt)
            task.url = f"{base}/{name}"
            for page in site.glob("*.html"):
                page.write_text(page.read_text().replace("BASE", base))
            task.status = "queued"
            execute_download(task, download_dir=str(isolated_env["download_dir"]), resolver=lambda *_: None)
        return task

    return site, run


def _files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.rglob("*") if p.is_file())


def cut(data: bytes) -> bytes:
    return data[: len(data) * 6 // 10]


def cut_open_ended(data: bytes) -> bytes:
    """Cut an MP4 whose media box does not state its size."""
    at = data.index(b"mdat")
    return cut(data[: at - 4] + bytes(4) + data[at:])


def without_middle(data: bytes) -> bytes:
    """An MPEG-TS file that lacks its middle third."""
    third = len(data) // 188 // 3 * 188
    return data[:third] + data[2 * third:]


def blank_middle(data: bytes) -> bytes:
    third = len(data) // 3
    return data[:third] + bytes(third) + data[2 * third:]


# --- Counting --------------------------------------------------------------------------------


def _probe(kind: str, packets: list[tuple[float, float]], *, fmt: str = "mpegts", stated: str = "N/A") -> list[str]:
    return [
        *(f"packet|stream_index=0|pts_time={t}|dts_time={t}|duration_time={d or 'N/A'}|flags=K__\n" for t, d in packets),
        f"stream|index=0|codec_type={kind}|duration={stated}|disposition:attached_pic=0\n",
        f"format|format_name={fmt}|duration=99\n",
    ]


@pytest.mark.parametrize(("kind", "packets", "played", "skipped"), [
    pytest.param("audio", [(i, 1) for i in range(5)], 5, 0, id="steady"),
    pytest.param("audio", [(0, 1), (1, 1), (9, 1)], 3, 7, id="gap"),
    pytest.param("audio", [(50, 1), (51, 1), (0, 1), (1, 1)], 4, 0, id="timestamps-restart"),
    pytest.param("audio", [(0, 0.02), (0.021, 0.02), (0.04, 0.02)], 0.06, 0, id="rounded-timestamps"),
    pytest.param("video", [(0, 0.04), (8, 0.04), (16, 0.04)], 16.04, 15.92, id="still-images"),
    pytest.param("video", [(0, 30), (30, 30)], 60, 0, id="still-images-with-length"),
    pytest.param("video", [(0, 0.04), (60, 0.04)], 0.08, 59.96, id="video-gap"),
    pytest.param("video", [(0, 0), (0.05, 0), (0.1, 0)], 0.1, 0, id="no-packet-length"),
])
def test_stream_length(kind, packets, played, skipped):
    [stream] = parse_packets(_probe(kind, packets)).streams
    assert stream.kind == kind
    assert stream.packets == len(packets)
    assert (stream.played, stream.skipped) == pytest.approx((played, skipped))


def test_only_shown_video_and_audio_count():
    media = parse_packets([
        "packet|stream_index=0|pts_time=-1.0|dts_time=-1.0|duration_time=1.0|flags=KD_\n",
        # Some ffprobe versions add an empty section to a line, and list streams once more.
        "packet|stream_index=0|pts_time=0.0|dts_time=N/A|duration_time=1.0|flags=K__|\n",
        "packet|stream_index=1|pts_time=0.0|dts_time=0.0|duration_time=0.04|flags=K__\n",
        "packet|stream_index=2|pts_time=0.0|dts_time=0.0|duration_time=7.0|flags=K__\n",
        "program|stream|index=0|codec_type=audio|duration=1.0\n",
        "\n",
        "stream|index=0|codec_type=audio|duration=1.0|disposition:attached_pic=0\n",
        "stream|index=1|codec_type=video|duration=1.0|disposition:attached_pic=1\n",
        "stream|index=2|codec_type=subtitle|duration=N/A|disposition:attached_pic=0\n",
        "format|format_name=matroska,webm|duration=7.0\n",
    ])
    assert [(s.kind, s.packets, s.played) for s in media.streams] == [("audio", 1, 1.0)]
    # The subtitles explain the file's stated length.
    assert media.cut_short() is None


@pytest.mark.parametrize(("fmt", "stated", "expected"), [
    ("mov,mp4,m4a,3gp,3g2,mj2", "5", None),
    ("mov,mp4,m4a,3gp,3g2,mj2", "6.9", None),
    ("mov,mp4,m4a,3gp,3g2,mj2", "20", (5, 20)),
    ("mov,mp4,m4a,3gp,3g2,mj2", "N/A", None),
    ("matroska,webm", "N/A", (105, 200)),
    ("flv", "N/A", (105, 200)),
    # An estimate from the bit rate, not something the file states.
    ("mp3", "20", None),
])
def test_cut_short(fmt, stated, expected):
    # An MP4 stream may start late; the others count from zero.
    lines = _probe("audio", [(100 + i, 1) for i in range(5)], fmt=fmt, stated=stated)
    lines[-1] = lines[-1].replace("=99", "=200")
    assert parse_packets(lines).cut_short() == expected


# --- Single files ----------------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize("name", ["a.mp4", "a.webm", "a.flv", "a.ts"])
def test_whole_file_completes_without_warning(media, download, name):
    site, run = download
    (site / name).write_bytes(media(name).read_bytes())
    task = run(name)
    assert task.status == "completed", task.error_message
    assert task.warning is None


@needs_ffmpeg
@pytest.mark.parametrize(("name", "damage"), [("a.mp4", cut_open_ended), ("a.webm", cut), ("a.flv", cut)])
def test_file_that_ends_early_fails_and_a_retry_starts_over(media, download, isolated_env, name, damage):
    site, run = download
    whole = media(name).read_bytes()
    (site / name).write_bytes(damage(whole))
    task = run(name)
    assert task.status == "failed"
    assert re.search(r"it says it is 00:20 long, but its data ends after 00:1[0-3]", task.error_message or "")
    assert _files(isolated_env["download_dir"]) == []

    (site / name).write_bytes(whole)
    task.reset_for_retry()
    run(name, task)
    assert task.status == "completed", task.error_message
    assert Path(task.filepath or "").read_bytes() == whole


@needs_ffmpeg
def test_file_with_a_hole_completes_with_a_warning(media, download):
    site, run = download
    (site / "a.ts").write_bytes(without_middle(media("a.ts").read_bytes()))
    task = run("a.ts")
    assert task.status == "completed", task.error_message
    assert re.fullmatch(r"About 00:0[5-7] is missing from the middle of this video\.", task.warning or "")
    assert task.to_dict()["warning"] == task.warning

    # Another run of the task judges its own result.
    task.reset_for_retry()
    assert task.warning is None


@needs_ffmpeg
@pytest.mark.parametrize(("stated", "warning"), [
    (21, None),
    (60, "This video is only 00:20 long, but the site says 01:00. It may be a preview or incomplete."),
])
def test_length_the_site_states(media, download, stated, warning):
    site, run = download
    (site / "a.webm").write_bytes(media("a.webm").read_bytes())
    details = {"@context": "https://schema.org", "@type": "VideoObject", "name": "Clip",
               "contentUrl": "BASE/a.webm", "duration": f"PT{stated}S"}
    (site / "page.html").write_text(f'<html><script type="application/ld+json">{json.dumps(details)}</script></html>')
    task = run("page.html")
    assert (task.status, task.warning) == ("completed", warning), task.error_message


@needs_ffmpeg
@pytest.mark.parametrize(("inputs", "warning"), [
    pytest.param((*VIDEO, "-t", "8", *AUDIO), "The sound of this video ends early: it is 00:08 long, and the picture 00:20.",
                 id="short-audio"),
    pytest.param(("-t", "8", *VIDEO, *AUDIO), "The picture of this video ends early: it is 00:08 long, and the sound 00:20.",
                 id="short-video"),
    pytest.param((*VIDEO, "-t", "17", *AUDIO), None, id="slightly-shorter-audio"),
    # Music with a cover image: one frame, however long the player shows it.
    pytest.param(("-t", "0.1", *VIDEO, *AUDIO), None, id="still-image"),
])
@pytest.mark.parametrize("name", ["a.mp4", "a.webm"])
def test_picture_and_sound_of_one_file_are_compared(download, name, inputs, warning):
    site, run = download
    ffmpeg(*inputs, *CODECS.get(Path(name).suffix, ("-c:v", "mpeg4", "-c:a", "aac")), site / name)
    task = run(name)
    assert (task.status, task.warning) == ("completed", warning), task.error_message


@needs_ffmpeg
def test_trimmed_mp4_is_whole(media, download):
    """Its edit list hides the media before the cut, which starts at the keyframe before it."""
    site, run = download
    source = site / "long.mp4"
    ffmpeg(*VIDEO, *AUDIO, "-c:v", "mpeg4", "-g", "600", "-c:a", "aac", source)
    ffmpeg("-ss", "10", "-i", source, "-c", "copy", site / "a.mp4")
    task = run("a.mp4", fmt="mkv")
    assert (task.status, task.warning) == ("completed", None), task.error_message
    assert (task.filename or "").endswith(".mkv")


def test_without_ffprobe_nothing_is_checked(media, download, monkeypatch):
    site, run = download
    (site / "a.webm").write_bytes(b"\x1a\x45\xdf\xa3" + bytes(5000))
    monkeypatch.setattr(playable.DownloadCheckPP, "probe_available", False)
    task = run("a.webm")
    assert (task.status, task.warning) == ("completed", None), task.error_message


@needs_ffmpeg
@pytest.mark.parametrize(("quality", "fmt"), [("best", "mp4"), ("best", "mkv"), ("audio", "mp3")])
def test_stream_joined_from_several_recordings_is_whole(download, quality, fmt):
    """The timestamps of an HLS stream may jump or start again where an advertisement was."""
    site, run = download
    for name, start in (("0", 500), ("1", 0), ("2", 9000)):
        ffmpeg(*VIDEO, *AUDIO, "-t", "8", "-c:v", "mpeg2video", "-c:a", "aac", "-output_ts_offset", start, site / f"{name}.ts")
    entries = "#EXT-X-DISCONTINUITY\n".join(f"#EXTINF:8,\n{i}.ts\n" for i in range(3))
    (site / "index.m3u8").write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:8\n{entries}#EXT-X-ENDLIST\n")
    task = run("index.m3u8", quality=quality, fmt=fmt)
    assert (task.status, task.warning) == ("completed", None), task.error_message


# --- Text instead of media -------------------------------------------------------------------


@pytest.mark.parametrize(("quality", "fmt"), [("best", "mp4"), ("best", "mkv"), ("audio", "mp3")])
def test_text_reply_never_reaches_the_download_folder(download, isolated_env, monkeypatch, quality, fmt):
    site, run = download
    (site / "a.mp4").write_text("File not found")
    moved = []
    original = MoveFilesAfterDownloadPP.run
    monkeypatch.setattr(MoveFilesAfterDownloadPP, "run", lambda self, info: (moved.append(info["filepath"]), original(self, info))[1])

    task = run("a.mp4", quality=quality, fmt=fmt)

    assert task.status == "failed"
    assert "14.0 B text response instead of the video: 'File not found'" in (task.error_message or "")
    assert moved == []
    assert _files(isolated_env["download_dir"]) == []


def test_text_reply_in_place_of_one_stream_is_found_before_the_merge(tmp_path):
    video, audio = tmp_path / "v.f1.mp4", tmp_path / "v.f2.m4a"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(64))
    audio.write_text("link expired")
    info = {
        "filepath": str(tmp_path / "v.mp4"),
        "__files_to_merge": [str(video), str(audio)],
        "requested_formats": [{"filepath": str(video)}, {"filepath": str(audio)}],
    }
    with YoutubeDL({"quiet": True}) as ydl, pytest.raises(DownloadError, match="'link expired'"):
        playable.DownloadCheckPP(ydl).run(info)
    # A retry keeps the good stream and downloads the other one again.
    assert (video.exists(), audio.exists()) == (True, False)


# --- Merging and converting ------------------------------------------------------------------


def _dash(site: Path, *, audio_seconds: int = 20) -> None:
    """A DASH stream with separate video and audio."""
    ffmpeg(*VIDEO, "-c:v", "mpeg4", "-g", "10", site / "v.mp4")
    ffmpeg("-f", "lavfi", "-i", f"sine=duration={audio_seconds}", "-c:a", "aac", site / "a.m4a")
    # Relative names: ffmpeg's DASH muxer misplaces segments for Windows paths.
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", "v.mp4", "-i", "a.m4a", "-map", "0", "-map", "1", "-c", "copy",
         "-f", "dash", "-seg_duration", "5", "-use_timeline", "1", "index.mpd"], cwd=site, check=True, timeout=60,
    )


@needs_ffmpeg
@pytest.mark.parametrize(("audio_seconds", "warning"), [
    pytest.param(20, None, id="whole"),
    pytest.param(17, None, id="slightly-shorter-audio"),
    pytest.param(8, "The sound of this video ends early: it is 00:08 long, and the picture 00:20.", id="short-audio"),
])
def test_merged_streams(download, isolated_env, audio_seconds, warning):
    site, run = download
    _dash(site, audio_seconds=audio_seconds)
    task = run("index.mpd")
    assert task.status == "completed", task.error_message
    assert task.warning == warning
    assert _files(isolated_env["download_dir"]) == [task.filename]


@needs_ffmpeg
def test_merge_that_loses_media_fails_and_keeps_its_sources(download, isolated_env, monkeypatch):
    site, run = download
    _dash(site)
    original = FFmpegMergerPP.run_ffmpeg_multiple_files

    def lossy(self, input_paths, out_path, opts, **kwargs):
        return original(self, input_paths, out_path, [*opts, "-t", "8"], **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(FFmpegMergerPP, "run_ffmpeg_multiple_files", lossy)
        task = run("index.mpd")
    assert task.status == "failed"
    assert "the result is only 00:08 long, but its source is 00:20" in (task.error_message or "")
    left = _files(isolated_env["download_dir"])
    assert len(left) == 2
    assert not any(".temp." in name for name in left)

    task.reset_for_retry()
    run("index.mpd", task)
    assert (task.status, task.warning) == ("completed", None), task.error_message
    assert _files(isolated_env["download_dir"]) == [task.filename]


@needs_ffmpeg
def test_mp3_that_lacks_part_of_its_source_fails(media, download, isolated_env):
    """ffmpeg skips audio it cannot decode; the packets of the source are all listed."""
    site, run = download
    whole = media("a.mp4").read_bytes()
    (site / "a.mp4").write_bytes(blank_middle(whole))
    task = run("a.mp4", quality="audio", fmt="mp3")
    assert task.status == "failed"
    assert re.search(r"the result is only 00:1\d long, but its source is 00:20", task.error_message or "")
    # The damaged source is gone too, so a retry downloads it again.
    assert _files(isolated_env["download_dir"]) == []

    (site / "a.mp4").write_bytes(whole)
    task.reset_for_retry()
    run("a.mp4", task)
    assert (task.status, task.warning) == ("completed", None), task.error_message
    assert _files(isolated_env["download_dir"]) == ["Clip.mp3"]


@needs_ffmpeg
def test_short_mkv_is_not_delivered(media, download, monkeypatch):
    """A remux that fails keeps the original file, which is whole."""
    site, run = download
    (site / "a.mp4").write_bytes(media("a.mp4").read_bytes())

    def lost(*_args, **_kwargs):
        return 5.0, 20.0

    monkeypatch.setattr(playable, "_lost_seconds", lost)
    task = run("a.mp4", fmt="mkv")
    assert (task.status, task.filename) == ("completed", "Clip.mp4"), task.error_message
