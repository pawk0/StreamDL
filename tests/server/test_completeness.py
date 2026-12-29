"""A download only completes with the whole video: server/patches/completeness.py, server/patches/ffmpeg_guard.py."""

import re
import subprocess
import threading
from collections import Counter
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, override

import pytest
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegFixupM3u8PP

from server import engine, ydl_options
from server.engine import execute_download
from server.patches import ffmpeg_guard
from server.patches.completeness import (
    CUT_SHORT_MP4_MESSAGE,
    UNFINISHED_MP4_MESSAGE,
    lacks_mp4_index,
    looks_cut_short,
    mp4_media_cut_short,
    playlist_state,
)
from server.task import DownloadTask
from tests.media import needs_ffmpeg

PACKET = 188
RETRIES = 2


def _ts(seed: int, packets: int = 200) -> bytes:
    """MPEG-TS shaped data: sync bytes in the right places, nothing ffmpeg could play."""
    return b"".join(b"\x47" + bytes([seed, i % 251]) * 93 + b"\x00" for i in range(packets))


def _box(kind: bytes, body: bytes) -> bytes:
    return (len(body) + 8).to_bytes(4, "big") + kind + body


SEGMENTS = [_ts(i + 1) for i in range(4)]
INIT = _box(b"ftyp", b"iso5" + bytes(4)) + _box(b"moov", bytes(200))
STYP = _box(b"styp", b"msdh" + bytes(4))
FRAGMENTS = [STYP + _box(b"moof", bytes([i]) * 100) + _box(b"mdat", bytes([i]) * 4000) for i in range(1, 5)]
AFTER_MOOF = len(STYP) + 108
FTYP = _box(b"ftyp", b"isom" + bytes(4))
MP4 = FTYP + _box(b"moov", bytes(500)) + _box(b"mdat", bytes(range(256)) * 400)
MEDIA = FTYP + _box(b"mdat", bytes(50))
OPEN_MOOV = bytes(4) + b"moov"
# What ffmpeg leaves when it is stopped while writing: the size of the media is still 0.
UNFINISHED_MP4 = FTYP + _box(b"free", b"") + bytes(4) + b"mdat" + bytes(range(256)) * 400

Body = bytes | int


class Site:
    """A local site; a route is a body, an error status, or a function of the hit number."""

    def __init__(self) -> None:
        self.base = ""
        self.routes: dict[str, Body | Callable[[int], Body]] = {}
        # Paths answered without a Content-Length, cut off after this many bytes on each hit.
        self.unsized: dict[str, Callable[[int], int | None]] = {}
        self.no_ranges: set[str] = set()
        # Paths that answer a range request with the whole body, but as 206 with a
        # Content-Range for the "requested" part or for the "whole" file.
        self.mislabelled: dict[str, str] = {}
        # Offset up to which the paths in no_ranges and mislabelled still serve ranges properly.
        self.ranges_until: dict[str, int] = {}
        # Paths whose replies to a range request hold at most this many bytes.
        self.window: dict[str, int] = {}
        self.chunked: set[str] = set()
        self.hits: Counter[str] = Counter()

    def playlist(self, *, end: bool = True, header: str = "", entries: list[str] | None = None) -> str:
        entries = entries or [f"#EXTINF:1,\n{i}.ts\n" for i in range(len(SEGMENTS))]
        return (
            "#EXTM3U\n#EXT-X-VERSION:4\n#EXT-X-TARGETDURATION:1\n" + header + "".join(entries)
            + ("#EXT-X-ENDLIST\n" if end else "")
        )

    def hls(self, segments: list[bytes] = SEGMENTS, **kwargs: Any) -> str:
        for index, body in enumerate(segments):
            self.routes[f"/{index}.ts"] = body
        self.routes["/index.m3u8"] = self.playlist(**kwargs).encode()
        return self.base + "/index.m3u8"


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(ydl_options, "DOWNLOAD_RETRIES", RETRIES)
    monkeypatch.setattr(ydl_options, "retry_backoff", lambda n: 0)
    # The engine's own reference, for metadata retries.
    monkeypatch.setattr(engine, "retry_backoff", lambda n: 0)
    state = Site()
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            with lock:
                state.hits[path] += 1
                hit = state.hits[path]
            route = state.routes.get(path, 404)
            body = route(hit) if callable(route) else route
            if isinstance(body, int):
                self.send_error(body)
                return
            total = len(body)
            asked = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            honoured = asked and int(asked[1]) < state.ranges_until.get(path, 0)
            if asked and path in state.mislabelled and not honoured:
                part = f"{int(asked[1])}-{int(asked[2])}" if state.mislabelled[path] == "requested" else f"0-{total - 1}"
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {part}/{total}")
            elif asked and (honoured or path not in state.no_ranges):
                start, end = int(asked[1]), min(int(asked[2] or total - 1), total - 1)
                if start >= total:
                    self.send_error(416)
                    return
                end = min(end, start + state.window.get(path, total) - 1)
                body = body[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else "video/mp4")
            self.close_connection = True
            if path in state.unsized:
                body = body[:state.unsized[path](hit)]
            elif path in state.chunked:
                self.send_header("Transfer-Encoding", "chunked")
                body = b"%x\r\n%b\r\n0\r\n\r\n" % (len(body), body)
            else:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format, *args):
            pass

    class Server(ThreadingHTTPServer):
        @override
        def handle_error(self, request, client_address):
            """Clients drop connections early on purpose."""

    with Server(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        state.base = f"http://127.0.0.1:{server.server_port}"
        try:
            yield state
        finally:
            server.shutdown()
            worker.join(timeout=2)


@pytest.fixture
def no_fixup(monkeypatch):
    """Leave the test segments, which are not real video, as they were downloaded."""
    monkeypatch.setattr(FFmpegFixupM3u8PP, "run", lambda self, info: ([], info))


def _download(url: str, directory: Path, size_hint: int | None = None) -> DownloadTask:
    task = DownloadTask("whole", url, title="Clip")
    task.size_hint = size_hint
    execute_download(task, str(directory), resolver=lambda *_: None)
    return task


def _output(task: DownloadTask) -> bytes:
    assert task.status == "completed", task.error_message
    assert task.filepath is not None
    return Path(task.filepath).read_bytes()


def _failure(task: DownloadTask, directory: Path) -> str:
    assert task.status == "failed"
    assert not list(directory.glob("*.mp4"))
    return task.error_message or ""


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(MP4, False, id="mp4"),
        pytest.param(MP4[:-1], True, id="mp4-cut-in-box"),
        pytest.param(MP4 + b"\x00\x00", True, id="mp4-cut-in-header"),
        pytest.param(MP4[:16] + bytes(4) + b"mdat" + bytes(50), None, id="mp4-open-ended-box"),
        pytest.param(INIT + b"\x00\x00\x00\x01mdat" + (24).to_bytes(8, "big") + bytes(8), False, id="mp4-large-box"),
        pytest.param(MP4[:16] + _box(b"mdat", bytes(50)), True, id="mp4-media-without-header"),
        pytest.param(INIT + b"\x00\x00\x00\x01mdat" + bytes(7), True, id="mp4-cut-in-large-size"),
        pytest.param(INIT, None, id="mp4-header-only"),
        pytest.param(FRAGMENTS[0], False, id="fragment"),
        pytest.param(FRAGMENTS[0] + FRAGMENTS[1][len(STYP):], False, id="fragment-of-two-parts"),
        pytest.param(FRAGMENTS[0][:AFTER_MOOF], True, id="fragment-cut-after-moof"),
        pytest.param(FRAGMENTS[0] + FRAGMENTS[1][len(STYP):AFTER_MOOF], True, id="fragment-cut-after-second-moof"),
        pytest.param(STYP, True, id="fragment-cut-after-styp"),
        pytest.param(SEGMENTS[0], False, id="ts"),
        pytest.param(SEGMENTS[0][:-5], True, id="ts-cut-in-packet"),
        pytest.param(b"GIF89a" + bytes(300), None, id="ts-first-byte-only"),
        pytest.param(b"\x1a\x45\xdf\xa3" + bytes(300), None, id="unknown"),
    ],
)
def test_looks_cut_short(tmp_path, data, expected):
    path = tmp_path / "media"
    path.write_bytes(data)
    assert looks_cut_short(path) is expected


# --- Byte-range segments ---------------------------------------------------------------------


@pytest.mark.usefixtures("no_fixup")
@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("appended", [0, 2], ids=["from-start", "midway"])
@pytest.mark.parametrize("ranges", ["served", "ignored", "requested", "whole"])
def test_byte_range_segments(site, tmp_path, monkeypatch, ranges, threads, appended):
    monkeypatch.setattr(ydl_options, "resolve_fragment_limit", lambda *_: threads)
    size = len(SEGMENTS[0])
    site.routes["/all.ts"] = b"".join(SEGMENTS)
    site.routes["/index.m3u8"] = site.playlist(
        entries=[f"#EXTINF:1,\n#EXT-X-BYTERANGE:{size}@{i * size}\nall.ts\n" for i in range(4)],
    ).encode()
    # The server stops serving ranges once this many segments were downloaded.
    site.ranges_until["/all.ts"] = appended * size
    if ranges == "ignored":
        site.no_ranges.add("/all.ts")
    elif ranges != "served":
        site.mislabelled["/all.ts"] = ranges

    task = _download(site.base + "/index.m3u8", tmp_path)

    if ranges == "served":
        assert _output(task) == b"".join(SEGMENTS)
        return
    assert "ignores requests for a part" in _failure(task, tmp_path)
    assert site.hits["/all.ts"] <= appended + threads
    # Nothing of the wrong data is left for a retry to continue.
    assert not list(tmp_path.rglob("*-Frag*.part"))
    site.no_ranges.clear()
    site.mislabelled.clear()
    task.reset_for_retry()
    task.status = "queued"
    execute_download(task, str(tmp_path), resolver=lambda *_: None)
    assert _output(task) == b"".join(SEGMENTS)


# --- Replies without a length ----------------------------------------------------------------


@pytest.mark.usefixtures("no_fixup")
@pytest.mark.parametrize("ranges", [True, False], ids=["ranges", "no-ranges"])
@pytest.mark.parametrize("cut_at", [PACKET * 20 + 7, PACKET * 20], ids=["in-packet", "between-packets"])
def test_segment_without_length_is_retried_when_cut_short(site, tmp_path, ranges, cut_at):
    url = site.hls()
    site.unsized["/2.ts"] = lambda hit: cut_at if hit == 1 else None
    if not ranges:
        site.no_ranges.add("/2.ts")

    task = _download(url, tmp_path)

    if cut_at % PACKET:
        assert _output(task) == b"".join(SEGMENTS)
    else:
        # A cut on a packet boundary leaves nothing to notice it by.
        assert _output(task) == SEGMENTS[0] + SEGMENTS[1] + SEGMENTS[2][:cut_at] + SEGMENTS[3]


@pytest.mark.usefixtures("no_fixup")
@pytest.mark.parametrize("ranges", [True, False], ids=["ranges", "no-ranges"])
@pytest.mark.parametrize("cuts", [1, 99], ids=["once", "always"])
@pytest.mark.parametrize("cut_at", [AFTER_MOOF, len(STYP)], ids=["after-moof", "after-styp"])
def test_mp4_segment_cut_between_boxes_is_not_accepted(site, tmp_path, ranges, cuts, cut_at):
    url = site.hls(FRAGMENTS, header='#EXT-X-MAP:URI="init.mp4"\n')
    site.routes["/init.mp4"] = INIT
    # The initialization segment ends without media, as it should, and is accepted.
    site.unsized["/init.mp4"] = lambda hit: None
    site.unsized["/1.ts"] = lambda hit: cut_at if hit <= cuts else None
    if not ranges:
        site.no_ranges |= {"/init.mp4", "/1.ts"}

    task = _download(url, tmp_path)

    if cuts == 1:
        assert _output(task) == INIT + b"".join(FRAGMENTS)
    else:
        assert "closed early" in _failure(task, tmp_path)


@pytest.mark.usefixtures("no_fixup")
def test_encrypted_segment_without_length_is_checked_with_the_server(site, tmp_path):
    key = bytes(range(16))
    encrypted = [
        AES.new(key, AES.MODE_CBC, iv=i.to_bytes(16, "big")).encrypt(pad(body, 16)) for i, body in enumerate(SEGMENTS)
    ]
    url = site.hls(encrypted, header='#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n')
    site.routes["/key.bin"] = key
    # Whole cipher blocks, so decryption alone would not notice.
    site.unsized["/1.ts"] = lambda hit: 16_384 if hit == 1 else None

    assert _output(_download(url, tmp_path)) == b"".join(SEGMENTS)


@pytest.mark.parametrize("attempts", [2, 5])
def test_file_without_length_continues_until_the_server_has_no_more(site, tmp_path, attempts):
    # More drops than one run retries: the engine's next run continues the same file.
    site.routes["/clip.mp4"] = MP4
    site.unsized["/clip.mp4"] = lambda hit: len(MP4) // attempts + 1
    assert _output(_download(site.base + "/clip.mp4", tmp_path)) == MP4


@pytest.mark.parametrize(
    ("body", "cut_at", "size_hint", "error"),
    [
        pytest.param(MP4, len(MP4) // 2, None, "closed early", id="cut-in-box"),
        pytest.param(b"\x1a\x45\xdf\xa3" + bytes(9000), 5000, 9004, "of 9004 bytes", id="shorter-than-hint"),
        pytest.param(MP4, None, len(MP4), None, id="whole"),
        pytest.param(b"\x1a\x45\xdf\xa3" + bytes(9000), None, None, None, id="nothing-to-check-by"),
    ],
)
def test_file_without_length_or_ranges(site, tmp_path, body, cut_at, size_hint, error):
    site.routes["/clip.mp4"] = body
    site.no_ranges.add("/clip.mp4")
    site.unsized["/clip.mp4"] = lambda hit: cut_at
    task = _download(site.base + "/clip.mp4", tmp_path, size_hint)
    if error is None:
        assert _output(task) == body
        return
    assert error in _failure(task, tmp_path)
    # An identical second attempt ends it: each one downloads the file from the start.
    assert site.hits["/clip.mp4"] <= 6


def test_chunked_file_needs_no_extra_request(site, tmp_path):
    site.routes["/clip.mp4"] = MP4
    site.chunked.add("/clip.mp4")
    assert _output(_download(site.base + "/clip.mp4", tmp_path)) == MP4
    # The extraction and the download.
    assert site.hits["/clip.mp4"] == 2


def test_resumed_file_served_in_windows_is_completed(site, tmp_path):
    site.routes["/clip.mp4"] = MP4
    # The first reply drops; the server then sends at most this much per range request.
    site.unsized["/clip.mp4"] = lambda hit: 30_000
    site.window["/clip.mp4"] = 40_000
    assert _output(_download(site.base + "/clip.mp4", tmp_path)) == MP4


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(UNFINISHED_MP4, True, id="media-size-not-filled-in"),
        pytest.param(MEDIA, True, id="media-only"),
        pytest.param(MEDIA[:-10], True, id="media-cut-off"),
        pytest.param(FTYP + b"\x00\x00\x00\x01mdat" + (66).to_bytes(8, "big") + bytes(50), True, id="large-box"),
        pytest.param(MEDIA + _box(b"moov", bytes(50))[:-1], True, id="index-cut-off"),
        pytest.param(MEDIA + b"\x00\x00\x00\x01moov" + bytes(3), True, id="large-index-cut-in-its-size"),
        pytest.param(MEDIA + OPEN_MOOV + _box(b"mvhd", bytes(50)) + bytes(4) + b"trak" + bytes(50), True, id="index-size-not-filled-in"),
        pytest.param(MEDIA + OPEN_MOOV + _box(b"mvhd", bytes(50))[:-1], True, id="open-ended-index-cut-in-box"),
        pytest.param(MEDIA + OPEN_MOOV + _box(b"mvhd", bytes(50)) + _box(b"trak", bytes(50)), False, id="open-ended-index"),
        pytest.param(MP4, False, id="index-first"),
        pytest.param(MEDIA + _box(b"moov", bytes(50)), False, id="index-last"),
        pytest.param(FTYP + _box(b"moov", bytes(50)) + bytes(4) + b"mdat" + bytes(50), False, id="index-then-open-ended"),
        pytest.param(INIT + b"".join(FRAGMENTS), False, id="fragmented"),
        pytest.param(FRAGMENTS[0], False, id="segment"),
        pytest.param(_box(b"ftyp", b"avif" + bytes(4)) + _box(b"meta", bytes(50)) + _box(b"mdat", bytes(50)), False, id="image"),
        pytest.param(FTYP, False, id="no-media"),
        pytest.param(FTYP + bytes(300), False, id="unknown-boxes"),
        pytest.param(SEGMENTS[0], False, id="ts"),
        pytest.param(b"", False, id="empty"),
    ],
)
def test_lacks_mp4_index(tmp_path, data, expected):
    path = tmp_path / "clip.mp4"
    path.write_bytes(data)
    assert lacks_mp4_index(path) is expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(MP4[:-1], True, id="last-byte-missing"),
        pytest.param(MP4[:700], True, id="most-missing"),
        pytest.param(INIT + b"".join(FRAGMENTS)[:-10], True, id="last-fragment-cut"),
        pytest.param(INIT + b"\x00\x00\x00\x01mdat" + (99).to_bytes(8, "big") + bytes(50), True, id="large-box"),
        pytest.param(INIT + b"\x00\x00\x00\x01mdat", True, id="large-box-cut-before-its-size"),
        pytest.param(INIT + b"\x00\x00\x00\x01mdat" + bytes(7), True, id="large-box-cut-in-its-size"),
        pytest.param(MP4, False, id="whole"),
        pytest.param(INIT + b"".join(FRAGMENTS), False, id="fragmented"),
        pytest.param(MEDIA + _box(b"moov", bytes(50)), False, id="index-last"),
        pytest.param(INIT + bytes(4) + b"mdat" + bytes(50), False, id="media-to-the-end-of-the-file"),
        pytest.param(MP4 + b"\x00\x00\x00", False, id="few-stray-bytes"),
        pytest.param(MP4 + b"stray bytes", False, id="stray-bytes-like-a-box"),
        pytest.param(FRAGMENTS[0][:-10], False, id="segment"),
        pytest.param(SEGMENTS[0][:-5], False, id="ts"),
        pytest.param(b"", False, id="empty"),
    ],
)
def test_mp4_media_cut_short(tmp_path, data, expected):
    path = tmp_path / "clip.mp4"
    path.write_bytes(data)
    assert mp4_media_cut_short(path) is expected


@pytest.mark.parametrize("quality", ["best", "audio"])
@pytest.mark.parametrize(
    ("body", "sized", "error"),
    [
        pytest.param(UNFINISHED_MP4, True, UNFINISHED_MP4_MESSAGE, id="no-index"),
        pytest.param(UNFINISHED_MP4, False, UNFINISHED_MP4_MESSAGE, id="no-index-no-length"),
        pytest.param(MP4[: len(MP4) // 3], True, CUT_SHORT_MP4_MESSAGE, id="media-cut-short"),
        pytest.param(MP4[: len(MP4) // 3], False, CUT_SHORT_MP4_MESSAGE, id="media-cut-short-no-length"),
    ],
)
def test_file_the_site_has_not_finished_fails_until_it_has(site, tmp_path, monkeypatch, quality, body, sized, error):
    monkeypatch.setattr(FFmpegExtractAudioPP, "run", lambda self, info: ([], info))
    site.routes["/clip.mp4"] = body
    if not sized:
        site.unsized["/clip.mp4"] = lambda hit: None
    task = DownloadTask("whole", site.base + "/clip.mp4", title="Clip", quality=quality)
    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert error in _failure(task, tmp_path)
    # Nothing is left for a retry to continue, and the whole file is not fetched over and over.
    assert not [p for p in tmp_path.rglob("Clip*") if p.is_file()]
    assert site.hits["/clip.mp4"] <= 3

    site.routes["/clip.mp4"] = MP4
    task.status = "queued"
    execute_download(task, str(tmp_path), resolver=lambda *_: None)
    assert _output(task) == MP4


# --- Downloads through ffmpeg ----------------------------------------------------------------


@pytest.fixture(scope="module")
def video_segments(tmp_path_factory) -> list[bytes]:
    """Four one-second segments of real video."""
    folder = tmp_path_factory.mktemp("video")
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=64x64:r=10", "-t", "4",
         "-c:v", "mpeg2video", "-g", "10", "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
         "-hls_segment_filename", "%d.ts", "index.m3u8"],
        cwd=folder, check=True, stdin=subprocess.DEVNULL,
    )
    return [(folder / f"{i}.ts").read_bytes() for i in range(4)]


def _frames(path: str | None) -> int:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-count_packets", "-show_entries", "stream=nb_read_packets",
         "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True,
    )
    return int(result.stdout.strip().strip(","))


# ffmpeg handles the encryption this tag names; no segment here uses it.
SAMPLE_AES = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"\n#EXT-X-KEY:METHOD=NONE\n'


@needs_ffmpeg
@pytest.mark.parametrize("bad", [None, 404, "cut"], ids=["all-served", "missing", "cut-short"])
def test_ffmpeg_download_fails_when_segments_are_lost(site, tmp_path, video_segments, bad):
    url = site.hls(video_segments, header=SAMPLE_AES)
    if bad == 404:
        site.routes["/1.ts"] = 404
    elif bad == "cut":
        whole = video_segments[1]

        class Cut(bytes):
            """States its full length but holds only half of it."""

            @override
            def __len__(self) -> int:
                return len(whole)

        site.no_ranges.add("/1.ts")
        site.routes["/1.ts"] = Cut(whole[:len(whole) // 2])
    task = _download(url, tmp_path)
    if bad is None:
        assert task.status == "completed", task.error_message
        assert _frames(task.filepath) == 40
    else:
        assert "ffmpeg could not download 1 part(s)" in _failure(task, tmp_path)


@pytest.fixture
def playlist_wait(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(ffmpeg_guard, "_wait", lambda downloader, seconds: waits.append(seconds))
    return waits


@pytest.mark.usefixtures("no_fixup")
@pytest.mark.parametrize(("header", "waits"), [("", [2.0]), ("#EXT-X-PLAYLIST-TYPE:VOD\n", [])])
def test_playlist_that_only_lacks_its_end_marker_downloads_whole(site, tmp_path, playlist_wait, header, waits):
    url = site.hls(end=False, header=header)
    assert _output(_download(url, tmp_path)) == b"".join(SEGMENTS)
    assert playlist_wait == waits


@needs_ffmpeg
@pytest.mark.usefixtures("playlist_wait")
@pytest.mark.parametrize(
    ("header", "bad", "frames"),
    [
        pytest.param("", None, 30, id="live-edge"),
        pytest.param("#EXT-X-PLAYLIST-TYPE:EVENT\n", None, 50, id="event-from-start"),
        pytest.param("", 2, 20, id="gap-is-kept"),
    ],
)
def test_live_recording(site, tmp_path, video_segments, caplog, header, bad, frames):
    segments = [*video_segments, video_segments[0]]
    url = site.hls(segments, end=False, header=header)
    if bad is not None:
        site.routes[f"/{bad}.ts"] = 404
    entries = [f"#EXTINF:1,\n{i}.ts\n" for i in range(5)]

    def playlist(hit: int) -> bytes:
        # yt-dlp reads it three times, the live check then sees it grow, and ffmpeg sees it end.
        count = 4 if hit <= 4 else 5
        return site.playlist(end=hit > 6, header=header, entries=entries[:count]).encode()

    site.routes["/index.m3u8"] = playlist
    task = _download(url, tmp_path)
    assert task.status == "completed", task.error_message
    assert _frames(task.filepath) == frames
    assert ("recording has gaps" in caplog.text) is (bad is not None)


# --- Playlists -------------------------------------------------------------------------------


def _first_segments(playlist: bytes, count: int) -> bytes:
    """A playlist cut off right after its first `count` segments."""
    return playlist[:playlist.index(b"%d.ts\n" % (count - 1)) + 5]


@pytest.mark.usefixtures("no_fixup")
@pytest.mark.parametrize(
    ("cuts", "error"),
    [
        pytest.param([3], None, id="once"),
        pytest.param([1, 2], None, id="differently-each-time"),
        # The extraction saw all four seconds.
        pytest.param([3] * 50, "it lists 3 of the video's 4 seconds", id="always-the-same"),
        pytest.param([1, 2] * 25, "The server sent an incomplete playlist", id="never-whole"),
    ],
)
def test_playlist_cut_off_at_download_time(site, tmp_path, cuts, error):
    url = site.hls()
    whole = site.routes["/index.m3u8"]
    # yt-dlp reads it three times before the download does; a run repeats that.
    pending = iter(cuts)

    def playlist(hit: int) -> bytes:
        count = next(pending, None) if hit > 3 else None
        return whole if count is None else _first_segments(whole, count)

    site.routes["/index.m3u8"] = playlist
    task = _download(url, tmp_path)
    if error is None:
        assert _output(task) == b"".join(SEGMENTS)
    else:
        assert error in _failure(task, tmp_path)
        assert not any(site.hits[f"/{i}.ts"] for i in range(4))


@pytest.mark.usefixtures("no_fixup")
def test_whole_playlist_is_requested_once_for_the_download(site, tmp_path):
    assert _output(_download(site.hls(), tmp_path)) == b"".join(SEGMENTS)
    assert site.hits["/index.m3u8"] == 4


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("#EXTM3U\na.ts?sig=1\n", "#EXTM3U\na.ts?sig=2\n", True),
        ("#EXTM3U\na.ts\n", "#EXTM3U\na.ts\nb.ts\n", False),
        ("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:4\na.ts\n", "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\nb.ts\n", False),
    ],
)
def test_playlist_state(one, other, same):
    assert (playlist_state(one) == playlist_state(other)) is same


# --- Names after a failed extraction ---------------------------------------------------------


@pytest.mark.manual_dispatch
@pytest.mark.parametrize("failures", [1, 2], ids=["second-attempt", "retried-task"])
def test_untitled_task_never_takes_another_files_name(site, manager, isolated_env, failures):
    """The name is only known, and claimed, once an extraction succeeds."""
    earlier = isolated_env["download_dir"] / "clip.mp4"
    earlier.write_bytes(b"another video")
    site.routes["/clip.mp4"] = lambda hit: 404 if hit <= failures else MP4

    task = manager.add_task(site.base + "/clip.mp4")
    manager._execute_download(task)
    if failures == 2:
        assert task.status == "failed"
        assert manager.retry_task(task.id)
        manager._execute_download(task)

    assert _output(task) == MP4
    assert Path(task.filepath or "") != earlier
    assert earlier.read_bytes() == b"another video"


@pytest.mark.manual_dispatch
def test_untitled_tasks_with_one_name_do_not_share_a_file(site, manager):
    bodies = {"/a/clip.mp4": MP4, "/b/clip.mp4": MP4[::-1]}
    for path, body in bodies.items():
        site.routes[path] = lambda hit, body=body: 503 if hit == 1 else body
    tasks = [manager.add_task(site.base + path) for path in bodies]
    workers = [threading.Thread(target=manager._execute_download, args=(task,)) for task in tasks]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)
    assert [_output(task) for task in tasks] == list(bodies.values())
