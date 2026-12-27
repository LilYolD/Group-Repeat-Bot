
import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Kyiv")

if not TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в файле .env")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("moderator-bot")

bot = Bot(TOKEN)
dp = Dispatcher()
tz = ZoneInfo(TIMEZONE)


# ---------------- DATABASE ----------------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1),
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
                enabled INTEGER NOT NULL DEFAULT 1
            )
        """)


def get_target():
    with db() as conn:
        return conn.execute(
            "SELECT * FROM settings WHERE id=1"
        ).fetchone()


def set_target(chat_id, title):
    with db() as conn:
        conn.execute("""
            INSERT INTO settings(id, chat_id, chat_title)
            VALUES(1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
            chat_id=excluded.chat_id,
            chat_title=excluded.chat_title
        """, (chat_id, title))


# ---------------- ACCESS ----------------

async def is_group_admin(user_id):
    target = get_target()

    if not target:
        return False

    try:
        member = await bot.get_chat_member(
            target["chat_id"], user_id
        )

        return member.status in ("creator", "administrator")

    except Exception:
        return False


async def require_admin(message):
    if not await is_group_admin(message.from_user.id):
        await message.answer(
            "⛔ Управлять ботом могут только "
            "администраторы подключённой группы."
        )
        return False

    return True


async def callback_admin(callback):
    if not await is_group_admin(callback.from_user.id):
        await callback.answer(
            "Нет прав администратора",
            show_alert=True
        )
        return False

    return True


# ---------------- STATES ----------------

class AddFlow(StatesGroup):
    waiting_text = State()
    waiting_interval = State()


class EditTextFlow(StatesGroup):
    waiting_text = State()


class EditIntervalFlow(StatesGroup):
    waiting_interval = State()


# ---------------- START ----------------

@dp.message(Command("start"))
async def start(message: Message):

    if message.chat.type != "private":
        await message.answer(
            "Для подключения группы используйте /bind."
        )
        return

    target = get_target()

    if not target:
        await message.answer(
            "Привет! Я бот повторяющихся сообщений.\n\n"
            "1. Добавьте меня в группу.\n"
            "2. Назначьте администратором.\n"
            "3. В группе выполните /bind.\n"
            "4. Вернитесь сюда и нажмите /start."
        )
        return

    if not await is_group_admin(message.from_user.id):
        await message.answer(
            "Доступ разрешён только администраторам группы."
        )
        return

    await message.answer(
        f"✅ Группа: {target['chat_title']}\n\n"
        "Команды:\n"
        "/add — добавить сообщение\n"
        "/list — список сообщений\n"
        "/pause ID — выключить\n"
        "/resume ID — включить\n"
        "/interval ID МИНУТЫ — изменить интервал\n"
        "/delete ID — удалить\n"
        "/help — помощь"
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await start(message)


# ---------------- CONNECT GROUP ----------------

@dp.message(Command("bind"))
async def bind(message: Message):

    if message.chat.type not in ("group", "supergroup"):
        await message.answer(
            "Команду /bind нужно выполнить в группе."
        )
        return

    member = await bot.get_chat_member(
        message.chat.id,
        message.from_user.id
    )

    if member.status not in ("creator", "administrator"):
        await message.answer(
            "Подключить группу может только администратор."
        )
        return

    me = await bot.get_me()

    bot_member = await bot.get_chat_member(
        message.chat.id,
        me.id
    )

    if bot_member.status not in ("creator", "administrator"):
        await message.answer(
            "Сначала назначьте бота администратором "
            "с правом отправки сообщений."
        )
        return

    set_target(
        message.chat.id,
        message.chat.title or str(message.chat.id)
    )

    await message.answer(
        "✅ Группа успешно подключена!\n"
        "Теперь откройте личный чат с ботом."
    )


# ---------------- ADD MESSAGE ----------------

@dp.message(Command("add"))
async def add_start(message: Message, state: FSMContext):

    if message.chat.type != "private":
        await message.answer(
            "Добавляйте сообщения в личном чате с ботом."
        )
        return

    if not await require_admin(message):
        return

    await state.set_state(AddFlow.waiting_text)

    await message.answer(
        "✏️ Отправьте текст нового сообщения."
    )


@dp.message(AddFlow.waiting_text)
async def add_text(message: Message, state: FSMContext):

    if not await require_admin(message):
        await state.clear()
        return

    if not message.text:
        await message.answer("Отправьте обычный текст.")
        return

    if len(message.text) > 4096:
        await message.answer("Максимум 4096 символов.")
        return

    await state.update_data(text=message.text)
    await state.set_state(AddFlow.waiting_interval)

    await message.answer(
        "⏱ Через сколько минут повторять сообщение?\n"
        "Например: 30"
    )


@dp.message(AddFlow.waiting_interval)
async def add_interval(message: Message, state: FSMContext):

    if not await require_admin(message):
        await state.clear()
        return

    try:
        minutes = int(message.text.strip())

        if minutes < 1 or minutes > 525600:
            raise ValueError

    except (ValueError, AttributeError):
        await message.answer(
            "Введите число минут от 1 до 525600."
        )
        return

    data = await state.get_data()

    next_run = time.time() + minutes * 60

    with db() as conn:
        cur = conn.execute("""
            INSERT INTO schedules
            (text, interval_minutes, next_run, enabled)
            VALUES (?, ?, ?, 1)
        """, (data["text"], minutes, next_run))

        sid = cur.lastrowid

    await state.clear()

    await message.answer(
        f"✅ Сообщение №{sid} добавлено!\n\n"
        f"Интервал: {minutes} минут\n"
        f"Первая отправка: через {minutes} минут.\n\n"
        "Добавить ещё: /add"
    )


# ---------------- MESSAGE BUTTONS ----------------

def schedule_keyboard(sid, enabled):

    toggle_text = (
        "⏸ Выключить" if enabled else "▶️ Включить"
    )

    toggle_action = (
        "pause" if enabled else "resume"
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=toggle_text,
                    callback_data=f"{toggle_action}:{sid}"
                ),
                InlineKeyboardButton(
                    text="⏱ Интервал",
                    callback_data=f"editint:{sid}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Изменить текст",
                    callback_data=f"edittext:{sid}"
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=f"delete:{sid}"
                )
            ]
        ]
    )


# ---------------- LIST ----------------

@dp.message(Command("list"))
async def list_schedules(message: Message):

    if message.chat.type != "private":
        return

    if not await require_admin(message):
        return

    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM schedules ORDER BY id"
        ).fetchall()

    if not rows:
        await message.answer(
            "Пока нет сообщений.\nИспользуйте /add"
        )
        return

    for row in rows:

        status = (
            "🟢 Включено"
            if row["enabled"]
            else "⏸ Выключено"
        )

        next_time = (
            datetime.fromtimestamp(
                row["next_run"], tz
            ).strftime("%d.%m.%Y %H:%M")
            if row["enabled"]
            else "Не запланирована"
        )

        await message.answer(
            f"📌 Сообщение №{row['id']}\n"
            f"{status}\n"
            f"Интервал: {row['interval_minutes']} минут\n"
            f"Следующая отправка: {next_time}\n\n"
            f"{row['text'][:700]}",
            reply_markup=schedule_keyboard(
                row["id"],
                bool(row["enabled"])
            )
        )


# ---------------- TOGGLE ----------------

@dp.callback_query(F.data.startswith(("pause:", "resume:")))
async def toggle_schedule(callback: CallbackQuery):

    if not await callback_admin(callback):
        return

    action, raw_id = callback.data.split(":")
    sid = int(raw_id)

    enabled = 0 if action == "pause" else 1

    with db() as conn:

        row = conn.execute(
            "SELECT * FROM schedules WHERE id=?",
            (sid,)
        ).fetchone()

        if not row:
            await callback.answer(
                "Сообщение не найдено",
                show_alert=True
            )
            return

        next_run = (
            time.time() + row["interval_minutes"] * 60
            if enabled
            else row["next_run"]
        )

        conn.execute("""
            UPDATE schedules
            SET enabled=?, next_run=?
            WHERE id=?
        """, (enabled, next_run, sid))

    await callback.answer("Готово")

    await callback.message.edit_reply_markup(
        reply_markup=schedule_keyboard(sid, bool(enabled))
    )


# ---------------- DELETE ----------------

@dp.callback_query(F.data.startswith("delete:"))
async def delete_schedule(callback: CallbackQuery):

    if not await callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    with db() as conn:
        conn.execute(
            "DELETE FROM schedules WHERE id=?",
            (sid,)
        )

    await callback.answer("Удалено")

    await callback.message.edit_text(
        f"🗑 Сообщение №{sid} удалено."
    )


# ---------------- EDIT INTERVAL ----------------

@dp.callback_query(F.data.startswith("editint:"))
async def edit_interval_start(
    callback: CallbackQuery,
    state: FSMContext
):

    if not await callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    await state.update_data(schedule_id=sid)

    await state.set_state(
        EditIntervalFlow.waiting_interval
    )

    await callback.message.answer(
        f"Введите новый интервал в минутах "
        f"для сообщения №{sid}."
    )

    await callback.answer()


@dp.message(EditIntervalFlow.waiting_interval)
async def edit_interval_finish(
    message: Message,
    state: FSMContext
):

    if not await require_admin(message):
        await state.clear()
        return

    try:
        minutes = int(message.text.strip())

        if minutes < 1 or minutes > 525600:
            raise ValueError

    except (ValueError, AttributeError):
        await message.answer("Введите корректное число минут.")
        return

    data = await state.get_data()
    sid = data["schedule_id"]

    with db() as conn:
        cur = conn.execute("""
            UPDATE schedules
            SET interval_minutes=?, next_run=?
            WHERE id=?
        """, (
            minutes,
            time.time() + minutes * 60,
            sid
        ))

    await state.clear()

    await message.answer(
        "✅ Интервал изменён."
        if cur.rowcount
        else "Сообщение не найдено."
    )


# ---------------- EDIT TEXT ----------------

@dp.callback_query(F.data.startswith("edittext:"))
async def edit_text_start(
    callback: CallbackQuery,
    state: FSMContext
):

    if not await callback_admin(callback):
        return

    sid = int(callback.data.split(":")[1])

    await state.update_data(schedule_id=sid)

    await state.set_state(
        EditTextFlow.waiting_text
    )

    await callback.message.answer(
        f"Отправьте новый текст для сообщения №{sid}."
    )

    await callback.answer()


@dp.message(EditTextFlow.waiting_text)
async def edit_text_finish(
    message: Message,
    state: FSMContext
):

    if not await require_admin(message):
        await state.clear()
        return

    if not message.text or len(message.text) > 4096:
        await message.answer("Отправьте текст до 4096 символов.")
        return

    sid = (await state.get_data())["schedule_id"]

    with db() as conn:
        cur = conn.execute(
            "UPDATE schedules SET text=? WHERE id=?",
            (message.text, sid)
        )

    await state.clear()

    await message.answer(
        "✅ Текст изменён."
        if cur.rowcount
        else "Сообщение не найдено."
    )


# ---------------- TEXT COMMANDS ----------------

@dp.message(Command("pause"))
async def pause_command(
    message: Message,
    command: CommandObject
):
    await simple_toggle(message, command, False)


@dp.message(Command("resume"))
async def resume_command(
    message: Message,
    command: CommandObject
):
    await simple_toggle(message, command, True)


async def simple_toggle(message, command, enabled):

    if message.chat.type != "private":
        return

    if not await require_admin(message):
        return

    try:
        sid = int(command.args.strip())
    except (ValueError, AttributeError):
        await message.answer(
            "Укажите ID. Например: /pause 2"
        )
        return

    with db() as conn:

        row = conn.execute(
            "SELECT interval_minutes FROM schedules WHERE id=?",
            (sid,)
        ).fetchone()

        if not row:
            await message.answer("Сообщение не найдено.")
            return

        next_run = (
            time.time() + row["interval_minutes"] * 60
            if enabled
            else time.time()
        )

        conn.execute("""
            UPDATE schedules
            SET enabled=?, next_run=?
            WHERE id=?
        """, (int(enabled), next_run, sid))

    await message.answer(
        "▶️ Включено."
        if enabled
        else "⏸ Выключено."
    )


@dp.message(Command("delete"))
async def delete_command(
    message: Message,
    command: CommandObject
):

    if message.chat.type != "private":
        return

    if not await require_admin(message):
        return

    try:
        sid = int(command.args.strip())
    except (ValueError, AttributeError):
        await message.answer(
            "Пример: /delete 2"
        )
        return

    with db() as conn:
        cur = conn.execute(
            "DELETE FROM schedules WHERE id=?",
            (sid,)
        )

    await message.answer(
        "🗑 Удалено."
        if cur.rowcount
        else "Сообщение не найдено."
    )


@dp.message(Command("interval"))
async def interval_command(
    message: Message,
    command: CommandObject
):

    if message.chat.type != "private":
        return

    if not await require_admin(message):
        return

    try:
        sid, minutes = map(
            int, command.args.split()
        )

        if minutes < 1 or minutes > 525600:
            raise ValueError

    except (ValueError, AttributeError):
        await message.answer(
            "Формат: /interval ID МИНУТЫ\n"
            "Пример: /interval 2 45"
        )
        return

    with db() as conn:
        cur = conn.execute("""
            UPDATE schedules
            SET interval_minutes=?, next_run=?
            WHERE id=?
        """, (
            minutes,
            time.time() + minutes * 60,
            sid
        ))

    await message.answer(
        "✅ Интервал изменён."
        if cur.rowcount
        else "Сообщение не найдено."
    )


# ---------------- SENDING TIMER ----------------

async def sender_loop():

    while True:

        try:
            target = get_target()

            if target:

                now = time.time()

                with db() as conn:
                    due = conn.execute("""
                        SELECT *
                        FROM schedules
                        WHERE enabled=1 AND next_run<=?
                        ORDER BY next_run
                    """, (now,)).fetchall()

                for row in due:

                    next_run = (
                        time.time()
                        + row["interval_minutes"] * 60
                    )

                    with db() as conn:
                        conn.execute("""
                            UPDATE schedules
                            SET next_run=?
                            WHERE id=? AND enabled=1
                        """, (next_run, row["id"]))

                    try:
                        await bot.send_message(
                            target["chat_id"],
                            row["text"]
                        )

                    except Exception:
                        log.exception(
                            "Ошибка отправки сообщения %s",
                            row["id"]
                        )

        except Exception:
            log.exception("Ошибка таймера")

        await asyncio.sleep(5)


# ---------------- START BOT ----------------

async def main():

    init_db()

    asyncio.create_task(sender_loop())

    log.info("Moderator bot started")

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
