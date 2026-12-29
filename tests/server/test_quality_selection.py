"""Which format yt-dlp selects for each quality preset."""
import copy
from typing import Any, cast

import pytest
from yt_dlp import YoutubeDL

from server.task import DownloadTask
from server.ydl_options import build_ydl_options


def video(format_id: str, width: int | None, height: int | None, **extra: Any) -> dict[str, Any]:
    """A format with video and audio; pass acodec="none" for a video-only one."""
    return {
        "format_id": format_id, "url": f"https://cdn.example/{format_id}.mp4", "ext": "mp4", "protocol": "https",
        "vcodec": "avc1.64", "acodec": "mp4a.40.2", "width": width, "height": height, **extra,
    }


AUDIO = {
    "format_id": "aud", "url": "https://cdn.example/aud.m4a", "ext": "m4a", "protocol": "https",
    "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128,
}
LANDSCAPE = [(854, 480), (1280, 720), (1920, 1080), (2560, 1440), (3840, 2160), (7680, 4320)]
PORTRAIT = [(480, 854), (720, 1280), (1080, 1920)]
ABOVE_CAP = [(1920, 1080), (3840, 2160)]


def muxed(sizes: list[tuple[int, int]]) -> list[dict[str, Any]]:
    return [video(f"v{min(size)}", *size) for size in sizes]


def split(sizes: list[tuple[int, int]]) -> list[dict[str, Any]]:
    return [AUDIO, *(video(f"v{min(size)}", *size, acodec="none") for size in sizes)]


def selected(quality: str, formats: list[dict[str, Any]]) -> str:
    task = DownloadTask("quality", "https://site.example/watch/1", quality=quality)
    opts = build_ydl_options(task, "downloads", lambda _d: None, lambda _d: None)
    info = {"id": "1", "title": "clip", "extractor": "site", "extractor_key": "Generic",
            "formats": copy.deepcopy(formats)}
    with YoutubeDL(cast(Any, opts)) as ydl:
        return cast(Any, ydl).process_ie_result(info, download=False)["format_id"]


@pytest.mark.parametrize(("quality", "formats", "expected"), [
    pytest.param("best", split(LANDSCAPE), "v4320+aud", id="best-is-uncapped"),
    pytest.param("2160p", split(LANDSCAPE), "v2160+aud", id="landscape-2160p"),
    pytest.param("1440p", split(LANDSCAPE), "v1440+aud", id="landscape-1440p"),
    pytest.param("1440p", muxed(ABOVE_CAP), "v1080", id="next-below-missing-1440p"),
    pytest.param("1080p", split(LANDSCAPE), "v1080+aud", id="landscape-1080p"),
    pytest.param("720p", muxed(LANDSCAPE), "v720", id="landscape-720p"),
    pytest.param("480p", split(LANDSCAPE), "v480+aud", id="landscape-480p"),
    pytest.param("1080p", muxed(PORTRAIT), "v1080", id="portrait-1080p"),
    pytest.param("720p", split(PORTRAIT), "v720+aud", id="portrait-separate-audio"),
    pytest.param("720p", muxed(ABOVE_CAP), "v1080", id="smallest-above-cap"),
    pytest.param("720p", split(ABOVE_CAP), "v1080+aud", id="smallest-above-cap-separate-audio"),
    pytest.param("720p", [AUDIO, video("v", None, None, acodec="none")], "v+aud", id="unknown-size"),
    pytest.param("720p", [video("dub", 1280, 720, language_preference=-10),
                          video("original", 854, 480, language_preference=10)], "original", id="original-language"),
])
def test_preset_selects_format(isolated_env, quality, formats, expected):
    assert selected(quality, formats) == expected
