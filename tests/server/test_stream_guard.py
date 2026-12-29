"""Downloads never contain another stream's data or a server's text replies (server/patches/stream_guard.py)."""

import random
import re
import threading
from collections import Counter
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast, override

import pytest
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from yt_dlp import YoutubeDL
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP

from server import ydl_options
from server.config import load_settings, save_settings
from server.engine import execute_download
from server.file_type import (
    _FOREIGN_START_BYTES,
    _SCAN_CHUNK_BYTES,
    foreign_payload,
    read_foreign_payload,
    text_payload,
)
from server.patches.stream_guard import SAMPLE_BYTES
from server.task import DownloadTask
from server.utils import staging_dir
from server.ydl_options import build_ydl_options
from tests.media import wrap_hooks

RETRIES = 2
ERROR_PAGE = b"<!DOCTYPE html><html><body>Link expired</body></html>"


def _media(name: str, size: int = 40_000) -> bytes:
    """Distinct binary data; the leading zeros keep yt-dlp's MPEG-TS fixup away from it."""
    return bytes(4) + random.Random(name).randbytes(size)  # noqa: S311 - reproducible test data


OLD = [_media(f"old{i}") for i in range(4)]
NEW = [_media(f"new{i}") for i in range(4)]


class Site:
    """A local site whose routes a test changes while a download runs.

    A route is a body, an HTTP error status, or a function of the hit number returning either.
    Query strings (the "signature") are ignored for routing but kept in the request log.
    """

    def __init__(self) -> None:
        self.base = ""
        self.routes: dict[str, bytes | int | Callable[[int], bytes | int]] = {}
        self.types: dict[str, str] = {}
        # Paths whose response is cut off after this many bytes.
        self.cut: dict[str, int] = {}
        self.hits: Counter[str] = Counter()
        self.log: list[tuple[str, str | None]] = []
        self.on_request: Callable[[str], None] = lambda path: None

    def page(self, src: str) -> None:
        self.routes["/page"] = (
            f'<html><head><title>Clip</title></head><body><video src="{self.base}{src}"></video></body></html>'
        ).encode()

    def hls(self, name: str, segments: list[bytes], header: str = "") -> str:
        for index, body in enumerate(segments):
            self.routes[f"/{name}/{index}.ts"] = body
        self.routes[f"/{name}/index.m3u8"] = (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n" + header
            + "".join(f"#EXTINF:5,\n{index}.ts\n" for index in range(len(segments))) + "#EXT-X-ENDLIST\n"
        ).encode()
        return f"/{name}/index.m3u8"


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(ydl_options, "DOWNLOAD_RETRIES", RETRIES)
    monkeypatch.setattr(ydl_options, "retry_backoff", lambda n: 0)
    state = Site()
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            requested = self.headers.get("Range")
            with lock:
                state.hits[path] += 1
                state.log.append((self.path, requested))
                state.on_request(path)
                route = state.routes.get(path, 404)
                body = route(state.hits[path]) if callable(route) else route
            if isinstance(body, int):
                self.send_error(body)
                return
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", requested or "")
            total = len(body)
            if match and int(match[1]) >= total:
                self.send_error(416)
                return
            if match:
                start, end = int(match[1]), min(int(match[2] or total - 1), total - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                body = body[start:end + 1]
            else:
                self.send_response(200)
            default = "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else "text/html" if path == "/page" else "video/mp4"
            self.send_header("Content-Type", state.types.get(path, default))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:state.cut.get(path)])
            self.close_connection = True

        @override
        def log_message(self, format, *args):
            pass

    class Server(ThreadingHTTPServer):
        @override
        def handle_error(self, request, client_address):
            """Clients drop connections early on purpose."""

    with Server(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        state.base = f"http://127.0.0.1:{srv.server_port}"
        try:
            yield state
        finally:
            srv.shutdown()
            worker.join(timeout=2)


def _run(task: DownloadTask, directory: Path) -> None:
    execute_download(task, str(directory), resolver=lambda *_: None)


def _retry(task: DownloadTask, directory: Path) -> None:
    task.reset_for_retry()
    task.status = "queued"
    _run(task, directory)


def _task(site: Site) -> DownloadTask:
    return DownloadTask("guarded", site.base + "/page", title="Clip")


def _output(task: DownloadTask) -> bytes:
    assert task.status == "completed", task.error_message
    assert task.filepath is not None
    return Path(task.filepath).read_bytes()


def _staged(directory: Path, pattern: str = "*") -> list[Path]:
    return list(Path(staging_dir(str(directory))).glob(pattern))


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("by", ["automatic-resume", "retry"])
@pytest.mark.parametrize(
    "fresh",
    [
        pytest.param(OLD, id="same-stream"),
        # Same segment count and durations: only the content tells them apart.
        pytest.param(NEW, id="other-encode"),
        pytest.param([*OLD[:2], *NEW], id="other-length"),
    ],
)
def test_hls_continues_only_the_same_stream(site, tmp_path, threads, by, fresh):
    save_settings({"concurrent_fragment_downloads": threads})
    site.page(site.hls("a", OLD) + "?sig=1")
    site.routes["/a/2.ts"] = 404
    fresh_link = site.hls("b", fresh) + "?sig=2"

    def relink(path: str) -> None:
        if path == "/a/2.ts":
            site.page(fresh_link)

    if by == "automatic-resume":
        site.on_request = relink
    task = _task(site)
    _run(task, tmp_path)
    if by == "retry":
        assert task.status == "failed"
        site.page(fresh_link)
        _retry(task, tmp_path)

    assert _output(task) == b"".join(fresh)
    if fresh is OLD:
        # Segment 1 is the one compared; only a sample of it is requested.
        assert site.hits["/b/0.ts"] == 0
        assert [r for path, r in site.log if path == "/b/1.ts"] == [f"bytes=0-{SAMPLE_BYTES - 1}"]
    assert not _staged(tmp_path)


@pytest.mark.parametrize("size", [300_000, 6_000], ids=["large", "smaller-than-sample"])
@pytest.mark.parametrize("same", [True, False], ids=["same-file", "other-file"])
def test_direct_file_continues_only_the_same_file(site, tmp_path, same, size):
    old = _media("old-file", size)
    new = old if same else _media("new-file", size)
    site.routes["/a.mp4"] = lambda hit: old if hit <= 2 else 404  # extraction, then the download
    site.cut["/a.mp4"] = size // 2
    site.page("/a.mp4?sig=1")
    task = _task(site)
    _run(task, tmp_path)
    assert task.status == "failed"
    saved = _staged(tmp_path, "*.part")[0].stat().st_size
    assert saved

    site.routes["/b.mp4"] = new
    site.page("/b.mp4?sig=2")
    _retry(task, tmp_path)

    assert _output(task) == new
    assert (("/b.mp4?sig=2", f"bytes={saved}-") in site.log) is same


@pytest.mark.parametrize("threads", [1, 4])
def test_whole_but_unfinished_fragment_can_be_resumed(site, tmp_path, threads):
    """A pause can stop a fragment after its last byte arrived, but before it counts as finished."""
    save_settings({"concurrent_fragment_downloads": threads})
    site.page(site.hls("a", OLD))
    site.routes["/a/2.ts"] = 404
    task = _task(site)
    _run(task, tmp_path)
    assert task.status == "failed"
    partial = _staged(tmp_path, "*.part")[0]
    assert partial.stat().st_size == len(OLD[0] + OLD[1])
    # yt-dlp numbers fragments from 1.
    partial.with_name(f"{partial.name}-Frag3.part").write_bytes(OLD[2])

    site.routes["/a/2.ts"] = OLD[2]
    _retry(task, tmp_path)

    assert _output(task) == b"".join(OLD)
    assert ("/a/2.ts", f"bytes={len(OLD[2])}-") in site.log


def test_pause_after_a_whole_file_arrived_can_be_resumed(site, tmp_path):
    media = _media("whole")
    site.routes["/a.mp4"] = media
    site.page("/a.mp4")
    task = _task(site)

    def pause_at_the_end(d) -> None:
        if d["status"] == "downloading" and d["downloaded_bytes"] == len(media):
            task.pause_requested = True

    with pytest.MonkeyPatch.context() as patch:
        wrap_hooks(patch, on_progress=pause_at_the_end)
        _run(task, tmp_path)
    assert task.status == "pausing", task.error_message
    assert _staged(tmp_path, "*.part")[0].stat().st_size == len(media)

    task.clear_pause_requests()
    task.status = "queued"
    _run(task, tmp_path)

    assert _output(task) == media


def _failed_direct_download(site: Site, directory: Path) -> tuple[DownloadTask, bytes, Path]:
    video = _media("file", 300_000)
    site.routes["/a.mp4"] = lambda hit: video if hit <= 2 else 404
    site.cut["/a.mp4"] = 150_000
    site.page("/a.mp4")
    task = _task(site)
    _run(task, directory)
    assert task.status == "failed"
    return task, video, _staged(directory, "*.part")[0]


def test_unanswered_check_keeps_the_partial_file(site, tmp_path):
    task, video, part = _failed_direct_download(site, tmp_path)
    saved = part.read_bytes()

    # Nothing shows that the stream changed, so the saved data must survive the failure.
    site.routes["/b.mp4"] = lambda hit: video if hit == 1 else 503
    site.page("/b.mp4")
    _retry(task, tmp_path)
    assert task.status == "failed"
    assert "503" in (task.error_message or "")
    assert part.read_bytes() == saved

    site.routes["/c.mp4"] = video
    site.page("/c.mp4")
    _retry(task, tmp_path)
    assert _output(task) == video
    assert ("/c.mp4", f"bytes={len(saved)}-") in site.log


def test_unanswered_fragment_check_keeps_the_partial_file(site, tmp_path):
    site.page(site.hls("a", OLD))
    site.routes["/a/2.ts"] = 404
    task = _task(site)
    _run(task, tmp_path)

    link = site.hls("b", OLD)
    site.routes["/b/1.ts"] = ERROR_PAGE
    site.page(link)
    _retry(task, tmp_path)
    assert task.status == "failed"
    assert "Link expired" in (task.error_message or "")
    assert site.hits["/b/1.ts"] == RETRIES + 1

    site.routes["/b/1.ts"] = OLD[1]
    _retry(task, tmp_path)
    assert _output(task) == b"".join(OLD)
    assert site.hits["/b/0.ts"] == 0


def test_switching_between_hls_and_direct_never_joins(site, tmp_path):
    site.page(site.hls("a", OLD))
    site.routes["/a/2.ts"] = 404
    task = _task(site)
    _run(task, tmp_path)
    assert task.status == "failed"

    # The direct file dies too, larger than what HLS had saved; then the first stream is back.
    video = _media("file", 300_000)
    site.routes["/b.mp4"] = lambda hit: video if hit <= 2 else 404
    site.cut["/b.mp4"] = 150_000
    site.page("/b.mp4")
    _retry(task, tmp_path)
    assert task.status == "failed"
    assert not _staged(tmp_path, "*.ytdl")

    site.page(site.hls("a", OLD))
    _retry(task, tmp_path)
    assert _output(task) == b"".join(OLD)


def test_fragments_finished_ahead_of_a_stalled_first_one_are_not_reused(site, tmp_path):
    save_settings({"concurrent_fragment_downloads": 4})
    site.page(site.hls("a", OLD))
    site.routes["/a/0.ts"] = 404
    task = _task(site)
    _run(task, tmp_path)
    assert task.status == "failed"
    # What parallel workers leave behind, whether or not they got that far in this run.
    part = Path(staging_dir(str(tmp_path))) / "Clip.mp4.part"
    part.with_name(part.name + "-Frag3").write_bytes(OLD[2])
    part.with_name(part.name + "-Frag4.part").write_bytes(OLD[3][:1000])

    site.page(site.hls("b", NEW))
    _retry(task, tmp_path)
    assert _output(task) == b"".join(NEW)


def test_resumed_fmp4_hls_keeps_one_initialization_segment(site, tmp_path):
    init = _media("init", 500)
    site.routes["/a/init.mp4"] = init
    site.page(site.hls("a", OLD, '#EXT-X-MAP:URI="init.mp4"\n'))
    site.routes["/a/2.ts"] = lambda hit: 404 if hit <= RETRIES + 1 else OLD[2]
    task = _task(site)
    _run(task, tmp_path)
    assert _output(task) == init + b"".join(OLD)
    assert site.hits["/a/init.mp4"] == site.hits["/a/0.ts"] == 1


def test_resumed_encrypted_hls_decrypts_with_the_right_iv(site, tmp_path):
    key = bytes(range(16))
    encrypted = [
        AES.new(key, AES.MODE_CBC, iv=(7 + i).to_bytes(16, "big")).encrypt(pad(data, 16)) for i, data in enumerate(OLD)
    ]
    site.routes["/a/key.bin"] = key
    site.page(site.hls("a", encrypted, '#EXT-X-MEDIA-SEQUENCE:7\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'))
    site.routes["/a/2.ts"] = lambda hit: 404 if hit <= RETRIES + 1 else encrypted[2]
    task = _task(site)
    _run(task, tmp_path)
    assert _output(task) == b"".join(OLD)
    assert site.hits["/a/0.ts"] == 1


@pytest.mark.parametrize("same", [True, False], ids=["same-file", "other-file"])
def test_byte_range_hls_continues_only_the_same_stream(site, tmp_path, same):
    def playlist(name: str, segments: list[bytes]) -> str:
        site.routes[f"/{name}/all.ts"] = b"".join(segments)
        lines = "".join(
            f"#EXTINF:5,\n#EXT-X-BYTERANGE:{len(s)}@{sum(map(len, segments[:i]))}\nall.ts\n" for i, s in enumerate(segments)
        )
        site.routes[f"/{name}/index.m3u8"] = f"#EXTM3U\n#EXT-X-TARGETDURATION:5\n{lines}#EXT-X-ENDLIST\n".encode()
        return f"/{name}/index.m3u8"

    site.page(playlist("a", OLD))
    whole = b"".join(OLD)
    site.routes["/a/all.ts"] = lambda hit: whole if hit <= 2 else 404
    task = _task(site)
    _run(task, tmp_path)
    assert task.status == "failed"

    fresh = OLD if same else NEW
    site.page(playlist("b", fresh))
    _retry(task, tmp_path)
    assert _output(task) == b"".join(fresh)
    first = f"bytes=0-{len(OLD[0]) - 1}"
    assert (("/b/all.ts", first) in site.log) is not same


@pytest.fixture
def joining_merger(monkeypatch):
    """Stands in for ffmpeg: the "merged" file is the video followed by the audio."""
    def run(self, info):
        files = info["__files_to_merge"]
        Path(info["filepath"]).write_bytes(b"".join(Path(f).read_bytes() for f in files))
        return files, info

    monkeypatch.setattr(FFmpegMergerPP, "available", True)
    monkeypatch.setattr(FFmpegMergerPP, "run", run)


@pytest.mark.parametrize("same", [True, False], ids=["same-stream", "other-stream"])
def test_finished_video_is_not_merged_with_another_streams_audio(site, tmp_path, joining_merger, same):
    def master(name: str, video: list[bytes], audio: list[bytes]) -> str:
        site.hls(f"{name}/v", video)
        site.hls(f"{name}/s", audio)
        site.routes[f"/{name}/master.m3u8"] = (
            b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="en",URI="s/index.m3u8"\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2",AUDIO="audio"\n'
            b"v/index.m3u8\n"
        )
        return f"/{name}/master.m3u8"

    site.page(master("a", OLD[:2], OLD[2:]))
    site.routes["/a/s/0.ts"] = 404
    task = _task(site)
    _run(task, tmp_path)
    assert task.status == "failed"
    assert [f.name for f in _staged(tmp_path, "Clip.f*.mp4") if ".faudio" not in f.name]

    fresh = OLD if same else NEW
    site.page(master("b", fresh[:2], fresh[2:]))
    _retry(task, tmp_path)
    assert _output(task) == b"".join(fresh)
    assert site.hits["/b/v/0.ts"] == (0 if same else 1)
    assert not _staged(tmp_path)


@pytest.mark.parametrize("same", [True, False], ids=["same-file", "other-file"])
def test_finished_direct_stream_is_checked_before_reuse(site, tmp_path, same):
    old, new = _media("old-file"), _media("new-file")
    fresh = old if same else new
    site.routes["/v.mp4"] = fresh
    output = tmp_path / "Clip.f137.mp4"
    output.write_bytes(old)
    task = _task(site)
    opts = ydl_options.task_ydl_options(task, load_settings(), str(tmp_path), {}, lambda d: None, lambda d: None)
    with YoutubeDL(cast(Any, opts)) as ydl:
        success, _ = cast(Any, HttpFD(ydl, cast(Any, opts))).download(
            str(output), {"url": site.base + "/v.mp4", "ext": "mp4", "format_id": "137"},
        )
    assert success
    assert output.read_bytes() == fresh
    assert len(site.log) == (1 if same else 2)


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("bad", [0, 2], ids=["first", "middle"])
@pytest.mark.parametrize(
    "reply", [ERROR_PAGE, b"link expired", "<html>Срок истёк</html>".encode("cp1251")], ids=["html", "text", "legacy-html"],
)
def test_text_reply_to_a_segment_fails_the_download(site, tmp_path, threads, bad, reply):
    save_settings({"concurrent_fragment_downloads": threads})
    site.page(site.hls("a", OLD))
    site.routes[f"/a/{bad}.ts"] = reply
    # A misleading header must not get it accepted.
    site.types[f"/a/{bad}.ts"] = "video/mp2t"
    task = _task(site)
    _run(task, tmp_path)

    assert task.status == "failed"
    assert "text response instead of the video" in (task.error_message or "")
    # A run that saved segments is followed by one more, as for any failed segment.
    assert site.hits[f"/a/{bad}.ts"] == (RETRIES + 1) * (2 if bad else 1)
    assert not list(tmp_path.glob("Clip*"))

    site.routes[f"/a/{bad}.ts"] = OLD[bad]
    _retry(task, tmp_path)
    assert _output(task) == b"".join(OLD)


@pytest.mark.parametrize("threads", [1, 4])
def test_segment_is_retried_after_a_text_reply(site, tmp_path, threads):
    save_settings({"concurrent_fragment_downloads": threads})
    site.page(site.hls("a", OLD))
    site.routes["/a/1.ts"] = lambda hit: ERROR_PAGE if hit == 1 else OLD[1]
    # The retry must not count as a second segment: that moved the resume point past one.
    site.routes["/a/2.ts"] = lambda hit: 404 if hit <= RETRIES + 1 else OLD[2]
    task = _task(site)
    _run(task, tmp_path)
    assert _output(task) == b"".join(OLD)
    assert site.hits["/a/1.ts"] == 3  # the text reply, its retry and the check before resuming


GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + bytes(30)
PNG = b"\x89PNG\r\n\x1a\n" + bytes(60)
TS = (b"\x47" + bytes(187)) * 4


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("once", [True, False], ids=["once", "always"])
def test_image_in_place_of_a_segment(site, tmp_path, monkeypatch, threads, once):
    monkeypatch.setattr(ydl_options, "resolve_fragment_limit", lambda *_: threads)
    site.page(site.hls("old", OLD))
    site.routes["/old/2.ts"] = lambda hit: GIF if hit == 1 or not once else OLD[2]
    task = _task(site)
    _run(task, tmp_path)
    if once:
        assert _output(task) == b"".join(OLD)
        return
    assert task.status == "failed"
    assert "sent a GIF image instead of the video" in (task.error_message or "")
    # The segments before it are kept for a retry.
    site.routes["/old/2.ts"] = OLD[2]
    _retry(task, tmp_path)
    assert _output(task) == b"".join(OLD)
    assert site.hits["/old/0.ts"] == 1


def test_video_segments_behind_an_image_header_download(site, tmp_path):
    segments = [PNG + TS + data for data in OLD]
    site.page(site.hls("old", segments))
    task = _task(site)
    _run(task, tmp_path)
    assert _output(task) == b"".join(segments)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (GIF, "GIF image"),
        (PNG, "PNG image"),
        (b"\xff\xd8\xff\xe0" + bytes(40), "JPEG image"),
        (b"RIFF\x10\x00\x00\x00WEBPVP8 " + bytes(40), "WebP image"),
        (b"\x1f\x8b\x08\x00" + bytes(40), "compressed file"),
        (PNG + TS, None),
        (PNG + b"\x00\x00\x00\x18ftypmp42" + bytes(40), None),
        (TS, None),
        # AVI, which starts like WebP, and an MP3 frame, which starts like JPEG.
        (b"RIFF\x10\x00\x00\x00AVI LIST", None),
        (b"\xff\xfb\x90\x00" + bytes(40), None),
        (b"", None),
    ],
)
def test_foreign_payload(tmp_path, data, expected):
    path = tmp_path / "segment"
    path.write_bytes(data)
    assert foreign_payload(data) == expected
    assert read_foreign_payload(path) == expected


@pytest.mark.parametrize("before_boundary", [0, 1, 200, 376, 377])
def test_media_across_two_reads_of_an_image_file_is_found(tmp_path, before_boundary):
    boundary = _FOREIGN_START_BYTES + _SCAN_CHUNK_BYTES
    path = tmp_path / "segment"
    path.write_bytes(PNG.ljust(boundary - before_boundary, b"\x00") + TS[:377] + bytes(1000))
    assert read_foreign_payload(path) is None


def test_mislabelled_video_segments_download(site, tmp_path):
    site.page(site.hls("a", OLD))
    site.types.update({f"/a/{i}.ts": "text/html" for i in range(4)})
    task = _task(site)
    _run(task, tmp_path)
    assert _output(task) == b"".join(OLD)
    assert site.hits["/a/0.ts"] == 1


def test_subtitle_segments_download(site, tmp_path):
    cues = [
        f"WEBVTT\n\n00:00:0{i}.000 --> 00:00:0{i}.900\nLine {i}\n\n".encode() for i in range(3)
    ]
    link = site.hls("subs", cues)
    opts = build_ydl_options(_task(site), str(tmp_path), lambda d: None, lambda d: None)
    output = tmp_path / "Clip.vtt"
    with YoutubeDL(cast(Any, opts)) as ydl:
        cast(Any, HlsFD(ydl, cast(Any, opts))).download(str(output), {
            "id": "subs", "title": "Clip", "url": site.base + link, "ext": "vtt", "protocol": "m3u8_native",
        })
    text = output.read_text(encoding="utf-8")
    assert [f"Line {i}" in text for i in range(3)] == [True] * 3
    assert all(site.hits[f"/subs/{i}.ts"] == 1 for i in range(3))


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"", ""),
        (b"  <!doctype html><p>caf\xe9 ferm\xe9", "  <!doctype html><p>café fermé"),
        (b"plain caf\xe9 without markup", None),
        (b"<html>\x00", None),
        (b"\x47\x40\x00\x10", None),
    ],
)
def test_text_payload(head, expected):
    assert text_payload(head) == expected
