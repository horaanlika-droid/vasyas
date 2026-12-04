"""Downloaders package — modular TikTok video extraction strategies."""

from app.downloaders.base import (
    DownloadError,
    DownloadedVideo,
    PermanentDownloadError,
    TemporaryDownloadError,
    VideoDownloader,
    VideoMetadata,
)
from app.downloaders.composite import CompositeTikTokDownloader
from app.downloaders.tikwm_downloader import TikWMDownloader
from app.downloaders.ytdlp_downloader import YtDlpDownloader

__all__ = [
    "CompositeTikTokDownloader",
    "DownloadError",
    "DownloadedVideo",
    "PermanentDownloadError",
    "TemporaryDownloadError",
    "TikWMDownloader",
    "VideoDownloader",
    "VideoMetadata",
    "YtDlpDownloader",
]
