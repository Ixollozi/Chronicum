import test from "node:test";
import assert from "node:assert/strict";
import {
  AuthFlowError,
  authErrorMessage,
  createAuthClient,
  formatRecoveryCodesText,
  isValidEmail,
  parseAuthError,
  parseAuthStatus,
  parseAuthSuccess,
  passwordMeetsRequirements,
  passwordRequirements,
  passwordStrength,
  normalizeIdentifier,
  normalizeUsername,
  validateIdentifier,
  validateUsername,
} from "./authFlow.ts";

function mockResponse(status, body, headers = {}) {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => headers[k] ?? headers[k.toLowerCase()] ?? null },
    text: async () => text,
    json: async () => JSON.parse(text),
  };
}

function mockClient(handler) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return handler(url, init);
  };
  return {
    calls,
    client: createAuthClient({
      baseUrl: "http://192.168.68.110.nip.io:8010/",
      fetchImpl,
      getToken: () => "session-token",
    }),
  };
}

test("validateUsername enforces length and charset", () => {
  assert.equal(validateUsername("sam_01"), null);
  assert.equal(validateUsername("Sam.Ivanov-7"), null);
  assert.match(validateUsername("Иван.Петров"), /только латинские буквы/);
  assert.match(validateUsername("sámuel"), /только латинские буквы/);
  assert.equal(normalizeUsername("  Sam_01 "), "sam_01");
  assert.match(validateUsername(""), /Введите логин/);
  assert.match(validateUsername("ab"), /не короче 3/);
  assert.match(validateUsername("x".repeat(33)), /не длиннее 32/);
  assert.match(validateUsername("bad name"), /только латинские буквы/);
  assert.match(validateUsername("a@b.c"), /только латинские буквы/);
});

test("passwordRequirements / passwordMeetsRequirements reflect policy", () => {
  const weak = passwordRequirements("abc", "sam");
  assert.equal(weak.find((r) => r.id === "length").met, false);
  assert.equal(weak.find((r) => r.id === "digit").met, false);
  assert.equal(passwordMeetsRequirements("abcdefghi1"), true);
  assert.equal(passwordMeetsRequirements("abcdefg12"), false, "9 chars is below the 10-char minimum");
  assert.equal(passwordMeetsRequirements("abcdefghij"), false);
  assert.equal(passwordMeetsRequirements("1234567890"), false);
  assert.equal(passwordMeetsRequirements("sam12345xyz", "sam"), false);
  assert.equal(passwordMeetsRequirements("пароль-Хороший7"), true);
});

test("passwordStrength grades from empty to strong and caps weak patterns", () => {
  assert.equal(passwordStrength("").score, 0);
  assert.equal(passwordStrength("abc").score, 1);
  assert.equal(passwordStrength("abc").label, "Слабый");
  assert.equal(passwordStrength("aaaaaaaaaaaa1").score, 1);
  assert.ok(passwordStrength("abcdefghi1").score <= 2);
  assert.equal(passwordStrength("abcdefg12").score, 1, "below the minimum length");
  assert.ok(passwordStrength("Password1234").score <= 2, "common base word is capped");
  assert.equal(passwordStrength("Tr1cky-Horse-Battery-Staple").score, 4);
  assert.equal(passwordStrength("Tr1cky-Horse-Battery-Staple").label, "Надёжный");
  assert.equal(passwordStrength("samuel12345678", "samuel").score, 1, "contains login");
});

test("parseAuthError understands detail object, flat code, string detail and status fallbacks", () => {
  const nested = parseAuthError(
    409,
    JSON.stringify({ detail: { code: "username_taken", message: "Логин уже занят" } })
  );
  assert.equal(nested.code, "username_taken");
  assert.equal(nested.message, "Логин уже занят");

  const flat = parseAuthError(400, JSON.stringify({ code: "weak_password", message: "Слишком короткий пароль" }));
  assert.equal(flat.code, "weak_password");

  const bareCode = parseAuthError(401, JSON.stringify({ detail: "invalid_credentials" }));
  assert.equal(bareCode.code, "invalid_credentials");

  const limited = parseAuthError(429, "", "30");
  assert.equal(limited.code, "too_many_attempts");
  assert.equal(limited.retryAfterSec, 30);

  const bodyRetry = parseAuthError(
    429,
    JSON.stringify({ detail: { code: "too_many_attempts", message: "Подождите", retry_after: 90 } })
  );
  assert.equal(bodyRetry.retryAfterSec, 90);

  const plain = parseAuthError(500, "<html>boom</html>");
  assert.equal(plain.code, "unknown");
});

test("login errors never reveal whether a username exists", () => {
  const wrongPass = new AuthFlowError("invalid_credentials", "Пароль неверный для sam", 401);
  const noUser = new AuthFlowError("user_not_found", "Пользователь sam не найден", 404);
  const msgA = authErrorMessage(wrongPass, "login");
  const msgB = authErrorMessage(noUser, "login");
  assert.equal(msgA, "Неверный логин/почта или пароль.");
  assert.equal(msgA, msgB);
  assert.ok(!msgA.includes("sam"));
  assert.equal(authErrorMessage(new AuthFlowError("username_taken", "x", 409), "login"), msgA);
});

test("authErrorMessage covers register, rate-limit and change-password contexts", () => {
  assert.match(authErrorMessage(new AuthFlowError("username_taken", "", 409), "register"), /уже занят/);
  assert.equal(
    authErrorMessage(new AuthFlowError("weak_password", "Добавьте заглавную букву", 422), "register"),
    "Добавьте заглавную букву"
  );
  assert.match(authErrorMessage(new AuthFlowError("weak_password", "", 422), "change"), /слишком слабый/);
  assert.match(
    authErrorMessage(new AuthFlowError("too_many_attempts", "", 429, 90), "login"),
    /через 2 мин/
  );
  assert.match(
    authErrorMessage(new AuthFlowError("too_many_attempts", "", 429, 20), "register"),
    /через 20 с/
  );
  assert.match(authErrorMessage(new AuthFlowError("invalid_credentials", "", 401), "change"), /Текущий пароль/);
  assert.match(authErrorMessage(new AuthFlowError("network", ""), "register"), /связаться с сервером/);
});

test("parseAuthSuccess extracts token and one-time recovery codes", () => {
  const ok = parseAuthSuccess({ token: " jwt ", recovery_codes: ["AAAA-1111", " BBBB-2222 ", "", 5] });
  assert.equal(ok.token, "jwt");
  assert.deepEqual(ok.recoveryCodes, ["AAAA-1111", "BBBB-2222"]);
  assert.deepEqual(parseAuthSuccess({ access_token: "t" }).recoveryCodes, []);
  assert.throws(() => parseAuthSuccess({}), (e) => e.code === "bad_response");
  assert.throws(() => parseAuthSuccess(null), (e) => e.code === "bad_response");
});

test("parseAuthStatus hides features only on explicit false", () => {
  assert.deepEqual(
    parseAuthStatus({ google_oauth_ready: true, password_enabled: true, registration_open: false }),
    { googleReady: true, passwordEnabled: true, registrationOpen: false, devAutoLogin: false }
  );
  assert.deepEqual(parseAuthStatus({ google_oauth_ready: false, password_enabled: false }), {
    googleReady: false,
    passwordEnabled: false,
    registrationOpen: true,
    devAutoLogin: false,
  });
  assert.deepEqual(parseAuthStatus({ google_oauth_ready: true, dev_auto_login: true }), {
    googleReady: true,
    passwordEnabled: true,
    registrationOpen: true,
    devAutoLogin: true,
  });
  assert.equal(parseAuthStatus(null).googleReady, false);
  assert.equal(parseAuthStatus(null).devAutoLogin, false);
});

test("formatRecoveryCodesText numbers codes and includes login", () => {
  const text = formatRecoveryCodesText(["A-1", "B-2"], "sam");
  assert.match(text, /Логин: sam/);
  assert.match(text, /1\. A-1\n2\. B-2\n$/);
  assert.ok(!formatRecoveryCodesText(["A-1"]).includes("Логин:"));
});

test("client.register posts JSON to /api/auth/register and returns token + recovery codes", async () => {
  const { client, calls } = mockClient(() =>
    mockResponse(200, { token: "jwt-1", recovery_codes: ["CODE-1", "CODE-2"] })
  );
  const out = await client.register("  Sam_01 ", "S3cret-pass");
  assert.equal(out.token, "jwt-1");
  assert.deepEqual(out.recoveryCodes, ["CODE-1", "CODE-2"]);
  assert.equal(calls[0].url, "http://192.168.68.110.nip.io:8010/api/auth/register");
  assert.equal(calls[0].init.method, "POST");
  assert.deepEqual(JSON.parse(calls[0].init.body), { username: "sam_01", password: "S3cret-pass" });
});

test("client.login returns token and maps backend errors", async () => {
  const ok = mockClient(() => mockResponse(200, { token: "jwt-2" }));
  assert.equal((await ok.client.login("sam_01", "pw")).token, "jwt-2");
  assert.equal(ok.calls[0].url.endsWith("/api/auth/login"), true);

  const bad = mockClient(() =>
    mockResponse(401, { detail: { code: "invalid_credentials", message: "Неверный логин или пароль" } })
  );
  await assert.rejects(bad.client.login("sam_01", "nope"), (e) => {
    assert.equal(e.code, "invalid_credentials");
    assert.equal(authErrorMessage(e, "login"), "Неверный логин/почта или пароль.");
    return true;
  });

  const limited = mockClient(() =>
    mockResponse(
      429,
      { detail: { code: "too_many_attempts", message: "Слишком много попыток" } },
      { "Retry-After": "45" }
    )
  );
  await assert.rejects(limited.client.login("sam_01", "nope"), (e) => {
    assert.equal(e.code, "too_many_attempts");
    assert.equal(e.retryAfterSec, 45);
    return true;
  });
});

test("client.register surfaces username_taken and weak_password", async () => {
  const taken = mockClient(() =>
    mockResponse(409, { detail: { code: "username_taken", message: "Этот логин уже занят" } })
  );
  await assert.rejects(taken.client.register("sam_01", "S3cret-pass"), (e) => e.code === "username_taken");

  const weak = mockClient(() =>
    mockResponse(422, { detail: { code: "weak_password", message: "Пароль слишком простой" } })
  );
  await assert.rejects(weak.client.register("sam_01", "12345678"), (e) => {
    assert.equal(e.code, "weak_password");
    assert.equal(authErrorMessage(e, "register"), "Пароль слишком простой");
    return true;
  });
});

test("client reports network failure as a friendly code, not a raw exception", async () => {
  const { client } = mockClient(() => {
    throw new TypeError("Failed to fetch");
  });
  await assert.rejects(client.login("sam_01", "pw"), (e) => {
    assert.equal(e.code, "network");
    assert.ok(!/Failed to fetch/.test(authErrorMessage(e, "login")));
    return true;
  });
});

test("client.status maps flags and client.changePassword sends bearer + both passwords", async () => {
  const st = mockClient(() =>
    mockResponse(200, { google_oauth_ready: true, password_enabled: true, registration_open: false })
  );
  assert.deepEqual(await st.client.status(), {
    googleReady: true,
    passwordEnabled: true,
    registrationOpen: false,
    devAutoLogin: false,
  });

  const cp = mockClient(() => mockResponse(200, { ok: true }));
  assert.equal(await cp.client.changePassword("old-pass1", "new-Pass-2"), null);
  assert.equal(cp.calls[0].url.endsWith("/api/auth/password/change"), true);
  assert.equal(cp.calls[0].init.headers.Authorization, "Bearer session-token");
  assert.deepEqual(JSON.parse(cp.calls[0].init.body), {
    current_password: "old-pass1",
    new_password: "new-Pass-2",
  });

  const rotated = mockClient(() => mockResponse(200, { token: "fresh" }));
  assert.equal((await rotated.client.changePassword("a", "b")).token, "fresh");

  const wrong = mockClient(() => mockResponse(401, { detail: { code: "invalid_credentials", message: "x" } }));
  await assert.rejects(wrong.client.changePassword("bad", "new-Pass-2"), (e) => {
    assert.equal(authErrorMessage(e, "change"), "Текущий пароль указан неверно.");
    return true;
  });
});

test("backend contract: {detail, code} errors, 10 recovery codes, token_type ignored", async () => {
  const codes = Array.from({ length: 10 }, (_, i) => `RC-${String(i + 1).padStart(4, "0")}`);
  const reg = mockClient(() => mockResponse(200, { token: "jwt-r", token_type: "bearer", recovery_codes: codes }));
  const out = await reg.client.register("new_user", "S3cret-pass");
  assert.equal(out.recoveryCodes.length, 10);
  assert.equal(out.token, "jwt-r");

  const taken = mockClient(() =>
    mockResponse(409, { detail: "Этот логин уже занят.", code: "username_taken" })
  );
  await assert.rejects(taken.client.register("new_user", "S3cret-pass"), (e) => {
    assert.equal(e.code, "username_taken");
    assert.equal(authErrorMessage(e, "register"), "Этот логин уже занят.");
    return true;
  });

  const closed = mockClient(() =>
    mockResponse(403, { detail: "Регистрация закрыта администратором.", code: "registration_closed" })
  );
  await assert.rejects(closed.client.register("new_user", "S3cret-pass"), (e) => {
    assert.equal(e.code, "registration_closed");
    assert.equal(authErrorMessage(e, "register"), "Регистрация закрыта администратором.");
    return true;
  });

  const bad = mockClient(() =>
    mockResponse(401, { detail: "Пользователь new_user не найден", code: "invalid_credentials" })
  );
  await assert.rejects(bad.client.login("new_user", "x"), (e) => {
    assert.equal(authErrorMessage(e, "login"), "Неверный логин/почта или пароль.");
    return true;
  });
});

test("429 quota text from backend is shown as is, in every context", async () => {
  const quota = mockClient(() =>
    mockResponse(429, { detail: "Лимит регистраций с этого адреса исчерпан. Попробуйте завтра." })
  );
  await assert.rejects(quota.client.register("new_user", "S3cret-pass"), (e) => {
    assert.equal(e.status, 429);
    assert.equal(
      authErrorMessage(e, "register"),
      "Лимит регистраций с этого адреса исчерпан. Попробуйте завтра."
    );
    assert.equal(authErrorMessage(e, "login"), "Лимит регистраций с этого адреса исчерпан. Попробуйте завтра.");
    assert.equal(authErrorMessage(e, "reset"), "Лимит регистраций с этого адреса исчерпан. Попробуйте завтра.");
    return true;
  });
});

test("client.resetPassword posts username + recovery_code + new_password; errors are non-enumerating", async () => {
  const ok = mockClient(() => mockResponse(200, { ok: true }));
  assert.equal(await ok.client.resetPassword(" Sam_01 ", " RC-0001 ", "N3w-Passw0rd!"), null);
  assert.equal(ok.calls[0].url, "http://192.168.68.110.nip.io:8010/api/auth/recovery/reset");
  assert.deepEqual(JSON.parse(ok.calls[0].init.body), {
    username: "sam_01",
    recovery_code: "RC-0001",
    new_password: "N3w-Passw0rd!",
  });

  const withToken = mockClient(() => mockResponse(200, { token: "t2", token_type: "bearer" }));
  assert.equal((await withToken.client.resetPassword("sam_01", "RC-0001", "N3w-Passw0rd!")).token, "t2");

  const wrong = mockClient(() =>
    mockResponse(400, { detail: "Код для sam_01 не подходит", code: "invalid_credentials" })
  );
  await assert.rejects(wrong.client.resetPassword("sam_01", "bad", "N3w-Passw0rd!"), (e) => {
    const msg = authErrorMessage(e, "reset");
    assert.equal(msg, "Неверный логин/почта или код восстановления.");
    assert.ok(!msg.includes("sam_01"));
    return true;
  });

  const weak = mockClient(() =>
    mockResponse(422, { detail: "Пароль слишком простой.", code: "weak_password" })
  );
  await assert.rejects(weak.client.resetPassword("sam_01", "RC-0001", "1234567890"), (e) => {
    assert.equal(authErrorMessage(e, "reset"), "Пароль слишком простой.");
    return true;
  });
});

test("client.setPassword sends bearer + normalized username and returns token with 10 recovery codes", async () => {
  const codes = Array.from({ length: 10 }, (_, i) => `SET-${i}`);
  const { client, calls } = mockClient(() =>
    mockResponse(200, { token: "rotated", token_type: "bearer", recovery_codes: codes })
  );
  const out = await client.setPassword("  Sam_01 ", "N3w-Passw0rd!");
  assert.equal(out.token, "rotated");
  assert.deepEqual(out.recoveryCodes, codes);
  assert.equal(calls[0].url, "http://192.168.68.110.nip.io:8010/api/auth/password/set");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers.Authorization, "Bearer session-token");
  assert.deepEqual(JSON.parse(calls[0].init.body), { username: "sam_01", new_password: "N3w-Passw0rd!" });
});

test("password/set errors: invalid_username, weak_password, username_taken, password_already_set, 401/403, 429", async () => {
  const cases = [
    [400, { detail: "Недопустимый логин.", code: "invalid_username" }, "Недопустимый логин."],
    [400, { detail: "Пароль слишком простой.", code: "weak_password" }, "Пароль слишком простой."],
    [409, { detail: "Логин занят.", code: "username_taken" }, "Логин занят."],
    [409, { detail: "Пароль уже задан.", code: "password_already_set" }, "Пароль уже задан."],
  ];
  for (const [status, body, text] of cases) {
    const { client } = mockClient(() => mockResponse(status, body));
    await assert.rejects(client.setPassword("sam_01", "N3w-Passw0rd!"), (e) => {
      assert.equal(e.code, body.code);
      assert.equal(authErrorMessage(e, "set"), text);
      return true;
    });
  }

  const noText = mockClient(() => mockResponse(409, { code: "password_already_set" }));
  await assert.rejects(noText.client.setPassword("sam_01", "N3w-Passw0rd!"), (e) => {
    assert.match(authErrorMessage(e, "set"), /Используйте смену пароля/);
    return true;
  });

  const unauth = mockClient(() => mockResponse(401, { detail: "Not authenticated" }));
  await assert.rejects(unauth.client.setPassword("sam_01", "N3w-Passw0rd!"), (e) => {
    assert.match(authErrorMessage(e, "set"), /Сессия истекла/);
    return true;
  });

  const forbidden = mockClient(() => mockResponse(403, { detail: "Forbidden" }));
  await assert.rejects(forbidden.client.setPassword("sam_01", "N3w-Passw0rd!"), (e) => {
    assert.match(authErrorMessage(e, "set"), /нельзя задать пароль/);
    return true;
  });

  const limited = mockClient(() =>
    mockResponse(429, { detail: "Слишком много попыток. Подождите 2 минуты.", code: "too_many_attempts" }, { "Retry-After": "120" })
  );
  await assert.rejects(limited.client.setPassword("sam_01", "N3w-Passw0rd!"), (e) => {
    assert.equal(e.retryAfterSec, 120);
    assert.equal(authErrorMessage(e, "set"), "Слишком много попыток. Подождите 2 минуты.");
    return true;
  });
});

test("password/change for an account without a password reports password_not_set", async () => {
  const { client } = mockClient(() =>
    mockResponse(400, { detail: "Пароль ещё не задан.", code: "password_not_set" })
  );
  await assert.rejects(client.changePassword("x", "N3w-Passw0rd!"), (e) => {
    assert.equal(e.code, "password_not_set");
    assert.equal(authErrorMessage(e, "change"), "Пароль ещё не задан.");
    return true;
  });
});

test("same-origin empty baseUrl sends relative /api/auth/* requests", async () => {
  const calls = [];
  const client = createAuthClient({
    baseUrl: "",
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return mockResponse(200, {
        google_oauth_ready: true,
        password_enabled: true,
        registration_open: true,
        token: "same-origin-jwt",
      });
    },
  });
  const st = await client.status();
  assert.equal(st.googleReady, true);
  assert.equal(calls[0].url, "/api/auth/status");

  const logged = await client.login("sam_01", "S3cret-pass");
  assert.equal(logged.token, "same-origin-jwt");
  assert.equal(calls[1].url, "/api/auth/login");
});

test("validateIdentifier accepts valid username or email while validateUsername rejects @", () => {
  assert.equal(validateIdentifier("Sam_01"), null);
  assert.equal(validateIdentifier("Owner.Sam@Example.COM"), null);
  assert.equal(normalizeIdentifier("  Owner@Gmail.COM "), "owner@gmail.com");
  assert.equal(isValidEmail("owner@gmail.com"), true);
  assert.equal(isValidEmail("bad@email"), false);
  assert.match(validateIdentifier(""), /логин или почту/i);
  assert.match(validateIdentifier("broken@"), /почты/i);
  assert.match(validateIdentifier("ab"), /логин/i);
  assert.match(validateUsername("owner@gmail.com"), /только латинские буквы/);
});

test("password policy rejects email local part and setPassword allows optional username", async () => {
  assert.equal(passwordMeetsRequirements("OwnerSam!2026", "", "ownersam@gmail.com"), false);
  assert.equal(passwordMeetsRequirements("Strong!Pass2026", "", "ownersam@gmail.com"), true);
  assert.equal(passwordStrength("ownersam123456", "", "ownersam@gmail.com").score, 1);

  const codes = Array.from({ length: 10 }, (_, i) => `EM-${i}`);
  const { client, calls } = mockClient(() =>
    mockResponse(200, { token: "jwt-email", recovery_codes: codes })
  );
  const out = await client.setPassword(null, "Strong!Pass2026");
  assert.equal(out.token, "jwt-email");
  assert.deepEqual(JSON.parse(calls[0].init.body), { new_password: "Strong!Pass2026" });

  const emailTxt = formatRecoveryCodesText(["A-1"], "owner@gmail.com");
  assert.match(emailTxt, /Аккаунт: owner@gmail\.com/);
});

test("client.devLogin posts to /api/auth/dev-login and surfaces 404 when disabled", async () => {
  const ok = mockClient(() => mockResponse(200, { token: "dev-owner-jwt", token_type: "bearer" }));
  const res = await ok.client.devLogin();
  assert.equal(res.token, "dev-owner-jwt");
  assert.equal(ok.calls[0].url.endsWith("/api/auth/dev-login"), true);
  assert.equal(ok.calls[0].init.method, "POST");

  const off = mockClient(() => mockResponse(404, { detail: "Not Found" }));
  await assert.rejects(off.client.devLogin(), (e) => e.status === 404);
});