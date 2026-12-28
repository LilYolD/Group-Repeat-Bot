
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
from aiogram.exceptions import TelegramAPIError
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
AD_TEXT = "Y-FETISH | ЗНАКОМСТВА | ПОИСК ГОСПОЖИ"

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в Render")

if not DATABASE_URL:
    raise RuntimeError("Не задан DATABASE_URL в Render")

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
# БАЗА ДАННЫХ SUPABASE / POSTGRESQL
# --------------------------------------------------

class DBConnection:
    """Небольшой адаптер для совместимости с прежним кодом."""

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
    """Проверяет доступность и наличие подготовленных таблиц."""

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
                "В Supabase отсутствуют таблицы: "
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
                "В schedules отсутствуют столбцы: "
                + ", ".join(sorted(missing_columns))
            )

    log.info("Подключение к Supabase успешно. Таблицы найдены.")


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
# КНОПКИ И СОСТОЯНИЯ
# --------------------------------------------------

BTN_ADD = "➕ Добавить публикацию"
BTN_LIST = "📋 Мои публикации"
BTN_REFRESH = "🔄 Обновить"
BTN_BACK = "⬅️ В главное меню"
BTN_NO_PHOTO = "Без фото"
BTN_NO_BUTTON = "Без кнопки"
BTN_REMOVE_PHOTO = "Удалить фото"
BTN_REMOVE_BUTTON = "Убрать кнопку"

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
        "🟢 Включена"
        if row["enabled"]
        else "⏸ На паузе"
    )

    photo = "есть" if row["photo_id"] else "нет"
    buttons = get_buttons(row)

    info = (
        "\n".join(
            f"{i}. {html.escape(t)}"
            for i, (t, _) in enumerate(buttons, 1)
        )
        if buttons else "Нет"
    )

    return (
        f"<b>Публикация №{row['id']}</b>\n"
        f"Статус: {state}\n"
        f"Интервал: {row['interval_minutes']} мин.\n"
        f"Фото: {photo}\n"
        f"URL-кнопки:\n{info}\n\n"
        f"{html.escape(row['text'])[:700]}"
    )


def schedule_actions_keyboard(rows):
    keyboard = []

    for row in rows:
        sid = row["id"]

        keyboard.append([
            KeyboardButton(text=f"📄 Открыть №{sid}")
        ])

        keyboard.append([
            KeyboardButton(text=f"✏️ Изменить №{sid}"),
            KeyboardButton(
                text=(
                    f"⏸ Пауза №{sid}"
                    if row["enabled"]
                    else f"▶️ Запустить №{sid}"
                )
            )
        ])

        keyboard.append([
            KeyboardButton(text=f"🗑 Удалить №{sid}")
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
                KeyboardButton(text="🖼 Фото"),
                KeyboardButton(text="📝 Текст")
            ],
            [
                KeyboardButton(text="🔘 Кнопка 1"),
                KeyboardButton(text="🔘 Кнопка 2")
            ],
            [
                KeyboardButton(text="🔘 Кнопка 3"),
                KeyboardButton(text="🔘 Кнопка 4")
            ],
            [KeyboardButton(text="⏱ Интервал")],
            [KeyboardButton(text=BTN_BACK)],
        ],
        resize_keyboard=True
    )


# --------------------------------------------------
# СПИСОК И ДОБАВЛЕНИЕ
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
            "📋 У тебя пока нет публикаций.\n"
            "Нажми «➕ Добавить публикацию».",
            reply_markup=main_reply_kb
        )
        return

    await message.answer(
        f"📋 Твои публикации: {len(rows)}\n\n"
        "Выбери публикацию кнопками внизу.",
        reply_markup=schedule_actions_keyboard(rows)
    )

    for row in rows:
        await message.answer(format_schedule(row))


async def begin_add(message, state):
    chat_id = get_chat_for_owner(message.from_user.id)

    if not chat_id:
        await message.answer(
            "Сначала добавь бота в группу и отправь там /bind "
            "от имени администратора.",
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
        "Пришли фото для публикации или нажми «Без фото».",
        reply_markup=kb
    )


async def prompt_add_text(message, state):
    await state.set_state(AddPublication.text)
    await message.answer(
        "Теперь отправь текст публикации.",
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
        "Теперь добавим URL-кнопки.\n\n"
        "Напиши название первой кнопки.\n"
        "Если кнопки не нужны, нажми «Без кнопки».",
        reply_markup=kb
    )


async def prompt_add_interval(message, state):
    await state.set_state(AddPublication.interval)
    await message.answer(
        "Через сколько минут повторять публикацию?\n"
        "Напиши число, например 30.",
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
        f"Напиши название кнопки №{number} "
        "или нажми «Без кнопки», чтобы закончить.",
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
        "Привет! Это бот повторяющихся публикаций.\n\n"
        "Я помогу публиковать сообщения в твоей группе по расписанию. "
        "Можно добавлять фото, текст и до четырёх кнопок со ссылками.\n\n"
        "Выбери действие в меню внизу.",
        reply_markup=main_reply_kb
    )


@dp.message(Command("help"))
async def help_handler(message):
    await message.answer(
        "Добавь бота в группу и выдай ему необходимые права.\n"
        "Отправь в группе /bind от имени администратора.\n\n"
        "Затем вернись в личный чат, добавь публикацию и задай интервал.\n"
        "Первый пост появится только после указанного интервала.",
        reply_markup=main_reply_kb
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

    save_chat_for_owner(
        message.from_user.id,
        message.chat.id
    )

    await message.reply(
        "✅ Эта группа привязана к твоему аккаунту."
    )


@dp.message(F.text == BTN_BACK)
async def back_to_menu(message, state):
    await state.clear()
    await message.answer(
        "Главное меню.",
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
        "Меню обновлено.",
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
        "Пришли фотографию или нажми «Без фото»."
    )


@dp.message(AddPublication.text, F.text)
async def add_text(message, state):
    value = message.text.strip()
    data = await state.get_data()

    if not value:
        await message.answer("Текст не должен быть пустым.")
        return

    if data.get("photo_id") and len(value) > 900:
        await message.answer(
            "Для публикации с фото текст должен быть "
            "не длиннее 900 символов."
        )
        return

    if len(value) > 3900:
        await message.answer("Максимум 3900 символов.")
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
            "Название кнопки должно содержать от 1 до 60 символов."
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
        f"Теперь отправь ссылку для кнопки №{number}.\n"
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
            "Введи целое число минут от 1 до 525600."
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
        f"✅ Публикация добавлена!\n"
        f"Количество URL-кнопок: {count}\n"
        f"Первый пост будет отправлен через {minutes} мин.",
        reply_markup=main_reply_kb
    )


# --------------------------------------------------
# ОТКРЫТИЕ, ПАУЗА, ВОЗОБНОВЛЕНИЕ, УДАЛЕНИЕ
# --------------------------------------------------

@dp.message(F.text.startswith("📄 Открыть №"))
async def open_schedule(message):
    try:
        sid = int(message.text.split("№", 1)[1])
    except ValueError:
        return

    row = get_schedule(sid, message.from_user.id)

    if not row:
        await message.answer("Публикация не найдена.")
        return

    kb = ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=f"✏️ Изменить №{sid}"),
                KeyboardButton(
                    text=(
                        f"⏸ Пауза №{sid}"
                        if row["enabled"]
                        else f"▶️ Запустить №{sid}"
                    )
                )
            ],
            [KeyboardButton(text=f"🗑 Удалить №{sid}")],
            [KeyboardButton(text=BTN_LIST)],
            [KeyboardButton(text=BTN_BACK)],
        ],
        resize_keyboard=True
    )

    await message.answer(
        format_schedule(row),
        reply_markup=kb
    )


@dp.message(F.text.startswith("⏸ Пауза №"))
async def pause_schedule(message):
    try:
        sid = int(message.text.split("№", 1)[1])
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
            f"⏸ Публикация №{sid} поставлена на паузу."
            if changed
            else "Публикация не найдена."
        ),
        reply_markup=main_reply_kb if changed else None
    )


@dp.message(F.text.startswith("▶️ Запустить №"))
async def resume_schedule(message):
    try:
        sid = int(message.text.split("№", 1)[1])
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
            f"▶️ Публикация №{sid} возобновлена.\n"
            f"Следующая отправка через {row['interval_minutes']} мин.",
            reply_markup=main_reply_kb
        )
    else:
        await message.answer("Публикация не найдена.")


@dp.message(F.text.startswith("🗑 Удалить №"))
async def delete_schedule(message):
    try:
        sid = int(message.text.split("№", 1)[1])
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
            f"🗑 Публикация №{sid} удалена из расписания.\n"
            "Уже отправленное сообщение в группе не удалялось.",
            reply_markup=main_reply_kb
        )
    else:
        await message.answer("Публикация не найдена.")


# --------------------------------------------------
# РЕДАКТИРОВАНИЕ
# --------------------------------------------------

@dp.message(F.text.startswith("✏️ Изменить №"))
async def edit_menu(message, state):
    try:
        sid = int(message.text.split("№", 1)[1])
    except ValueError:
        return

    if not get_schedule(sid, message.from_user.id):
        await message.answer("Публикация не найдена.")
        return

    await state.clear()
    await state.update_data(edit_id=sid)

    await message.answer(
        f"Что изменить в публикации №{sid}?",
        reply_markup=edit_keyboard()
    )


async def start_edit_field(message, state, field):
    data = await state.get_data()
    sid = data.get("edit_id")

    if not sid:
        await message.answer("Сначала выбери публикацию.")
        return

    row = get_schedule(sid, message.from_user.id)

    if not row:
        await state.clear()
        await message.answer("Публикация не найдена.")
        return

    prompts = {
        "photo": (
            EditPublication.photo,
            "Пришли новое фото или нажми «Удалить фото».",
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
            "Отправь новый текст публикации.",
            ReplyKeyboardRemove()
        ),
        "interval": (
            EditPublication.interval,
            "Отправь новый интервал в минутах.",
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
        f"Кнопка №{n}.\n"
        "Отправь новое название или нажми «Убрать кнопку».",
        reply_markup=kb
    )


@dp.message(F.text == "🖼 Фото")
async def edit_photo_start(message, state):
    await start_edit_field(message, state, "photo")


@dp.message(F.text == "📝 Текст")
async def edit_text_start(message, state):
    await start_edit_field(message, state, "text")


@dp.message(F.text == "⏱ Интервал")
async def edit_interval_start(message, state):
    await start_edit_field(message, state, "interval")


@dp.message(F.text == "🔘 Кнопка 1")
async def edit_button1_start(message, state):
    await start_edit_field(message, state, "button1")


@dp.message(F.text == "🔘 Кнопка 2")
async def edit_button2_start(message, state):
    await start_edit_field(message, state, "button2")


@dp.message(F.text == "🔘 Кнопка 3")
async def edit_button3_start(message, state):
    await start_edit_field(message, state, "button3")


@dp.message(F.text == "🔘 Кнопка 4")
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
        "✅ Изменения сохранены.",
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
            "Сначала сократи текст до 900 символов или меньше."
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
        "Пришли фотографию или нажми «Удалить фото»."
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
        f"✅ Кнопка №{n} удалена.",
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

    data = await state.get_data()
    n = int(data.get("edit_button_number", 1))

    await state.update_data(pending_button_text=value)
    await state.set_state(EditPublication.button_url)

    await message.answer(
        f"Отправь новую ссылку для кнопки №{n}.",
        reply_markup=ReplyKeyboardRemove()
    )


@dp.message(EditPublication.button_url, F.text)
async def edit_button_url(message, state):
    value = message.text.strip()

    if not valid_url(value):
        await message.answer(
            "Ссылка должна начинаться с http:// или https://."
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
        "✅ Изменения сохранены.",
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
            "Введи целое число от 1 до 525600 минут."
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
        "✅ Интервал изменён.",
        reply_markup=main_reply_kb
    )

    row = get_schedule(sid, message.from_user.id)

    if row:
        await message.answer(format_schedule(row))


# --------------------------------------------------
# ПУБЛИКАЦИЯ И УДАЛЕНИЕ СТАРЫХ СООБЩЕНИЙ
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
            "Не удалось отправить уведомление владельцу %s",
            owner_id
        )


async def try_delete_message(
    chat_id, message_id, owner_id=None, schedule_id=None
):
    if not message_id:
        return True

    try:
        await bot.delete_message(
            chat_id=chat_id,
            message_id=int(message_id)
        )

        log.info(
            "Удалено старое сообщение: chat_id=%s message_id=%s",
            chat_id,
            message_id
        )

        return True

    except TelegramAPIError as exc:
        log.exception(
            "Не удалось удалить сообщение %s в чате %s",
            message_id,
            chat_id
        )

        if owner_id:
            await notify_owner(
                owner_id,
                "⚠️ Не удалось удалить предыдущее сообщение публикации.\n"
                f"Причина: {str(exc)[:800]}"
            )

        return False

    except Exception as exc:
        log.exception("Ошибка удаления сообщения %s", message_id)

        if owner_id:
            await notify_owner(
                owner_id,
                f"⚠️ Ошибка удаления предыдущего сообщения: {str(exc)[:800]}"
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

    # Отправляем новую публикацию.
    new_message_id = await send_publication(row)

    log.info(
        "Расписание %s: опубликовано новое сообщение %s",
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
        "Цепочка чата %s: следующее расписание=%s, через %s мин.",
        chat_id,
        next_id,
        delay
    )


# --------------------------------------------------
# ВОССТАНОВЛЕНИЕ ЦЕПОЧЕК ПОСЛЕ ПЕРЕЗАПУСКА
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
                        "Ошибка публикации расписания %s",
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
            log.exception("Ошибка основного цикла scheduler")
            await asyncio.sleep(5)


# --------------------------------------------------
# HTTP И ЗАПУСК RENDER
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
        log.exception("Health check: ошибка базы данных")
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
            log.info("Запуск Telegram Polling")

            await dp.start_polling(
                bot,
                handle_signals=False,
                close_bot_session=False
            )

            if not shutdown_event.is_set():
                log.warning(
                    "Telegram Polling завершился. "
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
                "Планировщик завершился. "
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
        "БОТ ЗАПУЩЕН: Supabase, HTTP, Telegram Polling и планировщик."
    )

    try:
        await shutdown_event.wait()

    finally:
        log.warning(
            "Получен сигнал остановки. Завершаем задачи."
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
