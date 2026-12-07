# Contributing

Thanks for looking at Chronicum. The project is primarily a **personal production system** that is also open as a portfolio / learning codebase.

## Local setup

1. Copy `.env.example` → `.env` and set at least `GROQ_API_KEY` (or Gemini).
2. Windows: `.\scripts\start-local.ps1` (API `:18710`, web `:13710` by default).
3. Or follow the Quick start in [README.md](README.md).

## Before you open a PR

- Backend: `cd backend && PYTHONPATH=. pytest -q`
- Frontend: `cd web && npm run lint && npx tsc --noEmit`
- Do not commit `.env`, cookies, DB files, or Personal API Tokens
- Prefer small, focused diffs with a clear “why”

## Code map

| Area | Path |
|---|---|
| API + pipelines | `backend/app/` |
| Web cabinet | `web/` |
| MCP connector | `mcp/` |
| Local tray / LAN | `scripts/tray/`, `docs/LOCAL_LAN_PHONE.md` |

Questions and ideas: GitHub Issues on this repository.
