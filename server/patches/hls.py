"""yt-dlp patch for the livestream warning of its HLS downloader (applied by server/patches/__init__.py)."""

from functools import wraps
from typing import Any, cast

from yt_dlp.downloader.hls import HlsFD

from server.patches.once import patch_once

_HLS_LIVE_WARNING = "Live HLS streams are not supported by the native downloader"


@patch_once
def patch_hls_live_warning() -> None:
    """Drop yt-dlp's livestream warning for HLS playlists that cannot be live.

    yt-dlp guesses from the first segment's number: any playlist from its generic extractor
    whose EXT-X-MEDIA-SEQUENCE is not 0 gets the warning, though many finished videos start
    at 1. EXT-X-ENDLIST states that no segments will be added, so such a playlist is not
    live. Without that tag the stream may be live and the warning stays.
    """
    hls_type = cast(Any, HlsFD)
    original_download = hls_type.real_download

    @wraps(original_download)
    def real_download(self: Any, filename: str, info_dict: Any) -> Any:
        original_can_download = self.can_download
        original_warning = self.report_warning
        complete = False

        # real_download passes the playlist it fetched to can_download before it warns.
        def can_download(manifest: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal complete
            complete = any(line.strip() == "#EXT-X-ENDLIST" for line in manifest.splitlines())
            return original_can_download(manifest, *args, **kwargs)

        def report_warning(message: str, *args: Any, **kwargs: Any) -> None:
            if complete and message.startswith(_HLS_LIVE_WARNING):
                return
            original_warning(message, *args, **kwargs)

        self.can_download = can_download
        self.report_warning = report_warning
        try:
            return original_download(self, filename, info_dict)
        finally:
            self.can_download = original_can_download
            self.report_warning = original_warning

    hls_type.real_download = real_download
