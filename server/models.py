"""Typed HTTP contracts. Captured URLs and headers deliberately remain plain strings."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from server.config import (
    DEFAULT_CONCURRENT_FRAGMENTS,
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_MAX_CONCURRENT_PER_PROVIDER,
    DEFAULT_MIN_FREE_SPACE_MB,
    MAX_CONCURRENT,
    MAX_CONCURRENT_FRAGMENTS,
    MAX_FREE_SPACE_MB,
    MIN_CONCURRENT,
    MIN_CONCURRENT_FRAGMENTS,
    MIN_FREE_SPACE_MB,
    MediaFormat,
    Quality,
    TlsMode,
)
from server.diskspace import EstimateKind
from server.streams import StreamType
from server.task import TaskStatus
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
    # Omitted values fall back to the default_quality / default_format settings.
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
    tls_mode: TlsMode = "auto"
    concurrent_fragment_downloads: int = Field(
        default=DEFAULT_CONCURRENT_FRAGMENTS,
        ge=MIN_CONCURRENT_FRAGMENTS,
        le=MAX_CONCURRENT_FRAGMENTS,
    )
    # Free space (MB) every download must leave in the download folder; 0 disables the reserve.
    min_free_space_mb: int = Field(default=DEFAULT_MIN_FREE_SPACE_MB, ge=MIN_FREE_SPACE_MB, le=MAX_FREE_SPACE_MB)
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
    # Fragment requests in flight, measured; None for downloads without fragments.
    active_fragments: int | None = None
    # None while unknown.
    stream_type: StreamType | None = None
    error_message: str | None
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


class ProviderResponse(BaseModel):
    id: str
    name: str
    patterns: list[str]
    max_concurrent: int | None = None
    max_fragments: int | None = None


class SettingsResponse(BaseModel):
    download_dir: str
    max_concurrent: int
    max_concurrent_per_provider: int
    default_quality: str
    default_format: str
    providers: list[ProviderResponse]
    tls_mode: str
    concurrent_fragment_downloads: int
    min_free_space_mb: int


class ActionResponse(BaseModel):
    success: bool
    message: str | None = None
    task: TaskResponse | None = None
    settings: SettingsResponse | None = None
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


class QueueResponse(BaseModel):
    tasks: list[TaskResponse]
    active_count: int
    queued_count: int
    # Estimated extra disk space all unfinished tasks (queued, running, paused) still need,
    # and how many of them have no known size.
    remaining_bytes: int = 0
    remaining_size_str: str | None = None
    remaining_unknown_count: int = 0
    max_concurrent: int
    max_concurrent_per_provider: int
    providers: list[ProviderResponse]
    download_dir: str | None
    disk: DiskSpaceResponse | None = None


class StatusResponse(BaseModel):
    status: str
    version: str
    active_count: int
    queued_count: int
    # Estimated extra disk space all unfinished tasks (queued, running, paused) still need,
    # and how many of them have no known size.
    remaining_bytes: int = 0
    remaining_size_str: str | None = None
    remaining_unknown_count: int = 0
    completed_count: int
    total_tasks: int
    max_concurrent: int
    max_concurrent_per_provider: int
    download_dir: str | None
    disk: DiskSpaceResponse | None = None


class DomainError(BaseModel):
    success: bool = False
    error: str
