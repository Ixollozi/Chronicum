"""Lightweight local + optional Gemini embeddings for hybrid semantic search & graph links."""

from __future__ import annotations

import asyncio
import asyncio
import hashlib
import math
import re
from typing import Any, Sequence

import httpx

from app.config import get_settings
from app.logging_setup import get_logger
from app.search.stemmer import normalize_text, stem_word

log = get_logger(__name__)

LOCAL_EMBED_MODEL = "local-hash-v1"
LOCAL_EMBED_DIM = 256

_WORD_RE = re.compile(r"[0-9a-zа-яё]{2,}")

_EMBED_STOP = {
    "a", "an", "the", "and", "or", "to", "of", "in", "on", "for", "with", "is", "are", "was", "were",
    "this", "that", "these", "those", "from", "into", "about", "not", "but", "can", "will", "just",
    "и", "в", "во", "на", "по", "за", "из", "от", "до", "для", "при", "про", "об", "как", "что",
    "это", "эти", "тот", "та", "те", "или", "но", "же", "ли", "бы", "не", "ни", "а", "у", "с", "со",
    "к", "ко", "о", "его", "её", "их", "мы", "вы", "он", "она", "они", "так", "уже", "еще", "ещё",
}


def _hash_bucket(feature: str, dim: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "little")
    idx = (val >> 1) % dim
    sign = 1.0 if (val & 1) == 0 else -1.0
    return idx, sign


def _l2_normalize(vec: list[float], *, decimals: int = 5) -> list[float]:
    norm_sq = sum(x * x for x in vec)
    if norm_sq <= 1e-12:
        return []
    inv = 1.0 / math.sqrt(norm_sq)
    return [round(x * inv, decimals) for x in vec]


def local_embed_text(text: str, *, dim: int = LOCAL_EMBED_DIM) -> list[float]:
    """
    Deterministic, zero-dependency semantic vector using signed feature hashing over
    stemmed unigrams, bigrams, and subword character n-grams (RU + EN).
    """
    norm = normalize_text(text or "")
    if not norm:
        return []
    words = [w for w in _WORD_RE.findall(norm) if w not in _EMBED_STOP]
    if not words:
        words = _WORD_RE.findall(norm)
    if not words:
        return []

    features: dict[str, float] = {}
    stems: list[str] = []
    for w in words[:4000]:
        s = stem_word(w) or w
        stems.append(s)
        k_stem = f"s:{s}"
        features[k_stem] = features.get(k_stem, 0.0) + 1.0
        if w != s:
            k_word = f"w:{w}"
            features[k_word] = features.get(k_word, 0.0) + 0.45
        if len(w) >= 4:
            padded = f"<{w[:18]}>"
            for i in range(len(padded) - 2):
                k3 = f"c3:{padded[i : i + 3]}"
                features[k3] = features.get(k3, 0.0) + 0.22
            for i in range(len(padded) - 3):
                k4 = f"c4:{padded[i : i + 4]}"
                features[k4] = features.get(k4, 0.0) + 0.28

    for i in range(len(stems) - 1):
        kb = f"b:{stems[i]}_{stems[i + 1]}"
        features[kb] = features.get(kb, 0.0) + 0.65

    vec = [0.0] * dim
    for feat, raw_weight in features.items():
        # Sublinear TF damping so repeated boilerplate does not dominate
        weight = 1.0 + math.log(max(1.0, raw_weight)) if raw_weight > 1.0 else raw_weight
        idx, sign = _hash_bucket(feat, dim)
        vec[idx] += sign * weight

    return _l2_normalize(vec)


def extract_representative_excerpt(raw_text: str, *, max_chars: int = 5500) -> str:
    """
    Sample head, middle, and tail of long documents so embeddings reflect the entire material
    rather than only the opening 1.5k characters.
    """
    text = (raw_text or "").strip()
    if not text or len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.45)
    mid_len = int(max_chars * 0.30)
    tail_len = max(200, max_chars - head_len - mid_len)
    mid_start = max(head_len, (len(text) - mid_len) // 2)
    tail_start = max(mid_start + mid_len, len(text) - tail_len)
    head = text[:head_len].rstrip()
    mid = text[mid_start : mid_start + mid_len].strip()
    tail = text[tail_start:].lstrip()
    parts = [p for p in (head, mid, tail) if p]
    return "\n...\n".join(parts)


GOOGLE_DEFAULT_MODEL = "gemini-embedding-001"
GOOGLE_DEFAULT_DIM = 768
_GOOGLE_RETRY_STATUSES = {429, 500, 502, 503, 504}
_GOOGLE_RETRY_DELAY_SEC = 1.5


def _google_model_name(cfg: Any) -> str:
    return (getattr(cfg, "google_embedding_model", GOOGLE_DEFAULT_MODEL) or GOOGLE_DEFAULT_MODEL).strip()


def _google_dimensions(cfg: Any, model: str) -> int:
    """Output dims for Matryoshka-capable `gemini-embedding-*`; 0 = model default (legacy models)."""
    if not model.removeprefix("models/").startswith("gemini-embedding"):
        return 0
    raw = getattr(cfg, "google_embedding_dim", GOOGLE_DEFAULT_DIM)
    try:
        dim = int(raw)
    except (TypeError, ValueError):
        dim = GOOGLE_DEFAULT_DIM
    return dim if dim > 0 else 0


def google_model_tag(cfg: Any) -> str:
    """Stored `embedding.model` tag; dims are part of it so a dim change forces a reindex."""
    model = _google_model_name(cfg)
    dim = _google_dimensions(cfg, model)
    return f"google:{model}" + (f"@{dim}" if dim else "")


async def _google_embed_chunk(
    client: httpx.AsyncClient,
    text: str,
    *,
    api_key: str,
    model_name: str,
    dimensions: int | None = None,
    retries: int = 1,
) -> list[float] | None:
    """One embedContent call. Key goes in a header (never the URL) so httpx logs cannot leak it.

    Retries 429/5xx up to `retries` times, honouring Retry-After (capped), with growing delay —
    bulk callers (reindex) pass a larger value to ride out per-minute quota limits.
    """
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:embedContent"
    payload: dict[str, Any] = {
        "model": f"models/{model_name}",
        "content": {"parts": [{"text": text[:8000]}]},
    }
    if dimensions:
        payload["outputDimensionality"] = int(dimensions)
    headers = {"x-goog-api-key": api_key}
    resp = await client.post(url, headers=headers, json=payload)
    attempt = 0
    while resp.status_code in _GOOGLE_RETRY_STATUSES and attempt < max(0, retries):
        attempt += 1
        try:
            hinted = float(resp.headers.get("retry-after") or 0)
        except ValueError:
            hinted = 0.0
        delay = min(30.0, max(hinted, _GOOGLE_RETRY_DELAY_SEC * (2 ** (attempt - 1))))
        await asyncio.sleep(delay)
        resp = await client.post(url, headers=headers, json=payload)
    resp.raise_for_status()
    data = resp.json()
    values = (data.get("embedding") or {}).get("values")
    if not isinstance(values, list) or not values:
        return None
    return [float(x) for x in values]


# Circuit breaker: key fingerprint -> monotonic deadline until which Google embeddings are skipped.
_google_paused_until: dict[str, float] = {}


def _key_fingerprint(api_key: str) -> str:
    import hashlib

    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def google_embed_pause_remaining(api_key: str) -> float:
    """Seconds left before this key is tried again after a 401/403/429 (0 = usable)."""
    import time

    until = _google_paused_until.get(_key_fingerprint(api_key or ""), 0.0)
    return max(0.0, until - time.monotonic())


def _pause_google_embed(api_key: str, status: int | None) -> None:
    import time

    from app.config import get_settings

    base = max(0, int(getattr(get_settings(), "google_embed_cooldown_sec", 600) or 0))
    if not base or status not in (401, 403, 429):
        return
    # A rejected key will not fix itself in minutes; a quota window usually does.
    seconds = base * 6 if status in (401, 403) else base
    _google_paused_until[_key_fingerprint(api_key)] = time.monotonic() + seconds
    log.warning("google_embed_paused", status=status, seconds=seconds)


def reset_google_embed_pause() -> None:
    _google_paused_until.clear()


async def google_embed_text(
    text: str,
    *,
    api_key: str,
    model: str = GOOGLE_DEFAULT_MODEL,
    timeout: float = 10.0,
    dimensions: int | None = None,
    retries: int = 1,
) -> list[float] | None:
    """Request a dense embedding vector from Gemini's embedContent REST API (chunks long texts)."""
    cleaned = (text or "").strip()
    if not cleaned or not api_key:
        return None
    if google_embed_pause_remaining(api_key) > 0:
        # Key recently rejected / rate-limited: callers fall back to local vectors without a round trip.
        return None
    model_name = model.removeprefix("models/")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if len(cleaned) <= 8000:
                vec = await _google_embed_chunk(
                    client, cleaned, api_key=api_key, model_name=model_name, dimensions=dimensions, retries=retries
                )
                return _l2_normalize(vec) if vec else None

            # Average up to 3 balanced chunks (head, middle, tail) for long documents
            chunks = [
                cleaned[:8000],
                cleaned[max(0, (len(cleaned) - 8000) // 2) : max(0, (len(cleaned) - 8000) // 2) + 8000],
                cleaned[-8000:],
            ]
            vecs: list[list[float]] = []
            for ch in chunks:
                v = await _google_embed_chunk(
                    client, ch, api_key=api_key, model_name=model_name, dimensions=dimensions, retries=retries
                )
                if v:
                    vecs.append(v)
            if not vecs:
                return None
            dim = len(vecs[0])
            avg = [sum(v[i] for v in vecs if len(v) == dim) / len(vecs) for i in range(dim)]
            return _l2_normalize(avg)
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        log.warning(
            "google_embed_failed",
            model=model_name,
            error=f"http_{status}" if status else type(exc).__name__,
        )
        _pause_google_embed(api_key, status)
        return None


def material_embedding_text(
    material: Any,
    *,
    category_name: str | None = None,
    tag_names: Sequence[str] | None = None,
) -> str:
    """Build weighted canonical text representation of a Material for embedding."""
    parts: list[str] = []
    title = (getattr(material, "title", None) or "").strip()
    if title:
        # Repeat title to give it higher lexical/semantic weight
        parts.append(title)
        parts.append(title)
    summary = (getattr(material, "summary", None) or "").strip()
    if summary:
        parts.append(summary)
    main_idea = (getattr(material, "main_idea", None) or "").strip()
    if main_idea:
        parts.append(main_idea)
    digest = (getattr(material, "digest", None) or "").strip()
    if digest:
        parts.append(digest[:1200])
    if category_name is not None:
        if category_name.strip():
            parts.append(category_name.strip())
    else:
        cat = getattr(material, "category", None)
        if cat is not None and getattr(cat, "name", None):
            parts.append(str(cat.name))
    if tag_names is not None:
        clean_tags = [str(t).strip() for t in tag_names if str(t).strip()]
    else:
        tags = getattr(material, "tags", None) or []
        clean_tags = [mt.tag.name for mt in tags if getattr(mt, "tag", None) and getattr(mt.tag, "name", None)]
    if clean_tags:
        parts.append(" ".join(clean_tags))
    for field in ("tools", "technologies", "key_ideas", "practical_takeaways"):
        vals = getattr(material, field, None) or []
        if isinstance(vals, list) and vals:
            parts.append(" ".join(str(v) for v in vals[:12] if v))
    raw_text = (getattr(material, "raw_text", None) or "").strip()
    if raw_text:
        parts.append(extract_representative_excerpt(raw_text, max_chars=5500))
    return "\n".join(parts).strip()


async def resolve_google_keys(
    cfg: Any,
    *,
    session: Any | None = None,
    api_key: str | None = None,
) -> list[str]:
    """Usable Gemini keys in priority order: explicit arg, CRM key pool (DB), .env."""
    keys: list[str] = []
    if api_key and not api_key.strip().startswith("your_"):
        keys.append(api_key.strip())
    if session is not None:
        try:
            from app.services.key_pool import acquire_keys, call_with_supported_kwargs
            from app.services.quotas import QuotaExceededError

            for pk in await call_with_supported_kwargs(
                acquire_keys, session, "google", check_quota=True, charge_quota=False
            ):
                if pk.api_key and pk.api_key not in keys:
                    keys.append(pk.api_key)
        except QuotaExceededError:
            return keys
        except Exception:
            pass
    env_key = (getattr(cfg, "google_ai_api_key", "") or "").strip()
    if env_key and not env_key.startswith("your_") and env_key.lower() not in {"replace_me", "changeme", "xxx"}:
        if env_key not in keys:
            keys.append(env_key)
    return keys


async def compute_embedding(
    text: str,
    *,
    settings: Any | None = None,
    api_key: str | None = None,
    session: Any | None = None,
    google_keys: Sequence[str] | None = None,
    allow_fallback: bool = True,
    retries: int = 1,
) -> dict[str, Any] | None:
    """
    Compute an embedding payload `{"model": str, "dim": int, "vec": list[float]}`.
    Respects `settings.embedding_provider`:
      - "off": returns None
      - "google": Gemini embedContent with explicit / CRM-pool / .env key
      - "auto" (default): Gemini when any Google key is available, otherwise local
      - "local": deterministic zero-dependency local-hash-v1
    A Gemini failure falls back to local-hash-v1 only when `allow_fallback` is true;
    callers that persist vectors (reindex) pass False so a transient outage never
    overwrites state with a downgraded vector. `google_keys` lets callers resolve
    keys once instead of touching the DB session per call.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    cfg = settings or get_settings()
    provider = (getattr(cfg, "embedding_provider", "auto") or "auto").strip().lower()
    if provider == "off":
        return None

    if provider in {"google", "auto"}:
        candidate_keys = (
            list(google_keys)
            if google_keys is not None
            else await resolve_google_keys(cfg, session=session, api_key=api_key)
        )
        model = _google_model_name(cfg)
        dim = _google_dimensions(cfg, model)
        extra: dict[str, Any] = {"dimensions": dim} if dim else {}
        if retries != 1:
            extra["retries"] = retries
        tag = google_model_tag(cfg)
        for key in candidate_keys:
            vec = await google_embed_text(cleaned, api_key=key, model=model, **extra)
            if vec:
                return {"model": tag, "dim": len(vec), "vec": vec}
        if not allow_fallback:
            return None

    vec = local_embed_text(cleaned)
    if not vec:
        return None
    return {"model": LOCAL_EMBED_MODEL, "dim": len(vec), "vec": vec}


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    val = dot / math.sqrt(na * nb)
    return max(-1.0, min(1.0, val))


def material_vector_for_model(material: Any, model_name: str) -> list[float]:
    """Return stored embedding vector if its model matches; otherwise compute local fallback."""
    emb = getattr(material, "embedding", None)
    if isinstance(emb, dict) and emb.get("model") == model_name:
        vec = emb.get("vec")
        if isinstance(vec, list) and vec:
            return vec
    if model_name == LOCAL_EMBED_MODEL:
        text = material_embedding_text(material)
        return local_embed_text(text) if text else []
    return []


def active_embedding_model(settings: Any | None = None) -> str | None:
    """Static target model for the configured provider (no key lookup: `auto` reports local).

    Use `resolve_target_model` when the real target depends on available Gemini keys.
    """
    cfg = settings or get_settings()
    provider = (getattr(cfg, "embedding_provider", "auto") or "auto").strip().lower()
    if provider == "off":
        return None
    if provider == "google":
        return google_model_tag(cfg)
    return LOCAL_EMBED_MODEL


async def resolve_target_model(
    cfg: Any,
    *,
    session: Any | None = None,
    api_key: str | None = None,
) -> tuple[str | None, list[str]]:
    """(model tag new vectors should carry, usable Gemini keys). `auto` = Gemini iff a key exists."""
    provider = (getattr(cfg, "embedding_provider", "auto") or "auto").strip().lower()
    if provider == "off":
        return None, []
    if provider == "local":
        return LOCAL_EMBED_MODEL, []
    keys = await resolve_google_keys(cfg, session=session, api_key=api_key)
    if provider == "google" or keys:
        return google_model_tag(cfg), keys
    return LOCAL_EMBED_MODEL, []


async def reindex_embeddings(
    session: Any,
    *,
    force: bool = False,
    limit: int | None = None,
    settings: Any | None = None,
    concurrency: int = 2,
    batch_size: int = 20,
    user_id: str | None = None,
    scope_user: bool = False,
) -> dict[str, Any]:
    """Recompute stored embeddings for materials whose model differs from the target model.

    Idempotent: rows already on the target model are skipped (unless `force`).
    Target is resolved from provider + available keys (`auto` = Gemini iff a key exists,
    else local-hash-v1 — reported honestly via `google_available`). When the target is
    Gemini, a failed call leaves the row untouched (counted in `failed`) instead of
    overwriting it with a local vector. Network calls run without an open SQLite write
    transaction; each batch is committed on its own and `updated_at` is not bumped.
    `limit` caps the number of rows to (re)compute.
    """
    from sqlalchemy import select, update
    from sqlalchemy.orm import selectinload
    from sqlalchemy.orm.attributes import set_committed_value

    from app.models import Material, MaterialTag, ProcessingStatus

    cfg = settings or get_settings()
    target_model, keys = await resolve_target_model(cfg, session=session)
    if target_model is None:
        return {"updated": 0, "skipped": 0, "failed": 0, "target_model": None, "google_available": bool(keys)}
    target_is_google = target_model.startswith("google:")

    q = (
        select(Material)
        .options(
            selectinload(Material.category),
            selectinload(Material.tags).selectinload(MaterialTag.tag),
        )
        .where(Material.processing_status == ProcessingStatus.DONE.value)
        .order_by(Material.created_at.desc())
    )
    if scope_user:
        q = q.where(Material.user_id == user_id)
    rows = (await session.execute(q)).scalars().all()

    skipped = 0
    todo: list[tuple[Any, str, str]] = []
    for m in rows:
        cur_model = m.embedding.get("model") if isinstance(m.embedding, dict) else None
        if not force and cur_model == target_model:
            skipped += 1
            continue
        emb_text = material_embedding_text(m)
        if not emb_text.strip():
            skipped += 1
            continue
        todo.append((m, m.id, emb_text))
    if limit is not None and limit > 0 and len(todo) > limit:
        skipped += len(todo) - limit
        todo = todo[:limit]
    if todo:
        # End the read snapshot before slow network I/O so later UPDATEs cannot hit SQLITE_BUSY_SNAPSHOT.
        await session.commit()

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _embed(text: str) -> dict[str, Any] | None:
        async with sem:
            return await compute_embedding(
                text,
                settings=cfg,
                google_keys=keys,
                allow_fallback=not target_is_google,
                retries=6 if target_is_google else 1,
            )

    updated = 0
    failed = 0
    for start in range(0, len(todo), max(1, batch_size)):
        chunk = todo[start : start + max(1, batch_size)]
        payloads = await asyncio.gather(*(_embed(text) for _, _, text in chunk))
        pending: list[tuple[Any, str, dict[str, Any]]] = []
        for (m, mid, _), payload in zip(chunk, payloads):
            if payload and payload.get("model") == target_model:
                pending.append((m, mid, payload))
            else:
                failed += 1
        if not pending:
            continue
        for _, mid, payload in pending:
            await session.execute(
                update(Material)
                .where(Material.id == mid)
                .values(embedding=payload, updated_at=Material.updated_at)
            )
        await session.commit()
        for m, _, payload in pending:
            set_committed_value(m, "embedding", payload)
        updated += len(pending)

    return {
        "updated": updated,
        "skipped": skipped,
        "failed": failed,
        "target_model": target_model,
        "google_available": bool(keys),
    }
