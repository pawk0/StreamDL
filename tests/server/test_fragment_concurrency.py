import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from server.config import (
    DEFAULT_CONCURRENT_FRAGMENTS,
    DEFAULT_SETTINGS,
    MAX_CONCURRENT_FRAGMENTS,
    load_settings,
    save_settings,
)
from server.engine import build_ydl_options, execute_download
from server.models import SettingsPatch
from server.task import DownloadTask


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


@pytest.mark.parametrize("threads", [1, 4])
def test_native_hls_fetches_fragments_in_parallel(isolated_env, threads):
    segments = [bytes([index]) * 188 * 20 for index in range(12)]
    manifest = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
        + "".join(f"#EXTINF:1,\n{index}.ts\n" for index in range(len(segments)))
        + "#EXT-X-ENDLIST\n"
    ).encode()
    lock = threading.Lock()
    in_flight = peak = 0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal in_flight, peak
            if self.path.endswith(".m3u8"):
                body = manifest
            else:
                body = segments[int(self.path.strip("/").removesuffix(".ts"))]
                with lock:
                    in_flight += 1
                    peak = max(peak, in_flight)
                time.sleep(0.05)
                with lock:
                    in_flight -= 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    save_settings({"concurrent_fragment_downloads": threads})
    directory = isolated_env["download_dir"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            task = DownloadTask("frag-hls", f"http://127.0.0.1:{server.server_port}/index.m3u8", title="Parallel HLS")
            execute_download(task, str(directory), resolver=lambda *_: None)
        finally:
            server.shutdown()

    assert task.status == "completed", task.error_message
    assert task.progress == 100
    assert (directory / "Parallel HLS.mp4").read_bytes() == b"".join(segments)
    assert sorted(p.name for p in directory.iterdir()) == ["Parallel HLS.mp4"]
    assert (peak == 1) if threads == 1 else (1 < peak <= threads)
