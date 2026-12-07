# Chronicum — запуск на ПК и открытие с телефона (LAN)

Как поднять lite-стек на ПК (tray / `start-local.ps1`) и открыть кабинет с телефона в той же Wi‑Fi.

Порты по умолчанию **редкие**, чтобы не мешать другим агентам на `:3000` / `:8000` / `:8010`:

| Сервис | Порт | Env |
|---|---|---|
| API | **18710** | `CHRONICUM_API_PORT` |
| Web | **13710** | `CHRONICUM_WEB_PORT` |

`<LAN-IP>` — IPv4 Wi‑Fi ПК (пример: `192.168.68.106`).

## 1. Быстрый старт (ПК + телефон)

1. В корневом `.env` (и зеркале `web/.env.local` для `NEXT_PUBLIC_API_URL`) задай LAN + порты — см. §2.
2. Запуск:
   - **Tray (рекомендуется):** `ChronicumLocal-Tray` (автозапуск при логоне) или `scripts\tray\ChronicumTray.exe`
   - **Скрипт:** `.\scripts\start-local.ps1`
3. ПК: `http://127.0.0.1:13710`
4. Телефон (та же Wi‑Fi): `http://<LAN-IP>:13710`  
   В трее: **Open phone URL** / **Copy phone URL**.

Остановка: трей **Stop** / **Quit + Stop**, либо `.\scripts\stop-local.ps1`.

## 2. `.env` и `web/.env.local`

Корневой `.env` (backend + launcher):

```env
CHRONICUM_API_PORT=18710
CHRONICUM_WEB_PORT=13710
CHRONICUM_BIND_HOST=0.0.0.0

WEB_API_TOKEN=<strong-local-token>
CORS_ORIGINS=http://localhost:13710,http://127.0.0.1:13710,http://<LAN-IP>:13710,http://<LAN-IP>.nip.io:13710
WEB_ORIGIN=http://<LAN-IP>.nip.io:13710
NEXT_PUBLIC_API_URL=http://<LAN-IP>.nip.io:18710
CHRONICUM_API_URL=http://127.0.0.1:18710

# Bidirectional sync with prod (Personal API Token from prod Settings → Account)
CHRONICUM_SYNC_REMOTE_URL=https://chronicum.neosamptech.uz
CHRONICUM_SYNC_TOKEN=chr_...
CHRONICUM_SYNC_AUTO=true
CHRONICUM_SYNC_DEBOUNCE_SEC=5
CHRONICUM_SYNC_INTERVAL_SEC=900
CHRONICUM_SYNC_DEVICE_ID=desktop-main
```

`web/.env.local` (Next читает на старте):

```env
NEXT_PUBLIC_API_URL=http://<LAN-IP>.nip.io:18710
NEXT_PUBLIC_WEB_API_TOKEN=
```

`start-local.ps1` сам поднимает API/Web на `0.0.0.0`, если в URL есть не-loopback хост, либо если задан `CHRONICUM_BIND_HOST=0.0.0.0`.

Авто-синк (hybrid): локальные create/update/delete → debounce `CHRONICUM_SYNC_DEBOUNCE_SEC` (2–10с), плюс редкий safety-pull каждые `CHRONICUM_SYNC_INTERVAL_SEC` (prod→local). Трей: boot + Sync now + статус; частый timer убран.

## 3. Firewall

Inbound Allow TCP на **13710** (web) и **18710** (api):

```powershell
New-NetFirewallRule -DisplayName "Chronicum LAN TCP 13710" -Direction Inbound -Protocol TCP -LocalPort 13710 -Action Allow
New-NetFirewallRule -DisplayName "Chronicum LAN TCP 18710" -Direction Inbound -Protocol TCP -LocalPort 18710 -Action Allow
```

## 4. Вход с телефона

1. **Google OAuth** — `WEB_ORIGIN` и redirect URI через `nip.io` (Google не принимает сырой `192.168.x.x`). Добавь в Google Cloud Console:
   - `http://<LAN-IP>.nip.io:13710/api/auth/google/callback`
2. **API-токен** — открой `http://<LAN-IP>:13710`, «Войти по API-токену», вставь `chr_...` (PAT) или локальный `WEB_API_TOKEN`.  
   `NEXT_PUBLIC_WEB_API_TOKEN` на LAN держи пустым.

## 5. Sync local ↔ prod

Нужны `CHRONICUM_SYNC_REMOTE_URL` + prod PAT (`CHRONICUM_SYNC_TOKEN`) и локальный Bearer (`WEB_API_TOKEN` / `CHRONICUM_TOKEN`). При Google OAuth на локали включи `ALLOW_ADMIN_TOKEN=true`, иначе tray/API не примут `WEB_API_TOKEN`.

После Start: backend через ~15с catch-up, дальше event-debounce + редкий safety-pull. Трей показывает статус и **Sync now**.

## 6. Чеклист

1. ПК и телефон в одной Wi‑Fi (не guest / без client isolation).
2. Стек на `0.0.0.0`, порты **18710** / **13710**.
3. `CORS_ORIGINS` содержит точный origin с телефона; `NEXT_PUBLIC_API_URL` указывает на API.
4. Firewall пропускает 13710 и 18710.
5. После смены Wi‑Fi / IP обнови `<LAN-IP>` в `.env` и `web/.env.local`, перезапусти через трей.

## 7. URL

| Что | URL |
|---|---|
| Кабинет (ПК) | `http://127.0.0.1:13710` |
| Кабинет (телефон) | `http://<LAN-IP>:13710` |
| API health | `http://<LAN-IP>:18710/health` |
| nip.io (OAuth) | `http://<LAN-IP>.nip.io:13710` |
