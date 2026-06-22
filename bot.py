import os
import logging
import asyncio
import base64
import hashlib
import aiosqlite

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, InlineQueryResultArticle, InputTextMessageContent

from google import genai
from google.genai import types as genai_types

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

# --- НАСТРОЙКИ ВАЙТЛИСТА (по ID) ---
# Впиши сюда свой ID и ID друзей (это числа, поэтому без кавычек)
ALLOWED_IDS = [598431660, 156206322, 5659439972]

dp.message.filter(F.from_user.id.in_(ALLOWED_IDS))
dp.callback_query.filter(F.from_user.id.in_(ALLOWED_IDS))
dp.inline_query.filter(F.from_user.id.in_(ALLOWED_IDS))
# ---------------------------

# key -> (model id, label показанный пользователю)
MODELS = {
    "flash_lite": ("gemini-2.5-flash-lite", "Flash-Lite (быстро, бесплатно)"),
    "flash35": ("gemini-3.5-flash", "3.5 Flash"),
    "pro": ("gemini-3.1-pro", "3.1 Pro (платно)"),
}
DEFAULT_MODEL_KEY = "flash35"

# ориентировочная цена за 1М токенов (input, output), USD.
PRICING = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (1.50, 9.00),
    "gemini-3.1-pro": (2.00, 12.00),
}

# Глобальная переменная для пула БД
db: aiosqlite.Connection = None

# ---------- DB ----------

async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await db.execute(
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
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS active_session (
            chat_id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL
        )
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            session_id INTEGER NOT NULL,
            model TEXT NOT NULL,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            cost REAL NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS user_settings (
            chat_id INTEGER PRIMARY KEY,
            model_key TEXT NOT NULL
        )
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS user_search_settings (
            chat_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    await db.commit()


# ---------- session & settings helpers ----------

async def get_user_model(chat_id: int) -> str:
    async with db.execute("SELECT model_key FROM user_settings WHERE chat_id=?", (chat_id,)) as cursor:
        row = await cursor.fetchone()
        if row:
            return row[0]
        return DEFAULT_MODEL_KEY


async def set_user_model(chat_id: int, model_key: str) -> None:
    await db.execute(
        "INSERT OR REPLACE INTO user_settings (chat_id, model_key) VALUES (?, ?)",
        (chat_id, model_key),
    )
    await db.commit()


async def get_search_enabled(chat_id: int) -> bool:
    async with db.execute(
        "SELECT enabled FROM user_search_settings WHERE chat_id=?", (chat_id,)
    ) as cursor:
        row = await cursor.fetchone()
        return bool(row[0]) if row else False


async def set_search_enabled(chat_id: int, enabled: bool) -> None:
    await db.execute(
        "INSERT OR REPLACE INTO user_search_settings (chat_id, enabled) VALUES (?, ?)",
        (chat_id, int(enabled)),
    )
    await db.commit()


async def new_session(chat_id: int) -> int:
    cursor = await db.execute(
        "INSERT INTO sessions (chat_id, title) VALUES (?, NULL)", (chat_id,)
    )
    session_id = cursor.lastrowid
    await db.execute(
        "INSERT OR REPLACE INTO active_session (chat_id, session_id) VALUES (?, ?)",
        (chat_id, session_id),
    )
    await db.commit()
    return session_id


async def get_active_session(chat_id: int) -> int:
    async with db.execute("SELECT session_id FROM active_session WHERE chat_id=?", (chat_id,)) as cursor:
        row = await cursor.fetchone()
        if row:
            return row[0]
    return await new_session(chat_id)


async def set_active_session(chat_id: int, session_id: int) -> None:
    await db.execute(
        "INSERT OR REPLACE INTO active_session (chat_id, session_id) VALUES (?, ?)",
        (chat_id, session_id),
    )
    await db.commit()


async def maybe_set_title(session_id: int, first_message: str) -> None:
    async with db.execute("SELECT title FROM sessions WHERE session_id=?", (session_id,)) as cursor:
        row = await cursor.fetchone()
        if row and row[0] is None:
            title = first_message.strip().replace("\n", " ")[:40] or "Без названия"
            await db.execute("UPDATE sessions SET title=? WHERE session_id=?", (title, session_id))
            await db.commit()


async def rename_session(session_id: int, new_title: str) -> None:
    await db.execute(
        "UPDATE sessions SET title=? WHERE session_id=?",
        (new_title.strip()[:40], session_id),
    )
    await db.commit()


async def list_sessions(chat_id: int, limit: int = 10):
    async with db.execute(
        "SELECT session_id, title, created_at FROM sessions "
        "WHERE chat_id=? ORDER BY session_id DESC LIMIT ?",
        (chat_id, limit),
    ) as cursor:
        return await cursor.fetchall()


async def save_message(session_id: int, role: str, content: str) -> None:
    await db.execute(
        "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
        (session_id, role, content),
    )
    await db.commit()


async def get_history(session_id: int):
    async with db.execute(
        "SELECT role, content FROM messages WHERE session_id=? ORDER BY id",
        (session_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [{"role": role, "parts": [{"text": content}]} for role, content in rows]


def trim_by_tokens(history: list, max_tokens: int = MAX_CONTEXT_TOKENS) -> list:
    """Оценка: ~2 символа на токен (оптимизировано под кириллицу)."""
    total = 0
    trimmed: list = []
    for msg in reversed(history):
        text = msg["parts"][0]["text"]
        total += max(1, len(text) // 2)
        if total > max_tokens and trimmed:
            break
        trimmed.insert(0, msg)
    return trimmed


def estimate_cost(model_name: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = PRICING.get(model_name, (0.0, 0.0))
    return (input_tokens / 1_000_000) * in_rate + (output_tokens / 1_000_000) * out_rate


async def save_usage(chat_id: int, session_id: int, model_name: str, input_tokens: int, output_tokens: int) -> None:
    cost = estimate_cost(model_name, input_tokens, output_tokens)
    await db.execute(
        "INSERT INTO usage (chat_id, session_id, model, input_tokens, output_tokens, cost) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (chat_id, session_id, model_name, input_tokens, output_tokens, cost),
    )
    await db.commit()


async def get_usage_totals(chat_id: int):
    async with db.execute(
        "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), COALESCE(SUM(cost), 0) "
        "FROM usage WHERE chat_id=?",
        (chat_id,),
    ) as cursor:
        return await cursor.fetchone()


async def call_gemini(model_name: str, contents: list, chat_id: int, session_id: int, use_search: bool = False) -> str:
    """Общий вызов Gemini. Поиск в интернете — опционально (своя, урезанная квота).
    На временные ошибки (503 перегрузка, 429 рейтлимит) делаем несколько попыток
    с увеличивающейся паузой — это стандартная рекомендация Google для таких ошибок."""
    config = None
    if use_search:
        config = genai_types.GenerateContentConfig(
            tools=[{"google_search": {}}]
        )

    retry_delays = [2, 5, 10]  # секунды между попытками
    last_error = None

    for attempt, delay in enumerate([0] + retry_delays):
        if delay:
            await asyncio.sleep(delay)
        await bot.send_chat_action(chat_id, "typing")
        try:
            resp = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
            answer = resp.text or "(пустой ответ)"
            usage = getattr(resp, "usage_metadata", None)
            if usage is not None:
                input_tokens = getattr(usage, "prompt_token_count", 0) or 0
                output_tokens = getattr(usage, "candidates_token_count", 0) or 0
                await save_usage(chat_id, session_id, model_name, input_tokens, output_tokens)
            return answer
        except Exception as e:
            last_error = e
            err_text = str(e)
            is_transient = "503" in err_text or "429" in err_text or "UNAVAILABLE" in err_text
            if not is_transient:
                break  # не транзиентная ошибка — нет смысла повторять
            log.warning("Gemini transient error (attempt %d): %s", attempt + 1, err_text)

    log.exception("Gemini request failed after retries", exc_info=last_error)
    return f"Гугл перегружен (модель временно недоступна). Попробуй через минуту, или смени модель через /model.\n\nОшибка: {last_error}"


async def download_telegram_file(file_id: str) -> bytes:
    file_info = await bot.get_file(file_id)
    file_io = await bot.download_file(file_info.file_path)
    return file_io.read()


# ---------- keyboards ----------

def model_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"m:{key}")]
            for key, (_, label) in MODELS.items()
        ]
    )


async def sessions_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    rows = await list_sessions(chat_id)
    buttons = [
        [InlineKeyboardButton(text=f"{title or 'Без названия'} ({created_at})", callback_data=f"s:{sid}")]
        for sid, title, created_at in rows
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------- handlers ----------

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await get_active_session(message.chat.id)
    await message.answer(
        "Привет! Я твой личный бот на Gemini.\n\n"
        "Понимаю текст, картинки, голосовые и документы.\n\n"
        "Команды:\n"
        "/model — выбрать модель\n"
        "/search on|off — включить/выключить поиск в интернете (своя урезанная квота)\n"
        "/new — начать новый чат (чистая память)\n"
        "/sessions — список прошлых чатов\n"
        "/rename <название> — переименовать текущий чат\n"
        "/stats — расход токенов и примерная стоимость\n"
        "/export — выгрузить текущий чат в файл"
    )


@dp.message(Command("search"))
async def cmd_search(message: types.Message):
    parts = message.text.split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg not in ("on", "off"):
        await message.answer("Использование: /search on — включить, /search off — выключить")
        return
    enabled = arg == "on"
    await set_search_enabled(message.chat.id, enabled)
    if enabled:
        await message.answer(
            "Поиск в интернете включён.\n\n"
            "У него отдельная, очень урезанная бесплатная квота — если начнёт сыпать 429, "
            "выключи: /search off"
        )
    else:
        await message.answer("Поиск в интернете выключен.")


@dp.message(Command("model"))
async def cmd_model(message: types.Message):
    await message.answer("Выбери модель:", reply_markup=model_keyboard())


@dp.callback_query(F.data.startswith("m:"))
async def cb_model(call: types.CallbackQuery):
    key = call.data.split(":", 1)[1]
    await set_user_model(call.message.chat.id, key)
    model_name, label = MODELS[key]
    await call.answer(f"Модель: {label}")
    await call.message.edit_text(f"Текущая модель: {label}\n({model_name})")


@dp.message(Command("new"))
async def cmd_new(message: types.Message):
    await new_session(message.chat.id)
    await message.answer("Начат новый чат. Память чистая.")


@dp.message(Command("sessions"))
async def cmd_sessions(message: types.Message):
    kb = await sessions_keyboard(message.chat.id)
    if not kb.inline_keyboard:
        await message.answer("Чатов пока нет.")
        return
    await message.answer("Твои чаты:", reply_markup=kb)


@dp.callback_query(F.data.startswith("s:"))
async def cb_switch_session(call: types.CallbackQuery):
    session_id = int(call.data.split(":", 1)[1])
    await set_active_session(call.message.chat.id, session_id)
    await call.answer("Переключено")
    await call.message.edit_text("Переключено на выбранный чат.")


@dp.message(Command("rename"))
async def cmd_rename(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /rename Новое название")
        return
    session_id = await get_active_session(message.chat.id)
    await rename_session(session_id, parts[1])
    await message.answer(f"Переименовано: {parts[1].strip()[:40]}")


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    input_tokens, output_tokens, cost = await get_usage_totals(message.chat.id)
    await message.answer(
        "Расход по всем твоим чатам с этим ботом:\n\n"
        f"Входных токенов: {input_tokens:,}\n"
        f"Выходных токенов: {output_tokens:,}\n"
        f"Примерная стоимость: ${cost:.4f}"
    )


@dp.message(Command("export"))
async def cmd_export(message: types.Message):
    session_id = await get_active_session(message.chat.id)
    async with db.execute(
        "SELECT role, content, created_at FROM messages WHERE session_id=? ORDER BY id",
        (session_id,),
    ) as cursor:
        rows = await cursor.fetchall()
        
    if not rows:
        await message.answer("В этом чате пока нет сообщений.")
        return

    lines = []
    for role, content, created_at in rows:
        who = "Я" if role == "user" else "Gemini"
        lines.append(f"[{created_at}] {who}: {content}")

    text = "\n\n".join(lines)
    file = types.BufferedInputFile(text.encode("utf-8"), filename=f"chat_{session_id}.txt")
    await message.answer_document(file)


@dp.message(F.photo)
async def handle_photo(message: types.Message):
    chat_id = message.chat.id
    session_id = await get_active_session(chat_id)
    caption = message.caption or "Опиши, что на этом изображении."
    await maybe_set_title(session_id, caption)

    await save_message(session_id, "user", f"[изображение] {caption}")
    image_bytes = await download_telegram_file(message.photo[-1].file_id)

    model_key = await get_user_model(chat_id)
    model_name, _ = MODELS[model_key]

    await bot.send_chat_action(chat_id, "typing")

    full_history = await get_history(session_id)
    history = trim_by_tokens(full_history[:-1])
    contents = history + [
        {
            "role": "user",
            "parts": [
                {"text": caption},
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(image_bytes).decode(),
                    }
                },
            ],
        }
    ]

    answer = await call_gemini(model_name, contents, chat_id, session_id)
    await save_message(session_id, "model", answer)
    await message.answer(answer)


@dp.message(F.voice)
async def handle_voice(message: types.Message):
    chat_id = message.chat.id
    session_id = await get_active_session(chat_id)
    note = "[голосовое сообщение]"
    await maybe_set_title(session_id, note)
    await save_message(session_id, "user", note)

    audio_bytes = await download_telegram_file(message.voice.file_id)

    model_key = await get_user_model(chat_id)
    model_name, _ = MODELS[model_key]

    await bot.send_chat_action(chat_id, "typing")

    full_history = await get_history(session_id)
    history = trim_by_tokens(full_history[:-1])
    contents = history + [
        {
            "role": "user",
            "parts": [
                {"text": "Это голосовое сообщение от пользователя. Ответь на то, что он сказал."},
                {
                    "inline_data": {
                        "mime_type": "audio/ogg",
                        "data": base64.b64encode(audio_bytes).decode(),
                    }
                },
            ],
        }
    ]

    answer = await call_gemini(model_name, contents, chat_id, session_id)
    await save_message(session_id, "model", answer)
    await message.answer(answer)


SUPPORTED_DOC_PREFIXES = ("application/pdf", "text/", "image/")

@dp.message(F.document)
async def handle_document(message: types.Message):
    chat_id = message.chat.id
    session_id = await get_active_session(chat_id)
    doc_name = message.document.file_name or "файл"
    caption = message.caption or f"[документ] {doc_name}"
    await maybe_set_title(session_id, caption)
    await save_message(session_id, "user", caption)

    mime_type = message.document.mime_type or "application/octet-stream"
    if not mime_type.startswith(SUPPORTED_DOC_PREFIXES):
        await message.answer(
            "Этот тип файла Gemini не читает напрямую. "
            "Поддерживаются PDF, текстовые файлы и изображения."
        )
        return

    doc_bytes = await download_telegram_file(message.document.file_id)

    model_key = await get_user_model(chat_id)
    model_name, _ = MODELS[model_key]

    await bot.send_chat_action(chat_id, "typing")

    full_history = await get_history(session_id)
    history = trim_by_tokens(full_history[:-1])
    contents = history + [
        {
            "role": "user",
            "parts": [
                {"text": message.caption or "Изучи этот документ и кратко расскажи, что в нём."},
                {
                    "inline_data": {
                        "mime_type": mime_type,
                        "data": base64.b64encode(doc_bytes).decode(),
                    }
                },
            ],
        }
    ]

    answer = await call_gemini(model_name, contents, chat_id, session_id)
    await save_message(session_id, "model", answer)
    await message.answer(answer)


@dp.inline_query()
async def inline_handler(inline_query: types.InlineQuery):
    text = inline_query.query.strip()
    if not text:
        return

    # Для инлайна всегда используем дефолтную модель
    model_name = MODELS[DEFAULT_MODEL_KEY][0]
    
    try:
        resp = await client.aio.models.generate_content(
            model=model_name,
            contents=text,
        )
        answer = resp.text or "(пустой ответ)"
    except Exception as e:
        answer = f"Ошибка: {e}"

    result_id = hashlib.md5(text.encode()).hexdigest()
    
    item = InlineQueryResultArticle(
        id=result_id,
        title="Отправить запрос Gemini",
        description=answer[:50] + "...",
        input_message_content=InputTextMessageContent(
            message_text=f"**Запрос:** {text}\n\n**Gemini:** {answer}",
            parse_mode="Markdown"
        )
    )
    
    await inline_query.answer([item], cache_time=0)


@dp.message()
async def handle_msg(message: types.Message):
    if not message.text:
        await message.answer("Не понял формат сообщения, но текст/фото/голос/документы — ловлю.")
        return

    chat_id = message.chat.id
    session_id = await get_active_session(chat_id)
    await maybe_set_title(session_id, message.text)
    await save_message(session_id, "user", message.text)

    history = await get_history(session_id)
    history = trim_by_tokens(history)

    model_key = await get_user_model(chat_id)
    model_name, _ = MODELS[model_key]

    await bot.send_chat_action(chat_id, "typing")

    use_search = await get_search_enabled(chat_id)
    answer = await call_gemini(model_name, history, chat_id, session_id, use_search=use_search)

    await save_message(session_id, "model", answer)
    await message.answer(answer)


async def main():
    await init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await dp.start_polling(bot)
    finally:
        if db:
            await db.close()

if __name__ == "__main__":
    asyncio.run(main())