export type EntryKind = "knowledge" | "task" | "rule" | string;

export type ComposerMode = "auto" | "ask" | "knowledge" | "task" | "rule";

export type MaterialListItem = {
  id: string;
  title: string | null;
  source_type: string;
  entry_kind?: EntryKind;
  source_url: string | null;
  summary: string | null;
  main_idea: string | null;
  category: string | null;
  tags: string[];
  usefulness_score: number | null;
  processing_status: string;
  processing_stage: string | null;
  trust_level?: "mcp_safe" | "review" | "weak" | string | null;
  analysis_confidence?: number | null;
  fact_check?: string | null;
  fact_check_note?: string | null;
  created_at: string | null;
};

export type MaterialLink = {
  url: string;
  title?: string;
  source?: string;
  page_title?: string | null;
  verified?: string;
  title_status?: string;
};

export type CodeBlock = {
  title?: string;
  language?: string;
  code: string;
};

export type MaterialDetail = MaterialListItem & {
  raw_text: string | null;
  has_raw_text?: boolean;
  raw_text_length?: number;
  key_ideas: string[];
  practical_takeaways: string[];
  tools: string[];
  technologies: string[];
  links: Array<string | MaterialLink>;
  code_blocks?: CodeBlock[];
  usefulness_reason: string | null;
  error_message: string | null;
  duration_seconds: number | null;
  has_audio?: boolean;
  usage_tokens_in: number;
  usage_tokens_out: number;
  usage_audio_seconds: number;
  digest?: string | null;
  detailed_explanation?: string | null;
  objective_evaluation?: {
    pros?: string[];
    cons?: string[];
    risks?: string[];
    best_for?: string;
    verdict?: string;
    score_agreement?: number;
  } | null;
  ai_opinion?: string | null;
  ai_opinion_sources?: string[];
  ai_opinion_at?: string | null;
  contradictions?: { with: string; with_title?: string | null; claim?: string | null }[];
  fact_check_result?: {
    mode: "search" | "model";
    claims: { text: string; verdict: string; note?: string }[];
    sources: { title: string; url: string }[];
    checked_at: string;
  } | null;
  key_moments?: {
    t_sec: number;
    caption: string;
    why: string;
    when_to_apply: string;
    quote?: string;
    visible_text?: string;
    image_relpath?: string | null;
  }[];
};

export function normalizeMaterialLinks(links: Array<string | MaterialLink> | null | undefined): MaterialLink[] {
  if (!links?.length) return [];
  const out: MaterialLink[] = [];
  const seen = new Set<string>();
  for (const item of links) {
    if (typeof item === "string") {
      const url = item.trim();
      if (!url) continue;
      const key = url.replace(/^https?:\/\//i, "").replace(/^www\./i, "").replace(/\/$/, "").toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({ url, title: "", source: "" });
      continue;
    }
    const url = (item.url || "").trim();
    if (!url) continue;
    const key = url.replace(/^https?:\/\//i, "").replace(/^www\./i, "").replace(/\/$/, "").toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    const cardTitle = (item.title || "").trim();
    const pageTitle = (item.page_title || "").trim();
    const title =
      cardTitle ||
      (pageTitle && (item.title_status || "ok") !== "blocked" && (item.title_status || "ok") !== "soft_404"
        ? pageTitle
        : "");
    out.push({ ...item, url, title, source: item.source || "" });
  }
  return out;
}

export function normalizeCodeBlocks(blocks: CodeBlock[] | null | undefined): CodeBlock[] {
  if (!blocks?.length) return [];
  return blocks
    .map((b) => ({
      title: (b.title || "").trim(),
      language: (b.language || "text").trim() || "text",
      code: (b.code || "").replace(/\r\n/g, "\n").trim(),
    }))
    .filter((b) => b.code.length > 0);
}

export type PersonalProfile = {
  role: string;
  goals: string[];
  focuses: string[];
  anti_focuses: string[];
  horizon: "now" | "90d" | "long" | string;
  current_priorities: string;
};

export type AppSettings = {
  default_depth: "compact" | "standard" | "detailed" | string;
  auto_moments: boolean;
  video_full?: boolean;
  provider_order: string[];
  personal_profile: PersonalProfile;
};

export type ApiKeyItem = {
  id: number | string;
  provider: string;
  label: string | null;
  hint: string;
  enabled: boolean;
  source: string;
  last_ok_at: string | null;
  last_error: string | null;
};

export type TagStatusValue = "pending" | "approved" | "rejected";

export type TagItem = {
  id: number;
  name: string;
  status: TagStatusValue | string;
};

export type ComposerBatchItem = {
  id: string;
  status: string;
  already_exists: boolean;
};

export type ComposerResult = {
  intent: "url" | "note" | "search" | "refuse" | "task" | "rule" | "batch" | string;
  message: string;
  material_id: string | null;
  answer: string | null;
  sources: MaterialListItem[];
  already_exists?: boolean;
  items?: ComposerBatchItem[];
};

export type GraphNodeType = "material" | "client" | "tag" | "category" | string;

export type GraphCluster = {
  id: string;
  label: string;
  category: string | null;
  color: string;
  color_slot: string;
  count: number;
  avg_score: number | null;
  x: number;
  y: number;
  radius: number;
  hull: [number, number][];
  top_tags: string[];
  top_tools: string[];
};

export type GraphNode = {
  id: string;
  type: GraphNodeType;
  title: string;
  category: string | null;
  cluster_id?: string | null;
  tags: string[];
  tools?: string[];
  score: number | null;
  status: string;
  source_type: string;
  url?: string | null;
  summary?: string | null;
  created_at?: string | null;
  x?: number;
  y?: number;
  degree: number;
};

export type GraphEdge = {
  source: string;
  target: string;
  reason: "shared_tool" | "semantic" | "link" | "client" | string;
  weight?: number | null;
  label?: string | null;
  similarity?: number | null;
};

export type GraphClusterEdge = {
  source: string;
  target: string;
  weight: number;
  shared_edges: number;
  similarity?: number | null;
  top_tools: string[];
};

export type GraphFacetItem = {
  key: string;
  label: string;
  count: number;
};

export type GraphFacets = {
  categories: GraphFacetItem[];
  tags: GraphFacetItem[];
  tools: GraphFacetItem[];
  source_types: GraphFacetItem[];
};

export type GraphMeta = {
  total_materials: number;
  total_nodes: number;
  total_edges: number;
  total_clusters: number;
  uncategorized_count: number;
  untagged_count: number;
  max_degree: number;
  median_degree: number;
  edge_counts: Record<string, number>;
  facets: GraphFacets;
};

export type GraphPayload = {
  clusters?: GraphCluster[];
  nodes: GraphNode[];
  edges?: GraphEdge[];
  links: GraphEdge[];
  cluster_edges?: GraphClusterEdge[];
  meta?: GraphMeta;
};

export type SearchFeedbackOut = {
  id: number;
  query: string;
  helpful: boolean;
  source_ids: string[];
  comment: string | null;
  created_at: string | null;
};

export type CookiesStatus = {
  configured: boolean;
  source: "env" | "managed" | "browser" | "none" | string;
  path: string | null;
  browser: string | null;
  entries: number;
  domains: string[];
  platforms: Record<string, boolean>;
  writable: boolean;
};

import { createAuthClient, DEV_LOGGED_OUT_KEY } from "@/lib/authFlow";
import { assertSafeApiPath, resolveClientApiBaseUrl } from "@/lib/security";

const API_URL = resolveClientApiBaseUrl(process.env.NEXT_PUBLIC_API_URL, {
  direct: process.env.NEXT_PUBLIC_API_DIRECT === "true",
});
const TOKEN_KEY = "chronicum_token";
export const AUTH_CHANGED_EVENT = "chronicum:auth-changed";

let memoryToken = "";

function notifyAuthChanged(reason?: string) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent(AUTH_CHANGED_EVENT, { detail: { reason } }));
}

export function apiBaseUrl(): string {
  return API_URL ? API_URL.replace(/\/$/, "") : "/api";
}

export function apiPath(path: string): string {
  const safePath = assertSafeApiPath(path);
  return `${API_URL}${safePath}`;
}

export function getToken(): string {
  if (typeof window === "undefined") return "";
  if (memoryToken) return memoryToken;
  // Session token lives in localStorage so it survives closing the tab and phone browser
  // restarts (server JWT TTL is 30 days). Legacy sessionStorage entries are migrated once.
  try {
    const stored = window.localStorage.getItem(TOKEN_KEY) || "";
    if (stored) {
      memoryToken = stored;
      return stored;
    }
    const legacy = window.sessionStorage.getItem(TOKEN_KEY) || "";
    if (legacy) {
      memoryToken = legacy;
      window.localStorage.setItem(TOKEN_KEY, legacy);
      window.sessionStorage.removeItem(TOKEN_KEY);
      return legacy;
    }
  } catch {
    return memoryToken;
  }
  return "";
}

export function setToken(token: string) {
  if (typeof window === "undefined") return;
  const clean = token.trim();
  memoryToken = clean;
  try {
    window.localStorage.setItem(TOKEN_KEY, clean);
    window.sessionStorage.removeItem(DEV_LOGGED_OUT_KEY);
    window.sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    // Fallback to in-memory session when storage is unavailable
  }
  notifyAuthChanged("login");
}

export function clearToken(reason = "logout") {
  if (typeof window === "undefined") return;
  memoryToken = "";
  try {
    window.sessionStorage.removeItem(TOKEN_KEY);
    window.localStorage.removeItem(TOKEN_KEY);
    if (reason === "logout") {
      window.sessionStorage.setItem(DEV_LOGGED_OUT_KEY, "1");
    }
  } catch {
    // Ignore storage errors on clear
  }
  notifyAuthChanged(reason);
}

export async function verifyToken(candidate: string): Promise<void> {
  const tok = candidate.trim();
  if (!tok) {
    throw new Error("Укажите WEB_API_TOKEN");
  }
  const res = await fetch(`${API_URL}/api/settings`, {
    method: "GET",
    headers: { Authorization: `Bearer ${tok}` },
    cache: "no-store",
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const data = await res.json();
      if (typeof data?.detail === "string") detail = data.detail;
    } catch {
      detail = await res.text();
    }
    if (res.status === 401) {
      throw new Error("Неверный WEB_API_TOKEN");
    }
    throw new Error(detail || `Ошибка проверки токена (${res.status})`);
  }
}

export function googleLoginUrl(): string {
  return apiPath("/api/auth/google");
}

export const authClient = createAuthClient({ baseUrl: API_URL, getToken });

export type AuthMe = {
  id: string | null;
  email: string | null;
  username?: string | null;
  has_password?: boolean;
  name: string | null;
  picture_url: string | null;
  is_admin: boolean;
  google_oauth_ready: boolean;
};

/** True only for a Google account session (not admin/bootstrap WEB_API_TOKEN). */
export function isGoogleSession(me: AuthMe | null | undefined): boolean {
  return Boolean(me && me.id && !me.is_admin);
}

export type PersonalApiToken = {
  id: string;
  label: string | null;
  token_prefix: string;
  created_at: string | null;
  last_used_at: string | null;
};

export type PersonalApiTokenCreated = PersonalApiToken & { token: string };

/** Thrown when a protected call runs without a session (gate race / logout). */
export class AuthRequiredError extends Error {
  constructor(message = "Нет токена для входа") {
    super(message);
    this.name = "AuthRequiredError";
  }
}

export function isAuthError(err: unknown): boolean {
  if (err instanceof AuthRequiredError) return true;
  const msg = err instanceof Error ? err.message : String(err);
  return /Нет токена для входа|Сессия недействительна|Пользователь не найден|Missing Bearer|Invalid token|User not found/i.test(
    msg
  );
}

function isPublicApiPath(path: string): boolean {
  const p = path.split("?")[0] || path;
  return (
    p === "/health" ||
    p === "/api/auth/status" ||
    p.startsWith("/api/auth/google")
  );
}

async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const safePath = assertSafeApiPath(path);
  const headers = new Headers(init.headers || {});
  const token = getToken();
  if (!token && !isPublicApiPath(safePath)) {
    throw new AuthRequiredError();
  }
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (!(init.body instanceof FormData) && !headers.has("Content-Type") && init.body) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(`${API_URL}${safePath}`, { ...init, headers, cache: "no-store" });
  if (!res.ok) {
    if (res.status === 401) {
      clearToken("unauthorized");
    }
    let detail = res.statusText;
    const body = await res.text().catch(() => "");
    if (body) {
      try {
        const data = JSON.parse(body);
        if (typeof data?.detail === "string") detail = data.detail;
        else if (typeof data?.error_description === "string") detail = data.error_description;
        else if (Array.isArray(data?.detail))
          detail = data.detail.map((d: { msg?: string }) => d.msg || JSON.stringify(d)).join("; ");
        else detail = JSON.stringify(data);
      } catch {
        const trimmed = body.trim();
        const looksHtml = /^<!doctype\s+html|^<html[\s>]|<\/html>\s*$/i.test(trimmed);
        detail = looksHtml
          ? `Сервер временно недоступен (HTTP ${res.status}). Повторите попытку.`
          : trimmed.slice(0, 300);
      }
    }
    if (detail === "Missing Bearer token") throw new AuthRequiredError();
    if (detail === "Invalid token") throw new AuthRequiredError("Сессия недействительна — войди снова");
    if (detail === "User not found") throw new AuthRequiredError("Пользователь не найден");
    throw new Error(detail || res.statusText);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const client = {
  listMaterials: (params: Record<string, string | number | undefined> = {}) => {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== "") q.set(k, String(v));
    });
    const qs = q.toString();
    return api<{ items: MaterialListItem[]; total: number }>(`/api/materials${qs ? `?${qs}` : ""}`);
  },
  materialsBusy: () =>
    api<{ queued: number; processing: number; total: number }>("/api/materials/busy"),
  getMaterial: (id: string) => api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}`),
  getMaterialCard: (id: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}?view=card`),
  getMaterialRawText: (id: string) =>
    api<{ id: string; raw_text: string | null; duration_seconds: number | null }>(
      `/api/materials/${encodeURIComponent(id)}/raw-text`
    ),
  deleteMaterial: (id: string) =>
    api<{ deleted: string[]; missing: string[]; count: number }>(
      `/api/materials/${encodeURIComponent(id)}`,
      {
        method: "DELETE",
      }
    ),
  deleteMaterials: (ids: string[]) =>
    api<{ deleted: string[]; missing: string[]; count: number }>("/api/materials/delete", {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  search: (query: string) =>
    api<{ answer: string; sources: MaterialListItem[] }>("/api/search", {
      method: "POST",
      body: JSON.stringify({ query }),
    }),
  sendSearchFeedback: (payload: {
    query: string;
    answer?: string | null;
    source_ids?: string[];
    helpful: boolean;
    comment?: string;
  }) =>
    api<SearchFeedbackOut>("/api/search/feedback", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  composer: (text: string, mode: ComposerMode = "auto") =>
    api<ComposerResult>("/api/composer", {
      method: "POST",
      body: JSON.stringify({ text, mode }),
    }),
  graph: (opts?: { light?: boolean }) =>
    api<GraphPayload>(opts?.light ? "/api/graph?light=true" : "/api/graph"),
  createNote: (text: string) =>
    api<{ id: string; status: string; message: string; already_exists?: boolean; items?: ComposerBatchItem[] }>("/api/materials/note", {
      method: "POST",
      body: JSON.stringify({ text }),
    }),
  createUrl: (url: string) =>
    api<{ id: string; status: string; message: string; already_exists?: boolean; items?: ComposerBatchItem[] }>("/api/materials/url", {
      method: "POST",
      body: JSON.stringify({ url }),
    }),
  upload: async (file: File, kind?: string, sourceUrl?: string) => {
    const fd = new FormData();
    fd.append("file", file);
    if (kind) fd.append("kind", kind);
    if (sourceUrl?.trim()) fd.append("source_url", sourceUrl.trim());
    return api<{ id: string; status: string; message: string }>("/api/materials/upload", {
      method: "POST",
      body: fd,
    });
  },
  updateScore: (id: string, score: number, reason?: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/score`, {
      method: "PATCH",
      body: JSON.stringify({ score, reason: reason || undefined }),
    }),
  retry: (id: string) =>
    api<{ id: string }>(`/api/materials/${encodeURIComponent(id)}/retry`, { method: "POST" }),
  processFull: (id: string) =>
    api<{ id: string }>(`/api/materials/${encodeURIComponent(id)}/process-full`, { method: "POST" }),
  categories: () => api<{ id: number; name: string }[]>("/api/categories"),
  createCategory: (name: string) =>
    api<{ id: number; name: string }>("/api/categories", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),
  listTags: (status?: TagStatusValue) => {
    const q = status ? `?status=${encodeURIComponent(status)}` : "";
    return api<TagItem[]>(`/api/tags${q}`);
  },
  approveTag: (id: number) =>
    api<TagItem>(`/api/tags/${id}/approve`, { method: "POST" }),
  rejectTag: (id: number) =>
    api<TagItem>(`/api/tags/${id}/reject`, { method: "POST" }),
  getSettings: () => api<AppSettings>("/api/settings"),
  getCookiesStatus: () => api<CookiesStatus>("/api/settings/cookies"),
  uploadCookies: (content: string) =>
    api<CookiesStatus>("/api/settings/cookies", {
      method: "POST",
      body: JSON.stringify({ content }),
    }),
  deleteCookies: () =>
    api<CookiesStatus>("/api/settings/cookies", { method: "DELETE" }),
  health: () =>
    api<{
      status: string;
      mode: string;
      ai_ready: boolean;
      mcp_http?: boolean;
      mcp_path?: string | null;
    }>("/health"),
  patchSettings: (body: Partial<AppSettings>) =>
    api<AppSettings>("/api/settings", { method: "PATCH", body: JSON.stringify(body) }),
  listKeys: (provider?: string) => {
    const q = provider ? `?provider=${encodeURIComponent(provider)}` : "";
    return api<ApiKeyItem[]>(`/api/settings/keys${q}`);
  },
  addKeys: (provider: string, keys: string, label?: string) =>
    api<{ added: number; message: string }>("/api/settings/keys", {
      method: "POST",
      body: JSON.stringify({ provider, keys, label: label || null }),
    }),
  patchKey: (id: number, body: { enabled?: boolean; label?: string }) =>
    api<ApiKeyItem>(`/api/settings/keys/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteKey: (id: number) => api<{ ok: boolean }>(`/api/settings/keys/${id}`, { method: "DELETE" }),
  checkKeys: (provider: string) =>
    api<{ provider: string; ok: number; failed: number; details: unknown[] }>(
      `/api/settings/keys/check?provider=${encodeURIComponent(provider)}`,
      { method: "POST" }
    ),
  digest: (id: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/digest`, { method: "POST" }),
  explain: (id: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/explain`, { method: "POST" }),
  evaluate: (id: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/evaluate`, { method: "POST" }),
  opinion: (id: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/opinion`, { method: "POST" }),
  factCheck: (id: string, force = false) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/fact-check${force ? "?force=true" : ""}`, {
      method: "POST",
    }),
  moments: (id: string) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}/moments`, { method: "POST" }),
  momentUrl: (id: string, filename: string) =>
    `${API_URL}/api/materials/${encodeURIComponent(id)}/moments/${encodeURIComponent(filename)}`,
  listClients: (q?: string) =>
    api<ClientCard[]>(`/api/clients${q ? `?q=${encodeURIComponent(q)}` : ""}`),
  createClient: (body: {
    display_name: string;
    aliases?: string[];
    context_line?: string;
  }) =>
    api<ClientCard>("/api/clients", { method: "POST", body: JSON.stringify(body) }),
  getClient: (id: string) => api<ClientDetail>(`/api/clients/${encodeURIComponent(id)}`),
  updateClient: (id: string, body: Record<string, unknown>) =>
    api<ClientCard>(`/api/clients/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  appendClientMessage: (id: string, body: string, refresh_summary = false) =>
    api<ClientDetail>(`/api/clients/${encodeURIComponent(id)}/messages`, {
      method: "POST",
      body: JSON.stringify({ body, refresh_summary, source: "web" }),
    }),
  pastePreview: (id: string, text: string) =>
    api<{ count: number; speakers: string[]; messages: unknown[] }>(
      `/api/clients/${encodeURIComponent(id)}/paste/preview`,
      {
        method: "POST",
        body: JSON.stringify({ text }),
      }
    ),
  pasteCommit: (id: string, text: string, speaker_roles: Record<string, string> = {}) =>
    api<ClientDetail & { added: number; skipped_duplicates: number }>(
      `/api/clients/${encodeURIComponent(id)}/paste`,
      {
        method: "POST",
        body: JSON.stringify({ text, speaker_roles, source: "web" }),
      }
    ),
  refreshClientSummary: (id: string) =>
    api<ClientCard>(`/api/clients/${encodeURIComponent(id)}/summary/refresh`, { method: "POST" }),
  patchMaterial: (id: string, body: Record<string, unknown>) =>
    api<MaterialDetail>(`/api/materials/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  getClientContext: (q: string) =>
    api<ClientContextPack>(`/api/clients/resolve/context?q=${encodeURIComponent(q)}`),
  searchFeedback: (query: string, useful: boolean) =>
    api<{ ok: boolean }>("/api/search/feedback", {
      method: "POST",
      body: JSON.stringify({ query, useful }),
    }),
  authMe: () => api<AuthMe>("/api/auth/me"),
  authStatus: () =>
    api<{ google_oauth_ready: boolean; web_origin: string }>("/api/auth/status"),
  authLogout: () => api<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
  listAuthTokens: () => api<PersonalApiToken[]>("/api/auth/tokens"),
  createAuthToken: (label?: string) =>
    api<PersonalApiTokenCreated>("/api/auth/tokens", {
      method: "POST",
      body: JSON.stringify({ label: label || null }),
    }),
  /** Fresh MCP key valid where claude.ai connects (minted on the server when this device is signed in there). */
  mintMcpKey: () =>
    api<{ token: string; mcp_url: string | null; minted_on: "server" | "local" }>("/api/auth/mcp-key", {
      method: "POST",
    }),
  revokeAuthToken: (id: string) =>
    api<{ ok: boolean }>(`/api/auth/tokens/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** OAuth consent page: which app is asking and where it returns to. */
  oauthCheck: (params: OAuthAuthorizeParams) =>
    api<{
      client_name: string;
      redirect_host: string;
      error: { error: string; error_description: string } | null;
    }>("/api/oauth/authorize/check", { method: "POST", body: JSON.stringify(params) }),
  /** Signed-in user allows or denies an MCP client; returns where to send the browser. */
  oauthAuthorize: (params: OAuthAuthorizeParams & { approve: boolean }) =>
    api<{ redirect_to: string }>("/api/oauth/authorize", { method: "POST", body: JSON.stringify(params) }),
  syncStatus: () =>
    api<{ configured: boolean; signed_in: boolean; remote_url: string | null; account: string | null }>(
      "/api/sync/status"
    ),
  claudeSyncStatus: () => api<ClaudeSyncStatus>("/api/claude-sync"),
  setClaudeSync: (enabled: boolean) =>
    api<ClaudeSyncStatus>("/api/claude-sync", { method: "PATCH", body: JSON.stringify({ enabled }) }),
  runClaudeSync: () => api<ClaudeSyncStatus>("/api/claude-sync/run", { method: "POST" }),
  listAgentDocs: (kind?: "skill" | "rule") =>
    api<{ items: AgentDocSummary[]; source: "server" | "local" }>(
      `/api/agent-docs${kind ? `?kind=${kind}` : ""}`
    ),
};

export type OAuthAuthorizeParams = {
  client_id: string;
  redirect_uri: string;
  response_type?: string;
  code_challenge?: string;
  code_challenge_method?: string;
  state?: string;
  resource?: string;
  scope?: string;
};

export type ClaudeSyncStatus = {
  enabled: boolean;
  available: boolean;
  unavailable_reason: "server" | "not_signed_in" | null;
  claude_dir: string;
  interval_sec: number;
  running: boolean;
  last_run: string | null;
  last_ok: string | null;
  last_error: string | null;
  last_report: {
    pulled: number;
    pushed: number;
    conflicts: number;
    trashed: number;
    excluded?: number;
    changed: string[];
    errors: string[];
  } | null;
};

export type AgentDocSummary = {
  kind: "skill" | "rule";
  name: string;
  description: string | null;
  version: number;
  content_hash: string;
  updated_at: string | null;
  source: string | null;
};

export type ClientCard = {
  id: string;
  display_name: string;
  aliases: string[];
  contacts: Record<string, unknown>;
  context_line: string | null;
  canon_facts?: string | null;
  summary: string | null;
  summary_version: number;
  summary_updated_at: string | null;
  summary_stale?: boolean;
  messages_since_summary?: number;
  message_count: number;
};

export type ClientDetail = ClientCard & {
  messages: {
    id: string;
    body: string;
    source: string;
    speaker?: string;
    speaker_name?: string | null;
    kind?: string;
    event_at?: string | null;
    created_at: string | null;
  }[];
};

export type ClientContextPack = {
  client: Record<string, unknown>;
  recent_messages: { id: string; body: string; source?: string; created_at?: string }[];
  search_hits: { id: string; body: string }[];
};
