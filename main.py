"""
Entry point for TikTok to Telegram Auto Publisher Bot.

Designed to work out of the box on Bothost, Docker, or any Linux VPS
with just BOT_TOKEN and ADMIN_ID set in environment variables.
Includes automatic pip bootstrap if the hosting panel skipped installing requirements.txt.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import subprocess
import sys
from pathlib import Path


def _ensure_dependencies() -> None:
    """
    Some bot hosting panels run `python main.py` directly without installing `requirements.txt`.
    Check core runtime imports and auto-install `requirements.txt` once if missing.
    """
    required_modules = ("aiogram", "yt_dlp", "aiohttp", "dotenv")
    missing = [mod for mod in required_modules if importlib.util.find_spec(mod) is None]
    if not missing:
        return

    req_file = Path(__file__).resolve().parent / "requirements.txt"
    print(
        f"[BOOTSTRAP] Missing packages ({', '.join(missing)}). Installing from {req_file}...",
        flush=True,
    )
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", str(req_file)])


_ensure_dependencies()

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.types import BotCommand  # noqa: E402

from app.config import load_config  # noqa: E402
from app.database import Database  # noqa: E402
from app.downloaders import CompositeTikTokDownloader, TikWMDownloader, YtDlpDownloader  # noqa: E402
from app.handlers import build_router  # noqa: E402
from app.logger import setup_logging  # noqa: E402
from app.processor import VideoProcessor  # noqa: E402
from app.publisher import TelegramPublisher  # noqa: E402
from app.queue_worker import TaskQueueManager  # noqa: E402
from app.utils.ffmpeg_locator import get_ffmpeg_path  # noqa: E402


async def _set_bot_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="Приветствие и инструкция"),
        BotCommand(command="status", description="Статус последней задачи"),
        BotCommand(command="admin", description="Админ-панель (для владельца)"),
        BotCommand(command="help", description="Справка"),
    ]
    await bot.set_my_commands(commands)


async def run_bot() -> None:
    config = load_config()
    setup_logging(config.log_dir, level=config.log_level, bot_token=config.bot_token)
    logger = logging.getLogger("main")

    ffmpeg_bin = get_ffmpeg_path()
    if ffmpeg_bin:
        logger.info("FFmpeg binary ready: %s", ffmpeg_bin)
    else:
        logger.warning("FFmpeg binary not found; fallback stream copy only")

    db = Database(db_path=config.db_path, admin_id=config.admin_id)
    await db.connect(
        default_channel_id=config.default_channel_id,
        default_owner_only=config.default_owner_only,
        default_include_caption=config.default_include_caption,
        default_caption_template=config.default_caption_template,
    )

    bot = Bot(token=config.bot_token)
    dp = Dispatcher()

    # Modular downloader: primary yt-dlp + automatic fallback TikWM (clean no-watermark streams)
    downloader = CompositeTikTokDownloader(
        providers=[
            YtDlpDownloader(
                timeout_sec=config.download_timeout_sec,
                max_filesize_bytes=config.max_file_size_bytes * 3,
            ),
            TikWMDownloader(
                timeout_sec=config.download_timeout_sec,
                max_filesize_bytes=config.max_file_size_bytes * 3,
            ),
        ],
        max_retries=config.max_retries,
        retry_base_delay_sec=config.retry_base_delay_sec,
    )

    processor = VideoProcessor(
        max_size_bytes=config.max_file_size_bytes,
        timeout_sec=config.process_timeout_sec,
    )

    publisher = TelegramPublisher(
        bot=bot,
        max_retries=config.max_retries,
        publish_timeout_sec=config.publish_timeout_sec,
    )

    queue = TaskQueueManager(
        bot=bot,
        db=db,
        downloader=downloader,
        processor=processor,
        publisher=publisher,
        temp_dir=config.temp_dir,
        concurrency=config.worker_concurrency,
    )

    dp.include_router(build_router(db=db, queue=queue, publisher=publisher))

    try:
        me = await bot.get_me()
        logger.info(
            "Bot @%s (id=%d) initialized. Admin ID=%d",
            me.username,
            me.id,
            config.admin_id,
        )
        await _set_bot_commands(bot)
        await bot.delete_webhook(drop_pending_updates=True)
        await queue.start()

        logger.info("Starting polling...")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        logger.info("Shutting down gracefully...")
        await queue.stop()
        await db.close()
        await bot.session.close()


def main() -> None:
    try:
        asyncio.run(run_bot())
    except (KeyboardInterrupt, SystemExit):
        pass
    except ValueError as cfg_err:
        print(f"[CONFIG ERROR] {cfg_err}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
