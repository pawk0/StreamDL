from pathlib import Path
from typing import Any, ClassVar, override

import pytest

from server.providers.doodstream import (
    is_doodstream_url,
    resolve_doodstream,
)
from server.task import DownloadTask
from server.utils import (
    format_bytes,
    format_eta,
    is_generic_title,
    sanitize_filename,
)
from tests.ydl_fakes import ReplaysExtraction


class MockYoutubeDL(ReplaysExtraction):
    """Mock yt_dlp.YoutubeDL for simulating downloads and hooks."""

    def __init__(self, opts=None):
        self.opts = opts or {}
        self.added_postprocessors: list[str] = []
        MockYoutubeDL.last_instance = self
        MockYoutubeDL.all_instances.append(self)

    all_instances: ClassVar[list["MockYoutubeDL"]] = []
    last_instance: ClassVar["MockYoutubeDL | None"] = None
    # The file a download writes; set per test.
    output: ClassVar[str] = ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass

    def add_post_processor(self, pp, when="post_process"):
        self.added_postprocessors.append(pp.pp_key())

    def extract_info(self, url, download=True) -> dict[str, Any]:
        if getattr(self, "simulate_error", None):
            raise RuntimeError(self.simulate_error)

        # Execute progress hooks
        progress_hooks = self.opts.get("progress_hooks", [])
        postprocessor_hooks = self.opts.get("postprocessor_hooks", [])

        if download:
            # 1. downloading hook
            for hook in progress_hooks:
                hook({
                    "status": "downloading",
                    "downloaded_bytes": 5000000,
                    "total_bytes": 10000000,
                    "speed": 1048576,
                    "eta": 5,
                    "filename": self.output,
                })

            # 2. finished progress hook
            for hook in progress_hooks:
                hook({
                    "status": "finished",
                    "filename": self.output,
                })

            # 3. finished postprocessor hook (yt-dlp passes the file in info_dict)
            for hook in postprocessor_hooks:
                hook({
                    "status": "finished",
                    "postprocessor": "MoveFiles",
                    "info_dict": {
                        "filepath": self.output,
                    },
                })

            Path(self.output).write_bytes(b"video")
            return {
                "id": "123",
                "title": "Mock Video Title",
                "thumbnail": "https://example.com/thumb.jpg",
                "_filename": self.output,
            }
        return {
            "id": "123",
            "title": "Mock Video Title",
            "thumbnail": "https://example.com/thumb.jpg",
        }


@pytest.fixture(autouse=True)
def reset_mock_ydl(tmp_path, monkeypatch):
    monkeypatch.setattr(MockYoutubeDL, "output", str(tmp_path / "mock_video.mp4"))
    MockYoutubeDL.all_instances.clear()
    MockYoutubeDL.last_instance = None


# =========================================================================
# Unit Tests for Helper Functions
# =========================================================================

@pytest.mark.parametrize(("input_bytes", "expected"), [
    (None, "0 B"),
    (0, "0 B"),
    (-10, "0 B"),
    (500, "500.0 B"),
    (1024, "1.0 KB"),
    (1024 * 1024 * 5, "5.0 MB"),
    (1024 ** 3 * 2.5, "2.5 GB"),
    (1024 ** 4 * 1.5, "1.5 TB"),
    (1024 ** 5 * 3, "3.0 PB"),
])
def test_format_bytes(input_bytes, expected):
    assert format_bytes(input_bytes) == expected


@pytest.mark.parametrize(("seconds", "expected"), [
    (None, "--:--"),
    (-5, "--:--"),
    (0, "00:00"),
    (45, "00:45"),
    (75, "01:15"),
    (59.9, "00:59"),
    (3599, "59:59"),
    (3600, "01:00:00"),
    (3665, "01:01:05"),
])
def test_format_eta(seconds, expected):
    assert format_eta(seconds) == expected


@pytest.mark.parametrize(("raw_title", "max_length", "expected"), [
    ("", 150, "video"),
    (None, 150, "video"),
    ('A/B\\C:D*E?F"G<H>I|J', 150, "ABCDEFGHIJ"),
    ("  my video title.  ", 150, "my video title"),
    ("???:::***", 150, "video"),
    ("x" * 200, 50, "x" * 50),
    ("tab\tand\nnewline\x00", 150, "tab and newline"),
    ("Line one\r\nLine two", 150, "Line one Line two"),
    ("a\x00b", 150, "a b"),
    ("\tPadded\n", 150, "Padded"),
    ("many    spaces", 150, "many spaces"),
    ("abc. def", 5, "abc"),
])
def test_sanitize_filename(raw_title, max_length, expected):
    assert sanitize_filename(raw_title, max_length=max_length) == expected


@pytest.mark.parametrize(("title", "is_generic"), [
    (None, True),
    ("", True),
    ("   ", True),
    ("master", True),
    ("index", True),
    ("manifest", True),
    ("playlist", True),
    ("video", True),
    ("fetching info...", True),
    ("undefined", True),
    ("master-stream-1080p", True),
    ("index-f1-v1-a1", True),
    ("stream", True),
    ("unknown", True),
    ("null", True),
    ("remote_control", True),
    ("remote control", True),
    ("download", True),
    ("player", True),
    ("MASTER", True),
    ("master.m3u8", True),
    ("index.mpd", True),
    ("!!!", True),
    ("Real Video Title", False),
    ("master plan", False),
])
def test_is_generic_title(title, is_generic):
    assert is_generic_title(title) is is_generic


@pytest.mark.parametrize(("url", "is_dood"), [
    ("", False),
    (None, False),
    ("https://youtube.com/watch?v=123", False),
    ("https://dood.to/e/abcdef123456", True),
    ("https://doodstream.com/d/xyz", True),
    ("https://dood.video/e/xyz", True),
])
def test_is_doodstream_url(url, is_dood):
    assert is_doodstream_url(url) is is_dood


def test_resolve_doodstream_success(monkeypatch):
    embed_url = "https://dood.to/e/abcd1234efgh"
    fake_html = (
        '<html><script src="/pass_md5/xyz12345"></script>'
        '<script>makePlay("xyz"); var token="token9876";</script></html>'
    )
    fake_stream_prefix = "https://stream.dood.to/video/"

    def mock_urlopen(req, timeout=12, context=None):
        class MockResp:
            def __init__(self, data):
                self.data = data

            def read(self):
                return self.data.encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        if "/pass_md5/" in req.full_url:
            return MockResp(fake_stream_prefix)
        return MockResp(fake_html)

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    resolved = resolve_doodstream(embed_url, {"X-Custom": "header"})
    assert resolved is not None
    direct_url, headers = resolved
    assert direct_url.startswith("https://stream.dood.to/video/")
    assert "token=token9876" in direct_url
    assert headers["User-Agent"] is not None
    assert headers["X-Custom"] == "header"


def test_resolve_doodstream_failure(monkeypatch):
    def mock_urlopen_fail(req, timeout=12, context=None):
        raise OSError("Network error")

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen_fail)
    assert resolve_doodstream("https://dood.to/e/abcd") is None


# =========================================================================
# Mock yt-dlp Execution Tests
# =========================================================================

@pytest.mark.manual_dispatch
def test_mock_ytdlp_successful_download(manager, monkeypatch):
    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    task = DownloadTask(
        task_id="video1",
        url="https://example.com/video1",
        title="Custom Video Name",
        quality="1080p",
        fmt="mp4"
    )

    manager._execute_download(task)

    assert task.status == "completed"
    assert task.progress == 100.0
    assert task.filename == "mock_video.mp4"
    assert task.filepath is not None
    assert task.completed_at is not None

    instance = MockYoutubeDL.last_instance
    assert instance is not None
    assert instance.opts["format_sort"] == ["lang", "res:1080"]
    assert instance.opts["merge_output_format"] == "mp4"


@pytest.mark.manual_dispatch
def test_mock_ytdlp_completed_download_records_file_size(manager, monkeypatch, isolated_env):
    final_file = isolated_env["download_dir"] / "sized_video.mp4"
    final_file.write_bytes(b"\0" * 2048)

    class SizedYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            info = super().extract_info(url, download)
            if download:
                # yt-dlp reports the post-processed output as the requested download's filepath.
                info["requested_downloads"] = [{"_filename": info["_filename"], "filepath": str(final_file)}]
            return info

    monkeypatch.setattr("yt_dlp.YoutubeDL", SizedYDL)
    task = DownloadTask(task_id="sized", url="https://example.com/sized")

    manager._execute_download(task)

    data = task.to_dict()
    assert data["status"] == "completed"
    assert data["filepath"] == str(final_file)
    assert data["file_size"] == 2048
    assert data["file_size_str"] == "2.0 KB"


@pytest.mark.manual_dispatch
@pytest.mark.parametrize("info", [{"_filename": "gone.mp4"}, {}], ids=["deleted", "never-named"])
def test_mock_ytdlp_missing_output_file_fails(manager, monkeypatch, tmp_path, info):
    """yt-dlp reports success, but the file is not there."""
    class NoFileYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            return {"title": "Gone", **{key: str(tmp_path / name) for key, name in info.items()}}

    monkeypatch.setattr("yt_dlp.YoutubeDL", NoFileYDL)
    task = DownloadTask(task_id="unsized", url="https://example.com/unsized")

    manager._execute_download(task)

    data = task.to_dict()
    assert data["status"] == "failed"
    assert "its file is missing" in data["error_message"]
    assert info.get("_filename", "no file was saved") in data["error_message"]
    assert data["file_size"] is None


def test_unreadable_size_does_not_make_a_file_missing(monkeypatch, tmp_path):
    task = DownloadTask(task_id="locked", url="https://example.com/locked")
    task.set_output(str(tmp_path / "locked.mp4"))

    def denied(*_args, **_kwargs):
        raise PermissionError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", denied)
        assert task.record_file_size()
    assert task.file_size is None


@pytest.mark.manual_dispatch
def test_mock_ytdlp_extract_title_override_generic(manager, monkeypatch):
    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    # Task starts with generic title
    task = DownloadTask(
        task_id="stream1",
        url="https://example.com/stream.m3u8",
        title="master",
        quality="best",
        fmt="mp4"
    )

    manager._execute_download(task)

    assert task.status == "completed"
    assert task.title == "Mock Video Title"
    assert task.thumbnail == "https://example.com/thumb.jpg"


@pytest.mark.parametrize(("quality", "fmt", "expected_format", "expected_sort", "expected_merge_fmt", "expected_postproc"), [
    ("audio", "mp3", "bestaudio/best", None, None, "FFmpegExtractAudio"),
    ("2160p", "mp4", "bestvideo*+bestaudio/best", ["lang", "res:2160"], "mp4", None),
    ("1440p", "mkv", "bestvideo*+bestaudio/best", ["lang", "res:1440"], "mkv", None),
    ("1080p", "mp4", "bestvideo*+bestaudio/best", ["lang", "res:1080"], "mp4", None),
    ("720p", "mkv", "bestvideo*+bestaudio/best", ["lang", "res:720"], "mkv", None),
    ("480p", "mp4", "bestvideo*+bestaudio/best", ["lang", "res:480"], "mp4", None),
    ("best", "mp4", "bestvideo*+bestaudio/best", None, "mp4", None),
    ("best", "mkv", "bestvideo*+bestaudio/best", None, "mkv", None),
    ("720p", "mp3", "bestvideo*+bestaudio/best", ["lang", "res:720"], None, None),
])
@pytest.mark.manual_dispatch
def test_mock_ytdlp_quality_options(manager, monkeypatch, quality, fmt, expected_format, expected_sort, expected_merge_fmt, expected_postproc):
    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    task = DownloadTask(task_id=f"q_{quality}", url="https://example.com/video", quality=quality, fmt=fmt)
    manager._execute_download(task)

    assert task.status == "completed"
    instance = MockYoutubeDL.last_instance
    assert instance is not None
    assert instance.opts["format"] == expected_format
    assert instance.opts.get("format_sort") == expected_sort
    assert instance.opts.get("merge_output_format") == expected_merge_fmt
    assert instance.added_postprocessors == (["MkvRemuxer"] if expected_merge_fmt == "mkv" else [])
    if expected_postproc:
        assert instance.opts["postprocessors"][0]["key"] == expected_postproc



@pytest.mark.manual_dispatch
def test_mock_ytdlp_custom_headers(manager, monkeypatch):
    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    task = DownloadTask(
        task_id="headers_task",
        url="https://example.com/video_with_headers",
        headers={"Referer": "https://source.com/", "User-Agent": "CustomUA"}
    )

    manager._execute_download(task)

    instance = MockYoutubeDL.last_instance
    assert instance is not None
    assert instance.opts["http_headers"]["Referer"] == "https://source.com/"
    assert instance.opts["http_headers"]["User-Agent"] == "CustomUA"


@pytest.mark.manual_dispatch
def test_mock_ytdlp_hls_fragments_progress(manager, monkeypatch, tmp_path):
    class FragmentMockYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                for hook in self.opts.get("progress_hooks", []):
                    hook({
                        "status": "downloading",
                        "fragment_index": 7,
                        "fragment_count": 10,
                        "speed": 524288,
                        "eta": 15,
                    })
                    hook({
                        "_percent_str": " 75.0%",
                        "status": "downloading",
                        "speed": 524288,
                        "eta": 12,
                    })
            (tmp_path / "fragment.mp4").write_bytes(b"video")
            return {"title": "Fragment Video", "_filename": str(tmp_path / "fragment.mp4")}

    monkeypatch.setattr("yt_dlp.YoutubeDL", FragmentMockYDL)

    task = DownloadTask(task_id="hls_frag", url="https://example.com/live.m3u8")
    manager._execute_download(task)

    assert task.status == "completed"
    assert task.progress == 100.0


@pytest.mark.manual_dispatch
def test_mock_ytdlp_download_error(manager, monkeypatch):
    class FailingMockYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            raise RuntimeError("HTTP Error 404: Not Found")

    monkeypatch.setattr("yt_dlp.YoutubeDL", FailingMockYDL)

    task = DownloadTask(task_id="err_task", url="https://example.com/nonexistent")
    manager._execute_download(task)

    assert task.status == "failed"
    assert task.error_message is not None
    assert "404" in task.error_message
    assert task.completed_at is not None


@pytest.mark.manual_dispatch
def test_mock_ytdlp_cancellation_during_download(manager, monkeypatch):
    class CancelOnProgressYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                task.cancel_requested = True
                for hook in self.opts.get("progress_hooks", []):
                    hook({"status": "downloading"})
            return {}

    monkeypatch.setattr("yt_dlp.YoutubeDL", CancelOnProgressYDL)

    task = DownloadTask(task_id="cancel_task", url="https://example.com/cancel_test")
    manager._execute_download(task)

    assert task.status == "cancelled"
    assert task.completed_at is not None


@pytest.mark.manual_dispatch
def test_mock_ytdlp_requested_downloads_filename_detection(manager, monkeypatch, tmp_path):
    class RequestedDownloadsYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                (tmp_path / "output_merged.mp4").write_bytes(b"video")
                return {
                    "title": "Multi Format",
                    "requested_downloads": [{"_filename": str(tmp_path / "output_merged.mp4")}],
                }
            return {"title": "Multi Format"}

    monkeypatch.setattr("yt_dlp.YoutubeDL", RequestedDownloadsYDL)

    task = DownloadTask(task_id="multi", url="https://example.com/multi")
    manager._execute_download(task)

    assert task.status == "completed"
    assert task.filename == "output_merged.mp4"
    assert task.filepath is not None
    assert task.filepath.endswith("output_merged.mp4")


@pytest.mark.manual_dispatch
def test_mock_ytdlp_doodstream_resolution_integration(manager, monkeypatch):
    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    def mock_resolve(url, headers):
        return ("https://resolved-stream.dood/video.mp4", {"X-Resolved": "1"})

    monkeypatch.setattr("server.providers.doodstream.resolve_doodstream", mock_resolve)

    task = DownloadTask(task_id="dood_task", url="https://dood.to/e/sampleembed")
    manager._execute_download(task)

    assert task.status == "completed"
    instance = MockYoutubeDL.last_instance
    assert instance is not None
    assert instance.opts["http_headers"].get("X-Resolved") == "1"


def test_resolve_doodstream_alt_regex(monkeypatch):
    embed_url = "https://dood.to/e/alt123"
    fake_html = "<html><script>$.get('/pass_md5/altpath123');</script></html>"

    def mock_urlopen(req, timeout=12, context=None):
        class MockResp:
            def read(self):
                return b"https://stream.dood.to/video/" if "/pass_md5/" in req.full_url else fake_html.encode("utf-8")
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)
    res = resolve_doodstream(embed_url)
    assert res is not None
    assert res[0].startswith("https://stream.dood.to/video/")


def test_resolve_doodstream_no_match(monkeypatch):
    embed_url = "https://dood.to/e/nomatch"
    fake_html = "<html><body>No pass md5 here</body></html>"

    def mock_urlopen(req, timeout=12, context=None):
        class MockResp:
            def read(self):
                return fake_html.encode("utf-8")
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)
    assert resolve_doodstream(embed_url) is None


@pytest.mark.manual_dispatch
def test_mock_ytdlp_cancellation_pre_download(manager, monkeypatch):
    class CancelPreDownloadYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if not download:
                task.cancel_requested = True
                return {"title": "Sample"}
            return {}

    monkeypatch.setattr("yt_dlp.YoutubeDL", CancelPreDownloadYDL)

    task = DownloadTask(task_id="cancel_pre", url="https://example.com/cancel_pre")
    manager._execute_download(task)

    assert task.status == "cancelled"


@pytest.mark.manual_dispatch
def test_mock_ytdlp_postprocessor_cancellation(manager, monkeypatch):
    class CancelPostProcYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                task.cancel_requested = True
                for hook in self.opts.get("postprocessor_hooks", []):
                    hook({"status": "finished", "postprocessor": "MoveFiles", "info_dict": {"filepath": "final.mp4"}})
            return {}

    monkeypatch.setattr("yt_dlp.YoutubeDL", CancelPostProcYDL)

    task = DownloadTask(task_id="cancel_post", url="https://example.com/cancel_post")
    manager._execute_download(task)

    assert task.status == "cancelled"


@pytest.mark.manual_dispatch
def test_mock_ytdlp_generic_title_fallback(manager, monkeypatch, tmp_path):
    class GenericTitleYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            (tmp_path / "generic_output.mp4").write_bytes(b"video")
            return {"title": "master", "_filename": str(tmp_path / "generic_output.mp4")}

    monkeypatch.setattr("yt_dlp.YoutubeDL", GenericTitleYDL)

    task = DownloadTask(task_id="generic_fallback", url="https://example.com/generic_test", title="master")
    manager._execute_download(task)

    assert task.status == "completed"
    assert task.title == "generic_output.mp4"


def test_cancel_nonexistent_task(manager):
    assert manager.cancel_task("nonexistent-id-9999") is False


@pytest.mark.manual_dispatch
def test_mock_ytdlp_percent_str_exception(manager, monkeypatch, tmp_path):
    class MalformedPercentYDL(MockYoutubeDL):
        @override
        def extract_info(self, url, download=True):
            if download:
                for hook in self.opts.get("progress_hooks", []):
                    hook({"status": "downloading", "_percent_str": "invalid_number%"})
            (tmp_path / "done.mp4").write_bytes(b"video")
            return {"_filename": str(tmp_path / "done.mp4")}

    monkeypatch.setattr("yt_dlp.YoutubeDL", MalformedPercentYDL)

    task = DownloadTask(task_id="percent_task", url="https://example.com/percent_err")
    manager._execute_download(task)
    assert task.status == "completed"


