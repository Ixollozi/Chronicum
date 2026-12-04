export interface PromptPersonalProfile {
  role: string;
  goals: string[];
  focuses: string[];
  anti_focuses: string[];
  horizon: string;
  current_priorities: string;
}

export interface CompactListOptions {
  maxItems?: number;
  maxItemChars?: number;
}

/**
 * Normalize multi-line text destined for LLM prompts:
 * unify line endings, strip per-line trailing spaces, collapse excess blank lines and spaces,
 * and cap total length.
 */
export function normalizePromptText(text: string, maxChars?: number): string {
  const unified = (text || "").replace(/\r\n?/g, "\n");
  const cleanedLines: string[] = [];
  let blankRun = 0;

  for (const rawLine of unified.split("\n")) {
    const line = rawLine.replace(/[ \t]+/g, " ").trim();
    if (!line) {
      blankRun += 1;
      if (blankRun <= 1 && cleanedLines.length > 0) {
        cleanedLines.push("");
      }
      continue;
    }
    blankRun = 0;
    cleanedLines.push(line);
  }

  let out = cleanedLines.join("\n").trim();
  if (typeof maxChars === "number" && maxChars > 0 && out.length > maxChars) {
    out = out.slice(0, maxChars).trimEnd();
  }
  return out;
}

/**
 * Normalize single-line text destined for LLM prompts.
 */
export function normalizePromptLine(text: string, maxChars?: number): string {
  let out = (text || "").replace(/\s+/g, " ").trim();
  if (typeof maxChars === "number" && maxChars > 0 && out.length > maxChars) {
    out = out.slice(0, maxChars).trimEnd();
  }
  return out;
}

/**
 * Split, normalize whitespace, deduplicate (case-insensitive), and cap a list of prompt items.
 */
export function normalizePromptList(
  input: string | string[],
  opts: CompactListOptions = {}
): string[] {
  const maxItems = opts.maxItems ?? 20;
  const maxItemChars = opts.maxItemChars ?? 120;
  const rawItems = Array.isArray(input)
    ? input
    : (input || "").replace(/\r/g, "\n").split(/[\n,]+/);

  const out: string[] = [];
  const seen = new Set<string>();
  for (const raw of rawItems) {
    const clean = normalizePromptLine(String(raw ?? ""), maxItemChars);
    if (!clean) continue;
    const key = clean.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(clean);
    if (out.length >= maxItems) break;
  }
  return out;
}

/**
 * Compact PersonalProfile payload sent to PATCH /api/settings (injected into every analyze_material prompt).
 */
export function compactPersonalProfilePayload(input: {
  role: string;
  goalsText: string;
  focusesText: string;
  antiText: string;
  horizon: string;
  priorities: string;
}): PromptPersonalProfile {
  return {
    role: normalizePromptLine(input.role, 200),
    goals: normalizePromptList(input.goalsText, { maxItems: 12, maxItemChars: 140 }),
    focuses: normalizePromptList(input.focusesText, { maxItems: 20, maxItemChars: 80 }),
    anti_focuses: normalizePromptList(input.antiText, { maxItems: 15, maxItemChars: 80 }),
    horizon: input.horizon || "90d",
    current_priorities: normalizePromptText(input.priorities, 800),
  };
}

/**
 * Compact client card fields sent to PATCH /api/clients/{id} (injected into client summary folding prompts).
 */
export function compactClientCardPayload(input: {
  aliasesText: string;
  contextLine: string;
  canonFacts: string;
}): {
  aliases: string[];
  context_line: string;
  canon_facts: string;
} {
  return {
    aliases: normalizePromptList(input.aliasesText, { maxItems: 15, maxItemChars: 80 }),
    context_line: normalizePromptLine(input.contextLine, 400),
    canon_facts: normalizePromptText(input.canonFacts, 3000),
  };
}
