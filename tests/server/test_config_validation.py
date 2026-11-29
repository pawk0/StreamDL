"""settings.json can be hand-edited, so load_settings must repair what the API would reject."""

import json
import re
import typing
from pathlib import Path

import pytest

from server.config import (
    DEFAULT_DOWNLOAD_DIR,
    DEFAULT_PORT,
    MAX_CONCURRENT,
    VALID_FORMATS,
    VALID_QUALITIES,
    clear_settings_cache,
    load_settings,
    match_provider,
    save_settings,
)
from server.models import MediaFormat, Quality

TEMPLATE = Path(__file__).resolve().parents[2] / "server" / "templates" / "index.html"


def write_settings(isolated_env, data) -> None:
    isolated_env["settings_file"].write_text(json.dumps(data), encoding="utf-8")
    clear_settings_cache()


def with_download_dir(isolated_env, **fields) -> dict:
    return {"download_dir": str(isolated_env["download_dir"]), **fields}


@pytest.mark.parametrize(
    "key, raw, expected",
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
    assert load_settings()[key] == expected


@pytest.mark.parametrize("raw", ["abc", 0, 70000, None])
def test_load_repairs_invalid_stored_port(isolated_env, monkeypatch, raw):
    monkeypatch.delenv("VIDEO_DL_PORT")
    write_settings(isolated_env, with_download_dir(isolated_env, port=raw))
    assert load_settings()["port"] == DEFAULT_PORT


@pytest.mark.parametrize("raw_env", ["not_a_number", "0", "99999"])
def test_invalid_port_env_is_ignored(isolated_env, monkeypatch, raw_env):
    monkeypatch.setenv("VIDEO_DL_PORT", raw_env)
    write_settings(isolated_env, with_download_dir(isolated_env, port=8100))
    assert load_settings()["port"] == 8100


@pytest.mark.parametrize("download_dir", ["", "   ", 42, None])
def test_load_repairs_invalid_download_dir(isolated_env, download_dir):
    write_settings(isolated_env, {"download_dir": download_dir})
    assert load_settings()["download_dir"] == DEFAULT_DOWNLOAD_DIR


@pytest.mark.parametrize("content", ["[1, 2]", '"text"', "42", "null"])
def test_non_object_settings_file_falls_back_to_defaults(isolated_env, monkeypatch, content):
    monkeypatch.delenv("VIDEO_DL_PORT")
    isolated_env["settings_file"].write_text(content, encoding="utf-8")
    clear_settings_cache()
    settings = load_settings()
    assert settings["port"] == DEFAULT_PORT
    assert settings["max_concurrent"] == 3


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


def test_save_does_not_persist_port_env_override(isolated_env):
    """The fixture sets VIDEO_DL_PORT=17921; saving another field must keep the file's port."""
    write_settings(isolated_env, with_download_dir(isolated_env, port=8100))

    returned = save_settings({"max_concurrent": 4})
    on_disk = json.loads(isolated_env["settings_file"].read_text(encoding="utf-8"))

    assert returned["port"] == isolated_env["port"]
    assert on_disk["port"] == 8100
    assert on_disk["max_concurrent"] == 4


def test_save_persists_explicit_port_while_env_override_wins(isolated_env):
    write_settings(isolated_env, with_download_dir(isolated_env, port=8100))

    returned = save_settings({"port": 8200})
    on_disk = json.loads(isolated_env["settings_file"].read_text(encoding="utf-8"))

    assert on_disk["port"] == 8200
    assert returned["port"] == isolated_env["port"]
    assert load_settings()["port"] == isolated_env["port"]


@pytest.mark.parametrize(
    "patch",
    [{"default_quality": "4k"}, {"default_format": "exe"}, {"port": "abc"}, {"max_concurrent": True}],
)
def test_save_skips_invalid_direct_values(isolated_env, patch):
    before = load_settings()
    after = save_settings(patch)
    key = next(iter(patch))
    assert after[key] == before[key]


def test_settings_endpoint_survives_hand_edited_file(client, isolated_env):
    write_settings(
        isolated_env,
        with_download_dir(isolated_env, port="abc", max_concurrent="x", providers=[1, {"name": "P", "patterns": "p.com"}]),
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


def test_model_literals_match_config_choices():
    assert typing.get_args(Quality) == VALID_QUALITIES
    assert typing.get_args(MediaFormat) == VALID_FORMATS


@pytest.mark.parametrize("input_id", ["setting-concurrency", "setting-provider-concurrency"])
def test_dashboard_concurrency_sliders_match_server_limit(input_id):
    html = TEMPLATE.read_text(encoding="utf-8")
    match = re.search(rf'<input[^>]*id="{input_id}"[^>]*>', html)
    assert match, input_id
    assert f'max="{MAX_CONCURRENT}"' in match.group(0)
