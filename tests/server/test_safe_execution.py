import uuid
from pathlib import Path

import pytest

from server.app import SAFE_MEDIA_EXTENSIONS, containment_error, open_with_default_app
from server.task import DownloadTask


def create_mock_task(manager, filepath: str | None = None) -> DownloadTask:
    task = DownloadTask(task_id=uuid.uuid4().hex[:8], url="https://example.com/test.mp4")
    task.status = "completed"
    task.filepath = filepath
    with manager._lock:
        manager.tasks[task.id] = task
        manager.task_order.append(task.id)
    return task


@pytest.mark.parametrize(("target", "allow_base", "expected"), [
    ("downloads/video.mp4", True, None),
    ("downloads/sub/clip.mkv", False, None),
    ("downloads", True, None),
    ("downloads", False, "Access denied: file is outside download directory"),
    ("other/video.mp4", True, "Access denied: file is outside download directory"),
    # A sibling folder that merely shares the prefix is outside.
    ("downloads2/video.mp4", True, "Access denied: file is outside download directory"),
])
def test_containment_error(tmp_path, target, allow_base, expected):
    base = str(tmp_path / "downloads")
    assert containment_error(base, str(tmp_path / target), "file", allow_base=allow_base) == expected


def test_open_file_path_traversal_blocked(client, manager, isolated_env, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    outside_dir = isolated_env["download_dir"].parent / "outside_dir"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_file = outside_dir / "secret.mp4"
    outside_file.write_text("dummy")

    task = create_mock_task(manager, filepath=str(outside_file))

    res = client.post(f"/api/open-file/{task.id}")
    assert res.status_code == 403
    data = res.json()
    assert data["success"] is False
    assert "outside download directory" in data["error"].lower()
    assert len(opened) == 0


@pytest.mark.parametrize("unsafe_name", [
    "malware.exe",
    "script.bat",
    "payload.cmd",
    "exploit.ps1",
    "macro.vbs",
    "installer.msi",
    "reverse_shell.sh",
    "danger.js",
    "danger.py",
    "shortcut.lnk",
    "link.url",
    "launcher.desktop",
    "screensaver.scr",
    "app.hta",
    "MALWARE.EXE",
    "video.mp4.exe",
    "no_extension",
])
def test_open_file_unsafe_extension_blocked(client, manager, isolated_env, monkeypatch, unsafe_name: str):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    evil_file = isolated_env["download_dir"] / unsafe_name
    evil_file.write_text("evil contents")

    task = create_mock_task(manager, filepath=str(evil_file))

    res = client.post(f"/api/open-file/{task.id}")
    assert res.status_code == 403
    data = res.json()
    assert data["success"] is False
    assert "unsafe file extension" in data["error"].lower()
    assert len(opened) == 0


def test_open_file_directory_target_rejected(client, manager, isolated_env, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    sub_dir = isolated_env["download_dir"] / "subfolder.mp4"
    sub_dir.mkdir(parents=True, exist_ok=True)

    task = create_mock_task(manager, filepath=str(sub_dir))

    res = client.post(f"/api/open-file/{task.id}")
    assert res.status_code in [400, 403]
    data = res.json()
    assert data["success"] is False
    assert len(opened) == 0


@pytest.mark.parametrize("media_name", [
    *(f"media.{ext}" for ext in sorted(SAFE_MEDIA_EXTENSIONS)),
    "VIDEO.MP4",
    "archive.exe.mp4",
])
def test_open_file_safe_media_allowed(client, manager, isolated_env, monkeypatch, media_name: str):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    media_file = isolated_env["download_dir"] / media_name
    media_file.write_text("media contents")

    task = create_mock_task(manager, filepath=str(media_file))

    res = client.post(f"/api/open-file/{task.id}")
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert len(opened) == 1
    assert Path(opened[0]).resolve() == media_file.resolve()


def test_open_folder_traversal_blocked(client, isolated_env, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    res = client.post(
        "/api/open-folder",
        json={"folder": "../../.."},
    )
    assert res.status_code == 403
    data = res.json()
    assert data["success"] is False
    assert "outside download directory" in data["error"].lower()
    assert len(opened) == 0


def test_open_folder_file_target_rejected(client, isolated_env, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    file_target = isolated_env["download_dir"] / "test_file.txt"
    file_target.write_text("not a folder")

    res = client.post(
        "/api/open-folder",
        json={"folder": "test_file.txt"},
    )
    assert res.status_code == 400
    data = res.json()
    assert data["success"] is False
    assert "not a directory" in data["error"].lower()
    assert len(opened) == 0


def test_open_folder_subfolder_success(client, isolated_env, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kwargs: opened.append(args[1]))

    sub = isolated_env["download_dir"] / "season1"
    sub.mkdir(parents=True, exist_ok=True)

    res = client.post(
        "/api/open-folder",
        json={"folder": "season1"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert len(opened) == 1
    assert Path(opened[0]).resolve() == sub.resolve()


@pytest.mark.parametrize(("os_name", "platform", "expected"), [
    ("nt", "win32", ("startfile", "/media/video.mp4")),
    ("posix", "darwin", ("popen", ["open", "/media/video.mp4"])),
    ("posix", "linux", ("popen", ["xdg-open", "/media/video.mp4"])),
])
def test_open_with_default_app_uses_platform_opener(monkeypatch, os_name, platform, expected):
    calls: list[tuple] = []
    monkeypatch.setattr("server.app.os.name", os_name)
    monkeypatch.setattr("server.app.sys.platform", platform)
    monkeypatch.setattr("server.app.os.startfile", lambda p: calls.append(("startfile", p)), raising=False)
    monkeypatch.setattr("server.app.subprocess.Popen", lambda args, **kwargs: calls.append(("popen", args)))

    open_with_default_app("/media/video.mp4")

    assert calls == [expected]
