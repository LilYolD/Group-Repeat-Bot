
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from contextlib import suppress

import psycopg2
from psycopg2.extras import RealDictCursor
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN or not DATABASE_URL:
    raise RuntimeError("Не заданы BOT_TOKEN или DATABASE_URL")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("moderator-y")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()

BTN_ADD = "➕ Добавить публикацию"
BTN_LIST = "📋 Мои публикации"
BTN_REFRESH = "🔄 Обновить"
BTN_BACK = "⬅️ В главное меню"
BTN_SKIP = "Пропустить"
BTN_NO_PHOTO = "Без фото"
BTN_NO_BUTTON = "Без кнопки"

def db():
    return psycopg2.connect(
        DATABASE_URL,
        cursor_factory=RealDictCursor,
        connect_timeout=15
    )

def init_db():
    conn = db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_settings (
                        owner_id BIGINT PRIMARY KEY,
                        chat_id BIGINT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_schedules (
                        id BIGSERIAL PRIMARY KEY,
                        owner_id BIGINT NOT NULL,
                        chat_id BIGINT NOT NULL,
                        photo TEXT,
                        text TEXT NOT NULL,
                        interval_minutes INTEGER NOT NULL,
                        enabled BOOLEAN DEFAULT TRUE,
                        button1_text TEXT,
                        button1_url TEXT,
                        button2_text TEXT,
                        button2_url TEXT,
                        button3_text TEXT,
                        button3_url TEXT,
                        button4_text TEXT,
                        button4_url TEXT,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_chains (
                        chat_id BIGINT PRIMARY KEY,
                        current_message_id BIGINT,
                        next_schedule_id BIGINT,
                        next_run TIMESTAMPTZ,
                        busy BOOLEAN DEFAULT FALSE
                    )
                """)
    finally:
        conn.close()

def query(sql, args=(), one=False, all_rows=False):
    conn = db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(sql, args)
                if one:
                    return cur.fetchone()
                if all_rows:
                    return cur.fetchall()
                return None
    finally:
        conn.close()

def main_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ADD)],
            [KeyboardButton(text=BTN_LIST)],
            [KeyboardButton(text=BTN_REFRESH)],
        ],
        resize_keyboard=True
    )

def back_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SKIP)],
            [KeyboardButton(text=BTN_BACK)]
        ],
        resize_keyboard=True
    )

def schedule_kb(rows):
    keyboard = []
    for row in rows:
        sid = row["id"]
        keyboard.append([
            KeyboardButton(text=f"📄 Открыть №{sid}")
        ])
        keyboard.append([
            KeyboardButton(text=f"⏸ Пауза №{sid}" if row["enabled"]
                           else f"▶️ Запустить №{sid}"),
            KeyboardButton(text=f"🗑 Удалить №{sid}")
        ])
    keyboard.append([KeyboardButton(text=BTN_BACK)])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)

class AddPublication(StatesGroup):
    photo = State()
    text = State()
    interval = State()
    button1_text = State()
    button1_url = State()
    button2_text = State()
    button2_url = State()
    button3_text = State()
    button3_url = State()
    button4_text = State()
    button4_url = State()

async def get_binding(owner_id):
    return query(
        "SELECT chat_id FROM bot_settings WHERE owner_id=%s",
        (owner_id,), one=True
    )

async def get_schedules(owner_id):
    return query(
        "SELECT * FROM bot_schedules WHERE owner_id=%s ORDER BY id",
        (owner_id,), all_rows=True
    )

async def show_schedules(message):
    rows = await get_schedules(message.from_user.id)
    if not rows:
        await message.answer(
            "У тебя пока нет публикаций.",
            reply_markup=main_kb()
        )
        return

    text = "📋 <b>Твои публикации:</b>\n\n"
    for r in rows:
        status = "🟢 Активна" if r["enabled"] else "⏸ На паузе"
        text += (
            f"<b>№{r['id']}</b> — {status}\n"
            f"Интервал: {r['interval_minutes']} мин.\n"
            f"{r['text'][:100]}\n\n"
        )

    await message.answer(text, reply_markup=schedule_kb(rows))

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я бот для управления публикациями.\n\n"
        "Сначала добавь меня в свою группу и выдай права администратора. "
        "Затем отправь в группе команду /bind.",
        reply_markup=main_kb()
    )

@dp.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer(
        "Для привязки группы добавь бота в группу, выдай ему права "
        "администратора и отправь /bind."
    )

@dp.message(Command("bind"))
async def bind(message: Message):
    if message.chat.type == "private":
        await message.answer("Команду /bind нужно отправить в группе.")
        return

    member = await bot.get_chat_member(
        message.chat.id, message.from_user.id
    )
    if member.status not in ("administrator", "creator"):
        await message.answer("Привязать группу может только администратор.")
        return

    query("""
        INSERT INTO bot_settings(owner_id, chat_id)
        VALUES (%s, %s)
        ON CONFLICT(owner_id)
        DO UPDATE SET chat_id=EXCLUDED.chat_id
    """, (message.from_user.id, message.chat.id))

    await message.answer("✅ Группа успешно привязана!")

@dp.message(F.text == BTN_BACK)
async def back(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Главное меню.", reply_markup=main_kb())

@dp.message(F.text == BTN_LIST)
async def list_publications(message: Message):
    await show_schedules(message)

@dp.message(F.text == BTN_REFRESH)
async def refresh(message: Message):
    await show_schedules(message)

@dp.message(F.text == BTN_ADD)
async def add_start(message: Message, state: FSMContext):
    binding = await get_binding(message.from_user.id)
    if not binding:
        await message.answer(
            "Сначала привяжи группу командой /bind в своей группе."
        )
        return

    await state.clear()
    await state.update_data(
        chat_id=binding["chat_id"],
        photo=None,
        buttons=[]
    )
    await state.set_state(AddPublication.photo)
    await message.answer(
        "Отправь фотографию публикации или нажми «Без фото».",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=BTN_NO_PHOTO)],
                      [KeyboardButton(text=BTN_BACK)]],
            resize_keyboard=True
        )
    )

@dp.message(AddPublication.photo, F.photo)
async def add_photo(message: Message, state: FSMContext):
    await state.update_data(photo=message.photo[-1].file_id)
    await state.set_state(AddPublication.text)
    await message.answer("Теперь отправь текст публикации.", reply_markup=back_kb())

@dp.message(AddPublication.photo, F.text == BTN_NO_PHOTO)
async def skip_photo(message: Message, state: FSMContext):
    await state.set_state(AddPublication.text)
    await message.answer("Отправь текст публикации.", reply_markup=back_kb())

@dp.message(AddPublication.text, F.text)
async def add_text(message: Message, state: FSMContext):
    if len(message.text) > 3900:
        await message.answer("Текст слишком длинный. Максимум 3900 символов.")
        return

    await state.update_data(text=message.text)
    await state.set_state(AddPublication.interval)
    await message.answer("Укажи интервал в минутах. Например: 60")

@dp.message(AddPublication.interval, F.text)
async def add_interval(message: Message, state: FSMContext):
    try:
        minutes = int(message.text.strip())
        if not 1 <= minutes <= 525600:
            raise ValueError
    except ValueError:
        await message.answer("Введи число от 1 до 525600.")
        return

    await state.update_data(interval=minutes)
    await state.set_state(AddPublication.button1_text)
    await message.answer(
        "Название первой URL-кнопки или «Без кнопки».",
        reply_markup=back_kb()
    )

async def ask_next_button(message, state, number):
    if number > 4:
        await save_publication(message, state)
        return
    await state.set_state(getattr(AddPublication, f"button{number}_text"))
    await message.answer(
        f"Название кнопки {number} или «Без кнопки».",
        reply_markup=back_kb()
    )

async def save_button_text(message, state, number):
    value = message.text.strip()
    if value == BTN_NO_BUTTON or value == BTN_SKIP:
        await state.update_data(**{f"button{number}_text": None,
                                   f"button{number}_url": None})
        await ask_next_button(message, state, number + 1)
        return
    if not value or len(value) > 64:
        await message.answer("Название кнопки должно быть до 64 символов.")
        return
    await state.update_data(**{f"button{number}_text": value})
    await state.set_state(getattr(AddPublication, f"button{number}_url"))
    await message.answer("Теперь отправь ссылку, начинающуюся с https://")

async def save_button_url(message, state, number):
    url = message.text.strip()
    if not url.startswith(("https://", "http://")):
        await message.answer("Ссылка должна начинаться с https:// или http://")
        return
    await state.update_data(**{f"button{number}_url": url})
    await ask_next_button(message, state, number + 1)

for n in range(1, 5):
    async def text_handler(message: Message, state: FSMContext, number=n):
        await save_button_text(message, state, number)

    async def url_handler(message: Message, state: FSMContext, number=n):
        await save_button_url(message, state, number)

    dp.message.register(
        text_handler,
        getattr(AddPublication, f"button{n}_text"),
        F.text
    )
    dp.message.register(
        url_handler,
        getattr(AddPublication, f"button{n}_url"),
        F.text
    )

async def save_publication(message: Message, state: FSMContext):
    data = await state.get_data()
    conn = db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO bot_schedules (
                        owner_id, chat_id, photo, text, interval_minutes,
                        button1_text, button1_url,
                        button2_text, button2_url,
                        button3_text, button3_url,
                        button4_text, button4_url
                    ) VALUES (
                        %s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,%s,%s,%s
                    ) RETURNING id
                """, (
                    message.from_user.id,
                    data["chat_id"],
                    data.get("photo"),
                    data["text"],
                    data["interval"],
                    data.get("button1_text"), data.get("button1_url"),
                    data.get("button2_text"), data.get("button2_url"),
                    data.get("button3_text"), data.get("button3_url"),
                    data.get("button4_text"), data.get("button4_url")
                ))
                row = cur.fetchone()
                cur.execute("""
                    INSERT INTO bot_chains(chat_id, next_schedule_id, next_run)
                    VALUES (%s, %s, %s)
                    ON CONFLICT(chat_id) DO NOTHING
                """, (
                    data["chat_id"], row["id"],
                    datetime.now(timezone.utc) +
                    timedelta(minutes=data["interval"])
                ))
    finally:
        conn.close()

    await state.clear()
    await message.answer(
        f"✅ Публикация №{row['id']} добавлена!\n"
        f"Первая отправка через {data['interval']} минут.",
        reply_markup=main_kb()
    )

@dp.message(F.text.startswith("📄 Открыть №"))
async def open_schedule(message: Message):
    try:
        sid = int(message.text.split("№", 1)[1])
    except ValueError:
        return

    row = query(
        "SELECT * FROM bot_schedules WHERE id=%s AND owner_id=%s",
        (sid, message.from_user.id), one=True
    )
    if not row:
        await message.answer("Публикация не найдена.")
        return

    text = (
        f"<b>Публикация №{sid}</b>\n\n"
        f"Статус: {'Активна' if row['enabled'] else 'На паузе'}\n"
        f"Интервал: {row['interval_minutes']} минут\n\n"
        f"{row['text']}"
    )
    await message.answer(text, reply_markup=schedule_kb([row]))

@dp.message(F.text.startswith("⏸ Пауза №"))
async def pause_schedule(message: Message):
    await change_status(message, False)

@dp.message(F.text.startswith("▶️ Запустить №"))
async def resume_schedule(message: Message):
    await change_status(message, True)

async def change_status(message, enabled):
    try:
        sid = int(message.text.split("№", 1)[1])
    except ValueError:
        return

    row = query(
        "SELECT * FROM bot_schedules WHERE id=%s AND owner_id=%s",
        (sid, message.from_user.id), one=True
    )
    if not row:
        await message.answer("Публикация не найдена.")
        return

    query(
        "UPDATE bot_schedules SET enabled=%s WHERE id=%s",
        (enabled, sid)
    )
    if enabled:
        query("""
            UPDATE bot_chains
            SET next_schedule_id=%s, next_run=%s, busy=FALSE
            WHERE chat_id=%s
        """, (
            sid,
            datetime.now(timezone.utc) +
            timedelta(minutes=row["interval_minutes"]),
            row["chat_id"]
        ))
    await message.answer(
        "✅ Публикация запущена." if enabled else "⏸ Публикация поставлена на паузу."
    )
    await show_schedules(message)

@dp.message(F.text.startswith("🗑 Удалить №"))
async def delete_schedule(message: Message):
    try:
        sid = int(message.text.split("№", 1)[1])
    except ValueError:
        return

    row = query(
        "SELECT * FROM bot_schedules WHERE id=%s AND owner_id=%s",
        (sid, message.from_user.id), one=True
    )
    if not row:
        await message.answer("Публикация не найдена.")
        return

    query("DELETE FROM bot_schedules WHERE id=%s", (sid,))
    query("""
        UPDATE bot_chains
        SET next_schedule_id=NULL,
            next_run=%s,
            busy=FALSE
        WHERE chat_id=%s AND next_schedule_id=%s
    """, (datetime.now(timezone.utc), row["chat_id"], sid))

    await message.answer("🗑 Публикация удалена.")
    await show_schedules(message)

async def send_publication(row):
    keyboard = []
    current = []
    for n in range(1, 5):
        title = row.get(f"button{n}_text")
        url = row.get(f"button{n}_url")
        if title and url:
            current.append(InlineKeyboardButton(text=title, url=url))
            if len(current) == 2:
                keyboard.append(current)
                current = []
    if current:
        keyboard.append(current)

    markup = InlineKeyboardMarkup(inline_keyboard=keyboard) if keyboard else None

    if row["photo"]:
        msg = await bot.send_photo(
            row["chat_id"],
            row["photo"],
            caption=row["text"],
            reply_markup=markup
        )
    else:
        msg = await bot.send_message(
            row["chat_id"],
            row["text"],
            reply_markup=markup,
            disable_web_page_preview=True
        )
    return msg.message_id

async def safe_delete(chat_id, message_id):
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramBadRequest as e:
        if "message to delete not found" not in str(e).lower():
            log.warning("Не удалось удалить сообщение: %s", e)
    except TelegramAPIError:
        log.exception("Ошибка удаления сообщения")

async def publish_due():
    now = datetime.now(timezone.utc)
    chains = query("""
        SELECT * FROM bot_chains
        WHERE next_run <= %s AND busy=FALSE
        ORDER BY next_run
        LIMIT 10
    """, (now,), all_rows=True)

    for chain in chains:
        chat_id = chain["chat_id"]

        query(
            "UPDATE bot_chains SET busy=TRUE WHERE chat_id=%s",
            (chat_id,)
        )

        try:
            rows = query("""
                SELECT * FROM bot_schedules
                WHERE chat_id=%s AND enabled=TRUE
                ORDER BY id
            """, (chat_id,), all_rows=True)

            if not rows:
                query("""
                    UPDATE bot_chains
                    SET next_run=NULL, next_schedule_id=NULL, busy=FALSE
                    WHERE chat_id=%s
                """, (chat_id,))
                continue

            ids = [r["id"] for r in rows]
            current_id = chain["next_schedule_id"]

            if current_id not in ids:
                selected = rows[0]
            else:
                index = ids.index(current_id)
                selected = rows[(index + 1) % len(rows)]

            await safe_delete(chat_id, chain["current_message_id"])
            new_message_id = await send_publication(selected)

            next_row = query("""
                SELECT id FROM bot_schedules
                WHERE chat_id=%s AND enabled=TRUE AND id>%s
                ORDER BY id LIMIT 1
            """, (chat_id, selected["id"]), one=True)

            if not next_row:
                next_row = query("""
                    SELECT id FROM bot_schedules
                    WHERE chat_id=%s AND enabled=TRUE
                    ORDER BY id LIMIT 1
                """, (chat_id,), one=True)

            next_id = next_row["id"] if next_row else None

            query("""
                UPDATE bot_chains
                SET current_message_id=%s,
                    next_schedule_id=%s,
                    next_run=%s,
                    busy=FALSE
                WHERE chat_id=%s
            """, (
                new_message_id,
                next_id,
                now + timedelta(minutes=selected["interval_minutes"]),
                chat_id
            ))

        except Exception:
            log.exception("Ошибка публикации в группе %s", chat_id)
            query("""
                UPDATE bot_chains
                SET next_run=%s, busy=FALSE
                WHERE chat_id=%s
            """, (now + timedelta(minutes=1), chat_id))

async def scheduler():
    while True:
        try:
            await publish_due()
        except Exception:
            log.exception("Ошибка планировщика")
        await asyncio.sleep(5)

async def health(request):
    return web.json_response({"status": "ok", "bot": "moderator-y"})

async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    return runner

async def main():
    init_db()
    runner = await start_web()
    scheduler_task = asyncio.create_task(scheduler())

    try:
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await scheduler_task
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
