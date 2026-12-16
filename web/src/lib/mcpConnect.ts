export const IDE_RULE = `Chronicum — единая база знаний, скиллы и правила пользователя (MCP «chronicum»).
В начале задачи один раз вызови get_rules и следуй этим правилам.
Перед работой, которую покрывает скилл, найди его: list_skills → get_skill.
Создал или изменил скилл или правило — сохрани полный текст через save_skill (base_hash из get_skill).
Вопросы по сохранённым знаниям: search, карточки — get_material (summary → card → full).
Заметки и ссылки — add_note / add_url.`

const LOCAL_DEV_ORIGIN = "http://127.0.0.1:8010"

function isLoopbackHost(hostname: string): boolean {
  const h = hostname.toLowerCase()
  return h === "localhost" || h === "127.0.0.1" || h === "[::1]" || h === "::1"
}

function parseHttpUrl(raw: string | null | undefined): URL | null {
  const value = (raw || "").trim()
  if (!value) return null
  try {
    const url = new URL(value)
    return url.protocol === "http:" || url.protocol === "https:" ? url : null
  } catch {
    return null
  }
}

/**
 * Public API/MCP origin. A configured production domain is kept as-is; only a
 * literal `localhost` host is rewritten to 127.0.0.1 (local dev). Without a
 * configured URL, a non-loopback browser origin is used (reverse proxy serves
 * /mcp/ on the same domain), otherwise the local dev API.
 */
export function resolveMcpOrigin(raw: string | null | undefined, browserOrigin?: string | null): string {
  const configured = parseHttpUrl(raw)
  if (configured) {
    if (configured.hostname.toLowerCase() === "localhost") configured.hostname = "127.0.0.1"
    const path = configured.pathname.replace(/\/+$/, "")
    return `${configured.origin}${path}`
  }
  const browser = parseHttpUrl(browserOrigin)
  if (browser && !isLoopbackHost(browser.hostname)) return browser.origin
  return LOCAL_DEV_ORIGIN
}

export function apiOrigin(): string {
  const browserOrigin = typeof window !== "undefined" ? window.location.origin : null
  return resolveMcpOrigin(process.env.NEXT_PUBLIC_API_URL, browserOrigin)
}

export function mcpHttpUrl(origin = apiOrigin()): string {
  const base = origin.replace(/\/+$/, "").replace(/\/mcp$/, "")
  return `${base}/mcp/`
}

/** The one link for every app: https://<host>/mcp (OAuth sign-in happens in the app). */
export function mcpConnectUrl(origin = apiOrigin()): string {
  return mcpHttpUrl(origin).replace(/\/+$/, "")
}

/** Gemini CLI: add once, then run /mcp auth chronicum inside Gemini. */
export function geminiCliCommand(origin = apiOrigin()): string {
  return `gemini mcp add --scope user --transport http chronicum ${mcpConnectUrl(origin)}`
}

export function mcpHttpConfig(token: string, origin = apiOrigin()) {
  const headers: Record<string, string> = {}
  if (token) headers.Authorization = `Bearer ${token}`
  return { url: mcpHttpUrl(origin), headers }
}

function b64json(obj: unknown): string {
  const json = JSON.stringify(obj)
  return btoa(unescape(encodeURIComponent(json)))
}

export function cursorMcpInstallLink(token: string, origin = apiOrigin()): string {
  return `cursor://anysphere.cursor-deeplink/mcp/install?name=chronicum&config=${encodeURIComponent(b64json(mcpHttpConfig(token, origin)))}`
}

export function vscodeMcpInstallLink(token: string, origin = apiOrigin(), scheme = "vscode"): string {
  const cfg = {
    name: "chronicum",
    type: "http",
    url: mcpHttpUrl(origin),
    headers: mcpHttpConfig(token, origin).headers,
  }
  return `${scheme}:mcp/install?${encodeURIComponent(JSON.stringify(cfg))}`
}

export function claudeCodeCommand(token: string, origin = apiOrigin()): string {
  const url = token ? mcpHttpUrl(origin) : mcpConnectUrl(origin)
  const header = token ? ` --header "Authorization: Bearer ${token}"` : ""
  return `claude mcp add --transport http chronicum ${url}${header}`
}

export function vscodeMcpJsonSnippet(token: string, origin = apiOrigin()): string {
  return JSON.stringify(
    {
      servers: {
        chronicum: {
          type: "http",
          url: mcpHttpUrl(origin),
          headers: mcpHttpConfig(token, origin).headers,
        },
      },
    },
    null,
    2,
  )
}
