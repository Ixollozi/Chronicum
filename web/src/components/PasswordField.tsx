"use client";

import { useState } from "react";
import { passwordRequirements, passwordStrength } from "@/lib/authFlow";

type Variant = "auth" | "settings";

function EyeIcon({ off }: { off: boolean }) {
  return (
    <svg
      width="18"
      height="18"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
    >
      <path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z" />
      <circle cx="12" cy="12" r="2.8" />
      {off && <path d="M4 4l16 16" />}
    </svg>
  );
}

export function PasswordMeter({
  password,
  username = "",
  email = "",
}: {
  password: string;
  username?: string;
  email?: string;
}) {
  const strength = passwordStrength(password, username, email);
  const reqs = passwordRequirements(password, username, email);
  return (
    <div className="auth-meter" aria-live="polite">
      <div className="auth-meter-row">
        <div
          className="auth-meter-bar"
          role="meter"
          aria-label="Надёжность пароля"
          aria-valuemin={0}
          aria-valuemax={4}
          aria-valuenow={strength.score}
          aria-valuetext={strength.label || "Пароль не введён"}
          data-score={strength.score}
        >
          {[1, 2, 3, 4].map((i) => (
            <span key={i} data-on={strength.score >= i} />
          ))}
        </div>
        <span className="auth-meter-label">{strength.label || "Надёжность"}</span>
      </div>
      <ul className="auth-reqs">
        {reqs.map((r) => (
          <li key={r.id} data-met={r.met}>
            <span aria-hidden="true">{r.met ? "✓" : "○"}</span>
            {r.label}
            <span className="sr-only">{r.met ? " — выполнено" : " — не выполнено"}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function PasswordField({
  id,
  label,
  value,
  onChange,
  autoComplete,
  name = "password",
  variant = "auth",
  showMeter = false,
  username = "",
  email = "",
  disabled = false,
  invalid = false,
  describedBy,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (v: string) => void;
  autoComplete: "current-password" | "new-password";
  name?: string;
  variant?: Variant;
  showMeter?: boolean;
  username?: string;
  email?: string;
  disabled?: boolean;
  invalid?: boolean;
  describedBy?: string;
}) {
  const [visible, setVisible] = useState(false);
  const inputClass = variant === "auth" ? "auth-input" : "settings-input";

  return (
    <div className={variant === "auth" ? "auth-field" : "settings-field"}>
      <label htmlFor={id} className={variant === "auth" ? "auth-label" : "settings-field-label"}>
        {label}
      </label>
      <div className="auth-input-wrap">
        <input
          id={id}
          name={name}
          type={visible ? "text" : "password"}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          autoComplete={autoComplete}
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck={false}
          disabled={disabled}
          aria-invalid={invalid || undefined}
          aria-describedby={describedBy}
          className={`${inputClass} auth-input-padded`}
        />
        <button
          type="button"
          className="auth-eye"
          onClick={() => setVisible((v) => !v)}
          aria-label={visible ? "Скрыть пароль" : "Показать пароль"}
          aria-pressed={visible}
          tabIndex={0}
        >
          <EyeIcon off={visible} />
        </button>
      </div>
      {showMeter && <PasswordMeter password={value} username={username} email={email} />}
    </div>
  );
}
