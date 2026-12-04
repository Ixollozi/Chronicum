"use client";

import { useEffect, useState } from "react";
import { formatRecoveryCodesText } from "@/lib/authFlow";

async function copyToClipboard(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch {
      return false;
    }
  }
}

/**
 * One-time recovery codes: copy / download / "I saved them" gate.
 * Codes live only in component state — never in storage or logs.
 */
export function RecoveryCodesPanel({
  codes,
  username,
  onContinue,
  continueLabel = "Продолжить",
}: {
  codes: string[];
  username: string;
  onContinue: () => void;
  continueLabel?: string;
}) {
  const [saved, setSaved] = useState(false);
  const [copyState, setCopyState] = useState<"idle" | "done" | "failed">("idle");

  useEffect(() => {
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, []);

  async function onCopy() {
    const ok = await copyToClipboard(formatRecoveryCodesText(codes, username));
    setCopyState(ok ? "done" : "failed");
  }

  function onDownload() {
    const blob = new Blob([formatRecoveryCodesText(codes, username)], {
      type: "text/plain;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "chronicum-recovery-codes.txt";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  return (
    <>
      <div className="auth-codes animate-rise" aria-label="Коды восстановления">
        <ol className="auth-codes-grid">
          {codes.map((c, i) => (
            <li key={`${i}-${c}`}>
              <span aria-hidden="true">{String(i + 1).padStart(2, "0")}</span>
              <code>{c}</code>
            </li>
          ))}
        </ol>
      </div>

      <div className="auth-code-actions">
        <button type="button" className="auth-secondary" onClick={onCopy}>
          {copyState === "done" ? "Скопировано" : "Скопировать"}
        </button>
        <button type="button" className="auth-secondary" onClick={onDownload}>
          Скачать .txt
        </button>
      </div>
      {copyState === "failed" && (
        <p className="auth-gate-hint" role="status">
          Не удалось скопировать автоматически — выделите коды и скопируйте вручную либо скачайте файл.
        </p>
      )}

      <label className="auth-check">
        <input type="checkbox" checked={saved} onChange={(e) => setSaved(e.target.checked)} />
        <span>Я сохранил(а) коды восстановления</span>
      </label>

      <button type="button" className="auth-submit" disabled={!saved} onClick={onContinue}>
        {continueLabel}
      </button>
      <p className="auth-gate-hint">Не закрывайте страницу, пока не сохраните коды.</p>
    </>
  );
}
