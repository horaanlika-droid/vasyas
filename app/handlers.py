"""
Telegram Bot Handlers (aiogram 3.x) with Interactive Inline Admin Panel.

Minimalistic user interface:
- /start  — greeting & quick button to Admin Panel for owner
- /help   — concise usage help
- /status — status of the latest task & queue state

Interactive Admin Panel (/admin — available ONLY to ADMIN_ID):
- View current channel, caption preview, caption template, and access settings
- Edit caption template visually with live preview (`{author}`, `{channel}`, `{description}`, `{url}`)
- Reset caption template to default (`{author}\n\n#tiktok{channel}` -> `@lolopopsel\n\n#tiktok@channel`)
- Toggle caption on/off with one tap
- Change target Telegram channel (by @username, -100id, t.me link, or forwarding any channel post)
- Manage allowed users list & toggle "owner only" mode
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.database import DEFAULT_CAPTION_TEMPLATE, Database
from app.downloaders.base import VideoMetadata
from app.publisher import PublishError, TelegramPublisher
from app.queue_worker import TaskQueueManager
from app.utils.caption import render_post_caption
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


class AdminStates(StatesGroup):
    waiting_caption_template = State()
    waiting_channel = State()
    waiting_add_user = State()
    waiting_del_user = State()


def _cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Назад в админ-панель", callback_data="adm:menu")]
        ]
    )


def _normalize_channel_input(raw: str) -> str:
    arg = raw.strip()
    if arg.startswith(("https://t.me/", "http://t.me/", "t.me/")):
        slug = arg.split("t.me/", 1)[1].strip("/").split("/")[0]
        if slug and not slug.startswith("+"):
            return f"@{slug}"
    return arg


def build_router(
    *,
    db: Database,
    queue: TaskQueueManager,
    publisher: TelegramPublisher,
) -> Router:
    router = Router(name="main_router")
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

    async def _ensure_admin_msg(message: Message) -> bool:
        user = message.from_user
        if not user or not db.is_admin(user.id):
            await message.answer("⛔ Эта команда доступна только администратору бота.")
            return False
        return True

    async def _ensure_admin_cb(callback: CallbackQuery) -> bool:
        user = callback.from_user
        if not user or not db.is_admin(user.id):
            await callback.answer("⛔ Только для администратора.", show_alert=True)
            return False
        return True

    async def _render_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
        channel_id = await db.get_channel_id()
        channel_uname = await db.get_channel_username()
        cap_on = await db.include_caption()
        template = await db.get_caption_template()
        owner_only = await db.is_owner_only()
        users = await db.list_allowed_users()

        sample_meta = VideoMetadata(
            video_id="7000000000000000000",
            canonical_url="https://www.tiktok.com/@lolopopsel/video/7000000000000000000",
            title="Оригинальное описание из TikTok",
            description="Оригинальное описание из TikTok",
            author="lolopopsel",
        )
        preview_chan = channel_uname or "@tikitokirussia"
        preview = (
            render_post_caption(
                template=template,
                metadata=sample_meta,
                channel_username=preview_chan,
            )
            if cap_on
            else "(без подписи — публикуется только видео)"
        )

        channel_label = channel_id or "⚠️ не привязан"
        if channel_id and channel_uname and channel_id != channel_uname:
            channel_label = f"{channel_uname} ({channel_id})"

        text = (
            "⚙️ АДМИН-ПАНЕЛЬ БОТА\n\n"
            f"📢 Канал: {channel_label}\n"
            f"📝 Подпись под видео: {'включена ✅' if cap_on else 'выключена ❌'}\n"
            f"🔒 Только владелец: {'да' if owner_only else 'нет'} (пользователей: {len(users)})\n\n"
            "👁 Предпросмотр поста в канале:\n"
            "━━━━━━━━━━━━━━━\n"
            f"{preview}\n"
            "━━━━━━━━━━━━━━━\n"
            f"Текущий шаблон:\n{template}"
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✏️ Изменить шаблон подписи",
                        callback_data="adm:edit_tpl",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"📝 Подпись: {'ВКЛ ✅' if cap_on else 'ВЫКЛ ❌'}",
                        callback_data="adm:toggle_cap",
                    ),
                    InlineKeyboardButton(
                        text="🔄 Сбросить шаблон",
                        callback_data="adm:reset_tpl",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="📢 Сменить канал",
                        callback_data="adm:set_channel",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="👥 Пользователи",
                        callback_data="adm:users",
                    ),
                    InlineKeyboardButton(
                        text=f"🔒 Owner-only: {'ВКЛ' if owner_only else 'ВЫКЛ'}",
                        callback_data="adm:toggle_owner",
                    ),
                ],
            ]
        )
        return text, kb

    # ------------------------------------------------------------------
    # Standard Commands (/start, /help, /status, /admin)
    # ------------------------------------------------------------------

    @router.message(Command("start"))
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        if not await _ensure_authorized(message):
            return

        greeting = (
            "Привет! Отправь мне ссылку на TikTok-видео, и я автоматически опубликую его в Telegram-канале."
        )

        reply_kb: InlineKeyboardMarkup | None = None
        if message.from_user and db.is_admin(message.from_user.id):
            channel_id = await db.get_channel_id()
            if not channel_id:
                greeting += (
                    "\n\n⚙️ Канал ещё не привязан. Нажмите кнопку «⚙️ Админ-панель» ниже "
                    "(или просто перешлите сюда любое сообщение из вашего канала)."
                )
            reply_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="adm:menu")]
                ]
            )

        await message.answer(greeting, reply_markup=reply_kb)

    @router.message(Command("admin"))
    async def cmd_admin(message: Message, state: FSMContext) -> None:
        await state.clear()
        if not await _ensure_admin_msg(message):
            return
        text, kb = await _render_admin_panel()
        await message.answer(text, reply_markup=kb, disable_web_page_preview=True)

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
            "/status — состояние последней задачи",
            "/help — эта справка",
        ]

        if message.from_user and db.is_admin(message.from_user.id):
            lines.extend(
                [
                    "",
                    "🔐 Для владельца:",
                    "/admin — открыть интерактивную админ-панель (настройка подписи, канала и доступа)",
                ]
            )

        await message.answer("\n".join(lines))

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not await _ensure_authorized(message):
            return

        user_id = message.from_user.id if message.from_user else None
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

    # ------------------------------------------------------------------
    # Interactive Admin Panel Callbacks
    # ------------------------------------------------------------------

    @router.callback_query(F.data == "adm:menu")
    async def cb_admin_menu(callback: CallbackQuery, state: FSMContext) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await state.clear()
        await callback.answer()
        text, kb = await _render_admin_panel()
        if callback.message:
            await callback.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

    @router.callback_query(F.data == "adm:toggle_cap")
    async def cb_toggle_caption(callback: CallbackQuery) -> None:
        if not await _ensure_admin_cb(callback):
            return
        new_val = not (await db.include_caption())
        await db.set_include_caption(new_val)
        await callback.answer("Подпись включена ✅" if new_val else "Подпись выключена ❌")
        text, kb = await _render_admin_panel()
        if callback.message:
            await callback.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

    @router.callback_query(F.data == "adm:reset_tpl")
    async def cb_reset_template(callback: CallbackQuery) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await db.set_caption_template(DEFAULT_CAPTION_TEMPLATE)
        await db.set_include_caption(True)
        await callback.answer("Шаблон сброшен к стандартному виду ✅")
        text, kb = await _render_admin_panel()
        if callback.message:
            await callback.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

    @router.callback_query(F.data == "adm:edit_tpl")
    async def cb_edit_template(callback: CallbackQuery, state: FSMContext) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await state.set_state(AdminStates.waiting_caption_template)
        await callback.answer()
        current_tpl = await db.get_caption_template()
        prompt = (
            "✏️ РЕДАКТИРОВАНИЕ ШАБЛОНА ПОДПИСИ\n\n"
            "Отправьте новым сообщением желаемый текст шаблона подписи.\n\n"
            "Доступные переменные (подставляются автоматически):\n"
            "• {author} — ник автора в TikTok с @ (например: @lolopopsel)\n"
            "• {channel} — юзернейм вашего ТГ-канала с @ (например: @tikitokirussia)\n"
            "• {description} — оригинальное описание ролика из TikTok\n"
            "• {url} — ссылка на оригинал в TikTok\n\n"
            "Пример (как по умолчанию):\n"
            "{author}\n\n"
            "#tiktok{channel}\n\n"
            "Или с фиксированным тегом:\n"
            "{author}\n\n"
            "#tiktok@tikitokirussia\n\n"
            f"Сейчас установлено:\n{current_tpl}"
        )
        if callback.message:
            await callback.message.edit_text(
                prompt,
                reply_markup=_cancel_kb(),
                disable_web_page_preview=True,
            )

    @router.callback_query(F.data == "adm:set_channel")
    async def cb_set_channel_prompt(callback: CallbackQuery, state: FSMContext) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await state.set_state(AdminStates.waiting_channel)
        await callback.answer()
        current = await db.get_channel_id() or "не задан"
        prompt = (
            "📢 НАСТРОЙКА КАНАЛА ПУБЛИКАЦИИ\n\n"
            f"Текущий канал: {current}\n\n"
            "1. Добавьте этого бота в администраторы канала с правом «Публикация сообщений».\n"
            "2. Отправьте сюда @username канала (например @tikitokirussia), числовой ID (-100...) "
            "или просто перешлите любое сообщение из нужного канала."
        )
        if callback.message:
            await callback.message.edit_text(prompt, reply_markup=_cancel_kb())

    @router.callback_query(F.data == "adm:toggle_owner")
    async def cb_toggle_owner_only(callback: CallbackQuery) -> None:
        if not await _ensure_admin_cb(callback):
            return
        new_val = not (await db.is_owner_only())
        await db.set_owner_only(new_val)
        await callback.answer("Режим «только владелец» ВКЛ" if new_val else "Белый список активен")
        text, kb = await _render_admin_panel()
        if callback.message:
            await callback.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

    @router.callback_query(F.data == "adm:users")
    async def cb_users_menu(callback: CallbackQuery, state: FSMContext) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await state.clear()
        await callback.answer()
        users = await db.list_allowed_users()
        lines = [
            "👥 РАЗРЕШЁННЫЕ ПОЛЬЗОВАТЕЛИ\n",
            *[
                f"• {u['user_id']}" + (" (Владелец)" if db.is_admin(u["user_id"]) else "")
                for u in users
            ],
        ]
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="➕ Добавить ID", callback_data="adm:add_user"),
                    InlineKeyboardButton(text="➖ Удалить ID", callback_data="adm:del_user"),
                ],
                [InlineKeyboardButton(text="🔙 Назад в админ-панель", callback_data="adm:menu")],
            ]
        )
        if callback.message:
            await callback.message.edit_text("\n".join(lines), reply_markup=kb)

    @router.callback_query(F.data == "adm:add_user")
    async def cb_add_user_prompt(callback: CallbackQuery, state: FSMContext) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await state.set_state(AdminStates.waiting_add_user)
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                "➕ Отправьте числовой Telegram ID пользователя, которому нужно разрешить доступ:",
                reply_markup=_cancel_kb(),
            )

    @router.callback_query(F.data == "adm:del_user")
    async def cb_del_user_prompt(callback: CallbackQuery, state: FSMContext) -> None:
        if not await _ensure_admin_cb(callback):
            return
        await state.set_state(AdminStates.waiting_del_user)
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                "➖ Отправьте числовой Telegram ID пользователя, которого нужно удалить из списка:",
                reply_markup=_cancel_kb(),
            )

    # ------------------------------------------------------------------
    # Admin FSM Text Inputs
    # ------------------------------------------------------------------

    @router.message(AdminStates.waiting_caption_template, F.text)
    async def fsm_save_caption_template(message: Message, state: FSMContext) -> None:
        if not await _ensure_admin_msg(message):
            return
        new_tpl = (message.text or "").strip()
        if not new_tpl:
            await message.answer("Шаблон не может быть пустым. Отправьте текст шаблона:", reply_markup=_cancel_kb())
            return

        await db.set_caption_template(new_tpl)
        await db.set_include_caption(True)
        await state.clear()

        text, kb = await _render_admin_panel()
        await message.answer(
            f"✅ Новый шаблон подписи сохранён!\n\n{text}",
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    @router.message(AdminStates.waiting_channel)
    async def fsm_save_channel(message: Message, state: FSMContext) -> None:
        if not await _ensure_admin_msg(message):
            return

        # Support forwarded message from channel while in waiting_channel state
        origin = message.forward_origin
        chat = getattr(origin, "chat", None) if origin else None
        if chat and chat.type == ChatType.CHANNEL:
            channel_ref = f"@{chat.username}" if chat.username else str(chat.id)
        else:
            channel_ref = _normalize_channel_input(message.text or "")

        if not channel_ref:
            await message.answer(
                "Отправьте @username канала, ID (-100...) или перешлите пост из канала:",
                reply_markup=_cancel_kb(),
            )
            return

        try:
            info = await publisher.verify_channel_access(channel_ref)
        except PublishError as exc:
            await message.answer(f"❌ {exc.user_message}", reply_markup=_cancel_kb())
            return

        await db.set_channel_id(channel_ref, channel_username=info.username)
        await state.clear()
        text, kb = await _render_admin_panel()
        await message.answer(
            f"✅ Канал установлен: {info.title} ({channel_ref})\n\n{text}",
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    @router.message(AdminStates.waiting_add_user, F.text)
    async def fsm_add_user(message: Message, state: FSMContext) -> None:
        if not await _ensure_admin_msg(message):
            return
        raw = (message.text or "").strip()
        if not raw.isdigit():
            await message.answer("Введите корректный числовой ID (только цифры):", reply_markup=_cancel_kb())
            return
        uid = int(raw)
        await db.add_allowed_user(uid, added_by=message.from_user.id, note="added via admin panel")
        await state.clear()
        text, kb = await _render_admin_panel()
        await message.answer(f"✅ Пользователь {uid} добавлен!\n\n{text}", reply_markup=kb)

    @router.message(AdminStates.waiting_del_user, F.text)
    async def fsm_del_user(message: Message, state: FSMContext) -> None:
        if not await _ensure_admin_msg(message):
            return
        raw = (message.text or "").strip()
        if not raw.isdigit():
            await message.answer("Введите корректный числовой ID (только цифры):", reply_markup=_cancel_kb())
            return
        uid = int(raw)
        if db.is_admin(uid):
            await message.answer("Нельзя удалить главного администратора (ADMIN_ID).", reply_markup=_cancel_kb())
            return
        removed = await db.remove_allowed_user(uid)
        await state.clear()
        status_line = f"✅ Пользователь {uid} удалён." if removed else f"Пользователь {uid} не был в списке."
        text, kb = await _render_admin_panel()
        await message.answer(f"{status_line}\n\n{text}", reply_markup=kb)

    # ------------------------------------------------------------------
    # Direct CLI Admin Commands (kept for convenience alongside /admin UI)
    # ------------------------------------------------------------------

    @router.message(Command("setchannel"))
    async def cmd_setchannel(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin_msg(message):
            return

        arg = _normalize_channel_input(command.args or "")
        if not arg:
            current = await db.get_channel_id() or "не задан"
            await message.answer(
                f"Текущий канал: {current}\n"
                "Отправьте `/setchannel @username_канала` или откройте `/admin`."
            )
            return

        try:
            info = await publisher.verify_channel_access(arg)
        except PublishError as exc:
            await message.answer(f"❌ {exc.user_message}")
            return

        await db.set_channel_id(arg, channel_username=info.username)
        logger.info("Admin %s updated channel_id to %s (%s)", message.from_user.id, arg, info.title)
        await message.answer(f"✅ Канал назначения установлен: {info.title} ({arg})")

    @router.message(Command("adduser"))
    async def cmd_adduser(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin_msg(message):
            return
        arg = (command.args or "").strip()
        if not arg or not arg.isdigit():
            await message.answer("Использование: /adduser 123456789")
            return
        target_id = int(arg)
        await db.add_allowed_user(target_id, added_by=message.from_user.id, note="added via /adduser")
        await message.answer(f"✅ Пользователь {target_id} добавлен в список разрешённых.")

    @router.message(Command("deluser"))
    async def cmd_deluser(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin_msg(message):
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
            await message.answer(f"✅ Пользователь {target_id} удалён из списка разрешённых.")
        else:
            await message.answer(f"Пользователь {target_id} не найден в списке.")

    @router.message(Command("users"))
    async def cmd_users(message: Message) -> None:
        if not await _ensure_admin_msg(message):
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
        if not await _ensure_admin_msg(message):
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
        state_str = "включён" if enabled else "выключен"
        await message.answer(f"✅ Режим «только владелец» {state_str}.")

    @router.message(Command("caption"))
    async def cmd_caption(message: Message, command: CommandObject) -> None:
        if not await _ensure_admin_msg(message):
            return
        arg = (command.args or "").strip()
        if not arg:
            text, kb = await _render_admin_panel()
            await message.answer(text, reply_markup=kb, disable_web_page_preview=True)
            return
        if arg.lower() in ("on", "1"):
            await db.set_include_caption(True)
            await message.answer("✅ Подпись к видео включена.")
        elif arg.lower() in ("off", "0"):
            await db.set_include_caption(False)
            await message.answer("✅ Подпись к видео выключена (публикация без текста).")
        else:
            await db.set_caption_template(arg)
            await db.set_include_caption(True)
            await message.answer(f"✅ Шаблон подписи обновлён:\n{arg}")

    # ------------------------------------------------------------------
    # Forwarded Channel Post Shortcut for Admin
    # ------------------------------------------------------------------

    @router.message(F.forward_origin)
    async def handle_forwarded_channel_post(message: Message) -> None:
        if not message.from_user or not db.is_admin(message.from_user.id):
            if not await _ensure_authorized(message):
                return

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
                info = await publisher.verify_channel_access(channel_ref)
            except PublishError as exc:
                await message.answer(
                    f"Обнаружен канал «{chat.title}» ({channel_ref}), но:\n❌ {exc.user_message}"
                )
                return

            await db.set_channel_id(channel_ref, channel_username=info.username)
            logger.info("Admin bound channel via forwarded message: %s (%s)", channel_ref, info.title)
            await message.answer(f"✅ Канал назначения установлен: {info.title} ({channel_ref})")
            return

        await message.answer("Отправьте ссылку на TikTok-видео для публикации.")

    # ------------------------------------------------------------------
    # Main Message Handler (TikTok URLs)
    # ------------------------------------------------------------------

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
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="📢 Привязать канал", callback_data="adm:set_channel")]
                    ]
                )
                await message.answer(
                    "⚠️ Сначала привяжите Telegram-канал для публикаций:\n"
                    "1. Добавьте бота администратором в канал с правом публикации.\n"
                    "2. Нажмите кнопку ниже или перешлите сюда любое сообщение из канала.",
                    reply_markup=kb,
                )
            else:
                await message.answer("⚠️ Канал для публикаций ещё не настроен администратором.")
            return

        for url in urls:
            if await queue.is_in_progress(url):
                await message.answer(f"⏳ Эта ссылка уже обрабатывается прямо сейчас:\n{url}")
                continue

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
