"use client";

import type { MaterialLink } from "@/lib/api";
import { sanitizeExternalUrl } from "@/lib/security";

const SOURCE_LABEL: Record<string, string> = {
  speech: "Речь",
  ocr: "Экран",
  llm: "ИИ",
  brand: "Бренд",
};

function hostLabel(url: string): string {
  try {
    const u = new URL(url);
    return u.hostname.replace(/^www\./, "") + (u.pathname !== "/" ? u.pathname : "");
  } catch {
    return url;
  }
}

export function LinksPanel({ links }: { links: MaterialLink[] }) {
  const safeLinks = links
    .map((link) => ({ link, safeUrl: sanitizeExternalUrl(link.url) }))
    .filter((entry): entry is { link: MaterialLink; safeUrl: string } => Boolean(entry.safeUrl));

  if (!safeLinks.length) return null;

  return (
    <ul className="deck-links">
      {safeLinks.map(({ link, safeUrl }, i) => {
        const title = (link.title || "").trim() || hostLabel(safeUrl);
        const source = (link.source || "").toLowerCase();
        const chip = SOURCE_LABEL[source] || (source ? source : "");
        return (
          <li key={`${safeUrl}-${i}`} style={{ animationDelay: `${i * 40}ms` }}>
            <a
              href={safeUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="deck-link-card"
            >
              <span className="deck-link-title">{title}</span>
              <span className="deck-link-url">{safeUrl}</span>
            </a>
            {chip ? <span className="deck-link-source">{chip}</span> : null}
          </li>
        );
      })}
    </ul>
  );
}
