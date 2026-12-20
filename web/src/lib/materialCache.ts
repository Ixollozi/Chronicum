"use client";

import {
  AUTH_CHANGED_EVENT,
  client,
  getToken,
  type MaterialDetail,
  type MaterialListItem,
} from "@/lib/api";

type CachedEntry<T> = {
  value: T;
  ts: number;
};

const MAX_LIST_ENTRIES = 300;
const MAX_DETAIL_ENTRIES = 60;
const MAX_RAW_TEXT_ENTRIES = 20;

const listCache = new Map<string, CachedEntry<MaterialListItem>>();
const detailCache = new Map<string, CachedEntry<MaterialDetail>>();
const rawTextCache = new Map<string, CachedEntry<string>>();
const inflightCard = new Map<string, Promise<MaterialDetail>>();
const inflightRawText = new Map<string, Promise<string>>();

let listenerBound = false;
let lastTokenSnapshot: string | null = null;

function ensureAuthInvalidation() {
  if (typeof window === "undefined" || listenerBound) return;
  listenerBound = true;
  lastTokenSnapshot = getToken();
  const onAuthChange = () => {
    const cur = getToken();
    if (!cur || cur !== lastTokenSnapshot) {
      clearMaterialCache();
    }
    lastTokenSnapshot = cur;
  };
  window.addEventListener(AUTH_CHANGED_EVENT, onAuthChange);
  window.addEventListener("storage", onAuthChange);
}

function pruneMap<T>(map: Map<string, CachedEntry<T>>, max: number) {
  while (map.size > max) {
    const oldestKey = map.keys().next().value;
    if (oldestKey === undefined) break;
    map.delete(oldestKey);
  }
}

export function clearMaterialCache() {
  listCache.clear();
  detailCache.clear();
  rawTextCache.clear();
  inflightCard.clear();
  inflightRawText.clear();
}

export function invalidateMaterialCache(id?: string) {
  if (!id) {
    clearMaterialCache();
    return;
  }
  listCache.delete(id);
  detailCache.delete(id);
  rawTextCache.delete(id);
  inflightCard.delete(id);
  inflightRawText.delete(id);
}

export function seedMaterialList(items: MaterialListItem[]) {
  ensureAuthInvalidation();
  const now = Date.now();
  for (const item of items) {
    if (!item?.id) continue;
    listCache.delete(item.id);
    listCache.set(item.id, { value: item, ts: now });
  }
  pruneMap(listCache, MAX_LIST_ENTRIES);
}

export function getCachedListItem(id: string): MaterialListItem | null {
  ensureAuthInvalidation();
  return listCache.get(id)?.value ?? null;
}

export function seedMaterialDetailFromListItem(item: MaterialListItem): MaterialDetail {
  return {
    ...item,
    raw_text: null,
    has_raw_text: false,
    raw_text_length: 0,
    key_ideas: [],
    practical_takeaways: [],
    tools: [],
    technologies: [],
    links: [],
    code_blocks: [],
    usefulness_reason: null,
    error_message: null,
    duration_seconds: null,
    has_audio: false,
    usage_tokens_in: 0,
    usage_tokens_out: 0,
    usage_audio_seconds: 0,
    digest: null,
    detailed_explanation: null,
    objective_evaluation: null,
    ai_opinion: null,
    ai_opinion_sources: [],
    ai_opinion_at: null,
    contradictions: [],
    fact_check_result: null,
    key_moments: [],
  };
}

export function setCachedMaterialDetail(detail: MaterialDetail) {
  ensureAuthInvalidation();
  const now = Date.now();
  const cachedRaw = rawTextCache.get(detail.id)?.value;
  const merged: MaterialDetail =
    !detail.raw_text && cachedRaw
      ? { ...detail, raw_text: cachedRaw, has_raw_text: true, raw_text_length: cachedRaw.length }
      : detail;
  if (merged.raw_text) {
    rawTextCache.delete(detail.id);
    rawTextCache.set(detail.id, { value: merged.raw_text, ts: now });
    pruneMap(rawTextCache, MAX_RAW_TEXT_ENTRIES);
  }
  detailCache.delete(detail.id);
  detailCache.set(detail.id, { value: merged, ts: now });
  pruneMap(detailCache, MAX_DETAIL_ENTRIES);

  // Keep list cache fresh too
  listCache.delete(detail.id);
  listCache.set(detail.id, {
    value: {
      id: detail.id,
      title: detail.title,
      source_type: detail.source_type,
      entry_kind: detail.entry_kind,
      source_url: detail.source_url,
      summary: detail.summary,
      main_idea: detail.main_idea,
      category: detail.category,
      tags: detail.tags,
      usefulness_score: detail.usefulness_score,
      processing_status: detail.processing_status,
      processing_stage: detail.processing_stage,
      trust_level: detail.trust_level,
      analysis_confidence: detail.analysis_confidence,
      fact_check: detail.fact_check,
      fact_check_note: detail.fact_check_note,
      created_at: detail.created_at,
    },
    ts: now,
  });
  pruneMap(listCache, MAX_LIST_ENTRIES);
}

export function getCachedMaterialDetail(
  id: string
): { detail: MaterialDetail; ageMs: number } | null {
  ensureAuthInvalidation();
  const hit = detailCache.get(id);
  if (!hit) return null;
  return { detail: hit.value, ageMs: Date.now() - hit.ts };
}

export function getCachedRawText(id: string): string | null {
  ensureAuthInvalidation();
  return rawTextCache.get(id)?.value ?? null;
}

export function setCachedRawText(id: string, text: string) {
  ensureAuthInvalidation();
  const now = Date.now();
  rawTextCache.delete(id);
  rawTextCache.set(id, { value: text, ts: now });
  pruneMap(rawTextCache, MAX_RAW_TEXT_ENTRIES);
  const existing = detailCache.get(id);
  if (existing) {
    detailCache.set(id, {
      value: {
        ...existing.value,
        raw_text: text,
        has_raw_text: text.length > 0,
        raw_text_length: text.length,
      },
      ts: existing.ts,
    });
  }
}

export function fetchMaterialCardDedup(
  id: string,
  opts?: { force?: boolean; freshMs?: number }
): Promise<MaterialDetail> {
  ensureAuthInvalidation();
  const freshMs = opts?.freshMs ?? 0;
  if (!opts?.force && freshMs > 0) {
    const cached = getCachedMaterialDetail(id);
    if (
      cached &&
      cached.ageMs < freshMs &&
      cached.detail.processing_status !== "queued" &&
      cached.detail.processing_status !== "processing"
    ) {
      return Promise.resolve(cached.detail);
    }
  }
  const existing = inflightCard.get(id);
  if (existing) return existing;

  const p = client
    .getMaterialCard(id)
    .then((data) => {
      setCachedMaterialDetail(data);
      return getCachedMaterialDetail(id)?.detail ?? data;
    })
    .finally(() => {
      inflightCard.delete(id);
    });
  inflightCard.set(id, p);
  return p;
}

export function prefetchMaterialCard(id: string) {
  if (!id || typeof window === "undefined" || !getToken()) return;
  const cached = getCachedMaterialDetail(id);
  if (
    cached &&
    cached.ageMs < 30_000 &&
    cached.detail.processing_status !== "queued" &&
    cached.detail.processing_status !== "processing"
  ) {
    return;
  }
  void fetchMaterialCardDedup(id).catch(() => undefined);
}

export function fetchMaterialRawTextDedup(id: string): Promise<string> {
  ensureAuthInvalidation();
  const cached = rawTextCache.get(id);
  if (cached) return Promise.resolve(cached.value);
  const existing = inflightRawText.get(id);
  if (existing) return existing;

  const p = client
    .getMaterialRawText(id)
    .then((res) => {
      const txt = res.raw_text || "";
      setCachedRawText(id, txt);
      return txt;
    })
    .finally(() => {
      inflightRawText.delete(id);
    });
  inflightRawText.set(id, p);
  return p;
}
