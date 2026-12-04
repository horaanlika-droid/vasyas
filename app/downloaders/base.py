"""
Abstract base interface and domain models for TikTok video downloaders.

Allows hot-swapping or chaining download providers without changing
handlers, queue worker, processor, or publisher code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


class DownloadError(Exception):
    """Base error raised by video downloaders with a user-friendly Russian message."""

    def __init__(self, user_message: str, technical_details: str = "") -> None:
        super().__init__(technical_details or user_message)
        self.user_message = user_message
        self.technical_details = technical_details or user_message


class PermanentDownloadError(DownloadError):
    """Error that should NOT be retried (private, deleted, region-locked, slideshow, copyright)."""


class TemporaryDownloadError(DownloadError):
    """Transient network/timeout/provider error eligible for retry or fallback."""


@dataclass
class VideoMetadata:
    video_id: str
    canonical_url: str
    title: str = ""
    description: str = ""
    author: str = ""
    duration: float | None = None
    width: int | None = None
    height: int | None = None


@dataclass
class DownloadedVideo:
    file_path: Path
    metadata: VideoMetadata
    provider_name: str


class VideoDownloader(ABC):
    """Contract for any TikTok video downloader backend."""

    name: str = "base"

    @abstractmethod
    async def resolve_metadata(self, url: str) -> VideoMetadata:
        """Resolve short URLs and inspect video metadata/ID before downloading."""

    @abstractmethod
    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        """Download clean (no-watermark) video file into target_dir."""
