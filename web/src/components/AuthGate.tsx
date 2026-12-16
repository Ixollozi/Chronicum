"use client";

import { useEffect, useId, useState } from "react";
import { BrandMark } from "@/components/BrandMark";
import { PasswordField } from "@/components/PasswordField";
import { RecoveryCodesPanel } from "@/components/RecoveryCodesPanel";
import { apiBaseUrl, authClient, googleLoginUrl, setToken, verifyToken } from "@/lib/api";
import {
  AuthFlowError,
  authErrorMessage,
  normalizeUsername,
  passwordMeetsRequirements,
  validateIdentifier,
  validateUsername,
  type AuthContext,
} from "@/lib/authFlow";

export type GateStatus = {
  phase: "loading" | "ready" | "unreachable";
  googleReady: boolean;
  passwordEnabled: boolean;
  registrationOpen: boolean;
  devAutoLogin?: boolean;
};

type View = "login" | "register" | "reset" | "recovery";

function GoogleMark() {
  return (
    <svg width="18" height="18" viewBox="0 0 48 48" aria-hidden>
      <path
        fill="#FFC107"
        d="M43.6 20.5H42V20H24v8h11.3C33.7 32.7 29.3 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3 0 5.8 1.1 7.9 3l5.7-5.7C34.2 6.1 29.4 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.5-.4-3.5z"
      />
      <path
        fill="#FF3D00"
        d="M6.3 14.7l6.6 4.8C14.7 16 19 13 24 13c3 0 5.8 1.1 7.9 3l5.7-5.7C34.2 6.1 29.4 4 24 4 16.3 4 9.6 8.3 6.3 14.7z"
      />
      <path
        fill="#4CAF50"
        d="M24 44c5.2 0 10-2 13.6-5.2l-6.3-5.3C29.3 35.1 26.8 36 24 36c-5.3 0-9.7-3.3-11.3-8l-6.5 5C9.5 39.6 16.2 44 24 44z"
      />
      <path
        fill="#1976D2"
        d="M43.6 20.5H42V20H24v8h11.3c-1.1 3.1-3.6 5.5-6.7 6.8l.1.1 6.3 5.3C38.1 37.5 44 32 44 24c0-1.3-.1-2.5-.4-3.5z"
      />
    </svg>
  );
}

export function AuthGate({
  status,
  externalError,
  onAuthed,
}: {
  status: GateStatus;
  externalError: string | null;
  onAuthed: () => void;
}) {
  const uid = useId();
  const [view, setView] = useState<View>("login");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [recoveryCode, setRecoveryCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [cooldown, setCooldown] = useState(0);

  const [pending, setPending] = useState<{ token: string; codes: string[]; username: string } | null>(null);
  const [adminOpen, setAdminOpen] = useState(false);
  const [adminToken, setAdminToken] = useState("");

  const showPassword = status.passwordEnabled;
  const showGoogle = status.phase !== "loading" ? status.googleReady || status.phase === "unreachable" : true;
  const canRegister = showPassword && status.registrationOpen;
  const activeView: View =
    view === "register" && !canRegister ? "login" : showPassword || view === "recovery" ? view : "login";
  const adminVisible = adminOpen || (!showPassword && !showGoogle);

  useEffect(() => {
    if (cooldown <= 0) return;
    const t = window.setTimeout(() => setCooldown((c) => Math.max(0, c - 1)), 1000);
    return () => window.clearTimeout(t);
  }, [cooldown]);

  function switchView(next: View) {
    setView(next);
    setError(null);
    setNotice(null);
    setPassword("");
    setConfirm("");
    setRecoveryCode("");
  }

  async function run(context: AuthContext, action: () => Promise<void>) {
    if (busy || cooldown > 0) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await action();
    } catch (e) {
      const err = e instanceof AuthFlowError ? e : new AuthFlowError("unknown", "");
      setError(authErrorMessage(err, context));
      if (err.retryAfterSec) setCooldown(err.retryAfterSec);
    } finally {
      setBusy(false);
    }
  }

  function finish(token: string) {
    setToken(token);
    setPending(null);
    setPassword("");
    setConfirm("");
    onAuthed();
  }

  function onLogin(e: React.FormEvent) {
    e.preventDefault();
    const idError = validateIdentifier(username);
    if (idError) {
      setError(idError);
      return;
    }
    if (!password) {
      setError("Введите пароль.");
      return;
    }
    void run("login", async () => {
      const out = await authClient.login(username, password);
      finish(out.token);
    });
  }

  function onRegister(e: React.FormEvent) {
    e.preventDefault();
    const nameError = validateUsername(username);
    if (nameError) return setError(nameError);
    if (!passwordMeetsRequirements(password, username)) {
      return setError("Пароль не соответствует требованиям — они указаны под полем.");
    }
    if (password !== confirm) return setError("Пароли не совпадают.");
    void run("register", async () => {
      const out = await authClient.register(username, password);
      if (out.recoveryCodes.length === 0) {
        finish(out.token);
        return;
      }
      setPending({ token: out.token, codes: out.recoveryCodes, username: normalizeUsername(username) });
      setPassword("");
      setConfirm("");
      setView("recovery");
    });
  }

  function onReset(e: React.FormEvent) {
    e.preventDefault();
    const idError = validateIdentifier(username);
    if (idError) return setError(idError);
    if (!recoveryCode.trim()) {
      return setError("Укажите код восстановления.");
    }
    const resetEmail = username.includes("@") ? username : "";
    const resetLogin = username.includes("@") ? "" : username;
    if (!passwordMeetsRequirements(password, resetLogin, resetEmail)) {
      return setError("Новый пароль не соответствует требованиям — они указаны под полем.");
    }
    if (password !== confirm) return setError("Пароли не совпадают.");
    void run("reset", async () => {
      await authClient.resetPassword(username, recoveryCode, password);
      setView("login");
      setPassword("");
      setConfirm("");
      setRecoveryCode("");
      setNotice("Пароль изменён. Войдите с новым паролем.");
    });
  }

  async function onAdminLogin(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    const candidate = adminToken.trim();
    if (!candidate) {
      setError("Введите API-токен (PAT или WEB_API_TOKEN).");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await verifyToken(candidate);
      setAdminToken("");
      finish(candidate);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Не удалось проверить токен");
    } finally {
      setBusy(false);
    }
  }

  const banner = error || externalError;
  const waitSuffix = cooldown > 0 ? ` (${cooldown} с)` : "";
  const stackClass = "auth-gate-stack auth-gate-stack--form";

  if (activeView === "recovery" && pending) {
    return (
      <main className="auth-gate">
        <div className="auth-gate-glow" aria-hidden="true" />
        <div className={stackClass}>
          <BrandMark size={48} className="auth-gate-mark" priority />
          <p className="auth-gate-kicker animate-fade">Шаг 2 из 2</p>
          <h1 className="auth-gate-title auth-gate-title--sm animate-rise">Коды восстановления</h1>
          <p className="auth-gate-lede animate-rise">
            Они показываются только сейчас и больше нигде не отобразятся. Каждый код работает один раз
            и поможет сбросить пароль, если вы его забудете.
          </p>

          <RecoveryCodesPanel
            codes={pending.codes}
            username={pending.username}
            onContinue={() => finish(pending.token)}
          />
        </div>
      </main>
    );
  }

  const lede = !showPassword
    ? "Войдите через Google — архив привязан к вашему аккаунту."
    : activeView === "register"
      ? "Создайте аккаунт с уникальным логином и паролем."
      : activeView === "reset"
        ? "Введите логин или почту, один из кодов восстановления и новый пароль."
        : "Войдите по логину, почте и паролю или через Google.";

  return (
    <main className="auth-gate">
      <div className="auth-gate-glow" aria-hidden="true" />
      <div className={stackClass}>
        <BrandMark size={52} className="auth-gate-mark" priority />
        <p className="auth-gate-kicker animate-fade">Personal knowledge</p>
        <h1 className="auth-gate-title animate-rise">Chronicum</h1>
        <p className="auth-gate-lede animate-rise" style={{ animationDelay: "80ms" }}>
          {lede}
        </p>

        <div className="auth-gate-actions animate-rise" style={{ animationDelay: "140ms" }}>
          {showPassword && activeView !== "reset" && canRegister && (
            <div className="auth-tabs" role="tablist" aria-label="Вход или регистрация">
              {(["login", "register"] as const).map((v) => (
                <button
                  key={v}
                  type="button"
                  role="tab"
                  id={`${uid}-tab-${v}`}
                  aria-selected={activeView === v}
                  aria-controls={`${uid}-panel`}
                  className="auth-tab"
                  data-active={activeView === v}
                  onClick={() => switchView(v)}
                >
                  {v === "login" ? "Вход" : "Регистрация"}
                </button>
              ))}
            </div>
          )}

          {showPassword && activeView === "login" && (
            <form
              id={`${uid}-panel`}
              className="auth-form"
              onSubmit={onLogin}
              noValidate
              aria-labelledby={canRegister ? `${uid}-tab-login` : undefined}
              aria-label={canRegister ? undefined : "Вход"}
            >
              <div className="auth-field">
                <label htmlFor={`${uid}-user`} className="auth-label">
                  Логин или почта
                </label>
                <input
                  id={`${uid}-user`}
                  name="username"
                  className="auth-input"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  disabled={busy}
                />
              </div>
              <PasswordField
                id={`${uid}-pass`}
                label="Пароль"
                value={password}
                onChange={setPassword}
                autoComplete="current-password"
                disabled={busy}
              />
              <button type="submit" className="auth-submit" disabled={busy || cooldown > 0}>
                {busy ? "Входим…" : `Войти${waitSuffix}`}
              </button>
              <button type="button" className="auth-link" onClick={() => switchView("reset")}>
                Забыл пароль
              </button>
            </form>
          )}

          {showPassword && activeView === "register" && (
            <form
              id={`${uid}-panel`}
              className="auth-form"
              onSubmit={onRegister}
              noValidate
              aria-labelledby={`${uid}-tab-register`}
            >
              <div className="auth-field">
                <label htmlFor={`${uid}-user`} className="auth-label">
                  Логин
                </label>
                <input
                  id={`${uid}-user`}
                  name="username"
                  className="auth-input"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  disabled={busy}
                  aria-describedby={`${uid}-user-hint`}
                />
                <p id={`${uid}-user-hint`} className="auth-field-hint">
                  3–32 символа: латинские буквы, цифры, точка, дефис, подчёркивание. Регистр не важен, логин должен быть уникальным.
                </p>
              </div>
              <PasswordField
                id={`${uid}-pass`}
                label="Пароль"
                value={password}
                onChange={setPassword}
                autoComplete="new-password"
                showMeter
                username={username}
                disabled={busy}
              />
              <PasswordField
                id={`${uid}-confirm`}
                name="confirm-password"
                label="Повторите пароль"
                value={confirm}
                onChange={setConfirm}
                autoComplete="new-password"
                disabled={busy}
                invalid={confirm.length > 0 && confirm !== password}
              />
              {confirm.length > 0 && confirm !== password && (
                <p className="auth-field-hint auth-field-hint--bad" role="status">
                  Пароли пока не совпадают.
                </p>
              )}
              <button type="submit" className="auth-submit" disabled={busy || cooldown > 0}>
                {busy ? "Создаём аккаунт…" : `Создать аккаунт${waitSuffix}`}
              </button>
            </form>
          )}

          {showPassword && activeView === "reset" && (
            <form className="auth-form" onSubmit={onReset} noValidate aria-label="Сброс пароля">
              <div className="auth-field">
                <label htmlFor={`${uid}-user`} className="auth-label">
                  Логин или почта
                </label>
                <input
                  id={`${uid}-user`}
                  name="username"
                  className="auth-input"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  disabled={busy}
                />
              </div>
              <div className="auth-field">
                <label htmlFor={`${uid}-code`} className="auth-label">
                  Код восстановления
                </label>
                <input
                  id={`${uid}-code`}
                  name="recovery-code"
                  className="auth-input auth-input--mono"
                  value={recoveryCode}
                  onChange={(e) => setRecoveryCode(e.target.value)}
                  autoComplete="one-time-code"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  disabled={busy}
                />
              </div>
              <PasswordField
                id={`${uid}-pass`}
                label="Новый пароль"
                value={password}
                onChange={setPassword}
                autoComplete="new-password"
                showMeter
                username={username.includes("@") ? "" : username}
                email={username.includes("@") ? username : ""}
                disabled={busy}
              />
              <PasswordField
                id={`${uid}-confirm`}
                name="confirm-password"
                label="Повторите новый пароль"
                value={confirm}
                onChange={setConfirm}
                autoComplete="new-password"
                disabled={busy}
                invalid={confirm.length > 0 && confirm !== password}
              />
              <button type="submit" className="auth-submit" disabled={busy || cooldown > 0}>
                {busy ? "Сбрасываем…" : `Сбросить пароль${waitSuffix}`}
              </button>
              <button type="button" className="auth-link" onClick={() => switchView("login")}>
                Назад ко входу
              </button>
            </form>
          )}

          {notice && (
            <p className="auth-notice" role="status">
              {notice}
            </p>
          )}
          {banner && (
            <p className="auth-error" role="alert">
              {banner}
            </p>
          )}

          {showPassword && showGoogle && <div className="auth-divider">или</div>}

          {showGoogle && (
            <a
              href={googleLoginUrl()}
              aria-disabled={status.phase === "loading"}
              onClick={(e) => {
                if (status.phase === "loading") e.preventDefault();
              }}
              className="auth-gate-google"
            >
              <GoogleMark />
              Войти через Google
            </a>
          )}

          {status.phase === "unreachable" && (
            <p className="auth-gate-hint" role="status">
              Не удалось проверить статус API ({apiBaseUrl()}). Если вход не работает, проверьте
              доступность сервера.
            </p>
          )}

          {!adminVisible && (
            <button type="button" className="auth-link auth-link--quiet" onClick={() => setAdminOpen(true)}>
              Вход для администратора (API-токен)
            </button>
          )}

          {adminVisible && (
            <form className="auth-form auth-form--admin" onSubmit={onAdminLogin} noValidate aria-label="Вход по API-токену">
              <PasswordField
                id={`${uid}-admin`}
                name="api-token"
                label="API-токен (PAT или WEB_API_TOKEN)"
                value={adminToken}
                onChange={setAdminToken}
                autoComplete="current-password"
                disabled={busy}
              />
              <button type="submit" className="auth-secondary" disabled={busy}>
                {busy ? "Проверяю…" : "Войти по токену"}
              </button>
            </form>
          )}
        </div>

        <p className="auth-gate-about animate-fade" style={{ animationDelay: "220ms" }}>
          Chronicum — персональная база знаний. Сохраняйте видео, статьи и заметки, ищите по ним и
          подключайте свою базу, скиллы и правила к Claude, ChatGPT, Gemini и Cursor по одной ссылке MCP.
        </p>
      </div>
    </main>
  );
}
