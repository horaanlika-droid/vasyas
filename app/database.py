"""
Async SQLite database layer powered strictly by Python's built-in `sqlite3` + `asyncio`.

Why stdlib `sqlite3` instead of external `aiosqlite`?
- Zero external C/pip dependencies that could fail to install on Bothost or PaaS containers
  (`ModuleNotFoundError: No module named 'aiosqlite'` is impossible).
- Thread-safe serialized async access via `asyncio.Lock` + `asyncio.to_thread`.

Stores:
- Dynamic bot settings (`channel_id`, `channel_username`, `owner_only`, `caption_enabled`, `caption_template`)
  editable directly from the Telegram inline admin panel (`/admin`).
- Allowed users list (in addition to `ADMIN_ID` from env).
- Published videos history (deduplication by `video_id + channel_id`).
- Task history for `/status` and audit logging.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CAPTION_TEMPLATE = "{author}\n\n#tiktok{channel}"


@dataclass
class TaskRecord:
    id: int
    user_id: int
    source_url: str
    video_id: str | None
    channel_id: str | None
    status: str
    error_message: str | None
    telegram_message_id: int | None
    created_at: str
    updated_at: str


class Database:
    """Async SQLite repository backed by stdlib sqlite3."""

    def __init__(self, db_path: Path, admin_id: int) -> None:
        self._db_path = db_path
        self._admin_id = admin_id
        self._conn: sqlite3.Connection | None = None
        self._db_lock = asyncio.Lock()

    async def connect(
        self,
        default_channel_id: str | None = None,
        default_owner_only: bool = False,
        default_include_caption: bool = True,
        default_caption_template: str = DEFAULT_CAPTION_TEMPLATE,
    ) -> None:
        """Initialize SQLite connection, schema, and seed defaults."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        def _init_sync() -> sqlite3.Connection:
            conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                os.chmod(self._db_path, 0o600)
            except OSError:
                pass

            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS allowed_users (
                    user_id INTEGER PRIMARY KEY,
                    added_by INTEGER NOT NULL,
                    note TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS publications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    video_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    published_by INTEGER NOT NULL,
                    telegram_message_id INTEGER NOT NULL,
                    title TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(video_id, channel_id)
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    source_url TEXT NOT NULL,
                    video_id TEXT,
                    channel_id TEXT,
                    status TEXT NOT NULL,
                    error_message TEXT,
                    telegram_message_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON tasks(user_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_publications_lookup ON publications(video_id, channel_id);
                """
            )

            now = self._now()
            conn.execute(
                """
                INSERT OR IGNORE INTO allowed_users (user_id, added_by, note, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (self._admin_id, self._admin_id, "owner (ADMIN_ID)", now),
            )

            if default_channel_id:
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    ("channel_id", default_channel_id, now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("owner_only", "1" if default_owner_only else "0", now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("include_caption", "1" if default_include_caption else "0", now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("caption_template", default_caption_template, now),
            )
            conn.commit()
            return conn

        async with self._db_lock:
            self._conn = await asyncio.to_thread(_init_sync)

        logger.info("SQLite database initialized at %s", self._db_path)

    async def close(self) -> None:
        async with self._db_lock:
            if self._conn is not None:
                conn = self._conn
                self._conn = None
                await asyncio.to_thread(conn.close)

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # --- Settings ---

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        conn = self._require_conn()

        def _get() -> str | None:
            cur = conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = cur.fetchone()
            return str(row["value"]) if row is not None else default

        async with self._db_lock:
            return await asyncio.to_thread(_get)

    async def set_setting(self, key: str, value: str) -> None:
        conn = self._require_conn()
        now = self._now()

        def _set() -> None:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            conn.commit()

        async with self._db_lock:
            await asyncio.to_thread(_set)

    async def get_channel_id(self) -> str | None:
        val = await self.get_setting("channel_id")
        return val.strip() if val and val.strip() else None

    async def set_channel_id(self, channel_id: str, channel_username: str | None = None) -> None:
        clean_id = channel_id.strip()
        await self.set_setting("channel_id", clean_id)
        if channel_username is not None:
            uname = channel_username.strip().lstrip("@")
            await self.set_setting("channel_username", f"@{uname}" if uname else "")
        elif clean_id.startswith("@"):
            await self.set_setting("channel_username", clean_id)

    async def get_channel_username(self) -> str:
        saved = await self.get_setting("channel_username", "")
        if saved and saved.strip():
            s = saved.strip()
            return s if s.startswith("@") else f"@{s}"
        ch_id = await self.get_channel_id()
        if ch_id and ch_id.startswith("@"):
            return ch_id
        return ""

    async def is_owner_only(self) -> bool:
        return (await self.get_setting("owner_only", "0")) == "1"

    async def set_owner_only(self, enabled: bool) -> None:
        await self.set_setting("owner_only", "1" if enabled else "0")

    async def include_caption(self) -> bool:
        return (await self.get_setting("include_caption", "1")) == "1"

    async def set_include_caption(self, enabled: bool) -> None:
        await self.set_setting("include_caption", "1" if enabled else "0")

    async def get_caption_template(self) -> str:
        val = await self.get_setting("caption_template", DEFAULT_CAPTION_TEMPLATE)
        return val if val is not None else DEFAULT_CAPTION_TEMPLATE

    async def set_caption_template(self, template: str) -> None:
        await self.set_setting("caption_template", template)

    # --- Authorization / ACL ---

    def is_admin(self, user_id: int) -> bool:
        return user_id == self._admin_id

    async def is_user_authorized(self, user_id: int) -> bool:
        if user_id == self._admin_id:
            return True
        if await self.is_owner_only():
            return False

        conn = self._require_conn()

        def _check() -> bool:
            cur = conn.execute("SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,))
            return cur.fetchone() is not None

        async with self._db_lock:
            return await asyncio.to_thread(_check)

    async def add_allowed_user(self, user_id: int, added_by: int, note: str = "") -> None:
        conn = self._require_conn()
        now = self._now()

        def _add() -> None:
            conn.execute(
                """
                INSERT INTO allowed_users (user_id, added_by, note, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET note = excluded.note
                """,
                (user_id, added_by, note, now),
            )
            conn.commit()

        async with self._db_lock:
            await asyncio.to_thread(_add)

    async def remove_allowed_user(self, user_id: int) -> bool:
        if user_id == self._admin_id:
            return False
        conn = self._require_conn()

        def _remove() -> bool:
            cur = conn.execute("DELETE FROM allowed_users WHERE user_id = ?", (user_id,))
            conn.commit()
            return cur.rowcount > 0

        async with self._db_lock:
            return await asyncio.to_thread(_remove)

    async def list_allowed_users(self) -> list[dict[str, Any]]:
        conn = self._require_conn()

        def _list() -> list[dict[str, Any]]:
            cur = conn.execute(
                "SELECT user_id, added_by, note, created_at FROM allowed_users ORDER BY created_at ASC"
            )
            return [dict(r) for r in cur.fetchall()]

        async with self._db_lock:
            return await asyncio.to_thread(_list)

    # --- Deduplication & Publication Logging ---

    async def is_video_published(self, video_id: str, channel_id: str) -> dict[str, Any] | None:
        conn = self._require_conn()

        def _lookup() -> dict[str, Any] | None:
            cur = conn.execute(
                """
                SELECT video_id, channel_id, telegram_message_id, created_at
                FROM publications
                WHERE video_id = ? AND channel_id = ?
                """,
                (video_id, channel_id),
            )
            row = cur.fetchone()
            return dict(row) if row else None

        async with self._db_lock:
            return await asyncio.to_thread(_lookup)

    async def record_publication(
        self,
        video_id: str,
        channel_id: str,
        source_url: str,
        published_by: int,
        telegram_message_id: int,
        title: str | None = None,
    ) -> None:
        conn = self._require_conn()
        now = self._now()

        def _record() -> None:
            conn.execute(
                """
                INSERT OR IGNORE INTO publications (
                    video_id, channel_id, source_url, published_by, telegram_message_id, title, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (video_id, channel_id, source_url, published_by, telegram_message_id, title, now),
            )
            conn.commit()

        async with self._db_lock:
            await asyncio.to_thread(_record)

    # --- Task Tracking (/status) ---

    async def create_task(self, user_id: int, source_url: str, channel_id: str | None) -> int:
        conn = self._require_conn()
        now = self._now()

        def _create() -> int:
            cur = conn.execute(
                """
                INSERT INTO tasks (user_id, source_url, channel_id, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, source_url, channel_id, "queued", now, now),
            )
            conn.commit()
            return int(cur.lastrowid)

        async with self._db_lock:
            return await asyncio.to_thread(_create)

    async def update_task(
        self,
        task_id: int,
        status: str,
        *,
        video_id: str | None = None,
        channel_id: str | None = None,
        error_message: str | None = None,
        telegram_message_id: int | None = None,
    ) -> None:
        conn = self._require_conn()
        fields = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, self._now()]

        if video_id is not None:
            fields.append("video_id = ?")
            params.append(video_id)
        if channel_id is not None:
            fields.append("channel_id = ?")
            params.append(channel_id)
        if error_message is not None:
            fields.append("error_message = ?")
            params.append(error_message)
        if telegram_message_id is not None:
            fields.append("telegram_message_id = ?")
            params.append(telegram_message_id)

        params.append(task_id)
        query = f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?"

        def _upd() -> None:
            conn.execute(query, params)
            conn.commit()

        async with self._db_lock:
            await asyncio.to_thread(_upd)

    async def get_last_task(self, user_id: int | None = None) -> TaskRecord | None:
        conn = self._require_conn()
        if user_id is not None:
            sql = "SELECT * FROM tasks WHERE user_id = ? ORDER BY id DESC LIMIT 1"
            params: tuple[Any, ...] = (user_id,)
        else:
            sql = "SELECT * FROM tasks ORDER BY id DESC LIMIT 1"
            params = ()

        def _get_last() -> TaskRecord | None:
            cur = conn.execute(sql, params)
            row = cur.fetchone()
            if not row:
                return None
            return TaskRecord(
                id=row["id"],
                user_id=row["user_id"],
                source_url=row["source_url"],
                video_id=row["video_id"],
                channel_id=row["channel_id"],
                status=row["status"],
                error_message=row["error_message"],
                telegram_message_id=row["telegram_message_id"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

        async with self._db_lock:
            return await asyncio.to_thread(_get_last)
