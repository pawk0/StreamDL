"""yt-dlp patch that finds the media extension of script URLs (applied by server/patches/__init__.py)."""

import logging
import sys
import urllib.parse
from collections.abc import Callable
from typing import Any, cast

import yt_dlp
import yt_dlp.utils
import yt_dlp.utils._utils

logger = logging.getLogger("video_dl.patches")

UNSAFE_SCRIPT_EXTS = frozenset([
    "php", "asp", "aspx", "jsp", "cgi", "cfm", "pl", "py",
    "html", "htm", "shtml", "action", "do", "js", "css"
])

# Query parameters that commonly hold a media file name, in the order they are checked.
_MEDIA_QUERY_PARAMS = ("file", "filename", "video", "url", "f", "src", "path", "media", "stream")


def _media_ext_from_query(url: str, determine_ext: Callable[..., str | None]) -> str | None:
    """The media extension a script URL's query parameters name (get.php?file=clip.mp4), or None."""
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        # Parameters that usually hold the media file first, then any other.
        values = [value for name in _MEDIA_QUERY_PARAMS for value in params.get(name, [])]
        values += [value for group in params.values() for value in group]
        for value in values:
            ext = determine_ext(value, default_ext=None)
            if ext and ext.lower() in yt_dlp.utils.KNOWN_EXTENSIONS:
                return ext
    except (ValueError, TypeError, AttributeError) as e:
        logger.debug("Failed to inspect query parameters for extension: %s", e)
    return None


def patch_determine_ext() -> None:
    """Take a script URL's media extension from its query instead of rejecting it as unsafe.

    Not a patch_once: each call also rebinds modules loaded since the last one. It always
    builds on yt-dlp's own function, which the first call keeps as _orig_determine_ext.
    """
    # Private names and the replaced function's type are missing from the third-party type stubs.
    utils = cast(Any, yt_dlp.utils)
    original = getattr(utils, "_orig_determine_ext", None)
    if original is None:
        original = utils._orig_determine_ext = utils.determine_ext

    allowed_exts = getattr(utils._utils._UnsafeExtensionError, "ALLOWED_EXTENSIONS", None)
    if not allowed_exts:
        # Without the allowlist every extension would look unsafe and plain .mp4/.m3u8
        # URLs would lose their extension. Stock determine_ext is the safer fallback.
        logger.error(
            "yt-dlp no longer exposes _UnsafeExtensionError.ALLOWED_EXTENSIONS; "
            "smart extension detection is disabled and script-gateway URLs "
            "(e.g. remote_control.php?file=x.mp4) may fail with unsafe-extension errors."
        )
        return

    def smart_determine_ext(url: str | None, default_ext: str | None = "unknown_video") -> str | None:
        if not url:
            return default_ext
        ext = original(url, default_ext=None)
        if ext and ext.lower() in allowed_exts and ext.lower() not in UNSAFE_SCRIPT_EXTS:
            return ext
        # default_ext (e.g. None) lets GenericIE fall back to urlhandle_detect_ext / Content-Type.
        return _media_ext_from_query(url, original) or default_ext

    cast(Any, smart_determine_ext)._video_dl_patched = True
    utils.determine_ext = utils._utils.determine_ext = smart_determine_ext

    # Rebind modules that imported yt-dlp's determine_ext (or an earlier patched copy);
    # unrelated functions that merely share the name are left alone.
    for mod in list(sys.modules.values()):
        current = getattr(mod, "determine_ext", None) if mod else None
        if current is original or getattr(current, "_video_dl_patched", False):
            try:
                cast(Any, mod).determine_ext = smart_determine_ext
            except (AttributeError, TypeError) as mod_err:
                logger.debug("Could not patch determine_ext on module %s: %s", getattr(mod, "__name__", mod), mod_err)
