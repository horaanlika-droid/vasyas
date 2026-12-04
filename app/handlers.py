"""
Telegram Bot Handlers (aiogram 3.x).

Minimalistic user interface:
- /start  — exact greeting & instructions
- /help   — concise usage help (+ admin cheat sheet for owner)
- /status — status of the latest task & queue state

Admin commands (available ONLY to ADMIN_ID, so nothing needs to be hardcoded in .env):
- /setchannel <@channel | -100id> — set or change target Telegram channel on the fly
- Forward any post from target channel in DM — auto-detects and sets channel ID!
- /adduser <user_id> — add user to allowed list
- /deluser <user_id> — remove user from allowed list
- /users — show allowed users
- /owneronly <on|off> — restrict bot strictly to ADMIN_ID
- /caption <on|off> — toggle keeping original TikTok caption (default: off — clean video)
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from app.database import Database
from app.publisher import PublishError, TelegramPublisher
from app.queue_worker import TaskQueueManager
from app.utils.urls import extract_tiktok_urls

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "queued": "📥 В очереди",
    "downloading": "⏳ Загружаю видео",
    "processing": "⚙️ Подготавливаю публикацию",
    "publishing": "📤 Публикую в канал",
    "published": "✅ Видео опубликовано",
    "duplicate": "ℹ️ Пропущено (дубликат)",
    "failed": "❌ Ошибка",
}


def build_router(
    *,
    db: Database,
    queue: TaskQueueManager,
    publisher: TelegramPublisher,
) -> Router:
    router = Router(name="main_router")
    # Operate strictly in private chats with the bot
    router.message.filter(F.chat.type == ChatType.PRIVATE)

    async def _ensure_authorized(message: Message) -> bool:
        user = message.from_user
        if not user:
            return False
        if await db.is_user_authorized(user.id):
            return True
        logger.warning("Unauthorized access attempt from user_id=%s (@%s)", user.id, user.username)
        await message.answer("⛔ У вас нет доступа к этому боту.")
        return False

    async def _ensure_admin(message: Message) -> bool:
        user = message.from_user
        if not user or not db.is_admin(user.id):
            await message.answer("⛔ Эта команда доступна только администратору бота.")
            return False
        return True

    # --- Standard Commands ---

    @router.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        if not await _ensure_authorized(message):
            return

        greeting = (
            "Привет! Отправь мне ссылку на TikTok-видео, и я автоматически опубликую его в Telegram-канале."
        )

        # Helpful one-time hint for owner if channel is not configured yet
        if message.from_user and db.is_admin(message.from_user.id):
            channel_id = await db.get_channel_id()
            if not channel_id:
                greeting += (
                    "\n\n⚙️ Канал ещё не привязан. Добавьте бота администратором в ваш канал "
                    "и отправьте команду:\n/setchannel @имя_канала\n"
                    "(или просто перешлите сюда любое сообщение из нужного канала)."
                )

        await message.answer(greeting)

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        if not await _ensure_authorized(message):
            return

        lines = [
            "📖 Как пользоваться ботом:",
            "",
            "1. Скопируйте ссылку на видео в TikTok (обычную или короткую vm.tiktok.com / vt.tiktok.com).",
            "2. Отправьте ссылку мне в личные сообщения.",
            "3. Дождитесь статуса «Видео опубликовано».",
            "",
            "Команды:",
            "/start — приветствие",
            "/help — эта справка",
            "/status — состояние последней задачи",
        ]

        if message.from_user and db.is_admin(message.from_user.id):
            channel = await db.get_channel_id() or "не задан"
            owner_only = "вкл" if await db.is_owner_only() else "выкл"
            caption_mode = "вкл" if await db.include_caption() else "выкл (без текста)"
            lines.extend(
                [
                    "",
                    "🔐 Управление (только для владельца):",
                    f"• Текущий канал: {channel}",
                    f"• Только владелец: {owner_only}",
                    f"• Подпись к видео: {caption_mode}",
                    "",
                    "/setchannel @channel — задать/сменить канал (или перешлите пост из канала)",
                    "/adduser <id> — разрешить доступ пользователю",
                    "/deluser <id> — закрыть доступ пользователю",
                    "/users — список разрешённых пользователей",
                    "/owneronly on|off — режим «только владелец»",
                    "/caption on|off — сохранять исходную подпись TikTok",
                ]
            )

        await message.answer("\n".join(lines))

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not await _ensure_authorized(message):
            return

        user_id = message.from_user.id if message.from_user else None
        # Admin sees overall latest task if they want, or user's own latest task
        task = await db.get_last_task(None if (user_id and db.is_admin(user_id)) else user_id)

        if not task:
            await message.answer("Пока не было ни одной задачи. Отправьте ссылку на TikTok-видео!")
            return

        human_status = STATUS_LABELS.get(task.status, task.status)
        lines = [
            f"📊 Последняя задача #{task.id}",
            f"Статус: {human_status}",
            f"Ссылка: {task.source_url}",
        ]
        if task.channel_id:
            lines.append(f"Канал: {task.channel_id}")
        if task.error_message and task.status in ("failed", "duplicate"):
            lines.append(f"Детали: {task.error_message}")
        lines.append(f"Обновлено: {task.updated_at}")

        if queue.active_count or queue.pending_count:
            lines.append(
                f"\nАктивных задач: {queue.active_count} | В очереди: {queue.pending_count}"
            )

        await message.answer("\n".join(lines), disable_web_page_preview=True)

    # --- Admin Configuration Commands ---

    @router.message(Command("setchannel"))
    async def cmd_setchannel(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin(message):
            return

        arg = (command.args or "").strip()
        if not arg:
            current = await db.get_channel_id() or "не задан"
            await message.answer(
                f"Текущий канал: {current}\n\n"
                "Чтобы изменить канал:\n"
                "1) Добавьте бота администратором в канал с правом публикации.\n"
                "2) Отправьте `/setchannel @username_канала` или `/setchannel -1001234567890`\n"
                "Либо просто перешлите в этот чат любое сообщение из нужного канала."
            )
            return

        # Normalize t.me/channel links if user pasted https://t.me/mychannel
        if arg.startswith(("https://t.me/", "http://t.me/", "t.me/")):
            slug = arg.split("t.me/", 1)[1].strip("/").split("/")[0]
            if slug and not slug.startswith("+"):
                arg = f"@{slug}"

        try:
            title = await publisher.verify_channel_access(arg)
        except PublishError as exc:
            await message.answer(f"❌ {exc.user_message}")
            return

        await db.set_channel_id(arg)
        logger.info("Admin %s updated channel_id to %s (%s)", message.from_user.id, arg, title)
        await message.answer(f"✅ Канал назначения установлен: {title} ({arg})")

    @router.message(Command("adduser"))
    async def cmd_adduser(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin(message):
            return

        arg = (command.args or "").strip()
        if not arg or not arg.isdigit():
            await message.answer("Использование: /adduser 123456789")
            return

        target_id = int(arg)
        await db.add_allowed_user(target_id, added_by=message.from_user.id, note="added via /adduser")
        logger.info("Admin added allowed user_id=%d", target_id)
        await message.answer(f"✅ Пользователь {target_id} добавлен в список разрешённых.")

    @router.message(Command("deluser"))
    async def cmd_deluser(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin(message):
            return

        arg = (command.args or "").strip()
        if not arg or not arg.isdigit():
            await message.answer("Использование: /deluser 123456789")
            return

        target_id = int(arg)
        if db.is_admin(target_id):
            await message.answer("Нельзя удалить главного администратора (ADMIN_ID).")
            return

        removed = await db.remove_allowed_user(target_id)
        if removed:
            logger.info("Admin removed allowed user_id=%d", target_id)
            await message.answer(f"✅ Пользователь {target_id} удалён из списка разрешённых.")
        else:
            await message.answer(f"Пользователь {target_id} не найден в списке.")

    @router.message(Command("users"))
    async def cmd_users(message: Message) -> None:
        if not await _ensure_admin(message):
            return

        users = await db.list_allowed_users()
        owner_only = await db.is_owner_only()
        header = (
            "🔒 Включён режим «только владелец» (остальные временно отключены).\n\n"
            if owner_only
            else ""
        )
        items = [
            f"• {u['user_id']}" + (" (ADMIN)" if db.is_admin(u["user_id"]) else "")
            for u in users
        ]
        await message.answer(header + "Разрешённые пользователи:\n" + "\n".join(items))

    @router.message(Command("owneronly"))
    async def cmd_owneronly(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin(message):
            return

        arg = (command.args or "").strip().lower()
        if arg not in ("on", "off", "1", "0"):
            current = "включён" if await db.is_owner_only() else "выключен"
            await message.answer(
                f"Режим «только владелец» сейчас {current}.\n"
                "Использование: /owneronly on или /owneronly off"
            )
            return

        enabled = arg in ("on", "1")
        await db.set_owner_only(enabled)
        state_str = "включён (бот отвечает только ADMIN_ID)" if enabled else "выключен (работает белый список)"
        await message.answer(f"✅ Режим «только владелец» {state_str}.")

    @router.message(Command("caption"))
    async def cmd_caption(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin(message):
            return

        arg = (command.args or "").strip().lower()
        if arg not in ("on", "off", "1", "0"):
            current = "включено" if await db.include_caption() else "выключено (публикуется чистое видео без текста)"
            await message.answer(
                f"Сохранение исходной подписи сейчас {current}.\n"
                "Использование: /caption on или /caption off"
            )
            return

        enabled = arg in ("on", "1")
        await db.set_include_caption(enabled)
        state_str = "включено" if enabled else "выключено (публикация без дополнительного текста)"
        await message.answer(f"✅ Сохранение подписи к видео {state_str}.")

    # --- Forwarded Channel Post Shortcut for Admin ---

    @router.message(F.forward_origin)
    async def handle_forwarded_channel_post(message: Message) -> None:
        """Allow admin to bind a private/public channel simply by forwarding any message from it."""
        if not message.from_user or not db.is_admin(message.from_user.id):
            if not await _ensure_authorized(message):
                return

        # If message actually contains a TikTok link, process it as a link!
        text_content = message.text or message.caption or ""
        if extract_tiktok_urls(text_content):
            await handle_text_with_links(message)
            return

        if not message.from_user or not db.is_admin(message.from_user.id):
            await message.answer("Отправьте ссылку на видео из TikTok.")
            return

        origin = message.forward_origin
        chat = getattr(origin, "chat", None)
        if chat and chat.type == ChatType.CHANNEL:
            channel_ref = f"@{chat.username}" if chat.username else str(chat.id)
            try:
                title = await publisher.verify_channel_access(channel_ref)
            except PublishError as exc:
                await message.answer(
                    f"Обнаружен канал «{chat.title}» ({channel_ref}), но:\n❌ {exc.user_message}"
                )
                return

            await db.set_channel_id(channel_ref)
            logger.info("Admin bound channel via forwarded message: %s (%s)", channel_ref, title)
            await message.answer(f"✅ Канал назначения установлен: {title} ({channel_ref})")
            return

        await message.answer("Отправьте ссылку на TikTok-видео для публикации.")

    # --- Main Message Handler (TikTok URLs) ---

    @router.message(F.text | F.caption)
    async def handle_text_with_links(message: Message) -> None:
        if not await _ensure_authorized(message):
            return

        raw_text = message.text or message.caption or ""
        urls = extract_tiktok_urls(raw_text)

        if not urls:
            if "tiktok" in raw_text.lower():
                await message.answer(
                    "❌ Не удалось распознать корректную ссылку на видео TikTok.\n"
                    "Поддерживаются ссылки вида:\n"
                    "• https://www.tiktok.com/@user/video/...\n"
                    "• https://vm.tiktok.com/...\n"
                    "• https://vt.tiktok.com/..."
                )
            else:
                await message.answer(
                    "Отправьте ссылку на TikTok-видео, и я опубликую его в Telegram-канале."
                )
            return

        channel_id = await db.get_channel_id()
        if not channel_id:
            if message.from_user and db.is_admin(message.from_user.id):
                await message.answer(
                    "⚠️ Сначала укажите Telegram-канал для публикаций:\n"
                    "1. Добавьте бота администратором в канал с правом публикации.\n"
                    "2. Отправьте `/setchannel @имя_канала` или перешлите сюда любое сообщение из канала."
                )
            else:
                await message.answer("⚠️ Канал для публикаций ещё не настроен администратором.")
            return

        for url in urls:
            if await queue.is_in_progress(url):
                await message.answer(f"⏳ Эта ссылка уже обрабатывается прямо сейчас:\n{url}")
                continue

            # Step 1: Immediate feedback — "Получена ссылка."
            status_text = "📥 Получена ссылка."
            if queue.active_count > 0 or queue.pending_count > 0:
                status_text = f"📥 Получена ссылка. (Позиция в очереди: {queue.pending_count + 1})"

            status_msg = await message.answer(status_text, disable_web_page_preview=True)

            task_id = await queue.enqueue(
                user_id=message.from_user.id,
                chat_id=message.chat.id,
                status_message_id=status_msg.message_id,
                url=url,
                channel_id=channel_id,
            )
            if task_id is None:
                await status_msg.edit_text("⏳ Эта ссылка уже находится в обработке.")

    @router.message()
    async def handle_other_content(message: Message) -> None:
        if not await _ensure_authorized(message):
            return
        await message.answer("Отправьте текстовую ссылку на видео из TikTok.")

    return router
