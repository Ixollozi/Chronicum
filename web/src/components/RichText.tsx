"use client";

import { useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkBreaks from "remark-breaks";
import rehypeHighlight from "rehype-highlight";
import type { Components } from "react-markdown";
import { sanitizeExternalUrl, sanitizeImageUrl } from "@/lib/security";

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
      <img src={safeSrc} alt={alt ?? ""} loading="lazy" referrerPolicy="no-referrer" />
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

export function RichText({
  text,
  className = "",
}: {
  text: string | null | undefined;
  className?: string;
}) {
  const md = useMemo(() => (text ? normalizeMd(text) : ""), [text]);
  if (!md) return null;

  return (
    <div className={`rich-text ${className}`.trim()}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkBreaks]}
        rehypePlugins={[rehypeHighlight]}
        urlTransform={(url) => sanitizeExternalUrl(url, { allowMailto: true }) ?? ""}
        components={components}
      >
        {md}
      </ReactMarkdown>
    </div>
  );
}
