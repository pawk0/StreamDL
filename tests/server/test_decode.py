"""The optional full check decodes a finished download to find damaged data: server/patches/decode.py."""

import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

from server.config import save_settings
from server.engine import _DownloadJob, execute_download
from server.patches import decode
from server.patches.decode import DAMAGED_WARNING, DecodeCheckPP, DecodeErrors, DecodePosition
from server.patches.playable import MediaLength, StreamLength
from server.task import DownloadTask
from tests.media import needs_ffmpeg, serve_directory
from tests.waiting import wait_until

VIDEO = ("-f", "lavfi", "-i", "testsrc=duration=20:size=160x120:rate=10")
AUDIO = ("-f", "lavfi", "-i", "sine=duration=20")
CODECS = {".webm": ("-c:v", "libvpx", "-deadline", "realtime", "-c:a", "libopus")}


def ffmpeg(*args: object, cwd: Path | None = None) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], cwd=cwd, check=True, timeout=60)


def build(path: Path) -> bytes:
    ffmpeg(*VIDEO, *AUDIO, *CODECS.get(path.suffix, ("-c:v", "mpeg4", "-g", "10", "-c:a", "aac")), path)
    return path.read_bytes()


def zero_middle(path: Path) -> None:
    """Overwrite a tenth of the media with zeros. Size, index and packet list stay as they were."""
    data = path.read_bytes()
    start, length = len(data) // 2, len(data) // 10
    path.write_bytes(data[:start] + bytes(length) + data[start + length:])


@pytest.fixture
def download(tmp_path, isolated_env):
    site = tmp_path / "site"
    site.mkdir()

    def run(name: str, *, quality: str = "best", fmt: str = "mp4", deep: bool = True) -> DownloadTask:
        save_settings({"deep_verify": deep})
        with serve_directory(site) as base:
            task = DownloadTask("decode", f"{base}/{name}", title="Clip", quality=quality, fmt=fmt)
            execute_download(task, download_dir=str(isolated_env["download_dir"]), resolver=lambda *_: None)
        return task

    return site, run


def _files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.rglob("*") if p.is_file())


@pytest.mark.parametrize(("line", "count", "first", "no_decoder"), [
    ("[h264 @ 0x55d0] [error] Invalid NAL unit size (0 > 91).", 1, "Invalid NAL unit size (0 > 91).", False),
    ("[error] Error while decoding stream #0:0: Invalid data", 1, "Error while decoding stream #0:0: Invalid data", False),
    ("[in#0 @ 0x1] [mov @ 0x2] [fatal] moov atom not found", 1, "moov atom not found", False),
    # A stream joined from several recordings, and nothing wrong with it.
    ("[null @ 0x55d0] [error] Application provided invalid, non monotonically increasing dts to muxer", 0, "", False),
    ("[aost#0:1/pcm_s16le @ 0x1] [error] Non-monotonic DTS", 0, "", False),
    ("[mpegts @ 0x55d0] [warning] Packet corrupt (stream = 0, dts = 1)", 0, "", False),
    # Counted on its own, as it may only mean the end of the file.
    ("[opus @ 0x55d0] [error] Error parsing Opus packet header.", 0, "", False),
    # Timing information ahead of its parameters, which the picture does not need.
    ("[h264 @ 0x55d0] [error] non-existing SPS 0 referenced in buffering period", 0, "", False),
    ("[h264 @ 0x55d0] [error] non-existing PPS 0 referenced", 1, "non-existing PPS 0 referenced", False),
    ("    Last message repeated 3 times", 0, "", False),
    ("[error] Decoder (codec av1) not found for input stream #0:0", 1,
     "Decoder (codec av1) not found for input stream #0:0", True),
    ("[vist#0:0/av1 @ 0x1] [error] Decoding requested, but no decoder found for: av1", 1,
     "Decoding requested, but no decoder found for: av1", True),
])
def test_ffmpeg_messages(line, count, first, no_decoder):
    errors = DecodeErrors()
    errors.read([line + "\n"])
    assert (errors.count, errors.first, errors.no_decoder) == (count, first, no_decoder)


@pytest.mark.parametrize(("values", "seconds"), [
    (["N/A"], None),
    (["-23000"], None),
    (["N/A", "1500000"], 1.5),
    # Never backwards.
    (["1500000", "1000000", "N/A"], 1.5),
])
def test_ffmpeg_position(values, seconds):
    position = DecodePosition()
    position.read(line for value in values for line in ("frame=1\n", f"out_time_us={value}\n", "progress=continue\n"))
    assert position.seconds == seconds


@pytest.fixture
def reported(monkeypatch) -> list[float]:
    """The percentages shown while a check is halfway through each file of 20 seconds and at its end."""
    percentages: list[float] = []

    def run_ffmpeg(_self, _path, _input_options, _output_options, report=None):
        if report is not None:
            report(10)
            report(20)
        return 0, DecodeErrors()

    monkeypatch.setattr(DecodeCheckPP, "_run_ffmpeg", run_ffmpeg)
    monkeypatch.setattr(_DownloadJob, "_report_verified", lambda _self, percent: percentages.append(percent))
    return percentages


@needs_ffmpeg
def test_progress_of_one_file(download, reported):
    site, run = download
    build(site / "a.mp4")
    task = run("a.mp4")
    assert task.status == "completed", task.error_message
    assert reported == pytest.approx([50, 100], abs=1)


@needs_ffmpeg
def test_progress_covers_separate_streams_by_size(download, reported):
    site, run = download
    ffmpeg(*VIDEO, "-c:v", "mpeg4", "-g", "10", site / "v.mp4")
    ffmpeg(*AUDIO, "-c:a", "aac", site / "a.m4a")
    ffmpeg("-i", "v.mp4", "-i", "a.m4a", "-map", "0", "-map", "1", "-c", "copy", "-f", "dash", "index.mpd", cwd=site)
    task = run("index.mpd")
    assert task.status == "completed", task.error_message
    share = (site / "v.mp4").stat().st_size / sum((site / name).stat().st_size for name in ("v.mp4", "a.m4a")) * 100
    assert reported == pytest.approx([share / 2, share, (share + 100) / 2, 100], abs=2)


@needs_ffmpeg
def test_progress_is_unknown_without_ffprobe(download, monkeypatch, reported):
    site, run = download
    build(site / "a.mp4")
    monkeypatch.setattr(FFmpegPostProcessor, "probe_available", False)
    task = run("a.mp4")
    assert (task.status, task.warning) == ("completed", None), task.error_message
    assert reported == []


@pytest.mark.parametrize(("container", "seconds"), [
    # ffmpeg closes the jumps in MPEG-TS and keeps them elsewhere.
    ("mpegts", 12), ("mov,mp4,m4a,3gp,3g2,mj2", 9000),
])
def test_length_ffmpeg_counts_to(container, seconds):
    stream = StreamLength("video", packets=100, played=12, skipped=8988, first=4, end=9004)
    media = MediaLength(container, streams=[stream])
    assert media.shown(media.streams) == seconds
    assert media.shown(media.of_kind("audio")) == 0


@needs_ffmpeg
@pytest.mark.parametrize(("whole_file", "at_end", "warning"), [
    pytest.param(1, 1, None, id="ffmpeg8-intact"),
    pytest.param(2, 1, DAMAGED_WARNING, id="ffmpeg8-damaged"),
    pytest.param(1, 0, DAMAGED_WARNING, id="other-versions-damaged"),
])
def test_opus_reports_at_the_end_of_a_file_are_no_damage(download, monkeypatch, whole_file, at_end, warning):
    """ffmpeg 8 reports a broken Opus packet at the end of every WebM file; other versions do not."""
    site, run = download
    build(site / "a.webm")

    def run_ffmpeg(_self, _path, input_options, _output_options, _report=None):
        return 0, DecodeErrors(opus_packets=at_end if "-sseof" in input_options else whole_file)

    monkeypatch.setattr(DecodeCheckPP, "_run_ffmpeg", run_ffmpeg)
    task = run("a.webm")
    assert (task.status, task.warning) == ("completed", warning), task.error_message


@needs_ffmpeg
def test_single_broken_opus_packet_is_found(download):
    site, run = download
    ffmpeg(*AUDIO, "-c:a", "libopus", site / "a.webm")
    listing = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "packet=pos", "-of", "csv=p=0", site / "a.webm"],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout.split()
    data = bytearray((site / "a.webm").read_bytes())
    # The packet follows its block's track number, time and flags. "Code 3" with no frames is invalid.
    packet = int(listing[len(listing) // 2].strip(",")) + 4
    data[packet] |= 3
    data[packet + 1] = 0
    (site / "a.webm").write_bytes(data)
    task = run("a.webm")
    assert (task.status, task.warning) == ("completed", DAMAGED_WARNING), task.error_message


@needs_ffmpeg
@pytest.mark.parametrize(("name", "fmt"), [("a.mp4", "mp4"), ("a.mp4", "mkv"), ("a.webm", "mp4")])
def test_damaged_data_completes_with_a_warning(download, isolated_env, name, fmt):
    site, run = download
    build(site / name)
    task = run(name, fmt=fmt)
    assert (task.status, task.warning) == ("completed", None), task.error_message

    zero_middle(site / name)
    task = run(name, fmt=fmt)
    assert task.status == "completed", task.error_message
    assert DAMAGED_WARNING in (task.warning or "")
    assert not task.verifying
    assert task.verify_progress is None
    assert (task.filename or "") in _files(isolated_env["download_dir"])


@needs_ffmpeg
def test_nothing_is_decoded_unless_turned_on(download, monkeypatch):
    site, run = download
    build(site / "a.mp4")
    zero_middle(site / "a.mp4")
    monkeypatch.setattr(DecodeCheckPP, "run", lambda *_: pytest.fail("decoded"))
    task = run("a.mp4", deep=False)
    assert (task.status, task.warning) == ("completed", None), task.error_message


@needs_ffmpeg
def test_stream_joined_from_several_recordings_is_not_damaged(download):
    site, run = download
    for name, start in (("0", 500), ("1", 0), ("2", 9000)):
        ffmpeg(*VIDEO, *AUDIO, "-t", "4", "-c:v", "mpeg2video", "-c:a", "aac", "-output_ts_offset", start, site / f"{name}.ts")
    entries = "#EXT-X-DISCONTINUITY\n".join(f"#EXTINF:4,\n{i}.ts\n" for i in range(3))
    (site / "index.m3u8").write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n{entries}#EXT-X-ENDLIST\n")
    task = run("index.m3u8")
    assert (task.status, task.warning) == ("completed", None), task.error_message


@needs_ffmpeg
def test_h264_timing_ahead_of_its_parameters_is_not_damaged(download):
    """Some streams have the buffering period (SEI) of a picture before its parameters (SPS and PPS)."""
    site, run = download
    ffmpeg(*VIDEO, "-c:v", "libx264", "-g", "10", "-bf", "0",
           "-x264-params", "nal-hrd=vbr:vbv-maxrate=500:vbv-bufsize=500:aud=1", site / "a.h264")
    # Each unit starts with a byte whose low five bits are its type; type 9 begins a picture.
    pictures: list[list[bytes]] = []
    for unit in re.split(rb"\x00\x00\x00?\x01", (site / "a.h264").read_bytes())[1:]:
        if unit[0] & 31 == 9:
            pictures.append([])
        pictures[-1].append(unit)
    # Type 6 is the timing information, 7 and 8 are the parameters; the picture itself stays last.
    order = {9: 0, 6: 1, 7: 2, 8: 3}
    units = [unit for picture in pictures for unit in sorted(picture, key=lambda unit: order.get(unit[0] & 31, 4))]
    (site / "a.h264").write_bytes(b"".join(b"\0\0\0\1" + unit for unit in units))
    ffmpeg("-i", site / "a.h264", "-c", "copy", "-bsf:v", "setts=ts=N/10/TB", site / "0.ts")
    (site / "index.m3u8").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:20\n#EXTINF:20,\n0.ts\n#EXT-X-ENDLIST\n")
    task = run("index.m3u8")
    assert (task.status, task.warning) == ("completed", None), task.error_message


@needs_ffmpeg
@pytest.mark.parametrize("damaged", ["v.mp4", "a.m4a", None])
def test_separate_streams_are_both_decoded(download, damaged):
    site, run = download
    ffmpeg(*VIDEO, "-c:v", "mpeg4", "-g", "10", site / "v.mp4")
    ffmpeg(*AUDIO, "-c:a", "aac", site / "a.m4a")
    if damaged:
        zero_middle(site / damaged)
    # Relative names: ffmpeg's DASH muxer misplaces segments for Windows paths.
    ffmpeg("-i", "v.mp4", "-i", "a.m4a", "-map", "0", "-map", "1", "-c", "copy", "-f", "dash", "index.mpd", cwd=site)
    task = run("index.mpd")
    assert (task.status, task.warning) == ("completed", DAMAGED_WARNING if damaged else None), task.error_message


@needs_ffmpeg
@pytest.mark.parametrize(("damaged", "warning"), [("v.mp4", None), ("a.m4a", DAMAGED_WARNING)])
def test_only_the_sound_of_an_mp3_download_counts(download, damaged, warning):
    site, run = download
    ffmpeg(*VIDEO, "-c:v", "mpeg4", "-g", "10", site / "v.mp4")
    ffmpeg(*AUDIO, "-c:a", "aac", site / "a.m4a")
    # A hole short enough for the MP3 not to come out too short.
    data = (site / damaged).read_bytes()
    at = len(data) // 2
    (site / damaged).write_bytes(data[:at] + bytes(1000) + data[at + 1000:])
    ffmpeg("-i", site / "v.mp4", "-i", site / "a.m4a", "-c", "copy", site / "clip.mp4")
    task = run("clip.mp4", quality="audio", fmt="mp3")
    assert (task.status, task.warning) == ("completed", warning), task.error_message


@needs_ffmpeg
def test_damage_is_shown_next_to_a_length_warning(download):
    site, run = download
    ffmpeg("-t", "8", *VIDEO, *AUDIO, "-c:v", "mpeg4", "-c:a", "aac", site / "a.mp4")
    zero_middle(site / "a.mp4")
    task = run("a.mp4")
    assert task.status == "completed", task.error_message
    assert task.warning == (
        "The picture of this video ends early: it is 00:08 long, and the sound 00:20. " + DAMAGED_WARNING
    )


@needs_ffmpeg
@pytest.mark.parametrize(("break_ffmpeg", "reason"), [
    (lambda patch: patch.setattr(DecodeCheckPP, "available", False), "ffmpeg was not found"),
    (lambda patch: patch.setattr(DecodeCheckPP, "executable", "no-such-ffmpeg"), "ffmpeg could not be started"),
    (lambda patch: patch.setattr(DecodeCheckPP, "_decode", lambda *_: (1, DecodeErrors())), "ffmpeg stopped before the end"),
    (lambda patch: patch.setattr(DecodeCheckPP, "_decode", lambda *_: (1, DecodeErrors(1, "x", no_decoder=True))),
     "your ffmpeg cannot decode its format"),
], ids=["missing", "not-startable", "stopped", "no-decoder"])
def test_check_that_cannot_run_says_so(download, monkeypatch, break_ffmpeg, reason):
    site, run = download
    build(site / "a.mp4")
    break_ffmpeg(monkeypatch)
    task = run("a.mp4")
    assert task.status == "completed", task.error_message
    assert task.warning == f"This video could not be checked for damaged data: {reason}."


@needs_ffmpeg
@pytest.mark.manual_dispatch
def test_cancel_stops_a_running_check(manager, isolated_env, tmp_path, monkeypatch):
    """The check can take minutes, so it runs at a low priority, and a cancel ends ffmpeg at once."""
    site = tmp_path / "site"
    site.mkdir()
    build(site / "a.mp4")
    started: list[subprocess.Popen[str]] = []
    creation_flags: list[int] = []

    class SlowPopen(decode.Popen):
        """Reads the file at its playing speed, which takes 20 seconds."""

        def __init__(self, args, *remaining, **kwargs):
            super().__init__([args[0], "-re", *args[1:]], *remaining, **kwargs)
            creation_flags.append(kwargs["creationflags"])
            started.append(self)

    monkeypatch.setattr(decode, "Popen", SlowPopen)
    save_settings({"deep_verify": True})
    with serve_directory(site) as base:
        task = manager.add_task(f"{base}/a.mp4", title="Clip")
        worker = threading.Thread(target=manager._execute_download, args=(task,), daemon=True)
        worker.start()
        wait_until(lambda: started)
        assert task.verifying
        wait_until(lambda: task.verify_progress)
        assert 0 < (task.verify_progress or 0) < 50
        # Downloads and other programs go first.
        if sys.platform == "win32":
            assert creation_flags == [subprocess.BELOW_NORMAL_PRIORITY_CLASS]
        else:
            nicer = os.getpriority(os.PRIO_PROCESS, started[0].pid) - os.getpriority(os.PRIO_PROCESS, 0)
            assert nicer == decode._NICENESS
        assert not manager.pause_task(task.id)
        manager.cancel_task(task.id)
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert started[0].poll() is not None
    assert task.status == "cancelled"
    assert _files(isolated_env["download_dir"]) == []
