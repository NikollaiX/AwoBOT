import os
import logging
import sqlite3
import asyncio

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from google import genai

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("gemini-bot")

# ---------- config ----------

TG_TOKEN = os.environ["TG_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DB_PATH = os.environ.get("DB_PATH", "bot.db")
MAX_CONTEXT_TOKENS = int(os.environ.get("MAX_CONTEXT_TOKENS", "8000"))

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()
client = genai.Client(api_key=GEMINI_API_KEY)

# key -> (model id, label показанный пользователю)
MODELS = {
    "flash_lite": ("gemini-2.5-flash-lite", "Flash-Lite (быстро, бесплатно)"),
    "flash": ("gemini-3-flash", "3 Flash"),
    "flash35": ("gemini-3.5-flash", "3.5 Flash"),
    "pro": ("gemini-3.1-pro", "3.1 Pro (платно)"),
}
DEFAULT_MODEL_KEY = "flash"

# выбранная модель на чат, в памяти (хочешь — перенеси в таблицу chat_settings)
user_model: dict[int, str] = {}

# ---------- DB ----------


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS active_session (
            chat_id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


db = db_connect()

# ---------- session helpers ----------


def new_session(chat_id: int) -> int:
    cur = db.execute(
        "INSERT INTO sessions (chat_id, title) VALUES (?, NULL)", (chat_id,)
    )
    session_id = cur.lastrowid
    db.execute(
        "INSERT OR REPLACE INTO active_session (chat_id, session_id) VALUES (?, ?)",
        (chat_id, session_id),
    )
    db.commit()
    return session_id


def get_active_session(chat_id: int) -> int:
    row = db.execute(
        "SELECT session_id FROM active_session WHERE chat_id=?", (chat_id,)
    ).fetchone()
    if row:
        return row[0]
    return new_session(chat_id)


def set_active_session(chat_id: int, session_id: int) -> None:
    db.execute(
        "INSERT OR REPLACE INTO active_session (chat_id, session_id) VALUES (?, ?)",
        (chat_id, session_id),
    )
    db.commit()


def maybe_set_title(session_id: int, first_message: str) -> None:
    row = db.execute(
        "SELECT title FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    if row and row[0] is None:
        title = first_message.strip().replace("\n", " ")[:40] or "Без названия"
        db.execute("UPDATE sessions SET title=? WHERE session_id=?", (title, session_id))
        db.commit()


def rename_session(session_id: int, new_title: str) -> None:
    db.execute(
        "UPDATE sessions SET title=? WHERE session_id=?",
        (new_title.strip()[:40], session_id),
    )
    db.commit()


def list_sessions(chat_id: int, limit: int = 10):
    return db.execute(
        "SELECT session_id, title, created_at FROM sessions "
        "WHERE chat_id=? ORDER BY session_id DESC LIMIT ?",
        (chat_id, limit),
    ).fetchall()


def save_message(session_id: int, role: str, content: str) -> None:
    db.execute(
        "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
        (session_id, role, content),
    )
    db.commit()


def get_history(session_id: int):
    rows = db.execute(
        "SELECT role, content FROM messages WHERE session_id=? ORDER BY id",
        (session_id,),
    ).fetchall()
    return [{"role": role, "parts": [{"text": content}]} for role, content in rows]


def trim_by_tokens(history: list, max_tokens: int = MAX_CONTEXT_TOKENS) -> list:
    """Грубая оценка: ~4 символа на токен. Берём сообщения с конца,
    пока не упрёмся в лимит. Всегда оставляем хотя бы последнее."""
    total = 0
    trimmed: list = []
    for msg in reversed(history):
        text = msg["parts"][0]["text"]
        total += max(1, len(text) // 4)
        if total > max_tokens and trimmed:
            break
        trimmed.insert(0, msg)
    return trimmed


# ---------- keyboards ----------


def model_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"m:{key}")]
            for key, (_, label) in MODELS.items()
        ]
    )


def sessions_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    rows = list_sessions(chat_id)
    buttons = [
        [InlineKeyboardButton(text=f"{title or 'Без названия'} ({created_at})", callback_data=f"s:{sid}")]
        for sid, title, created_at in rows
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------- handlers ----------


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    get_active_session(message.chat.id)
    await message.answer(
        "Привет! Я бот на Gemini.\n\n"
        "Команды:\n"
        "/model — выбрать модель\n"
        "/new — начать новый чат (чистая память)\n"
        "/sessions — список прошлых чатов\n"
        "/rename <название> — переименовать текущий чат"
    )


@dp.message(Command("model"))
async def cmd_model(message: types.Message):
    await message.answer("Выбери модель:", reply_markup=model_keyboard())


@dp.callback_query(F.data.startswith("m:"))
async def cb_model(call: types.CallbackQuery):
    key = call.data.split(":", 1)[1]
    user_model[call.message.chat.id] = key
    model_name, label = MODELS[key]
    await call.answer(f"Модель: {label}")
    await call.message.edit_text(f"Текущая модель: {label}\n({model_name})")


@dp.message(Command("new"))
async def cmd_new(message: types.Message):
    new_session(message.chat.id)
    await message.answer("Начат новый чат. Память чистая.")


@dp.message(Command("sessions"))
async def cmd_sessions(message: types.Message):
    kb = sessions_keyboard(message.chat.id)
    if not kb.inline_keyboard:
        await message.answer("Чатов пока нет.")
        return
    await message.answer("Твои чаты:", reply_markup=kb)


@dp.callback_query(F.data.startswith("s:"))
async def cb_switch_session(call: types.CallbackQuery):
    session_id = int(call.data.split(":", 1)[1])
    set_active_session(call.message.chat.id, session_id)
    await call.answer("Переключено")
    await call.message.edit_text("Переключено на выбранный чат.")


@dp.message(Command("rename"))
async def cmd_rename(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /rename Новое название")
        return
    session_id = get_active_session(message.chat.id)
    rename_session(session_id, parts[1])
    await message.answer(f"Переименовано: {parts[1].strip()[:40]}")


@dp.message()
async def handle_msg(message: types.Message):
    if not message.text:
        await message.answer("Я понимаю только текст.")
        return

    chat_id = message.chat.id
    session_id = get_active_session(chat_id)
    maybe_set_title(session_id, message.text)
    save_message(session_id, "user", message.text)

    history = get_history(session_id)
    history = trim_by_tokens(history)

    model_key = user_model.get(chat_id, DEFAULT_MODEL_KEY)
    model_name, _ = MODELS[model_key]

    await bot.send_chat_action(chat_id, "typing")

    try:
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=model_name,
            contents=history,
        )
        answer = resp.text or "(пустой ответ)"
    except Exception as e:
        log.exception("Gemini request failed")
        answer = f"Ошибка при обращении к Gemini: {e}"

    save_message(session_id, "model", answer)
    await message.answer(answer)


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
