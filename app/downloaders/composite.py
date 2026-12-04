"""
Composite downloader with retry + automatic provider fallback.

Strategy:
1. Try primary downloader (yt-dlp) with exponential backoff on temporary errors.
2. If primary fails with a temporary/extractor error, seamlessly fall back to secondary provider.
3. If any provider raises PermanentDownloadError (private/deleted/slideshow), fail fast with clear message.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Sequence

from app.downloaders.base import (
    DownloadError,
    DownloadedVideo,
    PermanentDownloadError,
    TemporaryDownloadError,
    VideoDownloader,
    VideoMetadata,
)

logger = logging.getLogger(__name__)


class CompositeTikTokDownloader(VideoDownloader):
    """Chains multiple VideoDownloader backends with retry logic."""

    name = "composite"

    def __init__(
        self,
        providers: Sequence[VideoDownloader],
        max_retries: int = 2,
        retry_base_delay_sec: float = 2.0,
    ) -> None:
        if not providers:
            raise ValueError("At least one VideoDownloader provider is required")
        self._providers = list(providers)
        self._max_retries = max(1, max_retries)
        self._base_delay = retry_base_delay_sec

    async def resolve_metadata(self, url: str) -> VideoMetadata:
        last_error: DownloadError | None = None

        for provider in self._providers:
            try:
                return await provider.resolve_metadata(url)
            except PermanentDownloadError:
                raise
            except TemporaryDownloadError as exc:
                logger.warning(
                    "Metadata check failed on provider %s for %s: %s",
                    provider.name,
                    url,
                    exc.technical_details,
                )
                last_error = exc

        raise last_error or TemporaryDownloadError(
            "Не удалось получить информацию о видео. Попробуйте позже."
        )

    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        last_error: DownloadError | None = None

        for provider_idx, provider in enumerate(self._providers):
            attempts = self._max_retries if provider_idx == 0 else 1

            for attempt in range(1, attempts + 1):
                try:
                    logger.info(
                        "Downloading %s via %s (attempt %d/%d)",
                        url,
                        provider.name,
                        attempt,
                        attempts,
                    )
                    result = await provider.download(url, target_dir)
                    logger.info(
                        "Successfully downloaded video %s via %s (%d bytes)",
                        result.metadata.video_id,
                        provider.name,
                        result.file_path.stat().st_size,
                    )
                    return result
                except PermanentDownloadError:
                    # Do not retry or fallback if video is genuinely private/deleted/slideshow
                    raise
                except TemporaryDownloadError as exc:
                    last_error = exc
                    logger.warning(
                        "Provider %s failed (attempt %d/%d) for %s: %s",
                        provider.name,
                        attempt,
                        attempts,
                        url,
                        exc.technical_details,
                    )
                    if attempt < attempts:
                        delay = self._base_delay * (2 ** (attempt - 1))
                        await asyncio.sleep(delay)

        raise last_error or TemporaryDownloadError(
            "Автоматическое скачивание сейчас недоступно ни через основной, ни через резервный модуль. "
            "Пожалуйста, проверьте ссылку или повторите попытку чуть позже."
        )
