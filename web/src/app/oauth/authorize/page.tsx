"use client";

import { Suspense, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "next/navigation";
import { BrandMark } from "@/components/BrandMark";
import { client, type OAuthAuthorizeParams } from "@/lib/api";

const PARAM_KEYS = [
  "client_id",
  "redirect_uri",
  "response_type",
  "code_challenge",
  "code_challenge_method",
  "state",
  "resource",
  "scope",
] as const;

function ConsentScreen() {
  const search = useSearchParams();
  const params = useMemo<OAuthAuthorizeParams>(() => {
    const out: Record<string, string> = {};
    for (const key of PARAM_KEYS) {
      const v = search.get(key);
      if (v !== null) out[key] = v;
    }
    return out as unknown as OAuthAuthorizeParams;
  }, [search]);

  const [clientName, setClientName] = useState<string | null>(null);
  const [redirectHost, setRedirectHost] = useState<string>("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<"allow" | "deny" | null>(null);
  const [done, setDone] = useState(false);

  useEffect(() => {
    if (!params.client_id || !params.redirect_uri) {
      setError("В ссылке нет client_id или redirect_uri. Начните подключение заново из приложения.");
      return;
    }
    let cancelled = false;
    client
      .oauthCheck(params)
      .then((info) => {
        if (cancelled) return;
        setClientName(info.client_name);
        setRedirectHost(info.redirect_host);
        if (info.error) setError(info.error.error_description);
      })
      .catch((e: Error) => {
        if (!cancelled) setError(e.message || "Не удалось проверить приложение");
      });
    return () => {
      cancelled = true;
    };
  }, [params]);

  const decide = async (approve: boolean) => {
    setBusy(approve ? "allow" : "deny");
    setError(null);
    try {
      const res = await client.oauthAuthorize({ ...params, approve });
      setDone(true);
      window.location.assign(res.redirect_to);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось выдать доступ");
      setBusy(null);
    }
  };

  const ready = clientName !== null && !error;

  return (
    <main className="auth-gate">
      <div className="auth-gate-glow" aria-hidden="true" />
      <div className="auth-gate-stack auth-gate-stack--form">
        <BrandMark size={48} className="auth-gate-mark" priority />
        <p className="auth-gate-kicker animate-fade">Подключение MCP</p>
        <h1 className="auth-gate-title auth-gate-title--sm animate-rise">
          {clientName ? `${clientName} просит доступ` : "Проверяю приложение…"}
        </h1>
        {ready && (
          <p className="auth-gate-lede animate-rise">
            Приложение получит доступ к вашей базе Chronicum: поиск, карточки, заметки, клиенты, скиллы и
            правила. После разрешения вы вернётесь на <strong>{redirectHost}</strong>. Доступ можно отозвать в
            Настройках → Аккаунт.
          </p>
        )}
        <div className="auth-gate-actions animate-rise">
          {ready && !done && (
            <div className="auth-form">
              <button
                type="button"
                className="auth-submit"
                disabled={busy !== null}
                onClick={() => void decide(true)}
              >
                {busy === "allow" ? "Выдаю доступ…" : "Разрешить"}
              </button>
              <button
                type="button"
                className="auth-link"
                disabled={busy !== null}
                onClick={() => void decide(false)}
              >
                Отказать
              </button>
            </div>
          )}
          {done && (
            <p className="auth-notice" role="status">
              Готово, возвращаю в приложение…
            </p>
          )}
          {error && (
            <p className="auth-error" role="alert">
              {error}
            </p>
          )}
        </div>
      </div>
    </main>
  );
}

export default function OAuthAuthorizePage() {
  return (
    <Suspense fallback={null}>
      <ConsentScreen />
    </Suspense>
  );
}
