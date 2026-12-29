import errno
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar, cast, override

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.common import RequestHandler
from yt_dlp.networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    IncompleteRead,
    SSLError,
)
from yt_dlp.utils import ContentTooShortError, DownloadError

from server import engine, ydl_options
from server.config import save_settings
from server.engine import execute_download
from server.errors import is_resumable_transfer_error
from server.file_type import read_text_payload
from server.patches.fragments import _saved_part_size
from server.task import DownloadTask
from server.utils import staging_dir
from server.ydl_options import DOWNLOAD_RETRIES, build_ydl_options, retry_backoff
from tests.ydl_fakes import ReplaysExtraction

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB
CUT_AT = 245760


@pytest.fixture
def truncating_server():
    """Serve a media file whose first full-length response is cut short, like a flaky CDN."""
    ranges: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            range_header = self.headers.get("Range")
            ranges.append(range_header)
            match = re.fullmatch(r"bytes=(\d+)-", range_header or "")
            start = int(match.group(1)) if match else 0
            if start:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(PAYLOAD) - start))
            self.end_headers()
            # Responses from offset zero close the connection after CUT_AT bytes.
            self.wfile.write(PAYLOAD[start:] if start else PAYLOAD[:CUT_AT])

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}", ranges
        finally:
            srv.shutdown()
            worker.join(timeout=2)


def test_build_ydl_options_enables_retries(tmp_path):
    opts = build_ydl_options(DownloadTask("retry-opts", "https://example.com/v.mp4"), str(tmp_path), lambda d: None, lambda d: None)
    assert opts["retries"] == DOWNLOAD_RETRIES
    assert opts["fragment_retries"] == DOWNLOAD_RETRIES
    assert opts["continuedl"] is True
    assert opts["skip_unavailable_fragments"] is False
    assert opts["retry_sleep_functions"]["http"] is retry_backoff
    assert opts["retry_sleep_functions"]["fragment"] is retry_backoff


@pytest.mark.parametrize(("attempt", "expected"), [(0, 1.0), (1, 2.0), (3, 8.0), (4, 16.0), (5, 30.0), (20, 30.0)])
def test_retry_backoff(attempt, expected):
    assert retry_backoff(attempt) == expected


def test_finished_file_held_by_another_program_is_renamed(tmp_path, monkeypatch):
    """A virus scanner can hold a finished file for a while, which Windows reports as EACCES."""
    waited: list[float] = []
    rename = os.replace

    def held_for_two_seconds(src, dst):
        if sum(waited) < 2:
            raise PermissionError(errno.EACCES, "file in use")
        rename(src, dst)

    opts = build_ydl_options(
        DownloadTask("held-file", "https://example.com/v.mp4"), str(tmp_path), lambda d: None, lambda d: None,
    )
    part, final = tmp_path / "clip.mp4.part", tmp_path / "clip.mp4"
    part.write_bytes(PAYLOAD)
    monkeypatch.setattr(os, "replace", held_for_two_seconds)
    monkeypatch.setattr(time, "sleep", waited.append)

    with YoutubeDL(cast(Any, opts)) as ydl:
        cast(Any, HttpFD(ydl, cast(Any, opts))).try_rename(str(part), str(final))

    assert final.read_bytes() == PAYLOAD
    assert not part.exists()


def test_truncated_response_resumes(truncating_server, tmp_path, monkeypatch):
    base, ranges = truncating_server
    monkeypatch.setattr(ydl_options, "retry_backoff", lambda n: 0)
    task = DownloadTask("retry-task", base + "/video.mp4", title="Retry Video")

    execute_download(task, str(tmp_path))

    assert task.status == "completed", task.error_message
    assert task.progress == 100.0
    assert task.filepath is not None
    with Path(task.filepath).open("rb") as f:
        assert f.read() == PAYLOAD
    # The resume offset is however many bytes reached the client before the cut,
    # which varies by OS socket buffering, so only require a mid-file resume.
    offsets = [int(m.group(1)) for r in ranges if r and (m := re.fullmatch(r"bytes=(\d+)-", r))]
    assert any(0 < offset <= CUT_AT for offset in offsets), ranges


CHUNK = 65536


@pytest.fixture
def chunking_server():
    """Serve a media file that drops every connection after CHUNK bytes; ranges from `stall_at` get 503."""
    state: dict[str, int | None] = {"stall_at": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not self.path.endswith(".mp4"):
                self.send_error(404)
                return
            match = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
            start = int(match.group(1)) if match else 0
            stall_at = state["stall_at"]
            if stall_at is not None and start >= stall_at:
                self.send_error(503)
                return
            if start:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(PAYLOAD) - start))
            self.end_headers()
            end = start + CHUNK if stall_at is None else min(start + CHUNK, stall_at)
            self.wfile.write(PAYLOAD[start:end])
            self.wfile.flush()
            self.close_connection = True

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}", state
        finally:
            srv.shutdown()
            worker.join(timeout=2)


DOWNLOAD_RETRIES_IN_FIXTURE = 2


@pytest.fixture
def ydl_runs(monkeypatch):
    """Use a tiny per-run retry budget and count how many yt-dlp runs the engine starts."""
    monkeypatch.setattr(ydl_options, "DOWNLOAD_RETRIES", DOWNLOAD_RETRIES_IN_FIXTURE)
    monkeypatch.setattr(ydl_options, "retry_backoff", lambda n: 0)
    runs = []
    real_ydl = ydl_options.yt_dlp.YoutubeDL

    class CountingYDL(real_ydl):
        def __init__(self, *args, **kwargs):
            runs.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ydl_options.yt_dlp, "YoutubeDL", CountingYDL)
    return runs


def test_resumes_past_retry_budget_while_progressing(chunking_server, ydl_runs, tmp_path):
    base, _ = chunking_server
    task = DownloadTask("flaky-task", base + "/video.mp4", title="Flaky Video")

    execute_download(task, str(tmp_path))

    assert task.status == "completed", task.error_message
    assert task.progress == 100.0
    assert task.filepath is not None
    with Path(task.filepath).open("rb") as f:
        assert f.read() == PAYLOAD
    # 16 dropped connections cannot fit in one run of 3 attempts.
    assert len(ydl_runs) > 1
    assert not list(tmp_path.rglob("*.part"))


def test_gives_up_after_run_without_progress(chunking_server, ydl_runs, tmp_path):
    base, state = chunking_server
    state["stall_at"] = CHUNK * 2
    task = DownloadTask("stalled-task", base + "/video.mp4", title="Stalled Video")

    execute_download(task, str(tmp_path))

    assert task.status == "failed"
    # The final run only saw 503s, i.e. it made no progress, and the task failed instead of looping.
    assert "giving up after" in (task.error_message or "").lower()
    assert "503" in (task.error_message or "")
    # Bytes per connection vary by OS socket buffering, so only bound them by the stall point.
    assert 0 < task.downloaded_bytes <= CHUNK * 2
    assert len(ydl_runs) >= 2
    # The partial file waits in the staging folder, out of sight of finished downloads.
    assert list(Path(staging_dir(str(tmp_path))).glob("*.part"))
    assert not list(tmp_path.glob("*.part"))


def test_error_responses_are_closed_before_a_retry(chunking_server, ydl_runs, tmp_path, monkeypatch):
    """Left open, each keeps its connection until the garbage collector finds it."""
    base, state = chunking_server
    state["stall_at"] = CHUNK
    errors: list[HTTPError] = []
    send = RequestHandler.send

    def remember_errors(self, request):
        try:
            return send(self, request)
        except HTTPError as err:
            errors.append(err)
            raise

    monkeypatch.setattr(RequestHandler, "send", remember_errors)
    task = DownloadTask("refused-task", base + "/video.mp4", title="Refused Video")

    execute_download(task, str(tmp_path))

    assert task.status == "failed"
    assert {err.status for err in errors} == {503}
    assert all(err.response.closed for err in errors)


def test_non_transfer_error_is_not_rerun(chunking_server, ydl_runs, tmp_path):
    base, _ = chunking_server
    task = DownloadTask("missing-task", base + "/missing.bin", title="Missing Video")

    execute_download(task, str(tmp_path))

    assert task.status == "failed"
    assert len(ydl_runs) == 1


SEGMENTS = [bytes([index]) * 188 * 64 for index in range(6)]


# Bytes a `trickle` segment sends per connection.
TRICKLE_BYTES = 1024


@pytest.fixture
def expiring_hls_server():
    """Serve a six-segment HLS stream; segments in `expired` answer 403 for their next `fail_times` requests.

    With `dead_text` set, the first 403 also kills the playlist: it then answers 200 with that
    text, as a CDN does for a stream link that stopped working. Segments in `trickle` send
    TRICKLE_BYTES from the requested offset and drop the connection, so each attempt saves a
    little more of the segment without ever finishing it in one run.
    """
    state: dict = {
        "expired": set(), "fail_times": float("inf"), "hits": {}, "dead_text": None, "dead": False, "trickle": set(),
    }
    manifest = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
        + "".join(f"#EXTINF:1,\n{index}.ts\n" for index in range(len(SEGMENTS)))
        + "#EXT-X-ENDLIST\n"
    ).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.strip("/")
            # "stream" serves the playlist from a URL without an extension, as resolved links do.
            if name in ("index.m3u8", "stream") and state["dead"]:
                body = state["dead_text"].encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if name in ("index.m3u8", "stream"):
                body = manifest
            else:
                index = int(name.removesuffix(".ts"))
                hits = state["hits"][index] = state["hits"].get(index, 0) + 1
                if index in state["expired"] and hits <= state["fail_times"]:
                    state["dead"] = state["dead_text"] is not None
                    self.send_error(403)
                    return
                body = SEGMENTS[index]
                if index in state["trickle"]:
                    self.send_trickle(body)
                    return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_trickle(self, body: bytes) -> None:
            match = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
            start = int(match.group(1)) if match else 0
            if start:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(body) - start))
            self.end_headers()
            self.wfile.write(body[start:start + TRICKLE_BYTES])
            self.wfile.flush()
            self.close_connection = True

        @override
        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}/index.m3u8", state
        finally:
            srv.shutdown()
            worker.join(timeout=2)


def test_expired_hls_fragments_fail_instead_of_completing_truncated(expiring_hls_server, ydl_runs, tmp_path):
    url, state = expiring_hls_server
    state["expired"] = {3, 4, 5}
    task = DownloadTask("expired-hls", url, title="Expired HLS")

    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert task.status == "failed"
    assert "403" in (task.error_message or "")
    # yt-dlp stops at the first expired segment rather than skipping it and moving on.
    assert 4 not in state["hits"]
    # The first run fetched segments 0-2, so the engine resumed once; the second made no progress.
    assert len(ydl_runs) == 2
    assert not (tmp_path / "Expired HLS.mp4").exists()


@pytest.mark.parametrize("fragment_threads", [1, 4])
def test_hls_fragment_failing_one_run_resumes_to_full_file(expiring_hls_server, ydl_runs, tmp_path, fragment_threads):
    url, state = expiring_hls_server
    state["expired"] = {2}
    state["fail_times"] = DOWNLOAD_RETRIES_IN_FIXTURE + 1  # exactly one run's attempts
    save_settings({"concurrent_fragment_downloads": fragment_threads})
    task = DownloadTask("recovered-hls", url, title="Recovered HLS")

    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert task.status == "completed", task.error_message
    assert task.progress == 100.0
    assert (tmp_path / "Recovered HLS.mp4").read_bytes() == b"".join(SEGMENTS)
    assert len(ydl_runs) == 2
    # The resumed run kept the fragments the first run had already written.
    assert state["hits"][0] == 1


@pytest.mark.parametrize("fragment_threads", [1, 4])
def test_hls_fragment_never_finishing_fails_instead_of_resuming(expiring_hls_server, ydl_runs, tmp_path, fragment_threads):
    url, state = expiring_hls_server
    state["trickle"] = {3}
    save_settings({"concurrent_fragment_downloads": fragment_threads})
    task = DownloadTask("trickle-hls", url, title="Trickle HLS")

    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert task.status == "failed"
    # Every run saves more of segment 3, but only the first appended whole segments (0-2).
    # Counting partial segments kept the task resuming, stuck near 100% with parallel fragments.
    assert len(ydl_runs) == 2
    assert state["hits"][3] == 2 * (DOWNLOAD_RETRIES_IN_FIXTURE + 1)
    assert not (tmp_path / "Trickle HLS.mp4").exists()


def test_parallel_fragment_giving_up_keeps_earlier_fragments(expiring_hls_server, ydl_runs, tmp_path):
    url, state = expiring_hls_server
    state["expired"] = {3}
    save_settings({"concurrent_fragment_downloads": 4})
    task = DownloadTask("parallel-expired-hls", url, title="Parallel Expired HLS")

    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    # The worker giving up on segment 3 used to close the file while segments 1-2 were
    # still being appended: the task failed with "write to closed file" after one run,
    # and the failed append was saved as done, so a retry left out a segment.
    assert task.status == "failed"
    assert "403" in (task.error_message or "")
    assert len(ydl_runs) == 2
    assert state["hits"][3] == 2 * (DOWNLOAD_RETRIES_IN_FIXTURE + 1)
    staging = Path(staging_dir(str(tmp_path)))
    assert (staging / "Parallel Expired HLS.mp4.part").read_bytes() == b"".join(SEGMENTS[:3])
    assert '"index": 3' in (staging / "Parallel Expired HLS.mp4.ytdl").read_text()


@pytest.mark.parametrize(
    ("damage", "segment_0_requests"),
    [
        pytest.param(lambda data: data, 1, id="intact"),
        pytest.param(lambda data: data + SEGMENTS[3][:500], 1, id="partial-fragment-written"),
        pytest.param(lambda data: data + SEGMENTS[3], 1, id="fragment-written-resume-point-not-saved"),
        pytest.param(lambda data: data[:-100], 2, id="file-shorter-than-resume-point"),
    ],
)
def test_retry_matches_partial_file_to_resume_point(expiring_hls_server, ydl_runs, tmp_path, damage, segment_0_requests):
    url, state = expiring_hls_server
    state["expired"] = {3}
    task = DownloadTask("damaged-hls", url, title="Damaged HLS")
    execute_download(task, str(tmp_path), resolver=lambda *_: None)
    assert task.status == "failed"
    staging = Path(staging_dir(str(tmp_path)))
    part = staging / "Damaged HLS.mp4.part"
    assert f'"video_dl_part_size": {len(b"".join(SEGMENTS[:3]))}' in (staging / "Damaged HLS.mp4.ytdl").read_text()
    # What a failed write or a process killed mid-append leaves behind.
    part.write_bytes(damage(part.read_bytes()))

    state["expired"] = set()
    task.reset_for_retry()
    task.status = "queued"
    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert task.status == "completed", task.error_message
    assert (tmp_path / "Damaged HLS.mp4").read_bytes() == b"".join(SEGMENTS)
    # Extra bytes are cut off and the retry resumes; a file missing data starts over.
    assert state["hits"][0] == segment_0_requests


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(None, 0, id="missing"),
        pytest.param("{not json", 0, id="unreadable"),
        pytest.param('{"downloader": {"current_fragment": {"index": 0}}}', 0, id="nothing-appended"),
        pytest.param(
            '{"downloader": {"current_fragment": {"index": 0}, "extra_state": {"video_dl_part_size": 9}}}',
            0, id="restarted-with-stale-size",
        ),
        pytest.param(
            '{"downloader": {"current_fragment": {"index": 4}, "extra_state": {"video_dl_part_size": 9}}}',
            9, id="saved-size",
        ),
        pytest.param('{"downloader": {"current_fragment": {"index": 4}}}', None, id="written-before-patch"),
        pytest.param(
            '{"downloader": {"current_fragment": {"index": 4}, "extra_state": {"video_dl_part_size": "9"}}}',
            None, id="malformed-size",
        ),
    ],
)
def test_saved_part_size(tmp_path, content, expected):
    ytdl = tmp_path / "v.mp4.ytdl"
    if content is not None:
        ytdl.write_text(content)
    assert _saved_part_size(str(ytdl)) == expected


def test_failed_fragment_append_is_not_saved_as_resume_point(tmp_path):
    ctx: dict[str, Any] = {"filename": str(tmp_path / "v.mp4"), "total_frags": 3}
    fragment_file = tmp_path / "v.mp4.part-Frag1"
    fragment_file.write_bytes(SEGMENTS[0])
    with YoutubeDL({"quiet": True}) as ydl:
        # The stubs require every downloader param, and omit the private methods called below.
        downloader = cast(Any, FragmentFD(ydl, cast(Any, {"continuedl": True})))
        downloader._prepare_frag_download(ctx)
        # The file is closed under the append, as a giving-up worker used to do.
        ctx["dest_stream"].close()
        ctx.update({"fragment_index": 1, "fragment_filename_sanitized": str(fragment_file)})
        with pytest.raises(ValueError, match="closed file"):
            downloader._append_fragment(ctx, SEGMENTS[0])

    assert '"index": 0' in (tmp_path / "v.mp4.ytdl").read_text()


class FinishingDownloader:
    """Stands in for the HTTP downloader a fragment download uses: each fragment finishes at once."""

    def __init__(self) -> None:
        self.hooks: list = []
        self.params = {"continuedl": False}

    def add_progress_hook(self, hook) -> None:
        self.hooks.append(hook)

    def download(self, filename, info_dict):
        for hook in self.hooks:
            hook({"status": "finished", "filename": filename, "downloaded_bytes": 1, "total_bytes": 1})
        return True, None


@pytest.mark.parametrize(
    ("worker", "expected"),
    [(False, 3), (True, 2)],
    ids=["sequential-records-fragment", "parallel-worker-leaves-resume-point"],
)
def test_finished_fragment_moves_resume_point_only_on_appending_thread(tmp_path, worker, expected):
    # Fragment 2 is the last appended. yt-dlp's parallel workers download from a copy of the
    # context and the main thread sets the index before each append; a worker's write used to
    # race that, so the saved resume point could skip fragments never appended.
    ctx = {
        "dl": FinishingDownloader(), "fragment_index": 2, "complete_frags_downloaded_bytes": 0,
        "total_frags": 5, "live": False,
        "filename": str(tmp_path / "v.mp4"), "tmpfilename": str(tmp_path / "v.mp4.part"),
    }
    with YoutubeDL({"quiet": True}) as ydl:
        # The stubs require every downloader param, and omit the private methods called below.
        downloader = cast(Any, FragmentFD(ydl, cast(Any, {"continuedl": True})))
        downloader._start_frag_download(ctx, {})
        downloader._download_fragment(dict(ctx) if worker else ctx, "http://127.0.0.1/3.ts", {})

    assert ctx["fragment_index"] == expected


def test_dead_stream_text_reply_fails_instead_of_completing(expiring_hls_server, ydl_runs, tmp_path):
    url, state = expiring_hls_server
    state["expired"] = {3}
    state["dead_text"] = "File not found"
    task = DownloadTask("dead-hls", url.replace("index.m3u8", "stream"), title="Dead HLS")

    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert task.status == "failed"
    assert "text response instead of the video" in (task.error_message or "")
    assert "'File not found'" in (task.error_message or "")
    # The resumed run saved the 14-byte reply as a "direct video link"; it must not be left behind.
    assert len(ydl_runs) == 2
    assert not list(tmp_path.glob("Dead HLS.*"))
    assert not list(tmp_path.rglob("*.unknown_video"))


def _download_error_caused_by(cause: Exception) -> DownloadError:
    try:
        raise cause
    except Exception as e:  # re-wraps whichever cause the test case passes in
        tb = e.__traceback__
        if tb is None:
            raise AssertionError("a raised exception always carries a traceback") from e
        return DownloadError("ERROR: download failed", (type(e), e, tb))


@pytest.mark.parametrize(
    ("err", "expected"),
    [
        (DownloadError("ERROR: [download] Got error: 10 bytes read, 5 more expected. Giving up after 10 retries"), True),
        (_download_error_caused_by(ContentTooShortError(10, 15)), True),
        (_download_error_caused_by(IncompleteRead(10, 5)), True),
        (_download_error_caused_by(SSLError("handshake failed")), False),
        (_download_error_caused_by(CertificateVerifyError("certificate verify failed")), False),
        (DownloadError("ERROR: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed. Giving up after 10 retries"), False),
        (DownloadError("ERROR: HTTP Error 404: Not Found"), False),
        (ValueError("giving up after 10 retries"), False),
    ],
    ids=[
        "giving-up-message", "content-too-short-cause", "incomplete-read-cause", "ssl-cause",
        "certificate-cause", "certificate-giving-up-message", "http-404", "not-download-error",
    ],
)
def test_is_resumable_transfer_error(err, expected):
    assert is_resumable_transfer_error(err) is expected


class ScriptedYDL(ReplaysExtraction):
    """Fake YoutubeDL whose download runs replay scripted per-stream progress, then fail or finish."""

    runs: ClassVar[list[list[tuple[str, int]]]] = []
    started: ClassVar[int] = 0
    output: ClassVar[Path]

    def __init__(self, opts):
        self.opts = opts
        self.params = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        if not download:
            return None
        run = ScriptedYDL.runs[ScriptedYDL.started]
        ScriptedYDL.started += 1
        for stream, downloaded in run:
            for hook in self.opts["progress_hooks"]:
                hook({
                    "status": "downloading", "tmpfilename": stream, "downloaded_bytes": downloaded,
                    "total_bytes": 1000, "speed": 500,
                })
        if ScriptedYDL.started < len(ScriptedYDL.runs):
            raise DownloadError("ERROR: [download] Got error: 1 bytes read, 9 more expected. Giving up after 10 retries")
        self.output.write_bytes(b"video")
        return {"_filename": str(self.output)}


def run_scripted(monkeypatch, tmp_path, runs):
    monkeypatch.setattr(ScriptedYDL, "runs", runs)
    monkeypatch.setattr(ScriptedYDL, "started", 0)
    monkeypatch.setattr(ScriptedYDL, "output", tmp_path / "v.mp4", raising=False)
    monkeypatch.setattr(ydl_options.yt_dlp, "YoutubeDL", ScriptedYDL)
    task = DownloadTask("split-task", "https://example.com/v.mp4", title="Split Video")
    execute_download(task, str(tmp_path), resolver=lambda url, headers: None)
    return task, ScriptedYDL.started


def test_progress_on_second_stream_counts_as_progress(monkeypatch, tmp_path):
    video, audio = str(tmp_path / "v.f137.mp4.part"), str(tmp_path / "v.f140.m4a.part")
    task, started = run_scripted(monkeypatch, tmp_path, [
        [(video, 0), (video, 600)],
        # Video finishes, then audio drops early: its counter stays below the video's 600.
        [(video, 600), (video, 1000), (audio, 0), (audio, 50)],
        [(audio, 50), (audio, 1000)],
    ])

    assert task.status == "completed", task.error_message
    assert started == 3


def test_new_run_starts_without_the_broken_transfers_speed(monkeypatch, tmp_path):
    speeds = []
    prepare = engine._DownloadJob._prepare

    def record_speed(job, ydl):
        speeds.append(job.task.speed_raw)
        return prepare(job, ydl)

    monkeypatch.setattr(engine._DownloadJob, "_prepare", record_speed)
    part = str(tmp_path / "v.mp4.part")
    task, _ = run_scripted(monkeypatch, tmp_path, [[(part, 0), (part, 600)], [(part, 600), (part, 1000)]])

    assert task.status == "completed", task.error_message
    assert speeds == [0, 0]


def test_resumed_offset_alone_is_not_progress(monkeypatch, tmp_path):
    audio = str(tmp_path / "v.f140.m4a.part")
    task, started = run_scripted(monkeypatch, tmp_path, [
        [(audio, 0), (audio, 50)],
        # yt-dlp reports the resume offset first; no bytes beyond it arrive.
        [(audio, 50)],
        [(audio, 1000)],
    ])

    assert task.status == "failed"
    assert "giving up after" in (task.error_message or "").lower()
    assert started == 2


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"", ""),
        (b"File not found", "File not found"),
        (b"<html><body>403 Forbidden</body></html>\r\n", "<html><body>403 Forbidden</body></html>\r\n"),
        ("Fichier supprimé".encode(), "Fichier supprimé"),
        # A multi-byte character cut off by the read limit is still text.
        (b"a" * 4095 + "é".encode(), "a" * 4095),
        (b"\x00\x00\x00\x18ftypmp42", None),  # MP4
        (b"\x1aE\xdf\xa3\x9fB\x86\x81\x01", None),  # Matroska / WebM
        (SEGMENTS[0], None),  # MPEG-TS
        (b"ID3\x04\x00\x00\x00\x00\x00\x00", None),  # MP3
        (b"caf\xe9 latin-1 is not text" + b"x" * 64, None),
    ],
)
def test_read_text_payload(tmp_path, content, expected):
    path = tmp_path / "out.bin"
    path.write_bytes(content)
    assert read_text_payload(path) == expected
