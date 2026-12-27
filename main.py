
import asyncio
import logging
import os
import sqlite3
import time

from datetime import datetime
from zoneinfo import ZoneInfo

from aiohttp import web
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)

# =====================================
# НАСТРОЙКИ
# =====================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Kyiv")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN:
    raise RuntimeError("Не указан BOT_TOKEN в Environment Variables")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("bot-moderator")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

tz = ZoneInfo(TIMEZONE)


# =====================================
# БАЗА ДАННЫХ
# =====================================

def connect_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect_db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                chat_title TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                interval_minutes INTEGER NOT NULL,
                next_run REAL NOT NULL,
                enabled INTEGER DEFAULT 1
            )
        """)


def get_group():
    with connect_db() as conn:
        return conn.execute(
            "SELECT * FROM settings WHERE id=1"
        ).fetchone()


def get_schedule(schedule_id):
    with connect_db() as conn:
        return conn.execute(
            "SELECT * FROM schedules WHERE id=?",
            (schedule_id,)
        ).fetchone()


def save_group(chat_id, title):
    with connect_db() as conn:
        conn.execute("""
            INSERT INTO settings(id, chat_id, chat_title)
            VALUES(1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                chat_id=excluded.chat_id,
                chat_title=excluded.chat_title
        """, (chat_id, title))


# =====================================
# СОСТОЯНИЯ
# =====================================

class AddMessage(StatesGroup):
    waiting_text = State()
    waiting_interval = State()


class EditMessage(StatesGroup):
    waiting_text = State()
    waiting_interval = State()


# =====================================
# ПРОВЕРКА АДМИНИСТРАТОРА
# =====================================

async def is_admin(user_id):

    group = get_group()

    if not group:
        return False

    try:
        member = await bot.get_chat_member(
            group["chat_id"],
            user_id
        )

        return member.status in (
            "creator",
            "administrator"
        )

    except Exception:
        return False


async def check_admin(message):

    if not await is_admin(message.from_user.id):

        await message.answer(
            "⛔ Только администраторы подключённой группы "
            "могут управлять сообщениями."
        )

        return False

    return True


async def check_callback_admin(callback):

    if not await is_admin(callback.from_user.id):

        await callback.answer(
            "Нет прав администратора!",
            show_alert=True
        )

        return False

    return True


# =====================================
# КЛАВИАТУРЫ
# =====================================

def main_keyboard():

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Добавить сообщение",
                    callback_data="add"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 Мои сообщения",
                    callback_data="list"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Обновить",
                    callback_data="list"
                )
            ]
        ]
    )


def message_keyboard(schedule_id, enabled):

    if enabled:
        toggle_text = "⏸ Выключить"
        toggle_action = "pause"
    else:
        toggle_text = "▶️ Включить"
        toggle_action = "resume"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=toggle_text,
                    callback_data=f"{toggle_action}:{schedule_id}"
                ),
                InlineKeyboardButton(
                    text="⏱ Интервал",
                    callback_data=f"interval:{schedule_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Изменить текст",
                    callback_data=f"edit:{schedule_id}"
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=f"delete:{schedule_id}"
                )
            ]
        ]
    )


# =====================================
# ГЛАВНОЕ МЕНЮ
# =====================================

async def show_menu(message):

    group = get_group()

    if not group:

        await message.answer(
            "👋 Добро пожаловать в Бот модератор!\n\n"
            "Для начала:\n"
            "1. Добавьте меня в Telegram-группу.\n"
            "2. Назначьте меня администратором.\n"
            "3. В группе выполните команду /bind.\n\n"
            "После этого вернитесь сюда.",
        )

        return

    if not await check_admin(message):
        return

    await message.answer(
        "🤖 БОТ МОДЕРАТОР\n\n"
        f"📢 Группа: {group['chat_title']}\n\n"
        "Выберите действие:",
        reply_markup=main_keyboard()
    )


@dp.message(Command("start"))
async def start(message: Message):

    if message.chat.type != "private":
        await message.answer(
            "Откройте личный чат со мной."
        )
        return

    await show_menu(message)


@dp.message(Command("help"))
async def help_command(message: Message):

    await show_menu(message)


# =====================================
# ПОДКЛЮЧЕНИЕ ГРУППЫ
# =====================================

@dp.message(Command("bind"))
async def bind_group(message: Message):

    if message.chat.type not in ("group", "supergroup"):

        await message.answer(
            "Команду /bind нужно отправить в группе."
        )
        return

    member = await bot.get_chat_member(
        message.chat.id,
        message.from_user.id
    )

    if member.status not in ("creator", "administrator"):

        await message.answer(
            "⛔ Подключить группу может только администратор."
        )
        return

    bot_info = await bot.get_me()

    bot_member = await bot.get_chat_member(
        message.chat.id,
        bot_info.id
    )

    if bot_member.status not in ("creator", "administrator"):

        await message.answer(
            "Сначала назначьте бота администратором группы "
            "с правом отправки сообщений."
        )
        return

    save_group(
        message.chat.id,
        message.chat.title or str(message.chat.id)
    )

    await message.answer(
        "✅ Группа успешно подключена!\n\n"
        "Теперь откройте личный чат с ботом "
        "и отправьте /start."
    )


# =====================================
# ДОБАВЛЕНИЕ СООБЩЕНИЯ
# =====================================

async def begin_add(message, state):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        return

    await state.set_state(AddMessage.waiting_text)

    await message.answer(
        "➕ ДОБАВЛЕНИЕ СООБЩЕНИЯ\n\n"
        "Отправьте текст, который бот должен "
        "повторять в группе."
    )


@dp.message(Command("add"))
async def add_command(message: Message, state: FSMContext):

    await begin_add(message, state)


@dp.callback_query(F.data == "add")
async def add_button(callback: CallbackQuery, state: FSMContext):

    if not await check_callback_admin(callback):
        return

    await state.set_state(AddMessage.waiting_text)

    await callback.message.answer(
        "✏️ Отправьте текст нового сообщения."
    )

    await callback.answer()


@dp.message(AddMessage.waiting_text)
async def receive_text(message: Message, state: FSMContext):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        await state.clear()
        return

    if not message.text or len(message.text) > 4096:

        await message.answer(
            "Отправьте текстовое сообщение до 4096 символов."
        )
        return

    await state.update_data(text=message.text)

    await state.set_state(AddMessage.waiting_interval)

    await message.answer(
        "⏱ Теперь укажите интервал повторения в минутах.\n\n"
        "Например: 30\n\n"
        "Это означает, что сообщение будет отправляться "
        "каждые 30 минут."
    )


@dp.message(AddMessage.waiting_interval)
async def receive_interval(message: Message, state: FSMContext):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        await state.clear()
        return

    try:
        minutes = int((message.text or "").strip())

        if not 1 <= minutes <= 525600:
            raise ValueError

    except ValueError:

        await message.answer(
            "Введите число от 1 до 525600."
        )
        return

    data = await state.get_data()

    next_run = time.time() + minutes * 60

    with connect_db() as conn:

        cursor = conn.execute("""
            INSERT INTO schedules(
                text,
                interval_minutes,
                next_run,
                enabled
            )
            VALUES(?,?,?,1)
        """, (
            data["text"],
            minutes,
            next_run
        ))

        schedule_id = cursor.lastrowid

    await state.clear()

    await message.answer(
        f"✅ СООБЩЕНИЕ ДОБАВЛЕНО!\n\n"
        f"🆔 Номер: {schedule_id}\n"
        f"⏱ Интервал: {minutes} минут\n"
        f"🟢 Статус: Включено\n\n"
        f"Первая отправка произойдёт через {minutes} минут.",
        reply_markup=main_keyboard()
    )


# =====================================
# СПИСОК СООБЩЕНИЙ
# =====================================

async def show_schedules(message):

    if not await check_admin(message):
        return

    with connect_db() as conn:

        rows = conn.execute(
            "SELECT * FROM schedules ORDER BY id"
        ).fetchall()

    if not rows:

        await message.answer(
            "📭 Пока нет повторяющихся сообщений.\n\n"
            "Нажмите «Добавить сообщение».",
            reply_markup=main_keyboard()
        )
        return

    for row in rows:

        enabled = bool(row["enabled"])

        status = (
            "🟢 Включено"
            if enabled
            else "⏸ Выключено"
        )

        if enabled:

            next_time = datetime.fromtimestamp(
                row["next_run"],
                tz
            ).strftime("%d.%m.%Y в %H:%M")

        else:

            next_time = "Не запланирована"

        await message.answer(
            f"📌 СООБЩЕНИЕ №{row['id']}\n\n"
            f"{status}\n"
            f"⏱ Каждые: {row['interval_minutes']} минут\n"
            f"🕒 Следующая отправка: {next_time}\n\n"
            f"📝 Текст:\n{row['text']}",
            reply_markup=message_keyboard(
                row["id"],
                enabled
            )
        )


@dp.message(Command("list"))
async def list_command(message: Message):

    if message.chat.type != "private":
        return

    await show_schedules(message)


@dp.callback_query(F.data == "list")
async def list_button(callback: CallbackQuery):

    if not await check_callback_admin(callback):
        return

    await show_schedules(callback.message)

    await callback.answer()


# =====================================
# ВКЛЮЧЕНИЕ И ВЫКЛЮЧЕНИЕ
# =====================================

@dp.callback_query(F.data.startswith("pause:"))
async def pause_schedule(callback: CallbackQuery):

    if not await check_callback_admin(callback):
        return

    schedule_id = int(callback.data.split(":")[1])

    row = get_schedule(schedule_id)

    if not row:
        await callback.answer("Сообщение не найдено.")
        return

    with connect_db() as conn:

        conn.execute(
            "UPDATE schedules SET enabled=0 WHERE id=?",
            (schedule_id,)
        )

    await callback.message.edit_reply_markup(
        reply_markup=message_keyboard(
            schedule_id,
            False
        )
    )

    await callback.answer("⏸ Сообщение выключено")


@dp.callback_query(F.data.startswith("resume:"))
async def resume_schedule(callback: CallbackQuery):

    if not await check_callback_admin(callback):
        return

    schedule_id = int(callback.data.split(":")[1])

    row = get_schedule(schedule_id)

    if not row:
        await callback.answer("Сообщение не найдено.")
        return

    next_run = time.time() + row["interval_minutes"] * 60

    with connect_db() as conn:

        conn.execute("""
            UPDATE schedules
            SET enabled=1, next_run=?
            WHERE id=?
        """, (next_run, schedule_id))

    await callback.message.edit_reply_markup(
        reply_markup=message_keyboard(
            schedule_id,
            True
        )
    )

    await callback.answer("▶️ Сообщение включено")


# =====================================
# УДАЛЕНИЕ
# =====================================

@dp.callback_query(F.data.startswith("delete:"))
async def delete_schedule(callback: CallbackQuery):

    if not await check_callback_admin(callback):
        return

    schedule_id = int(callback.data.split(":")[1])

    with connect_db() as conn:

        cursor = conn.execute(
            "DELETE FROM schedules WHERE id=?",
            (schedule_id,)
        )

    if cursor.rowcount:

        await callback.message.edit_text(
            f"🗑 Сообщение №{schedule_id} удалено."
        )

        await callback.answer("Удалено")

    else:

        await callback.answer(
            "Сообщение не найдено.",
            show_alert=True
        )


# =====================================
# ИЗМЕНЕНИЕ ИНТЕРВАЛА
# =====================================

@dp.callback_query(F.data.startswith("interval:"))
async def edit_interval_start(
    callback: CallbackQuery,
    state: FSMContext
):

    if not await check_callback_admin(callback):
        return

    schedule_id = int(callback.data.split(":")[1])

    if not get_schedule(schedule_id):

        await callback.answer(
            "Сообщение не найдено.",
            show_alert=True
        )
        return

    await state.update_data(schedule_id=schedule_id)

    await state.set_state(EditMessage.waiting_interval)

    await callback.message.answer(
        f"⏱ Введите новый интервал для сообщения №{schedule_id}."
    )

    await callback.answer()


@dp.message(EditMessage.waiting_interval)
async def edit_interval_finish(message: Message, state: FSMContext):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        await state.clear()
        return

    try:
        minutes = int((message.text or "").strip())

        if not 1 <= minutes <= 525600:
            raise ValueError

    except ValueError:

        await message.answer(
            "Введите число от 1 до 525600."
        )
        return

    data = await state.get_data()

    schedule_id = data["schedule_id"]

    next_run = time.time() + minutes * 60

    with connect_db() as conn:

        cursor = conn.execute("""
            UPDATE schedules
            SET interval_minutes=?, next_run=?
            WHERE id=?
        """, (
            minutes,
            next_run,
            schedule_id
        ))

    await state.clear()

    if cursor.rowcount:

        await message.answer(
            f"✅ Интервал сообщения №{schedule_id} изменён.\n"
            f"Новый интервал: {minutes} минут."
        )

    else:

        await message.answer("Сообщение не найдено.")


# =====================================
# ИЗМЕНЕНИЕ ТЕКСТА
# =====================================

@dp.callback_query(F.data.startswith("edit:"))
async def edit_text_start(
    callback: CallbackQuery,
    state: FSMContext
):

    if not await check_callback_admin(callback):
        return

    schedule_id = int(callback.data.split(":")[1])

    if not get_schedule(schedule_id):

        await callback.answer(
            "Сообщение не найдено.",
            show_alert=True
        )
        return

    await state.update_data(schedule_id=schedule_id)

    await state.set_state(EditMessage.waiting_text)

    await callback.message.answer(
        f"✏️ Отправьте новый текст для сообщения №{schedule_id}."
    )

    await callback.answer()


@dp.message(EditMessage.waiting_text)
async def edit_text_finish(message: Message, state: FSMContext):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        await state.clear()
        return

    if not message.text or len(message.text) > 4096:

        await message.answer(
            "Отправьте текст до 4096 символов."
        )
        return

    data = await state.get_data()

    schedule_id = data["schedule_id"]

    with connect_db() as conn:

        cursor = conn.execute(
            "UPDATE schedules SET text=? WHERE id=?",
            (message.text, schedule_id)
        )

    await state.clear()

    if cursor.rowcount:

        await message.answer(
            f"✅ Текст сообщения №{schedule_id} изменён."
        )

    else:

        await message.answer("Сообщение не найдено.")


# =====================================
# КОМАНДЫ УПРАВЛЕНИЯ
# =====================================

@dp.message(Command("pause"))
async def pause_command(
    message: Message,
    command: CommandObject
):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        return

    try:
        schedule_id = int(command.args.strip())
    except (ValueError, AttributeError):
        await message.answer("Пример: /pause 1")
        return

    row = get_schedule(schedule_id)

    if not row:
        await message.answer("Сообщение не найдено.")
        return

    with connect_db() as conn:
        conn.execute(
            "UPDATE schedules SET enabled=0 WHERE id=?",
            (schedule_id,)
        )

    await message.answer("⏸ Сообщение выключено.")


@dp.message(Command("resume"))
async def resume_command(
    message: Message,
    command: CommandObject
):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        return

    try:
        schedule_id = int(command.args.strip())
    except (ValueError, AttributeError):
        await message.answer("Пример: /resume 1")
        return

    row = get_schedule(schedule_id)

    if not row:
        await message.answer("Сообщение не найдено.")
        return

    next_run = time.time() + row["interval_minutes"] * 60

    with connect_db() as conn:
        conn.execute("""
            UPDATE schedules
            SET enabled=1, next_run=?
            WHERE id=?
        """, (next_run, schedule_id))

    await message.answer("▶️ Сообщение включено.")


@dp.message(Command("delete"))
async def delete_command(
    message: Message,
    command: CommandObject
):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        return

    try:
        schedule_id = int(command.args.strip())
    except (ValueError, AttributeError):
        await message.answer("Пример: /delete 1")
        return

    with connect_db() as conn:

        cursor = conn.execute(
            "DELETE FROM schedules WHERE id=?",
            (schedule_id,)
        )

    await message.answer(
        "🗑 Удалено."
        if cursor.rowcount
        else "Сообщение не найдено."
    )


@dp.message(Command("interval"))
async def interval_command(
    message: Message,
    command: CommandObject
):

    if message.chat.type != "private":
        return

    if not await check_admin(message):
        return

    try:
        schedule_id, minutes = map(
            int,
            command.args.split()
        )

        if not 1 <= minutes <= 525600:
            raise ValueError

    except (ValueError, AttributeError):
        await message.answer(
            "Формат: /interval ID МИНУТЫ\n"
            "Например: /interval 1 30"
        )
        return

    next_run = time.time() + minutes * 60

    with connect_db() as conn:

        cursor = conn.execute("""
            UPDATE schedules
            SET interval_minutes=?, next_run=?
            WHERE id=?
        """, (
            minutes,
            next_run,
            schedule_id
        ))

    await message.answer(
        "✅ Интервал изменён."
        if cursor.rowcount
        else "Сообщение не найдено."
    )


# =====================================
# НЕЗАВИСИМЫЕ ТАЙМЕРЫ
# =====================================

async def scheduler():

    while True:

        try:

            group = get_group()

            if group:

                now = time.time()

                with connect_db() as conn:

                    rows = conn.execute("""
                        SELECT *
                        FROM schedules
                        WHERE enabled=1 AND next_run<=?
                        ORDER BY next_run
                    """, (now,)).fetchall()

                for row in rows:

                    # Сначала назначаем следующее время.
                    # Каждый таймер работает независимо.

                    next_run = (
                        time.time()
                        + row["interval_minutes"] * 60
                    )

                    with connect_db() as conn:

                        conn.execute("""
                            UPDATE schedules
                            SET next_run=?
                            WHERE id=? AND enabled=1
                        """, (
                            next_run,
                            row["id"]
                        ))

                    try:

                        await bot.send_message(
                            group["chat_id"],
                            row["text"]
                        )

                        log.info(
                            "Sent scheduled message %s",
                            row["id"]
                        )

                    except Exception:

                        log.exception(
                            "Failed to send message %s",
                            row["id"]
                        )

        except Exception:

            log.exception("Scheduler error")

        await asyncio.sleep(5)


# =====================================
# HTTP SERVER ДЛЯ RENDER
# =====================================

async def home(request):

    return web.Response(
        text="BOT MODERATOR IS RUNNING",
        content_type="text/plain"
    )


async def health(request):

    return web.json_response({
        "status": "ok",
        "service": "bot-moderator"
    })


async def start_web_server():

    app = web.Application()

    app.router.add_get("/", home)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)

    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        PORT
    )

    await site.start()

    log.info("Web server started on port %s", PORT)

    return runner


# =====================================
# ЗАПУСК
# =====================================

async def main():

    init_db()

    runner = await start_web_server()

    scheduler_task = asyncio.create_task(
        scheduler()
    )

    try:

        log.info("BOT MODERATOR STARTED")

        await dp.start_polling(bot)

    finally:

        scheduler_task.cancel()

        await asyncio.gather(
            scheduler_task,
            return_exceptions=True
        )

        await runner.cleanup()

        await bot.session.close()


if __name__ == "__main__":

    asyncio.run(main())
