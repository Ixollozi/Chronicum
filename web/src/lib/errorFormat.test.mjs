import test from "node:test";
import assert from "node:assert/strict";
import {
  detectAiProvider,
  formatMaterialError,
  formatWaitHint,
  isRateLimitError,
  parseRetryAfterSeconds,
} from "./errorFormat.ts";

test("recognizes Groq 429 TPM Python-dict raw error with decimal seconds", () => {
  const raw =
    "RateLimitError: Error code: 429 - {'error': {'message': 'Rate limit reached for model `llama-3.3-70b-versatile` in organization `org_123` service tier `on_demand` on tokens per minute (TPM): Limit 12000, Used 11800, Requested 900. Please try again in 11.54s. Need more tokens?', 'type': 'tokens', 'code': 'rate_limit_exceeded'}}";

  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.kind, "rate_limit");
  assert.equal(res.isRateLimit, true);
  assert.equal(res.provider, "Groq");
  assert.equal(res.isDailyLimit, false);
  assert.equal(res.waitSeconds, 11.54);
  assert.equal(res.waitHint, "Повторите через 12 сек");
  assert.match(res.title, /Превышен лимит запросов к ИИ \(Groq\)/);
  assert.doesNotMatch(res.message, /\{|rate_limit_exceeded|org_123/);
  assert.doesNotMatch(res.summary, /\{|rate_limit_exceeded/);
  assert.ok(res.technicalDetails?.includes("rate_limit_exceeded"));
});

test("recognizes Groq 429 with compound minutes+seconds wait (1m10s)", () => {
  const raw =
    "Error code: 429 - Rate limit reached for model openai/gpt-oss-120b on tokens per minute (TPM). Please try again in 1m10s";

  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.isRateLimit, true);
  assert.equal(res.provider, "Groq");
  assert.equal(res.waitSeconds, 70);
  assert.equal(res.waitHint, "Подождите ~2 мин");
  assert.match(res.summary, /Groq.*Подождите ~2 мин/);
});

test("recognizes Gemini RESOURCE_EXHAUSTED raw JSON with retryDelay", () => {
  const raw =
    'ClientError: 429 RESOURCE_EXHAUSTED. {"error": {"code": 429, "message": "You exceeded your current quota, please check your plan and billing details. Please retry in 45s.", "status": "RESOURCE_EXHAUSTED", "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "45s"}]}}';

  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.isRateLimit, true);
  assert.equal(res.provider, "Gemini");
  assert.equal(res.waitSeconds, 45);
  assert.equal(res.waitHint, "Повторите через 45 сек");
  assert.equal(res.title, "Превышен лимит запросов к ИИ (Gemini)");
  assert.doesNotMatch(res.message, /RESOURCE_EXHAUSTED|\{/);
});

test("recognizes Gemini RPD daily quota error", () => {
  const raw =
    '429 RESOURCE_EXHAUSTED: {"error": {"code": 429, "message": "Quota exceeded for quota metric GenerateRequestsPerDayPerProjectPerModel-FreeTier", "status": "RESOURCE_EXHAUSTED"}}';

  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.isRateLimit, true);
  assert.equal(res.isDailyLimit, true);
  assert.equal(res.provider, "Gemini");
  assert.equal(res.waitHint, null);
  assert.equal(res.title, "Исчерпан дневной лимит ИИ (Gemini)");
  assert.match(res.actionHint, /ключ|позже/i);
});

test("recognizes cooldown message without raw JSON", () => {
  const res = formatMaterialError("All groq keys in cooldown (45s)");
  assert.ok(res);
  assert.equal(res.isRateLimit, true);
  assert.equal(res.provider, "Groq");
  assert.equal(res.waitSeconds, 45);
  assert.equal(res.waitHint, "Повторите через 45 сек");
});

test("recognizes legacy DB reprocess error wrapping raw Groq 429 JSON", () => {
  const raw =
    "Повторная обработка не удалась (карточка сохранена): RateLimitError: Error code: 429 - {'error': {'message': 'Rate limit reached ... Please try again in 2m', 'code': 'rate_limit_exceeded'}}";

  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.isRateLimit, true);
  assert.equal(res.waitSeconds, 120);
  assert.equal(res.waitHint, "Подождите 2 мин");
  assert.doesNotMatch(res.message, /\{|RateLimitError/);
});

test("recognizes Groq 413 TPM request too large without leaking JSON", () => {
  const raw =
    "Error code: 413 - {'error': {'message': 'Request too large for model llama-3.3-70b-versatile on tokens per minute (TPM): Limit 12000, Requested 18500', 'type': 'tokens', 'code': 'rate_limit_exceeded'}}";

  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.isRateLimit, true);
  assert.equal(res.provider, "Groq");
  assert.match(res.title, /Превышен лимит токенов ИИ \(Groq\)/);
  assert.doesNotMatch(res.message, /\{|rate_limit_exceeded/);
});

test("recognizes Retry-After header, milliseconds, protobuf retry_delay, and hours", () => {
  assert.equal(parseRetryAfterSeconds("Too Many Requests, Retry-After: 45"), 45);
  assert.equal(parseRetryAfterSeconds("try again in 150ms"), 0.15);
  assert.equal(formatWaitHint(0.15), "Повторите через 1 сек");
  assert.equal(parseRetryAfterSeconds("retry_delay { seconds: 90 }"), 90);
  assert.equal(formatWaitHint(90), "Подождите ~2 мин");
  assert.equal(parseRetryAfterSeconds("Please try again in 1h 15m"), 4500);
  assert.equal(formatWaitHint(4500), "Подождите ~1 ч 15 мин");
  assert.equal(parseRetryAfterSeconds("Please try again in 2m"), 120);
  assert.equal(parseRetryAfterSeconds("Подождите ~3 мин"), 180);
});

test("does not false-positive on unrelated numbers or non-rate-limit errors", () => {
  assert.equal(isRateLimitError("Instagram post is private or deleted (404)"), false);
  assert.equal(isRateLimitError("Material id 429123 not found"), false);
  assert.equal(parseRetryAfterSeconds("Limit 12000, Requested 15000"), null);
  assert.equal(parseRetryAfterSeconds("try again in 2 months"), null);
  assert.equal(detectAiProvider("Instagram post is private"), null);
});

test("preserves clean Russian timeout message without redundant technical details", () => {
  const raw = "Обработка зависла и была остановлена по таймауту. Нажмите «Повторить».";
  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.kind, "timeout");
  assert.equal(res.isRateLimit, false);
  assert.equal(res.technicalDetails, null);
  assert.match(res.message, /таймаут/i);
});

test("hides raw stacktraces and non-429 JSON behind technicalDetails", () => {
  const raw =
    'Traceback (most recent call last):\n  File "/app/backend/worker.py", line 88, in run\nRuntimeError: {"error": {"code": 503, "status": "UNAVAILABLE"}}';
  const res = formatMaterialError(raw);
  assert.ok(res);
  assert.equal(res.kind, "upstream");
  assert.doesNotMatch(res.message, /Traceback|\{|worker\.py/);
  assert.ok(res.technicalDetails?.includes("Traceback"));
});

test("returns null for empty input", () => {
  assert.equal(formatMaterialError(null), null);
  assert.equal(formatMaterialError(undefined), null);
  assert.equal(formatMaterialError("   "), null);
});
