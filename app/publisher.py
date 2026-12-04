"""
Telegram Publisher module.

Responsibilities:
- Verify Telegram Bot API availability and bot rights in target channel.
- Publish vertical 9:16 video with `supports_streaming=True`, width, height, duration.
- Publish without extra text by default, or preserve sanitized original caption when enabled.
- Retry on flood-wait (`TelegramRetryAfter`) or transient network errors (`TelegramNetworkError`, `TelegramServerError`).
- Never mark publication successful unless Telegram API returns a valid `Message` with `message_id`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import FSInputFile

from app.processor import PreparedVideo

logger = logging.getLogger(__name__)

MAX_TELEGRAM_CAPTION_LEN = 1024


class PublishError(Exception):
    """Raised when Telegram channel publication fails."""

    def __init__(self, user_message: str, technical_details: str = "") -> None:
        super().__init__(technical_details or user_message)
        self.user_message = user_message
        self.technical_details = technical_details or user_message


@dataclass
class PublishResult:
    message_id: int
    chat_id: int | str
    channel_link: str | None


@dataclass
class ChannelInfo:
    title: str
    username: str | None = None


class TelegramPublisher:
    """Publishes prepared video files to a configured Telegram channel."""

    def __init__(
        self,
        bot: Bot,
        max_retries: int = 3,
        publish_timeout_sec: int = 120,
    ) -> None:
        self._bot = bot
        self._max_retries = max(1, max_retries)
        self._publish_timeout_sec = publish_timeout_sec

    async def check_api_health(self) -> bool:
        """Verify Telegram Bot API reachability."""
        try:
            me = await asyncio.wait_for(self._bot.get_me(), timeout=15)
            return bool(me and me.id)
        except Exception as exc:
            logger.error("Telegram API healthcheck failed: %s", exc)
            return False

    async def verify_channel_access(self, channel_id: str) -> ChannelInfo:
        """
        Verify that the bot can see the target channel and has permission to post.
        Returns ChannelInfo(title, username) for friendly admin confirmation and template tags.
        """
        target: int | str = int(channel_id) if channel_id.lstrip("-").isdigit() else channel_id
        try:
            chat = await self._bot.get_chat(target)
            me = await self._bot.get_me()
            member = await self._bot.get_chat_member(chat.id, me.id)

            status = getattr(member, "status", "")
            if status not in ("administrator", "creator"):
                raise PublishError(
                    "Бот найден в канале, но не назначен администратором. "
                    "Выдайте боту права администратора с правом публикации сообщений."
                )

            can_post = getattr(member, "can_post_messages", True)
            if chat.type == "channel" and can_post is False:
                raise PublishError(
                    "У бота нет права «Публикация сообщений» (can_post_messages) в этом канале."
                )

            uname = getattr(chat, "username", None)
            if not uname and channel_id.startswith("@"):
                uname = channel_id.lstrip("@")
            return ChannelInfo(title=chat.title or str(channel_id), username=uname)
        except PublishError:
            raise
        except TelegramForbiddenError as exc:
            raise PublishError(
                "Бот не добавлен в указанный канал или заблокирован в нём. "
                "Добавьте бота администратором канала с правом публикации.",
                str(exc),
            ) from exc
        except TelegramBadRequest as exc:
            raise PublishError(
                f"Канал «{channel_id}» не найден или указан неверный ID/username. "
                "Используйте формат `@channel_name` или числовой ID вида `-1001234567890`.",
                str(exc),
            ) from exc
        except Exception as exc:
            raise PublishError(
                "Не удалось проверить доступ к Telegram-каналу из-за сетевой ошибки.",
                str(exc),
            ) from exc

    async def publish_video(
        self,
        channel_id: str,
        video: PreparedVideo,
        caption: str | None = None,
    ) -> PublishResult:
        """Send video to the target channel and return confirmed message metadata."""
        if not await self.check_api_health():
            raise PublishError(
                "Серверы Telegram временно недоступны. Попробуйте отправить ссылку чуть позже."
            )

        target: int | str = int(channel_id) if channel_id.lstrip("-").isdigit() else channel_id

        clean_caption: str | None = None
        if caption:
            stripped = caption.strip()
            if stripped:
                clean_caption = (
                    stripped[: MAX_TELEGRAM_CAPTION_LEN - 1] + "…"
                    if len(stripped) > MAX_TELEGRAM_CAPTION_LEN
                    else stripped
                )

        last_exc: Exception | None = None

        for attempt in range(1, self._max_retries + 1):
            try:
                input_file = FSInputFile(video.file_path)
                sent_msg = await self._bot.send_video(
                    chat_id=target,
                    video=input_file,
                    caption=clean_caption,
                    width=video.width,
                    height=video.height,
                    duration=video.duration,
                    supports_streaming=True,
                    request_timeout=self._publish_timeout_sec,
                )

                if not sent_msg or not sent_msg.message_id:
                    raise PublishError(
                        "Telegram API не вернул подтверждение публикации сообщения."
                    )

                link: str | None = None
                if sent_msg.chat and sent_msg.chat.username:
                    link = f"https://t.me/{sent_msg.chat.username}/{sent_msg.message_id}"

                logger.info(
                    "Published video to channel %s (message_id=%s)",
                    channel_id,
                    sent_msg.message_id,
                )
                return PublishResult(
                    message_id=sent_msg.message_id,
                    chat_id=sent_msg.chat.id,
                    channel_link=link,
                )

            except TelegramRetryAfter as exc:
                wait_sec = min(int(exc.retry_after) + 1, 60)
                logger.warning("Telegram flood control: sleeping %ds (attempt %d)", wait_sec, attempt)
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(wait_sec)

            except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError) as exc:
                logger.warning(
                    "Transient Telegram error while publishing (attempt %d/%d): %s",
                    attempt,
                    self._max_retries,
                    exc,
                )
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(2.0 * attempt)

            except TelegramForbiddenError as exc:
                raise PublishError(
                    "У бота нет прав на публикацию в канал. Убедитесь, что бот назначен администратором канала.",
                    str(exc),
                ) from exc

            except TelegramBadRequest as exc:
                msg = str(exc)
                if "Request Entity Too Large" in msg or "file is too big" in msg.lower():
                    raise PublishError(
                        "Размер видео превышает допустимый лимит Telegram Bot API (50 МБ).",
                        msg,
                    ) from exc
                if "chat not found" in msg.lower():
                    raise PublishError(
                        f"Канал назначения ({channel_id}) не найден или бот в него не добавлен.",
                        msg,
                    ) from exc
                raise PublishError(
                    f"Telegram отклонил публикацию видео: {msg}",
                    msg,
                ) from exc

        raise PublishError(
            "Не удалось опубликовать видео в Telegram-канал после нескольких попыток.",
            str(last_exc) if last_exc else "",
        )
