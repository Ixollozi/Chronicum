#!/usr/bin/env bash
# Chronicum VPS deploy. Git-only delivery (see deploy-via-git rule): no scp, rsync, sftp.
# Run on the VPS as user chronicum: cd /opt/chronicum && bash deploy/deploy.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/chronicum}"
BRANCH="${BRANCH:-main}"
API_URL="${API_URL:-http://127.0.0.1:8010/health}"
WEB_URL="${WEB_URL:-http://127.0.0.1:3000}"
SERVICES=(chronicum-backend chronicum-web)

SUDO=""
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo"; fi

log() { printf '[deploy] %s\n' "$*"; }
die() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

cd "$APP_DIR"
[ -d .git ] || die "$APP_DIR is not a git clone (clone the repo, do not copy files)"
[ -f backend/.env ] || die "backend/.env is missing (create it from deploy/.env.prod.example)"
[ -f web/.env.local ] || die "web/.env.local is missing (NEXT_PUBLIC_* are needed at build time)"

if [ "$(git rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]; then
  die "checkout is not on $BRANCH"
fi
if ! git diff --quiet || ! git diff --cached --quiet; then
  die "working tree has local changes; the server checkout must stay clean"
fi

PREV_COMMIT="$(git rev-parse HEAD)"
log "current commit: $PREV_COMMIT"

if [ -f data/chronicum.db ] && command -v sqlite3 >/dev/null 2>&1; then
  mkdir -p backups
  BACKUP="backups/pre_deploy_$(date -u +%Y%m%dT%H%M%SZ).db"
  sqlite3 data/chronicum.db ".backup '$BACKUP'"
  log "SQLite backup: $BACKUP"
fi

log "git pull --ff-only origin $BRANCH"
git pull --ff-only origin "$BRANCH"
NEW_COMMIT="$(git rev-parse HEAD)"
log "new commit: $NEW_COMMIT"

if [ ! -x .venv/bin/python ]; then
  log "creating .venv"
  python3.12 -m venv .venv
fi
log "updating Python dependencies"
.venv/bin/pip install --upgrade pip --quiet
.venv/bin/pip install -r backend/requirements.txt --quiet
.venv/bin/pip install -e mcp --quiet

log "building web"
( cd web && npm ci && npm run build )

log "restarting services"
if [ -f /etc/systemd/system/chronicum-media-cleanup.service ] && [ -d deploy/systemd ]; then
  $SUDO cp deploy/systemd/chronicum-media-*.service deploy/systemd/chronicum-media-*.timer /etc/systemd/system/
  $SUDO systemctl daemon-reload
fi
for svc in "${SERVICES[@]}"; do
  $SUDO systemctl restart "$svc"
done

wait_http() {
  local url="$1" name="$2" tries=30
  for _ in $(seq 1 "$tries"); do
    if curl -fsS -o /dev/null --max-time 5 "$url"; then
      log "$name OK ($url)"
      return 0
    fi
    sleep 2
  done
  return 1
}

FAILED=0
wait_http "$API_URL" "backend" || FAILED=1
wait_http "$WEB_URL" "web" || FAILED=1

if [ "$FAILED" -ne 0 ]; then
  for svc in "${SERVICES[@]}"; do
    $SUDO journalctl -u "$svc" -n 40 --no-pager || true
  done
  log "rollback hint: git checkout --detach $PREV_COMMIT, rebuild, restart (manual, on explicit decision)"
  die "health checks failed"
fi

log "deploy finished: $PREV_COMMIT -> $NEW_COMMIT"
