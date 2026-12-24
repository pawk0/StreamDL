import logging
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, override

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.sse import EventSourceResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.types import DecoratedCallable
from starlette.responses import Response
from starlette.types import Scope

from server.config import (
    ALLOWED_HOSTS,
    DEFAULT_ALLOWED_ORIGIN_PATTERNS,
    MAX_CONCURRENT,
    MAX_CONCURRENT_FRAGMENTS,
    MAX_FREE_SPACE_MB,
    MAX_REQUEST_DELAY_MS,
    MIN_CONCURRENT,
    MIN_CONCURRENT_FRAGMENTS,
    MIN_FREE_SPACE_MB,
    MIN_REQUEST_DELAY_MS,
    SERVER_PORT,
    SettingsConflictError,
    SettingsSaveError,
    load_settings,
    save_settings,
)
from server.diagnostics import apply_debug_logging, console_safe, debug_forced
from server.downloader import AlreadyDownloadedError, DownloadManager, DuplicateTaskError, QueueMove
from server.events import QueuePublisher
from server.log_privacy import PrivateLogFormatter, apply_log_redaction, recent_log, redact_handlers
from server.models import (
    ActionResponse,
    DomainError,
    DownloadRequest,
    FolderRequest,
    QueueResponse,
    SettingsPatch,
    StatusResponse,
)
from server.queue_view import queue_snapshot, queue_summary
from server.utils import get_header
from server.version import APP_VERSION

logger = logging.getLogger("video_dl.app")

router = APIRouter()


class RevalidatingStaticFiles(StaticFiles):
    """Static files that browsers must revalidate on every load.

    Without Cache-Control, browsers cache heuristically from Last-Modified and keep
    serving stale CSS/JS after an edit. "no-cache" still caches but always asks the
    server first, so unchanged files cost only an ETag round trip (304).
    """

    @override
    def file_response(
        self,
        full_path: os.PathLike[str] | str,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response

def error_response(message: str, status_code: int, **fields: Any) -> JSONResponse:
    """A DomainError body for a request the server refuses; `fields` are its optional fields."""
    return JSONResponse({"success": False, "error": message, **fields}, status_code=status_code)


def error_responses(*status_codes: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses` entry documenting DomainError bodies for these status codes."""
    return {code: {"model": DomainError} for code in status_codes}


def action_route(
    path: str, *error_codes: int, method: str = "POST"
) -> Callable[[DecoratedCallable], DecoratedCallable]:
    """Register an endpoint answering with an ActionResponse.

    `error_codes` are the statuses whose DomainError bodies the endpoint documents.
    """
    return router.api_route(
        path,
        methods=[method],
        response_model=ActionResponse,
        response_model_exclude_unset=True,
        responses=error_responses(*error_codes),
    )


def transition_result(
    manager: DownloadManager, task_id: str, changed: bool, refusal: str
) -> dict[str, Any] | JSONResponse:
    """The task after a successful state change, or a 409 with `refusal` when it was refused."""
    if changed:
        return {"success": True, "task": manager.get_task(task_id)}
    return error_response(refusal, 409)


def containment_error(base: str, target: str, kind: str, allow_base: bool = True) -> str | None:
    """Why the resolved `target` is refused for lying outside the resolved `base`, or None."""
    norm_base = os.path.normcase(base)
    norm_target = os.path.normcase(target)
    try:
        inside = os.path.commonpath([norm_base, norm_target]) == norm_base
    except ValueError:
        return f"Access denied: {kind} is on a different drive"
    if inside and (allow_base or norm_target != norm_base):
        return None
    return f"Access denied: {kind} is outside download directory"


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def get_manager(request: Request) -> DownloadManager:
    return request.app.state.manager


Manager = Annotated[DownloadManager, Depends(get_manager)]


def open_with_default_app(path: str) -> None:
    """Open an absolute file or folder path in the OS's default app or file manager."""
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - absolute path, contained in the download dir by callers
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])  # noqa: S603, S607 - fixed OS opener, absolute contained path
    else:
        subprocess.Popen(["xdg-open", path])  # noqa: S603, S607 - fixed OS opener, absolute contained path


SAFE_MEDIA_EXTENSIONS = frozenset(
    [
        "mp4",
        "mkv",
        "webm",
        "avi",
        "mov",
        "wmv",
        "flv",
        "m4v",
        "ts",
        "m2ts",
        "mpg",
        "mpeg",
        "mp3",
        "m4a",
        "flac",
        "wav",
        "aac",
        "ogg",
        "opus",
        "wma",
        "mka",
        "srt",
        "vtt",
        "ass",
        "ssa",
    ]
)


# Bounds rendered into the dashboard's settings inputs, so its scripts never hard-code them.
FORM_LIMITS = {
    "concurrent": {"min": MIN_CONCURRENT, "max": MAX_CONCURRENT},
    "fragments": {"min": MIN_CONCURRENT_FRAGMENTS, "max": MAX_CONCURRENT_FRAGMENTS},
    "free_space_mb": {"min": MIN_FREE_SPACE_MB, "max": MAX_FREE_SPACE_MB},
    "request_delay_ms": {"min": MIN_REQUEST_DELAY_MS, "max": MAX_REQUEST_DELAY_MS},
}


@router.get("/")
def index(request: Request):
    settings = load_settings()
    return templates.TemplateResponse(
        request, "index.html", {"settings": settings, "limits": FORM_LIMITS, "debug_forced": debug_forced()},
    )


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    # Browsers probe /favicon.ico regardless of <link rel="icon">; point them at the static copy.
    return RedirectResponse("/static/favicon.ico", status_code=308)


@router.get("/api/status", response_model=StatusResponse)
def get_status(manager: Manager):
    tasks = manager.get_all_tasks()
    return {
        "status": "online",
        "version": APP_VERSION,
        **queue_summary(load_settings(), tasks),
        "completed_count": sum(t["status"] == "completed" for t in tasks),
        "total_tasks": len(tasks),
    }


@action_route("/api/download", 400, 409)
@action_route("/download", 400, 409)
def queue_download(
    body: DownloadRequest, manager: Manager, accept_language: Annotated[str | None, Header()] = None,
):
    headers = dict(body.headers or {})
    if body.referer and not get_header(headers, "Referer"):
        headers["Referer"] = body.referer
    # A stream queued before it was played has no captured request to take the language from, and
    # some CDNs refuse a link requested without the language of the browser it was issued to. The
    # extension's own request carries that exact value; a captured User-Agent marks such requests.
    if accept_language and get_header(headers, "User-Agent") and not get_header(headers, "Accept-Language"):
        headers["Accept-Language"] = accept_language
    settings = load_settings()
    try:
        task = manager.add_task(
            url=body.url,
            title=body.title,
            quality=body.quality or settings["default_quality"],
            fmt=body.format or settings["default_format"],
            headers=headers,
            provider_name=body.provider,
            page_url=body.page_url,
            size_hint=body.size_hint,
            size_estimate=body.size_estimate,
            warn_if_downloaded=body.warn_if_downloaded,
        )
    # Exception text stays in the log, redacted and on one line (it can quote the request's
    # title): responses carry only fixed messages.
    except DuplicateTaskError as e:
        logger.info("Refused duplicate download: %s", console_safe(str(e)))
        return error_response("This download is already queued or downloading", 409)
    except AlreadyDownloadedError as e:
        logger.info("Asking before downloading again: %s", console_safe(str(e)))
        return error_response(
            "You already downloaded this in the same quality and format", 409, already_downloaded=True
        )
    except ValueError as e:
        logger.warning("Refused download request: %s", console_safe(str(e)))
        return error_response("Invalid download request; see the server log for details", 400)

    return {
        "success": True,
        "message": f"Added to queue (Task {task.id})",
        "task": task.to_dict(),
    }


@router.get("/api/queue", response_model=QueueResponse)
def get_queue(manager: Manager):
    return queue_snapshot(manager)


@action_route("/api/cancel/{task_id}", 404)
def cancel_task(task_id: str, manager: Manager):
    success = manager.cancel_task(task_id)
    if success:
        return {"success": True, "message": f"Task {task_id} cancelled"}
    return error_response("Task not found or already finished", 404)


@action_route("/api/pause/{task_id}", 409)
def pause_task(task_id: str, manager: Manager):
    return transition_result(manager, task_id, manager.pause_task(task_id), "Task not found or cannot be paused")


@action_route("/api/resume/{task_id}", 409)
def resume_task(task_id: str, manager: Manager):
    return transition_result(manager, task_id, manager.resume_task(task_id), "Task not found or cannot be resumed")


@action_route("/api/start/{task_id}", 409)
def start_task(task_id: str, manager: Manager):
    return transition_result(manager, task_id, manager.start_task(task_id), "Task not found or not queued")


@action_route("/api/move/{task_id}", 409)
def move_task(task_id: str, to: QueueMove, manager: Manager):
    return transition_result(manager, task_id, manager.move_task(task_id, to), "Task not found or not queued")


@action_route("/api/retry/{task_id}", 409)
def retry_task(task_id: str, manager: Manager):
    try:
        retried = manager.retry_task(task_id)
    except DuplicateTaskError as e:
        logger.info("Refused retry: %s", console_safe(str(e)))
        return error_response(
            "Another download with the same name or URL is already queued or downloading", 409
        )
    return transition_result(manager, task_id, retried, "Task not found, has not failed or is still stopping")


@action_route("/api/clear")
def clear_tasks(manager: Manager):
    manager.clear_finished()
    return {"success": True, "message": "Cleared finished tasks"}


@action_route("/api/clear/{task_id}", 409)
def clear_task(task_id: str, manager: Manager):
    if manager.clear_task(task_id):
        return {"success": True, "message": f"Task {task_id} cleared"}
    return error_response("Task not found or not finished", 409)


@action_route("/api/settings", method="GET")
def manage_settings():
    return {"success": True, "settings": load_settings()}


@router.get("/api/logs", response_class=PlainTextResponse)
def get_logs():
    """The server's latest log lines with websites, titles and folders redacted, for sharing."""
    return PlainTextResponse(recent_log(), headers={"Cache-Control": "no-store"})


# Held from a save until it is applied, so overlapping updates apply in the order they were saved.
_settings_update_lock = threading.Lock()


@action_route("/api/settings", 409, 500)
def update_settings(body: SettingsPatch, manager: Manager):
    patch = body.model_dump(exclude_unset=True)
    expected_providers = patch.pop("expected_providers", None)
    try:
        with _settings_update_lock:
            updated = save_settings(patch, expected_providers)
            manager.rematch_providers(updated)
            apply_log_redaction(updated["redact_logs"], updated["download_dir"])
            apply_debug_logging(updated["debug_logging"])
    except SettingsConflictError:
        return error_response(
            "The providers were changed elsewhere, such as in another tab. "
            "Close and reopen this dialog, then make your changes again.", 409
        )
    except SettingsSaveError:
        # save_settings already logged the OS error; keep file paths out of the response.
        return error_response("Could not save settings; see the server log for details", 500)
    return {"success": True, "settings": updated}


@action_route("/api/open-folder", 400, 403, 404, 500)
def open_folder(body: FolderRequest | None = None):
    base_dir = os.path.realpath(load_settings()["download_dir"])
    req_folder = (body.folder or "").strip() if body else ""
    if req_folder:
        # An absolute req_folder replaces base_dir in the join; containment is checked below.
        target_path = os.path.realpath(Path(base_dir) / req_folder)
        refused = containment_error(base_dir, target_path, "path")
        if refused:
            return error_response(refused, 403)
    else:
        target_path = base_dir

    if not Path(target_path).exists():
        return error_response("Folder does not exist", 404)
    if not Path(target_path).is_dir():
        return error_response("Target path is not a directory", 400)

    try:
        open_with_default_app(target_path)
        return {"success": True, "path": target_path}
    except OSError as e:
        # The OS message can name local paths; keep it in the server log, not the response.
        logger.warning("Could not open folder %s: %s", target_path, e)
        return error_response("Could not open the folder; see the server log for details", 500)


@action_route("/api/open-file/{task_id}", 400, 403, 404, 500)
def open_file(task_id: str, manager: Manager):
    task = manager.get_task(task_id)
    if not task or not task.get("filepath"):
        return error_response("Filepath not recorded for this task", 404)

    fp = str(task["filepath"])
    # containment_error compares case-insensitively where the OS does; open and report
    # the path in its real case.
    real_fp = os.path.realpath(fp)
    refused = containment_error(
        os.path.realpath(load_settings()["download_dir"]), real_fp, "file", allow_base=False
    )
    if refused:
        return error_response(refused, 403)

    ext = Path(real_fp).suffix.lstrip(".").lower()
    if ext not in SAFE_MEDIA_EXTENSIONS:
        return error_response(f"Access denied: unsafe file extension '{ext}'", 403)
    if not Path(real_fp).exists():
        return error_response(f"File does not exist: {fp}", 404)
    if not Path(real_fp).is_file():
        return error_response("Target path is not a regular file", 400)

    try:
        open_with_default_app(real_fp)
        return {"success": True, "file": real_fp}
    except OSError as e:
        logger.warning("Could not open file %s: %s", real_fp, e)
        return error_response("Could not open the file; see the server log for details", 500)


def create_app(manager: DownloadManager | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        import asyncio

        active_manager = manager or DownloadManager()
        application.state.manager = active_manager
        publisher = QueuePublisher(lambda: queue_snapshot(active_manager))
        application.state.publisher = publisher
        active_manager.start()
        try:
            yield
        finally:
            await publisher.stop()
            await asyncio.to_thread(active_manager.stop)

    application = FastAPI(title="StreamDL", version=APP_VERSION, lifespan=lifespan)
    application.add_middleware(
        CORSMiddleware,
        allow_origin_regex="(?:" + "|".join(DEFAULT_ALLOWED_ORIGIN_PATTERNS) + ")",
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )
    # Added last so it runs first: reject foreign Host headers before CORS.
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=list(ALLOWED_HOSTS))
    application.include_router(router)
    application.mount(
        "/static",
        RevalidatingStaticFiles(directory=str(Path(__file__).parent / "static")),
        name="static",
    )
    return application


@router.get("/api/events", response_class=EventSourceResponse)
async def events(request: Request):
    async for event in request.app.state.publisher.stream():
        yield event


app = create_app()


class StreamDLServer(uvicorn.Server):
    @override
    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        # End SSE responses before Uvicorn waits for active requests to drain.
        application = self.config.app
        publisher = getattr(application.state, "publisher", None) if isinstance(application, FastAPI) else None
        if publisher is not None:
            await publisher.stop()
        await super().shutdown(sockets=sockets)


def configure_logging() -> None:
    """Set up console logging for the server process; importing modules leaves logging untouched."""
    handler = logging.StreamHandler()
    handler.setFormatter(PrivateLogFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    settings = load_settings()
    apply_log_redaction(settings["redact_logs"], settings["download_dir"])
    apply_debug_logging(settings["debug_logging"])


def run_server(port: int = SERVER_PORT):
    configure_logging()
    print(f"StreamDL: http://localhost:{port}")
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        workers=1,
        reload=False,
        timeout_graceful_shutdown=1,
    )
    # uvicorn.Config sets up handlers of its own, which also print this app's tracebacks.
    redact_handlers("uvicorn", "uvicorn.access")
    StreamDLServer(config).run()


if __name__ == "__main__":
    run_server()
