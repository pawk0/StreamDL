"""settings.json can be hand-edited, so load_settings must repair what the API would reject."""

import json
import re
from pathlib import Path

import pytest

from server.config import (
    DEFAULT_DOWNLOAD_DIR,
    MAX_CONCURRENT,
    MAX_CONCURRENT_FRAGMENTS,
    MAX_FREE_SPACE_MB,
    MIN_CONCURRENT,
    MIN_CONCURRENT_FRAGMENTS,
    MIN_FREE_SPACE_MB,
    VALID_FORMATS,
    VALID_QUALITIES,
    VALID_TLS_MODES,
    clear_settings_cache,
    load_settings,
    match_provider,
    resolve_provider_limit,
    save_settings,
)
from tests.waiting import run_dispatch_pass, wait_until

TEMPLATE = Path(__file__).resolve().parents[2] / "server" / "templates" / "index.html"


def write_settings(isolated_env, data) -> None:
    isolated_env["settings_file"].write_text(json.dumps(data), encoding="utf-8")
    clear_settings_cache()


def with_download_dir(isolated_env, **fields) -> dict:
    return {"download_dir": str(isolated_env["download_dir"]), **fields}


@pytest.mark.parametrize(
    ("key", "raw", "expected"),
    [
        ("max_concurrent", 0, 1),
        ("max_concurrent", 50, MAX_CONCURRENT),
        ("max_concurrent", "4", 4),
        ("max_concurrent", "many", 3),
        ("max_concurrent", True, 3),
        ("max_concurrent_per_provider", "x", 1),
        ("max_concurrent_per_provider", -2, 1),
        ("default_quality", "4k", "best"),
        ("default_format", "exe", "mp4"),
        ("default_format", "mkv", "mkv"),
    ],
)
def test_load_repairs_hand_edited_values(isolated_env, key, raw, expected):
    write_settings(isolated_env, with_download_dir(isolated_env, **{key: raw}))
    assert dict(load_settings())[key] == expected


@pytest.mark.parametrize("download_dir", ["", "   ", 42, None])
def test_load_repairs_invalid_download_dir(isolated_env, download_dir):
    write_settings(isolated_env, {"download_dir": download_dir})
    assert load_settings()["download_dir"] == DEFAULT_DOWNLOAD_DIR


@pytest.mark.parametrize("raw", ["~/Videos", "$STREAMDL_TEST_HOME/Videos", "  ~/Videos  "])
def test_download_dir_expands_like_yt_dlp(isolated_env, tmp_path, monkeypatch, raw):
    """A stored or saved "~" or $VAR folder is the expanded folder, not a literal one in the CWD."""
    home = tmp_path / "home"
    for var in ("HOME", "USERPROFILE", "STREAMDL_TEST_HOME"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.chdir(tmp_path)
    write_settings(isolated_env, {"download_dir": raw})

    loaded = load_settings()["download_dir"]
    saved = save_settings({"download_dir": raw})["download_dir"]

    assert loaded == saved == str(home / "Videos")
    assert (home / "Videos").is_dir()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(["downloads", "home", "test_settings.json"])


@pytest.mark.parametrize("content", ["[1, 2]", '"text"', "42", "null"])
def test_non_object_settings_file_falls_back_to_defaults(isolated_env, content):
    isolated_env["settings_file"].write_text(content, encoding="utf-8")
    clear_settings_cache()
    settings = load_settings()
    assert settings["max_concurrent"] == 3
    assert settings["default_format"] == "mp4"


def test_load_normalizes_hand_edited_providers(isolated_env):
    write_settings(
        isolated_env,
        with_download_dir(
            isolated_env,
            providers=[
                "not-a-provider",
                {"patterns": ["*nameless.com*"]},
                {"name": " Example ", "patterns": "*example.com*, *ex-cdn.net*", "max_concurrent": 99},
            ],
        ),
    )
    providers = load_settings()["providers"]

    assert len(providers) == 1
    assert providers[0]["id"] == "example"
    assert providers[0]["name"] == "Example"
    assert providers[0]["patterns"] == ["*example.com*", "*ex-cdn.net*"]
    assert providers[0]["max_concurrent"] == MAX_CONCURRENT
    assert match_provider("https://media.ex-cdn.net/a.m3u8") == ("example", "Example", MAX_CONCURRENT)


def test_legacy_port_key_is_dropped(isolated_env):
    """The port is the SERVER_PORT constant; a saved value is ignored and removed on the next save."""
    write_settings(isolated_env, with_download_dir(isolated_env, port=8100))

    assert "port" not in load_settings()
    save_settings({"max_concurrent": 4})
    on_disk = json.loads(isolated_env["settings_file"].read_text(encoding="utf-8"))

    assert "port" not in on_disk
    assert on_disk["max_concurrent"] == 4


def test_settings_api_ignores_port(client):
    res = client.post("/api/settings", json={"port": 8100, "max_concurrent": 4})
    assert res.status_code == 200
    assert "port" not in res.json()["settings"]
    assert "port" not in load_settings()


@pytest.mark.parametrize("raw_limit", [None, "", "many"])
def test_provider_without_limit_follows_global_default(isolated_env, raw_limit):
    provider = {"name": "Example", "patterns": ["*example.com*"], "max_concurrent": raw_limit}
    saved = save_settings({"max_concurrent_per_provider": 2, "providers": [provider]})
    assert saved["providers"][0]["max_concurrent"] is None
    assert match_provider("https://cdn.example.com/a.m3u8")[2] == 2

    save_settings({"max_concurrent_per_provider": 4})
    assert load_settings()["providers"][0]["max_concurrent"] is None
    assert match_provider("https://cdn.example.com/a.m3u8")[2] == 4


def test_provider_with_explicit_limit_keeps_it(isolated_env):
    save_settings({"max_concurrent_per_provider": 2, "providers": [{"name": "Example", "patterns": ["*example.com*"], "max_concurrent": 1}]})
    save_settings({"max_concurrent_per_provider": 4})
    assert match_provider("https://cdn.example.com/a.m3u8")[2] == 1


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.example.com/a.m3u8", 2),  # no own limit: inherits the global default
        ("https://media.other.org/b.mp4", 1),  # own limit wins
        ("https://unlisted.net/c.mp4", 2),  # unconfigured host: global default
    ],
)
def test_dispatcher_limit_matches_enqueue_limit(isolated_env, url, expected):
    settings = save_settings({
        "max_concurrent_per_provider": 2,
        "providers": [
            {"name": "Example", "patterns": ["*example.com*"]},
            {"name": "Other", "patterns": ["*other.org*"], "max_concurrent": 1},
        ],
    })
    provider_id, _, enqueue_limit = match_provider(url, settings=settings)
    assert enqueue_limit == expected
    assert resolve_provider_limit(provider_id, settings) == expected


def test_dispatcher_applies_global_default_to_provider_without_limit(manager):
    save_settings({
        "max_concurrent": 10,
        "max_concurrent_per_provider": 2,
        "providers": [{"name": "Example", "patterns": ["*example.com*"]}],
    })
    tasks = [manager.add_task(f"https://cdn.example.com/{i}.m3u8") for i in range(4)]

    def statuses():
        return [manager.get_task(t.id)["status"] for t in tasks]

    wait_until(lambda: statuses().count("downloading") == 2)
    run_dispatch_pass(manager)  # one more dispatcher pass must not start a third task
    assert statuses().count("downloading") == 2
    assert statuses().count("queued") == 2

    save_settings({"max_concurrent_per_provider": 3})
    run_dispatch_pass(manager)
    assert statuses().count("downloading") == 3

    for t in tasks:
        manager.cancel_task(t.id)


@pytest.mark.parametrize(
    "patch",
    [{"default_quality": "4k"}, {"default_format": "exe"}, {"max_concurrent": True}, {"debug_logging": "yes"}, {"redact_logs": "yes"}, {"deep_verify": "yes"}],
)
def test_save_skips_invalid_direct_values(isolated_env, patch):
    before = dict(load_settings())
    after = dict(save_settings(patch))
    key = next(iter(patch))
    assert after[key] == before[key]



def test_save_keeps_current_values_for_invalid_patch(isolated_env):
    """An invalid value in an update keeps the current setting, not the default."""
    current = save_settings({
        "max_concurrent": 5,
        "default_quality": "720p",
        "tls_mode": "strict",
        "concurrent_fragment_downloads": 6,
        "min_free_space_mb": 2048,
        "debug_logging": True,
    })
    after = save_settings({
        "max_concurrent": "many",
        "default_quality": "4k",
        "tls_mode": "bogus",
        "concurrent_fragment_downloads": "fast",
        "min_free_space_mb": None,
        "debug_logging": 1,
        "download_dir": 42,
        "providers": "example.com",
    })
    assert after == current


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"tls_verify": False}, "permissive"),
        ({"check_certificate": False}, "permissive"),
        ({"tls_verify": True}, "auto"),
        ({"tls_verify": None}, "auto"),
        ({"tls_verify": 0}, "auto"),
        ({"tls_mode": "strict", "tls_verify": False}, "strict"),
        ({"tls_mode": " Strict "}, "strict"),
    ],
)
def test_load_reads_tls_mode_and_legacy_booleans(isolated_env, stored, expected):
    write_settings(isolated_env, with_download_dir(isolated_env, **stored))
    assert load_settings()["tls_mode"] == expected

def test_settings_endpoint_survives_hand_edited_file(client, isolated_env):
    write_settings(
        isolated_env,
        with_download_dir(isolated_env, max_concurrent="x", providers=[1, {"name": "P", "patterns": "p.com"}]),
    )
    res = client.get("/api/settings")
    assert res.status_code == 200
    settings = res.json()["settings"]
    assert settings["max_concurrent"] == 3
    assert settings["providers"][0]["patterns"] == ["p.com"]


def test_download_uses_default_quality_and_format(client, isolated_env):
    save_settings({"default_quality": "720p", "default_format": "mkv"})

    defaulted = client.post("/api/download", json={"url": "https://media.example.com/a.m3u8", "title": "Defaulted"})
    explicit = client.post(
        "/api/download",
        json={"url": "https://media.example.com/b.m3u8", "title": "Explicit", "quality": "best", "format": "mp4"},
    )

    assert defaulted.status_code == 200
    assert defaulted.json()["task"]["quality"] == "720p"
    assert defaulted.json()["task"]["format"] == "mkv"
    assert explicit.json()["task"]["quality"] == "best"
    assert explicit.json()["task"]["format"] == "mp4"


@pytest.mark.parametrize(("chosen", "defaults", "expected"), [
    # Audio is always MP3 and MP3 is always audio.
    (("720p", "mp3"), ("best", "mp4"), ("audio", "mp3")),
    (("audio", "mkv"), ("best", "mp4"), ("audio", "mp3")),
    ((None, "mp3"), ("720p", "mp4"), ("audio", "mp3")),
    (("audio", None), ("best", "mkv"), ("audio", "mp3")),
    ((None, None), ("best", "mp3"), ("audio", "mp3")),
    ((None, None), ("audio", "mp4"), ("audio", "mp3")),
    # A default that means audio gives way to a chosen video quality or format.
    (("720p", None), ("best", "mp3"), ("720p", "mp4")),
    (("720p", None), ("audio", "mkv"), ("720p", "mkv")),
    ((None, "mkv"), ("audio", "mp4"), ("best", "mkv")),
    ((None, "mkv"), ("720p", "mp3"), ("720p", "mkv")),
])
def test_audio_and_mp3_mean_the_same_download(client, isolated_env, chosen, defaults, expected):
    save_settings({"default_quality": defaults[0], "default_format": defaults[1]})
    body = {key: value for key, value in zip(("quality", "format"), chosen, strict=True) if value}

    response = client.post("/api/download", json={"url": "https://media.example.com/a.m3u8", "title": "A", **body})

    assert response.status_code == 200
    task = response.json()["task"]
    assert (task["quality"], task["format"]) == expected


@pytest.mark.parametrize(("select_id", "choices"), [
    ("select-quality", VALID_QUALITIES),
    ("setting-quality", VALID_QUALITIES),
    ("select-format", VALID_FORMATS),
    ("setting-format", VALID_FORMATS),
    ("setting-tls-mode", VALID_TLS_MODES),
])
def test_dashboard_choices_match_server(select_id, choices):
    html = TEMPLATE.read_text(encoding="utf-8")
    select = re.search(rf'<select id="{select_id}">(.*?)</select>', html, re.DOTALL)
    assert select, select_id
    assert tuple(re.findall(r'<option value="([^"]+)"', select.group(1))) == choices


@pytest.mark.parametrize(
    ("input_id", "low", "high"),
    [
        ("setting-concurrency", MIN_CONCURRENT, MAX_CONCURRENT),
        ("setting-provider-concurrency", MIN_CONCURRENT, MAX_CONCURRENT),
        ("input-new-provider-limit", MIN_CONCURRENT, MAX_CONCURRENT),
        ("setting-fragment-concurrency", MIN_CONCURRENT_FRAGMENTS, MAX_CONCURRENT_FRAGMENTS),
        ("setting-min-free-space", MIN_FREE_SPACE_MB, MAX_FREE_SPACE_MB),
    ],
)
def test_dashboard_inputs_render_server_bounds(client, input_id, low, high):
    """The dashboard scripts clamp to these attributes, so they must come from server/config.py."""
    match = re.search(rf'<input[^>]*id="{input_id}"[^>]*>', client.get("/").text)
    assert match, input_id
    assert f'min="{low}" max="{high}"' in match.group(0)
