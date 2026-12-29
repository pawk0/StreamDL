"""Links that hold several videos: a task saves one file, so only a single video can be downloaded."""

from pathlib import Path
from typing import Any, cast

import pytest
import yt_dlp
from yt_dlp.extractor.generic import GenericIE
from yt_dlp.utils import DownloadError

from server.task import DownloadTask
from server.ydl_options import build_ydl_options
from tests.media import serve_directory

VIDEO = b"\0" * 4096


@pytest.fixture
def site(tmp_path):
    """A loopback site: a function that writes an RSS feed (yt-dlp reads it as a playlist) and returns its URL."""
    root = tmp_path / "site"
    root.mkdir()
    with serve_directory(root) as base:
        def feed(name: str, *links: str) -> str:
            for link in links:
                if link.endswith(".mp4"):
                    (root / link).write_bytes(VIDEO)
            items = "".join(f"<item><title>{link}</title><link>{base}/{link}</link></item>" for link in links)
            (root / name).write_text(
                f'<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>{items}</channel></rss>',
                encoding="utf-8",
            )
            return f"{base}/{name}"

        yield feed


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.rglob("*") if p.is_file())


@pytest.mark.manual_dispatch
@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
def test_link_with_several_videos_fails_without_saving_any(manager, isolated_env, site, nested):
    if nested:
        # Each inner feed holds one video; only together are they several.
        site("one.xml", "a.mp4")
        site("two.xml", "b.mp4")
        url = site("feed.xml", "one.xml", "two.xml")
    else:
        url = site("feed.xml", "a.mp4", "b.mp4", "c.mp4")
    task = manager.add_task(url, title="Clip")
    manager._execute_download(task)

    assert task.status == "failed"
    assert "several videos" in (task.error_message or "")
    assert _files(isolated_env["download_dir"]) == []


@pytest.fixture
def unavailable_first(monkeypatch):
    """Make every feed start with an entry yt-dlp cannot offer, as extractors report removed videos."""
    extract_rss = GenericIE._extract_rss

    def with_missing_entry(self, *args):
        result = extract_rss(self, *args)
        return {**result, "entries": [None, *result["entries"]]}

    monkeypatch.setattr(GenericIE, "_extract_rss", with_missing_entry)


@pytest.mark.manual_dispatch
@pytest.mark.parametrize("links", [
    ("empty.xml", "a.mp4", "b.mp4"),
    ("a.mp4", "empty.xml", "b.mp4"),
    ("a.mp4", "a.mp4", "b.mp4"),
], ids=["empty-first", "empty-second", "duplicate"])
def test_other_videos_behind_an_entry_without_one_are_noticed(manager, isolated_env, site, links):
    """Only two entries are looked up, so one that holds no video must not hide those after it."""
    site("empty.xml")
    task = manager.add_task(site("feed.xml", *links), title="Clip")
    manager._execute_download(task)

    assert task.status == "failed"
    assert "several videos" in (task.error_message or "")
    assert _files(isolated_env["download_dir"]) == []


@pytest.mark.manual_dispatch
@pytest.mark.parametrize(("links", "message"), [((), "no video"), (("a.mp4", "b.mp4"), "several videos")])
def test_unavailable_entry_never_reads_as_completed(
    manager, isolated_env, site, unavailable_first, links, message,
):
    task = manager.add_task(site("feed.xml", *links), title="Clip")
    manager._execute_download(task)

    assert task.status == "failed"
    assert message in (task.error_message or "")
    assert _files(isolated_env["download_dir"]) == []


@pytest.mark.manual_dispatch
def test_link_without_any_video_fails(manager, isolated_env, site):
    task = manager.add_task(site("feed.xml"), title="Clip")
    manager._execute_download(task)

    assert task.status == "failed"
    assert "no video" in (task.error_message or "")
    assert _files(isolated_env["download_dir"]) == []


@pytest.mark.manual_dispatch
def test_playlist_of_one_video_downloads_it(manager, isolated_env, site):
    """Many extractors wrap a single video in a playlist."""
    site("inner.xml", "a.mp4")
    task = manager.add_task(site("feed.xml", "inner.xml"), title="Clip")
    manager._execute_download(task)

    assert task.status == "completed", task.error_message
    assert _files(isolated_env["download_dir"]) == ["Clip.mp4"]
    assert task.filepath == str(isolated_env["download_dir"] / "Clip.mp4")
    assert task.file_size == len(VIDEO)


@pytest.mark.manual_dispatch
@pytest.mark.parametrize("raises", [True, False], ids=["error", "nothing"])
def test_several_videos_are_refused_after_a_failed_first_extraction(manager, isolated_env, monkeypatch, site, raises):
    """A pre-extraction that fails or finds nothing does not end the task; it is tried again."""
    failed = False
    extract_info = yt_dlp.YoutubeDL.extract_info

    def fails_first(self, url, download=True, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            if raises:
                raise DownloadError("temporary failure")
            return None
        return extract_info(self, url, download=download, **kwargs)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", fails_first)
    task = manager.add_task(site("feed.xml", "a.mp4", "b.mp4"), title="Clip")
    manager._execute_download(task)

    assert task.status == "failed"
    assert "several videos" in (task.error_message or "")
    assert _files(isolated_env["download_dir"]) == []


def test_link_to_a_video_inside_a_playlist_means_the_video(isolated_env):
    task = DownloadTask("options", "https://example.com/watch?v=1&list=2")
    opts = build_ydl_options(
        task, str(isolated_env["download_dir"]), lambda _: None, lambda _: None, tls_mode="auto", concurrent_fragments=1,
    )
    with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
        # What extractors ask when a URL names both.
        assert not ydl.get_info_extractor("Generic")._yes_playlist("list", "video")
