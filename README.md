# Gemini Telegram Bot

Бот с выбором модели Gemini (Flash / Pro) и отдельными "чатами" (сессиями)
с собственной памятью каждая.

## Команды

- `/start` — приветствие
- `/model` — выбрать модель (кнопки)
- `/new` — начать новый чат с чистой памятью
- `/sessions` — список прошлых чатов, переключение по кнопке
- `/rename <название>` — переименовать текущий активный чат

## Локальный запуск

```bash
pip install -r requirements.txt
export TG_TOKEN="токен_от_BotFather"
export GEMINI_API_KEY="ключ_из_AI_Studio"
python bot.py
```

## Деплой на Railway

1. Запушить этот код в GitHub-репозиторий.
2. В Railway: New Project → Deploy from GitHub repo.
3. В Settings → Variables добавить:
   - `TG_TOKEN` — токен бота от @BotFather
   - `GEMINI_API_KEY` — ключ из Google AI Studio
   - (опционально) `MAX_CONTEXT_TOKENS` — лимит токенов контекста, по умолчанию 8000
4. Start command подхватится из `Procfile` (`python bot.py`), polling-бот —
   порт открывать не нужно.

### Важно про SQLite на Railway

База `bot.db` лежит в файловой системе контейнера. При редеплое/пересборке
Railway может пересоздать контейнер и стереть файл — история чатов потеряется.

Если хочешь, чтобы история переживала редеплои:
- Railway → твой сервис → Settings → Volumes → подключить volume,
  смонтировать например в `/data`, и выставить переменную
  `DB_PATH=/data/bot.db`.

Без volume бот будет работать нормально, просто история не переживёт редеплой.

## Модели (актуально на июнь 2026)

| Ключ      | Модель              | Заметки                          |
|-----------|----------------------|-----------------------------------|
| flash_lite| gemini-2.5-flash-lite | самая дешёвая, бесплатный тир     |
| flash     | gemini-3-flash        | баланс цена/скорость, бесплатный тир |
| flash35   | gemini-3.5-flash      | близко к Pro по качеству, дороже  |
| pro       | gemini-3.1-pro         | топ по reasoning, **только платно** |

Pro-модели с апреля 2026 недоступны на бесплатном тире API — нужен
привязанный billing в Google AI Studio / GCP, иначе будет ошибка квоты.

Список моделей и их id меняются часто — если что-то перестало работать,
проверь актуальные id на https://ai.google.dev/gemini-api/docs/models
и поправь словарь `MODELS` в `bot.py`.
