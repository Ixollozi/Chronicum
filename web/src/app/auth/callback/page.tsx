"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { BrandMark } from "@/components/BrandMark";
import { getToken, googleLoginUrl, setToken } from "@/lib/api";
import { formatOAuthError, sanitizeInternalRedirect } from "@/lib/security";

export default function AuthCallbackPage() {
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);
  const lastOutcome = useRef<"none" | "token" | "error">("none");

  useEffect(() => {
    const processLocation = () => {
      const hash = typeof window !== "undefined" ? window.location.hash.replace(/^#/, "") : "";
      const hashParams = new URLSearchParams(hash);
      const searchParams =
        typeof window !== "undefined"
          ? new URLSearchParams(window.location.search)
          : new URLSearchParams();

      const token = hashParams.get("token");
      const err = hashParams.get("error") || searchParams.get("error");
      const nextPath = sanitizeInternalRedirect(
        hashParams.get("next") || searchParams.get("next"),
        "/archive"
      );

      if (err) {
        lastOutcome.current = "error";
        window.history.replaceState(null, "", "/auth/callback");
        setError(formatOAuthError(err));
        return;
      }

      if (token) {
        lastOutcome.current = "token";
        setError(null);
        setToken(token);
        window.history.replaceState(null, "", "/auth/callback");
        router.replace(nextPath);
        return;
      }

      // Already processed in Strict Mode / effect re-run after URL fragment was stripped
      if (lastOutcome.current === "error") return;
      if (lastOutcome.current === "token" || getToken()) {
        router.replace(nextPath);
        return;
      }

      lastOutcome.current = "error";
      setError("Нет токена в ответе Google. Попробуйте войти через Google ещё раз.");
    };

    processLocation();
    window.addEventListener("hashchange", processLocation);
    return () => window.removeEventListener("hashchange", processLocation);
  }, [router]);

  return (
    <main className="relative z-10 mx-auto flex min-h-[100dvh] max-w-lg flex-col items-center justify-center gap-4 px-6 text-center">
      <BrandMark size={48} className="animate-fade rounded-2xl" priority />
      {error ? (
        <>
          <p className="text-sm text-[var(--danger,#e05d5d)]" role="alert">
            {error}
          </p>
          <a href={googleLoginUrl()} className="auth-gate-google">
            Попробовать снова через Google
          </a>
          <Link
            href="/"
            className="text-xs text-[var(--muted)] underline underline-offset-4 hover:text-[var(--ink)]"
          >
            Назад ко входу
          </Link>
        </>
      ) : (
        <p className="text-sm text-[var(--muted)] animate-fade">Входим через Google…</p>
      )}
    </main>
  );
}
