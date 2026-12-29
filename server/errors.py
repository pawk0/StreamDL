"""Tells what kind of failure an error is, also when yt-dlp has wrapped the original error.

Imports nothing else from the server, so every module can use it, the yt-dlp patches included.
"""

import errno
import ssl
import urllib.error
from collections.abc import Iterator

from yt_dlp.networking.exceptions import HTTPError, SSLError, TransportError
from yt_dlp.utils import ContentTooShortError, DownloadError

# Set on an HTTPError whose request was redirected to a different path before it failed
# (by patch_http_headers in server/patches/http.py).
REDIRECTED_ATTR = "_video_dl_redirected"

_DISK_FULL_ERRNOS = frozenset(
    code for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if code is not None
)
_DISK_FULL_MARKERS = (
    "no space left on device",
    "there is not enough space on the disk",
    "disk quota exceeded",
)

# Messages that name a certificate verification failure in any error.
_CERT_FAILURE_MARKERS = (
    "certificate verify failed",
    "certificate_verify_failed",
    "ssl: certificate",
    "certificateverifyerror",
)
# Certificate problems recognized only in errors already known to come from TLS or a URL fetch.
_CERT_DETAIL_MARKERS = ("self signed", "self-signed", "expired", "hostname mismatch")


class InsufficientDiskSpaceError(Exception):
    """The download folder lacks the free space a download needs."""


def _mentions_any(err: object, markers: tuple[str, ...]) -> bool:
    text = str(err).lower()
    return any(marker in text for marker in markers)


def error_chain(err: BaseException | None) -> Iterator[BaseException]:
    """`err` and the errors it wraps: yt-dlp's DownloadError.exc_info, then __cause__/__context__."""
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        yield err
        exc_info = getattr(err, "exc_info", None)
        wrapped = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
        err = wrapped if isinstance(wrapped, BaseException) else (err.__cause__ or err.__context__)


def is_caused_by(err: BaseException, reason: type[BaseException]) -> bool:
    """Whether `err` is or wraps a `reason`. Its type tells, not its text: errors can quote a server's reply."""
    return any(isinstance(e, reason) for e in error_chain(err))


def find_space_error(err: BaseException | None) -> InsufficientDiskSpaceError | None:
    """The InsufficientDiskSpaceError behind `err`, if any (yt-dlp may wrap hook errors)."""
    return next((e for e in error_chain(err) if isinstance(e, InsufficientDiskSpaceError)), None)


def is_disk_full_error(err: BaseException | None) -> bool:
    """True when `err` (or an error it wraps) reports a full disk or exhausted quota."""
    for e in error_chain(err):
        if isinstance(e, OSError) and e.errno in _DISK_FULL_ERRNOS:
            return True
        if _mentions_any(e, _DISK_FULL_MARKERS):
            return True
    return False


def find_server_error(err: BaseException) -> HTTPError | None:
    """The HTTP 5xx response behind `err`, if any (yt-dlp wraps it in a DownloadError)."""
    return next((e for e in error_chain(err) if isinstance(e, HTTPError) and 500 <= e.status < 600), None)


def find_refused_redirect(err: BaseException) -> HTTPError | None:
    """The HTTP 4xx error behind `err` that came from a different address than the one requested.

    Sites answer an expired or refused stream link this way, with a redirect to a placeholder.
    An HTTP 429 is left out: it asks to slow down and says nothing about the link.
    """
    return next((
        e for e in error_chain(err)
        if isinstance(e, HTTPError) and 400 <= e.status < 500 and e.status != 429
        and getattr(e, REDIRECTED_ATTR, False)
    ), None)


def is_tls_cert_error(err: BaseException | None) -> bool:
    """Checks whether an exception represents an SSL/TLS certificate verification failure."""
    if err is None:
        return False
    if isinstance(err, ssl.SSLCertVerificationError):
        return True
    if isinstance(err, urllib.error.URLError):
        if isinstance(err.reason, BaseException) and is_tls_cert_error(err.reason):
            return True
        if _mentions_any(err.reason, _CERT_FAILURE_MARKERS + _CERT_DETAIL_MARKERS):
            return True
    if isinstance(err, ssl.SSLError) and _mentions_any(err, ("certificate", *_CERT_DETAIL_MARKERS)):
        return True
    return _mentions_any(err, _CERT_FAILURE_MARKERS)


def is_resumable_transfer_error(err: BaseException) -> bool:
    """True when yt-dlp gave up on a dropped or truncated transfer that a fresh run could resume.

    yt-dlp's retry budget is shared by the whole download and never resets on progress,
    so servers that drop connections every few hundred KB exhaust it on large files.
    """
    if not isinstance(err, DownloadError):
        return False
    cause = err.exc_info[1] if err.exc_info else None
    # TLS failures go straight to the TLS-mode handling instead of another run.
    if isinstance(cause, SSLError) or is_tls_cert_error(err):
        return False
    if isinstance(cause, (ContentTooShortError, TransportError)):
        return True
    return "giving up after" in str(err).lower()
