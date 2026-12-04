"use client";

import { useId, useState } from "react";
import { PasswordField } from "@/components/PasswordField";
import { RecoveryCodesPanel } from "@/components/RecoveryCodesPanel";
import { authClient, setToken } from "@/lib/api";
import {
  AuthFlowError,
  authErrorMessage,
  normalizeUsername,
  passwordMeetsRequirements,
  validateUsername,
} from "@/lib/authFlow";

type Mode = "change" | "set";

export function ChangePasswordCard({
  username,
  email,
  hasPassword,
  onPasswordSet,
}: {
  username?: string | null;
  email?: string | null;
  hasPassword?: boolean;
  onPasswordSet?: () => void;
}) {
  const uid = useId();
  const [mode, setMode] = useState<Mode>(hasPassword === false ? "set" : "change");
  const [open, setOpen] = useState(false);
  const [login, setLogin] = useState(username ?? "");
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);
  const [codes, setCodes] = useState<{ list: string[]; username: string } | null>(null);

  const isSet = mode === "set";
  const linkedEmail = (email || "").trim();
  const effectiveLogin = isSet ? login : username || "";

  function reset() {
    setOldPassword("");
    setNewPassword("");
    setConfirm("");
    setError(null);
  }

  async function onSubmitChange(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setFlash(null);
    if (!oldPassword) return setError("Введите текущий пароль.");
    if (!passwordMeetsRequirements(newPassword, username || "", linkedEmail)) {
      return setError("Новый пароль не соответствует требованиям — они указаны под полем.");
    }
    if (newPassword === oldPassword) return setError("Новый пароль должен отличаться от текущего.");
    if (newPassword !== confirm) return setError("Пароли не совпадают.");

    setBusy(true);
    setError(null);
    try {
      const rotated = await authClient.changePassword(oldPassword, newPassword);
      if (rotated) setToken(rotated.token);
      reset();
      setOpen(false);
      setFlash("Пароль изменён.");
    } catch (err) {
      const flow = err instanceof AuthFlowError ? err : new AuthFlowError("unknown", "");
      if (flow.code === "password_not_set") {
        reset();
        setMode("set");
        setError(authErrorMessage(flow, "change"));
      } else {
        setError(authErrorMessage(flow, "change"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function onSubmitSet(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setFlash(null);
    const trimmedLogin = login.trim();
    if (trimmedLogin || !linkedEmail) {
      const nameError = validateUsername(trimmedLogin);
      if (nameError) return setError(nameError);
    }
    if (!passwordMeetsRequirements(newPassword, trimmedLogin, linkedEmail)) {
      return setError("Пароль не соответствует требованиям — они указаны под полем.");
    }
    if (newPassword !== confirm) return setError("Пароли не совпадают.");

    setBusy(true);
    setError(null);
    try {
      const out = await authClient.setPassword(trimmedLogin || null, newPassword);
      // The previous JWT is dead after this call, so swap the stored token right away;
      // the codes stay in component state and are shown once.
      setToken(out.token);
      const label = trimmedLogin ? normalizeUsername(trimmedLogin) : linkedEmail;
      reset();
      if (out.recoveryCodes.length > 0) {
        setCodes({ list: out.recoveryCodes, username: label });
      } else {
        finishSet();
      }
    } catch (err) {
      const flow = err instanceof AuthFlowError ? err : new AuthFlowError("unknown", "");
      if (flow.code === "password_already_set") {
        reset();
        setMode("change");
      }
      setError(authErrorMessage(flow, "set"));
    } finally {
      setBusy(false);
    }
  }

  function finishSet() {
    setCodes(null);
    setMode("change");
    setOpen(false);
    setFlash(
      linkedEmail
        ? `Пароль задан. Теперь можно входить по почте ${linkedEmail} и паролю, даже если Google недоступен.`
        : "Пароль задан. Теперь можно входить по логину и паролю."
    );
    onPasswordSet?.();
  }

  if (codes) {
    return (
      <div className="settings-pwd settings-pwd--codes">
        <p className="settings-field-label" style={{ margin: 0 }}>
          Коды восстановления
        </p>
        <p className="settings-field-help" style={{ margin: "0.2rem 0 0.9rem" }}>
          Они показываются только сейчас и больше нигде не отобразятся. Каждый код работает один раз и
          поможет сбросить пароль, если вы его забудете.
        </p>
        <div className="settings-pwd-codes">
          <RecoveryCodesPanel codes={codes.list} username={codes.username} onContinue={finishSet} />
        </div>
      </div>
    );
  }

  return (
    <div className="settings-pwd">
      <div className="settings-pwd-head">
        <div>
          <p className="settings-field-label" style={{ margin: 0 }}>
            {isSet ? "Резервный вход по почте и паролю" : "Пароль"}
          </p>
          <p className="settings-field-help" style={{ margin: "0.2rem 0 0" }}>
            {flash ??
              (isSet
                ? linkedEmail
                  ? `Привязанная почта: ${linkedEmail}. После установки пароля вы сможете входить по этой почте и паролю, даже если Google недоступен.`
                  : "Сейчас вход только через Google. Задайте логин и пароль, чтобы входить и без него."
                : "Смените пароль, если он мог попасть в чужие руки.")}
          </p>
        </div>
        <button
          type="button"
          className="settings-btn"
          aria-expanded={open}
          aria-controls={`${uid}-form`}
          onClick={() => {
            setOpen((v) => !v);
            setFlash(null);
            reset();
          }}
        >
          {open ? "Отмена" : isSet ? "Задать пароль" : "Сменить пароль"}
        </button>
      </div>

      {error && !open && (
        <p className="settings-alert" role="alert" style={{ marginTop: "0.8rem" }}>
          {error}
        </p>
      )}

      {open && (
        <form
          id={`${uid}-form`}
          className="settings-pwd-form"
          onSubmit={isSet ? onSubmitSet : onSubmitChange}
          noValidate
        >
          {isSet ? (
            <>
              {linkedEmail && (
                <div className="settings-field">
                  <span className="settings-field-label">Почта для входа</span>
                  <p className="settings-field-help" style={{ margin: "0.25rem 0 0" }}>
                    <strong>{linkedEmail}</strong> — после установки пароля можно входить по этой почте и паролю, даже если Google не работает.
                  </p>
                </div>
              )}
              <div className="settings-field">
                <label htmlFor={`${uid}-login`} className="settings-field-label">
                  {linkedEmail ? "Логин (необязательно)" : "Логин"}
                </label>
                <input
                  id={`${uid}-login`}
                  name="username"
                  type="text"
                  className="settings-input"
                  value={login}
                  onChange={(e) => setLogin(e.target.value)}
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  disabled={busy}
                  aria-describedby={`${uid}-login-hint`}
                />
                <p id={`${uid}-login-hint`} className="settings-field-help" style={{ margin: "0.35rem 0 0" }}>
                  {linkedEmail
                    ? "Можно оставить пустым — вход сработает по почте. Если укажете: 3–32 символа (латиница, цифры, . _ -)."
                    : "3–32 символа: латинские буквы, цифры, точка, дефис, подчёркивание. Регистр не важен."}
                </p>
              </div>
            </>
          ) : username || linkedEmail ? (
            <input
              type="text"
              name="username"
              value={username || linkedEmail}
              autoComplete="username"
              readOnly
              hidden
              aria-hidden="true"
              tabIndex={-1}
            />
          ) : null}

          {!isSet && (
            <PasswordField
              id={`${uid}-old`}
              name="old-password"
              variant="settings"
              label="Текущий пароль"
              value={oldPassword}
              onChange={setOldPassword}
              autoComplete="current-password"
              disabled={busy}
            />
          )}
          <PasswordField
            id={`${uid}-new`}
            name="new-password"
            variant="settings"
            label={isSet ? "Пароль" : "Новый пароль"}
            value={newPassword}
            onChange={setNewPassword}
            autoComplete="new-password"
            showMeter
            username={effectiveLogin}
            email={linkedEmail}
            disabled={busy}
          />
          <PasswordField
            id={`${uid}-confirm`}
            name="confirm-password"
            variant="settings"
            label={isSet ? "Повторите пароль" : "Повторите новый пароль"}
            value={confirm}
            onChange={setConfirm}
            autoComplete="new-password"
            disabled={busy}
            invalid={confirm.length > 0 && confirm !== newPassword}
          />
          {error && (
            <p className="settings-alert" role="alert">
              {error}
            </p>
          )}
          <div>
            <button type="submit" className="settings-btn primary" disabled={busy}>
              {busy ? "Сохраняем…" : isSet ? "Задать пароль" : "Сохранить пароль"}
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
