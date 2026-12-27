import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")

# Неизменяемая реклама владельца бота
AD_URL = "https://t.me/Y_FETISH"
AD_TEXT = "Y-FETISH | ЗНАКОМСТВА | ПОИСК ГОСПОЖИ"

WELCOME = (
    "Привет! Это бот повторяющихся публикаций.\n"
    "Можно добавлять фото, текст и кнопку со ссылкой."
)

BTN_ADD = "➕ Добавить публикацию"
BTN_LIST = "📋 Мои публикации"
BTN_REFRESH = "🔄 Обновить"
BTN_SKIP = "Пропустить"
BTN_CANCEL = "Отмена"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("moderator-bot")

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render.")

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()


# -------------------- СОСТОЯНИЯ --------------------

class CreatePublication(StatesGroup):
    photo = State()
    text = State()
    button_text = State()
    button_url = State()
    interval = State()


class EditPublication(StatesGroup):
    value = State()


# -------------------- БАЗА ДАННЫХ --------------------

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def parse_date(value):
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                owner_id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                chat_title TEXT,
                updated_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL DEFAULT 0,
                chat_id INTEGER NOT NULL DEFAULT 0,
                photo_file_id TEXT,
                text TEXT NOT NULL DEFAULT '',
                button_text TEXT NOT NULL DEFAULT '',
                button_url TEXT NOT NULL DEFAULT '',
                interval_minutes INTEGER NOT NULL DEFAULT 60,
                next_run TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT
            )
        """)

        # Добавляем недостающие колонки в старую базу,
        # не удаляя существующие записи.
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(schedules)")
        }

        additions = {
            "owner_id": "INTEGER NOT NULL DEFAULT 0",
            "chat_id": "INTEGER NOT NULL DEFAULT 0",
            "photo_file_id": "TEXT",
            "text": "TEXT NOT NULL DEFAULT ''",
            "button_text": "TEXT NOT NULL DEFAULT ''",
            "button_url": "TEXT NOT NULL DEFAULT ''",
            "interval_minutes": "INTEGER NOT NULL DEFAULT 60",
            "next_run": "TEXT",
            "active": "INTEGER NOT NULL DEFAULT 1",
            "created_at": "TEXT",
        }

        for column, declaration in additions.items():
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE schedules ADD COLUMN {column} {declaration}"
                )

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_schedules_due
            ON schedules(active, next_run)
        """)

        conn.commit()


# -------------------- КЛАВИАТУРЫ --------------------

def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ADD)],
            [
                KeyboardButton(text=BTN_LIST),
                KeyboardButton(text=BTN_REFRESH),
            ],
        ],
        resize_keyboard=True,
    )


def main_inline_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=BTN_ADD,
                    callback_data="main:add",
                )
            ],
            [
                InlineKeyboardButton(
                    text=BTN_LIST,
                    callback_data="main:list",
                ),
                InlineKeyboardButton(
                    text=BTN_REFRESH,
                    callback_data="main:refresh",
                ),
            ],
        ]
    )


def cancel_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
    )


def publication_keyboard(row):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=row["button_text"],
                    url=row["button_url"],
                )
            ]
        ]
    )


def schedule_menu(publication_id, active):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Изменить",
                    callback_data=f"pub:edit:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏸ Пауза" if active else "▶️ Возобновить",
                    callback_data=f"pub:toggle:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=f"pub:delete:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К списку",
                    callback_data="main:list",
                )
            ],
        ]
    )


def edit_menu(publication_id):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🖼 Фото",
                    callback_data=f"field:photo:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📝 Текст",
                    callback_data=f"field:text:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔘 Название кнопки",
                    callback_data=f"field:button_text:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔗 Ссылка кнопки",
                    callback_data=f"field:button_url:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏱ Интервал",
                    callback_data=f"field:interval:{publication_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=f"pub:open:{publication_id}",
                )
            ],
        ]
    )


# -------------------- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ --------------------

def valid_url(value):
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
        )
    except Exception:
        return False


def get_bound_chat(owner_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM settings WHERE owner_id=?",
            (owner_id,),
        ).fetchone()


def get_publication(owner_id, publication_id):
    with db() as conn:
        return conn.execute(
            """
            SELECT * FROM schedules
            WHERE id=? AND owner_id=?
            """,
            (publication_id, owner_id),
        ).fetchone()


def make_publication_text(user_text):
    """
    Рекламный блок добавляется автоматически.
    Пользовательские настройки не могут его отключить.
    """
    safe_text = escape(user_text or "")
    ad = f'<a href="{AD_URL}">{AD_TEXT}</a>'

    if safe_text.strip():
        return f"{safe_text}\n\n{ad}"

    return ad


async def send_publication(row):
    full_text = make_publication_text(row["text"])

    markup = None
    if row["button_text"] and row["button_url"]:
        markup = publication_keyboard(row)

    if row["photo_file_id"]:
        if len(full_text) > 1024:
            raise ValueError(
                "Подпись к фото вместе с рекламой превышает лимит Telegram."
            )

        await bot.send_photo(
            chat_id=row["chat_id"],
            photo=row["photo_file_id"],
            caption=full_text,
            reply_markup=markup,
        )
    else:
        if len(full_text) > 4096:
            raise ValueError(
                "Текст вместе с рекламой превышает лимит Telegram."
            )

        await bot.send_message(
            chat_id=row["chat_id"],
            text=full_text,
            reply_markup=markup,
            disable_web_page_preview=True,
        )


async def show_start(message):
    # Reply-клавиатура устанавливается отдельным сообщением.
    await message.answer(
        "Клавиатура управления включена.",
        reply_markup=main_keyboard(),
    )

    # Приветствие и inline-кнопки — отдельное сообщение.
    await message.answer(
        WELCOME,
        reply_markup=main_inline_keyboard(),
    )


async def begin_add(message, state):
    bound = get_bound_chat(message.from_user.id)

    if not bound or not bound["chat_id"]:
        await message.answer(
            "Сначала добавь бота в свою группу и отправь там "
            "команду /bind от имени администратора."
        )
        return

    await state.clear()
    await state.set_state(CreatePublication.photo)

    await message.answer(
        "Отправь фото для публикации или нажми «Пропустить».",
        reply_markup=cancel_keyboard(),
    )


async def show_list(target, owner_id):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM schedules
            WHERE owner_id=?
            ORDER BY id DESC
            """,
            (owner_id,),
        ).fetchall()

    if not rows:
        await target.answer(
            "У тебя пока нет публикаций. Нажми «➕ Добавить публикацию».",
            reply_markup=main_keyboard(),
        )
        return

    await target.answer("📋 <b>Твои публикации:</b>")

    for row in rows:
        status = "🟢 Активна" if row["active"] else "⏸ На паузе"
        photo = "есть" if row["photo_file_id"] else "нет"

        await target.answer(
            f"<b>Публикация №{row['id']}</b>\n"
            f"Чат: <code>{row['chat_id']}</code>\n"
            f"Статус: {status}\n"
            f"Фото: {photo}\n"
            f"Интервал: {row['interval_minutes']} мин.",
            reply_markup=schedule_menu(
                row["id"],
                bool(row["active"]),
            ),
        )


# -------------------- START И ПРИВЯЗКА ГРУППЫ --------------------

@dp.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await show_start(message)


@dp.message(Command("bind"))
async def bind_group(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        await message.answer(
            "Команду /bind нужно отправить непосредственно в группе."
        )
        return

    member = await bot.get_chat_member(
        message.chat.id,
        message.from_user.id,
    )

    if member.status not in ("administrator", "creator"):
        await message.reply(
            "Привязать группу может только её администратор."
        )
        return

    title = message.chat.title or str(message.chat.id)

    with db() as conn:
        conn.execute(
            """
            INSERT INTO settings(
                owner_id, chat_id, chat_title, updated_at
            )
            VALUES(?,?,?,?)
            ON CONFLICT(owner_id) DO UPDATE SET
                chat_id=excluded.chat_id,
                chat_title=excluded.chat_title,
                updated_at=excluded.updated_at
            """,
            (
                message.from_user.id,
                message.chat.id,
                title,
                now_iso(),
            ),
        )
        conn.commit()

    await message.reply(
        "✅ Группа привязана!\n"
        "Теперь открой личный чат с ботом и настрой публикации."
    )


# -------------------- ГЛАВНОЕ МЕНЮ --------------------

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == BTN_ADD)
async def reply_add(message: Message, state: FSMContext):
    await begin_add(message, state)


@dp.callback_query(F.data == "main:add")
async def inline_add(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await begin_add(callback.message, state)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == BTN_LIST)
async def reply_list(message: Message):
    await show_list(message, message.from_user.id)


@dp.callback_query(F.data == "main:list")
async def inline_list(callback: CallbackQuery):
    await callback.answer()
    await show_list(callback.message, callback.from_user.id)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == BTN_REFRESH)
async def reply_refresh(message: Message):
    await show_start(message)


@dp.callback_query(F.data == "main:refresh")
async def inline_refresh(callback: CallbackQuery):
    await callback.answer("Обновлено")
    await show_start(callback.message)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == BTN_CANCEL)
async def cancel_action(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Действие отменено.",
        reply_markup=main_keyboard(),
    )


# -------------------- СОЗДАНИЕ ПУБЛИКАЦИИ --------------------

@dp.message(CreatePublication.photo, F.chat.type == ChatType.PRIVATE)
async def create_photo(message: Message, state: FSMContext):
    if message.photo:
        await state.update_data(
            photo_file_id=message.photo[-1].file_id
        )
    elif (
        message.text
        and message.text.strip().lower() in ("пропустить", "/skip")
    ):
        await state.update_data(photo_file_id=None)
    else:
        await message.answer(
            "Отправь фотографию или нажми «Пропустить»."
        )
        return

    await state.set_state(CreatePublication.text)
    await message.answer("Теперь отправь текст публикации.")


@dp.message(CreatePublication.text, F.chat.type == ChatType.PRIVATE)
async def create_text(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправь текст обычным сообщением.")
        return

    data = await state.get_data()
    max_length = 850 if data.get("photo_file_id") else 3900

    if len(message.text.strip()) > max_length:
        await message.answer(
            f"Текст слишком длинный. Максимум {max_length} символов."
        )
        return

    await state.update_data(text=message.text.strip())
    await state.set_state(CreatePublication.button_text)

    await message.answer(
        "Напиши название своей кнопки.\n"
        "Например: Открыть сайт"
    )


@dp.message(CreatePublication.button_text, F.chat.type == ChatType.PRIVATE)
async def create_button_text(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Напиши название кнопки.")
        return

    await state.update_data(
        button_text=message.text.strip()[:64]
    )

    await state.set_state(CreatePublication.button_url)
    await message.answer(
        "Отправь ссылку для своей кнопки. "
        "Она должна начинаться с https:// или http://."
    )


@dp.message(CreatePublication.button_url, F.chat.type == ChatType.PRIVATE)
async def create_button_url(message: Message, state: FSMContext):
    if not message.text or not valid_url(message.text):
        await message.answer(
            "Неверная ссылка. Отправь ссылку с https:// или http://."
        )
        return

    await state.update_data(button_url=message.text.strip())
    await state.set_state(CreatePublication.interval)

    await message.answer(
        "Через сколько минут повторять публикацию?\n"
        "Например: 30, 60 или 120."
    )


@dp.message(CreatePublication.interval, F.chat.type == ChatType.PRIVATE)
async def create_interval(message: Message, state: FSMContext):
    try:
        minutes = int((message.text or "").strip())
        if minutes < 1 or minutes > 525600:
            raise ValueError
    except ValueError:
        await message.answer(
            "Укажи целое число минут от 1 до 525600."
        )
        return

    data = await state.get_data()
    bound = get_bound_chat(message.from_user.id)

    if not bound or not bound["chat_id"]:
        await state.clear()
        await message.answer(
            "Группа не привязана. Снова отправь /bind в своей группе."
        )
        return

    now = datetime.now(timezone.utc)
    first_run = now + timedelta(minutes=minutes)

    with db() as conn:
        cursor = conn.execute(
            """
            INSERT INTO schedules(
                owner_id,
                chat_id,
                photo_file_id,
                text,
                button_text,
                button_url,
                interval_minutes,
                next_run,
                active,
                created_at
            )
            VALUES(?,?,?,?,?,?,?,?,1,?)
            """,
            (
                message.from_user.id,
                bound["chat_id"],
                data.get("photo_file_id"),
                data["text"],
                data["button_text"],
                data["button_url"],
                minutes,
                first_run.isoformat(),
                now.isoformat(),
            ),
        )
        publication_id = cursor.lastrowid
        conn.commit()

    await state.clear()

    await message.answer(
        f"✅ Публикация №{publication_id} создана!\n\n"
        f"Первый выход: через {minutes} мин.\n"
        f"Повторение: каждые {minutes} мин.\n\n"
        f"Реклама Y-FETISH будет добавляться автоматически.",
        reply_markup=main_keyboard(),
    )


# -------------------- ОТКРЫТИЕ ПУБЛИКАЦИИ --------------------

@dp.callback_query(F.data.startswith("pub:open:"))
async def open_publication(callback: CallbackQuery):
    publication_id = int(callback.data.split(":")[2])

    row = get_publication(
        callback.from_user.id,
        publication_id,
    )

    if not row:
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    await callback.answer()

    status = "Активна" if row["active"] else "На паузе"

    await callback.message.answer(
        f"<b>Публикация №{publication_id}</b>\n"
        f"Статус: {status}\n"
        f"Интервал: {row['interval_minutes']} мин.\n"
        f"Фото: {'есть' if row['photo_file_id'] else 'нет'}\n\n"
        f"<b>Текст:</b>\n{escape(row['text'])}\n\n"
        f"<b>Кнопка:</b> {escape(row['button_text'])}\n"
        f"<b>Ссылка:</b> {escape(row['button_url'])}\n\n"
        f"<i>Реклама Y-FETISH добавляется автоматически "
        f"и не отключается в настройках.</i>",
        reply_markup=schedule_menu(
            publication_id,
            bool(row["active"]),
        ),
    )


# -------------------- ПАУЗА И ВОЗОБНОВЛЕНИЕ --------------------

@dp.callback_query(F.data.startswith("pub:toggle:"))
async def toggle_publication(callback: CallbackQuery):
    publication_id = int(callback.data.split(":")[2])

    row = get_publication(
        callback.from_user.id,
        publication_id,
    )

    if not row:
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    new_active = 0 if row["active"] else 1

    next_run = (
        datetime.now(timezone.utc)
        + timedelta(minutes=row["interval_minutes"])
    ).isoformat()

    with db() as conn:
        conn.execute(
            """
            UPDATE schedules
            SET active=?, next_run=?
            WHERE id=? AND owner_id=?
            """,
            (
                new_active,
                next_run,
                publication_id,
                callback.from_user.id,
            ),
        )
        conn.commit()

    await callback.answer(
        "Публикация на паузе."
        if not new_active
        else "Публикация возобновлена."
    )

    await callback.message.answer(
        f"Публикация №{publication_id}: "
        f"{'⏸ на паузе' if not new_active else '▶️ возобновлена'}.",
        reply_markup=schedule_menu(
            publication_id,
            bool(new_active),
        ),
    )


# -------------------- УДАЛЕНИЕ --------------------

@dp.callback_query(F.data.startswith("pub:delete:"))
async def delete_publication(callback: CallbackQuery):
    publication_id = int(callback.data.split(":")[2])

    row = get_publication(
        callback.from_user.id,
        publication_id,
    )

    if not row:
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    with db() as conn:
        conn.execute(
            """
            DELETE FROM schedules
            WHERE id=? AND owner_id=?
            """,
            (publication_id, callback.from_user.id),
        )
        conn.commit()

    await callback.answer("Удалено")
    await callback.message.answer(
        f"🗑 Публикация №{publication_id} удалена."
    )


# -------------------- РЕДАКТИРОВАНИЕ --------------------

@dp.callback_query(F.data.startswith("pub:edit:"))
async def edit_publication(callback: CallbackQuery):
    publication_id = int(callback.data.split(":")[2])

    row = get_publication(
        callback.from_user.id,
        publication_id,
    )

    if not row:
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    await callback.answer()

    await callback.message.answer(
        f"Что изменить в публикации №{publication_id}?",
        reply_markup=edit_menu(publication_id),
    )


@dp.callback_query(F.data.startswith("field:"))
async def choose_edit_field(
    callback: CallbackQuery,
    state: FSMContext,
):
    _, field, raw_id = callback.data.split(":")
    publication_id = int(raw_id)

    row = get_publication(
        callback.from_user.id,
        publication_id,
    )

    if not row:
        await callback.answer(
            "Публикация не найдена.",
            show_alert=True,
        )
        return

    await callback.answer()
    await state.clear()

    await state.update_data(
        edit_id=publication_id,
        edit_field=field,
    )

    await state.set_state(EditPublication.value)

    prompts = {
        "photo": "Отправь новое фото или напиши «удалить», чтобы убрать фото.",
        "text": "Отправь новый текст публикации.",
        "button_text": "Отправь новое название кнопки.",
        "button_url": "Отправь новую ссылку кнопки.",
        "interval": "Укажи новый интервал в минутах.",
    }

    await callback.message.answer(
        prompts[field],
        reply_markup=cancel_keyboard(),
    )


@dp.message(EditPublication.value, F.chat.type == ChatType.PRIVATE)
async def save_edit_value(
    message: Message,
    state: FSMContext,
):
    data = await state.get_data()

    publication_id = data.get("edit_id")
    field = data.get("edit_field")

    row = get_publication(
        message.from_user.id,
        publication_id,
    )

    if not row:
        await state.clear()
        await message.answer("Публикация не найдена.")
        return

    if field == "photo":
        if message.photo:
            value = message.photo[-1].file_id
        elif (
            message.text
            and message.text.strip().lower() in ("удалить", "remove")
        ):
            value = None
        else:
            await message.answer(
                "Отправь фото или напиши «удалить»."
            )
            return

        column = "photo_file_id"

    elif field == "text":
        if not message.text or not message.text.strip():
            await message.answer("Отправь новый текст.")
            return

        max_length = 850 if row["photo_file_id"] else 3900

        if len(message.text.strip()) > max_length:
            await message.answer(
                f"Слишком длинный текст. Максимум {max_length} символов."
            )
            return

        value = message.text.strip()
        column = "text"

    elif field == "button_text":
        if not message.text or not message.text.strip():
            await message.answer("Отправь название кнопки.")
            return

        value = message.text.strip()[:64]
        column = "button_text"

    elif field == "button_url":
        if not message.text or not valid_url(message.text):
            await message.answer(
                "Отправь корректную ссылку с http:// или https://."
            )
            return

        value = message.text.strip()
        column = "button_url"

    elif field == "interval":
        try:
            value = int((message.text or "").strip())
            if value < 1 or value > 525600:
                raise ValueError
        except ValueError:
            await message.answer(
                "Укажи целое число минут от 1 до 525600."
            )
            return

        column = "interval_minutes"

    else:
        await state.clear()
        return

    with db() as conn:
        if field == "interval":
            next_run = (
                datetime.now(timezone.utc)
                + timedelta(minutes=value)
            ).isoformat()

            conn.execute(
                f"""
                UPDATE schedules
                SET {column}=?, next_run=?
                WHERE id=? AND owner_id=?
                """,
                (
                    value,
                    next_run,
                    publication_id,
                    message.from_user.id,
                ),
            )
        else:
            conn.execute(
                f"""
                UPDATE schedules
                SET {column}=?
                WHERE id=? AND owner_id=?
                """,
                (
                    value,
                    publication_id,
                    message.from_user.id,
                ),
            )

        conn.commit()

    await state.clear()

    await message.answer(
        f"✅ Публикация №{publication_id} обновлена.",
        reply_markup=main_keyboard(),
    )

    await message.answer(
        "Можно изменить ещё один параметр:",
        reply_markup=edit_menu(publication_id),
    )


# -------------------- ПЛАНИРОВЩИК --------------------

async def scheduler_loop():
    while True:
        try:
            current = datetime.now(timezone.utc)

            with db() as conn:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM schedules
                    WHERE active=1
                      AND next_run IS NOT NULL
                    ORDER BY next_run ASC
                    LIMIT 50
                    """
                ).fetchall()

            for row in rows:
                if parse_date(row["next_run"]) > current:
                    continue

                try:
                    await send_publication(row)

                    next_run = (
                        datetime.now(timezone.utc)
                        + timedelta(minutes=row["interval_minutes"])
                    ).isoformat()

                    with db() as conn:
                        conn.execute(
                            """
                            UPDATE schedules
                            SET next_run=?
                            WHERE id=? AND active=1
                            """,
                            (next_run, row["id"]),
                        )
                        conn.commit()

                except Exception:
                    log.exception(
                        "Ошибка отправки публикации №%s",
                        row["id"],
                    )

                    retry_at = (
                        datetime.now(timezone.utc)
                        + timedelta(seconds=60)
                    ).isoformat()

                    with db() as conn:
                        conn.execute(
                            """
                            UPDATE schedules
                            SET next_run=?
                            WHERE id=? AND active=1
                            """,
                            (retry_at, row["id"]),
                        )
                        conn.commit()

        except Exception:
            log.exception("Ошибка планировщика")

        await asyncio.sleep(5)


# -------------------- HTTP ДЛЯ RENDER --------------------

async def root(request):
    return web.Response(
        text="Telegram bot is running."
    )


async def health(request):
    return web.json_response({
        "status": "ok",
        "service": "telegram-recurring-publications-bot",
    })


async def start_http_server():
    app = web.Application()

    app.router.add_get("/", root)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port,
    )

    await site.start()

    log.info("HTTP server started on port %s", port)

    return runner


# -------------------- ЗАПУСК --------------------

async def main():
    init_db()

    runner = await start_http_server()

    scheduler_task = asyncio.create_task(
        scheduler_loop()
    )

    try:
        await bot.delete_webhook(
            drop_pending_updates=False
        )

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
