export const IDE_RULE = `Chronicum — единая база знаний пользователя.
Когда этот MCP подключён, не ищи правила и скиллы в папках проекта.
Сначала вызови search (или list_materials). Карточку читай через get_material: summary → card → full.
Новые правила и заметки клади add_note / add_url, а не в .md репозитория.
Токен MCP — Personal API Token из Chronicum (Настройки → IDE) после Google login. Google OAuth в MCP не открывается.`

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

export function claudeDesktopSnippet(token: string, origin = apiOrigin()): string {
  return JSON.stringify({ mcpServers: { chronicum: mcpHttpConfig(token, origin) } }, null, 2)
}

export function claudeCodeCommand(token: string, origin = apiOrigin()): string {
  const url = mcpHttpUrl(origin)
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

export function windsurfSnippet(token: string, origin = apiOrigin()): string {
  return claudeDesktopSnippet(token, origin)
}
