
import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlparse

from dotenv import load_dotenv
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.enums import ChatType
from aiogram.client.default import DefaultBotProperties


# ==================================================
# НАСТРОЙКИ
# ==================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("moderator-bot")

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(),
)
dp = Dispatcher()


# ==================================================
# БАЗА ДАННЫХ
# ==================================================

def connect_db():
    return sqlite3.connect(DB_PATH)


def init_db():
    with closing(connect_db()) as con:
        cur = con.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                chat_title TEXT,
                owner_id INTEGER
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT,
                interval_minutes INTEGER,
                next_run REAL,
                enabled INTEGER DEFAULT 1
            )
        """)

        cur.execute("PRAGMA table_info(settings)")
        settings_columns = [row[1] for row in cur.fetchall()]

        if "owner_id" not in settings_columns:
            cur.execute(
                "ALTER TABLE settings ADD COLUMN owner_id INTEGER"
            )

        cur.execute("PRAGMA table_info(schedules)")
        schedule_columns = [row[1] for row in cur.fetchall()]

        new_columns = {
            "photo_file_id": "TEXT",
            "button_text": "TEXT",
            "button_url": "TEXT",
        }

        for column, column_type in new_columns.items():
            if column not in schedule_columns:
                cur.execute(
                    f"ALTER TABLE schedules ADD COLUMN "
                    f"{column} {column_type}"
                )

        cur.execute("SELECT id FROM settings WHERE id=1")
        if not cur.fetchone():
            cur.execute("""
                INSERT INTO settings
                (id, chat_id, chat_title, owner_id)
                VALUES (1, NULL, NULL, NULL)
            """)

        con.commit()


def get_settings():
    with closing(connect_db()) as con:
        cur = con.cursor()
        cur.execute("""
            SELECT chat_id, chat_title, owner_id
            FROM settings
            WHERE id=1
        """)
        return cur.fetchone()


def save_group(chat_id, title, owner_id):
    with closing(connect_db()) as con:
        con.execute("""
            UPDATE settings
            SET chat_id=?, chat_title=?, owner_id=?
            WHERE id=1
        """, (chat_id, title, owner_id))
        con.commit()


def is_owner(user_id):
    settings = get_settings()
    return bool(settings and settings[2] == user_id)


def add_schedule(text, interval, photo, button_text, button_url):
    next_run = time.time() + interval * 60

    with closing(connect_db()) as con:
        cur = con.cursor()
        cur.execute("""
            INSERT INTO schedules (
                text,
                interval_minutes,
                next_run,
                enabled,
                photo_file_id,
                button_text,
                button_url
            )
            VALUES (?, ?, ?, 1, ?, ?, ?)
        """, (
            text,
            interval,
            next_run,
            photo,
            button_text,
            button_url,
        ))
        con.commit()
        return cur.lastrowid


def get_schedules():
    with closing(connect_db()) as con:
        cur = con.cursor()
        cur.execute("""
            SELECT
                id,
                text,
                interval_minutes,
                next_run,
                enabled,
                photo_file_id,
                button_text,
                button_url
            FROM schedules
            ORDER BY id
        """)
        return cur.fetchall()


def get_schedule(schedule_id):
    with closing(connect_db()) as con:
        cur = con.cursor()
        cur.execute("""
            SELECT
                id,
                text,
                interval_minutes,
                next_run,
                enabled,
                photo_file_id,
                button_text,
                button_url
            FROM schedules
            WHERE id=?
        """, (schedule_id,))
        return cur.fetchone()


def update_field(schedule_id, field, value):
    allowed = {
        "text",
        "interval_minutes",
        "photo_file_id",
        "button_text",
        "button_url",
    }

    if field not in allowed:
        return

    with closing(connect_db()) as con:
        if field == "interval_minutes":
            con.execute("""
                UPDATE schedules
                SET interval_minutes=?, next_run=?
                WHERE id=?
            """, (
                int(value),
                time.time() + int(value) * 60,
                schedule_id,
            ))
        else:
            con.execute(
                f"UPDATE schedules SET {field}=? WHERE id=?",
                (value, schedule_id),
            )

        con.commit()


def set_enabled(schedule_id, enabled):
    with closing(connect_db()) as con:
        con.execute("""
            UPDATE schedules
            SET enabled=?, next_run=?
            WHERE id=?
        """, (
            1 if enabled else 0,
            time.time() + 60,
            schedule_id,
        ))
        con.commit()


def delete_schedule(schedule_id):
    with closing(connect_db()) as con:
        con.execute(
            "DELETE FROM schedules WHERE id=?",
            (schedule_id,),
        )
        con.commit()


def get_due_schedules():
    with closing(connect_db()) as con:
        cur = con.cursor()
        cur.execute("""
            SELECT
                id,
                text,
                interval_minutes,
                photo_file_id,
                button_text,
                button_url
            FROM schedules
            WHERE enabled=1 AND next_run<=?
            ORDER BY next_run
        """, (time.time(),))
        return cur.fetchall()


def set_next_run(schedule_id, seconds):
    with closing(connect_db()) as con:
        con.execute("""
            UPDATE schedules
            SET next_run=?
            WHERE id=?
        """, (
            time.time() + seconds,
            schedule_id,
        ))
        con.commit()


# ==================================================
# КЛАВИАТУРЫ
# ==================================================

def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="➕ Добавить публикацию"),
                KeyboardButton(text="📋 Мои публикации"),
            ],
            [
                KeyboardButton(text="🔄 Обновить"),
            ],
        ],
        resize_keyboard=True,
    )


def main_inline_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Добавить публикацию",
                    callback_data="main:add",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 Мои публикации",
                    callback_data="main:list",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Обновить",
                    callback_data="main:refresh",
                )
            ],
        ]
    )


def schedule_keyboard(schedule_id, enabled):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Редактировать",
                    callback_data=f"editmenu:{schedule_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏸ Приостановить" if enabled
                    else "▶️ Возобновить",
                    callback_data=f"toggle:{schedule_id}",
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=f"delete:{schedule_id}",
                ),
            ],
        ]
    )


def edit_keyboard(schedule_id):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🖼 Фото",
                    callback_data=f"edit:{schedule_id}:photo",
                ),
                InlineKeyboardButton(
                    text="📝 Текст",
                    callback_data=f"edit:{schedule_id}:text",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔘 Название кнопки",
                    callback_data=f"edit:{schedule_id}:button_text",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔗 Ссылка",
                    callback_data=f"edit:{schedule_id}:button_url",
                ),
                InlineKeyboardButton(
                    text="⏱ Интервал",
                    callback_data=f"edit:{schedule_id}:interval_minutes",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=f"back:{schedule_id}",
                )
            ],
        ]
    )


# ==================================================
# СОСТОЯНИЯ
# ==================================================

class AddForm(StatesGroup):
    photo = State()
    text = State()
    button_text = State()
    button_url = State()
    interval = State()


class EditForm(StatesGroup):
    value = State()


# ==================================================
# ТЕКСТЫ И ПРОВЕРКИ
# ==================================================

WELCOME = (
    "Привет! Это бот повторяющихся публикаций.\n\n"
    "Можно добавлять фото, текст и кнопку со ссылкой.\n\n"
    "Выбери нужное действие:"
)


def valid_url(value):
    try:
        parsed = urlparse(value)
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
        )
    except Exception:
        return False


async def check_owner_message(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer(
            "У тебя пока нет доступа к управлению.\n\n"
            "Сначала привяжи группу командой /bind "
            "от имени администратора группы."
        )
        return False

    return True


async def check_owner_callback(callback: CallbackQuery):
    if not is_owner(callback.from_user.id):
        await callback.answer(
            "У тебя нет доступа.",
            show_alert=True,
        )
        return False

    return True


# ==================================================
# ГЛАВНОЕ МЕНЮ
# ==================================================

async def show_start(message: Message):
    # Обычная клавиатура снизу.
    await message.answer(
        "Кнопки управления также доступны внизу экрана 👇",
        reply_markup=main_keyboard(),
    )

    # Приветствие с INLINE-кнопками прямо под текстом.
    await message.answer(
        WELCOME,
        reply_markup=main_inline_keyboard(),
    )


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await show_start(message)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "Команды бота:\n\n"
        "/start — открыть меню\n"
        "/bind — привязать группу\n"
        "/add — добавить публикацию\n"
        "/list — мои публикации\n"
        "/cancel — отменить действие",
        reply_markup=main_keyboard(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Действие отменено.",
        reply_markup=main_keyboard(),
    )


# ==================================================
# ПРИВЯЗКА ГРУППЫ
# ==================================================

@dp.message(Command("bind"))
async def cmd_bind(message: Message):
    if message.chat.type not in (
        ChatType.GROUP,
        ChatType.SUPERGROUP,
    ):
        await message.answer(
            "Команду /bind нужно отправить непосредственно в группе."
        )
        return

    try:
        member = await bot.get_chat_member(
            message.chat.id,
            message.from_user.id,
        )
    except Exception:
        await message.answer(
            "Не удалось проверить права администратора."
        )
        return

    if member.status not in ("administrator", "creator"):
        await message.answer(
            "Привязать группу может только администратор."
        )
        return

    save_group(
        message.chat.id,
        message.chat.title or "Telegram группа",
        message.from_user.id,
    )

    await message.answer(
        "✅ Группа успешно привязана!\n\n"
        "Теперь открой личный чат с ботом и нажми /start."
    )


# ==================================================
# ДОБАВЛЕНИЕ ПУБЛИКАЦИИ
# ==================================================

async def start_add(message: Message, state: FSMContext):
    if not await check_owner_message(message):
        return

    await state.clear()
    await state.set_state(AddForm.photo)

    await message.answer(
        "Отправь фото для публикации.\n\n"
        "Если фото не нужно, напиши «Пропустить»."
    )


@dp.message(Command("add"))
async def cmd_add(message: Message, state: FSMContext):
    await start_add(message, state)


@dp.message(F.text == "➕ Добавить публикацию")
async def reply_add(message: Message, state: FSMContext):
    await start_add(message, state)


@dp.callback_query(F.data == "main:add")
async def inline_add(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not await check_owner_callback(callback):
        return

    await state.clear()
    await state.set_state(AddForm.photo)

    await callback.message.answer(
        "Отправь фото для публикации.\n\n"
        "Если фото не нужно, напиши «Пропустить»."
    )


@dp.message(AddForm.photo)
async def add_photo(message: Message, state: FSMContext):
    if message.photo:
        photo = message.photo[-1].file_id
    elif message.text and message.text.lower() in (
        "пропустить",
        "/skip",
    ):
        photo = None
    else:
        await message.answer(
            "Отправь фотографию или напиши «Пропустить»."
        )
        return

    await state.update_data(photo=photo)
    await state.set_state(AddForm.text)

    await message.answer("Теперь отправь текст публикации.")


@dp.message(AddForm.text)
async def add_text(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Отправь текст обычным сообщением.")
        return

    if len(message.text) > 1024:
        await message.answer(
            "Текст слишком длинный. Максимум 1024 символа."
        )
        return

    await state.update_data(text=message.text)
    await state.set_state(AddForm.button_text)

    await message.answer(
        "Напиши название inline-кнопки.\n"
        "Например: Открыть канал"
    )


@dp.message(AddForm.button_text)
async def add_button_text(message: Message, state: FSMContext):
    if not message.text or len(message.text) > 64:
        await message.answer(
            "Название кнопки должно содержать до 64 символов."
        )
        return

    await state.update_data(button_text=message.text)
    await state.set_state(AddForm.button_url)

    await message.answer(
        "Теперь отправь ссылку, которая будет открываться "
        "при нажатии на кнопку.\n\n"
        "Ссылка должна начинаться с https:// или http://"
    )


@dp.message(AddForm.button_url)
async def add_button_url(message: Message, state: FSMContext):
    url = (message.text or "").strip()

    if not valid_url(url):
        await message.answer(
            "Это не похоже на корректную ссылку. "
            "Отправь ссылку с https:// или http://"
        )
        return

    await state.update_data(button_url=url)
    await state.set_state(AddForm.interval)

    await message.answer(
        "Через сколько минут повторять публикацию?\n\n"
        "Например: 30"
    )


@dp.message(AddForm.interval)
async def add_interval(message: Message, state: FSMContext):
    try:
        interval = int((message.text or "").strip())
        if interval < 1 or interval > 525600:
            raise ValueError
    except ValueError:
        await message.answer(
            "Введи целое число от 1 до 525600 минут."
        )
        return

    data = await state.get_data()

    schedule_id = add_schedule(
        text=data["text"],
        interval=interval,
        photo=data.get("photo"),
        button_text=data["button_text"],
        button_url=data["button_url"],
    )

    await state.clear()

    await message.answer(
        f"✅ Публикация №{schedule_id} добавлена!\n\n"
        f"Интервал: {interval} минут.\n"
        "Первая отправка произойдёт после указанного интервала.",
        reply_markup=main_keyboard(),
    )


# ==================================================
# МОИ ПУБЛИКАЦИИ
# ==================================================

async def show_schedules(message: Message):
    schedules = get_schedules()

    if not schedules:
        await message.answer("Пока нет ни одной публикации.")
        return

    await message.answer(
        f"📋 Всего публикаций: {len(schedules)}"
    )

    for item in schedules:
        (
            sid,
            text,
            interval,
            next_run,
            enabled,
            photo,
            button_text,
            button_url,
        ) = item

        status = "🟢 Активна" if enabled else "⏸ Приостановлена"
        preview = text[:500] if text else "(без текста)"

        info = (
            f"Публикация №{sid}\n"
            f"{status}\n"
            f"Интервал: {interval} мин.\n"
            f"Фото: {'есть' if photo else 'нет'}\n"
            f"Текст: {preview}\n"
            f"Кнопка: {button_text or 'нет'}\n"
            f"Ссылка: {button_url or 'нет'}"
        )

        await message.answer(
            info,
            reply_markup=schedule_keyboard(sid, enabled),
        )


@dp.message(Command("list"))
async def cmd_list(message: Message):
    if not await check_owner_message(message):
        return

    await show_schedules(message)


@dp.message(F.text == "📋 Мои публикации")
async def reply_list(message: Message):
    if not await check_owner_message(message):
        return

    await show_schedules(message)


@dp.callback_query(F.data == "main:list")
async def inline_list(callback: CallbackQuery):
    await callback.answer()

    if not await check_owner_callback(callback):
        return

    await show_schedules(callback.message)


@dp.message(F.text == "🔄 Обновить")
async def reply_refresh(message: Message):
    await show_start(message)


@dp.callback_query(F.data == "main:refresh")
async def inline_refresh(callback: CallbackQuery):
    await callback.answer("Меню обновлено.")

    if not await check_owner_callback(callback):
        return

    await show_start(callback.message)


# ==================================================
# ПАУЗА И ВОЗОБНОВЛЕНИЕ
# ==================================================

@dp.callback_query(F.data.startswith("toggle:"))
async def callback_toggle(callback: CallbackQuery):
    if not await check_owner_callback(callback):
        return

    schedule_id = int(callback.data.split(":")[1])
    item = get_schedule(schedule_id)

    if not item:
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    new_enabled = 0 if item[4] else 1
    set_enabled(schedule_id, new_enabled)

    await callback.answer(
        "Публикация приостановлена."
        if not new_enabled
        else "Публикация возобновлена."
    )

    await callback.message.answer(
        f"Публикация №{schedule_id}: "
        f"{'приостановлена' if not new_enabled else 'возобновлена'}.",
        reply_markup=schedule_keyboard(
            schedule_id,
            new_enabled,
        ),
    )


# ==================================================
# УДАЛЕНИЕ
# ==================================================

@dp.callback_query(F.data.startswith("delete:"))
async def callback_delete(callback: CallbackQuery):
    if not await check_owner_callback(callback):
        return

    schedule_id = int(callback.data.split(":")[1])

    if not get_schedule(schedule_id):
        await callback.answer(
            "Публикация уже удалена.",
            show_alert=True,
        )
        return

    delete_schedule(schedule_id)

    await callback.answer("Публикация удалена.")

    await callback.message.edit_text(
        f"🗑 Публикация №{schedule_id} удалена."
    )


# ==================================================
# РЕДАКТИРОВАНИЕ
# ==================================================

@dp.callback_query(F.data.startswith("editmenu:"))
async def callback_edit_menu(callback: CallbackQuery):
    if not await check_owner_callback(callback):
        return

    schedule_id = int(callback.data.split(":")[1])
    item = get_schedule(schedule_id)

    await callback.answer()

    if not item:
        await callback.message.answer("Публикация не найдена.")
        return

    await callback.message.answer(
        f"Редактирование публикации №{schedule_id}.\n"
        "Выбери, что изменить:",
        reply_markup=edit_keyboard(schedule_id),
    )


@dp.callback_query(F.data.startswith("back:"))
async def callback_back(callback: CallbackQuery):
    if not await check_owner_callback(callback):
        return

    schedule_id = int(callback.data.split(":")[1])
    item = get_schedule(schedule_id)

    await callback.answer()

    if not item:
        await callback.message.answer("Публикация не найдена.")
        return

    await callback.message.answer(
        f"Публикация №{schedule_id}",
        reply_markup=schedule_keyboard(schedule_id, item[4]),
    )


@dp.callback_query(F.data.startswith("edit:"))
async def callback_edit_field(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not await check_owner_callback(callback):
        return

    _, sid, field = callback.data.split(":")
    schedule_id = int(sid)

    labels = {
        "photo": (
            "Отправь новое фото.\n"
            "Чтобы удалить фото, напиши /skip."
        ),
        "text": "Отправь новый текст публикации (до 1024 символов).",
        "button_text": "Отправь новое название кнопки.",
        "button_url": "Отправь новую ссылку http:// или https://.",
        "interval_minutes": "Отправь новый интервал в минутах.",
    }

    if field not in labels:
        await callback.answer(
            "Неизвестное поле.",
            show_alert=True,
        )
        return

    if not get_schedule(schedule_id):
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    await state.clear()
    await state.set_state(EditForm.value)
    await state.update_data(
        schedule_id=schedule_id,
        field=field,
    )

    await callback.answer()
    await callback.message.answer(labels[field])


@dp.message(EditForm.value)
async def edit_value(message: Message, state: FSMContext):
    data = await state.get_data()

    schedule_id = data["schedule_id"]
    field = data["field"]

    if not get_schedule(schedule_id):
        await state.clear()
        await message.answer("Публикация не найдена.")
        return

    if field == "photo":
        if message.photo:
            value = message.photo[-1].file_id
        elif message.text and message.text.lower() in (
            "/skip",
            "удалить",
        ):
            value = None
        else:
            await message.answer(
                "Отправь фото или напиши /skip."
            )
            return

        update_field(
            schedule_id,
            "photo_file_id",
            value,
        )

    elif field == "text":
        if not message.text:
            await message.answer("Отправь текст.")
            return

        if len(message.text) > 1024:
            await message.answer(
                "Максимум 1024 символа."
            )
            return

        update_field(
            schedule_id,
            "text",
            message.text,
        )

    elif field == "button_text":
        if not message.text or len(message.text) > 64:
            await message.answer(
                "Название кнопки должно содержать до 64 символов."
            )
            return

        update_field(
            schedule_id,
            "button_text",
            message.text,
        )

    elif field == "button_url":
        value = (message.text or "").strip()

        if not valid_url(value):
            await message.answer(
                "Ссылка должна начинаться с http:// или https://"
            )
            return

        update_field(
            schedule_id,
            "button_url",
            value,
        )

    elif field == "interval_minutes":
        try:
            value = int((message.text or "").strip())
            if value < 1 or value > 525600:
                raise ValueError
        except ValueError:
            await message.answer(
                "Введи число от 1 до 525600."
            )
            return

        update_field(
            schedule_id,
            "interval_minutes",
            value,
        )

    await state.clear()

    await message.answer(
        f"✅ Публикация №{schedule_id} обновлена.",
        reply_markup=main_keyboard(),
    )


# ==================================================
# ОТПРАВКА ПОВТОРЯЮЩИХСЯ ПУБЛИКАЦИЙ
# ==================================================

async def send_publication(
    chat_id,
    text,
    photo_file_id,
    button_text,
    button_url,
):
    keyboard = None

    if button_text and button_url:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=button_text,
                        url=button_url,
                    )
                ]
            ]
        )

    if photo_file_id:
        await bot.send_photo(
            chat_id=chat_id,
            photo=photo_file_id,
            caption=text,
            reply_markup=keyboard,
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
        )


async def scheduler():
    while True:
        try:
            settings = get_settings()
            chat_id = settings[0] if settings else None

            if chat_id:
                due_items = get_due_schedules()

                for item in due_items:
                    (
                        schedule_id,
                        text,
                        interval,
                        photo,
                        button_text,
                        button_url,
                    ) = item

                    try:
                        await send_publication(
                            chat_id=chat_id,
                            text=text,
                            photo_file_id=photo,
                            button_text=button_text,
                            button_url=button_url,
                        )

                        set_next_run(
                            schedule_id,
                            interval * 60,
                        )

                        log.info(
                            "Публикация %s отправлена",
                            schedule_id,
                        )

                    except Exception:
                        log.exception(
                            "Ошибка отправки публикации %s",
                            schedule_id,
                        )

                        set_next_run(
                            schedule_id,
                            60,
                        )

        except Exception:
            log.exception("Ошибка планировщика")

        await asyncio.sleep(5)


# ==================================================
# HTTP-СЕРВЕР RENDER
# ==================================================

async def health(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        PORT,
    )

    await site.start()

    log.info("HTTP-сервер запущен на порту %s", PORT)

    return runner


# ==================================================
# ЗАПУСК
# ==================================================

async def main():
    init_db()

    runner = await start_web_server()
    scheduler_task = asyncio.create_task(scheduler())

    try:
        log.info("Бот запущен.")
        await dp.start_polling(bot)

    finally:
        scheduler_task.cancel()

        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass

        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
