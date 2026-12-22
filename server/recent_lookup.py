"""What a queued task's size lookup found, kept briefly for the download to start from.

The lookup resolves and extracts exactly as the download would, so a download that starts
soon after it need not ask the host again. Stream links expire, so a result is used at most
once and only for MAX_AGE_SECONDS; the engine looks everything up afresh when the host
refuses a link that came from one.
"""

import time
from dataclasses import dataclass, field
from typing import Any

from server.response_memo import ResponseMemo, adopt_memo, response_memo

MAX_AGE_SECONDS = 60.0


@dataclass(frozen=True)
class RecentLookup:
    """One extraction: the resolved URL and headers, yt-dlp's result and its session state."""

    url: str
    headers: dict[str, str]
    # The TLS mode the lookup ran under; a changed setting must not reuse its result.
    tls_mode: str
    info: dict[str, Any]
    # Cookies the host set while extracting may be needed to download.
    cookies: tuple[Any, ...]
    memo: ResponseMemo
    found_at: float = field(default_factory=time.monotonic)

    @classmethod
    def capture(cls, ydl: Any, url: str, headers: dict[str, str], tls_mode: str, info: dict[str, Any]) -> "RecentLookup":
        return cls(url, headers, tls_mode, info, tuple(ydl.cookiejar), response_memo(ydl))

    def expired(self) -> bool:
        return time.monotonic() - self.found_at > MAX_AGE_SECONDS

    def restore(self, ydl: Any) -> None:
        """Give `ydl` the cookies and playlists of the YoutubeDL that did the lookup."""
        for cookie in self.cookies:
            ydl.cookiejar.set_cookie(cookie)
        adopt_memo(ydl, self.memo)
