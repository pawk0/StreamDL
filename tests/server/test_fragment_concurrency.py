import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar, override

import pytest

from server import config, ydl_options
from server.config import (
    DEFAULT_CONCURRENT_FRAGMENTS,
    DEFAULT_SETTINGS,
    MAX_CONCURRENT_FRAGMENTS,
    clamp_provider_fragments,
    load_settings,
    resolve_fragment_limit,
    resolve_provider_limit,
    save_settings,
)
from server.engine import execute_download
from server.models import SettingsPatch
from server.task import DownloadTask
from server.utils import STAGING_DIR_NAME
from server.ydl_options import build_ydl_options
from tests.ydl_fakes import ReplaysExtraction


def _options(**kwargs):
    task = DownloadTask("frag-opts", "https://example.com/stream.m3u8", title="Fragments")
    return build_ydl_options(task, "downloads", lambda d: None, lambda d: None, **kwargs)


def test_default_is_one_fragment_at_a_time():
    assert DEFAULT_SETTINGS["concurrent_fragment_downloads"] == 1
    assert load_settings()["concurrent_fragment_downloads"] == 1
    assert _options()["concurrent_fragment_downloads"] == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, 1),
        (4, 4),
        (MAX_CONCURRENT_FRAGMENTS, MAX_CONCURRENT_FRAGMENTS),
        (0, 1),
        (-3, 1),
        (99, MAX_CONCURRENT_FRAGMENTS),
        ("8", 8),
        (6.0, 6),
        ("fast", DEFAULT_CONCURRENT_FRAGMENTS),
        (None, DEFAULT_CONCURRENT_FRAGMENTS),
        (True, DEFAULT_CONCURRENT_FRAGMENTS),
        ([4], DEFAULT_CONCURRENT_FRAGMENTS),
        ("6.5", DEFAULT_CONCURRENT_FRAGMENTS),
    ],
)
def test_save_settings_clamps_fragment_threads(value, expected):
    assert save_settings({"concurrent_fragment_downloads": value})["concurrent_fragment_downloads"] == expected
    assert load_settings(force_reload=True)["concurrent_fragment_downloads"] == expected


@pytest.mark.parametrize(("stored", "expected"), [(64, MAX_CONCURRENT_FRAGMENTS), ("x", 1), (None, 1)])
def test_load_settings_sanitizes_hand_edited_file(isolated_env, stored, expected):
    settings_file = isolated_env["settings_file"]
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    data["concurrent_fragment_downloads"] = stored
    settings_file.write_text(json.dumps(data), encoding="utf-8")
    assert load_settings(force_reload=True)["concurrent_fragment_downloads"] == expected


def test_saving_other_settings_keeps_fragment_threads():
    save_settings({"concurrent_fragment_downloads": 6})
    assert save_settings({"max_concurrent": 2})["concurrent_fragment_downloads"] == 6


@pytest.mark.parametrize(("value", "valid"), [(1, True), (MAX_CONCURRENT_FRAGMENTS, True), (0, False), (17, False)])
def test_settings_api_validates_fragment_threads(client, value, valid):
    response = client.post("/api/settings", json={"concurrent_fragment_downloads": value})
    if valid:
        assert response.status_code == 200
        assert response.json()["settings"]["concurrent_fragment_downloads"] == value
        assert client.get("/api/settings").json()["settings"]["concurrent_fragment_downloads"] == value
    else:
        assert response.status_code == 422
    assert "concurrent_fragment_downloads" in SettingsPatch.model_json_schema()["properties"]


def test_build_ydl_options_reads_saved_setting_unless_overridden():
    save_settings({"concurrent_fragment_downloads": 5})
    assert _options()["concurrent_fragment_downloads"] == 5
    assert _options(concurrent_fragments=3)["concurrent_fragment_downloads"] == 3
    assert _options(concurrent_fragments=500)["concurrent_fragment_downloads"] == MAX_CONCURRENT_FRAGMENTS


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("fast", None),
        (True, None),
        ([2], None),
        (3, 3),
        ("8", 8),
        (0, 1),
        (99, MAX_CONCURRENT_FRAGMENTS),
        (6.0, 6),
        (float("inf"), None),
    ],
)
def test_clamp_provider_fragments_treats_blank_as_inherit(value, expected):
    assert clamp_provider_fragments(value) == expected


@pytest.mark.parametrize(
    ("provider_id", "expected"),
    [("fast", 8), ("slow", 1), ("inherit", 4), ("unknown.com", 4), (None, 4)],
)
def test_resolve_fragment_limit_prefers_provider_value(provider_id, expected):
    settings = {
        "concurrent_fragment_downloads": 4,
        "providers": [
            {"id": "fast", "patterns": ["*fast*"], "max_fragments": 8},
            {"id": "slow", "patterns": ["*slow*"], "max_fragments": 1},
            {"id": "inherit", "patterns": ["*inherit*"], "max_fragments": None},
        ],
    }
    assert resolve_fragment_limit(settings, provider_id) == expected



def test_provider_lookups_fall_back_to_built_in_providers(monkeypatch):
    """Without a provider list, both per-provider limits read the built-in providers."""
    builtin = {"id": "builtin", "name": "Built-in", "patterns": [], "max_concurrent": 2, "max_fragments": 8}
    monkeypatch.setattr(config, "DEFAULT_PROVIDERS", [builtin])
    settings = {"concurrent_fragment_downloads": 4, "max_concurrent_per_provider": 1}
    assert resolve_fragment_limit(settings, "builtin") == 8
    assert resolve_provider_limit("builtin", settings) == 2

def test_save_settings_stores_provider_fragment_limit():
    saved = save_settings({
        "concurrent_fragment_downloads": 2,
        "providers": [
            {"name": "Fast", "patterns": ["*fast*"], "max_fragments": 12},
            {"name": "Huge", "patterns": ["*huge*"], "max_fragments": 500},
            {"name": "Plain", "patterns": ["*plain*"]},
        ],
    })
    reloaded = load_settings(force_reload=True)
    assert [p["max_fragments"] for p in saved["providers"]] == [12, MAX_CONCURRENT_FRAGMENTS, None]
    assert reloaded["providers"] == saved["providers"]
    assert [resolve_fragment_limit(reloaded, pid) for pid in ("fast", "huge", "plain")] == [12, 16, 2]


def test_load_settings_sanitizes_hand_edited_provider_fragments(isolated_env):
    settings_file = isolated_env["settings_file"]
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    data["providers"] = [
        {"id": "a", "name": "A", "patterns": ["*a*"], "max_fragments": "lots"},
        {"id": "b", "name": "B", "patterns": ["*b*"], "max_fragments": 64},
        {"id": "c", "name": "C", "patterns": ["*c*"]},
    ]
    settings_file.write_text(json.dumps(data), encoding="utf-8")
    providers = load_settings(force_reload=True)["providers"]
    assert [p.get("max_fragments") for p in providers] == [None, MAX_CONCURRENT_FRAGMENTS, None]
    assert providers[2]["max_fragments"] is None


@pytest.mark.parametrize(("value", "status"), [(None, 200), (1, 200), (MAX_CONCURRENT_FRAGMENTS, 200), (0, 422), (17, 422)])
def test_settings_api_validates_provider_fragments(client, value, status):
    body = {"providers": [{"name": "Example", "patterns": ["*example.com*"], "max_fragments": value}]}
    response = client.post("/api/settings", json=body)
    assert response.status_code == status
    if status == 200:
        assert response.json()["settings"]["providers"][0]["max_fragments"] == value
        assert client.get("/api/settings").json()["settings"]["providers"][0]["max_fragments"] == value


def _serve_hls(segments, delay):
    """Serve a VOD playlist; returns the server plus a function giving peak parallel fragment requests."""
    manifest = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
        + "".join(f"#EXTINF:1,\n{index}.ts\n" for index in range(len(segments)))
        + "#EXT-X-ENDLIST\n"
    ).encode()
    lock = threading.Lock()
    counts = {"in_flight": 0, "peak": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith(".m3u8"):
                body = manifest
            else:
                index = int(self.path.strip("/").removesuffix(".ts"))
                body = segments[index]
                with lock:
                    counts["in_flight"] += 1
                    counts["peak"] = max(counts["peak"], counts["in_flight"])
                time.sleep(delay(index))
                with lock:
                    counts["in_flight"] -= 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            # Chunked writes make yt-dlp report progress mid-fragment, as with a real CDN.
            for offset in range(0, len(body), 16384):
                self.wfile.write(body[offset:offset + 16384])

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server, lambda: counts["peak"]


def test_parallel_fragment_progress_never_moves_backwards(isolated_env, monkeypatch):
    # Uneven segment sizes and finish times make yt-dlp's running size estimate swing.
    segments = [bytes([0, index]) * 94 * (150 if index % 3 else 900) for index in range(40)]
    save_settings({"concurrent_fragment_downloads": 4})
    directory = isolated_env["download_dir"]
    server, peak = _serve_hls(segments, delay=lambda index: 0.005 * (index % 5))
    task = DownloadTask("frag-progress", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Progress HLS")
    seen: list[tuple[float, int]] = []
    hook_threads: set[int] = set()
    build = ydl_options.build_ydl_options

    def recording_options(**kwargs):
        opts = build(**kwargs)
        hook = opts["progress_hooks"][0]

        def record(data):
            hook(data)
            seen.append((task.progress, task.downloaded_bytes))
            hook_threads.add(threading.get_ident())

        opts["progress_hooks"] = [record]
        return opts

    monkeypatch.setattr(ydl_options, "build_ydl_options", recording_options)
    try:
        execute_download(task, str(directory), resolver=lambda *_: None)
    finally:
        server.shutdown()
        server.server_close()

    progress = [value for value, _ in seen]
    assert task.status == "completed", task.error_message
    assert (directory / "Progress HLS.mp4").read_bytes() == b"".join(segments)
    assert peak() > 1
    assert len(hook_threads) > 1
    assert len(set(progress)) > 10
    assert progress == sorted(progress)
    assert [count for _, count in seen] == sorted(count for _, count in seen)
    assert all(0 <= value <= 100 for value in progress)
    assert progress[-1] == 100


class EstimateYDL(ReplaysExtraction):
    """Fake YoutubeDL replaying (stream, downloaded, estimate) events and recording task progress."""

    events: ClassVar[tuple[tuple[str, int, int], ...]] = ()
    task: ClassVar[DownloadTask]
    recorded: ClassVar[list[float]] = []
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
        hook = self.opts["progress_hooks"][0]
        for stream, downloaded, estimate in self.events:
            hook({"status": "downloading", "tmpfilename": stream,
                  "downloaded_bytes": downloaded, "total_bytes_estimate": estimate})
            EstimateYDL.recorded.append(EstimateYDL.task.progress)
        self.output.write_bytes(b"video")
        return {"_filename": str(self.output)}


def test_progress_floor_is_per_stream(monkeypatch, tmp_path):
    video, audio = str(tmp_path / "v.f137.mp4.part"), str(tmp_path / "v.f140.m4a.part")
    task = DownloadTask("per-stream", "https://example.com/v.m3u8", title="Split Streams")
    monkeypatch.setattr(EstimateYDL, "task", task, raising=False)
    monkeypatch.setattr(EstimateYDL, "recorded", [])
    monkeypatch.setattr(EstimateYDL, "output", tmp_path / "v.mp4", raising=False)
    monkeypatch.setattr(EstimateYDL, "events", (
        (video, 100, 1000),
        (video, 300, 1500),
        (video, 320, 2000),  # estimate grows: raw 16% must not undo the 20% shown
        (video, 1000, 1000),
        (audio, 50, 500),  # a new stream legitimately starts over
        (audio, 60, 1000),
        (audio, 700, 650),  # overshooting estimate is capped
    ))
    monkeypatch.setattr(ydl_options.yt_dlp, "YoutubeDL", EstimateYDL)

    execute_download(task, str(tmp_path), resolver=lambda *_: None)

    assert EstimateYDL.recorded == [10.0, 20.0, 20.0, 100.0, 10.0, 10.0, 100.0]
    assert task.status == "completed", task.error_message


@pytest.mark.parametrize("threads", [1, 4])
def test_native_hls_fetches_fragments_in_parallel(isolated_env, threads):
    segments = [bytes([0, index]) * 94 * 20 for index in range(12)]
    save_settings({"concurrent_fragment_downloads": threads})
    directory = isolated_env["download_dir"]
    server, peak = _serve_hls(segments, delay=lambda index: 0.05)
    try:
        task = DownloadTask("frag-hls", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Parallel HLS")
        execute_download(task, str(directory), resolver=lambda *_: None)
    finally:
        server.shutdown()
        server.server_close()

    assert task.status == "completed", task.error_message
    assert task.progress == 100
    assert (directory / "Parallel HLS.mp4").read_bytes() == b"".join(segments)
    # Fragments and the .part file lived in the staging folder, which is now empty.
    assert sorted(p.name for p in directory.iterdir()) == [STAGING_DIR_NAME, "Parallel HLS.mp4"]
    assert not any((directory / STAGING_DIR_NAME).iterdir())
    assert (peak() == 1) if threads == 1 else (1 < peak() <= threads)


@pytest.mark.parametrize(("global_threads", "provider_threads"), [(1, 4), (4, 1)])
def test_provider_fragment_limit_overrides_global_setting(isolated_env, global_threads, provider_threads):
    segments = [bytes([0, index]) * 94 * 20 for index in range(12)]
    save_settings({
        "concurrent_fragment_downloads": global_threads,
        "providers": [{"name": "Loopback", "patterns": ["127.0.0.1"], "max_fragments": provider_threads}],
    })
    directory = isolated_env["download_dir"]
    server, peak = _serve_hls(segments, delay=lambda index: 0.05)
    try:
        task = DownloadTask("frag-provider", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Provider HLS")
        execute_download(task, str(directory), resolver=lambda *_: None)
    finally:
        server.shutdown()
        server.server_close()

    assert task.provider_id == "loopback"
    assert task.status == "completed", task.error_message
    assert (directory / "Provider HLS.mp4").read_bytes() == b"".join(segments)
    assert (peak() == 1) if provider_threads == 1 else (1 < peak() <= provider_threads)
