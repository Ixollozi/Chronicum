"""Deterministic intake splitter: turns multi-link / multi-item pastes into separate cards.

Every URL and every independent task/idea/rule/fragment becomes its own IntakeUnit so
Chronicum creates one card per unit instead of merging a batch into a single summary card.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal
from urllib.parse import urlsplit

from app.models import EntryKind
from app.services.storage import text_sha256, url_sha256

MAX_BATCH_ITEMS = 100

URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_CODE_PLACEHOLDER_RE = re.compile(r"<<<CHRONICUM_CODE_BLOCK_(\d+)>>>")

_DIVIDER_LINE_RE = re.compile(r"^\s*(?:-{3,}|={3,}|\*{3,}|_{3,})\s*$")
_LIST_MARKER_RE = re.compile(
    r"^\s{0,2}(?:"
    r"(?:[-*•▪▫◦–—]\s+(?:\[[ xX✓✔]?\]\s+)?)"
    r"|(?:\[[ xX✓✔]?\]\s+)"
    r"|(?:[☐☑✅⬜]\s+)"
    r"|(?:\d{1,3}[.)]\s+)"
    r")(?=\S)"
)

_TASK_PREFIX_RE = re.compile(
    r"^\s*(?:(?:/?(?:задача|task)\s+)|(?:(?:задача|task|todo|сделать)\s*[:\-–—]\s*))",
    re.I,
)
_RULE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:/?(?:правило|rule)\s+)|(?:(?:правило|rule)\s*[:\-–—]\s*))",
    re.I,
)
_KNOWLEDGE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:/?(?:знание|knowledge)\s+)|(?:(?:идея|заметка|мысль|инсайт|знание|факт|ссылка|idea|note|knowledge|insight|link)\s*[:\-–—]\s*))",
    re.I,
)
_ANY_EXPLICIT_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"/(?:задача|task|правило|rule|знание|knowledge)\s+"
    r"|(?:задача|task|todo|сделать|правило|rule|идея|заметка|мысль|инсайт|знание|факт|ссылка|idea|note|knowledge|insight|link)\s*[:\-–—]\s*"
    r")",
    re.I,
)

_BATCH_HEADER_KEYWORDS_RE = re.compile(
    r"^(?:вот\s+|держи\s+|сохрани\s+|добавь\s+|закинь\s+)?"
    r"(?:ссылк[аи]|видео|ролик[иа]?|стать[ия]|материал[ы]?|задач[аи]|дел[а]?|"
    r"иде[ия]|мысл[иь]|заметк[аи]|правил[ао]|список(?:\s+\S+)?|на\s+сегодня|на\s+завтра|"
    r"план(?:\s+на\s+\S+)?|надо\s+сделать|нужно\s+сделать|"
    r"links?|videos?|articles?|tasks?|todos?|ideas?|notes?|rules?|list|backlog)\b",
    re.I,
)
_INSTRUCTIONAL_HEADER_RE = re.compile(
    r"^(?:как\s+|инструкция\b|гайд\b|руководство\b|алгоритм\b|рецепт\b|шаги\s+по\b|пошагов\w*\b|how\s+to\b|guide\b|steps\s+to\b)",
    re.I,
)

# Explicit "keep as one card" override — skips URL/list batch splitting (AGE-66).
# Matched near the start of the paste (preamble), not deep inside body content.
_ONE_CARD_INTENT_RE = re.compile(
    r"(?:"
    r"(?:пожалуйста\s+|pls\s+|please\s+)?"
    r"(?:сделай|сохрани|добавь|закинь|запиши|держи)?\s*"
    r"(?:это\s+|вс[её]\s+|весь\s+(?:текст|список)\s+)?"
    r"(?:в\s+)?"
    r"(?:одн(?:у|ой)\s+(?:карточк\w*|заметк\w*)|одной?\s+карточк\w*)"
    r"|не\s+(?:дроби(?:ть)?|разбива(?:й|ть)|разделя(?:й|ть)|сплит(?:ить|уй)?)"
    r"|без\s+(?:дроблени\w*|разбиени\w*|сплита)"
    r"|keep\s+(?:it\s+|this\s+|everything\s+)?as\s+one(?:\s+(?:card|note|item))?"
    r"|(?:as\s+)?(?:one|a\s+single|single)\s+(?:card|note)"
    r"|don'?t\s+split|do\s+not\s+split|no\s+split(?:ting)?"
    r")",
    re.I,
)
_ONE_CARD_LINE_ONLY_RE = re.compile(
    rf"^\s*(?:[-*•]\s+)?{_ONE_CARD_INTENT_RE.pattern}\s*[.!…]?\s*$",
    re.I,
)

_URL_TRAILING_PUNCT = ".,;:!?\"'<>]}"


@dataclass(frozen=True)
class IntakeUnit:
    kind: Literal["url", "note"]
    text: str
    entry_kind: str = EntryKind.KNOWLEDGE.value


def clean_extracted_url(raw: str) -> str:
    """Trim trailing punctuation while preserving balanced parentheses in URLs."""
    url = (raw or "").strip()
    while url and url[-1] in _URL_TRAILING_PUNCT:
        url = url[:-1]
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    while url and url[-1] in _URL_TRAILING_PUNCT:
        url = url[:-1]
    return url


def is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or ("." not in host and host != "localhost"):
        return False
    return True


def _mask_code_blocks(text: str) -> tuple[str, list[str]]:
    blocks: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        idx = len(blocks)
        blocks.append(m.group(0))
        return f"<<<CHRONICUM_CODE_BLOCK_{idx}>>>"

    masked = _CODE_FENCE_RE.sub(_repl, text or "")
    return masked, blocks


def _unmask_code_blocks(text: str, blocks: list[str]) -> str:
    if not blocks or "<<<CHRONICUM_CODE_BLOCK_" not in text:
        return text

    def _repl(m: re.Match[str]) -> str:
        idx = int(m.group(1))
        return blocks[idx] if 0 <= idx < len(blocks) else m.group(0)

    return _CODE_PLACEHOLDER_RE.sub(_repl, text)


def extract_clean_urls(text: str) -> list[str]:
    """Extract unique valid http(s) URLs outside code fences, preserving order."""
    masked, _ = _mask_code_blocks(text or "")
    seen: set[str] = set()
    out: list[str] = []
    for m in URL_RE.finditer(masked):
        url = clean_extracted_url(m.group(0))
        if not url or not is_valid_http_url(url):
            continue
        key = url_sha256(url)
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def _default_entry_kind(mode: str) -> str:
    m = (mode or "auto").strip().lower()
    if m == "task":
        return EntryKind.TASK.value
    if m == "rule":
        return EntryKind.RULE.value
    return EntryKind.KNOWLEDGE.value


def _infer_prefix_entry_kind(text: str, default_kind: str, *, mode: str) -> tuple[str, str]:
    """Detect explicit task/rule/knowledge prefix on an item.

    Returns (cleaned_text, resolved_entry_kind). Strips slash prefixes like `/задача`,
    keeps human-readable labels like `Идея: ...` or strips `Задача:` only for slash forms
    so note content stays informative while entry_kind is set accurately.
    """
    raw = (text or "").strip()
    if not raw:
        return "", default_kind

    if mode in {"task", "rule"}:
        resolved = default_kind
    else:
        if _TASK_PREFIX_RE.match(raw):
            resolved = EntryKind.TASK.value
        elif _RULE_PREFIX_RE.match(raw):
            resolved = EntryKind.RULE.value
        elif _KNOWLEDGE_PREFIX_RE.match(raw):
            resolved = EntryKind.KNOWLEDGE.value
        else:
            resolved = default_kind

    # Strip slash commands (/задача, /правило, /знание) cleanly
    slash = re.match(
        r"^\s*/(?:задача|task|правило|rule|знание|knowledge)\s+",
        raw,
        re.I,
    )
    if slash:
        cleaned = raw[slash.end() :].strip()
        return cleaned or raw, resolved

    return raw, resolved


def _strip_list_marker(line: str) -> str:
    return _LIST_MARKER_RE.sub("", line, count=1).strip()


def _is_batch_header_line(text: str, *, mode: str = "auto") -> bool:
    s = (text or "").strip()
    if not s or "\n" in s:
        return False
    if len(s) > 85:
        return False
    if _ANY_EXPLICIT_PREFIX_RE.match(s):
        return False
    if _INSTRUCTIONAL_HEADER_RE.match(s):
        return False
    if _BATCH_HEADER_KEYWORDS_RE.match(s):
        return True
    if s.endswith(":") and len(s) <= 60:
        return True
    if mode in {"task", "rule"} and s.endswith(":") and len(s) <= 85:
        return True
    return False


def _is_url_label_line(text: str) -> bool:
    """Short label immediately before a URL line, e.g. 'Видео про монтаж:'."""
    s = (text or "").strip()
    if not s or "\n" in s:
        return False
    if _ANY_EXPLICIT_PREFIX_RE.match(s):
        return False
    if s.endswith(":") and len(s) <= 75:
        return True
    if _BATCH_HEADER_KEYWORDS_RE.match(s) and len(s) <= 75:
        return True
    return False


def _paragraphs_are_narrative_with_refs(paragraphs: list[str], *, mode: str) -> bool:
    """True for one article/post: multiple long prose paras + reference URLs, no task/rule items."""
    urlish = 0
    prose = 0
    for p in paragraphs:
        if _is_batch_header_line(p, mode=mode):
            continue
        if _is_url_label_line(p):
            continue
        if _ANY_EXPLICIT_PREFIX_RE.match(p):
            return False
        urls = extract_clean_urls(p)
        rem = len(_strip_urls_and_noise(p))
        if urls and rem < 80:
            urlish += 1
        elif rem >= 60:
            prose += 1
        elif urls:
            urlish += 1
    return prose >= 2 and urlish >= 1


def _strip_urls_and_noise(text: str) -> str:
    without_urls = URL_RE.sub(" ", text or "")
    without_urls = _LIST_MARKER_RE.sub(" ", without_urls)
    without_urls = re.sub(r"[\s\-–—:;,.|/\\()\[\]{}<>\"'`]+", " ", without_urls)
    return without_urls.strip()


def _meaningful_text(text: str) -> bool:
    cleaned = re.sub(r"[\s\-–—:;,.|/\\()\[\]{}<>\"'`*#•▪▫◦]+", "", text or "")
    return len(cleaned) >= 3


def _split_top_level_list(block: str, *, mode: str) -> list[str] | None:
    """Split a bulleted/numbered/checkbox list into items if it represents a batch list."""
    lines = block.splitlines()
    first_marker_idx: int | None = None
    for i, line in enumerate(lines):
        if _LIST_MARKER_RE.match(line):
            first_marker_idx = i
            break
    if first_marker_idx is None:
        return None

    prefix_lines = [ln.strip() for ln in lines[:first_marker_idx] if ln.strip()]
    if len(prefix_lines) > 1:
        return None
    if len(prefix_lines) == 1 and not _is_batch_header_line(prefix_lines[0], mode=mode):
        return None

    items: list[str] = []
    current: list[str] = []
    saw_blank_after_item = False

    for line in lines[first_marker_idx:]:
        stripped = line.strip()
        if not stripped:
            if current:
                saw_blank_after_item = True
            continue
        if _LIST_MARKER_RE.match(line):
            if current:
                items.append("\n".join(current).strip())
            current = [_strip_list_marker(line)]
            saw_blank_after_item = False
        else:
            # Non-indented text after a blank line means prose follows the list -> embedded list
            if saw_blank_after_item and not line.startswith((" ", "\t")):
                return None
            if current:
                current.append(stripped)
            else:
                return None

    if current:
        items.append("\n".join(current).strip())

    items = [it for it in items if it]
    return items if len(items) >= 2 else None


def _split_prefixed_items(block: str) -> list[str] | None:
    """Split lines/paragraphs when >=2 top-level lines start with explicit item prefixes."""
    lines = block.splitlines()
    marker_indices = [
        i for i, ln in enumerate(lines) if _ANY_EXPLICIT_PREFIX_RE.match(ln)
    ]
    if len(marker_indices) < 2:
        return None

    leading = [ln.strip() for ln in lines[: marker_indices[0]] if ln.strip()]
    if len(leading) > 1:
        return None
    if len(leading) == 1 and not _is_batch_header_line(leading[0]):
        return None

    items: list[str] = []
    current: list[str] = []
    for line in lines[marker_indices[0] :]:
        if _ANY_EXPLICIT_PREFIX_RE.match(line):
            if current:
                items.append("\n".join(current).strip())
            current = [line.strip()]
        else:
            if line.strip():
                current.append(line.strip())
    if current:
        items.append("\n".join(current).strip())
    return items if len(items) >= 2 else None


def _split_by_dividers(masked: str) -> list[str]:
    """Split text on explicit horizontal dividers (---, ===, ***, ___)."""
    chunks: list[str] = []
    current: list[str] = []
    has_divider = False
    for line in masked.splitlines():
        if _DIVIDER_LINE_RE.match(line):
            has_divider = True
            part = "\n".join(current).strip()
            if part:
                chunks.append(part)
            current = []
        else:
            current.append(line)
    tail = "\n".join(current).strip()
    if tail:
        chunks.append(tail)
    return chunks if has_divider and len(chunks) >= 2 else [masked.strip()]


def _extract_units_from_url_block(
    block: str,
    *,
    mode: str,
    default_kind: str,
    code_blocks: list[str],
    in_multi_context: bool,
) -> list[IntakeUnit]:
    """Extract URL and standalone note units from a block containing at least one URL."""
    block_urls = extract_clean_urls(block)
    if not block_urls:
        return []

    # First check if block is a structured list or explicit-prefix batch
    list_items = _split_top_level_list(block, mode=mode)
    if list_items:
        units: list[IntakeUnit] = []
        for item in list_items:
            units.extend(
                _extract_units_from_atomic_chunk(
                    item,
                    mode=mode,
                    default_kind=default_kind,
                    code_blocks=code_blocks,
                    in_multi_context=True,
                )
            )
        return units

    prefixed = _split_prefixed_items(block)
    if prefixed:
        units = []
        for item in prefixed:
            units.extend(
                _extract_units_from_atomic_chunk(
                    item,
                    mode=mode,
                    default_kind=default_kind,
                    code_blocks=code_blocks,
                    in_multi_context=True,
                )
            )
        return units

    # Split by blank lines when paragraphs look like independent link/items.
    # Cohesive TG/article prose with reference URLs must stay ONE note — otherwise each
    # paragraph becomes a junk card that later "vanishes" from the queue filter view.
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", block) if p.strip()]
    if len(paragraphs) >= 2:
        if _paragraphs_are_narrative_with_refs(paragraphs, mode=mode):
            cleaned_block, item_kind = _infer_prefix_entry_kind(block, default_kind, mode=mode)
            restored = _unmask_code_blocks(cleaned_block, code_blocks).strip()
            if _meaningful_text(restored):
                return [IntakeUnit(kind="note", text=restored, entry_kind=item_kind)]
        units = []
        for idx, para in enumerate(paragraphs):
            next_para = paragraphs[idx + 1] if idx + 1 < len(paragraphs) else ""
            if not extract_clean_urls(para) and _is_batch_header_line(para, mode=mode):
                continue
            if (
                not extract_clean_urls(para)
                and _is_url_label_line(para)
                and bool(extract_clean_urls(next_para))
            ):
                continue
            units.extend(
                _extract_units_from_url_block(
                    para,
                    mode=mode,
                    default_kind=default_kind,
                    code_blocks=code_blocks,
                    in_multi_context=True,
                )
                if extract_clean_urls(para)
                else _extract_units_from_text_block(
                    para,
                    mode=mode,
                    default_kind=default_kind,
                    code_blocks=code_blocks,
                    in_multi_context=True,
                )
            )
        return units

    # Single paragraph with >=2 URLs: walk lines so every URL becomes its own card
    # and standalone non-label text lines become separate note cards.
    if len(block_urls) >= 2:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        units = []
        for idx, line in enumerate(lines):
            line_urls = extract_clean_urls(line)
            if line_urls:
                _, line_kind = _infer_prefix_entry_kind(line, default_kind, mode=mode)
                for u in line_urls:
                    units.append(IntakeUnit(kind="url", text=u, entry_kind=line_kind))
                continue
            next_line = lines[idx + 1] if idx + 1 < len(lines) else ""
            if _is_batch_header_line(line, mode=mode):
                continue
            if _is_url_label_line(line) and bool(extract_clean_urls(next_line)):
                continue
            cleaned_line = _strip_list_marker(line) if _LIST_MARKER_RE.match(line) else line
            cleaned_line, item_kind = _infer_prefix_entry_kind(
                cleaned_line, default_kind, mode=mode
            )
            restored = _unmask_code_blocks(cleaned_line, code_blocks).strip()
            if _meaningful_text(restored):
                units.append(IntakeUnit(kind="note", text=restored, entry_kind=item_kind))
        return units

    # Single paragraph with exactly 1 URL
    url = block_urls[0]
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    remainder = _strip_urls_and_noise(block)
    cleaned_block, item_kind = _infer_prefix_entry_kind(block, default_kind, mode=mode)

    # Single cohesive prose note with an inline reference link (not a standalone URL line)
    if (
        not in_multi_context
        and len(lines) == 1
        and len(remainder) > 160
        and not block.strip().lower().startswith(("http://", "https://"))
    ):
        restored = _unmask_code_blocks(cleaned_block, code_blocks).strip()
        return [IntakeUnit(kind="note", text=restored, entry_kind=item_kind)]

    # Multi-line single paragraph with 1 URL: e.g. URL on line 1 + standalone task/note on line 2
    if len(lines) >= 2:
        url_line_indices = [i for i, ln in enumerate(lines) if extract_clean_urls(ln)]
        non_url_lines = [
            (i, ln) for i, ln in enumerate(lines) if i not in url_line_indices
        ]
        # Check whether non-URL lines are just a short caption/label for the URL
        substantive_notes: list[str] = []
        for idx, ln in non_url_lines:
            next_has_url = (idx + 1) in url_line_indices
            if _is_batch_header_line(ln, mode=mode):
                continue
            if next_has_url and _is_url_label_line(ln):
                continue
            if _ANY_EXPLICIT_PREFIX_RE.match(ln) or _LIST_MARKER_RE.match(ln) or len(ln) > 90:
                substantive_notes.append(ln)

        if substantive_notes:
            units = [IntakeUnit(kind="url", text=url, entry_kind=item_kind)]
            for ln in substantive_notes:
                cleaned_ln = _strip_list_marker(ln) if _LIST_MARKER_RE.match(ln) else ln
                cleaned_ln, ln_kind = _infer_prefix_entry_kind(
                    cleaned_ln, default_kind, mode=mode
                )
                restored = _unmask_code_blocks(cleaned_ln, code_blocks).strip()
                if _meaningful_text(restored):
                    units.append(IntakeUnit(kind="note", text=restored, entry_kind=ln_kind))
            return units

    return [IntakeUnit(kind="url", text=url, entry_kind=item_kind)]


def _extract_units_from_text_block(
    block: str,
    *,
    mode: str,
    default_kind: str,
    code_blocks: list[str],
    in_multi_context: bool,
) -> list[IntakeUnit]:
    """Extract one or more note/task/rule units from a URL-free block."""
    raw = (block or "").strip()
    if not raw:
        return []

    list_items = _split_top_level_list(raw, mode=mode)
    if list_items:
        units: list[IntakeUnit] = []
        for item in list_items:
            units.extend(
                _extract_units_from_atomic_chunk(
                    item,
                    mode=mode,
                    default_kind=default_kind,
                    code_blocks=code_blocks,
                    in_multi_context=True,
                )
            )
        return units

    prefixed = _split_prefixed_items(raw)
    if prefixed:
        units = []
        for item in prefixed:
            units.extend(
                _extract_units_from_atomic_chunk(
                    item,
                    mode=mode,
                    default_kind=default_kind,
                    code_blocks=code_blocks,
                    in_multi_context=True,
                )
            )
        return units

    # In explicit task/rule mode, blank-line paragraphs or standalone lines split into separate cards
    if mode in {"task", "rule"} and "<<<CHRONICUM_CODE_BLOCK_" not in raw:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", raw) if p.strip()]
        if len(paragraphs) >= 2:
            filtered = [
                p for i, p in enumerate(paragraphs)
                if not (i == 0 and _is_batch_header_line(p, mode=mode))
            ]
            if len(filtered) >= 2:
                units = []
                for p in filtered:
                    cleaned_p, kind_p = _infer_prefix_entry_kind(p, default_kind, mode=mode)
                    if _meaningful_text(cleaned_p):
                        units.append(IntakeUnit(kind="note", text=cleaned_p, entry_kind=kind_p))
                if units:
                    return units

        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if len(lines) >= 2 and _is_batch_header_line(lines[0], mode=mode):
            lines = lines[1:]
        if len(lines) >= 2 and all(4 <= len(ln) <= 240 for ln in lines):
            units = []
            for ln in lines:
                cleaned_ln = _strip_list_marker(ln) if _LIST_MARKER_RE.match(ln) else ln
                cleaned_ln, kind_ln = _infer_prefix_entry_kind(
                    cleaned_ln, default_kind, mode=mode
                )
                if _meaningful_text(cleaned_ln):
                    units.append(IntakeUnit(kind="note", text=cleaned_ln, entry_kind=kind_ln))
            if len(units) >= 2:
                return units

    cleaned, item_kind = _infer_prefix_entry_kind(raw, default_kind, mode=mode)
    restored = _unmask_code_blocks(cleaned, code_blocks).strip()
    if not restored:
        return []
    if in_multi_context and not _meaningful_text(restored):
        return []
    return [IntakeUnit(kind="note", text=restored, entry_kind=item_kind)]


def _extract_units_from_atomic_chunk(
    chunk: str,
    *,
    mode: str,
    default_kind: str,
    code_blocks: list[str],
    in_multi_context: bool,
) -> list[IntakeUnit]:
    raw = (chunk or "").strip()
    if not raw:
        return []
    if extract_clean_urls(raw):
        return _extract_units_from_url_block(
            raw,
            mode=mode,
            default_kind=default_kind,
            code_blocks=code_blocks,
            in_multi_context=in_multi_context,
        )
    return _extract_units_from_text_block(
        raw,
        mode=mode,
        default_kind=default_kind,
        code_blocks=code_blocks,
        in_multi_context=in_multi_context,
    )


def _dedupe_units(units: list[IntakeUnit]) -> list[IntakeUnit]:
    seen_urls: set[str] = set()
    seen_notes: set[str] = set()
    out: list[IntakeUnit] = []
    for u in units:
        if u.kind == "url":
            key = url_sha256(u.text)
            if key in seen_urls:
                continue
            seen_urls.add(key)
        else:
            key = text_sha256(f"{u.entry_kind}:{u.text}")
            if key in seen_notes:
                continue
            seen_notes.add(key)
        out.append(u)
        if len(out) >= MAX_BATCH_ITEMS:
            break
    return out


def _preamble_window(text: str, *, max_lines: int = 4, max_chars: int = 320) -> str:
    """First few non-empty lines / chars where one-card directives usually live."""
    lines: list[str] = []
    for ln in (text or "").splitlines():
        if not ln.strip():
            if lines:
                break
            continue
        lines.append(ln.strip())
        if len(lines) >= max_lines:
            break
    window = "\n".join(lines)
    return window[:max_chars]


def has_one_card_intent(text: str) -> bool:
    """True when the user explicitly asks to keep the paste as a single card/note."""
    preamble = _preamble_window(text)
    if not preamble:
        return False
    if _ONE_CARD_INTENT_RE.search(preamble):
        return True
    # Allow a dedicated directive line slightly later (still near the top)
    for ln in (text or "").splitlines()[:8]:
        if _ONE_CARD_LINE_ONLY_RE.match(ln):
            return True
    return False


def _strip_one_card_intent(text: str) -> str:
    """Remove the one-card directive so it does not pollute the saved note body."""
    raw = text or ""
    lines = raw.splitlines()
    out: list[str] = []
    stripped_once = False
    for i, ln in enumerate(lines):
        if not stripped_once and _ONE_CARD_LINE_ONLY_RE.match(ln):
            stripped_once = True
            continue
        if not stripped_once and i < 4 and _ONE_CARD_INTENT_RE.search(ln):
            cleaned = _ONE_CARD_INTENT_RE.sub("", ln, count=1)
            cleaned = re.sub(r"\s*[—–\-:|]\s*$", "", cleaned).strip(" \t,;.")
            cleaned = re.sub(r"^\s*[—–\-:|]\s*", "", cleaned).strip()
            stripped_once = True
            if cleaned:
                out.append(cleaned)
            continue
        out.append(ln)

    result = "\n".join(out).strip()
    # Collapse leading blank lines left after stripping a header directive
    return result or raw.strip()


def split_intake_items(text: str, *, mode: str = "auto") -> list[IntakeUnit]:
    """Split user input into one or more independent IntakeUnits (URLs and/or notes/tasks/rules)."""
    raw = (text or "").strip()
    if not raw:
        return []

    default_kind = _default_entry_kind(mode)

    # Explicit override: whole paste stays one note (no URL-line / list batch split).
    if has_one_card_intent(raw):
        kept = _strip_one_card_intent(raw)
        cleaned, item_kind = _infer_prefix_entry_kind(kept, default_kind, mode=mode)
        return [IntakeUnit(kind="note", text=cleaned or kept or raw, entry_kind=item_kind)]

    masked, code_blocks = _mask_code_blocks(raw)
    divider_blocks = _split_by_dividers(masked)
    has_dividers = len(divider_blocks) >= 2

    units: list[IntakeUnit] = []
    for block in divider_blocks:
        units.extend(
            _extract_units_from_atomic_chunk(
                block,
                mode=mode,
                default_kind=default_kind,
                code_blocks=code_blocks,
                in_multi_context=has_dividers,
            )
        )

    deduped = _dedupe_units(units)
    if deduped:
        return deduped

    # Fallback: keep original text as a single note card so nothing is silently dropped
    cleaned, item_kind = _infer_prefix_entry_kind(raw, default_kind, mode=mode)
    return [IntakeUnit(kind="note", text=cleaned or raw, entry_kind=item_kind)]


def is_multi_item_batch(text: str, *, mode: str = "auto") -> bool:
    return len(split_intake_items(text, mode=mode)) > 1
