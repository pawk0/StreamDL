import logging
import urllib.error
import urllib.request

import pytest

from server.engine import execute_download
from server.providers import (
    default_resolver_registry,
    register_resolver,
    resolve_url,
    unregister_resolver,
)
from server.providers.doodstream import (
    find_pass_md5_path,
    is_doodstream_embed_url,
    is_doodstream_url,
    resolve_doodstream,
)
from server.resolvers import (
    DEFAULT_RESOLVER_USER_AGENT,
    ResolvedStream,
    ResolverRegistry,
    StreamResolver,
)
from server.task import DownloadTask
from server.utils import is_valid_http_url
from tests.ydl_fakes import ReplaysExtraction


@pytest.fixture(autouse=True)
def reset_registry():
    """Ensure resolver registry is reset to its default state after each test."""
    yield
    default_resolver_registry.reset()


# =========================================================================
# 1. URL Validation Tests (SSRF & Scheme Defense)
# =========================================================================

@pytest.mark.parametrize(("url", "expected"), [
    ("http://example.com", True),
    ("https://example.com/video.mp4", True),
    ("https://dood.to/e/abcdef123456", True),
    ("https://stream.dood.to:8080/video/part", True),
    ("HTTPS://EXAMPLE.COM/video.mp4", True),
    ("https://", False),
    ("http:///video.mp4", False),
    ("file:///etc/passwd", False),
    ("javascript:alert(1)", False),
    ("ftp://files.example.com/movie.mp4", False),
    ("gopher://ancient.service/", False),
    ("data:text/html;base64,PHNjcmlwdD4=", False),
    ("/relative/path/pass_md5/xyz", False),
    ("", False),
    (None, False),
    (12345, False),
])
def test_is_valid_http_url(url, expected):
    assert is_valid_http_url(url) is expected


# =========================================================================
# 2. Provider Decoupling & Doodstream URL Detection
# =========================================================================

@pytest.mark.parametrize(("url", "expected"), [
    ("https://dood.to/e/abcd123", True),
    ("https://doodstream.com/d/xyz", True),
    ("https://dood.video/e/xyz", True),
    ("https://dood.re/e/xyz", True),
    ("https://dood.watch/e/xyz", True),
    ("https://cloudatacdn.com/video/123", True),
    ("https://node7.cloudatacdn.com/u/abc", True),
    ("https://cloudatacdn.com.attacker.net/video", False),
    ("https://evilcloudatacdn.com/video", False),
    ("https://notdood.com/e/xyz", False),
    ("https://youtube.com/watch?v=123", False),
    ("https://vimeo.com/123456", False),
    ("", False),
    (None, False),
])
def test_is_doodstream_url_provider_matching(url, expected):
    assert is_doodstream_url(url) is expected


def test_is_doodstream_url_dynamic_settings():
    """Verify is_doodstream_url respects custom patterns configured dynamically in settings."""
    custom_settings = {
        "providers": [
            {
                "id": "doodstream",
                "name": "Doodstream",
                "patterns": ["*custom-dood-mirror.org*"],
                "max_concurrent": 1,
            }
        ]
    }
    # Matches new custom mirror
    assert is_doodstream_url("https://custom-dood-mirror.org/e/123", settings=custom_settings) is True
    # Unlisted domain no longer matches
    assert is_doodstream_url("https://unlisted-domain.com/e/123", settings=custom_settings) is False


@pytest.mark.parametrize(
    "providers",
    [
        [],
        [{"id": "dood", "name": "Dood", "patterns": ["*dood.to*"], "max_concurrent": 1}],
        [{"id": "lulustream", "name": "LuluStream", "patterns": ["*lulu.st*"], "max_concurrent": 1}],
    ],
    ids=["deleted", "renamed", "only-other-provider"],
)
def test_is_doodstream_url_does_not_depend_on_provider_settings(providers):
    """Renaming or deleting the Doodstream provider in Settings must not turn off the resolver."""
    settings = {"providers": providers}
    assert is_doodstream_url("https://dood.to/e/abc", settings=settings) is True
    assert is_doodstream_url("https://node7.cloudatacdn.com/u/abc", settings=settings) is True
    assert is_doodstream_url("https://dood.to.attacker.net/e/abc", settings=settings) is False
    assert is_doodstream_embed_url("https://dood.to/e/abc", settings=settings) is True


@pytest.mark.parametrize(("url", "expected"), [
    ("https://dood.to/e/abcdef", True),
    ("https://dood.to/d/abcdef", True),
    ("https://dood.to/pass_md5/token123", False),
    ("https://stream.dood.to/video/abc?token=xyz", False),
    ("https://youtube.com/watch?v=123", False),
    ("", False),
    (None, False),
])
def test_is_doodstream_embed_url(url, expected):
    assert is_doodstream_embed_url(url) is expected


# The shape of a live player's pass_md5 path: /pass_md5/<id>-<n>-<n>-<timestamp>-<hash>/<token>.
REAL_PASS_PATH = "/pass_md5/123456789-101-202-1764460800-0123456789abcdef0123456789abcdef/abcdefghijklmnopqrstuvwx"


@pytest.mark.parametrize(("html", "expected"), [
    (f"$.get('{REAL_PASS_PATH}', function(data) {{ makePlay(); }});", REAL_PASS_PATH),
    (f'$.get( "{REAL_PASS_PATH}" , cb);', REAL_PASS_PATH),
    (f"<a href='/pass_md5/decoy'>x</a><script>$.get('{REAL_PASS_PATH}', cb);</script>", REAL_PASS_PATH),
    (f"var u = '{REAL_PASS_PATH}';", REAL_PASS_PATH),
    ('<script src="/pass_md5/xyz"></script>', "/pass_md5/xyz"),
    ("$.get('/pass_md5/abc-1/tok?x=1', cb);", "/pass_md5/abc-1/tok"),
    ("$.get('/pass_md5/abc-1/../../admin', cb);", "/pass_md5/abc-1"),
    ("<html>no player here</html>", None),
], ids=["get-call", "get-call-double-quotes", "get-call-beats-earlier-text", "bare-path",
        "single-segment", "stops-at-query", "stops-at-dot-segment", "none"])
def test_find_pass_md5_path(html, expected):
    assert find_pass_md5_path(html) == expected


# =========================================================================
# 3. Generic Resolver Registry & Plugin System
# =========================================================================

def test_custom_resolver_registration_and_resolution():
    registry = ResolverRegistry()

    def mock_matcher(url: str) -> bool:
        return "custom-video-hub.com" in url

    def mock_resolver(url: str, headers: dict[str, str] | None = None) -> tuple[str, dict[str, str]] | None:
        return f"{url}/direct_stream.mp4", {"X-Resolved-By": "MockHub"}

    registry.register("mockhub", mock_matcher, mock_resolver, priority=100)
    assert registry.resolve("https://other.com/watch") is None

    # A resolver may return a plain tuple; the registry names its fields.
    result = registry.resolve("https://custom-video-hub.com/watch?v=1")
    assert isinstance(result, ResolvedStream)
    assert result.url == "https://custom-video-hub.com/watch?v=1/direct_stream.mp4"
    assert result.headers["X-Resolved-By"] == "MockHub"


def test_malformed_resolver_result_falls_through(caplog):
    registry = ResolverRegistry()
    registry.register("broken", lambda url: True, lambda url, headers=None: ("https://a", {}, "extra"), priority=90)  # pyrefly: ignore [bad-argument-type] - deliberately malformed plugin result
    registry.register("working", lambda url: True, lambda url, headers=None: ("https://b", {}), priority=10)

    with caplog.at_level(logging.WARNING):
        assert registry.resolve("https://any-url.com") == ResolvedStream("https://b", {})
    assert "Resolver 'broken' error" in caplog.text


def test_resolver_priority_ordering():
    registry = ResolverRegistry()

    registry.register(
        "low_priority",
        lambda url: True,
        lambda url, headers=None: ("https://low.com/stream", {}),
        priority=10,
    )
    registry.register(
        "high_priority",
        lambda url: True,
        lambda url, headers=None: ("https://high.com/stream", {}),
        priority=90,
    )

    result = registry.resolve("https://any-url.com")
    assert result is not None
    assert result[0] == "https://high.com/stream"


def test_resolver_unregistration():
    registry = ResolverRegistry()
    registry.register("test_res", lambda url: True, lambda url, headers=None: ("https://test.com", {}))
    assert registry.resolve("https://test.com") is not None

    assert registry.unregister("test_res") is True
    assert registry.resolve("https://test.com") is None


def test_reset_restores_builtin_resolvers():
    builtin = StreamResolver("builtin", lambda url: True, lambda url, headers=None: ("https://builtin.com", {}))
    registry = ResolverRegistry([builtin])
    registry.register("extra", lambda url: True, lambda url, headers=None: ("https://extra.com", {}), priority=200)
    assert registry.unregister("builtin") is True

    registry.reset()

    # "extra" has the higher priority, so it would answer if it were still registered.
    assert registry.resolve("https://any-url.com") == ResolvedStream("https://builtin.com", {})
    assert registry.unregister("extra") is False
    assert ResolverRegistry().resolve("https://any-url.com") is None


def test_default_registry_has_doodstream(monkeypatch):
    stream = ResolvedStream("https://cdn.example.com/v.mp4", {})
    monkeypatch.setattr("server.providers.doodstream.resolve_doodstream", lambda url, headers=None: stream)
    assert default_resolver_registry.resolve("https://dood.to/e/abc") == stream
    assert default_resolver_registry.resolve("https://other.com/e/abc") is None


def test_global_registry_helpers():
    def dummy_matcher(url: str) -> bool:
        return "dummy-plugin.org" in url

    def dummy_resolver(url: str, headers: dict[str, str] | None = None) -> tuple[str, dict[str, str]] | None:
        return f"https://cdn.dummy-plugin.org/resolved_{url.split('/')[-1]}", {"X-Dummy": "True"}

    register_resolver("dummy_plugin", dummy_matcher, dummy_resolver, priority=50)

    res = resolve_url("https://dummy-plugin.org/item/42")
    assert res is not None
    assert res[0] == "https://cdn.dummy-plugin.org/resolved_42"
    assert res[1]["X-Dummy"] == "True"

    assert unregister_resolver("dummy_plugin") is True
    assert resolve_url("https://dummy-plugin.org/item/42") is None


# =========================================================================
# 4. User-Agent & Header Fidelity
# =========================================================================

def test_resolve_doodstream_custom_user_agent_propagation(monkeypatch):
    embed_url = "https://dood.to/e/testua123"
    captured_requests = []

    def mock_urlopen(req, timeout=12, context=None):
        captured_requests.append(req)

        class MockResp:
            def read(self):
                if "/pass_md5/" in req.full_url:
                    return b"https://stream.dood.to/video/"
                return (
                    b'<html><script src="/pass_md5/xyz"></script>'
                    b'<script>var token="tok123";</script></html>'
                )

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    custom_ua = "Mozilla/5.0 (Windows NT 10.0) CustomClient/3.0"
    resolved = resolve_doodstream(embed_url, custom_headers={"User-Agent": custom_ua, "X-Auth": "secret"})

    assert resolved is not None
    direct_url, headers = resolved
    assert direct_url.startswith("https://stream.dood.to/video/")
    assert headers["User-Agent"] == custom_ua
    assert headers["X-Auth"] == "secret"
    assert headers["Referer"] == "https://dood.to/"

    # Verify both requests used caller's User-Agent
    assert len(captured_requests) == 2
    for r in captured_requests:
        assert r.get_header("User-agent") == custom_ua


def test_resolve_doodstream_requests_full_pass_md5_path(monkeypatch):
    """A live player's two-segment pass_md5 path is requested whole; a truncated one answers 404."""
    token = REAL_PASS_PATH.rsplit("/", 1)[1]
    html = (
        f"<script>$.get('{REAL_PASS_PATH}', function(data) {{ makePlay(); }});</script>"
        f"<script>var t = 'token={token}&expiry=';</script>"
    ).encode()
    requested = []

    def mock_urlopen(req, timeout=12, context=None):
        requested.append(req.full_url)
        if "/pass_md5/" in req.full_url and not req.full_url.endswith(REAL_PASS_PATH):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)  # pyrefly: ignore [bad-argument-type] - mock HTTPError

        class MockResp:
            def read(self):
                return b"https://rs1.cloudatacdn.com/abc/" if "/pass_md5/" in req.full_url else html

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    resolved = resolve_doodstream("https://playmogo.com/d/abc123")

    assert requested == ["https://playmogo.com/e/abc123", f"https://playmogo.com{REAL_PASS_PATH}"]
    assert resolved is not None
    assert resolved.url.startswith("https://rs1.cloudatacdn.com/abc/")
    assert f"?token={token}&expiry=" in resolved.url


def test_resolve_doodstream_case_insensitive_user_agent(monkeypatch):
    embed_url = "https://dood.to/e/caseua123"

    def mock_urlopen(req, timeout=12, context=None):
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

    # Lowercase 'user-agent'
    resolved = resolve_doodstream(embed_url, custom_headers={"user-agent": "LowerAgent/1.0"})
    assert resolved is not None
    _, headers = resolved
    assert headers["User-Agent"] == "LowerAgent/1.0"


def test_resolve_doodstream_default_user_agent(monkeypatch):
    embed_url = "https://dood.to/e/defua123"
    captured_requests = []

    def mock_urlopen(req, timeout=12, context=None):
        captured_requests.append(req)

        class MockResp:
            def read(self):
                if "/pass_md5/" in req.full_url:
                    return b"https://stream.dood.to/video/"
                return b'<script src="/pass_md5/xyz"></script>'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    resolved = resolve_doodstream(embed_url)
    assert resolved is not None
    _, headers = resolved
    assert headers["User-Agent"] == DEFAULT_RESOLVER_USER_AGENT
    assert captured_requests[0].get_header("User-agent") == DEFAULT_RESOLVER_USER_AGENT


# =========================================================================
# 5. SSRF Defense & URL Validation in Doodstream Resolver
# =========================================================================

def test_resolve_doodstream_rejects_ssrf_stream_base(monkeypatch, caplog):
    """If pass_url returns a file:// or non-HTTP scheme, resolver must reject it and return None."""
    embed_url = "https://dood.to/e/ssrf123"

    def mock_urlopen(req, timeout=12, context=None):
        class MockResp:
            def read(self):
                if "/pass_md5/" in req.full_url:
                    # Malicious pass_md5 response attempting SSRF to local files
                    return b"file:///etc/passwd#"
                return b'<script src="/pass_md5/xyz"></script>'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level(logging.WARNING, logger="video_dl.providers.doodstream"):
        res = resolve_doodstream(embed_url)
        assert res is None
        assert any("invalid stream base URI" in record.message for record in caplog.records)


def test_resolve_doodstream_rejects_invalid_embed_url(caplog):
    with caplog.at_level(logging.WARNING, logger="video_dl.providers.doodstream"):
        assert resolve_doodstream("file:///etc/passwd") is None
        assert resolve_doodstream("not-a-valid-url") is None
        assert any("invalid embed url" in record.message.lower() for record in caplog.records)


# =========================================================================
# 6. Narrow Exception Handling & Informative Logging
# =========================================================================

def test_resolve_doodstream_http_error(monkeypatch, caplog):
    def mock_urlopen(req, timeout=12, context=None):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)  # pyrefly: ignore [bad-argument-type] - mock HTTPError

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level(logging.WARNING, logger="video_dl.providers.doodstream"):
        res = resolve_doodstream("https://dood.to/e/forbidden123")
        assert res is None
        assert any("HTTP 403" in record.message for record in caplog.records)


def test_resolve_doodstream_url_error(monkeypatch, caplog):
    def mock_urlopen(req, timeout=12, context=None):
        raise urllib.error.URLError("Connection refused")

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level(logging.WARNING, logger="video_dl.providers.doodstream"):
        res = resolve_doodstream("https://dood.to/e/refused123")
        assert res is None
        assert any("network error" in record.message.lower() for record in caplog.records)


def test_resolve_doodstream_timeout_error(monkeypatch, caplog):
    def mock_urlopen(req, timeout=12, context=None):
        raise TimeoutError("Request timed out after 12s")

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level(logging.WARNING, logger="video_dl.providers.doodstream"):
        res = resolve_doodstream("https://dood.to/e/timeout123")
        assert res is None
        assert any("timeout" in record.message.lower() for record in caplog.records)


@pytest.mark.parametrize("fail_pass_fetch", [False, True], ids=["resolved", "pass-url-error"])
def test_resolve_doodstream_logs_no_tokens(monkeypatch, caplog, fail_pass_fetch):
    """Logs name the page without its query and never the pass_md5 path or stream token."""
    def mock_urlopen(req, timeout=12, context=None):
        if "/pass_md5/" in req.full_url:
            if fail_pass_fetch:
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)  # pyrefly: ignore [bad-argument-type] - mock HTTPError
            body = b"https://stream.dood.to/video/"
        else:
            body = b'<script src="/pass_md5/PASSTOKEN"></script><script>var token="STREAMTOKEN";</script>'

        class MockResp:
            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level(logging.INFO, logger="video_dl.providers.doodstream"):
        res = resolve_doodstream("https://dood.to/e/abc123?sig=QUERYTOKEN")

    assert (res is None) == fail_pass_fetch
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "https://dood.to/e/abc123" in logged
    for secret in ("QUERYTOKEN", "PASSTOKEN", "STREAMTOKEN"):
        assert secret not in logged


def test_resolve_doodstream_missing_pass_md5(monkeypatch, caplog):
    def mock_urlopen(req, timeout=12, context=None):
        class MockResp:
            def read(self):
                return b"<html><body>No pass md5 pattern here</body></html>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return MockResp()

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    with caplog.at_level(logging.WARNING, logger="video_dl.providers.doodstream"):
        res = resolve_doodstream("https://dood.to/e/nopass123")
        assert res is None
        assert any("pass_md5" in record.message.lower() for record in caplog.records)


# =========================================================================
# 7. Engine Agnosticism & Resolver Registry Integration
# =========================================================================

def test_engine_executes_with_generic_resolver_registry(monkeypatch, tmp_path):
    """Verify execute_download resolves URLs via generic registry without doodstream imports."""
    passed_urls = []

    class MockYDL(ReplaysExtraction):
        def __init__(self, opts=None):
            self.opts = opts or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            passed_urls.append(url)
            (tmp_path / "stream.mp4").write_bytes(b"video")
            return {
                "title": "Resolved Stream Video",
                "_filename": str(tmp_path / "stream.mp4"),
            }

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYDL)

    # Register a custom plugin resolver
    def hub_matcher(url: str) -> bool:
        return "custom-engine-hub.io" in url

    def hub_resolver(url: str, headers: dict[str, str] | None = None) -> tuple[str, dict[str, str]] | None:
        return "https://cdn.custom-engine-hub.io/direct.m3u8", {"X-Engine-Plugin": "Active"}

    register_resolver("engine_hub", hub_matcher, hub_resolver)

    task = DownloadTask(
        task_id="engine_plugin_task",
        url="https://custom-engine-hub.io/play/999",
        title="master",
    )

    execute_download(task, download_dir=str(tmp_path))

    assert task.status == "completed"
    assert task.title == "Resolved Stream Video"
    assert "https://cdn.custom-engine-hub.io/direct.m3u8" in passed_urls


def test_engine_custom_resolver_arg(monkeypatch, tmp_path):
    """Verify execute_download supports an explicit resolver argument."""
    class MockYDL(ReplaysExtraction):
        def __init__(self, opts=None):
            self.opts = opts or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=True):
            (tmp_path / "custom.mp4").write_bytes(b"video")
            return {"title": "Custom Resolver Video", "_filename": str(tmp_path / "custom.mp4")}

    monkeypatch.setattr("yt_dlp.YoutubeDL", MockYDL)

    resolver_called = False

    def explicit_resolver(url: str, headers: dict[str, str] | None = None) -> tuple[str, dict[str, str]] | None:
        nonlocal resolver_called
        resolver_called = True
        return f"{url}_resolved", {"X-Custom-Resolver": "True"}

    task = DownloadTask(task_id="explicit_res_task", url="https://example.com/custom")
    execute_download(task, download_dir=str(tmp_path), resolver=explicit_resolver)

    assert task.status == "completed"
    assert resolver_called is True
