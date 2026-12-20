import errno
import json
from pathlib import Path
from typing import ClassVar, get_args

import pytest
from yt_dlp.utils import DownloadError

from server import diskspace, engine
from server.config import (
    DEFAULT_MIN_FREE_SPACE_MB,
    MAX_FREE_SPACE_MB,
    clamp_min_free_space_mb,
    load_settings,
    save_settings,
)
from server.diskspace import (
    ESTIMATE_RANK,
    DiskUsage,
    EstimateKind,
    InsufficientDiskSpaceError,
    SpaceEstimate,
    SpaceLedger,
    disk_summary,
    ensure_reserve,
    estimate_required_space,
    find_space_error,
    is_disk_full_error,
    probe_disk,
)
from server.engine import execute_download
from server.task import DownloadTask
from server.utils import staging_dir
from tests.ydl_fakes import ReplaysExtraction

MIB = 1024 * 1024
GIB = 1024 * MIB


def test_every_estimate_kind_has_its_own_rank():
    kinds = get_args(EstimateKind)
    assert set(ESTIMATE_RANK) == set(kinds)
    assert len(set(ESTIMATE_RANK.values())) == len(kinds)


@pytest.fixture(autouse=True)
def fresh_disk_cache():
    diskspace.clear_disk_cache()
    yield
    diskspace.clear_disk_cache()


def fake_disk(monkeypatch, free, total=100 * GIB, device=1):
    """Replace free-space probing; `free` may be an int or a callable returning one."""
    def probe(path):
        return DiskUsage(free=free() if callable(free) else free, total=total, device=device)
    monkeypatch.setattr(diskspace, "probe_disk", probe)


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ({"filesize": 1000}, SpaceEstimate(1000)),
        ({"filesize": 1000, "filesize_approx": 2000}, SpaceEstimate(1000)),
        ({"filesize_approx": 2000.7}, SpaceEstimate(2000, kind="approx")),
        # tbr is kbit/s: 800 kbit/s for 10 s is 1 MB.
        ({"tbr": 800, "duration": 10}, SpaceEstimate(1_000_000, kind="bitrate")),
        ({"filesize": 1000, "protocol": "m3u8_native"}, SpaceEstimate(1000, 1000)),
        (
            {"requested_formats": [{"filesize": 700}, {"filesize": 300}]},
            SpaceEstimate(1000, 1000),
        ),
        (
            {"duration": 10, "requested_formats": [{"tbr": 800}]},
            SpaceEstimate(1_000_000, kind="bitrate"),
        ),
        # A sum is only as good as its roughest part.
        (
            {"requested_formats": [{"filesize": 700}, {"filesize_approx": 300}]},
            SpaceEstimate(1000, 1000, kind="approx"),
        ),
        # A part of unknown size falls back to the top-level estimate.
        (
            {"filesize_approx": 5000, "requested_formats": [{"filesize": 700}, {}]},
            SpaceEstimate(5000, kind="approx"),
        ),
        ({"title": "no size"}, None),
        ({"filesize": 0, "filesize_approx": None}, None),
        ({"filesize": True}, None),
        (None, None),
        ("not a dict", None),
    ],
)
def test_estimate_required_space(info, expected):
    assert estimate_required_space(info) == expected


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        # 192 kbit/s for 100 s is a 2.4 MB MP3 written beside the 5 MB source.
        ({"filesize": 5_000_000, "duration": 100}, SpaceEstimate(5_000_000, 2_400_000)),
        # Without a duration the converted file is assumed as large as the source.
        ({"filesize": 5_000_000}, SpaceEstimate(5_000_000, 5_000_000)),
        # HLS audio is remuxed and then converted: both copies are counted.
        ({"filesize": 1_000_000, "duration": 10, "protocol": "m3u8"}, SpaceEstimate(1_000_000, 1_240_000)),
        ({"filesize_approx": 5_000_000}, SpaceEstimate(5_000_000, 5_000_000, kind="approx")),
        ({"title": "no size", "duration": 100}, None),
    ],
)
def test_estimate_counts_audio_extraction_output(info, expected):
    assert estimate_required_space(info, extract_audio_kbps=192) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (750, 750),
        ("2048", 2048),
        (12.9, 12),
        (-5, 0),
        (MAX_FREE_SPACE_MB + 1, MAX_FREE_SPACE_MB),
        ("lots", DEFAULT_MIN_FREE_SPACE_MB),
        (None, DEFAULT_MIN_FREE_SPACE_MB),
        (True, DEFAULT_MIN_FREE_SPACE_MB),
        ([1024], DEFAULT_MIN_FREE_SPACE_MB),
        (float("inf"), DEFAULT_MIN_FREE_SPACE_MB),
    ],
)
def test_clamp_min_free_space_mb(value, expected):
    assert clamp_min_free_space_mb(value) == expected


def test_min_free_space_setting_round_trips(isolated_env):
    assert load_settings()["min_free_space_mb"] == DEFAULT_MIN_FREE_SPACE_MB
    assert save_settings({"min_free_space_mb": 2048})["min_free_space_mb"] == 2048
    assert load_settings(force_reload=True)["min_free_space_mb"] == 2048
    assert save_settings({"max_concurrent": 2})["min_free_space_mb"] == 2048

    data = json.loads(isolated_env["settings_file"].read_text(encoding="utf-8"))
    data["min_free_space_mb"] = "garbage"
    isolated_env["settings_file"].write_text(json.dumps(data), encoding="utf-8")
    assert load_settings(force_reload=True)["min_free_space_mb"] == DEFAULT_MIN_FREE_SPACE_MB


@pytest.mark.parametrize(
    ("value", "status"),
    [(0, 200), (1024, 200), (MAX_FREE_SPACE_MB, 200), (-1, 422), (MAX_FREE_SPACE_MB + 1, 422)],
)
def test_settings_api_validates_min_free_space(client, value, status):
    response = client.post("/api/settings", json={"min_free_space_mb": value})
    assert response.status_code == status
    if status == 200:
        assert response.json()["settings"]["min_free_space_mb"] == value
        assert client.get("/api/settings").json()["settings"]["min_free_space_mb"] == value


def test_probe_disk_reads_real_filesystem(tmp_path):
    usage = probe_disk(str(tmp_path))
    assert usage is not None
    assert 0 <= usage.free <= usage.total
    # A folder that does not exist yet reports its closest existing parent's filesystem.
    nested = probe_disk(str(tmp_path / "not" / "created" / "yet"))
    assert nested is not None
    assert nested.device == usage.device
    assert probe_disk("") is None


def test_disk_summary_flags_low_space(monkeypatch):
    fake_disk(monkeypatch, free=100 * MIB, total=400 * MIB)
    summary = disk_summary("/downloads", min_free_bytes=500 * MIB)
    assert summary is not None
    assert summary["free_bytes"] == 100 * MIB
    assert summary["total_bytes"] == 400 * MIB
    assert summary["free_str"] == "100.0 MB"
    assert summary["used_percent"] == 75.0
    assert summary["low"] is True
    other = disk_summary("/elsewhere", min_free_bytes=0)
    assert other is not None
    assert other["low"] is False

    monkeypatch.setattr(diskspace, "probe_disk", lambda path: None)
    assert disk_summary("/unreadable", min_free_bytes=0) is None


def test_queue_and_status_report_download_folder_space(client, isolated_env):
    queue_disk = client.get("/api/queue").json()["disk"]
    assert queue_disk["path"] == str(isolated_env["download_dir"])
    assert queue_disk["total_bytes"] >= queue_disk["free_bytes"] >= 0
    assert queue_disk["min_free_bytes"] == DEFAULT_MIN_FREE_SPACE_MB * MIB
    assert client.get("/api/status").json()["disk"]["path"] == queue_disk["path"]


def test_queue_reports_missing_disk_info_as_null(client, monkeypatch):
    monkeypatch.setattr(diskspace, "probe_disk", lambda path: None)
    assert client.get("/api/queue").json()["disk"] is None


def test_ledger_refuses_download_that_does_not_fit(monkeypatch, tmp_path):
    fake_disk(monkeypatch, free=1 * GIB)
    ledger = SpaceLedger()
    ledger.claim("fits", str(tmp_path), SpaceEstimate(400 * MIB), set(), min_free_bytes=500 * MIB)

    with pytest.raises(InsufficientDiskSpaceError) as excinfo:
        # The first claim still owes 400 MiB, leaving 624 MiB: not enough for 200 + 500.
        ledger.claim("second", str(tmp_path), SpaceEstimate(200 * MIB), set(), min_free_bytes=500 * MIB)
    message = str(excinfo.value)
    assert "Not enough disk space" in message
    assert "200.0 MB" in message
    assert "500.0 MB" in message
    assert "set aside for other running downloads" in message

    ledger.release("fits")
    ledger.claim("second", str(tmp_path), SpaceEstimate(200 * MIB), set(), min_free_bytes=500 * MIB)


def test_ledger_counts_written_bytes_and_partial_files(monkeypatch, tmp_path):
    fake_disk(monkeypatch, free=1 * GIB)
    ledger = SpaceLedger()
    part = tmp_path / "video.mp4.part"
    files = {str(part)}
    ledger.claim("running", str(tmp_path), SpaceEstimate(800 * MIB), files, min_free_bytes=0)
    part.write_bytes(b"\0" * MIB)
    assert ledger._claims["running"].outstanding() == 799 * MIB

    # A resumed download only needs what is still missing from its partial file.
    resumed = {str(part)}
    fake_disk(monkeypatch, free=300 * MIB)
    ledger.release("running")
    with pytest.raises(InsufficientDiskSpaceError):
        ledger.claim("resumed", str(tmp_path), SpaceEstimate(302 * MIB), resumed, min_free_bytes=0)
    ledger.claim("resumed", str(tmp_path), SpaceEstimate(301 * MIB), resumed, min_free_bytes=0)


def test_ledger_ignores_claims_on_other_filesystems(monkeypatch, tmp_path):
    ledger = SpaceLedger()
    fake_disk(monkeypatch, free=1 * GIB, device=1)
    ledger.claim("disk-a", str(tmp_path), SpaceEstimate(900 * MIB), set(), min_free_bytes=0)
    fake_disk(monkeypatch, free=1 * GIB, device=2)
    ledger.claim("disk-b", str(tmp_path), SpaceEstimate(900 * MIB), set(), min_free_bytes=0)


@pytest.mark.parametrize(
    ("free", "estimate", "refused"),
    [
        (600 * MIB, None, False),
        (400 * MIB, None, True),
        (10 * GIB, SpaceEstimate(9 * GIB), False),
        (10 * GIB, SpaceEstimate(5 * GIB, 5 * GIB), True),
    ],
)
def test_ledger_admission_matrix(monkeypatch, tmp_path, free, estimate, refused):
    fake_disk(monkeypatch, free=free)
    def claim():
        SpaceLedger().claim("t", str(tmp_path), estimate, set(), min_free_bytes=500 * MIB)

    if refused:
        with pytest.raises(InsufficientDiskSpaceError):
            claim()
    else:
        claim()


def test_ledger_skips_check_when_disk_is_unreadable(monkeypatch, tmp_path):
    monkeypatch.setattr(diskspace, "probe_disk", lambda path: None)
    SpaceLedger().claim("t", str(tmp_path), SpaceEstimate(10**18), set(), min_free_bytes=10**18)


def test_ensure_reserve(monkeypatch, tmp_path):
    fake_disk(monkeypatch, free=100 * MIB)
    ensure_reserve(str(tmp_path), 0)
    ensure_reserve(str(tmp_path), 100 * MIB)
    with pytest.raises(InsufficientDiskSpaceError, match=r"below the 500\.0 MB reserve"):
        ensure_reserve(str(tmp_path), 500 * MIB)


def wrapped(err: Exception) -> DownloadError:
    """Wrap `err` the way yt-dlp's report_error does, with a real traceback."""
    try:
        raise err
    except Exception as caught:  # noqa: BLE001 - re-raised only to attach a traceback
        tb = caught.__traceback__
        assert tb is not None
        return DownloadError(f"ERROR: {caught}", exc_info=(type(caught), caught, tb))


def test_error_helpers_see_through_ytdlp_wrapping():
    space = InsufficientDiskSpaceError("full")
    assert find_space_error(wrapped(space)) is space
    assert find_space_error(DownloadError("other")) is None

    enospc = OSError(errno.ENOSPC, "No space left on device")
    assert is_disk_full_error(wrapped(enospc))
    assert is_disk_full_error(OSError(28, "There is not enough space on the disk"))
    assert not is_disk_full_error(OSError(errno.EACCES, "Permission denied"))
    assert not is_disk_full_error(None)


class SizedYDL(ReplaysExtraction):
    """Fake YoutubeDL that reports a known size up front, then writes a partial file with progress."""

    filesize: ClassVar[int] = 0
    duration: ClassVar[float | None] = None
    downloads: ClassVar[int] = 0
    on_progress: ClassVar = None
    raise_on_download: ClassVar[BaseException | None] = None

    def __init__(self, opts):
        self.opts = opts
        self.params = {"outtmpl": {"default": opts["outtmpl"]}, "paths": opts["paths"]}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def prepare_filename(self, info, dir_type=""):
        # Mirrors yt-dlp: the template is relative to paths["home"], and dir_type="temp"
        # places it in the staging folder below it.
        paths = self.params["paths"]
        name = self.params["outtmpl"]["default"].replace("%(ext)s", "mp4")
        return str(Path(paths["home"]) / paths.get(dir_type, "") / name)

    def extract_info(self, url, download=True):
        if not download:
            return {"title": "Sized", "ext": "mp4", "filesize": SizedYDL.filesize, "duration": SizedYDL.duration}
        SizedYDL.downloads += 1
        if SizedYDL.raise_on_download is not None:
            raise SizedYDL.raise_on_download
        target = self.prepare_filename({})
        staged = self.prepare_filename({}, "temp")
        Path(staged).parent.mkdir(exist_ok=True, parents=True)
        part = staged + ".part"
        for step in range(1, 4):
            Path(part).write_bytes(b"\0" * step * 1024)
            if SizedYDL.on_progress:
                SizedYDL.on_progress(step)
            for hook in self.opts["progress_hooks"]:
                hook({"status": "downloading", "filename": staged, "tmpfilename": part,
                      "downloaded_bytes": step * 1024, "total_bytes": 3 * 1024})
        Path(part).replace(staged)
        for hook in self.opts["progress_hooks"]:
            hook({"status": "finished", "filename": staged})
        Path(staged).replace(target)
        return {"title": "Sized", "_filename": target}


@pytest.fixture
def sized_ydl(monkeypatch):
    monkeypatch.setattr(SizedYDL, "filesize", 0)
    monkeypatch.setattr(SizedYDL, "duration", None)
    monkeypatch.setattr(SizedYDL, "downloads", 0)
    monkeypatch.setattr(SizedYDL, "on_progress", None)
    monkeypatch.setattr(SizedYDL, "raise_on_download", None)
    monkeypatch.setattr(engine.yt_dlp, "YoutubeDL", SizedYDL)
    return SizedYDL


def run_task(tmp_path, task_id="disk-task", quality="best"):
    task = DownloadTask(task_id, "https://example.com/v.mp4", title="Disk Video", quality=quality)
    execute_download(task, str(tmp_path), resolver=lambda url, headers: None)
    return task


def test_download_refused_when_estimate_exceeds_free_space(sized_ydl, monkeypatch, tmp_path):
    save_settings({"min_free_space_mb": 100})
    sized_ydl.filesize = 2 * GIB
    fake_disk(monkeypatch, free=1 * GIB)

    task = run_task(tmp_path)

    assert task.status == "failed"
    assert sized_ydl.downloads == 0
    assert task.error_message is not None
    assert task.error_message.startswith(f"Not enough disk space in {tmp_path}")
    assert "about 2.0 GB plus the 100.0 MB free-space reserve" in task.error_message
    assert "1.0 GB is available" in task.error_message
    assert task.completed_at is not None
    assert not diskspace.SPACE_LEDGER._claims


def test_download_refused_below_reserve_when_size_unknown(sized_ydl, monkeypatch, tmp_path):
    save_settings({"min_free_space_mb": 500})
    fake_disk(monkeypatch, free=100 * MIB)

    task = run_task(tmp_path)

    assert task.status == "failed"
    assert sized_ydl.downloads == 0
    assert "needs the 500.0 MB free-space reserve" in (task.error_message or "")


@pytest.mark.parametrize(("quality", "refused"), [("audio", True), ("best", False)])
def test_audio_extraction_output_counts_towards_space(sized_ydl, monkeypatch, tmp_path, quality, refused):
    save_settings({"min_free_space_mb": 0})
    # A 600 MiB source fits in 1 GiB, but an hour-long 192 kbit/s MP3 (~82 MiB) on
    # top of it does not once 400 MiB is already held back for another download.
    sized_ydl.filesize = 600 * MIB
    sized_ydl.duration = 3600
    fake_disk(monkeypatch, free=1 * GIB)
    monkeypatch.setattr(diskspace.SPACE_LEDGER, "_claims", {
        "other": diskspace._Claim(device=1, need=400 * MIB, baseline=0, files=set()),
    })

    task = run_task(tmp_path, quality=quality)

    if refused:
        assert task.status == "failed"
        assert sized_ydl.downloads == 0
        assert "about 682.4 MB" in (task.error_message or "")
    else:
        assert task.status == "completed", task.error_message
        assert sized_ydl.downloads == 1


def test_download_proceeds_when_it_fits(sized_ydl, monkeypatch, tmp_path):
    save_settings({"min_free_space_mb": 100})
    sized_ydl.filesize = 3 * 1024
    fake_disk(monkeypatch, free=1 * GIB)

    task = run_task(tmp_path)

    assert task.status == "completed", task.error_message
    assert sized_ydl.downloads == 1
    assert task.file_size == 3 * 1024
    # The worker's own pre-extraction records the size it estimated.
    assert (task.estimated_bytes, task.size_checked) == (3 * 1024, True)
    assert not diskspace.SPACE_LEDGER._claims


def test_running_download_stops_when_space_drops_below_reserve(sized_ydl, monkeypatch, tmp_path):
    save_settings({"min_free_space_mb": 100})
    monkeypatch.setattr(engine, "DISK_CHECK_INTERVAL_SECONDS", 0)
    free = {"bytes": 1 * GIB}
    fake_disk(monkeypatch, free=lambda: free["bytes"])
    sized_ydl.on_progress = lambda step: free.update(bytes=50 * MIB if step >= 2 else 1 * GIB)

    task = run_task(tmp_path)

    assert task.status == "failed"
    assert (task.error_message or "").startswith("Download stopped: free space")
    assert "below the 100.0 MB reserve" in (task.error_message or "")
    # The partial file stays in the staging folder so Retry can resume once space is freed.
    assert (Path(staging_dir(str(tmp_path))) / "Disk Video.mp4.part").exists()
    assert not (tmp_path / "Disk Video.mp4").exists()


def test_disk_full_os_error_gets_readable_message(sized_ydl, monkeypatch, tmp_path):
    save_settings({"min_free_space_mb": 0})
    enospc = OSError(errno.ENOSPC, "No space left on device")
    sized_ydl.raise_on_download = wrapped(enospc)

    task = run_task(tmp_path)

    assert task.status == "failed"
    assert (task.error_message or "").startswith(f"Disk full: no space left in {tmp_path}")


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.mark.parametrize(
    ("disk", "value", "note", "low"),
    [
        (
            {"path": "D:/Videos", "free_bytes": 50 * GIB, "total_bytes": 200 * GIB, "free_str": "50.0 GB",
             "total_str": "200.0 GB", "used_percent": 75.0, "min_free_bytes": 500 * MIB,
             "min_free_str": "500.0 MB", "low": False},
            "50.0 GB", "of 200.0 GB · 75% used", False,
        ),
        (
            {"path": "D:/Videos", "free_bytes": 100 * MIB, "total_bytes": 200 * GIB, "free_str": "100.0 MB",
             "total_str": "200.0 GB", "used_percent": 99.9, "min_free_bytes": 500 * MIB,
             "min_free_str": "500.0 MB", "low": True},
            "100.0 MB", "Below 500.0 MB reserve · new downloads refused", True,
        ),
        (None, "--", "Free space unavailable", False),
    ],
    ids=["plenty", "low", "unknown"],
)
def test_dashboard_shows_free_space(browser, disk, value, note, low):
    from playwright.sync_api import expect

    root = Path(__file__).resolve().parents[2] / "server"
    base = "http://localhost:17921"
    page = browser.new_page()
    page.add_init_script("""
        window.EventSource = class {
            addEventListener(name, callback) {
                if (name === 'queue') fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify(data) }));
            }
            close() {}
        };
    """)
    page.route("**/*", lambda route: route.abort())
    page.route(f"{base}/", lambda route: route.fulfill(
        content_type="text/html", body=(root / "templates" / "index.html").read_text(encoding="utf-8")))
    page.route(f"{base}/static/js/*.js", lambda route: route.fulfill(
        content_type="application/javascript",
        body=(root / "static" / "js" / route.request.url.rsplit("/", 1)[-1]).read_text(encoding="utf-8")))
    page.route(f"{base}/api/queue", lambda route: route.fulfill(json={"tasks": [], "providers": [], "disk": disk}))
    try:
        page.goto(f"{base}/")
        expect(page.locator("#stat-disk-free")).to_have_text(value)
        expect(page.locator("#stat-disk-note")).to_have_text(note)
        card = page.locator("#stat-disk-card")
        if low:
            expect(card).to_have_class("stat-card disk-card disk-low")
        else:
            expect(card).to_have_class("stat-card disk-card")
        if disk:
            expect(page.locator("#stat-disk-meter")).to_have_attribute("aria-valuenow", f"{disk['used_percent']:g}")
    finally:
        page.close()
