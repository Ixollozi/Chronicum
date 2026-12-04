"use client";

import { useEffect, useMemo, useState, type ComponentProps } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkBreaks from "remark-breaks";
import type { Components } from "react-markdown";
import { sanitizeExternalUrl, sanitizeImageUrl } from "@/lib/security";

type RehypePlugins = NonNullable<ComponentProps<typeof ReactMarkdown>["rehypePlugins"]>;
type RehypePlugin = RehypePlugins[number];

function normalizeMd(text: string): string {
  return text.replace(/\r\n/g, "\n").trim();
}

const components: Components = {
  a: ({ href, children }) => {
    const safeHref = sanitizeExternalUrl(href, { allowMailto: true });
    if (!safeHref) {
      return <span>{children}</span>;
    }
    return (
      <a href={safeHref} target="_blank" rel="noopener noreferrer">
        {children}
      </a>
    );
  },
  img: ({ src, alt }) => {
    const safeSrc = sanitizeImageUrl(typeof src === "string" ? src : null);
    if (!safeSrc) return null;
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img src={safeSrc} alt={alt ?? ""} loading="lazy" decoding="async" referrerPolicy="no-referrer" />
    );
  },
  pre: ({ children }) => <pre className="rich-pre">{children}</pre>,
  code: ({ className, children, ...props }) => {
    const isBlock = Boolean(className?.includes("language-") || className?.includes("hljs"));
    if (isBlock) {
      return (
        <code className={className} {...props}>
          {children}
        </code>
      );
    }
    return (
      <code className="rich-inline-code" {...props}>
        {children}
      </code>
    );
  },
};

let cachedRehypeHighlight: RehypePlugin | null = null;

export function RichText({
  text,
  className = "",
}: {
  text: string | null | undefined;
  className?: string;
}) {
  const md = useMemo(() => (text ? normalizeMd(text) : ""), [text]);
  const hasCodeFence = useMemo(() => /```/.test(md), [md]);
  const [highlightPlugin, setHighlightPlugin] = useState<RehypePlugin | null>(
    () => (hasCodeFence ? cachedRehypeHighlight : null)
  );

  useEffect(() => {
    if (!hasCodeFence) return;
    if (cachedRehypeHighlight) {
      setHighlightPlugin(() => cachedRehypeHighlight);
      return;
    }
    let cancelled = false;
    void import("rehype-highlight")
      .then((mod) => {
        cachedRehypeHighlight = mod.default;
        if (!cancelled) setHighlightPlugin(() => mod.default);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [hasCodeFence]);

  const rehypePlugins = useMemo<RehypePlugins>(
    () => (hasCodeFence && highlightPlugin ? [highlightPlugin] : []),
    [hasCodeFence, highlightPlugin]
  );

  if (!md) return null;

  return (
    <div className={`rich-text ${className}`.trim()}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkBreaks]}
        rehypePlugins={rehypePlugins}
        urlTransform={(url) => sanitizeExternalUrl(url, { allowMailto: true }) ?? ""}
        components={components}
      >
        {md}
      </ReactMarkdown>
    </div>
  );
}
