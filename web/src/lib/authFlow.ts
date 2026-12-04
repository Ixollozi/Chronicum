/**
 * Login / registration contract helpers (no framework or alias imports so they
 * can be exercised by `node --test`).
 *
 * Backend contract:
 *   POST /api/auth/register        {username, password} -> {token, recovery_codes?: string[]}
 *   POST /api/auth/login           {username, password} -> {token}
 *   POST /api/auth/password/change {current_password, new_password} (Bearer) -> 2xx
 *   POST /api/auth/password/set    {username, new_password} (Bearer session JWT only)
 *                                  -> {token, recovery_codes[10]}; the old JWT stops working
 *   POST /api/auth/recovery/reset  {username, recovery_code, new_password} -> 2xx
 *   GET  /api/auth/status          -> {google_oauth_ready, password_enabled, registration_open}
 * Errors: {detail: "<ru text>", code: username_taken | weak_password | invalid_credentials |
 * too_many_attempts | registration_closed}; quota overruns are 429 with ready Russian text.
 */

export const USERNAME_MIN = 3;
export const USERNAME_MAX = 32;
export const EMAIL_MAX = 320;
export const PASSWORD_MIN = 10;
export const PASSWORD_MAX = 128;
export const DEV_LOGGED_OUT_KEY = "chr_dev_logged_out";

export type AuthContext = "login" | "register" | "change" | "reset" | "set";

export type AuthStatus = {
  googleReady: boolean;
  passwordEnabled: boolean;
  registrationOpen: boolean;
  devAutoLogin: boolean;
};

export type AuthSuccess = {
  token: string;
  recoveryCodes: string[];
};

export class AuthFlowError extends Error {
  code: string;
  status: number;
  retryAfterSec: number | null;

  constructor(code: string, message: string, status = 0, retryAfterSec: number | null = null) {
    super(message);
    this.name = "AuthFlowError";
    this.code = code;
    this.status = status;
    this.retryAfterSec = retryAfterSec;
  }
}

const GENERIC_LOGIN_ERROR = "Неверный логин/почта или пароль.";
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;

export function normalizeUsername(raw: string): string {
  return raw.trim().toLowerCase();
}

export function normalizeIdentifier(raw: string): string {
  return raw.trim().toLowerCase();
}

export function isValidEmail(raw: string): boolean {
  const value = raw.trim();
  return value.length > 0 && value.length <= EMAIL_MAX && EMAIL_RE.test(value);
}

export function validateUsername(raw: string): string | null {
  const value = raw.trim();
  if (!value) return "Введите логин.";
  if (value.length < USERNAME_MIN) return `Логин должен быть не короче ${USERNAME_MIN} символов.`;
  if (value.length > USERNAME_MAX) return `Логин должен быть не длиннее ${USERNAME_MAX} символов.`;
  if (!/^[A-Za-z0-9._-]+$/.test(value)) {
    return "Логин: только латинские буквы, цифры, точка, дефис и подчёркивание.";
  }
  return null;
}

export function validateIdentifier(raw: string): string | null {
  const value = raw.trim();
  if (!value) return "Введите логин или почту.";
  if (value.includes("@")) {
    if (!isValidEmail(value)) return "Введите корректный адрес электронной почты.";
    return null;
  }
  if (value.length < USERNAME_MIN || value.length > USERNAME_MAX || !/^[A-Za-z0-9._-]+$/.test(value)) {
    return "Введите корректный логин (латиница, цифры, . _ -) или почту.";
  }
  return null;
}

export type PasswordRequirement = { id: string; label: string; met: boolean };

function passwordContainsIdentity(password: string, username = "", email = ""): boolean {
  const lowered = password.toLowerCase();
  const login = username.trim().toLowerCase();
  if (login.length >= USERNAME_MIN && lowered.includes(login)) return true;
  const em = email.trim().toLowerCase();
  if (em) {
    if (em.length >= USERNAME_MIN && lowered.includes(em)) return true;
    const localPart = em.includes("@") ? em.split("@", 1)[0].trim() : em;
    if (localPart.length >= USERNAME_MIN && lowered.includes(localPart)) return true;
  }
  return false;
}

export function passwordRequirements(
  password: string,
  username = "",
  email = ""
): PasswordRequirement[] {
  const hasUser = username.trim().length >= USERNAME_MIN;
  const hasEmail = email.trim().length >= USERNAME_MIN;
  const idLabel =
    hasUser && hasEmail
      ? "Не содержит логин и почту"
      : hasEmail
        ? "Не содержит почту"
        : "Не содержит логин";
  return [
    { id: "length", label: `Не короче ${PASSWORD_MIN} символов`, met: password.length >= PASSWORD_MIN },
    { id: "letter", label: "Есть буква", met: /\p{L}/u.test(password) },
    { id: "digit", label: "Есть цифра", met: /\d/.test(password) },
    {
      id: "login",
      label: idLabel,
      met: password.length > 0 && !passwordContainsIdentity(password, username, email),
    },
  ];
}

export function passwordMeetsRequirements(password: string, username = "", email = ""): boolean {
  return (
    password.length <= PASSWORD_MAX &&
    passwordRequirements(password, username, email).every((r) => r.met)
  );
}

const COMMON_BASES = new Set([
  "password",
  "passw0rd",
  "qwerty",
  "qwertyuiop",
  "qwerty123",
  "admin",
  "administrator",
  "letmein",
  "welcome",
  "chronicum",
  "iloveyou",
  "abc123",
  "monkey",
  "dragon",
  "parol",
  "пароль",
  "йцукен",
]);

export type PasswordStrength = {
  score: 0 | 1 | 2 | 3 | 4;
  label: string;
};

const STRENGTH_LABELS = ["", "Слабый", "Средний", "Хороший", "Надёжный"] as const;

export function passwordStrength(password: string, username = "", email = ""): PasswordStrength {
  if (!password) return { score: 0, label: "" };

  const classes = [/\p{Ll}/u, /\p{Lu}/u, /\d/, /[^\p{L}\d]/u].filter((re) => re.test(password)).length;
  let points = 0;
  if (password.length >= PASSWORD_MIN) points += 1;
  if (password.length >= 12) points += 1;
  if (classes >= 3) points += 1;
  if (password.length >= 16 || (password.length >= 12 && classes === 4)) points += 1;

  let score = Math.max(1, Math.min(4, points));

  const base = password.toLowerCase().replace(/[\d\W_]+/gu, "");
  const allSame = new Set(Array.from(password)).size <= 2;
  const containsIdentity = passwordContainsIdentity(password, username, email);

  if (allSame || containsIdentity || !passwordMeetsRequirements(password, username, email)) {
    score = Math.min(score, 1);
  } else if (COMMON_BASES.has(base)) {
    score = Math.min(score, 2);
  }

  const clamped = score as 1 | 2 | 3 | 4;
  return { score: clamped, label: STRENGTH_LABELS[clamped] };
}

const ERROR_MESSAGES: Record<string, string> = {
  username_taken: "Этот логин уже занят. Выберите другой.",
  weak_password: "Пароль слишком слабый. Используйте больше символов, буквы и цифры.",
  invalid_credentials: GENERIC_LOGIN_ERROR,
  too_many_attempts: "Слишком много попыток. Подождите немного и попробуйте снова.",
  registration_closed: "Регистрация сейчас закрыта.",
  invalid_username: "Логин недопустим: 3–32 символа, латинские буквы, цифры, точка, дефис, подчёркивание.",
  password_already_set: "Пароль уже задан. Используйте смену пароля.",
  password_not_set: "Пароль ещё не задан. Сначала задайте пароль в настройках.",
};

const SERVER_TEXT_CODES = new Set([
  "username_taken",
  "weak_password",
  "registration_closed",
  "invalid_username",
  "password_already_set",
  "password_not_set",
]);

const GENERIC_RESET_ERROR = "Неверный логин/почта или код восстановления.";

const NETWORK_MESSAGE = "Не удалось связаться с сервером. Проверьте соединение и попробуйте снова.";

function formatWait(sec: number): string {
  if (sec < 60) return `${sec} с`;
  const m = Math.ceil(sec / 60);
  return `${m} мин`;
}

/**
 * User-facing text per error code. Login never distinguishes "no such user" from
 * "wrong password" (and ignores server text), so a login cannot be probed.
 */
export function authErrorMessage(err: AuthFlowError, context: AuthContext): string {
  const code = err.code;

  if (code === "network") return NETWORK_MESSAGE;

  // Rate limits and quotas: the backend already sends a ready Russian text — show it as is.
  if (err.status === 429 || code === "too_many_attempts") {
    if (err.message && err.message !== code) return err.message;
    return err.retryAfterSec
      ? `Слишком много попыток. Повторите через ${formatWait(err.retryAfterSec)}.`
      : ERROR_MESSAGES.too_many_attempts;
  }

  if (context === "set" && !SERVER_TEXT_CODES.has(code)) {
    if (err.status === 401) return "Сессия истекла. Войдите снова и повторите.";
    if (err.status === 403) {
      return "Для этой сессии нельзя задать пароль. Войдите через Google или по логину и паролю.";
    }
  }

  const looksLikeBadCredentials =
    code === "invalid_credentials" ||
    code === "user_not_found" ||
    err.status === 401 ||
    err.status === 403 ||
    err.status === 404;

  if (context === "login") {
    if (looksLikeBadCredentials || code === "username_taken") return GENERIC_LOGIN_ERROR;
    return err.message || "Не удалось войти. Попробуйте ещё раз.";
  }
  if (context === "reset" && looksLikeBadCredentials) return GENERIC_RESET_ERROR;
  if (context === "change" && code === "invalid_credentials") {
    return "Текущий пароль указан неверно.";
  }
  if (SERVER_TEXT_CODES.has(code)) {
    return err.message && err.message !== code ? err.message : ERROR_MESSAGES[code];
  }
  if (ERROR_MESSAGES[code] && (!err.message || err.message === code)) return ERROR_MESSAGES[code];
  return err.message || "Что-то пошло не так. Попробуйте ещё раз.";
}

function asRecord(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function str(v: unknown): string {
  return typeof v === "string" ? v.trim() : "";
}

function parseRetryAfter(headerValue: string | null | undefined, body: Record<string, unknown> | null): number | null {
  const candidates: unknown[] = [headerValue, body?.retry_after, asRecord(body?.detail)?.retry_after];
  for (const c of candidates) {
    const n = typeof c === "number" ? c : typeof c === "string" ? Number(c) : NaN;
    if (Number.isFinite(n) && n > 0) return Math.min(Math.ceil(n), 3600);
  }
  return null;
}

/** Normalise the several error shapes FastAPI/handlers may emit into AuthFlowError. */
export function parseAuthError(
  status: number,
  bodyText: string,
  retryAfterHeader?: string | null
): AuthFlowError {
  let body: Record<string, unknown> | null = null;
  try {
    body = asRecord(JSON.parse(bodyText));
  } catch {
    body = null;
  }

  const detail = body?.detail;
  const detailObj = asRecord(detail) ?? asRecord(body?.error);
  let code = str(detailObj?.code) || str(body?.code);
  let message = str(detailObj?.message) || str(body?.message) || str(detailObj?.detail);

  if (typeof detail === "string") {
    const d = detail.trim();
    if (ERROR_MESSAGES[d]) {
      code = code || d;
    } else if (d) {
      message = message || d;
    }
  } else if (Array.isArray(detail) && !message) {
    message = detail
      .map((x) => str(asRecord(x)?.msg))
      .filter(Boolean)
      .join("; ");
  }

  if (!code && status === 429) code = "too_many_attempts";
  if (!code && status === 401) code = "invalid_credentials";
  if (!code) code = "unknown";
  if (!message) message = ERROR_MESSAGES[code] || "";

  return new AuthFlowError(code, message, status, parseRetryAfter(retryAfterHeader, body));
}

export function parseAuthSuccess(raw: unknown): AuthSuccess {
  const obj = asRecord(raw);
  const token = str(obj?.token) || str(obj?.access_token);
  if (!token) {
    throw new AuthFlowError("bad_response", "Сервер не вернул токен сессии. Попробуйте ещё раз.");
  }
  const rawCodes = obj?.recovery_codes ?? obj?.recoveryCodes;
  const recoveryCodes = Array.isArray(rawCodes)
    ? rawCodes.map((c) => str(c)).filter(Boolean)
    : [];
  return { token, recoveryCodes };
}

/** Missing flags (older backend) are treated as enabled; only explicit `false` hides a feature. */
export function parseAuthStatus(raw: unknown): AuthStatus {
  const obj = asRecord(raw);
  return {
    googleReady: Boolean(obj?.google_oauth_ready),
    passwordEnabled: obj?.password_enabled !== false,
    registrationOpen: obj?.registration_open !== false,
    devAutoLogin: Boolean(obj?.dev_auto_login),
  };
}

export function formatRecoveryCodesText(codes: string[], username = ""): string {
  const lines = ["Chronicum — коды восстановления"];
  const label = username.trim();
  if (label) lines.push(`${label.includes("@") ? "Аккаунт" : "Логин"}: ${label}`);
  lines.push("Каждый код одноразовый. Храните файл в надёжном месте и никому его не показывайте.", "");
  codes.forEach((c, i) => lines.push(`${i + 1}. ${c}`));
  return `${lines.join("\n")}\n`;
}

function optionalSession(body: unknown): AuthSuccess | null {
  const obj = asRecord(body);
  return obj && (str(obj.token) || str(obj.access_token)) ? parseAuthSuccess(obj) : null;
}

export type AuthClientOptions = {
  baseUrl: string;
  fetchImpl?: typeof fetch;
  getToken?: () => string;
};

export function createAuthClient(opts: AuthClientOptions) {
  const base = opts.baseUrl.replace(/\/$/, "");
  const doFetch = (input: string, init: RequestInit) => (opts.fetchImpl ?? fetch)(input, init);

  async function send(path: string, init: RequestInit): Promise<Response> {
    let res: Response;
    try {
      res = await doFetch(`${base}${path}`, { cache: "no-store", ...init });
    } catch {
      throw new AuthFlowError("network", NETWORK_MESSAGE);
    }
    return res;
  }

  async function failure(res: Response): Promise<AuthFlowError> {
    const text = await res.text().catch(() => "");
    return parseAuthError(res.status, text, res.headers?.get?.("Retry-After"));
  }

  async function credentials(path: string, username: string, password: string): Promise<AuthSuccess> {
    const res = await send(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: normalizeUsername(username), password }),
    });
    if (!res.ok) throw await failure(res);
    return parseAuthSuccess(await res.json().catch(() => null));
  }

  return {
    async status(): Promise<AuthStatus> {
      const res = await send("/api/auth/status", { method: "GET" });
      if (!res.ok) throw new AuthFlowError("status_unavailable", "Статус авторизации недоступен.", res.status);
      return parseAuthStatus(await res.json().catch(() => null));
    },
    async devLogin(): Promise<AuthSuccess> {
      const res = await send("/api/auth/dev-login", { method: "POST" });
      if (!res.ok) throw await failure(res);
      return parseAuthSuccess(await res.json().catch(() => null));
    },
    register: (username: string, password: string) => credentials("/api/auth/register", username, password),
    login: (username: string, password: string) => credentials("/api/auth/login", username, password),
    /** Returns a fresh session token if the backend rotates it, otherwise null. */
    async changePassword(oldPassword: string, newPassword: string): Promise<AuthSuccess | null> {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      const token = opts.getToken?.();
      if (token) headers.Authorization = `Bearer ${token}`;
      const res = await send("/api/auth/password/change", {
        method: "POST",
        headers,
        body: JSON.stringify({ current_password: oldPassword, new_password: newPassword }),
      });
      if (!res.ok) throw await failure(res);
      return optionalSession(await res.json().catch(() => null));
    },
    /**
     * First password for an account that has none (e.g. Google sign-in). Returns the new
     * session token plus one-time recovery codes; the previous JWT is invalidated by the backend.
     * `username` may be omitted/null when the account already has a verified email.
     */
    async setPassword(username: string | null | undefined, newPassword: string): Promise<AuthSuccess> {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      const token = opts.getToken?.();
      if (token) headers.Authorization = `Bearer ${token}`;
      const norm = typeof username === "string" ? normalizeUsername(username) : "";
      const payload: Record<string, string> = { new_password: newPassword };
      if (norm) payload.username = norm;
      const res = await send("/api/auth/password/set", {
        method: "POST",
        headers,
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw await failure(res);
      return parseAuthSuccess(await res.json().catch(() => null));
    },
    /** "Forgot password": username + one-time recovery code + new password. */
    async resetPassword(
      username: string,
      recoveryCode: string,
      newPassword: string
    ): Promise<AuthSuccess | null> {
      const res = await send("/api/auth/recovery/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: normalizeUsername(username),
          recovery_code: recoveryCode.trim(),
          new_password: newPassword,
        }),
      });
      if (!res.ok) throw await failure(res);
      return optionalSession(await res.json().catch(() => null));
    },
  };
}
