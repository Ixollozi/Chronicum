import assert from "node:assert/strict";
import test from "node:test";
import {
  compactClientCardPayload,
  compactPersonalProfilePayload,
  normalizePromptLine,
  normalizePromptList,
  normalizePromptText,
} from "./promptPayload.ts";

test("normalizePromptText collapses blank lines, spaces, and enforces maxChars", () => {
  const raw = "  Line   one  \r\n\r\n\r\n\r\n   Line\t\ttwo   \n\n\nLine three  ";
  assert.equal(normalizePromptText(raw), "Line one\n\nLine two\n\nLine three");
  assert.equal(normalizePromptText("a".repeat(50), 20).length, 20);
});

test("normalizePromptLine collapses all whitespace to single spaces", () => {
  assert.equal(normalizePromptLine("  Owner \n  AI   Agency  "), "Owner AI Agency");
  assert.equal(normalizePromptLine("hello world", 5), "hello");
});

test("normalizePromptList deduplicates case-insensitively and caps count & item size", () => {
  const res = normalizePromptList("AI, ai,  Next.js \n NEXT.JS\nPython,   ", {
    maxItems: 2,
    maxItemChars: 10,
  });
  assert.deepEqual(res, ["AI", "Next.js"]);
});

test("compactPersonalProfilePayload trims, deduplicates, and caps oversized profile fields", () => {
  const payload = compactPersonalProfilePayload({
    role: "  Founder   of   agency  " + "x".repeat(300),
    goalsText: Array.from({ length: 20 }, (_, i) => `Goal ${i % 15}   details`).join("\n"),
    focusesText: "AI, ai, MCP, mcp, Python",
    antiText: "Crypto\ncrypto\nSpam",
    horizon: "90d",
    priorities: "  Focus   on   B2B \n\n\n\n  " + "p".repeat(1000),
  });
  assert.equal(payload.role.length, 200);
  assert.equal(payload.goals.length, 12);
  assert.deepEqual(payload.focuses, ["AI", "MCP", "Python"]);
  assert.deepEqual(payload.anti_focuses, ["Crypto", "Spam"]);
  assert.equal(payload.current_priorities.length, 800);
  assert.ok(!payload.current_priorities.includes("\n\n\n"));
});

test("compactClientCardPayload deduplicates aliases and normalizes canon facts", () => {
  const res = compactClientCardPayload({
    aliasesText: "Acme, acme,  ACME Corp ",
    contextLine: "  Main   B2B   client  ",
    canonFacts: "Budget:  10k\r\n\r\n\r\nDeadline:   Friday  ",
  });
  assert.deepEqual(res.aliases, ["Acme", "ACME Corp"]);
  assert.equal(res.context_line, "Main B2B client");
  assert.equal(res.canon_facts, "Budget: 10k\n\nDeadline: Friday");
});
