"""
Structured logging setup with automatic secret masking and log rotation.
"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


class SecretMaskingFilter(logging.Filter):
    """Masks Telegram bot tokens in log messages so secrets never leak to disk or stdout."""

    _TOKEN_RE = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")

    def __init__(self, extra_secret: str | None = None) -> None:
        super().__init__()
        self._extra_secret = extra_secret

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        masked = self._TOKEN_RE.sub("***BOT_TOKEN***", msg)
        if self._extra_secret and self._extra_secret in masked:
            masked = masked.replace(self._extra_secret, "***SECRET***")
        if masked != msg:
            record.msg = masked
            record.args = ()
        return True


def setup_logging(log_dir: Path, level: str = "INFO", bot_token: str | None = None) -> None:
    """Configure console and rotating file logging."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "bot.log"

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    mask_filter = SecretMaskingFilter(extra_secret=bot_token)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(mask_filter)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,  # 5 MB per log file
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(mask_filter)

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)
    root_logger.handlers.clear()
    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)

    # Reduce noise from third-party libraries
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("yt_dlp").setLevel(logging.WARNING)
