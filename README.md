# Chronicum

Персональная база знаний: **Telegram + веб-кабинет** → очередь → пайплайны → AI-карточка → поиск с русской морфологией и NL-ответами.

Стек: FastAPI + Next.js + SQLite (Lite) / PostgreSQL + Redis/ARQ (Full) + Groq / Gemini.  
Post-MVP: [ROADMAP_POST_MVP.md](ROADMAP_POST_MVP.md). Лимиты AI: [GROQ_LIMITS_PREFLIGHT.md](GROQ_LIMITS_PREFLIGHT.md).

## Интерфейсы

| Канал | Роль |
|---|---|
| **Веб** http://127.0.0.1:3000 | Каталог, карточка, загрузка, NL-поиск, граф, модерация тегов, пул ключей |
| **Telegram-бот** | Быстрый intake ссылок, файлов, голосовых и заметок |
| **MCP** [mcp/README.md](mcp/README.md) | Cursor / Claude / VS Code / HTTP — нейронки ходят в базу, а не в папки проекта |

## Запуск без Docker — LITE (рекомендуется)

SQLite + очередь в процессе API с авто-восстановлением незавершённых задач (`queued`/`processing`) после перезапуска. Не нужны Postgres/Redis/Docker.

### Windows (PowerShell)

```powershell
cp .env.example .env
# пропиши GROQ_API_KEY (и при желании GOOGLE_AI_API_KEY) в .env
.\scripts\start-lite.ps1
```

Откроется http://127.0.0.1:3000. Вход:
- **Continue with Google** (когда заданы `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` и `JWT_SECRET` в `.env`). Для MCP после логина создай **Personal API Token** (`chr_...`) в **Настройки → Аккаунт**.
- Либо по Bearer-токену (**Personal API Token** `chr_...`, или локальный `WEB_API_TOKEN` при отключённом Google OAuth / `ALLOW_ADMIN_TOKEN=true`).

### Linux / macOS

```bash
cp .env.example .env
# пропиши GROQ_API_KEY (и при желании GOOGLE_AI_API_KEY) в .env

# Backend API (+ встроенный HTTP MCP на /mcp)
python3 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
PYTHONPATH=backend uvicorn app.main:app --host 127.0.0.1 --port 8000

# В отдельном терминале — Frontend
cd web && npm install && npm run dev
```

Откроется http://127.0.0.1:3000 (токен по умолчанию `chronicum-dev-token` — обязательно смени `WEB_API_TOKEN` и `NEXT_PUBLIC_WEB_API_TOKEN`, если открываешь доступ вне `localhost`).

Full-режим (Postgres + Redis + ARQ): `.\scripts\setup-local.ps1` + `.\scripts\start-local.ps1` (или `CHRONICUM_LITE=false` с `DATABASE_URL` на PostgreSQL и запущенным `arq app.workers.settings.WorkerSettings`).

## С телефона (та же Wi‑Fi)

Слушай `0.0.0.0` (API `:8000` или `:8010`, Next `:3000`), открой Windows Firewall TCP **3000** / **8000** (или **8010**).  
Укажи `NEXT_PUBLIC_API_URL=http://<LAN-IP>:8000` в `web/.env.local`, добавь `http://<LAN-IP>:3000` в `CORS_ORIGINS` (`.env`) и войди по `WEB_API_TOKEN` (Bearer).  
Подробно: [docs/LOCAL_LAN_PHONE.md](docs/LOCAL_LAN_PHONE.md).

## Запуск через Docker (опционально)

В `.env` укажи docker-hostnames (`@postgres`, `@redis`, `STORAGE_PATH=/data/files`), затем:

```bash
docker compose up --build -d
```

## Веб-страницы

- `/` — спросить базу / сохранить ссылку, задачу, правило, пакет ссылок или заметку; оценка качества ответа («Полезно / Мимо»)
- `/archive` — каталог с расширенными фильтрами (статус, категория, источник, тип записи, минимальный score, тег, сортировка) и гибридным поиском
- `/graph` — сеть материалов, тегов, клиентов и категорий + прямые связи между материалами (по смыслу и общим инструментам/ссылкам)
- `/clients` — карточки клиентов, история переписки, быстрая вставка тредов (paste preview/commit) и контекст-паки для MCP
- `/m/[id]` — карточка материала (выжимка, объяснение, оценка, доказательства/grounding, ключевые моменты, код, ссылки, озвучка)
- `/settings` — **аккаунт (Google OAuth + Personal API Tokens `chr_...`)**, режимы разбора, **cookies для Instagram / TikTok / YouTube**, личный контекст, пул API-ключей (Groq + Gemini), **модерация предложенных тегов**, подключение MCP к IDE
- **PWA** — веб-кабинет включает `site.webmanifest` и service worker (`/sw.js`) для установки на рабочий стол/телефон и оффлайн-оболочки

## Bot commands

| Команда | Действие |
|---|---|
| ссылка / файл / voice / текст | В очередь |
| вопрос | NL-поиск (гибридный lexical + semantic, пул ключей Groq → Gemini) |
| `/retry <id>` | Повтор обработки |
| `/process_full <id>` | Полный разбор длинного видео |
| `/score <id> <1-10>` | Ручная оценка полезности |
| `/pending_tags` / `/approve_tag` | Модерация новых тегов (также доступно в Веб → Настройки → Теги) |

## Видео, субтитры и Whisper

- **YouTube captions first-pass (`YOUTUBE_PREFER_CAPTIONS=true`):** для YouTube сначала забираются ручные или автоматические субтитры без скачивания видео и без расхода квоты Whisper. Если субтитров нет или они слишком короткие — автоматически включается fallback на скачивание + Whisper.
- **Чанкинг длинного аудио (`WHISPER_MAX_FILE_MB=20`, `WHISPER_CHUNK_SECONDS=600`):** аудио тяжелее 20 МБ автоматически режется через `ffmpeg` на части с учётом лимита Groq (25 МБ).
- **Screen Atlas (`ATLAS_SCENE_DETECT=true`, `OCR_CONCURRENCY=3`):** совмещает равномерную сетку с детекцией смен сцен через `ffmpeg` (`gt(scene, T)`) и параллельным OCR-скорингом без двойного прогона Tesseract.
- **Режим превью:** по умолчанию обрабатывается **ролик целиком** (Настройки → Режимы → «Видео целиком»). Если выключить тоггл, длинные видео (> `VIDEO_PREVIEW_THRESHOLD_MIN`, по умолчанию 10 мин) сначала разбираются в preview-режиме (~`VIDEO_PREVIEW_FRACTION`, 20%) с авто-апгрейдом при высокой оценке или по кнопке `/process_full`.
- **Instagram / TikTok cookies:** при rate-limit загрузи Netscape `cookies.txt` прямо в **Настройки → Режимы → Cookies** (сохраняется локально с правами `0600`) либо задай `MEDIA_COOKIES_FILE` / `MEDIA_COOKIES_FROM_BROWSER=chrome`.

## Модерация тегов

Новые теги, предложенные ИИ при разборе материала, создаются в статусе `pending` (в карточке помечаются знаком `?`) и не засоряют словарь автоматически. Одобрить или отклонить их можно в **Настройки → Теги** или через `/pending_tags` в Telegram.

## Ключевые переменные `.env`

См. полный список с комментариями в [`.env.example`](.env.example). Основные группы:

- AI, поиск и транскрибация: `GROQ_API_KEY`, `GOOGLE_AI_API_KEY`, `GROQ_LLM_MODEL`, `GROQ_WHISPER_MODEL`, `WHISPER_LANGUAGE`, `WHISPER_MAX_FILE_MB`, `WHISPER_CHUNK_SECONDS`, `YOUTUBE_PREFER_CAPTIONS`, `EMBEDDING_PROVIDER`, `GOOGLE_EMBEDDING_MODEL`.
- Медиа и OCR: `MEDIA_COOKIES_FILE`, `MEDIA_COOKIES_FROM_BROWSER`, `TESSERACT_CMD`, `VIDEO_CONCURRENCY`, `ATLAS_SCENE_DETECT`, `ATLAS_SCENE_THRESHOLD`, `OCR_CONCURRENCY`.
- Безопасность и авторизация: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `JWT_SECRET`, `JWT_TTL_DAYS`, `WEB_ORIGIN`, `ALLOW_ADMIN_TOKEN`, `WEB_API_TOKEN`, `SECRETS_ENCRYPTION_KEY`, `ALLOW_QUERY_TOKEN`, `TELEGRAM_ALLOW_PUBLIC`, `CORS_ORIGINS`, `ALLOW_PLACEHOLDER_SECRETS=false` для не-dev окружений.
- MCP stdio-клиент: `CHRONICUM_API_URL`, `CHRONICUM_TOKEN`.

Ротация утёкших или просто старых API-ключей (Google / Groq): [`docs/KEY_ROTATION.md`](docs/KEY_ROTATION.md).

## Backup

Lite (SQLite):

```powershell
.\scripts\backup-lite.ps1
```

Postgres / Docker:

```bash
./scripts/backup_pg.sh
```

Для локального Postgres без Docker выставь `DATABASE_URL` — скрипт уйдёт в `pg_dump`.
