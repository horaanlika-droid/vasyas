"""
Configuration module.

Only BOT_TOKEN (if not auto-injected by Bothost) and ADMIN_ID are required in env.
Everything else has sensible defaults out of the box and can also be overridden
either via environment variables or dynamically via admin commands stored in SQLite.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ModuleNotFoundError:
    pass


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    """Immutable startup configuration with safe defaults for Bothost / VPS."""

    bot_token: str
    admin_id: int

    # Optional default channel (can be set/changed dynamically via /setchannel in DB)
    default_channel_id: str | None = None

    # Defaults (no env setup required)
    db_path: Path = BASE_DIR / "data" / "bot.db"
    temp_dir: Path = BASE_DIR / "temp"
    log_dir: Path = BASE_DIR / "logs"
    log_level: str = "INFO"

    max_file_size_mb: int = 50
    download_timeout_sec: int = 120
    process_timeout_sec: int = 180
    publish_timeout_sec: int = 120
    max_retries: int = 3
    retry_base_delay_sec: float = 2.0
    worker_concurrency: int = 1

    # By default publish formatted caption (@author + #tiktok@channel), editable in /admin panel
    default_include_caption: bool = True
    default_caption_template: str = "{author}\n\n#tiktok{channel}"
    # By default only ADMIN_ID (or explicitly allowed users in DB) can use the bot
    default_owner_only: bool = False

    @property
    def max_file_size_bytes(self) -> int:
        # Leave a 512 KB safety margin under Telegram Bot API's 50 MB limit
        return self.max_file_size_mb * 1024 * 1024 - (512 * 1024)


def load_config() -> Config:
    """Load configuration from environment variables with defaults."""
    # Support standard BOT_TOKEN as well as TOKEN (used by some hosting panels)
    bot_token = (
        os.getenv("BOT_TOKEN")
        or os.getenv("TOKEN")
        or os.getenv("TELEGRAM_BOT_TOKEN")
        or ""
    ).strip()

    admin_id_raw = (os.getenv("ADMIN_ID") or "").strip()

    if not bot_token:
        raise ValueError(
            "Не задан токен бота! Укажите переменную окружения BOT_TOKEN "
            "(или добавьте токен в настройках Bothost / файле .env)."
        )

    if not admin_id_raw:
        raise ValueError(
            "Не задан ADMIN_ID! Укажите ваш числовой Telegram ID в переменной окружения ADMIN_ID."
        )

    try:
        admin_id = int(admin_id_raw)
    except ValueError as exc:
        raise ValueError(
            f"Некорректный ADMIN_ID='{admin_id_raw}'. Ожидается числовой Telegram User ID (например, 123456789)."
        ) from exc

    default_channel = (os.getenv("CHANNEL_ID") or "").strip() or None

    data_dir = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
    temp_dir = Path(os.getenv("TEMP_DIR", str(BASE_DIR / "temp")))
    log_dir = Path(os.getenv("LOG_DIR", str(BASE_DIR / "logs")))

    # Ensure runtime directories exist with restricted permissions (0700)
    for directory in (data_dir, temp_dir, log_dir):
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass

    return Config(
        bot_token=bot_token,
        admin_id=admin_id,
        default_channel_id=default_channel,
        db_path=Path(os.getenv("DB_PATH", str(data_dir / "bot.db"))),
        temp_dir=temp_dir,
        log_dir=log_dir,
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        max_file_size_mb=_parse_int(os.getenv("MAX_FILE_SIZE_MB"), 50),
        download_timeout_sec=_parse_int(os.getenv("DOWNLOAD_TIMEOUT_SEC"), 120),
        process_timeout_sec=_parse_int(os.getenv("PROCESS_TIMEOUT_SEC"), 180),
        publish_timeout_sec=_parse_int(os.getenv("PUBLISH_TIMEOUT_SEC"), 120),
        max_retries=_parse_int(os.getenv("MAX_RETRIES"), 3),
        retry_base_delay_sec=float(os.getenv("RETRY_BASE_DELAY_SEC", "2.0")),
        worker_concurrency=max(1, _parse_int(os.getenv("WORKER_CONCURRENCY"), 1)),
        default_include_caption=_parse_bool(os.getenv("INCLUDE_CAPTION"), True),
        default_caption_template=os.getenv("CAPTION_TEMPLATE", "{author}\n\n#tiktok{channel}"),
        default_owner_only=_parse_bool(os.getenv("OWNER_ONLY"), False),
    )
