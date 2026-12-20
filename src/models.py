from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class ChannelConfig(BaseModel):
    name: str
    handle: str = ""
    url: str = ""
    channel_id: str = ""
    language: str = "auto"  # "en", "ru", "uk", "auto"
    target_region: str = "US"
    content_types: list[Literal["videos", "streams"]] = Field(
        default_factory=lambda: ["videos", "streams"]
    )
    enabled: bool = True
    notes: str = ""

    @property
    def base_url(self) -> str:
        if self.url:
            return self.url.rstrip("/")
        if self.handle:
            handle = self.handle if self.handle.startswith("@") else f"@{self.handle}"
            return f"https://www.youtube.com/{handle}"
        if self.channel_id:
            return f"https://www.youtube.com/channel/{self.channel_id}"
        raise ValueError(f"Канал '{self.name}' не має url, handle або channel_id.")


class VideoCandidate(BaseModel):
    video_id: str
    url: str
    title: str
    channel_name: str
    channel_language: str = "auto"
    target_region: str = "US"
    published_at: Optional[datetime] = None
    duration_sec: Optional[int] = None
    content_type: str = "video"  # "video" | "stream_vod"
    source_method: str = "yt-dlp"


class SubtitleCue(BaseModel):
    start: float
    end: float
    text: str


class ClipPlan(BaseModel):
    start: float = Field(..., ge=0)
    end: float = Field(..., gt=0)
    hook_text: str = Field(..., min_length=3, max_length=70)
    title: str = Field(..., min_length=3, max_length=100)
    description: str = Field(..., min_length=5, max_length=4500)
    tags: list[str] = Field(default_factory=list)
    viral_score: int = Field(default=8, ge=1, le=10)
    reason: str = ""
    language: str = "en-US"

    @field_validator("hook_text", "title", "description", mode="before")
    @classmethod
    def strip_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("tags", mode="before")
    @classmethod
    def clean_tags(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            tag = str(raw).strip().lstrip("#")
            if tag and tag.lower() not in seen:
                seen.add(tag.lower())
                cleaned.append(tag[:40])
        return cleaned[:20]

    @property
    def duration_sec(self) -> float:
        return round(self.end - self.start, 2)


class RenderedClip(BaseModel):
    video_id: str
    channel_name: str
    source_title: str
    clip_index: int
    file_path: Path
    duration_sec: float
    plan: ClipPlan


class UploadResult(BaseModel):
    video_id: str
    channel_name: str
    source_title: str
    clip_index: int
    status: Literal["uploaded", "dry_run", "failed", "skipped"]
    youtube_video_id: Optional[str] = None
    shorts_url: Optional[str] = None
    local_file: Optional[str] = None
    hook_text: str = ""
    clip_title: str = ""
    start_sec: float = 0.0
    end_sec: float = 0.0
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    dry_run: bool = False
