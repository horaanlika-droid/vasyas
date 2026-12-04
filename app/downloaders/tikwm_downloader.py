"""
Fallback TikTok downloader using public clean-stream API (tikwm).

Used automatically ONLY if yt-dlp fails with a transient/extractor error
(for example, when TikTok changes page markup before a yt-dlp update lands).
Implements the exact same VideoDownloader interface so providers are interchangeable.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

import aiohttp

from app.downloaders.base import (
    DownloadedVideo,
    PermanentDownloadError,
    TemporaryDownloadError,
    VideoDownloader,
    VideoMetadata,
)
from app.utils.urls import extract_video_id_from_url

logger = logging.getLogger(__name__)


class TikWMDownloader(VideoDownloader):
    """Alternative clean no-watermark TikTok downloader via tikwm API."""

    name = "tikwm-fallback"
    _API_URL = "https://www.tikwm.com/api/"

    def __init__(self, timeout_sec: int = 90, max_filesize_bytes: int = 150 * 1024 * 1024) -> None:
        self._timeout_sec = timeout_sec
        self._max_raw_bytes = max_filesize_bytes

    async def _fetch_info(self, session: aiohttp.ClientSession, url: str) -> dict[str, Any]:
        params = {"url": url, "hd": "1"}
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        async with session.get(self._API_URL, params=params, headers=headers) as resp:
            if resp.status >= 500 or resp.status == 429:
                raise TemporaryDownloadError(
                    "Резервный сервис загрузки временно перегружен.",
                    f"HTTP {resp.status}",
                )
            if resp.status != 200:
                raise TemporaryDownloadError(
                    "Резервный сервис загрузки вернул ошибку.",
                    f"HTTP {resp.status}",
                )
            payload = await resp.json(content_type=None)

        code = payload.get("code")
        msg = str(payload.get("msg") or "")
        data = payload.get("data")

        if code != 0 or not isinstance(data, dict):
            lower = msg.lower()
            if any(k in lower for k in ("private", "not exist", "deleted", "unavailable", "url parsing is failed")):
                raise PermanentDownloadError(
                    "Видео недоступно, удалено или является приватным.",
                    msg,
                )
            raise TemporaryDownloadError(
                "Не удалось получить видео через резервный модуль.",
                msg,
            )

        if data.get("images"):
            raise PermanentDownloadError(
                "По ссылке находится фото-карусель (слайдшоу), а не видеофайл.",
                "TikTok photo mode",
            )

        return data

    @staticmethod
    def _parse_metadata(data: dict[str, Any], source_url: str) -> VideoMetadata:
        video_id = (
            str(data.get("id") or "").strip()
            or extract_video_id_from_url(source_url)
            or hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]
        )
        author_obj = data.get("author") or {}
        author = str(author_obj.get("unique_id") or author_obj.get("nickname") or "").strip()
        title = str(data.get("title") or "").strip()
        canonical = (
            f"https://www.tiktok.com/@{author}/video/{video_id}"
            if author and video_id.isdigit()
            else source_url
        )
        duration_raw = data.get("duration")
        duration = float(duration_raw) if isinstance(duration_raw, (int, float)) else None

        return VideoMetadata(
            video_id=video_id,
            canonical_url=canonical,
            title=title,
            description=title,
            author=author,
            duration=duration,
        )

    async def resolve_metadata(self, url: str) -> VideoMetadata:
        timeout = aiohttp.ClientTimeout(total=min(self._timeout_sec, 30))
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                data = await self._fetch_info(session, url)
                return self._parse_metadata(data, url)
        except (PermanentDownloadError, TemporaryDownloadError):
            raise
        except Exception as exc:
            raise TemporaryDownloadError(
                "Ошибка сети при проверке ссылки через резервный модуль.",
                str(exc),
            ) from exc

    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        target_dir.mkdir(parents=True, exist_ok=True)
        timeout = aiohttp.ClientTimeout(total=self._timeout_sec)

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                data = await self._fetch_info(session, url)
                metadata = self._parse_metadata(data, url)

                # Prefer HD non-watermarked stream, fallback to standard non-watermarked 'play'
                stream_url = data.get("hdplay") or data.get("play")
                if not stream_url:
                    raise PermanentDownloadError(
                        "Не удалось найти прямую ссылку на видео без водяного знака."
                    )
                if isinstance(stream_url, str) and stream_url.startswith("/"):
                    stream_url = f"https://www.tikwm.com{stream_url}"

                out_file = target_dir / f"video_{metadata.video_id}.mp4"
                total_bytes = 0

                async with session.get(stream_url) as video_resp:
                    if video_resp.status != 200:
                        raise TemporaryDownloadError(
                            "Не удалось скачать поток видео с резервного сервера.",
                            f"HTTP {video_resp.status}",
                        )
                    with out_file.open("wb") as fh:
                        async for chunk in video_resp.content.iter_chunked(64 * 1024):
                            total_bytes += len(chunk)
                            if total_bytes > self._max_raw_bytes:
                                raise PermanentDownloadError(
                                    "Исходное видео превышает допустимый лимит размера."
                                )
                            fh.write(chunk)

                if total_bytes < 1024:
                    raise TemporaryDownloadError("Получен повреждённый или пустой файл видео.")

                return DownloadedVideo(
                    file_path=out_file,
                    metadata=metadata,
                    provider_name=self.name,
                )
        except (PermanentDownloadError, TemporaryDownloadError):
            raise
        except aiohttp.ClientError as exc:
            raise TemporaryDownloadError(
                "Временная сетевая ошибка при скачивании видео.",
                str(exc),
            ) from exc
        except TimeoutError as exc:
            raise TemporaryDownloadError(
                "Превышено время ожидания загрузки видео.",
                str(exc),
            ) from exc
