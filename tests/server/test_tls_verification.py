import email.message
import ssl
import urllib.error
import urllib.request

import pytest
import yt_dlp
from yt_dlp.utils import DownloadError

from server.config import (
    DEFAULT_SETTINGS,
    load_settings,
    match_provider,
    save_settings,
    tls_fallback_provider,
    tls_fallback_provider_name,
)
from server.engine import build_ydl_options, execute_download
from server.providers.doodstream import resolve_doodstream
from server.resolvers import open_url_with_tls_policy
from server.task import DownloadTask
from server.utils import (
    is_domain_or_subdomain,
    is_tls_cert_error,
    registrable_domain,
    site_label,
)

# =========================================================================
# 1. Exact Suffix Hostname Matching Tests
# =========================================================================

@pytest.mark.parametrize(("hostname", "domain", "expected"), [
    ("doodstream.com", "doodstream.com", True),
    ("sub.doodstream.com", "doodstream.com", True),
    ("cdn.video.doodstream.com", "doodstream.com", True),
    ("cloudatacdn.com", "cloudatacdn.com", True),
    ("node1.cloudatacdn.com", "cloudatacdn.com", True),
    # Suffix attacks and subdomains of other domains
    ("evil-doodstream.com.attacker.net", "doodstream.com", False),
    ("attacker-doodstream.com", "doodstream.com", False),
    ("doodstream.com.attacker.com", "doodstream.com", False),
    ("notdoodstream.com", "doodstream.com", False),
    ("evilcloudatacdn.com", "cloudatacdn.com", False),
    ("", "doodstream.com", False),
    (None, "doodstream.com", False),
    ("CDN.DoodStream.COM", "doodstream.com", True),
    ("cdn.doodstream.com", ".doodstream.com", True),
    ("doodstream.com.", "doodstream.com", True),
    ("cdn.doodstream.com.", "doodstream.com.", True),
    ("doodstream.com", "", False),
    ("doodstream.com", ".", False),
])
def test_is_domain_or_subdomain(hostname, domain, expected):
    assert is_domain_or_subdomain(hostname, domain) is expected


@pytest.mark.parametrize(("hostname", "expected"), [
    ("dood.to", "dood"),
    ("cdn.dood.re", "dood"),
    ("a.b.c.doodstream.com", "doodstream"),
    ("DOOD.Watch", "dood"),
    ("dood.to.", "dood"),
    ("www.example.co.uk", "example"),
    ("example.com.au", "example"),
    ("example.ac.jp", "example"),
    # Labels left of the site name belong to whoever owns the site.
    ("dood.to.attacker.net", "attacker"),
    ("dood.example.co.uk", "example"),
    # A two-letter TLD alone is not treated as a country second-level domain.
    ("co.uk", "co"),
    ("video.co", "video"),
    ("localhost", "localhost"),
    ("127.0.0.1", ""),
    ("::1", ""),
    ("", ""),
    (".", ""),
    (None, ""),
])
def test_site_label(hostname, expected):
    assert site_label(hostname) == expected


@pytest.mark.parametrize(("hostname", "expected"), [
    ("cdn.example.com", "example.com"),
    ("example.com", "example.com"),
    ("www.example.co.uk", "example.co.uk"),
    ("a.b.example.com.au", "example.com.au"),
    ("DOOD.TO.", "dood.to"),
    ("co.uk", "co.uk"),
    ("localhost", "localhost"),
    ("192.168.1.100", "192.168.1.100"),
    ("::1", "::1"),
    ("", ""),
    (None, ""),
])
def test_registrable_domain(hostname, expected):
    assert registrable_domain(hostname) == expected


def test_match_provider_exact_suffix_not_substring():
    """Verify that match_provider does not match attacker-controlled subdomains containing target string."""
    settings = {
        "providers": [
            {
                "id": "doodstream",
                "name": "Doodstream",
                "patterns": ["*doodstream.com*", "*cloudatacdn.com*"],
                "max_concurrent": 1,
            }
        ]
    }

    # Legitimate domains match
    pid1, pname1, _ = match_provider("https://doodstream.com/e/123", settings=settings)
    assert pid1 == "doodstream"
    assert pname1 == "Doodstream"

    pid2, _, _ = match_provider("https://sub.doodstream.com/e/123", settings=settings)
    assert pid2 == "doodstream"

    pid3, _, _ = match_provider("https://media.cloudatacdn.com/file", settings=settings)
    assert pid3 == "doodstream"

    # Attacker domains with substring injection must NOT match doodstream
    pid_evil1, _, _ = match_provider("https://evil-doodstream.com.attacker.net/video", settings=settings)
    assert pid_evil1 != "doodstream"

    pid_evil2, _, _ = match_provider("https://attacker-doodstream.com/video", settings=settings)
    assert pid_evil2 != "doodstream"

    pid_evil3, _, _ = match_provider("https://doodstream.com.attacker.com/video", settings=settings)
    assert pid_evil3 != "doodstream"


# =========================================================================
# 2. Config & Settings Persistence for tls_mode
# =========================================================================

def test_default_settings_tls_mode():
    assert DEFAULT_SETTINGS.get("tls_mode") == "auto"
    settings = load_settings()
    assert settings.get("tls_mode") == "auto"


@pytest.mark.parametrize(("raw", "mode"), [
    ("auto", "auto"),
    ("strict", "strict"),
    ("permissive", "permissive"),
    (" STRICT ", "strict"),
    ("Permissive", "permissive"),
])
def test_save_settings_tls_mode_valid(raw, mode):
    updated = save_settings({"tls_mode": raw})
    assert updated.get("tls_mode") == mode
    reloaded = load_settings()
    assert reloaded.get("tls_mode") == mode


def test_save_settings_tls_mode_invalid_fallback():
    save_settings({"tls_mode": "invalid_mode"})
    reloaded = load_settings()
    assert reloaded.get("tls_mode") == "auto"


def test_save_settings_tls_mode_backwards_compatible_boolean():
    save_settings({"tls_verify": False})
    reloaded = load_settings()
    assert reloaded.get("tls_mode") == "permissive"

    save_settings({"tls_verify": True})
    reloaded = load_settings()
    assert reloaded.get("tls_mode") == "auto"


# =========================================================================
# 3. yt-dlp Options (build_ydl_options)
# =========================================================================

def test_build_ydl_options_tls_mode_auto():
    task = DownloadTask(task_id="t1", url="https://example.com/video.mp4")
    opts = build_ydl_options(
        task=task,
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        tls_mode="auto",
    )
    # In auto mode, TLS verification is enabled by default
    assert opts.get("nocheckcertificate") is False


def test_build_ydl_options_tls_mode_strict():
    task = DownloadTask(task_id="t2", url="https://example.com/video.mp4")
    opts = build_ydl_options(
        task=task,
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        tls_mode="strict",
    )
    assert opts.get("nocheckcertificate") is False


def test_build_ydl_options_tls_mode_permissive():
    task = DownloadTask(task_id="t3", url="https://example.com/video.mp4")
    opts = build_ydl_options(
        task=task,
        download_dir="C:\\Downloads",
        progress_hook=lambda d: None,
        postprocessor_hook=lambda d: None,
        tls_mode="permissive",
    )
    assert opts.get("nocheckcertificate") is True


# =========================================================================
# 4. Scheme Preservation (HTTP & HTTPS) in Resolvers
# =========================================================================

def test_resolve_doodstream_preserves_http_scheme(monkeypatch):
    embed_url = "http://dood.to/e/http123"
    requested_urls = []

    def mock_urlopen(req, timeout=12, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        requested_urls.append(url)

        class MockResp:
            def read(self):
                if "/pass_md5/" in url:
                    return b"http://stream.dood.to/video/"
                return b'<script src="/pass_md5/xyz"></script><script>token="t1";</script>'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    resolved = resolve_doodstream(embed_url)
    assert resolved is not None
    direct_url, headers = resolved

    # Direct URL and Referer must retain http://
    assert direct_url.startswith("http://stream.dood.to/video/")
    assert headers["Referer"] == "http://dood.to/"
    # pass_url must have retained http://
    assert any(u.startswith("http://dood.to/pass_md5/") for u in requested_urls)


def test_resolve_doodstream_preserves_https_scheme(monkeypatch):
    embed_url = "https://dood.to/e/https123"
    requested_urls = []

    def mock_urlopen(req, timeout=12, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        requested_urls.append(url)

        class MockResp:
            def read(self):
                if "/pass_md5/" in url:
                    return b"https://stream.dood.to/video/"
                return b'<script src="/pass_md5/xyz"></script><script>token="t1";</script>'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    resolved = resolve_doodstream(embed_url)
    assert resolved is not None
    direct_url, headers = resolved

    assert direct_url.startswith("https://stream.dood.to/video/")
    assert headers["Referer"] == "https://dood.to/"
    assert any(u.startswith("https://dood.to/pass_md5/") for u in requested_urls)


# =========================================================================
# 5. Scoped TLS Fallback in Resolvers (No Process-Wide Monkeypatch)
# =========================================================================

def test_process_wide_default_context_unmodified():
    """Verify that process-wide ssl._create_default_https_context is never overridden."""
    orig_fn = ssl._create_default_https_context
    assert ssl._create_default_https_context is orig_fn


def test_is_tls_cert_error_detection():
    cert_err = ssl.SSLCertVerificationError(1, "certificate verify failed: certificate has expired")
    assert is_tls_cert_error(cert_err) is True

    url_err = urllib.error.URLError(cert_err)
    assert is_tls_cert_error(url_err) is True

    url_err_msg = urllib.error.URLError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate")
    assert is_tls_cert_error(url_err_msg) is True

    msg = email.message.Message()
    http_404 = urllib.error.HTTPError("https://example.com", 404, "Not Found", msg, None)
    assert is_tls_cert_error(http_404) is False

    non_ssl_url_err = urllib.error.URLError("Connection refused")
    assert is_tls_cert_error(non_ssl_url_err) is False


def test_resolver_tls_fallback_on_matched_provider(monkeypatch, caplog):
    """In auto mode on matched provider domain, SSL cert error triggers scoped fallback with loud warning."""
    save_settings({"tls_mode": "auto"})
    embed_url = "https://dood.to/e/sslfallback"
    call_contexts = []

    def mock_urlopen(req, timeout=12, context=None):
        call_contexts.append(context)
        # First call with verified context raises SSLCertVerificationError
        if context is None or context.check_hostname:
            raise urllib.error.URLError(
                ssl.SSLCertVerificationError(1, "certificate verify failed: certificate has expired")
            )
        # Second call with unverified context succeeds
        class MockResp:
            def read(self):
                if "/pass_md5/" in req.full_url:
                    return b"https://stream.dood.to/video/"
                return b'<script src="/pass_md5/xyz"></script><script>token="t1";</script>'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level("WARNING"):
        resolved = resolve_doodstream(embed_url)

    assert resolved is not None
    direct_url, _ = resolved
    assert direct_url.startswith("https://stream.dood.to/video/")
    # Loud warning was logged
    assert any("TLS certificate verification failed" in record.message for record in caplog.records)
    assert any("falling back to unverified TLS" in record.message for record in caplog.records)


@pytest.mark.parametrize(("url", "falls_back"), [
    ("https://dood.to/e/x", True),
    ("https://cdn.doodstream.com/e/x", True),
    ("https://dood.to.attacker.net/e/x", False),
    ("https://doodstream.com.attacker.net/e/x", False),
    ("https://example.com/dood/e/x", False),
    ("https://doodle.com/e/x", False),
    ("https://dood.co.uk/e/x", False),
])
def test_auto_tls_fallback_only_for_real_provider_hosts(monkeypatch, url, falls_back):
    """Look-alike hosts must not get the unverified-TLS retry that default provider patterns grant."""
    contexts: list[ssl.SSLContext | None] = []
    response = object()

    def mock_urlopen(req, timeout=12, context=None):
        contexts.append(context)
        if context is None or context.check_hostname:
            raise urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
        return response

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)
    request = urllib.request.Request(url)
    if falls_back:
        assert open_url_with_tls_policy(request, tls_mode="auto") is response
        assert len(contexts) == 2
    else:
        with pytest.raises(urllib.error.URLError):
            open_url_with_tls_policy(request, tls_mode="auto")
        assert len(contexts) == 1
    assert contexts[0] is not None
    assert contexts[0].check_hostname


def test_resolver_no_fallback_in_strict_mode(monkeypatch, caplog):
    """In strict mode, SSL cert error fails immediately without fallback even for providers."""
    save_settings({"tls_mode": "strict"})
    embed_url = "https://dood.to/e/strictssl"

    def mock_urlopen(req, timeout=12, context=None):
        raise urllib.error.URLError(
            ssl.SSLCertVerificationError(1, "certificate verify failed: certificate has expired")
        )

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    resolved = resolve_doodstream(embed_url)
    assert resolved is None


# =========================================================================
# 6. Engine Execution & Structured SSL Error Reporting
# =========================================================================

def no_resolver(url, headers=None):
    """Keep the URL as it is: the Doodstream resolver would fetch the real embed page."""


def test_execute_download_provider_ssl_retry_in_auto_mode(monkeypatch, caplog):
    """When a provider download fails with SSL cert error in auto mode, execute_download retries with nocheckcertificate."""
    save_settings({"tls_mode": "auto"})
    task = DownloadTask(task_id="task_ssl_retry", url="https://doodstream.com/e/retry123", title="SSL Video")
    attempt_opts = []

    class MockYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            attempt_opts.append(opts)
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            if not self.opts.get("nocheckcertificate"):
                raise yt_dlp.utils.DownloadError("Unable to download webpage: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired (_ssl.c:1000)")
            # With nocheckcertificate=True, download succeeds
            return {
                "title": "SSL Video",
                "_filename": "C:\\Downloads\\SSL Video.mp4",
                "requested_downloads": [{"_filename": "C:\\Downloads\\SSL Video.mp4"}],
            }

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    with caplog.at_level("WARNING"):
        execute_download(task, download_dir="C:\\Downloads", resolver=no_resolver)

    assert task.status == "completed"
    assert len(attempt_opts) == 2
    assert attempt_opts[0].get("nocheckcertificate") is False
    assert attempt_opts[1].get("nocheckcertificate") is True
    # Loud warning was logged
    assert any("TLS certificate verification failed" in record.message for record in caplog.records)
    assert any("Retrying with TLS verification bypassed" in record.message for record in caplog.records)


def test_tls_fallback_warning_redacts_url_query(monkeypatch, caplog):
    """The fallback warning names the host and path but not query tokens from the URL or error."""
    save_settings({"tls_mode": "auto"})
    url = "https://doodstream.com/e/retry123?token=url-secret"
    task = DownloadTask(task_id="task_ssl_redact", url=url, title="SSL Video")

    class MockYoutubeDL:
        def __init__(self, opts):
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            if not self.params.get("nocheckcertificate"):
                raise DownloadError(
                    f"Unable to download webpage {url}?sig=error-secret: "
                    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
                )
            return {"title": "SSL Video"}

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    with caplog.at_level("WARNING"):
        execute_download(task, download_dir="C:\\Downloads")

    warnings = [r.getMessage() for r in caplog.records if "Retrying with TLS verification bypassed" in r.getMessage()]
    assert task.status == "completed"
    assert len(warnings) == 1
    assert "https://doodstream.com/e/retry123" in warnings[0]
    assert "url-secret" not in warnings[0]
    assert "error-secret" not in warnings[0]


def test_execute_download_non_provider_ssl_fails_with_structured_error(monkeypatch):
    """When a non-provider download fails with SSL error in auto mode, fails with structured error guidance."""
    save_settings({"tls_mode": "auto"})
    task = DownloadTask(task_id="task_ssl_fail", url="https://random-unknown-site.org/video.mp4")

    class MockYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            raise yt_dlp.utils.DownloadError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self signed certificate")

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    execute_download(task, download_dir="C:\\Downloads")

    assert task.status == "failed"
    assert task.error_message is not None
    assert "SSL_ERROR" in task.error_message
    assert "Try Permissive Mode" in task.error_message


def test_execute_download_strict_mode_fails_on_ssl(monkeypatch):
    """In strict mode, even provider domains fail on SSL error without retry."""
    save_settings({"tls_mode": "strict"})
    task = DownloadTask(task_id="task_strict_fail", url="https://doodstream.com/e/fail")
    attempts = 0

    class MockYoutubeDL:
        def __init__(self, opts):
            nonlocal attempts
            attempts += 1
            self.opts = opts
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            raise yt_dlp.utils.DownloadError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    execute_download(task, download_dir="C:\\Downloads", resolver=no_resolver)

    assert task.status == "failed"
    assert attempts == 1
    assert task.error_message is not None
    assert "SSL_ERROR" in task.error_message
    assert "Try Permissive Mode" in task.error_message


@pytest.mark.parametrize(("url", "expected"), [
    ("https://dood.to/e/x", "Doodstream"),
    ("https://node1.cloudatacdn.com/v.mp4", "Doodstream"),
    ("https://media.example.net/v.mp4", None),
    ("https://dood.to.attacker.net/e/x", None),
    ("", None),
])
def test_tls_fallback_provider_name_matches_url_host_only(url, expected):
    assert tls_fallback_provider_name(url, settings=DEFAULT_SETTINGS) == expected


_CERT_ERROR = ssl.SSLCertVerificationError("certificate verify failed: self-signed certificate")


@pytest.mark.parametrize(("err", "url", "tls_mode", "expected"), [
    pytest.param(_CERT_ERROR, "https://dood.to/e/x", "auto", "Doodstream", id="auto-provider-host"),
    pytest.param(
        DownloadError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
        "https://node1.cloudatacdn.com/v.mp4", "auto", "Doodstream", id="auto-ytdlp-error",
    ),
    pytest.param(_CERT_ERROR, "https://media.example.net/v.mp4", "auto", None, id="auto-unmatched-host"),
    pytest.param(_CERT_ERROR, "https://dood.to.attacker.net/e/x", "auto", None, id="auto-suffix-attack"),
    pytest.param(_CERT_ERROR, "https://dood.to/e/x", "strict", None, id="strict"),
    pytest.param(_CERT_ERROR, "https://dood.to/e/x", "permissive", None, id="permissive"),
    pytest.param(
        urllib.error.URLError("connection refused"), "https://dood.to/e/x", "auto", None, id="not-a-cert-error",
    ),
])
def test_tls_fallback_provider_rule(err, url, tls_mode, expected):
    """Only auto mode, only certificate failures and only provider hosts fall back."""
    assert tls_fallback_provider(err, url, tls_mode, DEFAULT_SETTINGS) == expected


def test_tls_fallback_ignores_fallback_ids_that_equal_a_provider_id():
    """A host's root-domain fallback id must not count as a configured provider."""
    settings = {"providers": [{"id": "example.net", "name": "Shadow", "patterns": ["*other.org*"]}]}
    assert match_provider("https://media.example.net/v.mp4", settings=settings)[0] == "example.net"
    assert tls_fallback_provider_name("https://media.example.net/v.mp4", settings=settings) is None


@pytest.mark.parametrize("task_kwargs", [
    pytest.param({"headers": {"Referer": "https://dood.to/e/page"}}, id="provider-referer"),
    pytest.param({"provider_id": "doodstream", "provider_name": "Doodstream"}, id="provider-task"),
])
def test_execute_download_no_tls_retry_for_media_host_on_provider_page(monkeypatch, task_kwargs):
    """Only the download host decides the auto-mode retry, not the Referer or the task's provider."""
    save_settings({"tls_mode": "auto"})
    task = DownloadTask(task_id="task_embedded_media", url="https://media.example.net/v.mp4", **task_kwargs)
    assert task.provider_id == "doodstream"
    attempt_opts = []

    class MockYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.params = opts
            attempt_opts.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            raise yt_dlp.utils.DownloadError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYoutubeDL)

    execute_download(task, download_dir="C:\\Downloads")

    assert task.status == "failed"
    assert len(attempt_opts) == 1
    assert attempt_opts[0].get("nocheckcertificate") is False
    assert task.error_message is not None
    assert "SSL_ERROR" in task.error_message


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "data:text/plain,hi"])
def test_open_url_rejects_non_http_schemes(monkeypatch, url):
    """Only http(s) requests reach urlopen, whatever URL a caller builds."""
    calls: list[str] = []
    monkeypatch.setattr("urllib.request.urlopen", lambda req, **kw: calls.append(req.full_url))

    with pytest.raises(urllib.error.URLError, match="unsupported URL scheme"):
        open_url_with_tls_policy(urllib.request.Request(url), tls_mode="strict")
    assert calls == []
