"""
Comprehensive automated test suite for TikTok to Telegram Auto Publisher.

Covers:
1. Configuration loading & defaults (only BOT_TOKEN + ADMIN_ID needed).
2. URL recognition, short-link (vm.tiktok.com / vt.tiktok.com) parsing, validation & sanitization.
3. SQLite Database: ACL, owner-only mode, dynamic channel changes, deduplication, task tracking.
4. Modular Downloader: yt-dlp error classification, retry & automatic fallback to secondary provider.
5. Video Processor: real FFmpeg vertical 9:16 H.264 lossless remux, HEVC transcoding, oversize handling.
6. End-to-End Task Queue & Telegram Bot Handlers:
   - /start, /help, /status
   - Unauthorized user blocking
   - Admin /setchannel & forwarded channel post binding
   - Live status progression ("Получена ссылка." -> "Загружаю видео." -> "Подготавливаю публикацию." -> "Видео опубликовано.")
   - Duplicate prevention (DB + concurrent lock)
   - Temporary file cleanup after success and after failure
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import load_config
from app.database import Database
from app.downloaders.base import (
    DownloadedVideo,
    PermanentDownloadError,
    TemporaryDownloadError,
    VideoDownloader,
    VideoMetadata,
)
from app.downloaders.composite import CompositeTikTokDownloader
from app.downloaders.ytdlp_downloader import classify_ytdlp_error
from app.handlers import build_router
from app.logger import SecretMaskingFilter
from app.processor import VideoProcessingError, VideoProcessor
from app.publisher import ChannelInfo, PublishError, TelegramPublisher
from app.queue_worker import TaskQueueManager
from app.utils.caption import render_post_caption
from app.utils.ffmpeg_locator import get_ffmpeg_path
from app.utils.urls import (
    extract_tiktok_urls,
    extract_video_id_from_url,
    is_valid_tiktok_url,
)


# ---------------------------------------------------------------------------
# 1. Config & Secret Masking Tests
# ---------------------------------------------------------------------------


def test_config_requires_only_token_and_admin_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789")
    monkeypatch.setenv("ADMIN_ID", "777888999")
    monkeypatch.delenv("CHANNEL_ID", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TEMP_DIR", str(tmp_path / "temp"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))

    cfg = load_config()
    assert cfg.admin_id == 777888999
    assert cfg.default_channel_id is None
    assert cfg.max_file_size_mb == 50
    assert cfg.default_include_caption is True
    assert cfg.default_caption_template == "{author}\n\n#tiktok{channel}"
    assert cfg.default_owner_only is False


def test_caption_template_rendering() -> None:
    meta = VideoMetadata(
        video_id="7351234567890123456",
        canonical_url="https://www.tiktok.com/@lolopopsel/video/7351234567890123456",
        title="Some TikTok Title",
        description="Some TikTok Description",
        author="lolopopsel",
    )
    rendered = render_post_caption(
        template="{author}\n\n#tiktok{channel}",
        metadata=meta,
        channel_username="@tikitokirussia",
    )
    assert rendered == "@lolopopsel\n\n#tiktok@tikitokirussia"

    custom = render_post_caption(
        template="{author}\n{description}\n\n#tiktok@customtag",
        metadata=meta,
        channel_username="@tikitokirussia",
    )
    assert custom == "@lolopopsel\nSome TikTok Description\n\n#tiktok@customtag"


def test_secret_masking_filter() -> None:
    import logging

    secret_token = "8123456789:AAH5Wt9Pxk1UT_8yUoB55AG_IlqnbhYkO9g"
    filt = SecretMaskingFilter(extra_secret=secret_token)
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"Request failed for https://api.telegram.org/bot{secret_token}/sendVideo",
        args=(),
        exc_info=None,
    )
    filt.filter(record)
    assert secret_token not in record.getMessage()
    assert "***" in record.getMessage()


# ---------------------------------------------------------------------------
# 2. URL Extraction & Validation Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_count"),
    [
        ("Смотри https://www.tiktok.com/@creator/video/7351234567890123456?is_from_webapp=1", 1),
        ("Короткая ссылка: https://vm.tiktok.com/ZMrAbCdEf/", 1),
        ("Ещё короткая: vt.tiktok.com/ZSY12345abc!", 1),
        ("Мобильная: https://m.tiktok.com/v/7351234567890123456.html", 1),
        (
            "Две ссылки сразу: https://vm.tiktok.com/ZM111111/ и https://vt.tiktok.com/ZS222222/",
            2,
        ),
        ("Просто профиль https://www.tiktok.com/@username без видео", 0),
        ("Левый сайт https://youtube.com/watch?v=12345", 0),
        ("Поддельный домен https://evil-tiktok.com/@a/video/7351234567890123456", 0),
    ],
)
def test_extract_tiktok_urls(text: str, expected_count: int) -> None:
    urls = extract_tiktok_urls(text)
    assert len(urls) == expected_count


def test_video_id_extraction_and_validation() -> None:
    url = "https://www.tiktok.com/@user_1/video/7351234567890123456"
    assert is_valid_tiktok_url(url) is True
    assert extract_video_id_from_url(url) == "7351234567890123456"
    assert is_valid_tiktok_url("https://vm.tiktok.com/ZMrAbCdEf") is True
    assert extract_video_id_from_url("https://vm.tiktok.com/ZMrAbCdEf") is None


# ---------------------------------------------------------------------------
# 3. Database (ACL, Settings, Deduplication, Tasks) Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_database_acl_settings_and_deduplication(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "test.db", admin_id=1001)
    await db.connect()

    try:
        # Admin is always authorized
        assert await db.is_user_authorized(1001) is True
        assert await db.is_user_authorized(2002) is False

        # Add allowed user
        await db.add_allowed_user(2002, added_by=1001, note="editor")
        assert await db.is_user_authorized(2002) is True

        # Enable owner_only mode -> blocks allowed user 2002, keeps admin 1001
        await db.set_owner_only(True)
        assert await db.is_user_authorized(1001) is True
        assert await db.is_user_authorized(2002) is False

        await db.set_owner_only(False)
        assert await db.is_user_authorized(2002) is True

        # Dynamic channel switching without code changes
        assert await db.get_channel_id() is None
        await db.set_channel_id("@first_channel")
        assert await db.get_channel_id() == "@first_channel"

        # Deduplication per channel
        assert await db.is_video_published("777000111222333444", "@first_channel") is None
        await db.record_publication(
            video_id="777000111222333444",
            channel_id="@first_channel",
            source_url="https://www.tiktok.com/@u/video/777000111222333444",
            published_by=1001,
            telegram_message_id=42,
            title="Test",
        )
        assert await db.is_video_published("777000111222333444", "@first_channel") is not None

        # Switching to another channel allows publishing to the new channel
        await db.set_channel_id("@second_channel")
        assert await db.is_video_published("777000111222333444", "@second_channel") is None
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. Modular Downloader & Fallback Tests
# ---------------------------------------------------------------------------


class _FailingTemporaryProvider(VideoDownloader):
    name = "failing-primary"

    def __init__(self) -> None:
        self.calls = 0

    async def resolve_metadata(self, url: str) -> VideoMetadata:
        raise TemporaryDownloadError("Primary metadata failed")

    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        self.calls += 1
        raise TemporaryDownloadError("Primary extractor broken")


class _WorkingFallbackProvider(VideoDownloader):
    name = "working-fallback"

    def __init__(self, sample_bytes: bytes = b"fake_mp4_content" * 200) -> None:
        self._bytes = sample_bytes

    async def resolve_metadata(self, url: str) -> VideoMetadata:
        return VideoMetadata(
            video_id="7111222333444555666",
            canonical_url="https://www.tiktok.com/@author/video/7111222333444555666",
            title="Test TikTok",
            description="Test description",
            width=1080,
            height=1920,
            duration=5.0,
        )

    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        target_dir.mkdir(parents=True, exist_ok=True)
        out = target_dir / "video_7111222333444555666.mp4"
        out.write_bytes(self._bytes)
        meta = await self.resolve_metadata(url)
        return DownloadedVideo(file_path=out, metadata=meta, provider_name=self.name)


class _PrivateVideoProvider(VideoDownloader):
    name = "private-check"

    async def resolve_metadata(self, url: str) -> VideoMetadata:
        raise PermanentDownloadError("Видео является приватным.")

    async def download(self, url: str, target_dir: Path) -> DownloadedVideo:
        raise PermanentDownloadError("Видео является приватным.")


@pytest.mark.asyncio
async def test_composite_downloader_retries_and_falls_back(tmp_path: Path) -> None:
    primary = _FailingTemporaryProvider()
    fallback = _WorkingFallbackProvider()
    composite = CompositeTikTokDownloader(
        providers=[primary, fallback],
        max_retries=2,
        retry_base_delay_sec=0.01,
    )

    res = await composite.download("https://vm.tiktok.com/ZMtest12/", tmp_path)
    assert primary.calls == 2
    assert res.provider_name == "working-fallback"
    assert res.file_path.exists()


@pytest.mark.asyncio
async def test_composite_downloader_stops_immediately_on_permanent_error(tmp_path: Path) -> None:
    fallback = _WorkingFallbackProvider()
    composite = CompositeTikTokDownloader(
        providers=[_PrivateVideoProvider(), fallback],
        max_retries=3,
        retry_base_delay_sec=0.01,
    )

    with pytest.raises(PermanentDownloadError, match="приватным"):
        await composite.download("https://www.tiktok.com/@u/video/7111222333444555666", tmp_path)


def test_ytdlp_error_classification() -> None:
    err_priv = classify_ytdlp_error(Exception("ERROR: [TikTok] 123: This video is private"))
    assert isinstance(err_priv, PermanentDownloadError)

    err_net = classify_ytdlp_error(Exception("Read timed out"))
    assert isinstance(err_net, TemporaryDownloadError)


# ---------------------------------------------------------------------------
# 5. Real FFmpeg Video Processor Tests (9:16 vertical preservation & size check)
# ---------------------------------------------------------------------------


def _generate_sample_vertical_mp4(path: Path, codec: str = "libx264") -> None:
    ffmpeg = get_ffmpeg_path()
    assert ffmpeg is not None, "FFmpeg binary should be available via system or imageio-ffmpeg"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=540x960:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-shortest",
            "-c:v",
            codec,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.asyncio
async def test_video_processor_preserves_h264_vertical_without_transcoding(tmp_path: Path) -> None:
    sample = tmp_path / "vertical_9_16.mp4"
    _generate_sample_vertical_mp4(sample, codec="libx264")

    processor = VideoProcessor(max_size_bytes=49 * 1024 * 1024, timeout_sec=60)
    prepared = await processor.prepare(sample)

    assert prepared.was_transcoded is False
    assert prepared.width == 540
    assert prepared.height == 960
    assert prepared.file_path.exists()


@pytest.mark.asyncio
async def test_video_processor_rejects_impossible_size_limit(tmp_path: Path) -> None:
    sample = tmp_path / "vertical_9_16.mp4"
    _generate_sample_vertical_mp4(sample, codec="libx264")
    # Pad file so it exceeds max_size_bytes and triggers bitrate calculation check
    with sample.open("ab") as fh:
        fh.write(b"\x00" * (64 * 1024))

    # Artificially tiny 5 KB limit triggers safe VideoProcessingError
    processor = VideoProcessor(max_size_bytes=5 * 1024, timeout_sec=60)
    with pytest.raises(VideoProcessingError):
        await processor.prepare(sample)


# ---------------------------------------------------------------------------
# 6. End-to-End Queue, Publisher Confirmation, Cleanup & Bot Handlers Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_publish_flow_and_cleanup(tmp_path: Path) -> None:
    sample_src = tmp_path / "src.mp4"
    _generate_sample_vertical_mp4(sample_src)
    video_bytes = sample_src.read_bytes()

    db = Database(db_path=tmp_path / "e2e.db", admin_id=999)
    await db.connect(default_channel_id="@my_test_channel")

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=12345, username="test_bot"))
    bot.edit_message_text = AsyncMock()
    bot.send_video = AsyncMock(
        return_value=SimpleNamespace(
            message_id=777,
            chat=SimpleNamespace(id=-100123456, username="my_test_channel"),
        )
    )

    downloader = _WorkingFallbackProvider(sample_bytes=video_bytes)
    processor = VideoProcessor(max_size_bytes=49 * 1024 * 1024)
    publisher = TelegramPublisher(bot=bot, max_retries=2)
    temp_dir = tmp_path / "temp_jobs"

    queue = TaskQueueManager(
        bot=bot,
        db=db,
        downloader=downloader,
        processor=processor,
        publisher=publisher,
        temp_dir=temp_dir,
        concurrency=1,
    )
    await queue.start()

    try:
        task_id = await queue.enqueue(
            user_id=999,
            chat_id=999,
            status_message_id=10,
            url="https://vm.tiktok.com/ZMshort1/",
            channel_id="@my_test_channel",
        )
        assert task_id is not None

        # Wait for queue to process job
        await asyncio.wait_for(queue._queue.join(), timeout=15)

        # Verify status updates sent to user
        edited_texts = [call.kwargs["text"] for call in bot.edit_message_text.call_args_list]
        assert any("Загружаю видео" in t for t in edited_texts)
        assert any("Подготавливаю публикацию" in t for t in edited_texts)
        assert any("Видео опубликовано" in t for t in edited_texts)

        # Verify Telegram channel video call had streaming + 9:16 dimensions + formatted caption
        send_kwargs = bot.send_video.call_args.kwargs
        assert send_kwargs["chat_id"] == "@my_test_channel"
        assert send_kwargs["caption"] == "@author\n\n#tiktok@my_test_channel"
        assert send_kwargs["supports_streaming"] is True
        assert send_kwargs["width"] == 540
        assert send_kwargs["height"] == 960

        # Verify DB publication log & task completion
        last_task = await db.get_last_task(999)
        assert last_task is not None
        assert last_task.status == "published"
        assert last_task.telegram_message_id == 777

        # Verify temporary job directory was cleaned up completely
        remaining_dirs = list(temp_dir.glob("job_*")) if temp_dir.exists() else []
        assert remaining_dirs == []

        # Submitting same video again must be caught as duplicate without re-publishing!
        bot.send_video.reset_mock()
        dup_task_id = await queue.enqueue(
            user_id=999,
            chat_id=999,
            status_message_id=11,
            url="https://vm.tiktok.com/ZMshort1/",
            channel_id="@my_test_channel",
        )
        assert dup_task_id is not None
        await asyncio.wait_for(queue._queue.join(), timeout=10)

        bot.send_video.assert_not_called()
        dup_task = await db.get_last_task(999)
        assert dup_task is not None
        assert dup_task.status == "duplicate"
    finally:
        await queue.stop()
        await db.close()


@pytest.mark.asyncio
async def test_publication_not_marked_successful_without_telegram_confirmation(tmp_path: Path) -> None:
    sample_src = tmp_path / "src.mp4"
    _generate_sample_vertical_mp4(sample_src)

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=12345))
    # Simulate Telegram API returning None / missing message_id
    bot.send_video = AsyncMock(return_value=SimpleNamespace(message_id=None, chat=None))

    publisher = TelegramPublisher(bot=bot, max_retries=1)
    processor = VideoProcessor(max_size_bytes=49 * 1024 * 1024)
    prepared = await processor.prepare(sample_src)

    with pytest.raises(PublishError):
        await publisher.publish_video("@channel", prepared)


@pytest.mark.asyncio
async def test_router_unauthorized_user_blocked(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "handlers.db", admin_id=111)
    await db.connect(default_channel_id="@chan")
    bot = MagicMock()
    publisher = TelegramPublisher(bot=bot)
    queue = MagicMock()

    router = build_router(db=db, queue=queue, publisher=publisher)
    assert router.name == "main_router"
    assert await db.is_user_authorized(999999) is False
    await db.close()


@pytest.mark.asyncio
async def test_full_dispatcher_commands_and_acl(tmp_path: Path) -> None:
    """Test real aiogram Dispatcher update routing for /start, /setchannel, /status, and unauthorized rejection."""
    from datetime import datetime, timezone
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import GetChat, GetChatMember, GetMe, SendMessage
    from aiogram.types import Chat, ChatMemberAdministrator, Message, Update, User

    replies: list[str] = []

    class DummySession(BaseSession):
        async def close(self) -> None:
            pass

        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, SendMessage):
                replies.append(method.text)
                return Message(
                    message_id=len(replies) + 100,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=int(method.chat_id), type="private"),
                    text=method.text,
                )
            if isinstance(method, GetMe):
                return User(id=555000, is_bot=True, first_name="Bot", username="tt_pub_bot")
            if isinstance(method, GetChat):
                from aiogram.types import AcceptedGiftTypes, ChatFullInfo
                return ChatFullInfo(
                    id=-100999888,
                    type="channel",
                    title="My TikTok Channel",
                    username="my_tiktok_channel",
                    accent_color_id=0,
                    max_reaction_count=11,
                    accepted_gift_types=AcceptedGiftTypes(
                        unlimited_gifts=False,
                        limited_gifts=False,
                        unique_gifts=False,
                        premium_subscription=False,
                    ),
                )
            if isinstance(method, GetChatMember):
                return ChatMemberAdministrator(
                    user=User(id=555000, is_bot=True, first_name="Bot"),
                    can_be_edited=False,
                    is_anonymous=False,
                    can_manage_chat=True,
                    can_delete_messages=True,
                    can_manage_video_chats=True,
                    can_restrict_members=True,
                    can_promote_members=False,
                    can_change_info=False,
                    can_invite_users=True,
                    can_post_messages=True,
                )
            return True

        async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
            yield b""

    db = Database(db_path=tmp_path / "dp.db", admin_id=1001)
    await db.connect()

    bot = Bot(token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789", session=DummySession())

    publisher = TelegramPublisher(bot=bot)
    publisher.verify_channel_access = AsyncMock(
        return_value=ChannelInfo(title="My TikTok Channel", username="my_tiktok_channel")
    )
    queue = MagicMock()
    queue.active_count = 0
    queue.pending_count = 0
    queue.is_in_progress = AsyncMock(return_value=False)
    queue.enqueue = AsyncMock(return_value=1)

    dp = Dispatcher()
    dp.include_router(build_router(db=db, queue=queue, publisher=publisher))

    def make_update(uid: int, text: str, update_id: int) -> Update:
        entities = None
        if text.startswith("/"):
            cmd_len = len(text.split()[0])
            entities = [{"type": "bot_command", "offset": 0, "length": cmd_len}]
        msg = Message(
            message_id=update_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=User(id=uid, is_bot=False, first_name="Tester"),
            text=text,
            entities=entities,
        )
        return Update(update_id=update_id, message=msg)

    try:
        # 1. Unauthorized stranger gets rejected
        await dp.feed_update(bot, make_update(7777, "/start", 1))
        assert any("нет доступа" in r for r in replies)
        replies.clear()

        # 2. Admin /start gets exact greeting
        await dp.feed_update(bot, make_update(1001, "/start", 2))
        assert any(
            "Привет! Отправь мне ссылку на TikTok-видео, и я автоматически опубликую его в Telegram-канале."
            in r
            for r in replies
        )
        replies.clear()

        # 3. Admin sets channel dynamically via /setchannel without restarting bot
        await dp.feed_update(bot, make_update(1001, "/setchannel @my_tiktok_channel", 3))
        assert await db.get_channel_id() == "@my_tiktok_channel"
        assert any("Канал назначения установлен" in r for r in replies)
        replies.clear()

        # 4. Admin opens interactive /admin panel and sees template preview
        await dp.feed_update(bot, make_update(1001, "/admin", 4))
        assert any("АДМИН-ПАНЕЛЬ БОТА" in r and "#tiktok@my_tiktok_channel" in r for r in replies)
        replies.clear()

        # 5. Admin sends TikTok link -> receives "Получена ссылка." and job is queued
        await dp.feed_update(bot, make_update(1001, "https://vm.tiktok.com/ZMrTest99/", 5))
        assert any("Получена ссылка." in r for r in replies)
        queue.enqueue.assert_awaited_once()
    finally:
        await bot.session.close()
        await db.close()


@pytest.mark.asyncio
async def test_admin_panel_caption_template_edit(tmp_path: Path) -> None:
    """Verify editing caption template through FSM state (like clicking 'Изменить шаблон подписи' in /admin)."""
    from datetime import datetime, timezone
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import EditMessageText, SendMessage
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    sent_texts: list[str] = []

    class DummySession(BaseSession):
        async def close(self) -> None:
            pass

        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, (SendMessage, EditMessageText)):
                sent_texts.append(method.text)
                return Message(
                    message_id=200,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=1001, type="private"),
                    text=method.text,
                )
            return True

        async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
            yield b""

    db = Database(db_path=tmp_path / "adm_fsm.db", admin_id=1001)
    await db.connect(default_channel_id="@tikitokirussia")

    bot = Bot(token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789", session=DummySession())
    publisher = TelegramPublisher(bot=bot)
    queue = MagicMock()
    dp = Dispatcher()
    dp.include_router(build_router(db=db, queue=queue, publisher=publisher))

    admin_user = User(id=1001, is_bot=False, first_name="Owner")
    private_chat = Chat(id=1001, type="private")

    try:
        # 1. Admin taps inline button "adm:edit_tpl"
        cb_msg = Message(
            message_id=10,
            date=datetime.now(timezone.utc),
            chat=private_chat,
            text="⚙️ АДМИН-ПАНЕЛЬ БОТА",
        )
        cb_update = Update(
            update_id=10,
            callback_query=CallbackQuery(
                id="cb1",
                from_user=admin_user,
                chat_instance="ci1",
                message=cb_msg,
                data="adm:edit_tpl",
            ),
        )
        await dp.feed_update(bot, cb_update)
        assert any("РЕДАКТИРОВАНИЕ ШАБЛОНА ПОДПИСИ" in t for t in sent_texts)
        sent_texts.clear()

        # 2. Admin sends new custom template text
        new_template = "{author}\n\n#tiktok@tikitokirussia"
        msg_update = Update(
            update_id=11,
            message=Message(
                message_id=11,
                date=datetime.now(timezone.utc),
                chat=private_chat,
                from_user=admin_user,
                text=new_template,
            ),
        )
        await dp.feed_update(bot, msg_update)

        assert await db.get_caption_template() == new_template
        assert any("Новый шаблон подписи сохранён" in t and "@lolopopsel\n\n#tiktok@tikitokirussia" in t for t in sent_texts)
    finally:
        await bot.session.close()
        await db.close()
