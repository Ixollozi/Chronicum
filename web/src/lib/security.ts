const CONTROL_CHARS_RE = /[\u0000-\u001f\u007f]/;
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export type SecurityHeader = {
  key: string;
  value: string;
};

/**
 * Validate external link URLs before binding to <a href>.
 * Blocks javascript:, data:, vbscript:, file:, blob:, protocol-relative //, and control characters.
 */
export function sanitizeExternalUrl(
  raw: string | null | undefined,
  opts: { allowMailto?: boolean } = {}
): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || CONTROL_CHARS_RE.test(trimmed)) return null;
  if (trimmed.startsWith("//")) return null;

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  const proto = parsed.protocol.toLowerCase();
  if (proto === "http:" || proto === "https:") {
    return parsed.href;
  }
  if (opts.allowMailto && proto === "mailto:") {
    return parsed.href;
  }
  return null;
}

/**
 * Validate image URLs (avatars, markdown images): allows https:/http: or same-origin /path.
 * Explicitly blocks javascript:, data:, vbscript:, and protocol-relative // URLs.
 */
export function sanitizeImageUrl(raw: string | null | undefined): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || CONTROL_CHARS_RE.test(trimmed)) return null;
  if (trimmed.startsWith("/") && !trimmed.startsWith("//") && !trimmed.startsWith("/\\")) {
    return trimmed;
  }
  return sanitizeExternalUrl(trimmed);
}

/**
 * Prevent open redirects: accepts only safe same-origin paths beginning with a single "/".
 */
export function sanitizeInternalRedirect(
  raw: string | null | undefined,
  fallback = "/archive"
): string {
  if (typeof raw !== "string") return fallback;
  const trimmed = raw.trim();
  if (!trimmed || CONTROL_CHARS_RE.test(trimmed)) return fallback;
  if (!trimmed.startsWith("/") || trimmed.startsWith("//") || trimmed.startsWith("/\\")) {
    return fallback;
  }
  if (trimmed.includes("\\")) return fallback;

  try {
    const resolved = new URL(trimmed, "https://chronicum.local");
    if (resolved.origin !== "https://chronicum.local") return fallback;
    return `${resolved.pathname}${resolved.search}${resolved.hash}`;
  } catch {
    return fallback;
  }
}

/**
 * Validate configured NEXT_PUBLIC_API_URL to http(s) origin/path only.
 */
export function sanitizeApiBaseUrl(
  raw: string | null | undefined,
  fallback = "http://127.0.0.1:8010"
): string {
  const safe = sanitizeExternalUrl(raw);
  if (!safe) return fallback.replace(/\/$/, "");
  return safe.replace(/\/$/, "");
}

function isLocalOrLanRewriteHost(hostname: string): boolean {
  const h = hostname.toLowerCase();
  if (LOOPBACK_HOSTS.has(h) || h.endsWith(".nip.io")) return true;
  if (/^192\.168\.\d{1,3}\.\d{1,3}$/.test(h)) return true;
  if (/^10\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(h)) return true;
  if (/^172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}$/.test(h)) return true;
  return false;
}

/**
 * Resolve the server-side destination for Next.js `/api/*` and `/health` rewrites.
 * Prefers explicit API_INTERNAL_URL; otherwise maps LAN / nip.io URLs to local loopback
 * so server-to-server proxying never depends on external DNS or hairpin NAT.
 */
export function resolveInternalApiUrl(
  internalUrl: string | null | undefined,
  publicUrl?: string | null,
  fallback = "http://127.0.0.1:8010"
): string {
  const explicit = sanitizeExternalUrl(internalUrl);
  if (explicit) return explicit.replace(/\/$/, "");

  const pub = sanitizeExternalUrl(publicUrl);
  if (pub) {
    try {
      const parsed = new URL(pub);
      if (isLocalOrLanRewriteHost(parsed.hostname)) {
        const port = parsed.port || (parsed.protocol === "https:" ? "443" : "8010");
        return `http://127.0.0.1:${port}`;
      }
      return pub.replace(/\/$/, "");
    } catch {
      return fallback.replace(/\/$/, "");
    }
  }
  return fallback.replace(/\/$/, "");
}

/**
 * Resolve browser API base URL. Defaults to "" (same-origin via Next.js rewrites)
 * so status checks, password auth, and data calls never depend on cross-origin nip.io DNS.
 * Set direct=true only when explicitly bypassing the Next.js proxy.
 */
export function resolveClientApiBaseUrl(
  publicUrl: string | null | undefined,
  opts: { direct?: boolean; fallback?: string } = {}
): string {
  if (!opts.direct) return "";
  return sanitizeApiBaseUrl(publicUrl, opts.fallback || "http://127.0.0.1:8010");
}

/**
 * Guard relative API request paths against SSRF / authority override / path traversal.
 */
export function assertSafeApiPath(path: string): string {
  if (typeof path !== "string" || !path.startsWith("/")) {
    throw new Error("Invalid API path: must start with '/'");
  }
  if (path.startsWith("//") || path.startsWith("/\\") || CONTROL_CHARS_RE.test(path)) {
    throw new Error("Invalid API path: disallowed prefix or control characters");
  }
  if (path.includes("\\")) {
    throw new Error("Invalid API path: backslash is not allowed");
  }
  const pathname = path.split(/[?#]/, 1)[0] || "";
  const segments = pathname.split("/");
  if (segments.some((seg) => seg === ".." || seg === ".")) {
    throw new Error("Invalid API path: path traversal segment is not allowed");
  }
  return path;
}

function originOf(url: string): { origin: string; isHttps: boolean; isLoopback: boolean } | null {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return {
      origin: parsed.origin,
      isHttps: parsed.protocol === "https:",
      isLoopback: LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase()),
    };
  } catch {
    return null;
  }
}

/**
 * Build HTTP security headers for Next.js responses.
 * - Production omits 'unsafe-eval' from script-src.
 * - HSTS is enabled in production for non-loopback HTTPS deployments (or when forceHsts=true).
 */
export function buildSecurityHeaders(opts: {
  isProd: boolean;
  apiUrl?: string;
  siteUrl?: string;
  forceHsts?: boolean;
}): SecurityHeader[] {
  const { isProd, apiUrl = "http://127.0.0.1:8010", siteUrl = "", forceHsts = false } = opts;

  const connectSources = new Set<string>(["'self'"]);
  const apiInfo = originOf(apiUrl);
  if (apiInfo) {
    connectSources.add(apiInfo.origin);
    if (apiInfo.isLoopback) {
      const port = new URL(apiUrl).port || "8010";
      connectSources.add(`http://127.0.0.1:${port}`);
      connectSources.add(`http://localhost:${port}`);
    }
  }
  if (!isProd) {
    connectSources.add("ws:");
    connectSources.add("http://127.0.0.1:3000");
    connectSources.add("http://localhost:3000");
  }

  const scriptSrc = isProd
    ? "script-src 'self' 'unsafe-inline'"
    : "script-src 'self' 'unsafe-inline' 'unsafe-eval'";

  const siteInfo = siteUrl ? originOf(siteUrl) : null;
  const isHttpsProd =
    isProd && (forceHsts || Boolean(apiInfo?.isHttps) || Boolean(siteInfo?.isHttps));

  const cspDirectives = [
    "default-src 'self'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    scriptSrc,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https:",
    "media-src 'self' blob:",
    "font-src 'self' data:",
    `connect-src ${Array.from(connectSources).join(" ")}`,
    "worker-src 'self' blob:",
    "manifest-src 'self'",
  ];
  if (isHttpsProd) {
    cspDirectives.push("upgrade-insecure-requests");
  }

  const headers: SecurityHeader[] = [
    { key: "Content-Security-Policy", value: cspDirectives.join("; ") },
    { key: "X-Frame-Options", value: "DENY" },
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    {
      key: "Permissions-Policy",
      value: "camera=(), microphone=(), geolocation=(), payment=(), usb=(), browsing-topics=()",
    },
    { key: "X-DNS-Prefetch-Control", value: "off" },
  ];

  if (isHttpsProd) {
    headers.push({
      key: "Strict-Transport-Security",
      value: "max-age=31536000; includeSubDomains",
    });
  }

  return headers;
}

const OAUTH_ERROR_MESSAGES: Record<string, string> = {
  access_denied: "Вход через Google отменён. Нажмите «Войти через Google», чтобы попробовать снова.",
  missing_code: "Google не вернул код авторизации. Попробуйте войти ещё раз.",
  oauth_not_configured:
    "Google OAuth не настроен на сервере (проверьте GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET в .env).",
  state_mismatch:
    "Сессия входа устарела или не совпала защитная cookie (state). Повторите вход через Google с того же адреса.",
  email_not_verified:
    "Почта в Google-аккаунте не подтверждена. Подтвердите email в настройках Google и повторите вход.",
  email_conflict:
    "Эта почта уже привязана к другому аккаунту Chronicum.",
  oauth_failed:
    "Не удалось завершить вход через Google. Проверьте настройки Google OAuth (redirect URI, Test users и секрет клиента) и попробуйте снова.",
};

/**
 * Map backend OAuth callback error codes to user-friendly Russian messages.
 */
export function formatOAuthError(code: string | null | undefined): string {
  const clean = (code || "").trim();
  if (!clean) return "Не удалось выполнить вход через Google. Попробуйте ещё раз.";
  const known = OAUTH_ERROR_MESSAGES[clean.toLowerCase()];
  if (known) return known;
  return `Ошибка входа через Google (${clean.slice(0, 80)}). Попробуйте ещё раз.`;
}

