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
