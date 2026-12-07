# Chronicum

[![CI](https://github.com/Ixollozi/Chronicum/actions/workflows/ci.yml/badge.svg)](https://github.com/Ixollozi/Chronicum/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](backend/requirements.txt)
[![Next.js](https://img.shields.io/badge/Next.js-15-black.svg)](web/package.json)

**Personal AI knowledge base that turns messy links, videos, and notes into searchable cards — and exposes them to coding agents over MCP.**

Ingest → process → structure → ask. Built as a real daily driver (web + Telegram + Cursor/Claude), not a tutorial clone.

<p align="center">
  <img src="docs/assets/readme-home.png" alt="Chronicum home — ask the knowledge base" width="900" />
</p>

<p align="center">
  <img src="docs/assets/readme-archive.png" alt="Archive with filters and hybrid search" width="440" />
  &nbsp;
  <img src="docs/assets/readme-graph.png" alt="Knowledge map / cluster graph" width="440" />
</p>

---

## Why this repo exists

Most “second brains” stop at markdown folders. Chronicum is an **end-to-end product loop**:

1. Drop a URL, Reel, PDF, voice note, or paste a batch of links  
2. Pipelines fetch media, captions/Whisper, OCR, and LLM structuring  
3. You get a **card** (digest, takeaways, tools, verified links, trust level)  
4. Ask in natural language — or let **Cursor / Claude** query the same base via **MCP**  
5. Optional **local ↔ production sync** so a strong PC processes media while a small VPS stays online  

If you are scanning this as a hiring manager: this is a full-stack AI systems project with auth, quotas, media pipelines, search, a knowledge graph UI, and agent tooling.

---

## Highlights (skills demonstrated)

| Area | What shipped |
|---|---|
| **Backend** | FastAPI, async SQLAlchemy, Lite (SQLite in-process queue) + Full (Postgres/Redis/ARQ) |
| **Frontend** | Next.js App Router, TypeScript, dark product UI, PWA, knowledge map canvas |
| **AI / media** | Groq + Gemini key pool, Whisper chunking, YouTube captions-first, scene OCR atlas |
| **Search** | Hybrid lexical + semantic embeddings, Russian morphology, NL answers with sources |
| **Agents** | HTTP + stdio **MCP** (`search`, `get_material`, clients, taxonomy, add_url/note) |
| **Auth** | Google OAuth, JWT sessions, Personal API Tokens (`chr_…`), per-user isolation |
| **Ops** | Windows tray launcher, LAN/phone access, bidirectional LWW sync, backups, CI |

---

## Architecture

```mermaid
flowchart LR
  subgraph intake [Intake]
    Web[Web composer]
    TG[Telegram bot]
    MCP[MCP / Cursor]
  end
  subgraph api [API FastAPI]
    Q[Queue Lite or ARQ]
    P[Pipelines media LLM]
    S[(SQLite or Postgres)]
  end
  subgraph out [Outputs]
    Cards[Structured cards]
    Search[Hybrid search]
    Graph[Knowledge map]
    Agents[MCP tools]
  end
  Web --> Q
  TG --> Q
  MCP --> api
  Q --> P --> S
  S --> Cards
  S --> Search
  S --> Graph
  S --> Agents
```

**Default local ports** (rare on purpose, so they do not collide with other projects):

| Service | Port | Env |
|---|---|---|
| API + `/mcp` | **18710** | `CHRONICUM_API_PORT` |
| Web | **13710** | `CHRONICUM_WEB_PORT` |

---

## Quick start (Lite — recommended)

SQLite + in-process durable queue. No Docker / Postgres / Redis required.

### Windows

```powershell
cp .env.example .env
# set GROQ_API_KEY (and optionally GOOGLE_AI_API_KEY)
.\scripts\start-local.ps1
```

Open http://127.0.0.1:13710  

Or use the system tray app: `scripts\tray\ChronicumTray.exe` (Start / Sync / phone URL).

### Linux / macOS

```bash
cp .env.example .env
# set GROQ_API_KEY

python3 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
PYTHONPATH=backend uvicorn app.main:app --host 127.0.0.1 --port 18710

cd web && npm install && npm run dev -- -p 13710
```

Sign-in: **Google OAuth**, or a **Personal API Token** from Settings → Account.  
For MCP, OAuth inside the IDE is not available — create a `chr_…` token and put it in the MCP Bearer header.

Full mode (Postgres + Redis + ARQ): see `.env.example` and `docker compose up --build -d`.

Phone on the same Wi‑Fi: [docs/LOCAL_LAN_PHONE.md](docs/LOCAL_LAN_PHONE.md).

---

## Product surfaces

| Surface | Role |
|---|---|
| **Web** `/` `/archive` `/graph` `/clients` `/m/[id]` `/settings` | Ask, ingest, browse, map, client memory, API keys, tags |
| **Telegram** | Fast intake of links, files, voice, notes |
| **MCP** [mcp/README.md](mcp/README.md) | Agents search/teach from the base instead of repo folders |
| **Tray** | Headless Start/Stop/Sync + copy phone URL |

---

## Repository layout

```
backend/     FastAPI app, pipelines, sync, tests
web/         Next.js cabinet
mcp/         MCP package (stdio + installable)
scripts/     start-local, tray, backup, deploy helpers
docs/        LAN phone guide, key rotation, README screenshots
```

---

## Configuration

All keys live in [`.env.example`](.env.example). Never commit real `.env` files.

Groups worth knowing:

- **AI**: `GROQ_API_KEY`, `GOOGLE_AI_API_KEY`, Whisper / captions / embeddings  
- **Auth**: `GOOGLE_CLIENT_*`, `JWT_SECRET`, `WEB_API_TOKEN`, `ALLOW_ADMIN_TOKEN`  
- **Sync**: `CHRONICUM_SYNC_REMOTE_URL`, `CHRONICUM_SYNC_TOKEN`  
- **MCP**: `CHRONICUM_API_URL`, `CHRONICUM_TOKEN`

Key rotation notes: [docs/KEY_ROTATION.md](docs/KEY_ROTATION.md).

---

## Tests & quality

```bash
# Backend
cd backend && PYTHONPATH=. pytest -q

# Frontend
cd web && npm run lint && npx tsc --noEmit && npm run build
```

CI runs backend pytest + frontend lint/typecheck on every push to `main`  
→ [.github/workflows/ci.yml](.github/workflows/ci.yml).

---

## Roadmap & deeper docs

- [ROADMAP_POST_MVP.md](ROADMAP_POST_MVP.md) — post-MVP direction  
- [SYSTEM_AUDIT.md](SYSTEM_AUDIT.md) — product/system audit trail  
- [CONTRIBUTING.md](CONTRIBUTING.md) — local contribution checklist  
- [.github/ABOUT.md](.github/ABOUT.md) — suggested GitHub description & topics  

---

## Author

Built by **[@Ixollozi](https://github.com/Ixollozi)** as a production personal knowledge system and a public full-stack AI portfolio piece.

If this is useful for your hiring pipeline or you want to fork it for your own second brain — stars and issues are welcome.

## License

[MIT](LICENSE) © 2026 Ixollozi
