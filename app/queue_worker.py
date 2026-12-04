"""
Async task queue, deduplication locks, user status updates, and temporary file cleanup.

Handles:
- Sequential or bounded-concurrent processing when multiple links arrive at once.
- Active lock protection against simultaneous processing of the same URL or TikTok video_id.
- Live status updates in the user's Telegram chat:
    1. «Получена ссылка.»
    2. «Загружаю видео.»
    3. «Подготавливаю публикацию.»
    4. «Видео опубликовано.»
- Strict cleanup of per-task temporary directory in `finally:`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest

from app.database import Database
from app.downloaders.base import DownloadError, VideoDownloader
from app.processor import VideoProcessingError, VideoProcessor
from app.publisher import PublishError, TelegramPublisher
from app.utils.caption import render_post_caption
from app.utils.urls import extract_video_id_from_url

logger = logging.getLogger(__name__)


@dataclass
class PublishJob:
    task_id: int
    user_id: int
    chat_id: int
    status_message_id: int
    url: str


class TaskQueueManager:
    """Background asyncio queue worker for TikTok -> Telegram publishing jobs."""

    def __init__(
        self,
        *,
        bot: Bot,
        db: Database,
        downloader: VideoDownloader,
        processor: VideoProcessor,
        publisher: TelegramPublisher,
        temp_dir: Path,
        concurrency: int = 1,
    ) -> None:
        self._bot = bot
        self._db = db
        self._downloader = downloader
        self._processor = processor
        self._publisher = publisher
        self._temp_dir = temp_dir
        self._concurrency = max(1, concurrency)

        self._queue: asyncio.Queue[PublishJob] = asyncio.Queue()
        self._workers: list[asyncio.Task[None]] = []

        # In-flight locks to prevent simultaneous duplicate processing
        self._active_urls: set[str] = set()
        self._active_video_ids: set[str] = set()
        self._lock = asyncio.Lock()

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    @property
    def active_count(self) -> int:
        return len(self._active_urls)

    async def start(self) -> None:
        """Clean stale temp folders from any crashed prior run and launch background workers."""
        self._cleanup_stale_temp_dirs()
        if self._workers:
            return
        for idx in range(self._concurrency):
            worker = asyncio.create_task(self._worker_loop(idx + 1), name=f"publish-worker-{idx + 1}")
            self._workers.append(worker)
        logger.info("Started %d background queue worker(s)", self._concurrency)

    async def stop(self) -> None:
        """Gracefully stop background workers."""
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        logger.info("Stopped background queue workers")

    def _cleanup_stale_temp_dirs(self) -> None:
        if not self._temp_dir.exists():
            return
        for child in self._temp_dir.iterdir():
            if child.is_dir() and child.name.startswith("job_"):
                shutil.rmtree(child, ignore_errors=True)

    async def is_in_progress(self, url: str) -> bool:
        video_id = extract_video_id_from_url(url)
        async with self._lock:
            if url in self._active_urls:
                return True
            if video_id and video_id in self._active_video_ids:
                return True
            return False

    async def enqueue(
        self,
        *,
        user_id: int,
        chat_id: int,
        status_message_id: int,
        url: str,
        channel_id: str,
    ) -> int | None:
        """
        Register URL in active set, create DB task record, and push job onto the queue.
        Returns task_id, or None if identical URL/video is already being processed right now.
        """
        video_id = extract_video_id_from_url(url)
        async with self._lock:
            if url in self._active_urls or (video_id and video_id in self._active_video_ids):
                return None
            self._active_urls.add(url)
            if video_id:
                self._active_video_ids.add(video_id)

        task_id = await self._db.create_task(user_id=user_id, source_url=url, channel_id=channel_id)
        job = PublishJob(
            task_id=task_id,
            user_id=user_id,
            chat_id=chat_id,
            status_message_id=status_message_id,
            url=url,
        )
        await self._queue.put(job)
        logger.info("Queued task #%d from user %d: %s", task_id, user_id, url)
        return task_id

    async def _worker_loop(self, worker_id: int) -> None:
        while True:
            job = await self._queue.get()
            try:
                await self._process_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in worker #%d for task #%d: %s", worker_id, job.task_id, exc)
            finally:
                self._queue.task_done()

    async def _update_user_status(self, job: PublishJob, text: str) -> None:
        """Edit existing status message cleanly; send a new message only if edit is impossible."""
        try:
            await self._bot.edit_message_text(
                chat_id=job.chat_id,
                message_id=job.status_message_id,
                text=text,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            try:
                sent = await self._bot.send_message(
                    chat_id=job.chat_id,
                    text=text,
                    disable_web_page_preview=True,
                )
                job.status_message_id = sent.message_id
            except Exception as send_exc:
                logger.warning("Failed to send fallback status message: %s", send_exc)
        except Exception as exc:
            logger.warning("Failed to update status message for task #%d: %s", job.task_id, exc)

    async def _process_job(self, job: PublishJob) -> None:
        job_dir = self._temp_dir / f"job_{job.task_id}_{uuid.uuid4().hex[:8]}"
        resolved_video_id: str | None = extract_video_id_from_url(job.url)

        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(job_dir, 0o700)
            except OSError:
                pass

            channel_id = await self._db.get_channel_id()
            if not channel_id:
                msg = (
                    "Канал для публикации ещё не настроен.\n"
                    "Администратор может задать его командой:\n"
                    "/setchannel @имя_канала"
                )
                await self._db.update_task(job.task_id, "failed", error_message=msg)
                await self._update_user_status(job, f"❌ {msg}")
                return

            # Fast pre-check if canonical video_id is already visible in URL
            if resolved_video_id:
                existing = await self._db.is_video_published(resolved_video_id, channel_id)
                if existing:
                    msg = "Это видео уже было опубликовано в канале ранее."
                    await self._db.update_task(
                        job.task_id,
                        "duplicate",
                        video_id=resolved_video_id,
                        channel_id=channel_id,
                        error_message=msg,
                    )
                    await self._update_user_status(job, f"ℹ️ {msg}")
                    return

            # Step 2: Downloading video
            await self._db.update_task(job.task_id, "downloading", channel_id=channel_id)
            await self._update_user_status(job, "⏳ Загружаю видео.")

            # For short links (vm.tiktok.com / vt.tiktok.com), resolve metadata first to avoid downloading duplicates
            if not resolved_video_id:
                try:
                    meta_preview = await self._downloader.resolve_metadata(job.url)
                    resolved_video_id = meta_preview.video_id
                    async with self._lock:
                        if resolved_video_id in self._active_video_ids:
                            msg = "Это видео прямо сейчас уже обрабатывается в другой задаче."
                            await self._db.update_task(
                                job.task_id,
                                "duplicate",
                                video_id=resolved_video_id,
                                error_message=msg,
                            )
                            await self._update_user_status(job, f"ℹ️ {msg}")
                            return
                        self._active_video_ids.add(resolved_video_id)

                    existing = await self._db.is_video_published(resolved_video_id, channel_id)
                    if existing:
                        msg = "Это видео уже было опубликовано в канале ранее."
                        await self._db.update_task(
                            job.task_id,
                            "duplicate",
                            video_id=resolved_video_id,
                            channel_id=channel_id,
                            error_message=msg,
                        )
                        await self._update_user_status(job, f"ℹ️ {msg}")
                        return
                except DownloadError as preview_err:
                    # If PermanentDownloadError (private/deleted), raise immediately;
                    # if TemporaryDownloadError on preview, let full download retry/fallback handle it
                    from app.downloaders.base import PermanentDownloadError

                    if isinstance(preview_err, PermanentDownloadError):
                        raise

            downloaded = await self._downloader.download(job.url, job_dir)
            video_id = downloaded.metadata.video_id
            resolved_video_id = video_id

            # Double-check duplicate after canonical video_id extraction
            existing = await self._db.is_video_published(video_id, channel_id)
            if existing:
                msg = "Это видео уже было опубликовано в канале ранее."
                await self._db.update_task(
                    job.task_id,
                    "duplicate",
                    video_id=video_id,
                    channel_id=channel_id,
                    error_message=msg,
                )
                await self._update_user_status(job, f"ℹ️ {msg}")
                return

            # Step 3: Preparing video & publishing
            await self._db.update_task(
                job.task_id,
                "processing",
                video_id=video_id,
                channel_id=channel_id,
            )
            await self._update_user_status(job, "⚙️ Подготавливаю публикацию.")

            prepared = await self._processor.prepare(
                downloaded.file_path,
                fallback_width=downloaded.metadata.width,
                fallback_height=downloaded.metadata.height,
                fallback_duration=downloaded.metadata.duration,
            )

            caption: str | None = None
            if await self._db.include_caption():
                template = await self._db.get_caption_template()
                channel_uname = await self._db.get_channel_username()
                caption = render_post_caption(
                    template=template,
                    metadata=downloaded.metadata,
                    channel_username=channel_uname,
                    fallback_url=job.url,
                )

            await self._db.update_task(job.task_id, "publishing", video_id=video_id)
            pub_result = await self._publisher.publish_video(
                channel_id=channel_id,
                video=prepared,
                caption=caption,
            )

            # Only after confirmed Telegram message_id do we record publication & mark completed!
            await self._db.record_publication(
                video_id=video_id,
                channel_id=channel_id,
                source_url=downloaded.metadata.canonical_url or job.url,
                published_by=job.user_id,
                telegram_message_id=pub_result.message_id,
                title=downloaded.metadata.title,
            )
            await self._db.update_task(
                job.task_id,
                "published",
                video_id=video_id,
                channel_id=channel_id,
                telegram_message_id=pub_result.message_id,
            )

            # Step 4: Final confirmation to user
            done_text = "✅ Видео опубликовано."
            if pub_result.channel_link:
                done_text = f"✅ Видео опубликовано.\n{pub_result.channel_link}"
            await self._update_user_status(job, done_text)

        except DownloadError as exc:
            logger.warning("Task #%d download failed: %s", job.task_id, exc.technical_details)
            await self._db.update_task(
                job.task_id,
                "failed",
                video_id=resolved_video_id,
                error_message=exc.user_message,
            )
            await self._update_user_status(job, f"❌ Не удалось скачать видео:\n{exc.user_message}")

        except VideoProcessingError as exc:
            logger.warning("Task #%d processing failed: %s", job.task_id, exc.technical_details)
            await self._db.update_task(
                job.task_id,
                "failed",
                video_id=resolved_video_id,
                error_message=exc.user_message,
            )
            await self._update_user_status(job, f"❌ Ошибка подготовки видео:\n{exc.user_message}")

        except PublishError as exc:
            logger.warning("Task #%d publish failed: %s", job.task_id, exc.technical_details)
            await self._db.update_task(
                job.task_id,
                "failed",
                video_id=resolved_video_id,
                error_message=exc.user_message,
            )
            await self._update_user_status(job, f"❌ Ошибка публикации в канал:\n{exc.user_message}")

        except Exception as exc:
            logger.exception("Unexpected error in task #%d: %s", job.task_id, exc)
            err_msg = "Произошла непредвиденная ошибка при обработке видео. Попробуйте позже."
            await self._db.update_task(
                job.task_id,
                "failed",
                video_id=resolved_video_id,
                error_message=err_msg,
            )
            await self._update_user_status(job, f"❌ {err_msg}")

        finally:
            # Always clean up temporary files and release deduplication locks
            shutil.rmtree(job_dir, ignore_errors=True)
            async with self._lock:
                self._active_urls.discard(job.url)
                initial_vid = extract_video_id_from_url(job.url)
                if initial_vid:
                    self._active_video_ids.discard(initial_vid)
                if resolved_video_id:
                    self._active_video_ids.discard(resolved_video_id)
