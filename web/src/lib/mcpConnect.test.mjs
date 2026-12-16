import test from "node:test";
import assert from "node:assert/strict";
import {
  claudeCodeCommand,
  geminiCliCommand,
  mcpConnectUrl,
  cursorMcpInstallLink,
  mcpHttpConfig,
  mcpHttpUrl,
  resolveMcpOrigin,
  vscodeMcpInstallLink,
  vscodeMcpJsonSnippet,
} from "./mcpConnect.ts";

test("mcpHttpUrl always ends with /mcp/ and never doubles slashes", () => {
  assert.equal(mcpHttpUrl("https://chronicum.example.com"), "https://chronicum.example.com/mcp/");
  assert.equal(mcpHttpUrl("https://chronicum.example.com/"), "https://chronicum.example.com/mcp/");
  assert.equal(mcpHttpUrl("https://chronicum.example.com///"), "https://chronicum.example.com/mcp/");
  assert.equal(mcpHttpUrl("https://chronicum.example.com/mcp"), "https://chronicum.example.com/mcp/");
  assert.equal(mcpHttpUrl("https://chronicum.example.com/mcp/"), "https://chronicum.example.com/mcp/");
  assert.equal(mcpHttpUrl("http://127.0.0.1:8010"), "http://127.0.0.1:8010/mcp/");
});

test("resolveMcpOrigin keeps the public production domain untouched", () => {
  assert.equal(resolveMcpOrigin("https://chronicum.example.com"), "https://chronicum.example.com");
  assert.equal(resolveMcpOrigin("https://chronicum.example.com/"), "https://chronicum.example.com");
  assert.equal(resolveMcpOrigin("https://chronicum.example.com:8443/"), "https://chronicum.example.com:8443");
  assert.equal(resolveMcpOrigin("https://chronicum.example.com/base/"), "https://chronicum.example.com/base");
});

test("resolveMcpOrigin rewrites only a literal localhost host", () => {
  assert.equal(resolveMcpOrigin("http://localhost:8010"), "http://127.0.0.1:8010");
  assert.equal(resolveMcpOrigin("http://LOCALHOST:8010/"), "http://127.0.0.1:8010");
  assert.equal(resolveMcpOrigin("https://localhost.example.com"), "https://localhost.example.com");
  assert.equal(resolveMcpOrigin("https://my-localhost-app.example.com"), "https://my-localhost-app.example.com");
  assert.equal(resolveMcpOrigin("https://example.com/localhost"), "https://example.com/localhost");
});

test("resolveMcpOrigin falls back to browser origin on a real domain, else local dev API", () => {
  assert.equal(resolveMcpOrigin("", "https://chronicum.example.com"), "https://chronicum.example.com");
  assert.equal(resolveMcpOrigin(undefined, "https://chronicum.example.com/settings"), "https://chronicum.example.com");
  assert.equal(resolveMcpOrigin(undefined, "http://localhost:3000"), "http://127.0.0.1:8010");
  assert.equal(resolveMcpOrigin(undefined, "http://127.0.0.1:3000"), "http://127.0.0.1:8010");
  assert.equal(resolveMcpOrigin(undefined, null), "http://127.0.0.1:8010");
  assert.equal(resolveMcpOrigin("javascript:alert(1)", null), "http://127.0.0.1:8010");
  assert.equal(resolveMcpOrigin("not a url", undefined), "http://127.0.0.1:8010");
});

test("all client snippets use the /mcp/ endpoint on the given origin", () => {
  const origin = "https://chronicum.example.com";
  const url = "https://chronicum.example.com/mcp/";
  assert.deepEqual(mcpHttpConfig("chr_x", origin), { url, headers: { Authorization: "Bearer chr_x" } });
  assert.deepEqual(mcpHttpConfig("", origin), { url, headers: {} });
  assert.equal(mcpConnectUrl(origin), "https://chronicum.example.com/mcp");
  assert.equal(
    geminiCliCommand(origin),
    "gemini mcp add --scope user --transport http chronicum https://chronicum.example.com/mcp",
  );
  assert.equal(claudeCodeCommand("", origin), "claude mcp add --transport http chronicum https://chronicum.example.com/mcp");
  assert.equal(JSON.parse(vscodeMcpJsonSnippet("chr_x", origin)).servers.chronicum.url, url);
  assert.match(claudeCodeCommand("chr_x", origin), /chronicum https:\/\/chronicum\.example\.com\/mcp\/ --header/);

  const cursor = cursorMcpInstallLink("chr_x", origin);
  const b64 = decodeURIComponent(cursor.split("config=")[1]);
  assert.equal(JSON.parse(Buffer.from(b64, "base64").toString("utf8")).url, url);

  const vs = vscodeMcpInstallLink("chr_x", origin);
  assert.equal(JSON.parse(decodeURIComponent(vs.split("mcp/install?")[1])).url, url);
});
