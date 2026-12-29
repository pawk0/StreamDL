import pytest

from server.config import (
    DEFAULT_PROVIDERS,
    MAX_CONCURRENT,
    load_settings,
    match_provider,
    save_settings,
)


@pytest.fixture(autouse=True)
def setup_providers():
    save_settings({
        "max_concurrent": 3,
        "max_concurrent_per_provider": 1,
        "providers": [
            {
                "id": "doodstream",
                "name": "Doodstream",
                "patterns": ["*dood*", "*cloudatacdn.com*"],
                "max_concurrent": 1
            },
            {
                "id": "elliotintel",
                "name": "ElliotIntel",
                "patterns": ["*elliot*", "*sprintcdn*", "*r66nv9ed.com*"],
                "max_concurrent": 1
            }
        ]
    })


def test_doodstream_patterns():
    pid, pname, limit = match_provider("https://dood.re/e/abcdef12345")
    assert pid == "doodstream"
    assert pname == "Doodstream"
    assert limit == 1

    # CDN subdomain
    pid, pname, _ = match_provider("https://dw572mm.cloudatacdn.com/u/token123/stream.mp4")
    assert pid == "doodstream"
    assert pname == "Doodstream"


def test_elliotintel_patterns():
    # Sprintcdn / r66nv9ed.com pattern
    pid, pname, _ = match_provider("https://edge2-waw-sprintcdn.r66nv9ed.com/hls/master.m3u8")
    assert pid == "elliotintel"
    assert pname == "ElliotIntel"


def test_referer_matching():
    # Stream URL is generic/cdn-like, but embed referer points to doodstream
    pid, pname, _ = match_provider(
        url="https://192.168.1.100:8443/video.ts",
        referer="https://dood.video/e/sample"
    )
    assert pid == "doodstream"
    assert pname == "Doodstream"


@pytest.mark.parametrize(("url", "referer", "expected"), [
    ("https://sub.cdn.vidsource.org/stream.m3u8", None, "vidsource.org"),
    # Sites under a country second-level domain are not all lumped into "co.uk".
    ("https://media.bbc.co.uk/a.m3u8", None, "bbc.co.uk"),
    ("https://cdn.itv.co.uk/b.m3u8", None, "itv.co.uk"),
    ("https://192.168.1.100:8443/v.ts", None, "192.168.1.100"),
    ("https://CDN.Example.COM./v.mp4", None, "example.com"),
    ("not a url", "https://player.example.org/watch", "example.org"),
    ("not a url", None, "Direct"),
])
def test_unrecognized_domain_fallback(url, referer, expected):
    match = match_provider(url, referer)
    assert match.id == expected.lower()
    assert match.name == expected
    assert match.limit == 1


def test_dynamic_custom_provider():
    settings = load_settings()
    providers = list(settings.get("providers", []))
    providers.append({
        "id": "newhost",
        "name": "NewHost",
        "patterns": ["*rotating-cdn-123.com*"],
        "max_concurrent": 2,
        "max_fragments": None,
        "request_delay_ms": None,
    })
    save_settings({"providers": providers})

    pid, pname, limit = match_provider("https://node1.rotating-cdn-123.com/file.mp4")
    assert pid == "newhost"
    assert pname == "NewHost"
    assert limit == 2


def test_task_dict_includes_provider(manager):
    task = manager.add_task(
        url="https://r1148gsx.cloudatacdn.com/u/xyz/video.mp4",
        title="My Test Video"
    )
    data = task.to_dict()
    assert data["provider"] == "Doodstream"
    assert data["provider_id"] == "doodstream"
    assert data["provider_limit"] == 1


def test_rematch_providers_live_update(manager):
    task = manager.add_task(
        url="https://edge99.novelcdn.net/stream.m3u8",
        title="Novel Stream"
    )
    assert task.provider_id == "novelcdn.net"
    assert task.provider_name == "novelcdn.net"

    # Map novelcdn.net into Doodstream
    settings = load_settings()
    dood = next(p for p in settings["providers"] if p["id"] == "doodstream")
    dood["patterns"].append("*novelcdn.net*")
    save_settings(settings)

    # Rematch tasks
    manager.rematch_providers()

    assert task.provider_id == "doodstream"
    assert task.provider_name == "Doodstream"


def test_rematch_keeps_the_requested_provider_name_until_the_match_changes(manager):
    task = manager.add_task(url="https://cdn.novelcdn.net/stream.m3u8", title="Named", provider_name="My Site")
    settings = load_settings()

    manager.rematch_providers(settings)
    assert (task.provider_id, task.provider_name) == ("novelcdn.net", "My Site")

    # The limit of an unchanged match still follows the settings.
    manager.rematch_providers({**settings, "max_concurrent_per_provider": 4})
    assert (task.provider_name, task.provider_limit) == ("My Site", 4)

    provider = {"id": "novel", "name": "Novel", "patterns": ["*novelcdn.net*"], "max_concurrent": 2}
    manager.rematch_providers({**settings, "providers": [provider]})
    assert (task.provider_id, task.provider_name, task.provider_limit) == ("novel", "Novel", 2)

    manager.rematch_providers({**settings, "providers": [{**provider, "name": "Renamed"}]})
    assert (task.provider_id, task.provider_name) == ("novel", "Renamed")

    manager.rematch_providers({**settings, "providers": []})
    assert (task.provider_id, task.provider_name) == ("novelcdn.net", "novelcdn.net")


def test_load_settings_corrupted_json(tmp_path, monkeypatch):
    corrupt_file = tmp_path / "corrupt_settings.json"
    corrupt_file.write_text("{invalid json syntax!!!", encoding="utf-8")
    monkeypatch.setenv("VIDEO_DL_SETTINGS_FILE", str(corrupt_file))
    settings = load_settings()
    assert settings["max_concurrent"] == 3
    assert "download_dir" in settings


@pytest.mark.parametrize(("raw_provider", "expected_patterns", "expected_limit"), [
    (
        {"name": "StringPatterns", "patterns": "alpha.com, beta.com", "max_concurrent": "invalid"},
        ["alpha.com", "beta.com"],
        None,
    ),
    (
        {"name": "DefaultConcurrency", "patterns": ["gamma.com"], "max_concurrent": None},
        ["gamma.com"],
        None,
    ),
    (
        {"name": "RawList", "patterns": 12345},
        [],
        None,
    ),
    (
        {"name": "Clamped", "patterns": ["delta.com"], "max_concurrent": 99},
        ["delta.com"],
        MAX_CONCURRENT,
    ),
    (
        {"name": "TooLow", "patterns": [" delta.com ", "", "  "], "max_concurrent": 0},
        ["delta.com"],
        1,
    ),
    (
        {"name": "TooHigh", "patterns": ["epsilon.com"], "max_concurrent": 50},
        ["epsilon.com"],
        MAX_CONCURRENT,
    ),
    (
        {"name": "NumericString", "patterns": ["zeta.com"], "max_concurrent": "4"},
        ["zeta.com"],
        4,
    ),
])
def test_save_settings_provider_sanitization(raw_provider, expected_patterns, expected_limit):
    saved = save_settings({"providers": [raw_provider]})
    p = saved["providers"][0]
    assert p["patterns"] == expected_patterns
    assert p["max_concurrent"] == expected_limit


@pytest.mark.parametrize("invalid_item", [
    {"name": ""},
    {"name": "   "},
    "non-dict-entry",
    None,
])
def test_save_settings_skips_invalid_providers(invalid_item):
    saved = save_settings({"providers": [invalid_item]})
    assert not any(
        isinstance(p, dict) and p.get("name", "").strip() == ""
        for p in saved["providers"]
    )


@pytest.mark.parametrize(("url", "provider_config", "expected_pid"), [
    ("http://localhost:8080/stream.m3u8", None, "localhost"),
    (
        "https://sub.plainword.net/video.mp4",
        [{"id": "plainpattern", "name": "PlainPattern", "patterns": ["plainword.net"], "max_concurrent": 1}],
        "plainpattern",
    ),
    (
        "https://anydomain.com/video.mp4",
        [{"id": "emptypat", "name": "EmptyPat", "patterns": ["", "  "], "max_concurrent": 1}],
        "anydomain.com",
    ),
])
def test_match_provider_domain_edge_cases(url, provider_config, expected_pid):
    if provider_config is not None:
        save_settings({"providers": provider_config})
    pid, _, _ = match_provider(url)
    assert pid == expected_pid


@pytest.mark.parametrize("invalid_setting", [
    {"max_concurrent": "not_an_int"},
    {"max_concurrent_per_provider": "not_an_int"},
    {"download_dir": "   "},
    {"download_dir": ""},
])
def test_save_settings_global_invalid_values_skipped(invalid_setting):
    original = dict(load_settings())
    saved = dict(save_settings(invalid_setting))
    for k in invalid_setting:
        assert saved[k] == original[k]





DEFAULT_PROVIDER_IDS = {p["id"] for p in DEFAULT_PROVIDERS}
DEFAULT_DOMAINS = [
    (p["id"], pattern.strip("*")) for p in DEFAULT_PROVIDERS for pattern in p["patterns"]
]


@pytest.mark.parametrize(("provider_id", "domain"), DEFAULT_DOMAINS, ids=[d for _, d in DEFAULT_DOMAINS])
def test_default_patterns_are_exact_domains(provider_id, domain):
    """Shipped patterns name domains, so they get exact domain-or-subdomain matching."""
    assert "." in domain
    assert "*" not in domain
    for url in (f"https://{domain}/e/x", f"https://cdn.{domain}/v.m3u8", f"https://{domain.upper()}./e/x"):
        assert match_provider(url, settings={"providers": DEFAULT_PROVIDERS})[0] == provider_id


@pytest.mark.parametrize(("url", "referer"), [
    pytest.param("https://doodle.com/x", None, id="name-starting-with-dood"),
    pytest.param("https://dood.co.uk/e/x", None, id="unlisted-dood-tld"),
    pytest.param("https://doodstream.net/e/x", None, id="listed-name-other-tld"),
    pytest.param("https://mydood.to/x", None, id="listed-domain-as-suffix"),
    pytest.param("https://dood.to.attacker.net/e/x", None, id="listed-domain-as-subdomain"),
    pytest.param("https://example.com/dood.to/video.mp4", None, id="domain-in-path"),
    pytest.param("https://example.com/v.mp4?src=dood.to", None, id="domain-in-query"),
    pytest.param("https://192.168.1.100:8443/v.ts", "https://dood.to.attacker.net/e/x", id="foreign-referer"),
])
def test_default_patterns_reject_unlisted_hosts(url, referer):
    pid, _, _ = match_provider(url, referer, settings={"providers": DEFAULT_PROVIDERS})
    assert pid not in DEFAULT_PROVIDER_IDS


def test_default_patterns_match_listed_referer():
    pid, _, _ = match_provider(
        "https://192.168.1.100:8443/v.ts", "https://dood.video/e/x", settings={"providers": DEFAULT_PROVIDERS}
    )
    assert pid == "doodstream"


WILDCARD_SETTINGS = {"providers": [{"id": "custom", "name": "Custom", "patterns": ["*dood*"]}]}


@pytest.mark.parametrize(("url", "referer", "matches"), [
    pytest.param("https://dood.to/e/x", None, True, id="site-name"),
    pytest.param("https://cdn.dood.re/v.mp4", None, True, id="subdomain"),
    pytest.param("https://doodstream.com/d/x", None, True, id="name-prefix"),
    pytest.param("https://doodle.com/x", None, True, id="any-name-prefix"),
    pytest.param("https://DOOD.WATCH/e/x", None, True, id="uppercase"),
    pytest.param("https://dood.co.uk/e/x", None, True, id="country-domain"),
    pytest.param("https://dood.to./e/x", None, True, id="trailing-dot"),
    pytest.param("https://192.168.1.100:8443/v.ts", "https://dood.video/e/x", True, id="referer"),
    pytest.param("https://dood.to.attacker.net/e/x", None, False, id="label-on-foreign-site"),
    pytest.param("https://dood.attacker.net/e/x", None, False, id="subdomain-of-foreign-site"),
    pytest.param("https://dood.example.co.uk/e/x", None, False, id="under-foreign-country-domain"),
    pytest.param("https://mydood.com/x", None, False, id="not-at-name-start"),
    pytest.param("https://example.com/dood/video.mp4", None, False, id="in-path"),
    pytest.param("https://example.com/v.mp4?src=dood.to", None, False, id="in-query"),
    pytest.param("https://192.168.1.100:8443/v.ts", "https://dood.to.attacker.net/e/x", False, id="foreign-referer"),
])
def test_wildcard_patterns_match_only_the_site_name(url, referer, matches):
    """User-typed patterns without a dot, such as *dood*, match the site's own name and nothing a foreign site chose."""
    pid, _, _ = match_provider(url, referer, settings=WILDCARD_SETTINGS)
    assert (pid == "custom") is matches
