import asyncio
import logging
import os
import sqlite3
import time
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter


# ---------------- НАСТРОЙКИ ----------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в Environment Variables.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("bot-moderator")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


# ---------------- БАЗА ДАННЫХ ----------------

def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1),
                chat_id INTEGER,
                chat_title TEXT
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                interval_minutes INTEGER NOT NULL,
                next_run REAL NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1
            )
        """)

        # Добавляем новые поля, не удаляя старые публикации.
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(schedules)").fetchall()
        }

        if "photo_file_id" not in columns:
            db.execute("ALTER TABLE schedules ADD COLUMN photo_file_id TEXT")

        if "button_text" not in columns:
            db.execute("ALTER TABLE schedules ADD COLUMN button_text TEXT")

        if "button_url" not in columns:
            db.execute("ALTER TABLE schedules ADD COLUMN button_url TEXT")

        db.execute("""
            INSERT OR IGNORE INTO settings (id, chat_id, chat_title)
            VALUES (1, NULL, NULL)
        """)
        db.commit()


def get_group():
    with connect() as db:
        row = db.execute(
            "SELECT chat_id, chat_title FROM settings WHERE id=1"
        ).fetchone()
        return dict(row) if row else {"chat_id": None, "chat_title": None}


def bind_group(chat_id, title):
    with connect() as db:
        db.execute(
            "UPDATE settings SET chat_id=?, chat_title=? WHERE id=1",
            (chat_id, title)
        )
        db.commit()


def add_schedule(text, minutes, photo, button_text, button_url):
    with connect() as db:
        cur = db.execute("""
            INSERT INTO schedules
            (text, interval_minutes, next_run, enabled,
             photo_file_id, button_text, button_url)
            VALUES (?, ?, ?, 1, ?, ?, ?)
        """, (
            text, minutes, time.time() + minutes * 60,
            photo, button_text, button_url
        ))
        db.commit()
        return cur.lastrowid


def get_schedule(sid):
    with connect() as db:
        row = db.execute(
            "SELECT * FROM schedules WHERE id=?", (sid,)
        ).fetchone()
        return dict(row) if row else None


def get_all_schedules():
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM schedules ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]


def update_field(sid, field, value):
    allowed = {
        "text", "photo_file_id", "button_text",
        "button_url", "interval_minutes"
    }
    if field not in allowed:
        raise ValueError("Недопустимое поле")

    with connect() as db:
        if field == "interval_minutes":
            db.execute("""
                UPDATE schedules
                SET interval_minutes=?, next_run=?
                WHERE id=?
            """, (value, time.time() + int(value) * 60, sid))
        else:
            db.execute(
                f"UPDATE schedules SET {field}=? WHERE id=?",
                (value, sid)
            )
        db.commit()


def set_enabled(sid, enabled):
    with connect() as db:
        if enabled:
            db.execute("""
                UPDATE schedules
                SET enabled=1, next_run=?
                WHERE id=?
            """, (time.time() + 60, sid))
        else:
            db.execute(
                "UPDATE schedules SET enabled=0 WHERE id=?", (sid,)
            )
        db.commit()


def remove_schedule(sid):
    with connect() as db:
        db.execute("DELETE FROM schedules WHERE id=?", (sid,))
        db.commit()


def get_due(now):
    with connect() as db:
        rows = db.execute("""
            SELECT * FROM schedules
            WHERE enabled=1 AND next_run<=?
            ORDER BY next_run
        """, (now,)).fetchall()
        return [dict(row) for row in rows]


def set_next_run(sid, timestamp):
    with connect() as db:
        db.execute(
            "UPDATE schedules SET next_run=? WHERE id=?",
            (timestamp, sid)
        )
        db.commit()


# ---------------- СОСТОЯНИЯ ----------------

class AddStates(StatesGroup):
    photo = State()
    text = State()
    button_text = State()
    button_url = State()
    interval = State()


class EditStates(StatesGroup):
    photo = State()
    text = State()
    button_text = State()
    button_url = State()
    interval = State()


# ---------------- КЛАВИАТУРЫ ----------------

def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Добавить публикацию")],
            [
                KeyboardButton(text="📋 Мои публикации"),
                KeyboardButton(text="🔄 Обновить")
            ]
        ],
        resize_keyboard=True
    )


def schedule_keyboard(item):
    sid = item["id"]

    toggle = (
        InlineKeyboardButton(
            text="⏸ Остановить", callback_data=f"pause:{sid}"
        )
        if item["enabled"]
        else InlineKeyboardButton(
            text="▶️ Возобновить", callback_data=f"resume:{sid}"
        )
    )

    return InlineKeyboardMarkup(inline_keyboard=[
        [toggle, InlineKeyboardButton(
            text="✏️ Изменить", callback_data=f"edit:{sid}"
        )],
        [InlineKeyboardButton(
            text="🗑 Удалить", callback_data=f"delete:{sid}"
        )]
    ])


def edit_keyboard(sid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🖼 Изменить фото", callback_data=f"editphoto:{sid}"
        )],
        [InlineKeyboardButton(
            text="📝 Изменить текст", callback_data=f"edittext:{sid}"
        )],
        [InlineKeyboardButton(
            text="🔘 Название кнопки", callback_data=f"editbutton:{sid}"
        )],
        [InlineKeyboardButton(
            text="🔗 Изменить ссылку", callback_data=f"editurl:{sid}"
        )],
        [InlineKeyboardButton(
            text="⏱ Изменить интервал", callback_data=f"editinterval:{sid}"
        )],
        [InlineKeyboardButton(
            text="⬅️ Назад", callback_data="list"
        )]
    ])


# ---------------- ПРОВЕРКИ ----------------

def valid_url(value):
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
            and " " not in value
        )
    except Exception:
        return False


async def is_group_admin(chat_id, user_id):
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except TelegramAPIError:
        return False


async def check_private_admin(message):
    group = get_group()

    if not group["chat_id"]:
        await message.answer(
            "Сначала добавь бота в группу и отправь там команду /bind."
        )
        return False

    if not await is_group_admin(group["chat_id"], message.from_user.id):
        await message.answer(
            "Управлять публикациями может только администратор группы."
        )
        return False

    return True


async def check_callback_admin(callback):
    group = get_group()

    if not group["chat_id"]:
        await callback.answer("Группа ещё не привязана.", show_alert=True)
        return False

    if not await is_group_admin(group["chat_id"], callback.from_user.id):
        await callback.answer(
            "Только администратор группы может управлять публикациями.",
            show_alert=True
        )
        return False

    return True


def schedule_description(item):
    status = "🟢 Включена" if item["enabled"] else "⏸ Остановлена"
    photo = "есть" if item.get("photo_file_id") else "нет"
    button = item.get("button_text") or "нет"

    return (
        f"Публикация №{item['id']}\n"
        f"Статус: {status}\n"
        f"Интервал: {item['interval_minutes']} мин.\n"
        f"Фото: {photo}\n"
        f"Кнопка: {button}\n\n"
        f"{item['text']}"
    )


async def show_schedules(message):
    items = get_all_schedules()

    if not items:
        await message.answer(
            "Пока нет публикаций.",
            reply_markup=main_keyboard()
        )
        return

    await message.answer("📋 Твои публикации:")

    for item in items:
        await message.answer(
            schedule_description(item),
            reply_markup=schedule_keyboard(item)
        )


# ---------------- ОТПРАВКА ПУБЛИКАЦИИ ----------------

async def send_publication(chat_id, item):
    markup = None

    button_text = item.get("button_text")
    button_url = item.get("button_url")

    if button_text and button_url and valid_url(button_url):
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text=button_text,
                url=button_url
            )
        ]])

    if item.get("photo_file_id"):
        # Фото + подпись + URL-кнопка — одно сообщение Telegram.
        await bot.send_photo(
            chat_id=chat_id,
            photo=item["photo_file_id"],
            caption=item["text"],
            reply_markup=markup
        )
    else:
        # Если фото нет — текст + URL-кнопка одним сообщением.
        await bot.send_message(
            chat_id=chat_id,
            text=item["text"],
            reply_markup=markup
        )


# ---------------- ОСНОВНЫЕ КОМАНДЫ ----------------

@dp.message(Command("start"))
async def start(message: Message, state: FSMContext):
    await state.clear()

    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Открой бота в личных сообщениях.")
        return

    group = get_group()

    if group["chat_id"]:
        if not await is_group_admin(group["chat_id"], message.from_user.id):
            await message.answer(
                "Ты не являешься администратором привязанной группы."
            )
            return

    await message.answer(
        "Привет! Это бот повторяющихся публикаций.\n\n"
        "Можно добавлять фото, текст и кнопку со ссылкой.",
        reply_markup=main_keyboard()
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "Команды:\n"
        "/start — меню\n"
        "/bind — привязать группу (в группе)\n"
        "/add — добавить публикацию\n"
        "/list — список публикаций\n"
        "/pause ID — остановить\n"
        "/resume ID — возобновить\n"
        "/interval ID МИНУТЫ — изменить интервал\n"
        "/delete ID — удалить\n"
        "/cancel — отменить ввод"
    )


@dp.message(Command("bind"))
async def bind_command(message: Message):
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer(
            "Команду /bind нужно отправить непосредственно в группе."
        )
        return

    if not await is_group_admin(message.chat.id, message.from_user.id):
        await message.answer("Привязать группу может только её администратор.")
        return

    try:
        me = await bot.me()
        member = await bot.get_chat_member(message.chat.id, me.id)

        if member.status in ("left", "kicked"):
            await message.answer("Сначала добавь бота в группу.")
            return

        if member.status == "restricted" and not member.can_send_messages:
            await message.answer("У бота нет права отправлять сообщения.")
            return

    except TelegramAPIError as exc:
        await message.answer(f"Не удалось проверить права бота: {exc}")
        return

    bind_group(message.chat.id, message.chat.title or str(message.chat.id))

    await message.answer(
        f"✅ Группа привязана: {message.chat.title or message.chat.id}\n"
        "Теперь открой бота в личных сообщениях и отправь /start."
    )


@dp.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Ввод отменён.",
        reply_markup=main_keyboard()
    )


@dp.message(Command("add"))
async def add_command(message: Message, state: FSMContext):
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Добавлять публикации нужно в личном чате с ботом.")
        return

    if not await check_private_admin(message):
        return

    await state.clear()
    await state.set_state(AddStates.photo)

    await message.answer(
        "🖼 Отправь фото для публикации.\n"
        "Если фото не нужно, напиши «Пропустить».\n\n"
        "Для отмены отправь /cancel."
    )


@dp.message(Command("list"))
async def list_command(message: Message):
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Открой бота в личных сообщениях.")
        return

    if await check_private_admin(message):
        await show_schedules(message)


@dp.message(Command("pause"))
async def pause_command(message: Message, command: CommandObject):
    if not await check_private_admin(message):
        return

    parts = (command.args or "").split()

    if not parts or not parts[0].isdigit():
        await message.answer("Использование: /pause ID")
        return

    sid = int(parts[0])

    if not get_schedule(sid):
        await message.answer("Публикация не найдена.")
        return

    set_enabled(sid, False)
    await message.answer(f"Публикация №{sid} остановлена.")


@dp.message(Command("resume"))
async def resume_command(message: Message, command: CommandObject):
    if not await check_private_admin(message):
        return

    parts = (command.args or "").split()

    if not parts or not parts[0].isdigit():
        await message.answer("Использование: /resume ID")
        return

    sid = int(parts[0])

    if not get_schedule(sid):
        await message.answer("Публикация не найдена.")
        return

    set_enabled(sid, True)
    await message.answer(
        f"Публикация №{sid} возобновлена. Следующая отправка примерно через минуту."
    )


@dp.message(Command("interval"))
async def interval_command(message: Message, command: CommandObject):
    if not await check_private_admin(message):
        return

    parts = (command.args or "").split()

    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer("Использование: /interval ID МИНУТЫ")
        return

    sid = int(parts[0])
    minutes = int(parts[1])

    if not 1 <= minutes <= 525600:
        await message.answer("Интервал должен быть от 1 до 525600 минут.")
        return

    if not get_schedule(sid):
        await message.answer("Публикация не найдена.")
        return

    update_field(sid, "interval_minutes", minutes)
    await message.answer(f"Интервал публикации №{sid} изменён на {minutes} мин.")


@dp.message(Command("delete"))
async def delete_command(message: Message, command: CommandObject):
    if not await check_private_admin(message):
        return

    parts = (command.args or "").split()

    if not parts or not parts[0].isdigit():
        await message.answer("Использование: /delete ID")
        return

    sid = int(parts[0])

    if not get_schedule(sid):
        await message.answer("Публикация не найдена.")
        return

    remove_schedule(sid)
    await message.answer(f"Публикация №{sid} удалена.")


# ---------------- ДОБАВЛЕНИЕ: ФОТО ----------------

@dp.message(AddStates.photo, F.photo)
async def add_photo(message: Message, state: FSMContext):
    await state.update_data(photo_file_id=message.photo[-1].file_id)
    await state.set_state(AddStates.text)
    await message.answer("📝 Теперь отправь текст публикации (до 1024 символов).")


@dp.message(AddStates.photo, F.text)
async def skip_photo(message: Message, state: FSMContext):
    if message.text.strip().lower() not in ("пропустить", "без фото", "нет"):
        await message.answer("Отправь фотографию или напиши «Пропустить».")
        return

    await state.update_data(photo_file_id=None)
    await state.set_state(AddStates.text)
    await message.answer("📝 Теперь отправь текст публикации (до 1024 символов).")


# ---------------- ДОБАВЛЕНИЕ: ТЕКСТ ----------------

@dp.message(AddStates.text, F.text)
async def add_text(message: Message, state: FSMContext):
    value = message.text.strip()

    if not value:
        await message.answer("Текст не должен быть пустым.")
        return

    if len(value) > 1024:
        await message.answer(
            "Слишком длинный текст. Максимум 1024 символа, "
            "чтобы он помещался под фото."
        )
        return

    await state.update_data(text=value)
    await state.set_state(AddStates.button_text)
    await message.answer("🔘 Напиши название кнопки, например: Перейти на сайт.")


# ---------------- ДОБАВЛЕНИЕ: НАЗВАНИЕ КНОПКИ ----------------

@dp.message(AddStates.button_text, F.text)
async def add_button_text(message: Message, state: FSMContext):
    value = message.text.strip()

    if not value or len(value) > 64:
        await message.answer("Название кнопки должно быть от 1 до 64 символов.")
        return

    await state.update_data(button_text=value)
    await state.set_state(AddStates.button_url)
    await message.answer(
        "🔗 Теперь отправь ссылку для кнопки. "
        "Она должна начинаться с https:// или http://."
    )


# ---------------- ДОБАВЛЕНИЕ: ССЫЛКА ----------------

@dp.message(AddStates.button_url, F.text)
async def add_button_url(message: Message, state: FSMContext):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer(
            "Неправильная ссылка. Отправь полный адрес, "
            "начинающийся с https:// или http://."
        )
        return

    await state.update_data(button_url=value)
    await state.set_state(AddStates.interval)
    await message.answer(
        "⏱ Через сколько минут повторять публикацию?\n"
        "Например: 30"
    )


# ---------------- ДОБАВЛЕНИЕ: ИНТЕРВАЛ ----------------

@dp.message(AddStates.interval, F.text)
async def add_interval(message: Message, state: FSMContext):
    value = message.text.strip()

    if not value.isdigit() or not 1 <= int(value) <= 525600:
        await message.answer("Введи число минут от 1 до 525600. Например: 30")
        return

    data = await state.get_data()

    sid = add_schedule(
        text=data["text"],
        minutes=int(value),
        photo=data.get("photo_file_id"),
        button_text=data["button_text"],
        button_url=data["button_url"]
    )

    await state.clear()

    await message.answer(
        f"✅ Публикация №{sid} добавлена!\n"
        f"Первая отправка будет через {value} мин.",
        reply_markup=main_keyboard()
    )


# ---------------- РЕДАКТИРОВАНИЕ: НАЧАЛО ----------------

async def begin_edit(callback, state, sid, new_state, prompt):
    if not await check_callback_admin(callback):
        return

    if not get_schedule(sid):
        await callback.answer("Публикация не найдена.", show_alert=True)
        return

    await state.clear()
    await state.update_data(edit_id=sid)
    await state.set_state(new_state)
    await callback.message.answer(prompt)
    await callback.answer()


@dp.callback_query(F.data.startswith("editphoto:"))
async def edit_photo_start(callback: CallbackQuery, state: FSMContext):
    sid = int(callback.data.split(":")[1])
    await begin_edit(
        callback, state, sid, EditStates.photo,
        "Отправь новое фото.\n"
        "Чтобы удалить фото, напиши «удалить»."
    )


@dp.message(EditStates.photo, F.photo)
async def edit_photo_received(message: Message, state: FSMContext):
    data = await state.get_data()
    sid = data["edit_id"]

    update_field(sid, "photo_file_id", message.photo[-1].file_id)
    await state.clear()

    await message.answer(
        f"Фото публикации №{sid} обновлено.",
        reply_markup=main_keyboard()
    )


@dp.message(EditStates.photo, F.text)
async def edit_photo_removed(message: Message, state: FSMContext):
    if message.text.strip().lower() not in ("удалить", "без фото"):
        await message.answer("Отправь фотографию или напиши «удалить».")
        return

    data = await state.get_data()
    sid = data["edit_id"]

    update_field(sid, "photo_file_id", None)
    await state.clear()

    await message.answer(
        f"Фото публикации №{sid} удалено.",
        reply_markup=main_keyboard()
    )


@dp.callback_query(F.data.startswith("edittext:"))
async def edit_text_start(callback: CallbackQuery, state: FSMContext):
    sid = int(callback.data.split(":")[1])
    await begin_edit(
        callback, state, sid, EditStates.text,
        f"Отправь новый текст публикации №{sid} (до 1024 символов)."
    )


@dp.message(EditStates.text, F.text)
async def edit_text_received(message: Message, state: FSMContext):
    value = message.text.strip()

    if not value or len(value) > 1024:
        await message.answer("Текст должен быть от 1 до 1024 символов.")
        return

    data = await state.get_data()
    sid = data["edit_id"]

    update_field(sid, "text", value)
    await state.clear()

    await message.answer(
        f"Текст публикации №{sid} обновлён.",
        reply_markup=main_keyboard()
    )


@dp.callback_query(F.data.startswith("editbutton:"))
async def edit_button_start(callback: CallbackQuery, state: FSMContext):
    sid = int(callback.data.split(":")[1])
    await begin_edit(
        callback, state, sid, EditStates.button_text,
        f"Отправь новое название кнопки публикации №{sid}."
    )


@dp.message(EditStates.button_text, F.text)
async def edit_button_received(message: Message, state: FSMContext):
    value = message.text.strip()

    if not value or len(value) > 64:
        await message.answer("Название кнопки должно быть от 1 до 64 символов.")
        return

    data = await state.get_data()
    sid = data["edit_id"]

    update_field(sid, "button_text", value)
    await state.clear()

    await message.answer(
        f"Название кнопки публикации №{sid} обновлено.",
        reply_markup=main_keyboard()
    )


@dp.callback_query(F.data.startswith("editurl:"))
async def edit_url_start(callback: CallbackQuery, state: FSMContext):
    sid = int(callback.data.split(":")[1])
    await begin_edit(
        callback, state, sid, EditStates.button_url,
        f"Отправь новую ссылку для кнопки публикации №{sid}."
    )


@dp.message(EditStates.button_url, F.text)
async def edit_url_received(message: Message, state: FSMContext):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer("Ссылка должна начинаться с https:// или http://.")
        return

    data = await state.get_data()
    sid = data["edit_id"]

    update_field(sid, "button_url", value)
    await state.clear()

    await message.answer(
        f"Ссылка публикации №{sid} обновлена.",
        reply_markup=main_keyboard()
    )


@dp.callback_query(F.data.startswith("editinterval:"))
async def edit_interval_start(callback: CallbackQuery, state: FSMContext):
    sid = int(callback.data.split(":")[1])
    await begin_edit(
        callback, state, sid, EditStates.interval,
        f"Введи новый интервал публикации №{sid} в минутах."
    )


@dp.message(EditStates.interval, F.text)
async def edit_interval_received(message: Message, state: FSMContext):
    value = message.text.strip()

    if not value.isdigit() or not 1 <= int(value) <= 525600:
        await message.answer("Введи число минут от 1 до 525600.")
        return

    data = await state.get_data()
    sid = data["edit_id"]

    update_field(sid, "interval_minutes", int(value))
    await state.clear()

    await message.answer(
        f"Интервал публикации №{sid} обновлён.",
        reply_markup=main_keyboard()
    )


# ---------------- МЕНЮ ----------------

@dp.message(F.text == "➕ Добавить публикацию")
async def menu_add(message: Message, state: FSMContext):
    await add_command(message, state)


@dp.message(F.text.in_({"📋 Мои публикации", "🔄 Обновить"}))
async def menu_list(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        if await check_private_admin(message):
            await show_schedules(message)


# ---------------- КНОПКИ УПРАВЛЕНИЯ ----------------

@dp.callback_query(F.data == "list")
async def callback_list(callback: CallbackQuery):
    if not await check_callback_admin(callback):
        return

    await show_schedules(callback.message)
    await callback.answer()


@dp.callback_query(F.data.startswith("pause:"))
async def callback_pause(callback: CallbackQuery):
    if not await check_callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    if not get_schedule(sid):
        await callback.answer("Публикация не найдена.", show_alert=True)
        return

    set_enabled(sid, False)
    await callback.message.edit_reply_markup(
        reply_markup=schedule_keyboard(get_schedule(sid))
    )
    await callback.answer("Публикация остановлена.")


@dp.callback_query(F.data.startswith("resume:"))
async def callback_resume(callback: CallbackQuery):
    if not await check_callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    if not get_schedule(sid):
        await callback.answer("Публикация не найдена.", show_alert=True)
        return

    set_enabled(sid, True)
    await callback.message.edit_reply_markup(
        reply_markup=schedule_keyboard(get_schedule(sid))
    )
    await callback.answer("Публикация возобновлена.")


@dp.callback_query(F.data.startswith("edit:"))
async def callback_edit(callback: CallbackQuery):
    if not await check_callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    if not get_schedule(sid):
        await callback.answer("Публикация не найдена.", show_alert=True)
        return

    await callback.message.answer(
        f"Что изменить в публикации №{sid}?",
        reply_markup=edit_keyboard(sid)
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("delete:"))
async def callback_delete(callback: CallbackQuery):
    if not await check_callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    if not get_schedule(sid):
        await callback.answer("Публикация не найдена.", show_alert=True)
        return

    remove_schedule(sid)
    await callback.message.edit_text(f"🗑 Публикация №{sid} удалена.")
    await callback.answer("Удалено.")


# ---------------- ПЛАНИРОВЩИК ----------------

async def scheduler_loop():
    while True:
        try:
            group = get_group()
            chat_id = group["chat_id"]

            if chat_id:
                items = get_due(time.time())

                for item in items:
                    sid = item["id"]
                    minutes = max(1, int(item["interval_minutes"]))

                    # Сдвигаем срок перед отправкой, чтобы избежать дублей.
                    set_next_run(sid, time.time() + minutes * 60)

                    try:
                        await send_publication(chat_id, item)
                        log.info("Публикация %s отправлена", sid)

                    except TelegramRetryAfter as exc:
                        log.warning("Ограничение Telegram: %s", exc)
                        set_next_run(
                            sid,
                            time.time() + int(exc.retry_after) + 5
                        )

                    except TelegramAPIError:
                        log.exception(
                            "Telegram не смог отправить публикацию %s", sid
                        )

                    except Exception:
                        log.exception(
                            "Ошибка отправки публикации %s", sid
                        )

        except Exception:
            log.exception("Ошибка планировщика")

        await asyncio.sleep(5)


# ---------------- HTTP-СЕРВЕР RENDER ----------------

async def home(request):
    return web.Response(text="Bot moderator is running.")


async def health(request):
    return web.json_response({"status": "ok"})


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", home)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    log.info("HTTP server started on port %s", PORT)
    return runner


# ---------------- ЗАПУСК ----------------

async def main():
    init_db()

    runner = await start_web_server()
    scheduler_task = asyncio.create_task(scheduler_loop())

    try:
        log.info("Bot started")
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
