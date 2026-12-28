"""Compatibility monkey-patches for yt-dlp, applied together by apply_ytdlp_patches.

The patch modules import patch_once from server/patches/once.py, never from this package,
which imports all of them.
"""

from server.patches.completeness import apply_completeness_checks
from server.patches.decode import apply_decode_check
from server.patches.extensions import patch_determine_ext
from server.patches.ffmpeg_guard import apply_ffmpeg_guard
from server.patches.fragments import patch_fragment_output, patch_fragment_resume_point
from server.patches.hls import patch_hls_live_warning
from server.patches.http import (
    patch_failed_responses,
    patch_http_headers,
    patch_interrupted_reads,
    patch_redirected_fetch_site,
    patch_request_gate,
    patch_shared_request_headers,
)
from server.patches.once import patch_once
from server.patches.playable import apply_length_checks
from server.patches.progress import apply_ffmpeg_progress
from server.patches.stream_guard import apply_stream_guard


def apply_ytdlp_patches() -> None:
    """
    Applies compatibility monkey-patches to yt-dlp.

    1. Smart extension detection:
       Addresses false positive '_UnsafeExtensionError: unsafe file extension: php'
       when accessing streaming gateway endpoints (e.g., /remote_control.php?file=xxx.mp4&token=yyy,
       common in KVS and tube CDN architectures).
       Maintains full CVE-2024-38519 / GHSA-79w7-vh3h-8g4j security guarantees:
       files are strictly saved as valid media files (e.g. .mp4), never as executable scripts.

    2. HTTP media headers:
       Treat an empty Accept-Language override as omission after all yt-dlp defaults
       are merged, send the Sec-Fetch-Site a browser would, also after a redirect (see
       patch_redirected_fetch_site), and report redacted manifest requests and HTTP failures,
       with the names and remaining lifetimes (never the values) of the cookies each request
       sends.

    3. Request gate:
       Every request a YoutubeDL sends (extraction, manifests, fragments, files) first
       passes the RequestGate in its params, which paces requests to a host and holds them
       while the host cools down after an HTTP 429 (see server/ratelimit.py).

    4. Fragment resume point:
       With parallel fragment downloads, the resume point yt-dlp saves after each appended
       fragment no longer runs ahead of the fragments actually written (see
       patch_fragment_resume_point).

    5. Fragment output file:
       A parallel fragment worker that gives up no longer closes the file the main thread
       is still appending earlier fragments to, and an append whose write fails no longer
       saves its fragment as the resume point. The resume point also records the partial
       file's size, and a resumed download first cuts the file back to it (see
       patch_fragment_output).

    6. HLS livestream warning:
       yt-dlp's "Live HLS streams are not supported" warning is dropped for playlists that
       are marked as complete (see patch_hls_live_warning).

    7. Stream guard:
       A partial file is only continued from the stream it came from, and a text reply to a
       fragment request is retried instead of saved as media (see server/patches/stream_guard.py).

    8. Completeness:
       A transfer that ended early is noticed even when the server stated no length, and a
       fragment whose server ignored its byte range fails. So does an MP4 file the site has
       not finished, whose index or media is missing or cut off (see server/patches/completeness.py).

    9. ffmpeg downloads:
       A playlist that only lacks its end marker is not treated as live, and a download fails
       when ffmpeg skipped segments of it (see server/patches/ffmpeg_guard.py).

    10. Failed requests:
       The response to a request that failed with an HTTP error is closed before the retry
       (see patch_failed_responses).

    11. Interrupted reads:
       Data that arrived before a connection dropped is kept, so the retry continues after it
       (see patch_interrupted_reads).

    12. Request headers:
       Each request gets its own headers, so a file or fragment that was complete when its
       download stopped can be resumed (see patch_shared_request_headers).

    13. Playable length:
       The packets of a finished download are counted before and after ffmpeg merges or
       converts it, as neither a file's header nor ffmpeg shows that media is missing
       (see server/patches/playable.py).

    14. Damaged data:
       When the user turned the full check on, a finished download is decoded, as neither its
       packets nor ffmpeg's exit code show that the data in it is damaged (see
       server/patches/decode.py).

    15. ffmpeg progress:
       While ffmpeg merges, converts or remuxes a finished download, it reports how far it is
       (see server/patches/progress.py).
    """
    patch_determine_ext()
    patch_http_headers()
    patch_redirected_fetch_site()
    patch_request_gate()
    patch_fragment_resume_point()
    patch_fragment_output()
    patch_hls_live_warning()
    patch_failed_responses()
    patch_interrupted_reads()
    patch_shared_request_headers()
    # After the other fragment patches: these wrap them.
    patch_once(apply_completeness_checks)()
    patch_once(apply_stream_guard)()
    patch_once(apply_ffmpeg_guard)()
    # Before the length checks, whose wrapper around ffmpeg also reads the result.
    patch_once(apply_ffmpeg_progress)()
    patch_once(apply_length_checks)()
    # Last: the length checks are quick and can fail the download, so they run before this one.
    patch_once(apply_decode_check)()
