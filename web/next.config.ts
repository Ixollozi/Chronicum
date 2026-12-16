import type { NextConfig } from "next";
import { buildSecurityHeaders, resolveInternalApiUrl } from "./src/lib/security";

const isProd = process.env.NODE_ENV === "production";
const apiInternalUrl = resolveInternalApiUrl(
  process.env.API_INTERNAL_URL,
  process.env.NEXT_PUBLIC_API_URL
);
const securityHeaders = buildSecurityHeaders({
  isProd,
  apiUrl: process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8010",
  siteUrl: process.env.NEXT_PUBLIC_SITE_URL || "",
  forceHsts: process.env.ENABLE_HSTS === "true",
});

const nextConfig: NextConfig = {
  poweredByHeader: false,
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${apiInternalUrl}/api/:path*`,
      },
      {
        source: "/health",
        destination: `${apiInternalUrl}/health`,
      },
      // OAuth discovery for MCP clients ("one link" connect): served by the API.
      {
        source: "/.well-known/oauth-protected-resource/:path*",
        destination: `${apiInternalUrl}/.well-known/oauth-protected-resource/:path*`,
      },
      {
        source: "/.well-known/oauth-protected-resource",
        destination: `${apiInternalUrl}/.well-known/oauth-protected-resource`,
      },
      {
        source: "/.well-known/oauth-authorization-server/:path*",
        destination: `${apiInternalUrl}/.well-known/oauth-authorization-server/:path*`,
      },
      {
        source: "/.well-known/oauth-authorization-server",
        destination: `${apiInternalUrl}/.well-known/oauth-authorization-server`,
      },
      {
        source: "/.well-known/openid-configuration",
        destination: `${apiInternalUrl}/.well-known/openid-configuration`,
      },
    ];
  },
  async headers() {
    return [
      {
        source: "/(.*)",
        headers: securityHeaders,
      },
    ];
  },
};

export default nextConfig;
