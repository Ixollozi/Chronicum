"""Pure comparison of two sync manifests (what each side has) — no DB, no network.

A cursor on `updated_at` loses a card that reaches the server late with an old date
(device was offline). Comparing full id/date lists cannot lose anything and heals itself.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

EPHEMERAL = {"queued", "processing"}
KINDS = ("material", "client")


@dataclass
class SyncPlan:
    pull: dict[str, list[str]] = field(default_factory=lambda: {k: [] for k in KINDS})
    push: dict[str, list[str]] = field(default_factory=lambda: {k: [] for k in KINDS})
    pull_tombstones: list[dict[str, Any]] = field(default_factory=list)
    push_tombstones: list[dict[str, Any]] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (
            any(self.pull.values()) or any(self.push.values()) or self.pull_tombstones or self.push_tombstones
        )


def manifest_digest(manifest: dict[str, Any]) -> str:
    body = {k: manifest.get(k) or [] for k in ("material", "client", "tombstones")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _tombs(manifest: dict[str, Any]) -> dict[tuple[str, str], datetime]:
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return {
        (str(t["entity_type"]), str(t["entity_id"])): _dt(t.get("deleted_at")) or epoch
        for t in manifest.get("tombstones") or []
    }


def build_plan(local: dict[str, Any], remote: dict[str, Any]) -> SyncPlan:
    """Newest event per id wins; a delete wins over a live row of the same age."""
    plan = SyncPlan()
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    lt, rt = _tombs(local), _tombs(remote)

    def tomb(kind: str, eid: str, when: datetime) -> dict[str, Any]:
        return {"entity_type": kind, "entity_id": eid, "deleted_at": when.isoformat()}

    for kind in KINDS:
        lrows = {r["id"]: r for r in local.get(kind) or []}
        rrows = {r["id"]: r for r in remote.get(kind) or []}
        ids = lrows.keys() | rrows.keys() | {i for k, i in lt.keys() | rt.keys() if k == kind}
        for eid in sorted(ids):
            lrow, rrow = lrows.get(eid), rrows.get(eid)
            lu = (_dt(lrow.get("u")) or epoch) if lrow else None
            ru = (_dt(rrow.get("u")) or epoch) if rrow else None
            ld, rd = lt.get((kind, eid)), rt.get((kind, eid))
            live = max((d for d in (lu, ru) if d is not None), default=None)
            dead = max((d for d in (ld, rd) if d is not None), default=None)
            if dead is not None and (live is None or dead >= live):
                if lrow or ld is None or ld < dead:
                    plan.pull_tombstones.append(tomb(kind, eid, dead))
                if rrow or rd is None or rd < dead:
                    plan.push_tombstones.append(tomb(kind, eid, dead))
                continue
            if lu is None or (ru is not None and ru > lu):
                # Unfinished cards travel once settled; a local job must not be disturbed.
                if rrow.get("s") not in EPHEMERAL and (lrow or {}).get("s") not in EPHEMERAL:
                    plan.pull[kind].append(eid)
            elif ru is None or lu > ru:
                if lrow.get("s") not in EPHEMERAL:
                    plan.push[kind].append(eid)

    for key in sorted(lt.keys() | rt.keys()):
        if key[0] in KINDS:
            continue
        if key not in lt:
            plan.pull_tombstones.append(tomb(*key, rt[key]))
        elif key not in rt:
            plan.push_tombstones.append(tomb(*key, lt[key]))
    return plan


def file_transfers(local: dict[str, Any], remote: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(download, upload) material ids. Media removed on purpose is never brought back."""
    lrows = {r["id"]: r for r in local.get("material") or []}
    rrows = {r["id"]: r for r in remote.get("material") or []}
    both = sorted(lrows.keys() & rrows.keys())
    purged = {i for i in both if lrows[i].get("p") or rrows[i].get("p")}
    down = [i for i in both if rrows[i].get("f") and not lrows[i].get("f") and i not in purged]
    up = [i for i in both if lrows[i].get("f") and not rrows[i].get("f") and i not in purged]
    return down, up
