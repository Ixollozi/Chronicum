import test from "node:test";
import assert from "node:assert/strict";
import {
  assertSafeApiPath,
  buildSecurityHeaders,
  formatOAuthError,
  resolveClientApiBaseUrl,
  resolveInternalApiUrl,
  sanitizeApiBaseUrl,
  sanitizeExternalUrl,
  sanitizeImageUrl,
  sanitizeInternalRedirect,
} from "./security.ts";

test("sanitizeExternalUrl allows http/https and blocks javascript/data/vbscript/protocol-relative", () => {
  assert.equal(sanitizeExternalUrl("https://github.com/Ixollozi/Chronicum"), "https://github.com/Ixollozi/Chronicum");
  assert.equal(sanitizeExternalUrl("http://127.0.0.1:8010/docs"), "http://127.0.0.1:8010/docs");
  assert.equal(sanitizeExternalUrl("javascript:alert(1)"), null);
  assert.equal(sanitizeExternalUrl("  JaVaScRiPt:alert(1)  "), null);
  assert.equal(sanitizeExternalUrl("data:text/html,<script>alert(1)</script>"), null);
  assert.equal(sanitizeExternalUrl("vbscript:msgbox(1)"), null);
  assert.equal(sanitizeExternalUrl("file:///etc/passwd"), null);
  assert.equal(sanitizeExternalUrl("//evil.example/phish"), null);
  assert.equal(sanitizeExternalUrl("https://example.com/\r\nX-Injected: 1"), null);
  assert.equal(sanitizeExternalUrl("mailto:user@example.com"), null);
  assert.equal(
    sanitizeExternalUrl("mailto:user@example.com", { allowMailto: true }),
    "mailto:user@example.com"
  );
});

test("sanitizeImageUrl allows https/http and safe relative paths, blocks data/javascript", () => {
  assert.equal(sanitizeImageUrl("https://lh3.googleusercontent.com/a/avatar"), "https://lh3.googleusercontent.com/a/avatar");
  assert.equal(sanitizeImageUrl("/logo.png"), "/logo.png");
  assert.equal(sanitizeImageUrl("//evil.example/x.png"), null);
  assert.equal(sanitizeImageUrl("/\\evil.example/x.png"), null);
  assert.equal(sanitizeImageUrl("data:image/svg+xml,<svg onload=alert(1)>"), null);
  assert.equal(sanitizeImageUrl("javascript:alert(1)"), null);
});

test("sanitizeInternalRedirect prevents open redirects", () => {
  assert.equal(sanitizeInternalRedirect("/archive"), "/archive");
  assert.equal(sanitizeInternalRedirect("/m/abc-123?tab=card#top"), "/m/abc-123?tab=card#top");
  assert.equal(sanitizeInternalRedirect("https://evil.example/login"), "/archive");
  assert.equal(sanitizeInternalRedirect("//evil.example/login"), "/archive");
  assert.equal(sanitizeInternalRedirect("/\\evil.example/login"), "/archive");
  assert.equal(sanitizeInternalRedirect("javascript:alert(1)"), "/archive");
  assert.equal(sanitizeInternalRedirect("/archive\r\nLocation: https://evil.example"), "/archive");
  assert.equal(sanitizeInternalRedirect("", "/settings"), "/settings");
});

test("assertSafeApiPath and sanitizeApiBaseUrl guard against SSRF and traversal", () => {
  assert.equal(assertSafeApiPath("/api/materials?limit=20"), "/api/materials?limit=20");
  assert.throws(() => assertSafeApiPath("http://169.254.169.254/latest/meta-data/"));
  assert.throws(() => assertSafeApiPath("//169.254.169.254/latest/meta-data/"));
  assert.throws(() => assertSafeApiPath("/api/materials/../../etc/passwd"));
  assert.throws(() => assertSafeApiPath("/api\\evil"));

  assert.equal(sanitizeApiBaseUrl("https://api.chronicum.app/"), "https://api.chronicum.app");
  assert.equal(sanitizeApiBaseUrl("javascript:alert(1)"), "http://127.0.0.1:8010");
  assert.equal(sanitizeApiBaseUrl("//evil.example"), "http://127.0.0.1:8010");
});

test("resolveInternalApiUrl and resolveClientApiBaseUrl support same-origin proxy without nip.io DNS", () => {
  assert.equal(resolveClientApiBaseUrl("http://192.168.68.110.nip.io:8010"), "");
  assert.equal(
    resolveClientApiBaseUrl("http://192.168.68.110.nip.io:8010/", { direct: true }),
    "http://192.168.68.110.nip.io:8010"
  );
  assert.equal(
    resolveInternalApiUrl(undefined, "http://192.168.68.110.nip.io:8010"),
    "http://127.0.0.1:8010"
  );
  assert.equal(
    resolveInternalApiUrl(undefined, "http://192.168.68.110:8010"),
    "http://127.0.0.1:8010"
  );
  assert.equal(
    resolveInternalApiUrl("http://api:8000/", "http://192.168.68.110.nip.io:8010"),
    "http://api:8000"
  );
  assert.equal(
    resolveInternalApiUrl(undefined, "https://api.chronicum.app/"),
    "https://api.chronicum.app"
  );
  assert.equal(resolveInternalApiUrl(undefined, undefined), "http://127.0.0.1:8010");
});

test("buildSecurityHeaders emits strict CSP without unsafe-eval in prod and HSTS on HTTPS prod", () => {
  const prodHttps = buildSecurityHeaders({
    isProd: true,
    apiUrl: "https://api.chronicum.app",
  });
  const mapProd = Object.fromEntries(prodHttps.map((h) => [h.key, h.value]));

  assert.equal(mapProd["X-Frame-Options"], "DENY");
  assert.equal(mapProd["X-Content-Type-Options"], "nosniff");
  assert.equal(mapProd["Referrer-Policy"], "strict-origin-when-cross-origin");
  assert.match(mapProd["Permissions-Policy"], /camera=\(\)/);
  assert.match(mapProd["Strict-Transport-Security"], /max-age=31536000/);
  assert.ok(!mapProd["Content-Security-Policy"].includes("unsafe-eval"));
  assert.match(mapProd["Content-Security-Policy"], /frame-ancestors 'none'/);
  assert.match(mapProd["Content-Security-Policy"], /object-src 'none'/);
  assert.match(mapProd["Content-Security-Policy"], /connect-src 'self' https:\/\/api\.chronicum\.app/);
  assert.match(mapProd["Content-Security-Policy"], /upgrade-insecure-requests/);

  // Local prod build talking to 127.0.0.1 omits HSTS & upgrade-insecure-requests so localhost HTTP works
  const prodLocal = buildSecurityHeaders({
    isProd: true,
    apiUrl: "http://127.0.0.1:8010",
  });
  const mapLocal = Object.fromEntries(prodLocal.map((h) => [h.key, h.value]));
  assert.equal(mapLocal["Strict-Transport-Security"], undefined);
  assert.ok(!mapLocal["Content-Security-Policy"].includes("unsafe-eval"));
  assert.ok(!mapLocal["Content-Security-Policy"].includes("upgrade-insecure-requests"));

  // Plain HTTP LAN/nip.io API in prod also omits HSTS & upgrade-insecure-requests so HTTP fetch works
  const prodLanHttp = buildSecurityHeaders({
    isProd: true,
    apiUrl: "http://192.168.68.110.nip.io:8010",
  });
  const mapLan = Object.fromEntries(prodLanHttp.map((h) => [h.key, h.value]));
  assert.equal(mapLan["Strict-Transport-Security"], undefined);
  assert.ok(!mapLan["Content-Security-Policy"].includes("unsafe-eval"));
  assert.ok(!mapLan["Content-Security-Policy"].includes("upgrade-insecure-requests"));
  assert.match(mapLan["Content-Security-Policy"], /connect-src 'self' http:\/\/192\.168\.68\.110\.nip\.io:8010/);

  // Dev allows unsafe-eval for HMR only
  const devHeaders = buildSecurityHeaders({
    isProd: false,
    apiUrl: "http://127.0.0.1:8010",
  });
  const mapDev = Object.fromEntries(devHeaders.map((h) => [h.key, h.value]));
  assert.equal(mapDev["Strict-Transport-Security"], undefined);
  assert.match(mapDev["Content-Security-Policy"], /unsafe-eval/);
  assert.match(mapDev["Content-Security-Policy"], /connect-src [^;]*ws:/);
});

test("formatOAuthError maps known OAuth error codes to readable Russian messages", () => {
  assert.match(formatOAuthError("access_denied"), /отменён/i);
  assert.match(formatOAuthError("state_mismatch"), /cookie|state/i);
  assert.match(formatOAuthError("oauth_failed"), /Google OAuth/i);
  assert.match(formatOAuthError("oauth_not_configured"), /GOOGLE_CLIENT_ID/);
  assert.match(formatOAuthError("missing_code"), /код авторизации/i);
  assert.match(formatOAuthError("custom_err"), /custom_err/);
  assert.match(formatOAuthError(""), /Попробуйте/);
});
