"""Typed HTTP contracts. Captured URLs and headers deliberately remain plain strings."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from server.config import (
    DEFAULT_CONCURRENT_FRAGMENTS,
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_MAX_CONCURRENT_PER_PROVIDER,
    DEFAULT_MIN_FREE_SPACE_MB,
    MAX_CONCURRENT,
    MAX_CONCURRENT_FRAGMENTS,
    MAX_FREE_SPACE_MB,
    MAX_REQUEST_DELAY_MS,
    MIN_CONCURRENT,
    MIN_CONCURRENT_FRAGMENTS,
    MIN_FREE_SPACE_MB,
    MIN_REQUEST_DELAY_MS,
    MediaFormat,
    ProviderConfig,
    Quality,
    Settings,
    TlsMode,
)
from server.diskspace import EstimateKind
from server.streams import StreamType
from server.task import ProcessingStep, TaskStatus
from server.utils import is_valid_http_url

# Largest size hint accepted from a client; anything above is not a single video.
MAX_SIZE_HINT_BYTES = 4 * 1024 ** 4


class DownloadRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "url": "https://media.example.com/master.m3u8",
                    "title": "Example video",
                    "quality": "720p",
                    "format": "mp4",
                    "headers": {"Referer": "https://player.example.com/"},
                    "page_url": "https://www.example.com/watch/123",
                }
            ]
        }
    )
    url: str
    title: str | None = None
    # Omitted values fall back to the default_quality / default_format settings. "audio" and
    # "mp3" each mean an MP3 of the sound, whatever the other says (see choose_output).
    quality: Quality | None = None
    format: MediaFormat | None = None
    headers: dict[str, str] | None = None
    referer: str | None = None
    provider: str | None = None
    # The webpage the stream was found on, shown on the dashboard. Display only: never sent
    # as a request header, and an unusable value is dropped rather than refusing the download.
    page_url: str | None = None

    @field_validator("page_url", mode="before")
    @classmethod
    def http_page_url(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        value = value.strip()
        return value if is_valid_http_url(value) else None

    # Total length the browser saw for `url`; display only, so an unusable value is dropped.
    size_hint: int | None = None
    # A size the page states for the file, such as a download button's "72.33 Mb": rounded
    # and of unknown units, so it ranks below every other estimate and never counts as measured.
    size_estimate: int | None = None
    # Answer 409 with `already_downloaded` set, instead of queuing, when a listed completed task
    # has the same URL, title, quality and format and its file still exists. For clients that can
    # ask the user; send the request again without it to download anyway.
    warn_if_downloaded: bool = False

    @field_validator("size_hint", "size_estimate", mode="before")
    @classmethod
    def plausible_size(cls, value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_SIZE_HINT_BYTES:
            return None
        return value

    @field_validator("url")
    @classmethod
    def http_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("URL must not be blank")
        if not is_valid_http_url(value):
            raise ValueError("URL must be an http:// or https:// address with a host")
        return value


class Provider(BaseModel):
    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Provider name must not be blank")
        return value.strip()

    id: str = ""
    name: str
    patterns: str | list[str] = Field(default_factory=list)
    # Simultaneous downloads for this provider; None inherits max_concurrent_per_provider.
    max_concurrent: int | None = Field(default=None, ge=MIN_CONCURRENT, le=MAX_CONCURRENT)
    # Parallel fragment requests for this provider; None inherits concurrent_fragment_downloads.
    max_fragments: int | None = Field(default=None, ge=MIN_CONCURRENT_FRAGMENTS, le=MAX_CONCURRENT_FRAGMENTS)
    # Least time between this provider's requests to one host (ms); None or 0 sends them unpaced.
    request_delay_ms: int | None = Field(default=None, ge=MIN_REQUEST_DELAY_MS, le=MAX_REQUEST_DELAY_MS)


class SettingsPatch(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"max_concurrent": 4, "tls_mode": "strict"}]}
    )

    @field_validator("download_dir")
    @classmethod
    def nonblank_directory(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Download directory must not be blank")
        return value.strip()

    download_dir: str = Field(default="", min_length=1)
    max_concurrent: int = Field(default=DEFAULT_MAX_CONCURRENT, ge=MIN_CONCURRENT, le=MAX_CONCURRENT)
    max_concurrent_per_provider: int = Field(
        default=DEFAULT_MAX_CONCURRENT_PER_PROVIDER, ge=MIN_CONCURRENT, le=MAX_CONCURRENT
    )
    default_quality: Quality = "best"
    default_format: MediaFormat = "mp4"
    providers: list[Provider] = Field(default_factory=list)
    # The provider list the client loaded before editing it; the save is refused with a 409 if
    # the stored list has changed since. Omit it to replace the list unconditionally.
    expected_providers: list[dict[str, Any]] | None = None
    tls_mode: TlsMode = "auto"
    concurrent_fragment_downloads: int = Field(
        default=DEFAULT_CONCURRENT_FRAGMENTS,
        ge=MIN_CONCURRENT_FRAGMENTS,
        le=MAX_CONCURRENT_FRAGMENTS,
    )
    # Free space (MB) every download must leave in the download folder; 0 disables the reserve.
    min_free_space_mb: int = Field(default=DEFAULT_MIN_FREE_SPACE_MB, ge=MIN_FREE_SPACE_MB, le=MAX_FREE_SPACE_MB)
    # Decode every finished download to find damaged data; applies to downloads that start later.
    deep_verify: StrictBool = False
    # Takes effect at once; VIDEO_DL_DEBUG keeps debug logging on whatever this says.
    debug_logging: StrictBool = False
    # Takes effect for the next log line; earlier lines are not changed.
    redact_logs: StrictBool = False
    tls_verify: bool = True
    check_certificate: bool = True


class FolderRequest(BaseModel):
    folder: str | None = None


class TaskResponse(BaseModel):
    id: str
    url: str
    page_url: str | None
    title: str
    quality: str
    format: str
    provider: str
    provider_id: str
    provider_limit: int
    status: TaskStatus
    progress: float
    speed: str
    speed_raw: float
    downloaded_bytes: int
    downloaded_str: str
    # yt-dlp's total_bytes_estimate can contain fractional bytes.
    total_bytes: int | float
    total_str: str
    eta: str
    # True while a 429 cooldown holds the download; eta is then the time until it retries.
    rate_limited: bool = False
    # Fragment requests in flight, measured; None for downloads without fragments.
    active_fragments: int | None = None
    # True while finished streams are merged or converted; the task cannot be paused then.
    post_processing: bool = False
    # True while a finished download is decoded to find damaged data (the deep_verify setting).
    verifying: bool = False
    # Percentage of it decoded so far; None while unknown.
    verify_progress: float | None = None
    # What ffmpeg does with the finished streams right now; None if nothing in particular.
    processing_step: ProcessingStep | None = None
    # Percentage of that step done so far; None while unknown.
    processing_progress: float | None = None
    # None while unknown.
    stream_type: StreamType | None = None
    error_message: str | None
    # Why a completed download may still lack part of the video or be damaged.
    warning: str | None = None
    filename: str | None
    filepath: str | None
    file_size: int | None
    file_size_str: str | None
    estimated_bytes: int | None = None
    estimated_str: str | None = None
    estimate_kind: EstimateKind | None = None
    size_checked: bool = False
    thumbnail: str | None
    created_at: float
    started_at: float | None
    completed_at: float | None


class ActionResponse(BaseModel):
    success: bool
    message: str | None = None
    task: TaskResponse | None = None
    # The settings as load_settings() returns them, so the Literal choices carry into the schema.
    settings: Settings | None = None
    path: str | None = None
    file: str | None = None


class DiskSpaceResponse(BaseModel):
    """Free space on the filesystem holding the download folder."""

    path: str
    free_bytes: int
    total_bytes: int
    free_str: str
    total_str: str
    used_percent: float
    min_free_bytes: int
    min_free_str: str
    # True when free space is below the reserve, so new downloads will be refused.
    low: bool


class QueueSummary(BaseModel):
    """Counters, limits and free space shared by /api/status and /api/queue."""

    active_count: int
    queued_count: int
    # Estimated extra disk space all unfinished tasks (queued, running, paused) still need,
    # and how many of them have no known size.
    remaining_bytes: int = 0
    remaining_size_str: str | None = None
    remaining_unknown_count: int = 0
    max_concurrent: int
    max_concurrent_per_provider: int
    download_dir: str | None
    disk: DiskSpaceResponse | None = None


class QueueResponse(QueueSummary):
    tasks: list[TaskResponse]
    providers: list[ProviderConfig]


class StatusResponse(QueueSummary):
    status: str
    version: str
    completed_count: int
    total_tasks: int


class DomainError(BaseModel):
    success: bool = False
    error: str
    # Only sent, as true, when a download was refused because of `warn_if_downloaded`.
    already_downloaded: bool | None = None
