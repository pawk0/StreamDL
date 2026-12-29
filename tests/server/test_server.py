import importlib
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from server.app import configure_logging
from server.config import load_settings, save_settings
from server.providers.doodstream import is_doodstream_url
from server.task import DownloadTask
from server.utils import is_generic_title, sanitize_filename
from server.version import APP_VERSION, read_version
from server.ydl_options import build_ydl_options


def test_status_endpoint(client):
    res = client.get("/api/status")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "online"
    assert data["version"] == APP_VERSION
    assert client.get("/openapi.json").json()["info"]["version"] == APP_VERSION
    assert "max_concurrent" in data
    assert "download_dir" in data
    assert data["active_count"] == 0


def test_settings_get_and_post(client):
    # Update settings
    new_settings = {
        "max_concurrent": 4,
        "default_quality": "720p",
        "default_format": "mkv"
    }
    res = client.post(
        "/api/settings",
        content=json.dumps(new_settings),
        headers={"Content-Type": "application/json"}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["settings"]["max_concurrent"] == 4
    assert data["settings"]["default_quality"] == "720p"

    # Verify GET settings returns updated values
    res_get = client.get("/api/settings")
    assert res_get.status_code == 200
    assert res_get.json()["settings"]["max_concurrent"] == 4


def test_download_endpoint_validation(client):
    # Missing url
    res = client.post(
        "/api/download",
        content=json.dumps({}),
        headers={"Content-Type": "application/json"}
    )
    assert res.status_code == 422

    # Valid url queuing
    res = client.post(
        "/api/download",
        content=json.dumps({
            "url": "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8",
            "title": "Big Buck Bunny HLS",
            "quality": "720p",
            "format": "mp4"
        }),
        headers={"Content-Type": "application/json"}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["task"]["title"] == "Big Buck Bunny HLS"
    task_id = data["task"]["id"]

    # Check queue
    res_queue = client.get("/api/queue")
    assert res_queue.status_code == 200
    q_data = res_queue.json()
    assert len(q_data["tasks"]) == 1
    assert q_data["tasks"][0]["id"] == task_id


def test_cancellation(client, manager):
    task = manager.add_task(
        url="https://example.com/fake.m3u8",
        title="Fake Task"
    )
    assert task.status in ["queued", "downloading"]

    res = client.post(f"/api/cancel/{task.id}")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True

    updated = manager.get_task(task.id)
    assert updated["status"] == "cancelled"


def test_clear_finished(client, manager):
    task = manager.add_task(url="https://example.com/fake.m3u8")
    manager.cancel_task(task.id)

    res = client.post("/api/clear")
    assert res.status_code == 200
    assert len(manager.get_all_tasks()) == 0


def test_clear_finished_keeps_failed_tasks(client, manager, monkeypatch):
    monkeypatch.setattr(manager, "_start_task_locked", lambda task: None)
    cleaned = []
    monkeypatch.setattr("server.downloader.cleanup_task_files", lambda task: cleaned.append(task.id))
    tasks = {}
    for status in ("completed", "failed", "cancelled", "queued", "paused"):
        task = DownloadTask(status, f"https://example.com/{status}.mp4")
        task.status = status
        tasks[status] = task
    with manager._lock:
        for task in tasks.values():
            manager.tasks[task.id] = task
            manager.task_order.append(task.id)
            # A cancelled task gave up its name when its files were cleaned up.
            if task.status != "cancelled":
                manager._reservations.reserve(task.id, task.id)

    res = client.post("/api/clear")

    assert res.status_code == 200
    remaining = [item["status"] for item in client.get("/api/queue").json()["tasks"]]
    assert remaining == ["failed", "queued", "paused"]
    assert {t.id for t in tasks.values() if t.id in manager._reservations} == {
        tasks[s].id for s in ("failed", "queued", "paused")
    }
    # Failed tasks keep their partial files so a retry can resume; a cancelled task was
    # cleaned up when it stopped.
    assert cleaned == []


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_clear_one_finished_task(client, manager, tmp_path, monkeypatch, status):
    task = DownloadTask("target", "https://example.com/target.mp4")
    task.status = status
    other = DownloadTask("other", "https://example.com/other.mp4")
    other.status = "paused"
    output = tmp_path / "target.mp4"
    output.write_bytes(b"downloaded video")
    task.filepath = str(output)
    cleaned = []
    monkeypatch.setattr("server.downloader.cleanup_task_files", lambda task: cleaned.append(task.id))
    with manager._lock:
        manager.tasks.update({task.id: task, other.id: other})
        manager.task_order.extend([task.id, other.id])
        if status != "cancelled":
            manager._reservations.reserve(task.id, "target")
        manager._reservations.reserve(other.id, "other")

    response = client.post(f"/api/clear/{task.id}")

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert [item["id"] for item in client.get("/api/queue").json()["tasks"]] == [other.id]
    assert manager.task_order == [other.id]
    assert task.id not in manager._reservations
    assert manager._reservations.get(other.id) == "other"
    assert output.read_bytes() == b"downloaded video"
    # A cleared failed task can no longer resume; a cancelled one was cleaned up when it stopped.
    assert cleaned == ([task.id] if status == "failed" else [])


@pytest.mark.parametrize("status", ["queued", "downloading", "processing", "pausing", "paused", "resuming", None])
def test_clear_task_rejects_unfinished_or_missing(client, manager, monkeypatch, status):
    monkeypatch.setattr(manager, "_start_task_locked", lambda task: None)
    task = DownloadTask("target", "https://example.com/target.mp4")
    with manager._lock:
        if status is not None:
            task.status = status
            manager.tasks[task.id] = task
            manager.task_order.append(task.id)
    response = client.post(f"/api/clear/{task.id}")
    assert response.status_code == 409
    assert response.json()["success"] is False
    assert (task.id in manager.tasks) == (status is not None)


@pytest.mark.parametrize(("action", "initial_status"), [
    ("cancel", "queued"),
    ("cancel", "paused"),
    ("clear_task", "failed"),
])
@pytest.mark.manual_dispatch
def test_file_cleanup_runs_outside_manager_lock(manager, monkeypatch, action, initial_status):
    # Deleting files can retry on locked files, so it must not stall every other manager call.
    lock_held = []
    monkeypatch.setattr(
        "server.downloader.cleanup_task_files",
        lambda task: lock_held.append(manager._lock.locked()),
    )
    task = DownloadTask("target", "https://example.com/target.mp4")
    task.status = initial_status
    with manager._lock:
        manager.tasks[task.id] = task
        manager.task_order.append(task.id)
        manager._reservations.reserve(task.id, "target")

    if action == "cancel":
        assert manager.cancel_task(task.id) is True
        assert task.status == "cancelled"
        assert task.completed_at is not None
    else:
        assert manager.clear_task(task.id) is True
        assert task.id not in manager.tasks

    assert lock_held == [False]
    assert task.id not in manager._reservations


def test_title_sanitization_and_generic_check():
    dirty_title = 'My Video: "Episode 1" <HD> / 2026? *special* | [m3u8]'
    clean = sanitize_filename(dirty_title)
    for char in '<>:"/\\|?*':
        assert char not in clean
    assert clean == "My Video Episode 1 HD 2026 special [m3u8]"

    assert is_generic_title("master") is True
    assert is_generic_title("index") is True
    assert is_generic_title("index-f2-v1-a1") is True
    assert is_generic_title("manifest") is True
    assert is_generic_title("Eliota Intelligence Analysis") is False


@pytest.mark.parametrize(("url", "expected"), [
    ("https://dood.re/e/xyz123", True),
    ("https://doodstream.com/d/abc456", True),
    ("https://dood.to/e/789", True),
    ("https://youtube.com/watch?v=123", False),
])
def test_doodstream_url_detection(url, expected):
    assert is_doodstream_url(url) == expected


def test_queue_endpoint_returns_providers_and_rematches(client, manager):
    task = manager.add_task(url="https://edge1.r66nv9ed.com/video.m3u8")
    assert task.provider_id == "r66nv9ed.com"

    res = client.get("/api/queue")
    assert res.status_code == 200
    data = res.json()
    assert "providers" in data
    assert len(data["tasks"]) == 1
    assert data["tasks"][0]["provider_id"] == "r66nv9ed.com"

    current_settings = load_settings()
    if "providers" not in current_settings:
        current_settings["providers"] = []
    current_settings["providers"].append({
        "id": "elliotintel",
        "name": "ElliotIntel",
        "patterns": ["*r66nv9ed.com*"],
        "max_concurrent": 2,
        "max_fragments": None,
        "request_delay_ms": None,
    })
    res_post = client.post(
        "/api/settings",
        content=json.dumps(current_settings),
        headers={"Content-Type": "application/json"}
    )
    assert res_post.status_code == 200

    updated = manager.get_task(task.id)
    assert updated["provider_id"] == "elliotintel"
    assert updated["provider"] == "ElliotIntel"
    assert updated["provider_limit"] == 2


def test_index_page(client):
    res = client.get("/")
    assert res.status_code == 200
    assert b"Video Stream Downloader" in res.content or b"settings" in res.content


def test_cancel_nonexistent_task_404(client):
    res = client.post("/api/cancel/nonexistent-task-id-12345")
    assert res.status_code == 404
    data = res.json()
    assert data["success"] is False
    assert "error" in data


def test_open_folder_success(client, monkeypatch, tmp_path):
    download_dir = tmp_path / "open_folder_test"
    download_dir.mkdir(parents=True, exist_ok=True)
    save_settings({"download_dir": str(download_dir)})

    opened = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    res = client.post("/api/open-folder")
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert len(opened) == 1


def test_open_folder_not_found(client, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self, **kwargs: False)
    res_missing = client.post("/api/open-folder")
    assert res_missing.status_code == 404
    assert res_missing.json()["success"] is False


def test_open_folder_error(client, monkeypatch, tmp_path, caplog):
    download_dir = tmp_path / "open_folder_err"
    download_dir.mkdir(parents=True, exist_ok=True)
    save_settings({"download_dir": str(download_dir)})

    def raise_err(p):
        raise OSError("Permission denied")
    monkeypatch.setattr("os.startfile", raise_err, raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("Permission denied")))

    with caplog.at_level(logging.WARNING, logger="video_dl.app"):
        res_err = client.post("/api/open-folder")
    assert res_err.status_code == 500
    assert res_err.json() == {
        "success": False,
        "error": "Could not open the folder; see the server log for details",
    }
    # The OS message is logged for the user to read, but never sent in the response.
    assert "Permission denied" in caplog.text


def test_open_file_endpoints(client, manager, monkeypatch, tmp_path, isolated_env, caplog):
    opened = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    # 1. Nonexistent task ID -> 404
    res = client.post("/api/open-file/ghost_task_9999")
    assert res.status_code == 404
    assert "Filepath not recorded" in res.json()["error"]

    # 2. Task with no filepath recorded -> 404
    task_nofile = manager.add_task(url="https://example.com/no_file")
    res_nofile = client.post(f"/api/open-file/{task_nofile.id}")
    assert res_nofile.status_code == 404
    assert "Filepath not recorded" in res_nofile.json()["error"]

    # 3. File recorded but missing on disk -> 404
    task_missing = manager.add_task(url="https://example.com/missing")
    task_missing.filepath = str(isolated_env["download_dir"] / "missing_video.mp4")
    res_missing = client.post(f"/api/open-file/{task_missing.id}")
    assert res_missing.status_code == 404
    assert "File does not exist" in res_missing.json()["error"]

    # 4. File recorded and exists on disk -> 200
    real_file = isolated_env["download_dir"] / "real_video.mp4"
    real_file.write_text("dummy video content")
    task_ok = manager.add_task(url="https://example.com/ok")
    task_ok.filepath = str(real_file)
    res_ok = client.post(f"/api/open-file/{task_ok.id}")
    assert res_ok.status_code == 200
    assert res_ok.json()["success"] is True
    assert len(opened) == 1

    # 5. Exception during opening -> 500
    def raise_err(p):
        raise OSError("Cannot open file")
    monkeypatch.setattr("os.startfile", raise_err, raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("Cannot open file")))

    with caplog.at_level(logging.WARNING, logger="video_dl.app"):
        res_err = client.post(f"/api/open-file/{task_ok.id}")
    assert res_err.status_code == 500
    assert res_err.json() == {
        "success": False,
        "error": "Could not open the file; see the server log for details",
    }
    assert "Cannot open file" in caplog.text



def test_read_version_uses_pyproject_project_version(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "streamdl"\nversion = "9.8.7"\n', encoding="utf-8")
    assert read_version(pyproject) == "9.8.7"


def test_importing_server_modules_leaves_logging_unconfigured():
    # A fresh interpreter, because pytest installs its own root handlers.
    code = (
        "import logging, server.app, server.downloader, server.engine;"
        "print(len(logging.getLogger().handlers), logging.getLogger('video_dl').level)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, check=True, cwd=Path(__file__).resolve().parents[2],
    )
    assert result.stdout.split() == ["0", str(logging.NOTSET)]


@pytest.mark.parametrize(("debug_env", "debug_setting", "expected_level"), [
    ("", False, logging.INFO),
    ("0", False, logging.INFO),
    ("1", False, logging.DEBUG),
    ("true", False, logging.DEBUG),
    ("YES", False, logging.DEBUG),
    ("", True, logging.DEBUG),
    ("0", True, logging.DEBUG),
])
def test_configure_logging_sets_video_dl_level(monkeypatch, debug_env, debug_setting, expected_level):
    monkeypatch.setenv("VIDEO_DL_DEBUG", debug_env)
    save_settings({"debug_logging": debug_setting})
    # A detached stand-in keeps the shared "video_dl" logger and its isEnabledFor cache untouched.
    video_dl_logger = logging.Logger("video_dl")  # noqa: LOG001 - must stay outside the shared logger registry
    real_get_logger = logging.getLogger
    real_level = real_get_logger("video_dl").level
    monkeypatch.setattr(
        logging, "getLogger", lambda name=None: video_dl_logger if name == "video_dl" else real_get_logger(name),
    )
    basic_config_calls = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: basic_config_calls.append(kwargs))
    configure_logging()
    assert video_dl_logger.level == expected_level
    assert [call["level"] for call in basic_config_calls] == [logging.INFO]
    assert real_get_logger("video_dl").level == real_level


def _ydl_verbose(tmp_path):
    task = DownloadTask("debug-opts", "https://example.com/v.mp4")
    return build_ydl_options(task, str(tmp_path), lambda d: None, lambda d: None)["verbose"]


def test_debug_logging_toggles_without_restart(client, tmp_path, caplog):
    video_dl_logger = logging.getLogger("video_dl")
    video_dl_logger.setLevel(logging.INFO)  # as configure_logging() leaves it at startup
    assert not _ydl_verbose(tmp_path)

    with caplog.at_level(logging.INFO):
        on = client.post("/api/settings", json={"debug_logging": True})
    assert on.status_code == 200
    assert on.json()["settings"]["debug_logging"] is True
    assert video_dl_logger.level == logging.DEBUG
    assert _ydl_verbose(tmp_path)
    assert load_settings(force_reload=True)["debug_logging"] is True
    assert "Debug logging enabled" in caplog.messages

    # Saving other settings keeps the stored choice.
    assert client.post("/api/settings", json={"max_concurrent": 2}).json()["settings"]["debug_logging"] is True
    assert video_dl_logger.level == logging.DEBUG

    caplog.clear()
    with caplog.at_level(logging.INFO):
        off = client.post("/api/settings", json={"debug_logging": False})
    assert off.json()["settings"]["debug_logging"] is False
    assert video_dl_logger.level == logging.INFO
    assert not _ydl_verbose(tmp_path)
    assert "Debug logging disabled" in caplog.messages


def test_debug_env_keeps_debug_logging_on(client, monkeypatch):
    monkeypatch.setenv("VIDEO_DL_DEBUG", "1")
    logging.getLogger("video_dl").setLevel(logging.DEBUG)  # as configure_logging() leaves it at startup
    response = client.post("/api/settings", json={"debug_logging": False})
    assert response.json()["settings"]["debug_logging"] is False
    assert logging.getLogger("video_dl").level == logging.DEBUG


@pytest.mark.parametrize(("debug_env", "forced"), [("", False), ("1", True)])
def test_dashboard_debug_toggle(client, monkeypatch, debug_env, forced):
    monkeypatch.setenv("VIDEO_DL_DEBUG", debug_env)
    html = client.get("/").text
    toggle = next(line for line in html.splitlines() if 'id="setting-debug-logging"' in line)
    assert ("disabled" in toggle) is forced
    assert ("checked" in toggle) is forced
    assert ("started with VIDEO_DL_DEBUG" in html) is forced


def _server_modules():
    """The import name of every module under server/, subpackages included."""
    root = Path(__file__).resolve().parents[2]
    return [
        ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        for path in sorted((root / "server").rglob("*.py"))
    ]


@pytest.mark.parametrize("module_name", _server_modules())
def test_server_loggers_follow_debug_switch(module_name):
    # configure_logging() only raises "video_dl" to DEBUG; loggers outside it ignore VIDEO_DL_DEBUG.
    module_logger = getattr(importlib.import_module(module_name), "logger", None)
    if module_logger is not None:
        assert module_logger.name.startswith("video_dl.")
