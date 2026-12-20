import Link from "next/link";
import type { MaterialDetail } from "@/lib/api";

const WARN_LABEL: Record<string, string> = {
  conflict: "Спорит с другой карточкой",
  self_conflict: "Текст спорит сам с собой",
  disputed: "Факты опровергнуты поиском",
};

const VERDICT: Record<string, { label: string; tone: string }> = {
  confirmed: { label: "Подтверждено", tone: "text-[var(--accent)]" },
  refuted: { label: "Неверно", tone: "text-[var(--warn)]" },
  unclear: { label: "Неясно", tone: "text-[var(--muted)]" },
};

export function factWarning(status: string | null | undefined): string | null {
  return (status && WARN_LABEL[status]) || null;
}

/** ⚠ next to a title: only when there is a real reason to doubt the card */
export function FactWarnMark({ status, note }: { status?: string | null; note?: string | null }) {
  const label = factWarning(status);
  if (!label) return null;
  return (
    <span className="mr-1.5 text-[var(--warn)]" role="img" aria-label={label} title={note || label}>
      ⚠
    </span>
  );
}

/** Explanation on the card page, with links to the cards it disagrees with */
export function FactWarnPanel({ m }: { m: MaterialDetail }) {
  const label = factWarning(m.fact_check);
  if (!label) return null;
  const rows = m.fact_check === "conflict" ? m.contradictions || [] : [];
  return (
    <div className="deck-reprocess-warn" role="status">
      <p className="deck-kicker">⚠ {label}</p>
      {rows.length ? (
        <ul className="space-y-2">
          {rows.map((c) => (
            <li key={c.with} className="deck-reprocess-warn-text">
              <Link href={`/m/${c.with}`} className="text-[var(--accent)] hover:underline">
                {c.with_title || "Без названия"}
              </Link>
              {c.claim && <span className="block">{c.claim}</span>}
            </li>
          ))}
        </ul>
      ) : (
        <p className="deck-reprocess-warn-text">{m.fact_check_note}</p>
      )}
    </div>
  );
}

/** "Проверка" tab: verdict per fact and the pages found on the web */
export function FactCheckResultView({
  result,
  busy,
  disabled,
  onRecheck,
}: {
  result: NonNullable<MaterialDetail["fact_check_result"]>;
  busy: boolean;
  disabled: boolean;
  onRecheck: () => void;
}) {
  const date = new Date(result.checked_at);
  const day = Number.isNaN(date.getTime()) ? null : date.toLocaleDateString("ru-RU");
  const searched = result.mode === "search";
  return (
    <div className="deck-slide-inner">
      <p className="deck-kicker">
        {searched ? "Проверено поиском в интернете" : "Мнение Gemini без поиска"}
        {day && ` · ${day}`}
      </p>
      {!searched && (
        <p className="mb-4 text-sm leading-relaxed text-[var(--muted)]">
          Поиск сейчас не сработал, поэтому Gemini ответил по памяти. Это подсказка, а не проверка.
        </p>
      )}
      <ul className="space-y-4">
        {result.claims.map((c, i) => {
          const v = VERDICT[c.verdict] || VERDICT.unclear;
          return (
            <li key={i}>
              <span className={`text-sm ${v.tone}`}>{v.label}</span>
              <p className="deck-prose">{c.text}</p>
              {c.note && <p className="mt-0.5 text-sm text-[var(--muted)]">{c.note}</p>}
            </li>
          );
        })}
      </ul>
      {result.sources.length > 0 && (
        <div className="mt-6">
          <p className="deck-kicker">Источники</p>
          <ul className="space-y-1 text-sm">
            {result.sources.map((s) => (
              <li key={s.url}>
                <a
                  href={s.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-[var(--accent)] hover:underline"
                >
                  {s.title} ↗
                </a>
              </li>
            ))}
          </ul>
        </div>
      )}
      <button type="button" className="card-btn mt-6" disabled={disabled} onClick={onRecheck}>
        {busy ? "Проверяю…" : "Проверить заново"}
      </button>
    </div>
  );
}
