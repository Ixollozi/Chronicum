#!/usr/bin/env python3
"""Two-way sync of Claude skills and rules with the Chronicum cloud.

Local side:  ~/.claude/skills/<name>/SKILL.md (+ other text files)  and  ~/.claude/rules/<name>.md
Cloud side:  Chronicum /api/agent-docs (one copy per account, shared by every device and AI app)

Usage:
  python agent_sync.py                 sync now (prints what changed)
  python agent_sync.py --dry-run       show what would change, change nothing
  python agent_sync.py --hook          quiet mode for a Claude Code SessionStart hook (never fails the session)
  python agent_sync.py --login         sign in once: mints a personal key and saves it as CHRONICUM_TOKEN
  python agent_sync.py --install-hook  add the SessionStart hook to ~/.claude/settings.json

Credentials, first found wins: CHRONICUM_TOKEN + CHRONICUM_URL (default https://chronicum.neosamptech.uz),
or the server sign-in of the local Chronicum app (CHRONICUM_SESSION_FILE, default data/files/.sync_session.json
next to this script), or the app's own sync key (CHRONICUM_SYNC_REMOTE_URL/TOKEN in its .env),
so a configured Chronicum needs no extra login.
The local Chronicum app runs the same sync itself (Settings -> IDE switch); switching it off there also
makes --hook skip.

Rules of the sync (safe by default):
  * changed only here  -> uploaded;  changed only in the cloud -> downloaded;
  * changed on both sides -> the cloud copy wins, your local copy is kept in ~/.claude/.chronicum-conflicts/;
  * deleted in the cloud and untouched here -> moved to ~/.claude/.chronicum-trash/ (not erased);
  * deleted here -> NOT deleted in the cloud (it comes back) unless you pass --push-deletes.
  * a rule or skill whose front matter says `devices: [PC-NAME, ...]` lands only on those computers
    (Windows computer name, case ignored; override with CHRONICUM_DEVICE). Elsewhere it is not
    downloaded, and a copy that is already there goes to ~/.claude/.chronicum-trash/.
Only text files are synced; binaries, node_modules, caches and folders starting with "_" or "." are skipped.
Standard library only, so it runs with any Python 3.10+.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://chronicum.neosamptech.uz"
STATE_NAME = ".chronicum-sync.json"
LOCK_NAME = ".chronicum-sync.lock"
LOCK_STALE_SEC = 300
SKIP_DIRS = {"node_modules", "__pycache__", ".git", ".venv", "venv", "dist", "build", ".next"}
MAX_FILE_BYTES = 256 * 1024
MAX_SKILL_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT = 20


# --------------------------------------------------------------------------- helpers


def content_hash(content: str, files: dict[str, str] | None) -> str:
    """Must match the server (app.services.agent_docs.content_hash)."""
    canon = json.dumps({"content": content, "files": dict(sorted((files or {}).items()))}, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def read_text(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_FILE_BYTES or b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".chronicum-tmp")
    tmp.write_bytes(text.encode("utf-8"))  # bytes: keep line endings exactly as stored
    os.replace(tmp, path)


def this_device() -> str:
    return (os.environ.get("CHRONICUM_DEVICE") or platform.node() or "").strip().lower()


def doc_devices(content: str) -> list[str] | None:
    """`devices:` from YAML front matter: `[A, B]`, `A, B` or a `- A` list. None = every device."""
    lines = content.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    found: list[str] | None = None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            break
        if not line.lower().startswith("devices:"):
            continue
        value = line.split(":", 1)[1].strip()
        if value:
            found = [v.strip().strip("\"'") for v in value.strip("[]").split(",")]
        else:
            found = []
            for item in lines[i + 1 :]:
                s = item.strip()
                if not s.startswith("- "):
                    break
                found.append(s[2:].strip().strip("\"'"))
        break
    if found is None:
        return None
    return [d.lower() for d in found if d]


def allowed_here(content: str) -> bool:
    devices = doc_devices(content)
    return devices is None or this_device() in devices


@dataclass
class Doc:
    kind: str
    name: str
    content: str
    files: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.kind}/{self.name}"

    @property
    def hash(self) -> str:
        return content_hash(self.content, self.files)


def scan_local(claude: Path) -> dict[str, Doc]:
    docs: dict[str, Doc] = {}
    rules = claude / "rules"
    if rules.is_dir():
        for f in sorted(rules.glob("*.md")):
            text = read_text(f)
            if text is not None and text.strip():
                d = Doc("rule", f.stem, text)
                docs[d.key] = d
    skills = claude / "skills"
    if skills.is_dir():
        for sd in sorted(p for p in skills.iterdir() if p.is_dir()):
            if sd.name.startswith((".", "_")):
                continue
            main = sd / "SKILL.md"
            text = read_text(main) if main.is_file() else None
            if not text or not text.strip():
                continue
            d = Doc("skill", sd.name, text)
            total = len(text.encode("utf-8"))
            for f in sorted(sd.rglob("*")):
                if not f.is_file() or f == main:
                    continue
                rel = f.relative_to(sd)
                if any(part in SKIP_DIRS or part.startswith((".", "_")) for part in rel.parts[:-1]):
                    continue
                if f.name.endswith(".chronicum-tmp"):
                    continue
                body = read_text(f)
                rel_s = rel.as_posix()
                if body is None or total + len(body.encode("utf-8")) > MAX_SKILL_BYTES:
                    d.skipped.append(rel_s)
                    continue
                d.files[rel_s] = body
                total += len(body.encode("utf-8"))
            docs[d.key] = d
    return docs


def local_path(claude: Path, kind: str, name: str) -> Path:
    return claude / "rules" / f"{name}.md" if kind == "rule" else claude / "skills" / name


def write_local(claude: Path, kind: str, name: str, content: str, files: dict[str, str]) -> None:
    if kind == "rule":
        write_text(local_path(claude, kind, name), content)
        return
    root = local_path(claude, kind, name)
    write_text(root / "SKILL.md", content)
    keep = set(files)
    for rel, body in files.items():
        target = (root / rel).resolve()
        if root.resolve() not in target.parents:
            raise ValueError(f"unsafe path in cloud skill {name}: {rel}")
        write_text(target, body)
    # Remove synced text files the cloud no longer has (binaries and skipped folders stay).
    for f in root.rglob("*"):
        if not f.is_file() or f.name == "SKILL.md":
            continue
        rel = f.relative_to(root)
        if any(part in SKIP_DIRS or part.startswith((".", "_")) for part in rel.parts[:-1]):
            continue
        if rel.as_posix() not in keep and read_text(f) is not None:
            f.unlink()


def stash(claude: Path, bucket: str, kind: str, name: str) -> Path | None:
    """Move/copy the local copy aside (conflicts / trash) instead of losing it."""
    src = local_path(claude, kind, name)
    if not src.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = claude / bucket / stamp / kind / src.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dest, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dest)
    return dest


# --------------------------------------------------------------------------- HTTP


class Api:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: Any = None, params: dict[str, str] | None = None) -> tuple[int, Any]:
        url = self.base + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "chronicum-agent-sync/1")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw) if raw else None
            except ValueError:
                return exc.code, {"detail": raw[:300].decode("utf-8", "replace")}


# --------------------------------------------------------------------------- sync


def load_state(claude: Path) -> dict[str, Any]:
    p = claude / STATE_NAME
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(claude: Path, state: dict[str, Any]) -> None:
    write_text(claude / STATE_NAME, json.dumps(state, ensure_ascii=False, indent=2))


def is_disabled(claude: Path) -> bool:
    return bool(load_state(claude).get("disabled"))


def set_disabled(claude: Path, disabled: bool) -> None:
    """Switch kept next to the sync state so the hook and the Chronicum app agree."""
    state = load_state(claude)
    state["disabled"] = bool(disabled)
    claude.mkdir(parents=True, exist_ok=True)
    save_state(claude, state)


class SyncBusy(RuntimeError):
    pass


def sync_locked(api: Api, claude: Path, **kwargs: Any) -> dict[str, list[str]]:
    """sync() with a lock file, so the hook and the Chronicum app never write at the same time."""
    claude.mkdir(parents=True, exist_ok=True)
    lock = claude / LOCK_NAME
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime > LOCK_STALE_SEC:
            lock.unlink()
    except OSError:
        pass
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise SyncBusy("another sync is running") from exc
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return sync(api, claude, **kwargs)
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def session_credentials() -> tuple[str, str] | None:
    """Server URL + token saved by the local Chronicum app after signing in through the server."""
    raw = os.environ.get("CHRONICUM_SESSION_FILE")
    path = Path(raw) if raw else Path(__file__).resolve().parents[1] / "data" / "files" / ".sync_session.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    server, token = str(data.get("server") or "").rstrip("/"), str(data.get("token") or "")
    return (server, token) if server and token else None


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def env_sync_credentials() -> tuple[str, str] | None:
    """The sync key the local Chronicum app itself uses (CHRONICUM_SYNC_REMOTE_URL/TOKEN in its .env)."""
    root = Path(__file__).resolve().parents[1]
    merged: dict[str, str] = {}
    for env_path in (root / ".env", root / "backend" / ".env"):  # same order as the app: backend wins
        merged.update(_read_env_file(env_path))
    server = merged.get("CHRONICUM_SYNC_REMOTE_URL", "").strip().rstrip("/")
    token = merged.get("CHRONICUM_SYNC_TOKEN", "").strip()
    return (server, token) if server and token else None


def sync(api: Api, claude: Path, *, dry_run: bool, push_deletes: bool, source: str) -> dict[str, list[str]]:
    report: dict[str, list[str]] = {
        "pulled": [], "pushed": [], "conflicts": [], "trashed": [], "excluded": [], "deleted_in_cloud": [],
        "skipped_files": [], "errors": []
    }
    status, data = api.call("GET", "/api/agent-docs", params={"since": "1970-01-01T00:00:00+00:00"})
    if status != 200 or not isinstance(data, dict):
        if status == 401:
            raise RuntimeError("cloud rejected the key (HTTP 401): sign in to Chronicum again")
        raise RuntimeError(f"cloud list failed: HTTP {status} {str(data)[:200]}")
    remote = {f"{x['kind']}/{x['name']}": x for x in data.get("items") or []}
    state = load_state(claude)
    if state.get("server") and state.get("server") != api.base:
        state = {}  # another server: start fresh, nothing is deleted on either side
    known: dict[str, str] = dict(state.get("items") or {})
    # Cloud docs meant for other devices, by content hash: not downloaded again until they change.
    excluded: dict[str, str] = dict(state.get("excluded") or {})
    local = scan_local(claude)

    def exclude(key: str, cloud_hash: str) -> None:
        """Not for this device: keep it out, move a local copy to the trash (recoverable)."""
        kind, name = key.split("/", 1)
        if not dry_run:
            excluded[key] = cloud_hash
            known.pop(key, None)
            target = local_path(claude, kind, name)
            if target.exists():
                stash(claude, ".chronicum-trash", kind, name)
                shutil.rmtree(target) if target.is_dir() else target.unlink()
        report["excluded"].append(key)

    def pull(key: str) -> None:
        kind, name = key.split("/", 1)
        st, doc = api.call("GET", f"/api/agent-docs/{kind}/{urllib.parse.quote(name, safe='')}")
        if st != 200 or not isinstance(doc, dict):
            report["errors"].append(f"{key}: download HTTP {st}")
            return
        if not allowed_here(doc["content"]):
            exclude(key, doc["content_hash"])
            return
        excluded.pop(key, None)
        if not dry_run:
            write_local(claude, kind, name, doc["content"], dict(doc.get("files") or {}))
            known[key] = doc["content_hash"]
        report["pulled"].append(key)

    def push(d: Doc, base_hash: str | None) -> None:
        body: dict[str, Any] = {"content": d.content, "source": source}
        if d.files:
            body["files"] = d.files
        if base_hash:
            body["base_hash"] = base_hash
        if dry_run:
            report["pushed"].append(d.key)
            return
        st, res = api.call("PUT", f"/api/agent-docs/{d.kind}/{urllib.parse.quote(d.name, safe='')}", body)
        if st == 409:
            stash(claude, ".chronicum-conflicts", d.kind, d.name)
            report["conflicts"].append(d.key)
            pull(d.key)
            return
        if st != 200 or not isinstance(res, dict):
            report["errors"].append(f"{d.key}: upload HTTP {st} {str(res)[:160]}")
            return
        known[d.key] = res["content_hash"]
        report["pushed"].append(d.key)

    for key in sorted(set(remote) | set(local)):
        r = remote.get(key)
        d = local.get(key)
        s = known.get(key)
        r_live = r is not None and not r.get("deleted")
        if d is not None and d.skipped:
            report["skipped_files"].extend(f"{key}/{p}" for p in d.skipped)
        try:
            if r_live and excluded.get(key) == r["content_hash"]:
                if d is not None:
                    exclude(key, r["content_hash"])  # a stale copy came back (e.g. restored by hand)
                continue
            if r_live and d is not None and d.hash == r["content_hash"] and not allowed_here(d.content):
                exclude(key, r["content_hash"])
                continue
            if d is None:
                if not r_live:
                    known.pop(key, None)
                elif s is not None and push_deletes:
                    kind, name = key.split("/", 1)
                    if not dry_run:
                        api.call("DELETE", f"/api/agent-docs/{kind}/{urllib.parse.quote(name, safe='')}",
                                 params={"source": source})
                        known.pop(key, None)
                    report["deleted_in_cloud"].append(key)
                else:
                    pull(key)  # new in the cloud, or deleted only here (comes back: safe default)
                continue
            lh = d.hash
            if not r_live:
                if r is not None and s is not None and lh == s:
                    if not dry_run:
                        stash(claude, ".chronicum-trash", d.kind, d.name)
                        target = local_path(claude, d.kind, d.name)
                        shutil.rmtree(target) if target.is_dir() else target.unlink()
                        known.pop(key, None)
                    report["trashed"].append(key)
                else:
                    push(d, None)  # new here, or edited here after a cloud delete
                continue
            rh = r["content_hash"]
            if lh == rh:
                known[key] = rh
            elif s is not None and lh == s:
                pull(key)
            elif s is not None and rh == s:
                push(d, rh)
            else:
                if not dry_run:
                    stash(claude, ".chronicum-conflicts", d.kind, d.name)
                report["conflicts"].append(key)
                pull(key)
        except (OSError, ValueError) as exc:
            report["errors"].append(f"{key}: {exc}")

    if not dry_run:
        save_state(
            claude,
            {
                "server": api.base,
                "items": known,
                "excluded": {k: v for k, v in excluded.items() if k in remote},
                "last_sync": datetime.now(timezone.utc).isoformat(),
                "disabled": bool(load_state(claude).get("disabled")),
            },
        )
    return report


# --------------------------------------------------------------------------- setup commands


def do_login(base: str) -> int:
    print(f"Chronicum: {base}")
    username = input("Логин (email или имя): ").strip()
    password = getpass.getpass("Пароль: ")
    api = Api(base, "")
    st, res = api.call("POST", "/api/auth/login", {"username": username, "password": password})
    if st != 200 or not isinstance(res, dict) or not res.get("token"):
        print(f"Вход не удался (HTTP {st}): {(res or {}).get('detail', '') if isinstance(res, dict) else ''}")
        return 1
    api.token = res["token"]
    st, tok = api.call("POST", "/api/auth/tokens", {"label": f"agent-sync ({platform.node() or 'pc'})"})
    if st != 200 or not isinstance(tok, dict) or not tok.get("token"):
        print(f"Не удалось выпустить ключ (HTTP {st})")
        return 1
    raw = tok["token"]
    if os.name == "nt":
        subprocess.run(["setx", "CHRONICUM_TOKEN", raw], check=True, capture_output=True)
        if base != DEFAULT_URL:
            subprocess.run(["setx", "CHRONICUM_URL", base], check=True, capture_output=True)
        print("Готово: ключ сохранён в переменной CHRONICUM_TOKEN (новые окна и Claude увидят её после перезапуска).")
    else:
        print("Добавьте в ~/.bashrc или ~/.zshrc (ключ показан один раз):")
        print(f"  export CHRONICUM_TOKEN='{raw}'")
    return 0


def do_install_hook(claude: Path) -> int:
    settings_path = claude / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    except ValueError:
        print(f"{settings_path} не читается как JSON, хук не добавлен")
        return 1
    script = Path(__file__).resolve()
    command = f'"{sys.executable}" "{script}" --hook'
    hooks = settings.setdefault("hooks", {})
    groups = hooks.setdefault("SessionStart", [])
    for g in groups:
        for h in g.get("hooks", []):
            if "agent_sync.py" in str(h.get("command", "")):
                h["command"] = command
                h["timeout"] = 30
                settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
                print("Хук уже был, команда обновлена.")
                return 0
    groups.append({"matcher": "startup", "hooks": [{"type": "command", "command": command, "timeout": 30}]})
    if settings_path.exists():
        shutil.copy2(settings_path, settings_path.with_name(f"settings.json.bak-{int(time.time())}"))
    settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Хук SessionStart добавлен: скиллы и правила синхронизируются при каждом запуске Claude Code.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync Claude skills and rules with the Chronicum cloud")
    ap.add_argument("--server", default=os.environ.get("CHRONICUM_URL") or DEFAULT_URL)
    ap.add_argument("--claude-dir", default=str(Path.home() / ".claude"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--hook", action="store_true", help="quiet, never fails (for SessionStart)")
    ap.add_argument("--push-deletes", action="store_true", help="also delete in the cloud what you deleted here")
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--install-hook", action="store_true")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Claude Code reads hook output as UTF-8 (Windows pipes default to cp1251)
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    base = args.server.rstrip("/")
    claude = Path(args.claude_dir).expanduser()

    if args.login:
        return do_login(base)
    if args.install_hook:
        return do_install_hook(claude)

    if args.hook and is_disabled(claude):
        return 0  # switched off in Chronicum Settings -> IDE
    token = (os.environ.get("CHRONICUM_TOKEN") or "").strip()
    if not token:
        creds = session_credentials() or env_sync_credentials()
        if creds:
            base, token = creds
    if not token:
        if args.hook:
            return 0  # not signed in yet: stay silent (Settings -> IDE shows why), the session starts as usual
        print("Chronicum sync: войдите в Chronicum через сервер или один раз запустите: python agent_sync.py --login",
              file=sys.stderr)
        return 2
    try:
        report = sync_locked(
            Api(base, token),
            claude,
            dry_run=args.dry_run,
            push_deletes=args.push_deletes,
            source=f"agent-sync on {platform.node() or 'pc'}",
        )
    except SyncBusy:
        return 0  # the Chronicum app is syncing right now
    except Exception as exc:  # network down, server error: the session must still start
        print(f"Chronicum sync не выполнен: {exc}", file=sys.stderr if not args.hook else sys.stdout)
        return 0 if args.hook else 1

    changed = {k: v for k, v in report.items() if v and k != "skipped_files"}
    if args.hook:
        if changed:
            parts = [f"{k}: {', '.join(v[:8])}{'…' if len(v) > 8 else ''}" for k, v in changed.items()]
            print("Chronicum: скиллы и правила синхронизированы (" + "; ".join(parts) + ")")
        return 0
    label = "Будет сделано (dry-run)" if args.dry_run else "Синхронизировано"
    print(f"{label}: {base}")
    for k in ("pulled", "pushed", "conflicts", "trashed", "excluded", "deleted_in_cloud", "errors"):
        if report[k]:
            print(f"  {k}: {len(report[k])} — {', '.join(report[k][:20])}{' …' if len(report[k]) > 20 else ''}")
    if report["skipped_files"]:
        print(f"  пропущено файлов (не текст или слишком большие): {len(report['skipped_files'])}")
    if not changed:
        print("  всё уже совпадает")
    if report["conflicts"]:
        print(f"  ваши локальные версии конфликтов сохранены в {claude / '.chronicum-conflicts'}")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
