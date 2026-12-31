import asyncio
import html
import logging
import os
import signal
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import psycopg2
from psycopg2.extras import RealDictCursor
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatMemberStatus
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PORT = int(os.getenv("PORT", "10000"))

AD_URL = "https://t.me/Y_FETISH"
AD_TEXT = "Y-FETISH | ÐÐÐÐÐÐÐ¡Ð¢ÐÐ | ÐÐÐÐ¡Ð ÐÐÐ¡ÐÐÐÐ"

if not BOT_TOKEN:
    raise RuntimeError("ÐÐµ Ð·Ð°Ð´Ð°Ð½ BOT_TOKEN Ð² Render")

if not DATABASE_URL:
    raise RuntimeError("ÐÐµ Ð·Ð°Ð´Ð°Ð½ DATABASE_URL Ð² Render")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("repeat-publisher")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()


# --------------------------------------------------
# ÐÐÐÐ ÐÐÐÐÐ«Ð¥ SUPABASE / POSTGRESQL
# --------------------------------------------------

class DBConnection:
    """ÐÐµÐ±Ð¾Ð»ÑÑÐ¾Ð¹ Ð°Ð´Ð°Ð¿ÑÐµÑ Ð´Ð»Ñ ÑÐ¾Ð²Ð¼ÐµÑÑÐ¸Ð¼Ð¾ÑÑÐ¸ Ñ Ð¿ÑÐµÐ¶Ð½Ð¸Ð¼ ÐºÐ¾Ð´Ð¾Ð¼."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        query = query.replace("?", "%s")
        cursor = self.connection.cursor(
            cursor_factory=RealDictCursor
        )
        cursor.execute(query, params)
        return cursor

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()


@contextmanager
def db_connect():
    connection = psycopg2.connect(
        DATABASE_URL,
        sslmode="require",
        connect_timeout=20
    )
    db = DBConnection(connection)

    try:
        yield db
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def utc_now():
    return datetime.now(timezone.utc)


def init_db():
    """ÐÑÐ¾Ð²ÐµÑÑÐµÑ Ð´Ð¾ÑÑÑÐ¿Ð½Ð¾ÑÑÑ Ð¸ Ð½Ð°Ð»Ð¸ÑÐ¸Ðµ Ð¿Ð¾Ð´Ð³Ð¾ÑÐ¾Ð²Ð»ÐµÐ½Ð½ÑÑ ÑÐ°Ð±Ð»Ð¸Ñ."""

    with db_connect() as conn:
        required = {
            "settings",
            "schedules",
            "publication_chains"
        }

        rows = conn.execute("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema='public'
              AND table_name IN (
                  'settings',
                  'schedules',
                  'publication_chains'
              )
        """).fetchall()

        existing = {row["table_name"] for row in rows}
        missing = required - existing

        if missing:
            raise RuntimeError(
                "Ð Supabase Ð¾ÑÑÑÑÑÑÐ²ÑÑÑ ÑÐ°Ð±Ð»Ð¸ÑÑ: "
                + ", ".join(sorted(missing))
            )

        columns = conn.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema='public'
              AND table_name='schedules'
        """).fetchall()

        schedule_columns = {
            row["column_name"] for row in columns
        }

        required_schedule_columns = {
            "id", "owner_id", "chat_id", "photo_id", "text",
            "button_text", "button_url", "interval_minutes",
            "enabled", "next_run", "created_at",
            "last_message_id",
            "button1_text", "button1_url",
            "button2_text", "button2_url",
            "button3_text", "button3_url",
            "button4_text", "button4_url"
        }

        missing_columns = (
            required_schedule_columns - schedule_columns
        )

        if missing_columns:
            raise RuntimeError(
                "Ð schedules Ð¾ÑÑÑÑÑÑÐ²ÑÑÑ ÑÑÐ¾Ð»Ð±ÑÑ: "
                + ", ".join(sorted(missing_columns))
            )

    log.info("ÐÐ¾Ð´ÐºÐ»ÑÑÐµÐ½Ð¸Ðµ Ðº Supabase ÑÑÐ¿ÐµÑÐ½Ð¾. Ð¢Ð°Ð±Ð»Ð¸ÑÑ Ð½Ð°Ð¹Ð´ÐµÐ½Ñ.")


def get_chat_for_owner(owner_id):
    key = f"owner_chat:{owner_id}"

    with db_connect() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=%s",
            (key,)
        ).fetchone()

    return int(row["value"]) if row and row["value"] else None


def save_chat_for_owner(owner_id, chat_id):
    key = f"owner_chat:{owner_id}"

    with db_connect() as conn:
        conn.execute("""
            INSERT INTO settings(key,value)
            VALUES(%s,%s)
            ON CONFLICT(key)
            DO UPDATE SET value=EXCLUDED.value
        """, (key, str(chat_id)))


def get_schedule(schedule_id, owner_id):
    with db_connect() as conn:
        return conn.execute("""
            SELECT *
            FROM schedules
            WHERE id=%s AND owner_id=%s
        """, (schedule_id, owner_id)).fetchone()


# --------------------------------------------------
# ÐÐÐÐÐÐ Ð Ð¡ÐÐ¡Ð¢ÐÐ¯ÐÐÐ¯
# --------------------------------------------------

BTN_ADD = "â ÐÐ¾Ð±Ð°Ð²Ð¸ÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ"
BTN_LIST = "ð ÐÐ¾Ð¸ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸"
BTN_REFRESH = "ð ÐÐ±Ð½Ð¾Ð²Ð¸ÑÑ"
BTN_BACK = "â¬ï¸ Ð Ð³Ð»Ð°Ð²Ð½Ð¾Ðµ Ð¼ÐµÐ½Ñ"
BTN_NO_PHOTO = "ÐÐµÐ· ÑÐ¾ÑÐ¾"
BTN_NO_BUTTON = "ÐÐµÐ· ÐºÐ½Ð¾Ð¿ÐºÐ¸"
BTN_REMOVE_PHOTO = "Ð£Ð´Ð°Ð»Ð¸ÑÑ ÑÐ¾ÑÐ¾"
BTN_REMOVE_BUTTON = "Ð£Ð±ÑÐ°ÑÑ ÐºÐ½Ð¾Ð¿ÐºÑ"

main_reply_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_ADD)],
        [
            KeyboardButton(text=BTN_LIST),
            KeyboardButton(text=BTN_REFRESH)
        ],
    ],
    resize_keyboard=True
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


def valid_url(value):
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
        )
    except Exception:
        return False


def get_buttons(row):
    return [
        (row[f"button{n}_text"], row[f"button{n}_url"])
        for n in range(1, 5)
        if row[f"button{n}_text"]
        and row[f"button{n}_url"]
    ]


def publication_keyboard(row):
    buttons = get_buttons(row)

    if not buttons:
        return None

    keyboard = []

    for i in range(0, len(buttons), 2):
        line = [
            InlineKeyboardButton(
                text=buttons[i][0],
                url=buttons[i][1]
            )
        ]

        if i + 1 < len(buttons):
            line.append(
                InlineKeyboardButton(
                    text=buttons[i + 1][0],
                    url=buttons[i + 1][1]
                )
            )

        keyboard.append(line)

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def format_schedule(row):
    state = (
        "ð¢ ÐÐºÐ»ÑÑÐµÐ½Ð°"
        if row["enabled"]
        else "â¸ ÐÐ° Ð¿Ð°ÑÐ·Ðµ"
    )

    photo = "ÐµÑÑÑ" if row["photo_id"] else "Ð½ÐµÑ"
    buttons = get_buttons(row)

    info = (
        "\n".join(
            f"{i}. {html.escape(t)}"
            for i, (t, _) in enumerate(buttons, 1)
        )
        if buttons else "ÐÐµÑ"
    )

    return (
        f"<b>ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ â{row['id']}</b>\n"
        f"Ð¡ÑÐ°ÑÑÑ: {state}\n"
        f"ÐÐ½ÑÐµÑÐ²Ð°Ð»: {row['interval_minutes']} Ð¼Ð¸Ð½.\n"
        f"Ð¤Ð¾ÑÐ¾: {photo}\n"
        f"URL-ÐºÐ½Ð¾Ð¿ÐºÐ¸:\n{info}\n\n"
        f"{html.escape(row['text'])[:700]}"
    )


def schedule_actions_keyboard(rows):
    keyboard = []

    for row in rows:
        sid = row["id"]

        keyboard.append([
            KeyboardButton(text=f"ð ÐÑÐºÑÑÑÑ â{sid}")
        ])

        keyboard.append([
            KeyboardButton(text=f"âï¸ ÐÐ·Ð¼ÐµÐ½Ð¸ÑÑ â{sid}"),
            KeyboardButton(
                text=(
                    f"â¸ ÐÐ°ÑÐ·Ð° â{sid}"
                    if row["enabled"]
                    else f"â¶ï¸ ÐÐ°Ð¿ÑÑÑÐ¸ÑÑ â{sid}"
                )
            )
        ])

        keyboard.append([
            KeyboardButton(text=f"ð Ð£Ð´Ð°Ð»Ð¸ÑÑ â{sid}")
        ])

    keyboard.append([KeyboardButton(text=BTN_BACK)])

    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True
    )


def edit_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="ð¼ Ð¤Ð¾ÑÐ¾"),
                KeyboardButton(text="ð Ð¢ÐµÐºÑÑ")
            ],
            [
                KeyboardButton(text="ð ÐÐ½Ð¾Ð¿ÐºÐ° 1"),
                KeyboardButton(text="ð ÐÐ½Ð¾Ð¿ÐºÐ° 2")
            ],
            [
                KeyboardButton(text="ð ÐÐ½Ð¾Ð¿ÐºÐ° 3"),
                KeyboardButton(text="ð ÐÐ½Ð¾Ð¿ÐºÐ° 4")
            ],
            [KeyboardButton(text="â± ÐÐ½ÑÐµÑÐ²Ð°Ð»")],
            [KeyboardButton(text=BTN_BACK)],
        ],
        resize_keyboard=True
    )


# --------------------------------------------------
# Ð¡ÐÐÐ¡ÐÐ Ð ÐÐÐÐÐÐÐÐÐÐ
# --------------------------------------------------

async def show_list(message, owner_id):
    with db_connect() as conn:
        rows = conn.execute("""
            SELECT *
            FROM schedules
            WHERE owner_id=%s
            ORDER BY id DESC
        """, (owner_id,)).fetchall()

    if not rows:
        await message.answer(
            "ð Ð£ ÑÐµÐ±Ñ Ð¿Ð¾ÐºÐ° Ð½ÐµÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¹.\n"
            "ÐÐ°Ð¶Ð¼Ð¸ Â«â ÐÐ¾Ð±Ð°Ð²Ð¸ÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸ÑÂ».",
            reply_markup=main_reply_kb
        )
        return

    await message.answer(
        f"ð Ð¢Ð²Ð¾Ð¸ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸: {len(rows)}\n\n"
        "ÐÑÐ±ÐµÑÐ¸ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ ÐºÐ½Ð¾Ð¿ÐºÐ°Ð¼Ð¸ Ð²Ð½Ð¸Ð·Ñ.",
        reply_markup=schedule_actions_keyboard(rows)
    )

    for row in rows:
        await message.answer(format_schedule(row))


async def begin_add(message, state):
    chat_id = get_chat_for_owner(message.from_user.id)

    if not chat_id:
        await message.answer(
            "Ð¡Ð½Ð°ÑÐ°Ð»Ð° Ð´Ð¾Ð±Ð°Ð²Ñ Ð±Ð¾ÑÐ° Ð² Ð³ÑÑÐ¿Ð¿Ñ Ð¸ Ð¾ÑÐ¿ÑÐ°Ð²Ñ ÑÐ°Ð¼ /bind "
            "Ð¾Ñ Ð¸Ð¼ÐµÐ½Ð¸ Ð°Ð´Ð¼Ð¸Ð½Ð¸ÑÑÑÐ°ÑÐ¾ÑÐ°.",
            reply_markup=main_reply_kb
        )
        return

    await state.clear()
    await state.update_data(chat_id=chat_id, buttons={})
    await state.set_state(AddPublication.photo)

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_NO_PHOTO)],
            [KeyboardButton(text=BTN_BACK)]
        ],
        resize_keyboard=True
    )

    await message.answer(
        "ÐÑÐ¸ÑÐ»Ð¸ ÑÐ¾ÑÐ¾ Ð´Ð»Ñ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸ Ð¸Ð»Ð¸ Ð½Ð°Ð¶Ð¼Ð¸ Â«ÐÐµÐ· ÑÐ¾ÑÐ¾Â».",
        reply_markup=kb
    )


async def prompt_add_text(message, state):
    await state.set_state(AddPublication.text)
    await message.answer(
        "Ð¢ÐµÐ¿ÐµÑÑ Ð¾ÑÐ¿ÑÐ°Ð²Ñ ÑÐµÐºÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸.",
        reply_markup=ReplyKeyboardRemove()
    )


async def prompt_add_button(message, state):
    await state.set_state(AddPublication.button_text)

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_NO_BUTTON)],
            [KeyboardButton(text=BTN_BACK)]
        ],
        resize_keyboard=True
    )

    await message.answer(
        "Ð¢ÐµÐ¿ÐµÑÑ Ð´Ð¾Ð±Ð°Ð²Ð¸Ð¼ URL-ÐºÐ½Ð¾Ð¿ÐºÐ¸.\n\n"
        "ÐÐ°Ð¿Ð¸ÑÐ¸ Ð½Ð°Ð·Ð²Ð°Ð½Ð¸Ðµ Ð¿ÐµÑÐ²Ð¾Ð¹ ÐºÐ½Ð¾Ð¿ÐºÐ¸.\n"
        "ÐÑÐ»Ð¸ ÐºÐ½Ð¾Ð¿ÐºÐ¸ Ð½Ðµ Ð½ÑÐ¶Ð½Ñ, Ð½Ð°Ð¶Ð¼Ð¸ Â«ÐÐµÐ· ÐºÐ½Ð¾Ð¿ÐºÐ¸Â».",
        reply_markup=kb
    )


async def prompt_add_interval(message, state):
    await state.set_state(AddPublication.interval)
    await message.answer(
        "Ð§ÐµÑÐµÐ· ÑÐºÐ¾Ð»ÑÐºÐ¾ Ð¼Ð¸Ð½ÑÑ Ð¿Ð¾Ð²ÑÐ¾ÑÑÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ?\n"
        "ÐÐ°Ð¿Ð¸ÑÐ¸ ÑÐ¸ÑÐ»Ð¾, Ð½Ð°Ð¿ÑÐ¸Ð¼ÐµÑ 30.",
        reply_markup=ReplyKeyboardRemove()
    )


async def ask_next_button(message, state, number):
    await state.update_data(current_button=number)
    await state.set_state(AddPublication.button_text)

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_NO_BUTTON)],
            [KeyboardButton(text=BTN_BACK)]
        ],
        resize_keyboard=True
    )

    await message.answer(
        f"ÐÐ°Ð¿Ð¸ÑÐ¸ Ð½Ð°Ð·Ð²Ð°Ð½Ð¸Ðµ ÐºÐ½Ð¾Ð¿ÐºÐ¸ â{number} "
        "Ð¸Ð»Ð¸ Ð½Ð°Ð¶Ð¼Ð¸ Â«ÐÐµÐ· ÐºÐ½Ð¾Ð¿ÐºÐ¸Â», ÑÑÐ¾Ð±Ñ Ð·Ð°ÐºÐ¾Ð½ÑÐ¸ÑÑ.",
        reply_markup=kb
    )


async def save_button_and_continue(
    message, state, number, text_value, url_value
):
    data = await state.get_data()
    buttons = data.get("buttons", {})

    buttons[str(number)] = {
        "text": text_value,
        "url": url_value
    }

    await state.update_data(buttons=buttons)

    if number < 4:
        await ask_next_button(message, state, number + 1)
    else:
        await prompt_add_interval(message, state)


@dp.message(CommandStart())
async def start_handler(message, state):
    await state.clear()

    await message.answer(
        "ÐÑÐ¸Ð²ÐµÑ! Ð­ÑÐ¾ Ð±Ð¾Ñ Ð¿Ð¾Ð²ÑÐ¾ÑÑÑÑÐ¸ÑÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¹.\n\n"
        "Ð¯ Ð¿Ð¾Ð¼Ð¾Ð³Ñ Ð¿ÑÐ±Ð»Ð¸ÐºÐ¾Ð²Ð°ÑÑ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ñ Ð² ÑÐ²Ð¾ÐµÐ¹ Ð³ÑÑÐ¿Ð¿Ðµ Ð¿Ð¾ ÑÐ°ÑÐ¿Ð¸ÑÐ°Ð½Ð¸Ñ. "
        "ÐÐ¾Ð¶Ð½Ð¾ Ð´Ð¾Ð±Ð°Ð²Ð»ÑÑÑ ÑÐ¾ÑÐ¾, ÑÐµÐºÑÑ Ð¸ Ð´Ð¾ ÑÐµÑÑÑÑÑ ÐºÐ½Ð¾Ð¿Ð¾Ðº ÑÐ¾ ÑÑÑÐ»ÐºÐ°Ð¼Ð¸.\n\n"
        "ÐÑÐ±ÐµÑÐ¸ Ð´ÐµÐ¹ÑÑÐ²Ð¸Ðµ Ð² Ð¼ÐµÐ½Ñ Ð²Ð½Ð¸Ð·Ñ.",
        reply_markup=main_reply_kb
    )


@dp.message(Command("help"))
async def help_handler(message):
    await message.answer(
        "ÐÐ¾Ð±Ð°Ð²Ñ Ð±Ð¾ÑÐ° Ð² Ð³ÑÑÐ¿Ð¿Ñ Ð¸ Ð²ÑÐ´Ð°Ð¹ ÐµÐ¼Ñ Ð½ÐµÐ¾Ð±ÑÐ¾Ð´Ð¸Ð¼ÑÐµ Ð¿ÑÐ°Ð²Ð°.\n"
        "ÐÑÐ¿ÑÐ°Ð²Ñ Ð² Ð³ÑÑÐ¿Ð¿Ðµ /bind Ð¾Ñ Ð¸Ð¼ÐµÐ½Ð¸ Ð°Ð´Ð¼Ð¸Ð½Ð¸ÑÑÑÐ°ÑÐ¾ÑÐ°.\n\n"
        "ÐÐ°ÑÐµÐ¼ Ð²ÐµÑÐ½Ð¸ÑÑ Ð² Ð»Ð¸ÑÐ½ÑÐ¹ ÑÐ°Ñ, Ð´Ð¾Ð±Ð°Ð²Ñ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð¸ Ð·Ð°Ð´Ð°Ð¹ Ð¸Ð½ÑÐµÑÐ²Ð°Ð».\n"
        "ÐÐµÑÐ²ÑÐ¹ Ð¿Ð¾ÑÑ Ð¿Ð¾ÑÐ²Ð¸ÑÑÑ ÑÐ¾Ð»ÑÐºÐ¾ Ð¿Ð¾ÑÐ»Ðµ ÑÐºÐ°Ð·Ð°Ð½Ð½Ð¾Ð³Ð¾ Ð¸Ð½ÑÐµÑÐ²Ð°Ð»Ð°.",
        reply_markup=main_reply_kb
    )


@dp.message(Command("bind"))
async def bind_handler(message):
    if message.chat.type == "private":
        await message.answer(
            "ÐÐ¾Ð¼Ð°Ð½Ð´Ñ /bind Ð½ÑÐ¶Ð½Ð¾ Ð¾ÑÐ¿ÑÐ°Ð²Ð¸ÑÑ Ð½ÐµÐ¿Ð¾ÑÑÐµÐ´ÑÑÐ²ÐµÐ½Ð½Ð¾ Ð² Ð³ÑÑÐ¿Ð¿Ðµ."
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
                "ÐÑÐ¸Ð²ÑÐ·Ð°ÑÑ Ð³ÑÑÐ¿Ð¿Ñ Ð¼Ð¾Ð¶ÐµÑ ÑÐ¾Ð»ÑÐºÐ¾ Ð°Ð´Ð¼Ð¸Ð½Ð¸ÑÑÑÐ°ÑÐ¾Ñ."
            )
            return

    except Exception:
        log.exception("ÐÑÐ¸Ð±ÐºÐ° Ð¿ÑÐ¾Ð²ÐµÑÐºÐ¸ Ð°Ð´Ð¼Ð¸Ð½Ð¸ÑÑÑÐ°ÑÐ¾ÑÐ°")
        await message.reply(
            "ÐÐµ ÑÐ´Ð°Ð»Ð¾ÑÑ Ð¿ÑÐ¾Ð²ÐµÑÐ¸ÑÑ Ð¿ÑÐ°Ð²Ð° Ð°Ð´Ð¼Ð¸Ð½Ð¸ÑÑÑÐ°ÑÐ¾ÑÐ°."
        )
        return

    save_chat_for_owner(
        message.from_user.id,
        message.chat.id
    )

    await message.reply(
        "â Ð­ÑÐ° Ð³ÑÑÐ¿Ð¿Ð° Ð¿ÑÐ¸Ð²ÑÐ·Ð°Ð½Ð° Ðº ÑÐ²Ð¾ÐµÐ¼Ñ Ð°ÐºÐºÐ°ÑÐ½ÑÑ."
    )


@dp.message(F.text == BTN_BACK)
async def back_to_menu(message, state):
    await state.clear()
    await message.answer(
        "ÐÐ»Ð°Ð²Ð½Ð¾Ðµ Ð¼ÐµÐ½Ñ.",
        reply_markup=main_reply_kb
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
        "ÐÐµÐ½Ñ Ð¾Ð±Ð½Ð¾Ð²Ð»ÐµÐ½Ð¾.",
        reply_markup=main_reply_kb
    )


@dp.message(AddPublication.photo, F.photo)
async def add_photo(message, state):
    await state.update_data(
        photo_id=message.photo[-1].file_id
    )
    await prompt_add_text(message, state)


@dp.message(AddPublication.photo, F.text == BTN_NO_PHOTO)
async def add_no_photo(message, state):
    await state.update_data(photo_id=None)
    await prompt_add_text(message, state)


@dp.message(AddPublication.photo)
async def add_photo_invalid(message):
    await message.answer(
        "ÐÑÐ¸ÑÐ»Ð¸ ÑÐ¾ÑÐ¾Ð³ÑÐ°ÑÐ¸Ñ Ð¸Ð»Ð¸ Ð½Ð°Ð¶Ð¼Ð¸ Â«ÐÐµÐ· ÑÐ¾ÑÐ¾Â»."
    )


@dp.message(AddPublication.text, F.text)
async def add_text(message, state):
    value = message.text.strip()
    data = await state.get_data()

    if not value:
        await message.answer("Ð¢ÐµÐºÑÑ Ð½Ðµ Ð´Ð¾Ð»Ð¶ÐµÐ½ Ð±ÑÑÑ Ð¿ÑÑÑÑÐ¼.")
        return

    if data.get("photo_id") and len(value) > 900:
        await message.answer(
            "ÐÐ»Ñ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸ Ñ ÑÐ¾ÑÐ¾ ÑÐµÐºÑÑ Ð´Ð¾Ð»Ð¶ÐµÐ½ Ð±ÑÑÑ "
            "Ð½Ðµ Ð´Ð»Ð¸Ð½Ð½ÐµÐµ 900 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð²."
        )
        return

    if len(value) > 3900:
        await message.answer("ÐÐ°ÐºÑÐ¸Ð¼ÑÐ¼ 3900 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð².")
        return

    await state.update_data(text=value)
    await prompt_add_button(message, state)


@dp.message(AddPublication.button_text, F.text == BTN_NO_BUTTON)
async def add_no_button(message, state):
    await prompt_add_interval(message, state)


@dp.message(AddPublication.button_text, F.text)
async def add_button_text(message, state):
    value = message.text.strip()

    if not value or len(value) > 60:
        await message.answer(
            "ÐÐ°Ð·Ð²Ð°Ð½Ð¸Ðµ ÐºÐ½Ð¾Ð¿ÐºÐ¸ Ð´Ð¾Ð»Ð¶Ð½Ð¾ ÑÐ¾Ð´ÐµÑÐ¶Ð°ÑÑ Ð¾Ñ 1 Ð´Ð¾ 60 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð²."
        )
        return

    data = await state.get_data()
    number = int(data.get("current_button", 1))

    await state.update_data(
        pending_button_text=value,
        current_button=number
    )

    await state.set_state(AddPublication.button_url)

    await message.answer(
        f"Ð¢ÐµÐ¿ÐµÑÑ Ð¾ÑÐ¿ÑÐ°Ð²Ñ ÑÑÑÐ»ÐºÑ Ð´Ð»Ñ ÐºÐ½Ð¾Ð¿ÐºÐ¸ â{number}.\n"
        "ÐÐ½Ð° Ð´Ð¾Ð»Ð¶Ð½Ð° Ð½Ð°ÑÐ¸Ð½Ð°ÑÑÑÑ Ñ https:// Ð¸Ð»Ð¸ http://.",
        reply_markup=ReplyKeyboardRemove()
    )


@dp.message(AddPublication.button_url, F.text)
async def add_button_url(message, state):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer(
            "ÐÑÐ¿ÑÐ°Ð²Ñ Ð¿Ð¾Ð»Ð½ÑÐ¹ Ð°Ð´ÑÐµÑ, Ð½Ð°ÑÐ¸Ð½Ð°ÑÑÐ¸Ð¹ÑÑ Ñ https:// Ð¸Ð»Ð¸ http://."
        )
        return

    data = await state.get_data()
    number = int(data.get("current_button", 1))

    await save_button_and_continue(
        message,
        state,
        number,
        data.get("pending_button_text"),
        value
    )


@dp.message(AddPublication.interval, F.text)
async def add_interval(message, state):
    try:
        minutes = int(message.text.strip())
        if not 1 <= minutes <= 525600:
            raise ValueError
    except ValueError:
        await message.answer(
            "ÐÐ²ÐµÐ´Ð¸ ÑÐµÐ»Ð¾Ðµ ÑÐ¸ÑÐ»Ð¾ Ð¼Ð¸Ð½ÑÑ Ð¾Ñ 1 Ð´Ð¾ 525600."
        )
        return

    data = await state.get_data()
    buttons = data.get("buttons", {})
    now = utc_now()
    due = now + timedelta(minutes=minutes)

    values = []

    for n in range(1, 5):
        item = buttons.get(str(n), {})
        values.extend([
            item.get("text"),
            item.get("url")
        ])

    with db_connect() as conn:
        result = conn.execute("""
            INSERT INTO schedules(
                owner_id,chat_id,photo_id,text,
                button_text,button_url,interval_minutes,
                enabled,next_run,created_at,last_message_id,
                button1_text,button1_url,
                button2_text,button2_url,
                button3_text,button3_url,
                button4_text,button4_url
            )
            VALUES(
                %s,%s,%s,%s,%s,%s,%s,
                TRUE,%s,%s,NULL,
                %s,%s,%s,%s,%s,%s,%s,%s
            )
            RETURNING id
        """, (
            message.from_user.id,
            data["chat_id"],
            data.get("photo_id"),
            data["text"],
            values[0],
            values[1],
            minutes,
            due,
            now,
            *values
        ))

        schedule_id = result.fetchone()["id"]

        conn.execute("""
            INSERT INTO publication_chains(
                chat_id,owner_id,current_message_id,
                next_schedule_id,next_run,pending_delete_id,
                last_message_id,updated_at
            )
            VALUES(%s,%s,NULL,%s,%s,NULL,NULL,NOW())
            ON CONFLICT(chat_id) DO NOTHING
        """, (
            data["chat_id"],
            message.from_user.id,
            schedule_id,
            due
        ))

    await state.clear()

    count = sum(
        1 for i in range(0, 8, 2)
        if values[i] and values[i + 1]
    )

    await message.answer(
        f"â ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð´Ð¾Ð±Ð°Ð²Ð»ÐµÐ½Ð°!\n"
        f"ÐÐ¾Ð»Ð¸ÑÐµÑÑÐ²Ð¾ URL-ÐºÐ½Ð¾Ð¿Ð¾Ðº: {count}\n"
        f"ÐÐµÑÐ²ÑÐ¹ Ð¿Ð¾ÑÑ Ð±ÑÐ´ÐµÑ Ð¾ÑÐ¿ÑÐ°Ð²Ð»ÐµÐ½ ÑÐµÑÐµÐ· {minutes} Ð¼Ð¸Ð½.",
        reply_markup=main_reply_kb
    )


# --------------------------------------------------
# ÐÐ¢ÐÐ Ð«Ð¢ÐÐ, ÐÐÐ£ÐÐ, ÐÐÐÐÐÐÐÐÐÐÐÐÐ, Ð£ÐÐÐÐÐÐÐ
# --------------------------------------------------

@dp.message(F.text.startswith("ð ÐÑÐºÑÑÑÑ â"))
async def open_schedule(message):
    try:
        sid = int(message.text.split("â", 1)[1])
    except ValueError:
        return

    row = get_schedule(sid, message.from_user.id)

    if not row:
        await message.answer("ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð°.")
        return

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=f"âï¸ ÐÐ·Ð¼ÐµÐ½Ð¸ÑÑ â{sid}"),
                KeyboardButton(
                    text=(
                        f"â¸ ÐÐ°ÑÐ·Ð° â{sid}"
                        if row["enabled"]
                        else f"â¶ï¸ ÐÐ°Ð¿ÑÑÑÐ¸ÑÑ â{sid}"
                    )
                )
            ],
            [KeyboardButton(text=f"ð Ð£Ð´Ð°Ð»Ð¸ÑÑ â{sid}")],
            [KeyboardButton(text=BTN_LIST)],
            [KeyboardButton(text=BTN_BACK)],
        ],
        resize_keyboard=True
    )

    await message.answer(
        format_schedule(row),
        reply_markup=kb
    )


@dp.message(F.text.startswith("â¸ ÐÐ°ÑÐ·Ð° â"))
async def pause_schedule(message):
    try:
        sid = int(message.text.split("â", 1)[1])
    except ValueError:
        return

    with db_connect() as conn:
        cur = conn.execute("""
            UPDATE schedules
            SET enabled=FALSE
            WHERE id=%s AND owner_id=%s
        """, (sid, message.from_user.id))

        changed = cur.rowcount

    await message.answer(
        (
            f"â¸ ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ â{sid} Ð¿Ð¾ÑÑÐ°Ð²Ð»ÐµÐ½Ð° Ð½Ð° Ð¿Ð°ÑÐ·Ñ."
            if changed
            else "ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð°."
        ),
        reply_markup=main_reply_kb if changed else None
    )


@dp.message(F.text.startswith("â¶ï¸ ÐÐ°Ð¿ÑÑÑÐ¸ÑÑ â"))
async def resume_schedule(message):
    try:
        sid = int(message.text.split("â", 1)[1])
    except ValueError:
        return

    with db_connect() as conn:
        row = conn.execute("""
            SELECT chat_id,interval_minutes
            FROM schedules
            WHERE id=%s AND owner_id=%s
        """, (sid, message.from_user.id)).fetchone()

        if row:
            due = utc_now() + timedelta(
                minutes=row["interval_minutes"]
            )

            conn.execute("""
                UPDATE schedules
                SET enabled=TRUE,next_run=%s
                WHERE id=%s AND owner_id=%s
            """, (due, sid, message.from_user.id))

            chain = conn.execute("""
                SELECT next_schedule_id
                FROM publication_chains
                WHERE chat_id=%s
            """, (row["chat_id"],)).fetchone()

            if not chain or chain["next_schedule_id"] is None:
                conn.execute("""
                    INSERT INTO publication_chains(
                        chat_id,owner_id,current_message_id,
                        next_schedule_id,next_run,pending_delete_id,
                        last_message_id,updated_at
                    )
                    VALUES(%s,%s,NULL,%s,%s,NULL,NULL,NOW())
                    ON CONFLICT(chat_id) DO UPDATE SET
                        next_schedule_id=EXCLUDED.next_schedule_id,
                        next_run=EXCLUDED.next_run,
                        owner_id=EXCLUDED.owner_id,
                        updated_at=NOW()
                """, (
                    row["chat_id"],
                    message.from_user.id,
                    sid,
                    due
                ))

    if row:
        await message.answer(
            f"â¶ï¸ ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ â{sid} Ð²Ð¾Ð·Ð¾Ð±Ð½Ð¾Ð²Ð»ÐµÐ½Ð°.\n"
            f"Ð¡Ð»ÐµÐ´ÑÑÑÐ°Ñ Ð¾ÑÐ¿ÑÐ°Ð²ÐºÐ° ÑÐµÑÐµÐ· {row['interval_minutes']} Ð¼Ð¸Ð½.",
            reply_markup=main_reply_kb
        )
    else:
        await message.answer("ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð°.")


@dp.message(F.text.startswith("ð Ð£Ð´Ð°Ð»Ð¸ÑÑ â"))
async def delete_schedule(message):
    try:
        sid = int(message.text.split("â", 1)[1])
    except ValueError:
        return

    with db_connect() as conn:
        row = conn.execute("""
            SELECT chat_id
            FROM schedules
            WHERE id=%s AND owner_id=%s
        """, (sid, message.from_user.id)).fetchone()

        cur = conn.execute("""
            DELETE FROM schedules
            WHERE id=%s AND owner_id=%s
        """, (sid, message.from_user.id))

        if row:
            chain = conn.execute("""
                SELECT next_schedule_id
                FROM publication_chains
                WHERE chat_id=%s
            """, (row["chat_id"],)).fetchone()

            if chain and chain["next_schedule_id"] == sid:
                nxt = conn.execute("""
                    SELECT id,next_run
                    FROM schedules
                    WHERE chat_id=%s AND enabled=TRUE
                    ORDER BY id ASC
                    LIMIT 1
                """, (row["chat_id"],)).fetchone()

                if nxt:
                    conn.execute("""
                        UPDATE publication_chains
                        SET next_schedule_id=%s,
                            next_run=%s,
                            updated_at=NOW()
                        WHERE chat_id=%s
                    """, (
                        nxt["id"],
                        utc_now(),
                        row["chat_id"]
                    ))
                else:
                    conn.execute("""
                        UPDATE publication_chains
                        SET next_schedule_id=NULL,
                            updated_at=NOW()
                        WHERE chat_id=%s
                    """, (row["chat_id"],))

        changed = cur.rowcount

    if changed:
        await message.answer(
            f"ð ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ â{sid} ÑÐ´Ð°Ð»ÐµÐ½Ð° Ð¸Ð· ÑÐ°ÑÐ¿Ð¸ÑÐ°Ð½Ð¸Ñ.\n"
            "Ð£Ð¶Ðµ Ð¾ÑÐ¿ÑÐ°Ð²Ð»ÐµÐ½Ð½Ð¾Ðµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ Ð² Ð³ÑÑÐ¿Ð¿Ðµ Ð½Ðµ ÑÐ´Ð°Ð»ÑÐ»Ð¾ÑÑ.",
            reply_markup=main_reply_kb
        )
    else:
        await message.answer("ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð°.")


# --------------------------------------------------
# Ð ÐÐÐÐÐ¢ÐÐ ÐÐÐÐÐÐ
# --------------------------------------------------

@dp.message(F.text.startswith("âï¸ ÐÐ·Ð¼ÐµÐ½Ð¸ÑÑ â"))
async def edit_menu(message, state):
    try:
        sid = int(message.text.split("â", 1)[1])
    except ValueError:
        return

    if not get_schedule(sid, message.from_user.id):
        await message.answer("ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð°.")
        return

    await state.clear()
    await state.update_data(edit_id=sid)

    await message.answer(
        f"Ð§ÑÐ¾ Ð¸Ð·Ð¼ÐµÐ½Ð¸ÑÑ Ð² Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸ â{sid}?",
        reply_markup=edit_keyboard()
    )


async def start_edit_field(message, state, field):
    data = await state.get_data()
    sid = data.get("edit_id")

    if not sid:
        await message.answer("Ð¡Ð½Ð°ÑÐ°Ð»Ð° Ð²ÑÐ±ÐµÑÐ¸ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ.")
        return

    row = get_schedule(sid, message.from_user.id)

    if not row:
        await state.clear()
        await message.answer("ÐÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð°.")
        return

    prompts = {
        "photo": (
            EditPublication.photo,
            "ÐÑÐ¸ÑÐ»Ð¸ Ð½Ð¾Ð²Ð¾Ðµ ÑÐ¾ÑÐ¾ Ð¸Ð»Ð¸ Ð½Ð°Ð¶Ð¼Ð¸ Â«Ð£Ð´Ð°Ð»Ð¸ÑÑ ÑÐ¾ÑÐ¾Â».",
            ReplyKeyboardMarkup(
                keyboard=[
                    [KeyboardButton(text=BTN_REMOVE_PHOTO)],
                    [KeyboardButton(text=BTN_BACK)]
                ],
                resize_keyboard=True
            )
        ),
        "text": (
            EditPublication.text,
            "ÐÑÐ¿ÑÐ°Ð²Ñ Ð½Ð¾Ð²ÑÐ¹ ÑÐµÐºÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸.",
            ReplyKeyboardRemove()
        ),
        "interval": (
            EditPublication.interval,
            "ÐÑÐ¿ÑÐ°Ð²Ñ Ð½Ð¾Ð²ÑÐ¹ Ð¸Ð½ÑÐµÑÐ²Ð°Ð» Ð² Ð¼Ð¸Ð½ÑÑÐ°Ñ.",
            ReplyKeyboardRemove()
        ),
    }

    if field in prompts:
        st, prompt, kb = prompts[field]
        await state.set_state(st)
        await message.answer(prompt, reply_markup=kb)
        return

    n = int(field.replace("button", ""))
    await state.update_data(edit_button_number=n)
    await state.set_state(EditPublication.button_text)

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_REMOVE_BUTTON)],
            [KeyboardButton(text=BTN_BACK)]
        ],
        resize_keyboard=True
    )

    await message.answer(
        f"ÐÐ½Ð¾Ð¿ÐºÐ° â{n}.\n"
        "ÐÑÐ¿ÑÐ°Ð²Ñ Ð½Ð¾Ð²Ð¾Ðµ Ð½Ð°Ð·Ð²Ð°Ð½Ð¸Ðµ Ð¸Ð»Ð¸ Ð½Ð°Ð¶Ð¼Ð¸ Â«Ð£Ð±ÑÐ°ÑÑ ÐºÐ½Ð¾Ð¿ÐºÑÂ».",
        reply_markup=kb
    )


@dp.message(F.text == "ð¼ Ð¤Ð¾ÑÐ¾")
async def edit_photo_start(message, state):
    await start_edit_field(message, state, "photo")


@dp.message(F.text == "ð Ð¢ÐµÐºÑÑ")
async def edit_text_start(message, state):
    await start_edit_field(message, state, "text")


@dp.message(F.text == "â± ÐÐ½ÑÐµÑÐ²Ð°Ð»")
async def edit_interval_start(message, state):
    await start_edit_field(message, state, "interval")


@dp.message(F.text == "ð ÐÐ½Ð¾Ð¿ÐºÐ° 1")
async def edit_button1_start(message, state):
    await start_edit_field(message, state, "button1")


@dp.message(F.text == "ð ÐÐ½Ð¾Ð¿ÐºÐ° 2")
async def edit_button2_start(message, state):
    await start_edit_field(message, state, "button2")


@dp.message(F.text == "ð ÐÐ½Ð¾Ð¿ÐºÐ° 3")
async def edit_button3_start(message, state):
    await start_edit_field(message, state, "button3")


@dp.message(F.text == "ð ÐÐ½Ð¾Ð¿ÐºÐ° 4")
async def edit_button4_start(message, state):
    await start_edit_field(message, state, "button4")


async def save_edit(message, state, column, value):
    data = await state.get_data()
    sid = data.get("edit_id")

    allowed = {"photo_id", "text"} | {
        f"button{n}_{s}"
        for n in range(1, 5)
        for s in ("text", "url")
    }

    if not sid or column not in allowed:
        await state.clear()
        return

    with db_connect() as conn:
        conn.execute(
            f"""
            UPDATE schedules
            SET {column}=%s
            WHERE id=%s AND owner_id=%s
            """,
            (value, sid, message.from_user.id)
        )

    await state.clear()

    await message.answer(
        "â ÐÐ·Ð¼ÐµÐ½ÐµÐ½Ð¸Ñ ÑÐ¾ÑÑÐ°Ð½ÐµÐ½Ñ.",
        reply_markup=main_reply_kb
    )

    row = get_schedule(sid, message.from_user.id)

    if row:
        await message.answer(format_schedule(row))


@dp.message(EditPublication.photo, F.photo)
async def edit_photo(message, state):
    data = await state.get_data()
    row = get_schedule(
        data.get("edit_id", -1),
        message.from_user.id
    )

    if row and len(row["text"]) > 900:
        await message.answer(
            "Ð¡Ð½Ð°ÑÐ°Ð»Ð° ÑÐ¾ÐºÑÐ°ÑÐ¸ ÑÐµÐºÑÑ Ð´Ð¾ 900 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð² Ð¸Ð»Ð¸ Ð¼ÐµÐ½ÑÑÐµ."
        )
        return

    await save_edit(
        message,
        state,
        "photo_id",
        message.photo[-1].file_id
    )


@dp.message(EditPublication.photo, F.text == BTN_REMOVE_PHOTO)
async def edit_remove_photo(message, state):
    await save_edit(message, state, "photo_id", None)


@dp.message(EditPublication.photo)
async def edit_photo_invalid(message):
    await message.answer(
        "ÐÑÐ¸ÑÐ»Ð¸ ÑÐ¾ÑÐ¾Ð³ÑÐ°ÑÐ¸Ñ Ð¸Ð»Ð¸ Ð½Ð°Ð¶Ð¼Ð¸ Â«Ð£Ð´Ð°Ð»Ð¸ÑÑ ÑÐ¾ÑÐ¾Â»."
    )


@dp.message(EditPublication.text, F.text)
async def edit_text(message, state):
    value = message.text.strip()
    data = await state.get_data()

    row = get_schedule(
        data.get("edit_id", -1),
        message.from_user.id
    )

    if not value:
        await message.answer("Ð¢ÐµÐºÑÑ Ð½Ðµ Ð´Ð¾Ð»Ð¶ÐµÐ½ Ð±ÑÑÑ Ð¿ÑÑÑÑÐ¼.")
        return

    if row and row["photo_id"] and len(value) > 900:
        await message.answer(
            "ÐÐ»Ñ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸ Ñ ÑÐ¾ÑÐ¾ ÑÐµÐºÑÑ Ð´Ð¾Ð»Ð¶ÐµÐ½ Ð±ÑÑÑ Ð½Ðµ Ð´Ð»Ð¸Ð½Ð½ÐµÐµ 900 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð²."
        )
        return

    if len(value) > 3900:
        await message.answer("ÐÐ°ÐºÑÐ¸Ð¼ÑÐ¼ 3900 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð².")
        return

    await save_edit(message, state, "text", value)


@dp.message(EditPublication.button_text, F.text == BTN_REMOVE_BUTTON)
async def edit_remove_button(message, state):
    data = await state.get_data()
    n = int(data.get("edit_button_number", 1))
    sid = data.get("edit_id")

    if sid:
        with db_connect() as conn:
            conn.execute(
                f"""
                UPDATE schedules
                SET button{n}_text=NULL,button{n}_url=NULL
                WHERE id=%s AND owner_id=%s
                """,
                (sid, message.from_user.id)
            )

    await state.clear()

    await message.answer(
        f"â ÐÐ½Ð¾Ð¿ÐºÐ° â{n} ÑÐ´Ð°Ð»ÐµÐ½Ð°.",
        reply_markup=main_reply_kb
    )


@dp.message(EditPublication.button_text, F.text)
async def edit_button_text(message, state):
    value = message.text.strip()

    if not value or len(value) > 60:
        await message.answer(
            "ÐÐ°Ð·Ð²Ð°Ð½Ð¸Ðµ Ð´Ð¾Ð»Ð¶Ð½Ð¾ ÑÐ¾Ð´ÐµÑÐ¶Ð°ÑÑ Ð¾Ñ 1 Ð´Ð¾ 60 ÑÐ¸Ð¼Ð²Ð¾Ð»Ð¾Ð²."
        )
        return

    data = await state.get_data()
    n = int(data.get("edit_button_number", 1))

    await state.update_data(pending_button_text=value)
    await state.set_state(EditPublication.button_url)

    await message.answer(
        f"ÐÑÐ¿ÑÐ°Ð²Ñ Ð½Ð¾Ð²ÑÑ ÑÑÑÐ»ÐºÑ Ð´Ð»Ñ ÐºÐ½Ð¾Ð¿ÐºÐ¸ â{n}.",
        reply_markup=ReplyKeyboardRemove()
    )


@dp.message(EditPublication.button_url, F.text)
async def edit_button_url(message, state):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer(
            "Ð¡ÑÑÐ»ÐºÐ° Ð´Ð¾Ð»Ð¶Ð½Ð° Ð½Ð°ÑÐ¸Ð½Ð°ÑÑÑÑ Ñ http:// Ð¸Ð»Ð¸ https://."
        )
        return

    data = await state.get_data()
    n = int(data.get("edit_button_number", 1))
    sid = data.get("edit_id")

    if not sid:
        await state.clear()
        return

    with db_connect() as conn:
        conn.execute(
            f"""
            UPDATE schedules
            SET button{n}_text=%s,button{n}_url=%s
            WHERE id=%s AND owner_id=%s
            """,
            (
                data.get("pending_button_text"),
                value,
                sid,
                message.from_user.id
            )
        )

    await state.clear()

    await message.answer(
        "â ÐÐ·Ð¼ÐµÐ½ÐµÐ½Ð¸Ñ ÑÐ¾ÑÑÐ°Ð½ÐµÐ½Ñ.",
        reply_markup=main_reply_kb
    )

    row = get_schedule(sid, message.from_user.id)

    if row:
        await message.answer(format_schedule(row))


@dp.message(EditPublication.interval, F.text)
async def edit_interval(message, state):
    try:
        minutes = int(message.text.strip())
        if not 1 <= minutes <= 525600:
            raise ValueError
    except ValueError:
        await message.answer(
            "ÐÐ²ÐµÐ´Ð¸ ÑÐµÐ»Ð¾Ðµ ÑÐ¸ÑÐ»Ð¾ Ð¾Ñ 1 Ð´Ð¾ 525600 Ð¼Ð¸Ð½ÑÑ."
        )
        return

    data = await state.get_data()
    sid = data.get("edit_id")

    if not sid:
        await state.clear()
        return

    due = utc_now() + timedelta(minutes=minutes)

    with db_connect() as conn:
        row = conn.execute("""
            SELECT chat_id
            FROM schedules
            WHERE id=%s AND owner_id=%s
        """, (sid, message.from_user.id)).fetchone()

        conn.execute("""
            UPDATE schedules
            SET interval_minutes=%s,next_run=%s
            WHERE id=%s AND owner_id=%s
        """, (minutes, due, sid, message.from_user.id))

        if row:
            chain = conn.execute("""
                SELECT next_schedule_id
                FROM publication_chains
                WHERE chat_id=%s
            """, (row["chat_id"],)).fetchone()

            if chain and chain["next_schedule_id"] == sid:
                conn.execute("""
                    UPDATE publication_chains
                    SET next_run=%s,updated_at=NOW()
                    WHERE chat_id=%s
                """, (due, row["chat_id"]))

    await state.clear()

    await message.answer(
        "â ÐÐ½ÑÐµÑÐ²Ð°Ð» Ð¸Ð·Ð¼ÐµÐ½ÑÐ½.",
        reply_markup=main_reply_kb
    )

    row = get_schedule(sid, message.from_user.id)

    if row:
        await message.answer(format_schedule(row))


# --------------------------------------------------
# ÐÐ£ÐÐÐÐÐÐ¦ÐÐ¯ Ð Ð£ÐÐÐÐÐÐÐ Ð¡Ð¢ÐÐ Ð«Ð¥ Ð¡ÐÐÐÐ©ÐÐÐÐ
# --------------------------------------------------

async def send_publication(row):
    text_value = html.escape(row["text"])
    ad_html = (
        f'<a href="{AD_URL}">{html.escape(AD_TEXT)}</a>'
    )
    full_text = f"{text_value}\n\n{ad_html}"
    markup = publication_keyboard(row)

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
            "ÐÐµ ÑÐ´Ð°Ð»Ð¾ÑÑ Ð¾ÑÐ¿ÑÐ°Ð²Ð¸ÑÑ ÑÐ²ÐµÐ´Ð¾Ð¼Ð»ÐµÐ½Ð¸Ðµ Ð²Ð»Ð°Ð´ÐµÐ»ÑÑÑ %s",
            owner_id
        )


async def try_delete_message(
    chat_id, message_id, owner_id=None, schedule_id=None
):
    """
    Ð£Ð´Ð°Ð»ÑÐµÑ ÑÑÐ°ÑÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ.

    ÐÑÐ»Ð¸ Telegram Ð¾ÑÐ²ÐµÑÐ°ÐµÑ, ÑÑÐ¾ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ Ð½Ðµ Ð½Ð°Ð¹Ð´ÐµÐ½Ð¾, ÑÑÐ¸ÑÐ°ÐµÐ¼ ÑÑÐ¾
    ÑÑÐ¿ÐµÑÐ½ÑÐ¼ ÑÐ´Ð°Ð»ÐµÐ½Ð¸ÐµÐ¼: ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ ÑÐ¶Ðµ Ð¾ÑÑÑÑÑÑÐ²ÑÐµÑ Ð² Ð³ÑÑÐ¿Ð¿Ðµ, Ð¿Ð¾ÑÑÐ¾Ð¼Ñ
    Ð¿Ð¾Ð²ÑÐ¾ÑÑÑÑ ÑÐ´Ð°Ð»ÐµÐ½Ð¸Ðµ Ð¸ Ð±Ð»Ð¾ÐºÐ¸ÑÐ¾Ð²Ð°ÑÑ ÑÐ¾ÑÐ°ÑÐ¸Ñ Ð½Ðµ Ð½ÑÐ¶Ð½Ð¾.
    """
    if not message_id:
        return True

    try:
        await bot.delete_message(
            chat_id=chat_id,
            message_id=int(message_id)
        )

        log.info(
            "Ð£Ð´Ð°Ð»ÐµÐ½Ð¾ ÑÑÐ°ÑÐ¾Ðµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ: chat_id=%s message_id=%s",
            chat_id,
            message_id
        )
        return True

    except TelegramBadRequest as exc:
        error_text = str(exc).lower()

        if (
            "message to delete not found" in error_text
            or "message not found" in error_text
        ):
            log.warning(
                "Ð¡ÑÐ°ÑÐ¾Ðµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ ÑÐ¶Ðµ Ð¾ÑÑÑÑÑÑÐ²ÑÐµÑ: "
                "chat_id=%s message_id=%s. ÐÑÐ¾Ð´Ð¾Ð»Ð¶Ð°ÐµÐ¼ ÑÐ¾ÑÐ°ÑÐ¸Ñ.",
                chat_id,
                message_id
            )
            return True

        log.error(
            "Telegram Ð¾ÑÐºÐ»Ð¾Ð½Ð¸Ð» ÑÐ´Ð°Ð»ÐµÐ½Ð¸Ðµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ñ %s Ð² ÑÐ°ÑÐµ %s: %s",
            message_id,
            chat_id,
            exc
        )

        if owner_id:
            await notify_owner(
                owner_id,
                "â ï¸ ÐÐµ ÑÐ´Ð°Ð»Ð¾ÑÑ ÑÐ´Ð°Ð»Ð¸ÑÑ Ð¿ÑÐµÐ´ÑÐ´ÑÑÐµÐµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸.\n"
                f"ÐÑÐ¸ÑÐ¸Ð½Ð°: {str(exc)[:800]}"
            )

        return False

    except TelegramAPIError as exc:
        log.error(
            "ÐÑÐ¸Ð±ÐºÐ° Telegram Ð¿ÑÐ¸ ÑÐ´Ð°Ð»ÐµÐ½Ð¸Ð¸ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ñ %s Ð² ÑÐ°ÑÐµ %s: %s",
            message_id,
            chat_id,
            exc
        )

        if owner_id:
            await notify_owner(
                owner_id,
                "â ï¸ ÐÐµ ÑÐ´Ð°Ð»Ð¾ÑÑ ÑÐ´Ð°Ð»Ð¸ÑÑ Ð¿ÑÐµÐ´ÑÐ´ÑÑÐµÐµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸.\n"
                f"ÐÑÐ¸ÑÐ¸Ð½Ð°: {str(exc)[:800]}"
            )

        return False

    except Exception as exc:
        log.exception(
            "ÐÐµÐ¾Ð¶Ð¸Ð´Ð°Ð½Ð½Ð°Ñ Ð¾ÑÐ¸Ð±ÐºÐ° ÑÐ´Ð°Ð»ÐµÐ½Ð¸Ñ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ñ %s Ð² ÑÐ°ÑÐµ %s",
            message_id,
            chat_id
        )

        if owner_id:
            await notify_owner(
                owner_id,
                "â ï¸ ÐÑÐ¸Ð±ÐºÐ° ÑÐ´Ð°Ð»ÐµÐ½Ð¸Ñ Ð¿ÑÐµÐ´ÑÐ´ÑÑÐµÐ³Ð¾ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ñ: "
                f"{str(exc)[:800]}"
            )

        return False


async def publish_one(row, chain):
    schedule_id = row["id"]
    chat_id = row["chat_id"]
    owner_id = row["owner_id"]

    old_message_id = (
        chain["current_message_id"]
        or chain["last_message_id"]
    )

    # ÐÑÐ¿ÑÐ°Ð²Ð»ÑÐµÐ¼ Ð½Ð¾Ð²ÑÑ Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ñ.
    new_message_id = await send_publication(row)

    log.info(
        "Ð Ð°ÑÐ¿Ð¸ÑÐ°Ð½Ð¸Ðµ %s: Ð¾Ð¿ÑÐ±Ð»Ð¸ÐºÐ¾Ð²Ð°Ð½Ð¾ Ð½Ð¾Ð²Ð¾Ðµ ÑÐ¾Ð¾Ð±ÑÐµÐ½Ð¸Ðµ %s",
        schedule_id,
        new_message_id
    )

    deleted = True

    if old_message_id and int(old_message_id) != int(new_message_id):
        deleted = await try_delete_message(
            chat_id,
            old_message_id,
            owner_id,
            schedule_id
        )

    delay = int(row["interval_minutes"])
    due = utc_now() + timedelta(minutes=delay)

    with db_connect() as conn:
        nxt = conn.execute("""
            SELECT id
            FROM schedules
            WHERE chat_id=%s
              AND enabled=TRUE
              AND id>%s
            ORDER BY id ASC
            LIMIT 1
        """, (chat_id, schedule_id)).fetchone()

        if not nxt:
            nxt = conn.execute("""
                SELECT id
                FROM schedules
                WHERE chat_id=%s AND enabled=TRUE
                ORDER BY id ASC
                LIMIT 1
            """, (chat_id,)).fetchone()

        next_id = nxt["id"] if nxt else None

        conn.execute("""
            UPDATE schedules
            SET last_message_id=%s
            WHERE id=%s
        """, (new_message_id, schedule_id))

        conn.execute("""
            UPDATE publication_chains
            SET owner_id=%s,
                current_message_id=%s,
                last_message_id=%s,
                next_schedule_id=%s,
                next_run=%s,
                pending_delete_id=%s,
                updated_at=NOW()
            WHERE chat_id=%s
        """, (
            owner_id,
            new_message_id,
            new_message_id,
            next_id,
            due,
            None if deleted else old_message_id,
            chat_id
        ))

    log.info(
        "Ð¦ÐµÐ¿Ð¾ÑÐºÐ° ÑÐ°ÑÐ° %s: ÑÐ»ÐµÐ´ÑÑÑÐµÐµ ÑÐ°ÑÐ¿Ð¸ÑÐ°Ð½Ð¸Ðµ=%s, ÑÐµÑÐµÐ· %s Ð¼Ð¸Ð½.",
        chat_id,
        next_id,
        delay
    )


# --------------------------------------------------
# ÐÐÐ¡Ð¡Ð¢ÐÐÐÐÐÐÐÐÐ Ð¦ÐÐÐÐ§ÐÐ ÐÐÐ¡ÐÐ ÐÐÐ ÐÐÐÐÐ£Ð¡ÐÐ
# --------------------------------------------------

async def initialize_chains():
    with db_connect() as conn:
        chats = conn.execute("""
            SELECT DISTINCT chat_id,owner_id
            FROM schedules
            WHERE enabled=TRUE
        """).fetchall()

        for chat in chats:
            exists = conn.execute("""
                SELECT 1
                FROM publication_chains
                WHERE chat_id=%s
            """, (chat["chat_id"],)).fetchone()

            if exists:
                continue

            first = conn.execute("""
                SELECT id,next_run
                FROM schedules
                WHERE chat_id=%s AND enabled=TRUE
                ORDER BY id ASC
                LIMIT 1
            """, (chat["chat_id"],)).fetchone()

            if not first:
                continue

            previous = conn.execute("""
                SELECT last_message_id
                FROM schedules
                WHERE chat_id=%s
                  AND last_message_id IS NOT NULL
                ORDER BY next_run DESC
                LIMIT 1
            """, (chat["chat_id"],)).fetchone()

            previous_id = (
                previous["last_message_id"]
                if previous else None
            )

            conn.execute("""
                INSERT INTO publication_chains(
                    chat_id,owner_id,current_message_id,
                    next_schedule_id,next_run,pending_delete_id,
                    last_message_id,updated_at
                )
                VALUES(%s,%s,%s,%s,%s,NULL,%s,NOW())
                ON CONFLICT(chat_id) DO NOTHING
            """, (
                chat["chat_id"],
                chat["owner_id"],
                previous_id,
                first["id"],
                first["next_run"],
                previous_id
            ))


async def scheduler():
    await initialize_chains()

    while True:
        try:
            now = utc_now()

            with db_connect() as conn:
                chains = conn.execute("""
                    SELECT *
                    FROM publication_chains
                    WHERE next_schedule_id IS NOT NULL
                      AND next_run<=%s
                    ORDER BY next_run ASC
                    LIMIT 50
                """, (now,)).fetchall()

            for chain in chains:
                chat_id = chain["chat_id"]
                owner_id = chain["owner_id"]

                if chain["pending_delete_id"]:
                    if not await try_delete_message(
                        chat_id,
                        chain["pending_delete_id"],
                        owner_id
                    ):
                        with db_connect() as conn:
                            conn.execute("""
                                UPDATE publication_chains
                                SET next_run=%s,updated_at=NOW()
                                WHERE chat_id=%s
                            """, (
                                utc_now() + timedelta(minutes=1),
                                chat_id
                            ))

                        continue

                    with db_connect() as conn:
                        conn.execute("""
                            UPDATE publication_chains
                            SET pending_delete_id=NULL,
                                updated_at=NOW()
                            WHERE chat_id=%s
                        """, (chat_id,))

                with db_connect() as conn:
                    row = conn.execute("""
                        SELECT *
                        FROM schedules
                        WHERE id=%s
                          AND chat_id=%s
                          AND enabled=TRUE
                    """, (
                        chain["next_schedule_id"],
                        chat_id
                    )).fetchone()

                    if not row:
                        nxt = conn.execute("""
                            SELECT id,next_run
                            FROM schedules
                            WHERE chat_id=%s
                              AND enabled=TRUE
                              AND id>%s
                            ORDER BY id ASC
                            LIMIT 1
                        """, (
                            chat_id,
                            chain["next_schedule_id"]
                        )).fetchone()

                        if not nxt:
                            nxt = conn.execute("""
                                SELECT id,next_run
                                FROM schedules
                                WHERE chat_id=%s AND enabled=TRUE
                                ORDER BY id ASC
                                LIMIT 1
                            """, (chat_id,)).fetchone()

                        if nxt:
                            conn.execute("""
                                UPDATE publication_chains
                                SET next_schedule_id=%s,
                                    next_run=%s,
                                    updated_at=NOW()
                                WHERE chat_id=%s
                            """, (
                                nxt["id"],
                                utc_now(),
                                chat_id
                            ))
                        else:
                            conn.execute("""
                                UPDATE publication_chains
                                SET next_schedule_id=NULL,
                                    updated_at=NOW()
                                WHERE chat_id=%s
                            """, (chat_id,))

                        continue

                try:
                    await publish_one(row, chain)

                except Exception:
                    log.exception(
                        "ÐÑÐ¸Ð±ÐºÐ° Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¸ ÑÐ°ÑÐ¿Ð¸ÑÐ°Ð½Ð¸Ñ %s",
                        row["id"]
                    )

                    with db_connect() as conn:
                        conn.execute("""
                            UPDATE publication_chains
                            SET next_run=%s,updated_at=NOW()
                            WHERE chat_id=%s
                        """, (
                            utc_now() + timedelta(minutes=1),
                            chat_id
                        ))

            await asyncio.sleep(5)

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception("ÐÑÐ¸Ð±ÐºÐ° Ð¾ÑÐ½Ð¾Ð²Ð½Ð¾Ð³Ð¾ ÑÐ¸ÐºÐ»Ð° scheduler")
            await asyncio.sleep(5)


# --------------------------------------------------
# HTTP Ð ÐÐÐÐ£Ð¡Ð RENDER
# --------------------------------------------------

async def health(request):
    try:
        with db_connect() as conn:
            conn.execute("SELECT 1")
        return web.json_response({
            "status": "ok",
            "database": "connected"
        })
    except Exception:
        log.exception("Health check: Ð¾ÑÐ¸Ð±ÐºÐ° Ð±Ð°Ð·Ñ Ð´Ð°Ð½Ð½ÑÑ")
        return web.json_response(
            {"status": "error", "database": "disconnected"},
            status=503
        )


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

    await web.TCPSite(
        runner,
        "0.0.0.0",
        PORT
    ).start()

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
            log.info("ÐÐ°Ð¿ÑÑÐº Telegram Polling")

            await dp.start_polling(
                bot,
                handle_signals=False,
                close_bot_session=False
            )

            if not shutdown_event.is_set():
                log.warning(
                    "Telegram Polling Ð·Ð°Ð²ÐµÑÑÐ¸Ð»ÑÑ. "
                    "ÐÐ¾Ð²ÑÐ¾ÑÐ½ÑÐ¹ Ð·Ð°Ð¿ÑÑÐº ÑÐµÑÐµÐ· 5 ÑÐµÐºÑÐ½Ð´."
                )

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception(
                "ÐÑÐ¸Ð±ÐºÐ° Telegram Polling. "
                "ÐÐ¾Ð²ÑÐ¾ÑÐ½ÑÐ¹ Ð·Ð°Ð¿ÑÑÐº ÑÐµÑÐµÐ· 10 ÑÐµÐºÑÐ½Ð´."
            )

            await wait_or_shutdown(shutdown_event, 10)
            continue

        if not shutdown_event.is_set():
            await wait_or_shutdown(shutdown_event, 5)


async def scheduler_supervisor(shutdown_event):
    while not shutdown_event.is_set():
        try:
            log.info("ÐÐ°Ð¿ÑÑÐº Ð¿Ð»Ð°Ð½Ð¸ÑÐ¾Ð²ÑÐ¸ÐºÐ° Ð¿ÑÐ±Ð»Ð¸ÐºÐ°ÑÐ¸Ð¹")
            await scheduler()

        except asyncio.CancelledError:
            raise

        except Exception:
            log.exception(
                "ÐÐ»Ð°Ð½Ð¸ÑÐ¾Ð²ÑÐ¸Ðº Ð·Ð°Ð²ÐµÑÑÐ¸Ð»ÑÑ. "
                "ÐÐ¾Ð²ÑÐ¾ÑÐ½ÑÐ¹ Ð·Ð°Ð¿ÑÑÐº ÑÐµÑÐµÐ· 5 ÑÐµÐºÑÐ½Ð´."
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
            "ÐÐ±ÑÐ°Ð±Ð¾ÑÑÐ¸ÐºÐ¸ ÑÐ¸ÑÑÐµÐ¼Ð½ÑÑ ÑÐ¸Ð³Ð½Ð°Ð»Ð¾Ð² Ð½ÐµÐ´Ð¾ÑÑÑÐ¿Ð½Ñ."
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
        "ÐÐÐ¢ ÐÐÐÐ£Ð©ÐÐ: Supabase, HTTP, Telegram Polling Ð¸ Ð¿Ð»Ð°Ð½Ð¸ÑÐ¾Ð²ÑÐ¸Ðº."
    )

    try:
        await shutdown_event.wait()

    finally:
        log.warning(
            "ÐÐ¾Ð»ÑÑÐµÐ½ ÑÐ¸Ð³Ð½Ð°Ð» Ð¾ÑÑÐ°Ð½Ð¾Ð²ÐºÐ¸. ÐÐ°Ð²ÐµÑÑÐ°ÐµÐ¼ Ð·Ð°Ð´Ð°ÑÐ¸."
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

        log.info("ÐÑÐµ Ð·Ð°Ð´Ð°ÑÐ¸ ÐºÐ¾ÑÑÐµÐºÑÐ½Ð¾ Ð¾ÑÑÐ°Ð½Ð¾Ð²Ð»ÐµÐ½Ñ.")


if __name__ == "__main__":
    asyncio.run(main())
