
import asyncio
import html
import logging
import os
import signal
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")
PORT = int(os.getenv("PORT", "10000"))

AD_URL = "https://t.me/Y_FETISH"
AD_TEXT = "Y-FETISH | ЗНАКОМСТВА | ПОИСК ГОСПОЖИ"

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("repeat-publisher")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)

dp = Dispatcher()

BTN_ADD = "➕ Добавить публикацию"
BTN_LIST = "📋 Мои публикации"
BTN_REFRESH = "🔄 Обновить"
BTN_NO_PHOTO = "Без фото"
BTN_NO_BUTTON = "Без кнопки"
BTN_REMOVE_PHOTO = "Удалить фото"
BTN_REMOVE_BUTTON = "Убрать кнопку"

main_reply_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_ADD)],
        [KeyboardButton(text=BTN_LIST), KeyboardButton(text=BTN_REFRESH)],
    ],
    resize_keyboard=True,
)


class AddPublication(StatesGroup):
    photo = State()
    text = State()
    button_text = State()
    button_url = State()
    interval = State()


class EditPublication(StatesGroup):
    photo = State()
    text = State()
    button_text = State()
    button_url = State()
    interval = State()


@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                owner_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                photo_id TEXT,
                text TEXT NOT NULL,
                button_text TEXT,
                button_url TEXT,
                interval_minutes INTEGER NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_message_id INTEGER
            )
        """)

        columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(schedules)"
            ).fetchall()
        }

        if "last_message_id" not in columns:
            conn.execute(
                "ALTER TABLE schedules ADD COLUMN last_message_id INTEGER"
            )

        if "chat_id" not in columns:
            conn.execute(
                "ALTER TABLE schedules ADD COLUMN chat_id INTEGER"
            )

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_schedules_due
            ON schedules(enabled, next_run)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_schedules_owner
            ON schedules(owner_id)
        """)

        conn.commit()


def utc_now():
    return datetime.now(timezone.utc)


def dt_to_db(value):
    return value.astimezone(timezone.utc).isoformat()


def get_chat_for_owner(owner_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT chat_id FROM settings WHERE owner_id=?",
            (owner_id,)
        ).fetchone()
        return int(row["chat_id"]) if row else None


def get_schedule(schedule_id, owner_id):
    with db_connect() as conn:
        return conn.execute(
            "SELECT * FROM schedules WHERE id=? AND owner_id=?",
            (schedule_id, owner_id)
        ).fetchone()


def valid_url(value):
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
        )
    except Exception:
        return False


def menu_inline_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=BTN_ADD, callback_data="menu:add")],
        [InlineKeyboardButton(text=BTN_LIST, callback_data="menu:list")],
        [InlineKeyboardButton(text=BTN_REFRESH, callback_data="menu:refresh")],
    ])


def schedule_keyboard(schedule_id, enabled):
    toggle_text = "⏸ Пауза" if enabled else "▶️ Возобновить"
    toggle_action = "pause" if enabled else "resume"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✏️ Редактировать",
            callback_data=f"editmenu:{schedule_id}"
        )],
        [
            InlineKeyboardButton(
                text=toggle_text,
                callback_data=f"{toggle_action}:{schedule_id}"
            ),
            InlineKeyboardButton(
                text="🗑 Удалить",
                callback_data=f"delete:{schedule_id}"
            ),
        ],
        [InlineKeyboardButton(
            text="⬅️ К списку",
            callback_data="menu:list"
        )],
    ])


def edit_keyboard(schedule_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🖼 Фото",
                callback_data=f"edit:{schedule_id}:photo"
            ),
            InlineKeyboardButton(
                text="📝 Текст",
                callback_data=f"edit:{schedule_id}:text"
            ),
        ],
        [InlineKeyboardButton(
            text="🔘 Название кнопки",
            callback_data=f"edit:{schedule_id}:button_text"
        )],
        [InlineKeyboardButton(
            text="🔗 Ссылка кнопки",
            callback_data=f"edit:{schedule_id}:button_url"
        )],
        [InlineKeyboardButton(
            text="⏱ Интервал",
            callback_data=f"edit:{schedule_id}:interval"
        )],
        [InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=f"show:{schedule_id}"
        )],
    ])


def format_schedule(row):
    state = "🟢 Включена" if row["enabled"] else "⏸ На паузе"
    photo = "есть" if row["photo_id"] else "нет"
    button = html.escape(row["button_text"] or "нет")

    return (
        f"<b>Публикация №{row['id']}</b>\n"
        f"Статус: {state}\n"
        f"Интервал: {row['interval_minutes']} мин.\n"
        f"Фото: {photo}\n"
        f"Кнопка: {button}\n\n"
        f"{html.escape(row['text'])[:700]}"
    )


async def show_list(target, owner_id):
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM schedules WHERE owner_id=? ORDER BY id DESC",
            (owner_id,)
        ).fetchall()

    if not rows:
        await target.answer(
            "У тебя пока нет публикаций. Нажми «➕ Добавить публикацию»."
        )
        return

    await target.answer(f"📋 Твои публикации: {len(rows)}")

    for row in rows:
        await target.answer(
            format_schedule(row),
            reply_markup=schedule_keyboard(
                row["id"],
                bool(row["enabled"])
            )
        )


async def begin_add(message, state):
    chat_id = get_chat_for_owner(message.from_user.id)

    if not chat_id:
        await message.answer(
            "Сначала добавь бота в группу и отправь там /bind "
            "от имени администратора."
        )
        return

    await state.clear()
    await state.update_data(chat_id=chat_id)
    await state.set_state(AddPublication.photo)

    skip_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_NO_PHOTO)]],
        resize_keyboard=True
    )

    await message.answer(
        "Пришли фото для публикации или нажми «Без фото».",
        reply_markup=skip_kb
    )


async def prompt_add_text(message, state):
    await state.set_state(AddPublication.text)
    await message.answer(
        "Теперь отправь текст публикации.",
        reply_markup=ReplyKeyboardRemove()
    )


async def prompt_add_button(message, state):
    await state.set_state(AddPublication.button_text)

    skip_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_NO_BUTTON)]],
        resize_keyboard=True
    )

    await message.answer(
        "Напиши название URL-кнопки или нажми «Без кнопки».",
        reply_markup=skip_kb
    )


async def prompt_add_interval(message, state):
    await state.set_state(AddPublication.interval)
    await message.answer(
        "Через сколько минут повторять публикацию? "
        "Напиши число, например 30.",
        reply_markup=ReplyKeyboardRemove()
    )


@dp.message(CommandStart())
async def start_handler(message, state):
    await state.clear()

    await message.answer(
        "Выбери действие в меню ниже.",
        reply_markup=main_reply_kb
    )

    await message.answer(
        "Привет! Это бот повторяющихся публикаций.\n"
        "Можно добавлять фото, текст и кнопку со ссылкой.",
        reply_markup=menu_inline_kb()
    )


@dp.message(Command("help"))
async def help_handler(message):
    await message.answer(
        "Добавь бота в группу и выдай ему необходимые права. "
        "Отправь в группе /bind от имени администратора.\n"
        "Затем вернись в личный чат, добавь публикацию и задай интервал.\n"
        "Первый пост появится только после указанного интервала."
    )


@dp.message(Command("bind"))
async def bind_handler(message):
    if message.chat.type == "private":
        await message.answer(
            "Команду /bind нужно отправить непосредственно в группе."
        )
        return

    try:
        member = await bot.get_chat_member(
            message.chat.id,
            message.from_user.id
        )

        if member.status not in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR
        ):
            await message.reply(
                "Привязать группу может только администратор."
            )
            return

    except Exception:
        log.exception("Ошибка проверки администратора")
        await message.reply(
            "Не удалось проверить права администратора."
        )
        return

    with db_connect() as conn:
        conn.execute(
            """
            INSERT INTO settings(owner_id, chat_id, updated_at)
            VALUES(?,?,?)
            ON CONFLICT(owner_id) DO UPDATE SET
                chat_id=excluded.chat_id,
                updated_at=excluded.updated_at
            """,
            (
                message.from_user.id,
                message.chat.id,
                utc_now().isoformat()
            )
        )
        conn.commit()

    await message.reply(
        "✅ Эта группа привязана к твоему аккаунту."
    )


@dp.message(F.text == BTN_ADD)
async def reply_add(message, state):
    await begin_add(message, state)


@dp.message(F.text == BTN_LIST)
async def reply_list(message):
    await show_list(message, message.from_user.id)


@dp.message(F.text == BTN_REFRESH)
async def reply_refresh(message):
    await message.answer(
        "Меню обновлено.",
        reply_markup=main_reply_kb
    )
    await message.answer(
        "Выбери действие:",
        reply_markup=menu_inline_kb()
    )


@dp.callback_query(F.data == "menu:add")
async def inline_add(callback, state):
    await callback.answer()
    if callback.message:
        await begin_add(callback.message, state)


@dp.callback_query(F.data == "menu:list")
async def inline_list(callback):
    await callback.answer()
    if callback.message:
        await show_list(callback.message, callback.from_user.id)


@dp.callback_query(F.data == "menu:refresh")
async def inline_refresh(callback):
    await callback.answer("Меню обновлено")
    if callback.message:
        await callback.message.answer(
            "Выбери действие:",
            reply_markup=menu_inline_kb()
        )


@dp.message(AddPublication.photo, F.photo)
async def add_photo(message, state):
    await state.update_data(photo_id=message.photo[-1].file_id)
    await prompt_add_text(message, state)


@dp.message(AddPublication.photo, F.text == BTN_NO_PHOTO)
async def add_no_photo(message, state):
    await state.update_data(photo_id=None)
    await prompt_add_text(message, state)


@dp.message(AddPublication.photo)
async def add_photo_invalid(message):
    await message.answer(
        "Пришли фотографию или нажми «Без фото»."
    )


@dp.message(AddPublication.text, F.text)
async def add_text(message, state):
    value = message.text.strip()

    if not value:
        await message.answer("Текст не должен быть пустым.")
        return

    data = await state.get_data()

    if data.get("photo_id") and len(value) > 900:
        await message.answer(
            "Для публикации с фото текст должен быть не длиннее 900 символов."
        )
        return

    if len(value) > 3900:
        await message.answer("Максимум 3900 символов.")
        return

    await state.update_data(text=value)
    await prompt_add_button(message, state)


@dp.message(AddPublication.button_text, F.text == BTN_NO_BUTTON)
async def add_no_button(message, state):
    await state.update_data(button_text=None, button_url=None)
    await prompt_add_interval(message, state)


@dp.message(AddPublication.button_text, F.text)
async def add_button_text(message, state):
    value = message.text.strip()

    if not value or len(value) > 60:
        await message.answer(
            "Название кнопки должно содержать от 1 до 60 символов."
        )
        return

    await state.update_data(button_text=value)
    await state.set_state(AddPublication.button_url)

    await message.answer(
        "Теперь отправь ссылку для кнопки. "
        "Она должна начинаться с https:// или http://.",
        reply_markup=ReplyKeyboardRemove()
    )


@dp.message(AddPublication.button_url, F.text)
async def add_button_url(message, state):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer(
            "Отправь полный адрес, начинающийся с https:// или http://."
        )
        return

    await state.update_data(button_url=value)
    await prompt_add_interval(message, state)


@dp.message(AddPublication.interval, F.text)
async def add_interval(message, state):
    try:
        minutes = int(message.text.strip())
        if minutes < 1 or minutes > 525600:
            raise ValueError
    except ValueError:
        await message.answer(
            "Введи целое число минут от 1 до 525600."
        )
        return

    data = await state.get_data()
    now = utc_now()

    with db_connect() as conn:
        conn.execute(
            """
            INSERT INTO schedules(
                owner_id, chat_id, photo_id, text,
                button_text, button_url, interval_minutes,
                enabled, next_run, created_at, last_message_id
            )
            VALUES(?,?,?,?,?,?,?,1,?,?,NULL)
            """,
            (
                message.from_user.id,
                data["chat_id"],
                data.get("photo_id"),
                data["text"],
                data.get("button_text"),
                data.get("button_url"),
                minutes,
                (now + timedelta(minutes=minutes)).isoformat(),
                now.isoformat()
            )
        )
        conn.commit()

    await state.clear()

    await message.answer(
        f"✅ Публикация добавлена. Первый пост будет отправлен "
        f"через {minutes} мин.",
        reply_markup=main_reply_kb
    )


@dp.callback_query(F.data.startswith("show:"))
async def show_one(callback):
    await callback.answer()

    try:
        sid = int(callback.data.split(":", 1)[1])
    except ValueError:
        return

    row = get_schedule(sid, callback.from_user.id)

    if row and callback.message:
        await callback.message.answer(
            format_schedule(row),
            reply_markup=schedule_keyboard(sid, bool(row["enabled"]))
        )


@dp.callback_query(F.data.startswith("editmenu:"))
async def edit_menu(callback):
    await callback.answer()

    sid = int(callback.data.split(":", 1)[1])
    row = get_schedule(sid, callback.from_user.id)

    if row and callback.message:
        await callback.message.answer(
            f"Что изменить в публикации №{sid}?",
            reply_markup=edit_keyboard(sid)
        )


@dp.callback_query(F.data.startswith("edit:"))
async def edit_field(callback, state):
    await callback.answer()

    try:
        _, sid_text, field = callback.data.split(":", 2)
        sid = int(sid_text)
    except ValueError:
        return

    row = get_schedule(sid, callback.from_user.id)

    if not row or not callback.message:
        return

    prompts = {
        "photo": (
            EditPublication.photo,
            "Пришли новое фото или нажми «Удалить фото».",
            ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text=BTN_REMOVE_PHOTO)]],
                resize_keyboard=True
            )
        ),
        "text": (
            EditPublication.text,
            "Отправь новый текст публикации.",
            ReplyKeyboardRemove()
        ),
        "button_text": (
            EditPublication.button_text,
            "Отправь новое название кнопки или нажми «Убрать кнопку».",
            ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text=BTN_REMOVE_BUTTON)]],
                resize_keyboard=True
            )
        ),
        "button_url": (
            EditPublication.button_url,
            "Отправь новую ссылку кнопки.",
            ReplyKeyboardRemove()
        ),
        "interval": (
            EditPublication.interval,
            "Отправь новый интервал в минутах.",
            ReplyKeyboardRemove()
        )
    }

    if field not in prompts:
        return

    await state.clear()
    await state.update_data(edit_id=sid)

    new_state, prompt, keyboard = prompts[field]
    await state.set_state(new_state)

    await callback.message.answer(
        prompt,
        reply_markup=keyboard
    )


async def save_edit(message, state, column, value):
    data = await state.get_data()
    sid = data.get("edit_id")

    if not sid:
        await state.clear()
        return

    allowed_columns = {
        "photo_id", "text", "button_text", "button_url"
    }

    if column not in allowed_columns:
        await state.clear()
        return

    with db_connect() as conn:
        conn.execute(
            f"UPDATE schedules SET {column}=? WHERE id=? AND owner_id=?",
            (value, sid, message.from_user.id)
        )
        conn.commit()

    await state.clear()

    await message.answer(
        "✅ Изменения сохранены.",
        reply_markup=main_reply_kb
    )

    row = get_schedule(sid, message.from_user.id)

    if row:
        await message.answer(
            format_schedule(row),
            reply_markup=schedule_keyboard(sid, bool(row["enabled"]))
        )


@dp.message(EditPublication.photo, F.photo)
async def edit_photo(message, state):
    data = await state.get_data()
    row = get_schedule(data.get("edit_id", -1), message.from_user.id)

    if row and len(row["text"]) > 900:
        await message.answer(
            "Сначала сократи текст до 900 символов или меньше."
        )
        return

    await save_edit(
        message, state, "photo_id", message.photo[-1].file_id
    )


@dp.message(EditPublication.photo, F.text == BTN_REMOVE_PHOTO)
async def edit_remove_photo(message, state):
    await save_edit(message, state, "photo_id", None)


@dp.message(EditPublication.photo)
async def edit_photo_invalid(message):
    await message.answer(
        "Пришли фотографию или нажми «Удалить фото»."
    )


@dp.message(EditPublication.text, F.text)
async def edit_text(message, state):
    value = message.text.strip()
    data = await state.get_data()
    row = get_schedule(data.get("edit_id", -1), message.from_user.id)

    if not value:
        await message.answer("Текст не должен быть пустым.")
        return

    if row and row["photo_id"] and len(value) > 900:
        await message.answer(
            "Для публикации с фото текст должен быть не длиннее 900 символов."
        )
        return

    if len(value) > 3900:
        await message.answer("Максимум 3900 символов.")
        return

    await save_edit(message, state, "text", value)


@dp.message(EditPublication.button_text, F.text == BTN_REMOVE_BUTTON)
async def edit_remove_button(message, state):
    data = await state.get_data()
    sid = data.get("edit_id")

    if sid:
        with db_connect() as conn:
            conn.execute(
                """
                UPDATE schedules
                SET button_text=NULL, button_url=NULL
                WHERE id=? AND owner_id=?
                """,
                (sid, message.from_user.id)
            )
            conn.commit()

    await state.clear()
    await message.answer(
        "✅ Кнопка удалена.",
        reply_markup=main_reply_kb
    )


@dp.message(EditPublication.button_text, F.text)
async def edit_button_text(message, state):
    value = message.text.strip()

    if not value or len(value) > 60:
        await message.answer(
            "Название должно содержать от 1 до 60 символов."
        )
        return

    await save_edit(message, state, "button_text", value)


@dp.message(EditPublication.button_url, F.text)
async def edit_button_url(message, state):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer(
            "Ссылка должна начинаться с http:// или https://."
        )
        return

    await save_edit(message, state, "button_url", value)


@dp.message(EditPublication.interval, F.text)
async def edit_interval(message, state):
    try:
        minutes = int(message.text.strip())
        if minutes < 1 or minutes > 525600:
            raise ValueError
    except ValueError:
        await message.answer(
            "Введи целое число от 1 до 525600 минут."
        )
        return

    data = await state.get_data()
    sid = data.get("edit_id")

    if not sid:
        await state.clear()
        return

    with db_connect() as conn:
        conn.execute(
            """
            UPDATE schedules
            SET interval_minutes=?, next_run=?
            WHERE id=? AND owner_id=?
            """,
            (
                minutes,
                (utc_now() + timedelta(minutes=minutes)).isoformat(),
                sid,
                message.from_user.id
            )
        )
        conn.commit()

    await state.clear()

    await message.answer(
        "✅ Интервал изменён.",
        reply_markup=main_reply_kb
    )

    row = get_schedule(sid, message.from_user.id)

    if row:
        await message.answer(
            format_schedule(row),
            reply_markup=schedule_keyboard(sid, bool(row["enabled"]))
        )


@dp.callback_query(F.data.startswith("pause:"))
async def pause_schedule(callback):
    sid = int(callback.data.split(":", 1)[1])

    with db_connect() as conn:
        conn.execute(
            "UPDATE schedules SET enabled=0 WHERE id=? AND owner_id=?",
            (sid, callback.from_user.id)
        )
        conn.commit()

    await callback.answer("Публикация поставлена на паузу")

    row = get_schedule(sid, callback.from_user.id)

    if row and callback.message:
        await callback.message.answer(
            format_schedule(row),
            reply_markup=schedule_keyboard(sid, False)
        )


@dp.callback_query(F.data.startswith("resume:"))
async def resume_schedule(callback):
    sid = int(callback.data.split(":", 1)[1])

    with db_connect() as conn:
        row = conn.execute(
            """
            SELECT interval_minutes FROM schedules
            WHERE id=? AND owner_id=?
            """,
            (sid, callback.from_user.id)
        ).fetchone()

        if row:
            conn.execute(
                """
                UPDATE schedules
                SET enabled=1, next_run=?
                WHERE id=? AND owner_id=?
                """,
                (
                    (utc_now() + timedelta(
                        minutes=row["interval_minutes"]
                    )).isoformat(),
                    sid,
                    callback.from_user.id
                )
            )

        conn.commit()

    await callback.answer("Публикация возобновлена")

    updated = get_schedule(sid, callback.from_user.id)

    if updated and callback.message:
        await callback.message.answer(
            format_schedule(updated),
            reply_markup=schedule_keyboard(sid, True)
        )


@dp.callback_query(F.data.startswith("delete:"))
async def delete_schedule(callback):
    sid = int(callback.data.split(":", 1)[1])

    with db_connect() as conn:
        conn.execute(
            "DELETE FROM schedules WHERE id=? AND owner_id=?",
            (sid, callback.from_user.id)
        )
        conn.commit()

    await callback.answer("Публикация удалена")

    if callback.message:
        await callback.message.answer(
            f"🗑 Публикация №{sid} удалена из расписания. "
            "Уже отправленное сообщение в группе не удалялось."
        )


async def send_publication(row):
    text_value = html.escape(row["text"])
    ad_html = (
        f'<a href="{AD_URL}">{html.escape(AD_TEXT)}</a>'
    )
    full_text = f"{text_value}\n\n{ad_html}"

    markup = None

    if row["button_text"] and row["button_url"]:
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text=row["button_text"],
                url=row["button_url"]
            )
        ]])

    if row["photo_id"]:
        sent = await bot.send_photo(
            chat_id=row["chat_id"],
            photo=row["photo_id"],
            caption=full_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup
        )
    else:
        sent = await bot.send_message(
            chat_id=row["chat_id"],
            text=full_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True
        )

    return sent.message_id


async def notify_owner(owner_id, text):
    try:
        await bot.send_message(owner_id, text)
    except Exception:
        log.exception(
            "Не удалось отправить уведомление владельцу %s",
            owner_id
        )


async def publish_one(row):
    schedule_id = row["id"]
    chat_id = row["chat_id"]
    owner_id = row["owner_id"]

    new_message_id = await send_publication(row)

    log.info(
        "Расписание %s: новое сообщение отправлено: chat_id=%s message_id=%s",
        schedule_id,
        chat_id,
        new_message_id
    )

    next_run = utc_now() + timedelta(
        minutes=int(row["interval_minutes"])
    )

    with db_connect() as conn:
        cursor = conn.execute(
            """
            UPDATE schedules
            SET last_message_id=?, next_run=?
            WHERE id=?
            """,
            (
                new_message_id,
                next_run.isoformat(),
                schedule_id
            )
        )
        conn.commit()

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Расписание {schedule_id} не найдено при сохранении нового ID"
            )

    log.info(
        "Расписание %s: ID %s сохранён в базе",
        schedule_id,
        new_message_id
    )

    old_message_id = row["last_message_id"]

    if not old_message_id:
        log.info(
            "Расписание %s: предыдущего ID нет. "
            "Это первая отправка после включения ротации.",
            schedule_id
        )
        return

    if int(old_message_id) == int(new_message_id):
        log.error(
            "Расписание %s: старый и новый message_id совпали: %s",
            schedule_id,
            new_message_id
        )
        return

    try:
        await bot.delete_message(
            chat_id=chat_id,
            message_id=int(old_message_id)
        )

        log.info(
            "УСПЕХ: расписание %s: старое сообщение %s удалено",
            schedule_id,
            old_message_id
        )

    except TelegramAPIError as exc:
        error_text = str(exc)

        log.exception(
            "ОШИБКА УДАЛЕНИЯ: schedule_id=%s chat_id=%s "
            "old_message_id=%s new_message_id=%s error=%s",
            schedule_id,
            chat_id,
            old_message_id,
            new_message_id,
            error_text
        )

        await notify_owner(
            owner_id,
            (
                f"⚠️ Не удалось удалить предыдущую публикацию "
                f"№{schedule_id}.\n\n"
                f"Старое сообщение: {old_message_id}\n"
                f"Новое сообщение: {new_message_id}\n"
                f"Причина Telegram: {error_text}\n\n"
                "Новое сообщение сохранено. Следующая ротация "
                "будет выполняться относительно него."
            )
        )

    except Exception as exc:
        log.exception(
            "Неожиданная ошибка удаления сообщения расписания %s",
            schedule_id
        )

        await notify_owner(
            owner_id,
            (
                f"⚠️ Ошибка при удалении предыдущего сообщения "
                f"публикации №{schedule_id}.\n"
                f"Причина: {str(exc)[:1000]}"
            )
        )


async def scheduler():
    while True:
        try:
            now = utc_now()

            with db_connect() as conn:
                due_rows = conn.execute(
                    """
                    SELECT * FROM schedules
                    WHERE enabled=1 AND next_run<=?
                    ORDER BY next_run ASC
                    LIMIT 50
                    """,
                    (now.isoformat(),)
                ).fetchall()

            for row in due_rows:
                try:
                    await publish_one(row)

                except Exception:
                    log.exception(
                        "КРИТИЧЕСКАЯ ОШИБКА публикации расписания %s",
                        row["id"]
                    )

                    with db_connect() as conn:
                        conn.execute(
                            """
                            UPDATE schedules
                            SET next_run=?
                            WHERE id=?
                            """,
                            (
                                (utc_now() + timedelta(minutes=1)).isoformat(),
                                row["id"]
                            )
                        )
                        conn.commit()

            await asyncio.sleep(5)

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception("Ошибка основного цикла scheduler")
            await asyncio.sleep(5)


async def health(request):
    return web.json_response({"status": "ok"})


async def root(request):
    return web.Response(
        text="Repeat Publisher Bot is running",
        content_type="text/plain"
    )


async def start_http_server():
    app = web.Application()
    app.router.add_get("/", root)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        PORT
    )
    await site.start()

    log.info("HTTP server started on port %s", PORT)
    return runner


async def wait_or_shutdown(shutdown_event, seconds):
    try:
        await asyncio.wait_for(
            shutdown_event.wait(),
            timeout=seconds
        )
    except asyncio.TimeoutError:
        pass


async def polling_supervisor(shutdown_event):
    while not shutdown_event.is_set():
        try:
            log.info("Запуск Telegram Polling")

            await dp.start_polling(
                bot,
                handle_signals=False,
                close_bot_session=False
            )

            if not shutdown_event.is_set():
                log.warning(
                    "Telegram Polling неожиданно завершился. "
                    "Повторный запуск через 5 секунд."
                )

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception(
                "Ошибка Telegram Polling. "
                "Повторный запуск через 10 секунд."
            )
            await wait_or_shutdown(shutdown_event, 10)
            continue

        if not shutdown_event.is_set():
            await wait_or_shutdown(shutdown_event, 5)


async def scheduler_supervisor(shutdown_event):
    while not shutdown_event.is_set():
        try:
            log.info("Запуск планировщика публикаций")
            await scheduler()

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception(
                "Планировщик неожиданно завершился. "
                "Повторный запуск через 5 секунд."
            )

        if not shutdown_event.is_set():
            await wait_or_shutdown(shutdown_event, 5)


async def main():
    init_db()

    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    try:
        loop.add_signal_handler(
            signal.SIGTERM,
            shutdown_event.set
        )
        loop.add_signal_handler(
            signal.SIGINT,
            shutdown_event.set
        )
    except (NotImplementedError, RuntimeError):
        log.warning(
            "Обработчики системных сигналов недоступны."
        )

    http_runner = await start_http_server()

    polling_task = asyncio.create_task(
        polling_supervisor(shutdown_event),
        name="telegram-polling-supervisor"
    )

    scheduler_task = asyncio.create_task(
        scheduler_supervisor(shutdown_event),
        name="publication-scheduler-supervisor"
    )

    log.info(
        "БОТ ЗАПУЩЕН: HTTP, Telegram Polling и планировщик активны."
    )

    try:
        await shutdown_event.wait()

    finally:
        log.warning(
            "Получен сигнал остановки. Завершаем фоновые задачи."
        )

        polling_task.cancel()
        scheduler_task.cancel()

        await asyncio.gather(
            polling_task,
            scheduler_task,
            return_exceptions=True
        )

        await http_runner.cleanup()

        await bot.session.close()

        log.info("Все задачи корректно остановлены.")


if __name__ == "__main__":
    asyncio.run(main())
