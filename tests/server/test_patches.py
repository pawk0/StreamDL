"""yt-dlp patches are applied once, however often apply_ytdlp_patches runs."""

from typing import Any, cast

import pytest
import yt_dlp
from yt_dlp.downloader.common import FileDownloader
from yt_dlp.downloader.external import FFmpegFD
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.common import Request, RequestHandler
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

from server.patches import apply_ytdlp_patches, once
from server.patches.once import patch_once

PATCHED_METHODS = [
    (yt_dlp.YoutubeDL, "urlopen"),
    (yt_dlp.YoutubeDL, "post_process"),
    (RequestHandler, "_get_headers"),
    (RequestHandler, "send"),
    (Request, "__init__"),
    (FragmentFD, "_start_frag_download"),
    (FragmentFD, "_download_fragment"),
    (FragmentFD, "_prepare_frag_download"),
    (FragmentFD, "download_and_append_fragments"),
    (FragmentFD, "_write_ytdl_file"),
    (FragmentFD, "_prepare_and_start_frag_download"),
    (FragmentFD, "_read_fragment"),
    (FragmentFD, "_finish_frag_download"),
    (HlsFD, "real_download"),
    (HttpFD, "real_download"),
    (FileDownloader, "download"),
    (FFmpegFD, "download"),
    (FFmpegFD, "_call_downloader"),
    (FFmpegPostProcessor, "real_run_ffmpeg"),
]


@pytest.fixture
def no_patches_recorded(monkeypatch):
    monkeypatch.setattr(yt_dlp, once._APPLIED_ATTR, set(), raising=False)


@pytest.mark.parametrize(("owner", "name"), PATCHED_METHODS)
def test_applying_the_patches_again_wraps_nothing_twice(owner, name):
    apply_ytdlp_patches()
    patched = getattr(cast(Any, owner), name)
    assert hasattr(patched, "__wrapped__")
    apply_ytdlp_patches()
    assert getattr(cast(Any, owner), name) is patched


@pytest.mark.usefixtures("no_patches_recorded")
def test_patch_once_runs_each_patch_once():
    calls = []

    @patch_once
    def first() -> None:
        calls.append("first")

    @patch_once
    def second() -> None:
        calls.append("second")

    for patch in (first, second, first, second):
        patch()
    assert calls == ["first", "second"]


@pytest.mark.usefixtures("no_patches_recorded")
def test_a_failed_patch_is_not_recorded_as_applied():
    calls = []

    @patch_once
    def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise AttributeError("yt-dlp renamed a method")

    with pytest.raises(AttributeError):
        flaky()
    flaky()
    flaky()
    assert len(calls) == 2
