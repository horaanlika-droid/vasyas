import logging
from aiogram import Bot, Dispatcher, types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from aiogram.filters import Command
import os

# --- НАСТРОЙКИ ---
TOKEN = '8010283330:AAH5Wt9Pxk1UT_8yUoB55AG_IlqnbhYkO9g'  # Ваш временный токен
# ID картинки по умолчанию (если не хотите каждый раз вставлять, оставьте пустым)
# Но лучше вставьте сюда реальный FileID после первого запуска через /getid
DEFAULT_IMAGE_ID = None  # Например: 'AgACAgIAAxkBAAIB...'

# --- ИНИЦИАЛИЗАЦИЯ ---
bot = Bot(token=TOKEN)
dp = Dispatcher()

# --- КНОПКИ (инлайн) ---
# Создаем клавиатуру с двумя кнопками
def get_game_keyboard():
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🍷 Взять сыру!", callback_data="take_cheese"),
            InlineKeyboardButton(text="🚫 Отказаться", callback_data="refuse_cheese")
        ]
    ])
    return keyboard

# --- ОБРАБОТЧИК КОМАНДЫ /start И /game ---
@dp.message(Command("start"))
@dp.message(Command("game"))
async def start_game(message: types.Message):
    # Текст катсцены
    text = (
        "🏠 *Ты заходишь в свою комнату...*\n\n"
        "А там голый *Вася Шакулин* лежит на кровати и протягивает тебе кусок сыра.\n"
        "Он смотрит на тебя маслеными глазами и шепчет: *«Ну что, рискнешь?»*\n\n"
        "👇 *Твой выбор:*"
    )
    
    # Пытаемся отправить картинку
    try:
        if DEFAULT_IMAGE_ID:
            # Отправка по FileID (самый быстрый способ)
            await message.answer_photo(
                photo=DEFAULT_IMAGE_ID, 
                caption=text, 
                parse_mode="Markdown",
                reply_markup=get_game_keyboard()
            )
        else:
            # Если ID нет, пробуем отправить локальную картинку (если она есть в папке)
            # Для этого создайте файл 'cat.jpg' рядом со скриптом.
            if os.path.exists('cat.jpg'):
                photo = FSInputFile('cat.jpg')
                await message.answer_photo(
                    photo=photo, 
                    caption=text, 
                    parse_mode="Markdown",
                    reply_markup=get_game_keyboard()
                )
            else:
                # Если ничего нет, шлем просто текст с картинкой-заглушкой (эмодзи)
                await message.answer(
                    text + "\n\n(Картинка не загружена, используй /getid)",
                    parse_mode="Markdown",
                    reply_markup=get_game_keyboard()
                )
    except Exception as e:
        # Если ошибка (например, кривой ID), отправляем текст
        await message.answer(
            text + "\n\n(Ошибка картинки, но игра идет)",
            parse_mode="Markdown",
            reply_markup=get_game_keyboard()
        )
        print(f"Ошибка отправки картинки: {e}")

# --- ОБРАБОТЧИК НАЖАТИЙ НА КНОПКИ (Callback) ---
@dp.callback_query()
async def handle_buttons(callback: types.CallbackQuery):
    # Ответим на нажатие, чтобы убрать "часики" (загрузку) на кнопке
    await callback.answer()
    
    # Логика выигрыша/проигрыша
    if callback.data == "take_cheese":
        result_text = "😱 *Ты выиграл!*\n\nВася радостно закричал и... изнасиловал тебя. Но ты же этого хотел?"
    elif callback.data == "refuse_cheese":
        result_text = "😭 *Ты проиграл!*\n\nВася обиделся, что ты не взял сыр, и все равно изнасиловал тебя. Поздравляю!"
    else:
        return

    # Редактируем сообщение (убираем кнопки, меняем текст)
    # Оставляем картинку, но меняем подпись
    await callback.message.edit_caption(
        caption=result_text,
        parse_mode="Markdown"
    )
    # Можно также убрать клавиатуру:
    # await callback.message.edit_reply_markup(reply_markup=None)

# --- УТИЛИТА: ПОЛУЧИТЬ FILEID КАРТИНКИ ---
@dp.message(Command("getid"))
async def get_file_id(message: types.Message):
    text = (
        "📸 *Как получить FileID для картинки:*\n\n"
        "1. Отправь мне *любое фото* в этот чат (просто перешли или загрузи).\n"
        "2. Когда я получу фото, я напишу тебе его `file_id`.\n"
        "3. Скопируй этот длинный текст и вставь в переменную `DEFAULT_IMAGE_ID` в коде бота.\n\n"
        "⬇️ *Отправь фото прямо сейчас, и я покажу его ID!*"
    )
    await message.answer(text, parse_mode="Markdown")

# Обработчик получения фото (для команды /getid)
@dp.message(lambda message: message.photo and message.text) # чтобы не путать с другими
@dp.message(lambda message: message.photo)
async def handle_photo_for_id(message: types.Message):
    # Берем самое большое фото (последний элемент в массиве photo)
    photo = message.photo[-1]
    file_id = photo.file_id
    
    # Отправляем ID обратно пользователю
    await message.answer(
        f"✅ *FileID вашей картинки:*\n\n`{file_id}`\n\n"
        "Скопируй этот текст и вставь в код вместо `DEFAULT_IMAGE_ID`.",
        parse_mode="Markdown"
    )

# --- ЗАПУСК БОТА ---
async def main():
    print("Бот запущен и ждет команды /start")
    await dp.start_polling(bot)

if __name__ == '__main__':
    import asyncio
    asyncio.run(main())