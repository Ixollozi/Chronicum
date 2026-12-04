# Ротация API-ключей (Google AI / Groq)

Когда нужна: ключ попал в чат, лог, скриншот, коммит или чужой транскрипт. Ключ считается скомпрометированным навсегда, достаточно отозвать его в Google.

## Где Chronicum хранит ключи

| Место | Что там | Примечание |
| --- | --- | --- |
| Пул ключей: таблица `api_keys` в `data/chronicum.db` | Основное хранилище. Ключи зашифрованы (Fernet), в API и UI виден только `hint` | Управляется в **Настройки → пул API-ключей** (`/api/settings/keys`) |
| `.env` → `GOOGLE_AI_API_KEY`, `GROQ_API_KEY` | Резерв, когда пул пуст или ключ в cooldown | Файл в `.gitignore`, значение не коммитить |
| `backups/*.db` | Копии БД, включая зашифрованные строки `api_keys` | После отзыва ключа безопасны. Ключ шифрования: `SECRETS_ENCRYPTION_KEY` (если не задан, берётся `WEB_API_TOKEN`) |

Ключей нет в исходниках, git-истории и логах проекта (проверено поиском по шаблонам `AIza…`, `gsk_…`).

## Ротация Google-ключа (по шагам)

1. В [Google AI Studio](https://aistudio.google.com/apikey) создай **новый** ключ. Старый пока не удаляй.
2. Добавь его одним из способов:
   - **Настройки → пул API-ключей → Gemini → добавить** (рекомендуется, ключ шифруется);
   - либо вставь в `.env` в строку `GOOGLE_AI_API_KEY=` (переменная уже есть, значение пустое).
3. В том же разделе нажми **Проверить** у Gemini: должен быть успех для нового ключа.
4. Удали старую запись из пула (иконка удаления в настройках, либо `DELETE /api/settings/keys/{id}`).
5. В Google AI Studio **удали (revoke) старый ключ**. Только это реально закрывает утечку.
6. Перезапусти стек: `.\scripts\start-local.ps1`.
7. Проверь, что эмбеддинги работают: `.\.venv\Scripts\python.exe scripts\reindex_embeddings.py --dry-run` (после `. .\scripts\load-env.ps1` и `$env:PYTHONPATH="backend"`) должен показать `target_model=google:gemini-embedding-001@768` и `gemini_keys>=1`.

Ключ Groq ротируется так же (поставщик `groq`, консоль console.groq.com).

## Что защищает от повторной утечки

- Запросы к Gemini передают ключ в заголовке `x-goog-api-key`, а не в URL (`backend/app/search/embeddings.py`).
- `backend/app/log_redact.py` маскирует в любых логах `key=`, `api_key=`, `token=` в URL и строках ошибок, а также шаблоны `AIza…`, `gsk_…`, `chr_…` и `Bearer …`. Подключается через `app/logging_setup.py` (файл `data/logs/chronicum.log`, stdout, uvicorn).
- Логгеры `httpx` и `httpcore` держатся на уровне WARNING, поэтому URL каждого запроса в INFO не пишется.
- Тесты: `backend/tests/test_log_redaction.py`.

## Если менять `WEB_API_TOKEN` или `SECRETS_ENCRYPTION_KEY`

Ключи пула зашифрованы этим секретом. Смена секрета без повторного ввода ключей даёт `key_decrypt_failed` в логах. Задай отдельный `SECRETS_ENCRYPTION_KEY`, чтобы ротация `WEB_API_TOKEN` не ломала пул. После смены перевведи ключи через UI.

## Проверка, что в логах чисто

```powershell
Select-String -Path data\logs\*.log, logs\*.log -Pattern 'AIza[0-9A-Za-z_-]{10}|gsk_[0-9A-Za-z]{10}|[?&]key=[0-9A-Za-z]' | Measure-Object
```

Ожидаемый результат: `Count = 0`. Совпадения выводить в чат и git нельзя.
