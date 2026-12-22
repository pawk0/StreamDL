"""Applies each yt-dlp monkey-patch at most once per process."""

from collections.abc import Callable
from functools import wraps
from typing import Any, cast

import yt_dlp

# Kept on yt-dlp, whose classes hold the patches, so a second copy of a patch module sees them too.
_APPLIED_ATTR = "_video_dl_applied_patches"


def patch_once(patch: Callable[[], None]) -> Callable[[], None]:
    """Make later calls of `patch` do nothing once it has succeeded.

    A patch wraps whatever method it finds, so applying it again would wrap its own wrapper.
    Patches are told apart by name, not by marking the methods they replace: several patches
    can wrap the same method.
    """
    key = f"{patch.__module__}.{patch.__qualname__}"

    @wraps(patch)
    def apply() -> None:
        target = cast(Any, yt_dlp)
        applied: set[str] | None = getattr(target, _APPLIED_ATTR, None)
        if applied is None:
            applied = set()
            setattr(target, _APPLIED_ATTR, applied)
        if key not in applied:
            patch()
            applied.add(key)

    return apply
