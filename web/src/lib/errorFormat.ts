export type FormattedErrorKind =
  | "rate_limit"
  | "auth"
  | "timeout"
  | "upstream"
  | "generic";

export type FormattedMaterialError = {
  kind: FormattedErrorKind;
  isRateLimit: boolean;
  /** Short headline, e.g. "Превышен лимит запросов к ИИ (Groq)" */
  title: string;
  /** Clean human-readable explanation (never raw JSON or stack traces) */
  message: string;
  /** Wait instruction if retry delay was parsed, e.g. "Подождите ~2 мин" */
  waitHint: string | null;
  /** Parsed wait duration in seconds, if present */
  waitSeconds: number | null;
  /** Clear next-step guidance */
  actionHint: string;
  /** Detected AI provider label, e.g. "Groq", "Gemini", "Groq / Gemini" */
  provider: string | null;
  /** True when a daily quota (RPD/TPD) was detected */
  isDailyLimit: boolean;
  /** Compact single-line summary for tight banners/previews */
  summary: string;
  /** Raw technical text for an optional collapsed <details>, null when redundant */
  technicalDetails: string | null;
};

const RATE_LIMIT_PATTERNS: RegExp[] = [
  /(?:^|[^0-9])429(?:$|[^0-9])/,
  /\brate[_\s-]?limit(?:_exceeded|\s+exceeded|\s+reached)?\b/i,
  /\bratelimit(?:error)?\b/i,
  /\btoo\s+many\s+requests\b/i,
  /\bresource[_\s-]?exhausted\b/i,
  /\btokens?\s+per\s+(?:minute|day)\b/i,
  /\brequests?\s+per\s+(?:minute|day)\b/i,
  /\b(?:tpm|tpd|rpm|rpd)\b/i,
  /\binsufficient[_\s-]?quota\b/i,
  /\bquota(?:\s+exceeded|\s+metric|\s+limit|failure)?\b/i,
  /\bcooldown\b/i,
  /превышен\s+лимит|лимит\s+запросов/i,
];

const DAILY_LIMIT_PATTERNS: RegExp[] = [
  /\btokens?\s+per\s+day\b/i,
  /\brequests?\s+per\s+day\b/i,
  /\b(?:tpd|rpd)\b/i,
  /\bper\s*day\b/i,
  /\bdaily\b/i,
  /GenerateRequestsPerDay/i,
  /дневн(?:ой|ая|ого)\s+(?:лимит|квот)/i,
];

const PAYLOAD_LIMIT_PATTERNS: RegExp[] = [
  /(?:^|[^0-9])413(?:$|[^0-9])/,
  /\brequest\s+too\s+large\b/i,
  /\bpayload\s+too\s+large\b/i,
  /\bentity\s+too\s+large\b/i,
];

const AUTH_PATTERNS: RegExp[] = [
  /(?:^|[^0-9])401(?:$|[^0-9])/,
  /\binvalid[_\s-]?api[_\s-]?key\b/i,
  /\bauthenticationerror\b/i,
  /\bunauthorized\b/i,
  /\bapi[_\s-]?key[_\s-]?(?:invalid|expired|not\s+valid)\b/i,
];

const TIMEOUT_PATTERNS: RegExp[] = [
  /\btimeout(?:error)?\b/i,
  /\btimed?\s*out\b/i,
  /\breadtimeout\b/i,
  /таймаут/i,
];

const UPSTREAM_PATTERNS: RegExp[] = [
  /(?:^|[^0-9])50[0234](?:$|[^0-9])/,
  /\bservice[_\s-]?unavailable\b/i,
  /\bbad\s+gateway\b/i,
  /\binternal\s+server\s+error\b/i,
  /\boverloaded\b/i,
  /\bunavailable\b/i,
];

const RAW_TECHNICAL_RE =
  /(\{[\s\S]*["'](?:error|message|code|status|type|details)["'][\s\S]*\}|Traceback\s*\(most recent call last\)|Error\s+code:\s*\d+|ClientError:|APIStatusError:|RateLimitError:|InternalServerError:|HTTPStatusError:|Exception:|File\s+"[^"]+",\s+line\s+\d+)/i;

function normalizeText(raw: string): string {
  return raw.replace(/\r\n/g, "\n").trim();
}

export function detectAiProvider(raw: string): string | null {
  const s = raw.toLowerCase();
  const found: string[] = [];

  const isGroq =
    /\bgroq\b/.test(s) ||
    /api\.groq\.com/.test(s) ||
    /\bgsk_/.test(s) ||
    /\b(?:llama-?3|mixtral|whisper-large-v3|openai\/gpt-oss)\b/.test(s);

  const isGemini =
    /\bgemini\b/.test(s) ||
    /\bgoogle(?:apis|ai)?\b/.test(s) ||
    /generativelanguage/.test(s) ||
    /ai\.google\.dev/.test(s) ||
    /google\.rpc\./.test(s) ||
    /resource_exhausted/.test(s) ||
    /quotafailure/.test(s) ||
    /generaterequestsper(?:day|minute)/i.test(raw);

  const isOpenAi =
    !isGroq &&
    (/\bopenai\b/.test(s) || /api\.openai\.com/.test(s) || /\bgpt-[45]\b/.test(s));

  const isOpenRouter = /\bopenrouter\b/.test(s);
  const isAnthropic = /\banthropic\b/.test(s) || /\bclaude\b/.test(s);

  if (isGroq) found.push("Groq");
  if (isGemini) found.push("Gemini");
  if (isOpenAi) found.push("OpenAI");
  if (isOpenRouter) found.push("OpenRouter");
  if (isAnthropic) found.push("Anthropic");

  return found.length > 0 ? found.join(" / ") : null;
}

export function isRateLimitError(raw: string | null | undefined): boolean {
  if (!raw) return false;
  return RATE_LIMIT_PATTERNS.some((re) => re.test(raw));
}

function parseCompoundDuration(fragment: string): number | null {
  const f = fragment.trim().toLowerCase();
  if (!f) return null;

  // Compound forms: 1h2m3s, 1m10.5s, 2m 30s, 1h 15m, 2m, 450ms, 45s
  const hms = f.match(
    /^(?:(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|hr|h|час(?:а|ов)?|ч)(?![a-zа-яё])\s*)?(?:(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|min|мин(?:ут[уы]?)?|m(?!s))(?![a-zа-яё])\s*)?(?:(\d+(?:\.\d+)?)\s*(ms|seconds?|secs?|sec|s|сек(?:унд[уы]?)?|с)(?![a-zа-яё]))?$/i
  );
  if (hms && (hms[1] || hms[2] || hms[3])) {
    const hours = hms[1] ? Number.parseFloat(hms[1]) : 0;
    const mins = hms[2] ? Number.parseFloat(hms[2]) : 0;
    const secVal = hms[3] ? Number.parseFloat(hms[3]) : 0;
    const secUnit = (hms[4] || "s").toLowerCase();
    const secs = secUnit === "ms" ? secVal / 1000 : secVal;
    const total = hours * 3600 + mins * 60 + secs;
    if (Number.isFinite(total) && total > 0 && total <= 86400 * 7) {
      return total;
    }
  }

  // Bare number (seconds)
  const bare = f.match(/^(\d+(?:\.\d+)?)$/);
  if (bare) {
    const total = Number.parseFloat(bare[1]);
    if (Number.isFinite(total) && total > 0 && total <= 86400 * 7) {
      return total;
    }
  }

  return null;
}

/**
 * Extract retry delay in seconds from Groq/Gemini/HTTP/Russian rate-limit text or raw JSON.
 */
export function parseRetryAfterSeconds(raw: string | null | undefined): number | null {
  if (!raw) return null;

  const hPart = "\\d+(?:\\.\\d+)?\\s*(?:hours?|hrs?|hr|h|час(?:а|ов)?|ч)(?![a-zа-яё])";
  const mPart = "\\d+(?:\\.\\d+)?\\s*(?:minutes?|mins?|min|мин(?:ут[уы]?)?|m(?!s))(?![a-zа-яё])";
  const sPart = "\\d+(?:\\.\\d+)?\\s*(?:ms|seconds?|secs?|sec|s|сек(?:унд[уы]?)?|с)(?![a-zа-яё])";
  const durationToken = `(?:${hPart}(?:\\s*${mPart})?(?:\\s*${sPart})?|${mPart}(?:\\s*${sPart})?|${sPart})`;

  const bareSec = "\\d+(?:\\.\\d+)?(?!\\s*[a-zа-яё])";

  const anchoredPatterns: RegExp[] = [
    // Groq / Gemini prose: "Please try again in 1m10s", "Please retry in 38.4s"
    new RegExp(
      `(?:try\\s+again\\s+in|please\\s+retry\\s+in|retry\\s+in|wait\\s+(?:for\\s+)?)\\s*~?\\s*(${durationToken}|${bareSec})`,
      "i"
    ),
    // Gemini JSON/Python dict: "retryDelay": "45s" / 'retryDelay': '1m20s'
    new RegExp(
      `["']?retry_?delay["']?\\s*[:=]\\s*["']?(${durationToken}|${bareSec})["']?`,
      "i"
    ),
    // Protobuf style: retry_delay { seconds: 42 }
    /retry_?delay\s*\{[^}]*?\bseconds\s*:\s*(\d+(?:\.\d+)?)/i,
    // HTTP header / prose: retry-after: 45, Retry-After=120s
    new RegExp(
      `retry[-_\\s]?after\\s*[:=\\s]+\\s*(${durationToken}|${bareSec})`,
      "i"
    ),
    // Cooldown hint: cooldown (45s), cooldown: 30s, cooldown for 2m
    new RegExp(
      `cooldown(?:\\s+for|\\s*[:=]|\\s*\\()\\s*(${durationToken}|${bareSec})`,
      "i"
    ),
    // Russian hints: "через 45 сек", "подождите ~2 мин"
    new RegExp(
      `(?:через|подождите)\\s*~?\\s*(${durationToken})`,
      "i"
    ),
  ];

  for (const re of anchoredPatterns) {
    const match = raw.match(re);
    if (match?.[1]) {
      const secs = parseCompoundDuration(match[1]);
      if (secs !== null) return secs;
    }
  }

  return null;
}

/**
 * Format wait duration into concise Russian hint ("Повторите через 45 сек" / "Подождите ~2 мин").
 */
export function formatWaitHint(seconds: number | null): string | null {
  if (seconds === null || !Number.isFinite(seconds) || seconds <= 0) return null;

  if (seconds < 60) {
    const s = Math.max(1, Math.ceil(seconds));
    return `Повторите через ${s} сек`;
  }

  if (seconds < 3600) {
    const exactMinutes = seconds % 60 === 0;
    const mins = exactMinutes ? Math.round(seconds / 60) : Math.ceil(seconds / 60);
    return exactMinutes ? `Подождите ${mins} мин` : `Подождите ~${mins} мин`;
  }

  const wholeHours = Math.floor(seconds / 3600);
  const remMins = Math.round((seconds % 3600) / 60);
  if (remMins >= 5 && remMins < 60 && wholeHours < 6) {
    return `Подождите ~${wholeHours} ч ${remMins} мин`;
  }
  const exactHours = seconds % 3600 === 0;
  const hrs = exactHours ? wholeHours : Math.ceil(seconds / 3600);
  return exactHours ? `Подождите ${hrs} ч` : `Подождите ~${hrs} ч`;
}

function truncateClean(text: string, maxLen = 220): string {
  const single = text.replace(/\s+/g, " ").trim();
  if (single.length <= maxLen) return single;
  return `${single.slice(0, maxLen - 1).trimEnd()}…`;
}

function sanitizeTechnicalDetails(raw: string, maxLen = 1200): string {
  const trimmed = normalizeText(raw);
  if (trimmed.length <= maxLen) return trimmed;
  return `${trimmed.slice(0, maxLen - 1).trimEnd()}…`;
}

function stripReprocessPrefix(raw: string): string {
  return raw
    .replace(/^Повторная обработка не удалась(?:\s*\([^)]*\))?\s*:\s*/i, "")
    .trim();
}

function looksHumanReadable(raw: string): boolean {
  if (!raw || raw.length > 260) return false;
  if (RAW_TECHNICAL_RE.test(raw)) return false;
  if (/[\{\}]/.test(raw)) return false;
  if (/\n\s*at\s+/.test(raw)) return false;
  return true;
}

export function formatMaterialError(
  raw: string | null | undefined
): FormattedMaterialError | null {
  const normalized = normalizeText(raw || "");
  if (!normalized) return null;

  const core = stripReprocessPrefix(normalized);
  const provider = detectAiProvider(core);
  const providerSuffix = provider ? ` (${provider})` : "";

  // 1. Rate limit / quota / cooldown (highest priority)
  if (isRateLimitError(core)) {
    const isDailyLimit = DAILY_LIMIT_PATTERNS.some((re) => re.test(core));
    const isPayloadTooLarge = PAYLOAD_LIMIT_PATTERNS.some((re) => re.test(core));
    const waitSeconds = parseRetryAfterSeconds(core);
    const waitHint = formatWaitHint(waitSeconds);

    let title: string;
    let message: string;
    let actionHint: string;

    if (isPayloadTooLarge) {
      title = `Превышен лимит токенов ИИ${providerSuffix}`;
      message =
        "Материал оказался слишком большим для текущего минутного лимита токенов (TPM).";
      actionHint = waitHint
        ? "После паузы нажмите «Повторить обработку» или переключите провайдер в настройках."
        : "Повторите обработку позже или проверьте провайдер и ключи в настройках.";
    } else if (isDailyLimit) {
      title = `Исчерпан дневной лимит ИИ${providerSuffix}`;
      message = "Достигнут суточный лимит запросов или токенов (RPD/TPD).";
      actionHint = waitHint
        ? "После паузы нажмите «Повторить обработку» или добавьте запасной API-ключ в настройках."
        : "Попробуйте повторить обработку позже или добавьте другой API-ключ в настройках.";
    } else if (/\bcooldown\b/i.test(core)) {
      title = `Превышен лимит запросов к ИИ${providerSuffix}`;
      message = "Ключи ИИ находятся на короткой паузе после ограничения запросов.";
      actionHint = waitHint
        ? "После паузы нажмите «Повторить обработку»."
        : "Подождите немного и нажмите «Повторить обработку».";
    } else {
      title = `Превышен лимит запросов к ИИ${providerSuffix}`;
      const isTpm = /\b(?:tpm|tokens?\s+per\s+minute)\b/i.test(core);
      const isRpm = /\b(?:rpm|requests?\s+per\s+minute)\b/i.test(core);
      if (isTpm) {
        message = "Временно исчерпан минутный лимит токенов (TPM).";
      } else if (isRpm) {
        message = "Временно исчерпан минутный лимит запросов (RPM).";
      } else {
        message = "Сервис ИИ временно ограничил число запросов.";
      }
      actionHint = waitHint
        ? "После паузы нажмите «Повторить обработку»."
        : "Подождите немного и нажмите «Повторить обработку».";
    }

    const summary = waitHint ? `${title}. ${waitHint}.` : `${title}. Повторите позже.`;

    return {
      kind: "rate_limit",
      isRateLimit: true,
      title,
      message,
      waitHint,
      waitSeconds,
      actionHint,
      provider,
      isDailyLimit,
      summary,
      technicalDetails: sanitizeTechnicalDetails(normalized),
    };
  }

  // 2. Auth / invalid key
  if (AUTH_PATTERNS.some((re) => re.test(core))) {
    const title = `Ошибка авторизации ИИ${providerSuffix}`;
    const message = "API-ключ отклонён или недействителен.";
    const actionHint = "Проверьте ключи в настройках и нажмите «Повторить обработку».";
    return {
      kind: "auth",
      isRateLimit: false,
      title,
      message,
      waitHint: null,
      waitSeconds: null,
      actionHint,
      provider,
      isDailyLimit: false,
      summary: `${title}. ${message}`,
      technicalDetails: sanitizeTechnicalDetails(normalized),
    };
  }

  // 3. Timeout
  if (TIMEOUT_PATTERNS.some((re) => re.test(core))) {
    const title = "Превышено время ожидания";
    const alreadyCleanRu =
      looksHumanReadable(core) && /[а-яё]/i.test(core)
        ? truncateClean(core.replace(/\s*Нажмите\s+«?Повторить»?\.?$/i, "").trim())
        : "Обработка заняла слишком много времени и была остановлена.";
    const actionHint = "Нажмите «Повторить обработку».";
    return {
      kind: "timeout",
      isRateLimit: false,
      title,
      message: alreadyCleanRu,
      waitHint: null,
      waitSeconds: null,
      actionHint,
      provider,
      isDailyLimit: false,
      summary: `${title}. ${alreadyCleanRu}`,
      technicalDetails: looksHumanReadable(core)
        ? null
        : sanitizeTechnicalDetails(normalized),
    };
  }

  // 4. Upstream 5xx / service unavailable
  if (UPSTREAM_PATTERNS.some((re) => re.test(core))) {
    const title = `Сервис ИИ временно недоступен${providerSuffix}`;
    const message = "Провайдер вернул временную ошибку сервера.";
    const actionHint = "Подождите немного и нажмите «Повторить обработку».";
    return {
      kind: "upstream",
      isRateLimit: false,
      title,
      message,
      waitHint: null,
      waitSeconds: null,
      actionHint,
      provider,
      isDailyLimit: false,
      summary: `${title}. ${message}`,
      technicalDetails: sanitizeTechnicalDetails(normalized),
    };
  }

  // 5. Generic error — never expose raw JSON or stack traces in primary copy
  if (looksHumanReadable(core)) {
    const cleanMsg = truncateClean(core);
    return {
      kind: "generic",
      isRateLimit: false,
      title: "Не удалось разобрать",
      message: cleanMsg,
      waitHint: null,
      waitSeconds: null,
      actionHint: "Можно запустить обработку заново.",
      provider,
      isDailyLimit: false,
      summary: cleanMsg,
      technicalDetails: null,
    };
  }

  const fallbackMsg = "Разбор остановился из-за технической ошибки.";
  return {
    kind: "generic",
    isRateLimit: false,
    title: "Не удалось разобрать",
    message: fallbackMsg,
    waitHint: null,
    waitSeconds: null,
    actionHint: "Нажмите «Повторить обработку». Подробности доступны ниже.",
    provider,
    isDailyLimit: false,
    summary: `${fallbackMsg} Попробуйте повторить обработку.`,
    technicalDetails: sanitizeTechnicalDetails(normalized),
  };
}
