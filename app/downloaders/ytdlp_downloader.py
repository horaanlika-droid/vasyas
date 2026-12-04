"""
Primary TikTok downloader implementation powered by yt-dlp.

Selects highest-quality H.264/MP4 stream without watermark where available,
enforces timeouts and size limits, and never attempts CAPTCHA or private-auth bypass.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.utils import DownloadError as YtDlpError

from app.downloaders.base import (
    DownloadedVideo,
    PermanentDownloadError,
    TemporaryDownloadError,
    VideoDownloader,
    VideoMetadata,
)
from app.utils.ffmpeg_locator import get_ffmpeg_path
from app.utils.urls import extract_video_id_from_url

logger = logging.getLogger(__name__)


def classify_ytdlp_error(exc: Exception) -> PermanentDownloadError | TemporaryDownloadError:
    """Translate raw yt-dlp exceptions into clear Russian user-facing errors."""
    raw = str(exc)
    lower = raw.lower()

    if any(k in lower for k in ("private", "status code 10216", "status_code=10216", "only available to")):
        return PermanentDownloadError(
            "Видео является приватным или доступно только подписчикам автора.",
            raw,
        )

    if any(
        k in lower
        for k in (
            "not available",
            "video is unavailable",
            "removed",
            "deleted",
            "404",
            "status code 10204",
            "status code 10222",
            "couldn't find this video",
        )
    ):
        return PermanentDownloadError(
            "Видео удалено, скрыто автором или недоступно по этой ссылке.",
            raw,
        )

    if any(k in lower for k in ("login required", "sign in", "age-restricted", "sensitive")):
        return PermanentDownloadError(
            "TikTok требует авторизацию или подтверждение возраста для просмотра этого видео.",
            raw,
        )

    if any(k in lower for k in ("captcha", "verify", "blocked", "403 forbidden", "waf")):
        return TemporaryDownloadError(
            "Платформа временно ограничила автоматический доступ к видео.",
            raw,
        )

    if any(k in lower for k in ("photo", "slideshow", "no video formats found", "unsupported url")):
        return PermanentDownloadError(
            "По ссылке находится фото-карусель (слайдшоу) или неподдерживаемый формат, а не видео.",
            raw,
        )

    if any(k in lower for k in ("max-filesize", "file is larger than max", "too large")):
        return PermanentDownloadError(
            "Исходное видео слишком большое для отправки через Telegram Bot API.",
            raw,
        )

    if any(k in lower for k in ("country", "geo", "region")):
        return PermanentDownloadError(
            "Это видео недоступно в регионе сервера из-за региональных ограничений.",
            raw,
        )

    if any(k in lower for k in ("timed out", "timeout", "connection", "network", "502", "503", "504", "429")):
        return TemporaryDownloadError(
            "Временная сетевая ошибка при обращении к TikTok. Пробую ещё раз...",
            raw,
        )

    return TemporaryDownloadError(
        "Не удалось автоматически скачать видео через основной загрузчик.",
        raw,
    )


class YtDlpDownloader(VideoDownloader):
    """TikTok downloader using yt-dlp."""

    name = "yt-dlp"

    def __init__(self, timeout_sec: int = 120, max_filesize_bytes: int = 150 * 1024 * 1024) -> None:
        self._timeout_sec = timeout_sec
        # Allow slightly larger initial download (up to 150 MB) because FFmpeg can compress it to <50 MB
        self._max_raw_bytes = max(max_filesize_bytes, 120 * 1024 * 1024)

    def _base_opts(self) -> dict[str, Any]:
        ffmpeg_path = get_ffmpeg_path()
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 25,
            "retries": 2,
            "fragment_retries": 2,
            "nocheckcertificate": False,
            "geo_bypass": False,
            # Prefer clean H.264 (avc1) non-watermarked MP4 streams first, then best MP4, then best overall
            "format": (
                "bestvideo[vcodec^=avc1][format_id!*=watermark]+bestaudio[acodec^=mp4a]/"
                "best[vcodec^=avc1][ext=mp4][format_id!*=watermark]/"
                "best[ext=mp4][format_id!*=watermark]/"
                "best[ext=mp4]/best"
            ),
            "merge_output_format": "mp4",
            "max_filesize": self._max_raw_bytes,
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"
                ),
            },
        }
        if ffmpeg_path:
            opts["ffmpeg_location"] = ffmpeg_path
        return opts

    @staticmethod
    def _build_metadata(info: dict[str, Any], fallback_url: str) -> VideoMetadata:
        canonical_url = info.get("webpage_url") or info.get("original_url") or fallback_url
        video_id = (
            str(info.get("id") or "").strip()
            or extract_video_id_from_url(canonical_url)
            or hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]
        )
        title = (info.get("title") or "").strip()
        description = (info.get("description") or title).strip()
        # uploader_id in yt-dlp TikTok extractor is the @handle (e.g. 'lolopopsel'),
        # whereas uploader may be display nickname
        author = (
            info.get("uploader_id")
            or info.get("uploader")
            or info.get("creator")
            or ""
        ).strip().lstrip("@")

        return VideoMetadata(
            video_id=video_id,
            canonical_url=canonical_url,
            title=title,
            description=description,
            author=author,
            duration=info.get("duration"),
            width=info.get("width"),
            height=info.get("height"),
        )

    async def resolve_metadata(self, url: str) -> VideoMetadata:
        def _extract() -> VideoMetadata:
            opts = self._base_opts()
            opts["skip_download"] = True
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise TemporaryDownloadError("Пустой ответ метаданных от TikTok.")
                # Reject multi-image slideshows that contain no video duration/vcodec
                if info.get("_type") == "playlist" and not info.get("entries"):
                    raise PermanentDownloadError(
                        "По ссылке находится фото-карусель или пустой плейлист, а не видео."
                    )
                return self._build_metadata(info, url)

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_extract),
                timeout=min(self._timeout_sec, 45),
            )
        except asyncio.TimeoutError as exc:
            raise TemporaryDownloadError(
                "Превышено время ожидания ответа от TikTok при проверке ссылки.",
                str(exc),
            ) from exc
        except (PermanentDownloadError, TemporaryDownloadError):
            raise
        except YtDlpError as exc:
            raise classify_ytdlp_error(exc) from exc
        except Exception as exc:
            raise classify_ytdlp_error(exc) from exc

    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        target_dir.mkdir(parents=True, exist_ok=True)

        def _download_sync() -> DownloadedVideo:
            opts = self._base_opts()
            opts["outtmpl"] = str(target_dir / "video_%(id)s.%(ext)s")

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    raise TemporaryDownloadError("Не удалось получить данные видео из TikTok.")

                if info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        raise PermanentDownloadError(
                            "По ссылке находится фото-карусель (слайдшоу), а не видеофайл."
                        )
                    info = entries[0]

                prepared = Path(ydl.prepare_filename(info))
                mp4_candidate = prepared.with_suffix(".mp4")

                if mp4_candidate.exists() and mp4_candidate.stat().st_size > 0:
                    final_path = mp4_candidate
                elif prepared.exists() and prepared.stat().st_size > 0:
                    final_path = prepared
                else:
                    # Fallback scan inside isolated task target_dir
                    files = [
                        p
                        for p in target_dir.iterdir()
                        if p.is_file() and not p.name.endswith((".part", ".ytdl", ".json"))
                    ]
                    if not files:
                        raise PermanentDownloadError(
                            "По ссылке не найден видеопоток (возможно, это фото-публикация в TikTok)."
                        )
                    final_path = max(files, key=lambda p: p.stat().st_size)

                metadata = self._build_metadata(info, url)
                return DownloadedVideo(
                    file_path=final_path,
                    metadata=metadata,
                    provider_name=self.name,
                )

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_download_sync),
                timeout=self._timeout_sec,
            )
        except asyncio.TimeoutError as exc:
            raise TemporaryDownloadError(
                "Превышено время ожидания загрузки видео из TikTok.",
                str(exc),
            ) from exc
        except (PermanentDownloadError, TemporaryDownloadError):
            raise
        except YtDlpError as exc:
            raise classify_ytdlp_error(exc) from exc
        except Exception as exc:
            raise classify_ytdlp_error(exc) from exc
