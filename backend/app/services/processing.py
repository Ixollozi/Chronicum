from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai import analyze_material
from app.config import PROJECT_ROOT, get_settings
from app.logging_setup import get_logger
from app.models import (
    Material,
    MaterialTag,
    ProcessingProgress,
    ProcessingStage,
    ProcessingStatus,
    TagStatus,
)
from app.pipelines import extract_text_for_material
from app.services.key_pool import any_provider_ready, get_app_settings
from app.services.resources import (
    harvest_resources,
    merge_card_resources,
    normalize_brand_names,
)

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Post-LLM validation: tools, tags, and summary (zero extra LLM calls)
# ---------------------------------------------------------------------------

_WORD_SEQ_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9._+#-]*")
_PAREN_NOTE_RE = re.compile(r"\s*\([^)]{2,60}\)\s*$")
_FKEY_RE = re.compile(r"^F\d{1,2}$", re.I)

_ALLOWED_TECH_SHORT = frozenset({
    "ai", "js", "ts", "os", "ui", "ux", "db", "3d", "2d", "vr", "ar", "ml", "dl",
    "vs", "ci", "cd", "qa", "pr", "io", "go", "c#", "c+", "v2", "v3", "r1", "o1",
    "o3", "s3", "tv", "hd", "4k", "8k", "pm", "hr", "bi", "tg", "vk", "yt", "ig",
    "r", "c", "uv", "jq", "gh", "pg",
})

_TECH_PRODUCT_WORDS = frozenset({
    "ai", "code", "studio", "pro", "labs", "bot", "app", "cloud", "flow", "search",
    "reach", "effects", "premiere", "motion", "fonts", "drive", "maps", "docs",
    "sheets", "forms", "analytics", "console", "lens", "pinpoint", "browser",
    "server", "engine", "editor", "maker", "builder", "kit", "hub", "desk", "base",
    "craft", "notes", "mail", "chat", "meet", "pay", "shop", "store", "video",
    "audio", "voice", "image", "photo", "design", "style", "ui", "ux", "cli",
    "api", "sdk", "mcp", "rag", "llm", "gpt", "sql", "git", "web", "net", "dev",
    "ops", "os", "db", "js", "ts", "py", "script", "graph", "space", "works",
    "forge", "wave", "core", "max", "plus", "ultra", "mini", "flash", "opus",
    "sonnet", "haiku", "astra", "omni", "tube", "gram", "book", "tok", "ads",
    "cloud", "agent", "agents", "skill", "skills", "claude", "gemini", "cursor",
    "github", "google", "adobe", "apple", "meta", "microsoft", "amazon", "openai",
    "anthropic", "python", "react", "next", "node", "docker", "linux", "blender",
    "godot", "figma", "canva", "capcut", "telegram", "notion", "obsidian",
})

_UI_CHROME_TOOL_RE = re.compile(
    r"\b(?:disclosure|notification|cookie\s+settings?|functional\s+cookies?|"
    r"additional\s+information|bookmarks?\s+develop|export\s+chat|enable\s+features|"
    r"forward\s+copy|privacy\s+policy|terms\s+of\s+service|manage\s+cookies|"
    r"customize\s+(?:ideas\s+)?design|settings?\s+manage|examples?\s+explore|"
    r"experience\s+starts|control\s+history|footer\s+apply|changelog\s+library)\b",
    re.I,
)

_JOB_TITLE_TOOL_RE = re.compile(
    r"^(?:(?:senior|junior|lead|head\s+of|vp|chief|application|software|firmware|"
    r"embedded|marketing|sales|growth|product|content|crypto|angel|business|account)\s+)*"
    r"(?:lead|founder|co-?founder|ceo|cto|cmo|cfo|manager|engineer|developer|"
    r"designer|creator|investor|analyst|architect|executive|director|recruiter|specialist)$",
    re.I,
)

_ROLE_PREFIX_RE = re.compile(
    r"^(?:(?:growth|founder|co-?founder|vp(?:\s+sales)?|head(?:\s+of\s+\w+)?|"
    r"ceo|cto|cmo|lead|senior|junior|marketing|sales|author|автор|тгк|канал)\s+)+",
    re.I,
)

_KNOWN_ASR_GARBAGE_TOOLS = frozenset({
    "eleven laps", "sed cl", "clod", "synx ai", "claug", "clauf", "clude",
    "al agen", "auqio edtl", "contont croator", "code revigwer", "angal imvestor",
    "angel imvestor", "digial learing", "acedurned ui", "be3 meha", "bk ro",
    "ei pt", "ei va", "ae ps",
})

_ALLOWED_ALNUM_TOKEN_RE = re.compile(
    r"^(?:"
    r"gpt-?\d+[a-z]?|llama-?\d+(?:\.\d+)?|qwen-?\d+(?:\.\d+)?|"
    r"html5|css3|web3|2d|3d|4k|8k|n8n|k8s|i18n|l10n|oauth2|http[23]|h26[45]|"
    r"ec2|s3|v\d+(?:\.\d+)?|r1|o[134](?:-mini)?|es\d{1,4}|mp[34]|b2[bc]|"
    r"m[1-4](?:\s*(?:pro|max|ultra))?|ios\d*|sqlite3|pg\d+|c\d+|"
    r"\d+(?:\.\d+){0,2}[+k]?|1080p|720p|9:16"
    r")$",
    re.I,
)

_COMMON_FIRST_NAMES = frozenset({
    # Common Western / international first names
    "sarah", "sara", "marcus", "diego", "priya", "emil", "emilia", "diana", "john",
    "alex", "alexander", "david", "michael", "james", "daniel", "chris", "mark",
    "paul", "kevin", "brian", "andrew", "ryan", "sam", "samuel", "emma", "olivia",
    "sophia", "sofia", "liam", "noah", "lucas", "mateo", "carlos", "luis", "laura",
    "julia", "claire", "rachel", "hannah", "jessica", "ashley", "megan", "jason",
    "justin", "eric", "adam", "tom", "thomas", "ben", "benjamin", "jack", "luke",
    "nick", "matt", "matthew", "jake", "tim", "greg", "peter", "robert", "william",
    "richard", "charles", "joseph", "anthony", "steven", "kenneth", "george",
    "edward", "ronald", "jeffrey", "frank", "scott", "stephen", "patrick", "henry",
    "carl", "arthur", "roger", "juan", "jonathan", "keith", "eugene", "mason",
    "philip", "louis", "alice", "grace", "chloe", "zoe", "maya", "nina", "lisa",
    "amy", "karen", "nancy", "helen", "sandra", "carol", "michelle", "stephanie",
    "rebecca", "cynthia", "angela", "nicole", "samantha", "katherine", "christine",
    "catherine", "victoria", "natalie", "amanda", "melissa", "heather", "julie",
    "kelly", "lauren", "andrea", "isabella", "charlotte", "amelia", "elizabeth",
    "mila", "ella", "camila", "nora", "lily", "eleanor", "stella", "leah", "lucy",
    "caroline", "jane", "anna", "maria", "elena", "olga",
    # Common Russian / CIS first names (Latin + Cyrillic)
    "ivan", "dmitry", "sergey", "andrey", "maxim", "denis", "igor", "valentin",
    "roman", "artem", "vlad", "nikita", "pavel", "oleg", "anton", "mikhail",
    "kirill", "viktor", "alexey", "konstantin", "boris", "vadim", "vitaly",
    "ilya", "leonid", "ruslan", "timur", "damir", "amir", "natalia", "marina",
    "irina", "svetlana", "tatiana", "ekaterina", "anastasia", "daria", "polina",
    "ksenia", "alina", "kristina", "yulia", "oksana",
    "иван", "дмитрий", "сергей", "андрей", "максим", "денис", "игорь", "валентин",
    "роман", "артем", "артём", "влад", "владислав", "никита", "павел", "олег",
    "антон", "михаил", "кирилл", "виктор", "алексей", "александр", "константин",
    "борис", "вадим", "виталий", "илья", "леонид", "руслан", "тимур", "дамир",
    "анна", "мария", "елена", "ольга", "наталья", "марина", "ирина", "светлана",
    "татьяна", "екатерина", "анастасия", "дарья", "полина", "ксения", "алина",
    "кристина", "юлия", "оксана", "виктория", "диана", "эмиль", "эмилия",
})

_RU_SURNAME_SUFFIX_RE = re.compile(
    r"(?:ов|ев|ин|ова|ева|ина|ский|ская|цкий|цкая|енко|чук|юк|вич)$",
    re.I,
)


def _norm_basic(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").replace("ё", "е").replace("Ё", "Е")
    return re.sub(r"\s+", " ", s.lower()).strip()


_TS_LINE_RE = re.compile(r"^\[(?:\d{1,3}:\d{2}(?:\.\d+)?)\]\s*")


def _raw_segments_for_matching(raw_text: str) -> list[str]:
    """Split raw_text into matching segments: merge consecutive timed-speech lines, keep plain newlines separate."""
    segments: list[str] = []
    timed_buf: list[str] = []

    def _flush() -> None:
        if timed_buf:
            segments.append(_norm_basic(" ".join(timed_buf)))
            timed_buf.clear()

    for line in (raw_text or "").splitlines():
        s = line.strip()
        if not s:
            _flush()
            continue
        if _TS_LINE_RE.match(s):
            timed_buf.append(_TS_LINE_RE.sub("", s))
        else:
            _flush()
            segments.append(_norm_basic(s))
    _flush()
    return [seg for seg in segments if seg]


def _text_matches_raw(candidate: str, raw_text: str | None, *, threshold: float = 0.85) -> bool:
    """True if candidate matches a raw_text segment verbatim or via contiguous-window fuzzy ratio >= threshold."""
    cand = _norm_basic(candidate)
    if not cand or not (raw_text or "").strip():
        return False

    segments = _raw_segments_for_matching(raw_text or "")
    if not segments:
        return False

    # Fast exact check within a single segment (prevents fusing unrelated lines like "React\nCodearia Frontend")
    if len(cand) <= 3:
        pat = re.compile(rf"(?<![a-zа-я0-9]){re.escape(cand)}(?![a-zа-я0-9])")
        if any(pat.search(seg) for seg in segments):
            return True
    elif any(cand in seg for seg in segments):
        return True

    cand_compact = re.sub(r"[\s._-]+", "", cand)
    cand_words = [w.strip("._+#-") for w in _WORD_SEQ_RE.findall(cand) if w.strip("._+#-")]
    if not cand_words:
        return False

    k = len(cand_words)
    cand_joined = " ".join(cand_words)
    cand_len = len(cand_joined)
    min_w = max(1, k - 1)
    max_w = k + 1

    for seg in segments:
        raw_words = [w.strip("._+#-") for w in _WORD_SEQ_RE.findall(seg) if w.strip("._+#-")]
        n_raw = len(raw_words)
        if not n_raw:
            continue
        for w_size in range(min_w, max_w + 1):
            if w_size > n_raw:
                continue
            for i in range(n_raw - w_size + 1):
                window_words = raw_words[i : i + w_size]
                if len(cand_compact) >= 5 and "".join(window_words) == cand_compact:
                    return True
                # Only run fuzzy matching on same-word-count windows (prevents "Extra Foo Bar" matching "Foo Bar")
                if w_size != k:
                    continue
                window_str = " ".join(window_words)
                w_len = len(window_str)
                if (2 * min(cand_len, w_len)) / max(1, cand_len + w_len) < threshold:
                    continue
                if difflib.SequenceMatcher(None, cand_joined, window_str).ratio() >= threshold:
                    return True
    return False


def _is_person_name_tool(name: str, raw_text: str | None = None) -> bool:
    """Detect «Имя Фамилия», «Role Имя Фамилия», and standalone job titles."""
    cleaned = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name or "")).strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if _JOB_TITLE_TOOL_RE.match(low):
        return True

    # Strip leading role words (e.g. "Growth Marcus Webb", "Founder Diego Ruiz")
    stripped = _ROLE_PREFIX_RE.sub("", cleaned).strip()
    had_role_prefix = stripped.lower() != low and bool(stripped)
    tokens = stripped.split()

    if len(tokens) == 2 and all(re.fullmatch(r"[A-ZА-ЯЁ][a-zа-яё]{1,18}", t) for t in tokens):
        t0, t1 = tokens[0].lower(), tokens[1].lower()
        if t0 not in _TECH_PRODUCT_WORDS and t1 not in _TECH_PRODUCT_WORDS:
            if t0 in _COMMON_FIRST_NAMES or t1 in _COMMON_FIRST_NAMES:
                return True
            if had_role_prefix:
                return True
            if _RU_SURNAME_SUFFIX_RE.search(t1) or _RU_SURNAME_SUFFIX_RE.search(t0):
                return True

    # Contextual person signal in raw_text (e.g. "Priya Anand — Founder", "Тгк Денисов Валентин")
    if raw_text and len(tokens) == 2:
        esc = re.escape(stripped)
        if re.search(
            rf"{esc}\s*[—–\-:|]\s*(?:head\s+of|vp\b|founder|co-?founder|ceo|cto|cmo|marketing|sales|growth|engineer|designer|manager|lead|developer|director)",
            raw_text,
            re.I,
        ):
            return True
        if re.search(rf"(?:меня\s+зовут|автор[:\s]+|тгк\s+){esc}\b", raw_text, re.I):
            return True
    return False


def _is_asr_or_ocr_garbage_tool(name: str) -> bool:
    """Reject ASR mishearings, OCR gibberish, keyboard F-keys, and UI chrome labels."""
    cleaned = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name or "")).strip()
    if not cleaned or len(cleaned) < 2:
        return True
    low = cleaned.lower()
    if low in _KNOWN_ASR_GARBAGE_TOOLS:
        return True
    if _UI_CHROME_TOOL_RE.search(cleaned):
        return True

    toks = cleaned.split()
    # Keyboard F-key clusters (F2 F3 F4, ClauG F4 F5 F6)
    if sum(1 for t in toks if _FKEY_RE.match(t)) >= 2:
        return True

    # Multi-word tool containing suspicious 2-char non-tech uppercase/mixed stub (Sed CL, BK Ro, Ei PT)
    if len(toks) >= 2:
        for t in toks:
            tl = t.lower()
            if len(t) == 2 and t.isalpha() and tl not in _ALLOWED_TECH_SHORT and (t.isupper() or (t[0].isupper() and t[1].islower() and len(toks) == 2 and len(toks[0]) <= 3)):
                if tl not in {"vs", "ai", "go", "js", "ts", "ui", "ux", "os", "db", "io", "ml", "dl", "vr", "ar", "ci", "cd", "pr", "qa", "tg", "vk", "yt", "ig", "cc", "by", "my", "to", "in", "on", "of", "no"}:
                    return True

    for t in toks:
        if _ALLOWED_ALNUM_TOKEN_RE.match(t):
            continue
        # Garbled mixed letter-digit-letter noise (G5T6, C17CTA, PA36OP, A03000, CO5X, I1A, BE3)
        if re.search(r"[A-Za-z]\d+[A-Za-z]", t) or re.search(r"^[A-Z]{1,3}\d{2,}[A-Z0-9]*$", t):
            return True
        if re.fullmatch(r"[A-Z]{2}\d", t):
            return True
        # Weird trailing single uppercase OCR artifact (ClauG, SInX, AUQIO) or 3+ case flips (EdTL, LearIng)
        if re.fullmatch(r"[A-Z][a-z]{2,}[A-Z]", t) and t.lower() not in {"openai", "fastai"}:
            return True
        if len(t) >= 4 and re.search(r"[a-z][A-Z][a-z][A-Z]", t):
            return True
    return False


def validate_card_tools(
    tools: list[str] | None,
    raw_text: str | None,
    *,
    canon: dict | None = None,
    fuzzy_threshold: float = 0.85,
) -> list[str]:
    """Post-LLM tools validator: exact/fuzzy >=0.85 in raw_text, no people names, no ASR/OCR garbage."""
    if not tools:
        return []
    banned = {str(b).strip().lower() for b in ((canon or {}).get("banned_tools") or []) if str(b).strip()}
    raw_norm = _norm_basic(raw_text or "")
    has_raw = len(raw_norm) >= 10

    kept: list[str] = []
    seen_keys: set[str] = set()
    for item in tools:
        cleaned = _PAREN_NOTE_RE.sub("", unicodedata.normalize("NFKC", str(item or ""))).strip(" .,:;\"'«»")
        cleaned = re.sub(r"\s+", " ", cleaned)
        if not cleaned or len(cleaned) < 2 or cleaned.isdigit():
            continue
        key = cleaned.lower()
        if key in seen_keys or key in banned:
            continue
        if _is_asr_or_ocr_garbage_tool(cleaned):
            continue
        if _is_person_name_tool(cleaned, raw_text):
            continue
        if has_raw and not _text_matches_raw(cleaned, raw_text, threshold=fuzzy_threshold):
            continue
        seen_keys.add(key)
        kept.append(cleaned)

    # Collapse near-duplicate ASR variants in the same card (e.g. "Synx AI" alongside "Syntax AI")
    if len(kept) <= 1:
        return kept
    final: list[str] = []
    for cand in kept:
        cl = cand.lower()
        dropped = False
        for other in kept:
            ol = other.lower()
            if cl == ol or len(ol) <= len(cl):
                continue
            if difflib.SequenceMatcher(None, cl, ol).ratio() >= 0.80:
                # Same trailing token (e.g. "AI") or substring-corrupted shorter form
                if cl.split()[-1] == ol.split()[-1] and len(cl.split()) == len(ol.split()):
                    dropped = True
                    break
        if not dropped:
            final.append(cand)
    return final


_PURE_META_TAGS = frozenset({
    "reference", "полезное", "разное", "другое", "видео", "video",
})

_TAG_TOPIC_CUES: dict[str, tuple[str, ...]] = {
    "ai монтаж": ("монтаж", "видеоредакт", "capcut", "капкат", "premiere", "after effects", "davinci", "remotion", "склейк"),
    "видеомонтаж": ("монтаж", "видеоредакт", "capcut", "капкат", "premiere", "after effects", "davinci", "remotion"),
    "motion": ("motion", "моушн", "after effects", "remotion", "gsap", "lottie", "rive", "jitter", "кинетическ", "шейдер"),
    "анимация текста": ("кинетическ", "анимация текста", "text animation", "типограф"),
    "дизайн": ("дизайн", "design", "figma", "фигм", "типограф", "шрифт", "вёрстк", "верстк", "брендинг", "ui/ux", "tailwind", "svg", "css"),
    "ai": ("ai", "ии", "нейросет", "llm", "gpt", "claude", "gemini", "промпт", "prompt", "агент", "agent"),
    "ai agents": ("агент", "agent", "mcp", "скилл", "skill", "автономн"),
    "llm": ("llm", "нейросет", "модел", "gpt", "claude", "gemini", "промпт", "токен"),
    "маркетинг": ("маркетинг", "marketing", "трафик", "реклам", "воронк", "лид", "конверс", "оффер", "таргет", "smm"),
    "продажи": ("продаж", "sales", "лид", "клиент", "чек", "кп", "скрипт", "аутрич", "outreach", "crm"),
    "программирование": ("код", "code", "программ", "разработ", "python", "javascript", "typescript", "react", "github", "api", "sql", "backend", "frontend"),
    "бизнес": ("бизнес", "business", "выручк", "прибыл", "доход", "монетиз", "подписк", "агентств", "стартап"),
    "фриланс": ("фриланс", "freelance", "заказчик", "бирж"),
    "игры": ("игр", "game", "godot", "unity", "unreal", "gamedev", "геймдев", "уровн"),
    "seo": ("seo", "поисков", "выдач", "индекс", "семантик", "google search"),
    "crm": ("crm", "воронк", "сделк", "лид"),
}

_BRAND_TAG_ALIASES: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "клод", "anthropic"),
    "claude code": ("claude code", "клод код"),
    "chatgpt": ("chatgpt", "chat gpt", "чатгпт"),
    "gpt": ("gpt", "гпт"),
    "capcut": ("capcut", "капкат", "cap cut"),
    "canva": ("canva", "канва"),
    "figma": ("figma", "фигм"),
    "cursor": ("cursor", "курсор"),
    "github": ("github", "гитхаб"),
    "telegram": ("telegram", "телеграм", "тгк", "t.me"),
    "youtube": ("youtube", "ютуб"),
    "instagram": ("instagram", "инстаграм"),
    "tiktok": ("tiktok", "тикток"),
    "python": ("python", "питон"),
    "after effects": ("after effects", "афтер эффект"),
}


def _tag_grounded_in_text(tag_name: str, raw_text: str, tools_lower: set[str]) -> bool:
    """Check if a tag matches raw_text via exact, Russian/Latin stem, alias, fuzzy >=0.85, or tools."""
    from app.services.taxonomy import normalize_key

    key = normalize_key(tag_name)
    if not key:
        return False
    if key in tools_lower or tag_name.strip().lower() in tools_lower:
        return True
    raw_l = _norm_basic(raw_text)
    if not raw_l:
        return False

    aliases = _BRAND_TAG_ALIASES.get(key)
    if aliases:
        if any(a in raw_l for a in aliases):
            return True

    if _text_matches_raw(tag_name, raw_text, threshold=0.85):
        return True

    # Russian/Latin stem match for inflected topic tags (e.g. "парсинг" <-> "парсить", "промпты" <-> "промптов")
    raw_words = [w for w in _WORD_SEQ_RE.findall(raw_l) if len(w) >= 3]
    tag_words = [w for w in _WORD_SEQ_RE.findall(key) if len(w) >= 3]
    if tag_words:
        matched_all = True
        for tw in tag_words:
            stem = tw[:5] if len(tw) >= 6 else (tw[:4] if len(tw) >= 5 else tw)
            if any(rw.startswith(stem) or difflib.SequenceMatcher(None, tw, rw).ratio() >= 0.85 for rw in raw_words):
                continue
            matched_all = False
            break
        if matched_all:
            return True
    return False


def validate_card_tags(
    raw_tags: list[str] | None,
    *,
    raw_text: str | None,
    source_type: str = "",
    title: str = "",
    tools: list[str] | None = None,
    tag_map: dict | None = None,
    max_tags: int = 5,
) -> list[str]:
    """Validate LLM tags against dictionary cues and text presence so unrelated tags never leak across cards."""
    from app.services.taxonomy import normalize_key

    if not raw_tags:
        return []
    raw_s = raw_text or ""
    raw_l = _norm_basic(raw_s)
    title_l = _norm_basic(title)
    combined_l = f"{title_l}\n{raw_l}".strip()
    raw_word_count = len(_WORD_SEQ_RE.findall(raw_l))
    substantial_raw = raw_word_count >= 4
    tools_lower = {normalize_key(t) for t in (tools or []) if t} | {str(t).strip().lower() for t in (tools or []) if t}
    approved_keys = set((tag_map or {}).keys())

    out: list[str] = []
    seen: set[str] = set()
    for raw_tag in raw_tags:
        name = " ".join(unicodedata.normalize("NFKC", str(raw_tag or "")).strip().lstrip("#").split())
        if not name or len(name) < 2 or len(name) > 50:
            continue
        key = normalize_key(name)
        if not key or key in seen:
            continue

        # 1. Pure meta/filler tags (reference, видео, полезное...) are never valid topics
        if key in _PURE_META_TAGS:
            continue

        # 2. Container/format tag "reels": only valid when Reels is genuinely the topic
        if key == "reels":
            reels_hits = len(re.findall(r"\b(?:reels|рилс\w*)\b", raw_l))
            if not (re.search(r"\b(?:reels|рилс\w*)\b", title_l) or reels_hits >= 2):
                continue

        # 3. Brand/product tags (capitalized Latin or known brand — EVEN IF approved in tag_map)
        is_brand = bool(re.search(r"[A-Z][a-z]", name)) or key in _BRAND_TAG_ALIASES
        if is_brand:
            if not _tag_grounded_in_text(name, raw_s, tools_lower):
                continue
        # 4. Broad topic dictionary tags: require at least one topic cue in text
        elif key in _TAG_TOPIC_CUES:
            if substantial_raw:
                cues = _TAG_TOPIC_CUES[key]
                if not any(c in combined_l for c in cues):
                    continue
        # 5. Any other proposed tag: on real materials must be grounded in text/tools or validated dictionary
        elif substantial_raw:
            if not _tag_grounded_in_text(name, raw_s, tools_lower):
                if key not in approved_keys:
                    continue
                # Even an approved custom tag must appear in text so it doesn't copy across unrelated cards
                continue

        seen.add(key)
        out.append(name)
        if len(out) >= max_tags:
            break
    return out


_HARD_CTA_RE = re.compile(
    r"(?:"
    r"напиш(?:и|ите)\s+[^.!?]{0,60}комментар|"
    r"пиши(?:те)?\s+[^.!?]{0,40}в\s+комментар|"
    r"остав(?:ь|ьте)\s+[^.!?]{0,40}комментар|"
    r"попроси(?:те)?\s+[^.!?]{0,40}комментар|"
    r"делитесь\s+[^.!?]{0,40}комментар|"
    r"в\s+комментариях\b|"
    r"в\s+директ\b|"
    r"в\s+лс\b|"
    r"подпис(?:ывайся|ывайтесь|аться|шись)\b|"
    r"постав(?:ь|ьте)\s+лайк|"
    r"сохран(?:и|ите)\s+(?:материал|пост|ролик|видео|себе|чтобы)|"
    r"ссылк[ауи]\s+(?:в\s+шапке|в\s+профиле|в\s+описании|в\s+био|в\s+актуальн)|"
    r"в\s+актуальном\s+профил|"
    r"получи(?:те)?\s+(?:прямую\s+)?ссылку|"
    r"переходи(?:те)?\s+по\s+ссылке|"
    r"попробуй(?:те)?\s+бесплатно\s+по\s+ссылке|"
    r"оформив\s+доступ\s+через\s+telegram|"
    r"\bcomment\s+[\"«']?\w+|"
    r"\blink\s+in\s+bio\b|\bdm\s+me\b|\bsubscribe\s+to\b"
    r")",
    re.I,
)

_SOFT_IMPERATIVE_CTA_START_RE = re.compile(
    r"^(?:попробуй(?:те)?|используй(?:те)?|сохрани(?:те)?|посмотри(?:те)?|"
    r"переходи(?:те)?|перейди(?:те)?|подключай(?:те)?|запусти(?:те)?|"
    r"внедряй(?:те)?|протестируй(?:те)?|начни(?:те)?|забирай(?:те)?|"
    r"скачай(?:те)?|оцени(?:те)?|подпишись|подписывайтесь|напиши(?:те)?|"
    r"попроси(?:те)?|делитесь|try\s+it|check\s+out|subscribe)\b",
    re.I,
)

_TRAILING_CTA_CLAUSE_RE = re.compile(
    r"(?:[,;]\s*(?:а\s+)?(?:чтобы\s+получить|написав\s+[^.!?]{0,50}комментар|подпишись|переходи\s+по\s+ссылке)[^.!?]*$)",
    re.I,
)

_GENERIC_TECH_ACRONYMS = frozenset({
    "ии", "ai", "api", "url", "urls", "llm", "llms", "mcp", "rag", "ats", "hr",
    "it", "pr", "ui", "ux", "pdf", "csv", "svg", "html", "html5", "css", "seo",
    "geo", "cro", "crm", "b2b", "b2c", "smm", "vpn", "ide", "cli", "sdk", "sql",
    "faq", "gpu", "cpu", "ram", "os", "pc", "ru", "en", "tg", "cta", "ocr", "asr",
    "json", "xml", "yaml", "http", "https", "saas", "mvp", "kpi", "roi", "ltv",
    "2d", "3d", "4k", "8k", "fps", "nlp", "ml", "dl", "bot", "bots", "app", "web",
})

_SENT_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+(?=[A-ZА-ЯЁ0-9«\"(])")


def is_cta_sentence(sentence: str) -> bool:
    """True if a sentence is a hard call-to-action (comment keyword, DM, subscribe, link in bio)."""
    s = (sentence or "").strip()
    return bool(s and _HARD_CTA_RE.search(s))


def _split_sentences(text: str) -> list[str]:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return []
    parts = [p.strip() for p in _SENT_SPLIT_RE.split(clean) if p.strip()]
    return parts or [clean]


def _extract_raw_numbers_expanded(raw_text: str) -> set[str]:
    from app.services.grounding import extract_numbers

    nums = set(extract_numbers(raw_text or ""))
    # Handle shorthand like 60k -> 60000, 1.4k -> 1400, 200 тыс -> 200000
    for m in re.finditer(r"\b(\d+(?:[.,]\d+)?)\s*(?:k|к|тыс\.?)\b", raw_text or "", re.I):
        try:
            val = float(m.group(1).replace(",", "."))
            nums.add(str(int(round(val * 1000))))
            nums.add(m.group(1).replace(",", "."))
        except ValueError:
            pass
    return nums


def _sentence_ungrounded_count(
    sentence: str,
    raw_text: str,
    ctx,
    raw_nums: set[str],
    allowed_lower: set[str],
) -> int:
    """Count concrete ungrounded numbers or proper entities in one summary sentence."""
    from app.services.grounding import _number_prefix_ok, entity_grounded, extract_entities, extract_numbers, norm

    bad = 0
    # 1. Significant quantitative numbers (>10, or decimal/version)
    for num in extract_numbers(sentence):
        if num in raw_nums or any(_number_prefix_ok(num, bn) for bn in raw_nums):
            continue
        try:
            fval = float(num)
        except ValueError:
            continue
        # Small structural integers (1..10) like "2 подхода", "3 этапа" are editorial structure
        if "." not in num and 0 <= fval <= 10:
            continue
        bad += 1

    # 2. Distinctive proper entities (Latin brands, CamelCase, quoted titles, CAPS)
    for ent in extract_entities(sentence):
        en = norm(ent)
        if not en or len(en) < 3 or en in _GENERIC_TECH_ACRONYMS:
            continue
        if en in allowed_lower or any(en == a or en in a for a in allowed_lower if len(a) >= 3):
            continue
        if entity_grounded(ent, ctx, blob="full"):
            continue
        if _text_matches_raw(ent, raw_text, threshold=0.85):
            continue
        bad += 1
    return bad


def clean_and_verify_summary(
    summary: str,
    raw_text: str | None,
    *,
    main_idea: str = "",
    tools: list[str] | None = None,
    source_url: str | None = None,
) -> str:
    """Strip CTA/promo fluff from summary and lightly fact-check sentences against raw_text (zero LLM)."""
    from urllib.parse import urlparse

    from app.services.grounding import GroundingContext, norm

    text = re.sub(r"\s+", " ", (summary or "").strip())
    if not text:
        return ""

    sentences = _split_sentences(text)

    # Pass 1: drop hard CTA sentences and trim embedded trailing CTA clauses
    no_hard_cta: list[str] = []
    for sent in sentences:
        if is_cta_sentence(sent):
            continue
        trimmed = _TRAILING_CTA_CLAUSE_RE.sub("", sent).strip(" ,;—–-")
        if trimmed and not is_cta_sentence(trimmed):
            if trimmed[-1] not in ".!?…":
                trimmed += "."
            no_hard_cta.append(trimmed)

    # Pass 2: drop soft imperative CTA sentences if at least one factual sentence remains
    factual = [s for s in no_hard_cta if not _SOFT_IMPERATIVE_CTA_START_RE.match(s)]
    candidates = factual if factual else no_hard_cta

    # Fallback to cleaned main_idea if every sentence in summary was pure CTA
    if not candidates and main_idea:
        mi_sents = [s for s in _split_sentences(main_idea) if not is_cta_sentence(s)]
        if mi_sents:
            candidates = mi_sents

    if not candidates:
        return ""

    # Pass 3: lightweight fact-check against raw_text when substantial raw_text exists
    raw_s = (raw_text or "").strip()
    if len(raw_s) < 40:
        return " ".join(candidates)

    ctx = GroundingContext.from_raw(raw_s)
    raw_nums = _extract_raw_numbers_expanded(raw_s)
    allowed_lower: set[str] = {norm(t) for t in (tools or []) if t}
    if source_url:
        try:
            host = norm(urlparse(source_url).hostname or "")
            if host:
                allowed_lower.add(host)
                bare = host[4:] if host.startswith("www.") else host
                allowed_lower.add(bare)
                for p in re.split(r"[.-]+", bare):
                    if len(p) >= 3:
                        allowed_lower.add(p)
        except Exception:
            pass

    scored = [
        (s, _sentence_ungrounded_count(s, raw_s, ctx, raw_nums, allowed_lower))
        for s in candidates
    ]
    clean_grounded = [s for s, bad in scored if bad == 0]
    if clean_grounded:
        return " ".join(clean_grounded)

    # If all sentences had minor ungrounded entities, check if main_idea is cleaner
    if main_idea:
        mi_clean = [s for s in _split_sentences(main_idea) if not is_cta_sentence(s)]
        if mi_clean:
            mi_bad = sum(
                _sentence_ungrounded_count(s, raw_s, ctx, raw_nums, allowed_lower) for s in mi_clean
            )
            best_bad = min(bad for _, bad in scored)
            if mi_bad == 0 and best_bad > 0:
                return " ".join(mi_clean)

    # Never drop everything silently — keep sentences with minimal ungrounded count
    min_bad = min(bad for _, bad in scored)
    best = [s for s, bad in scored if bad == min_bad]
    return " ".join(best)


def _refresh_card_after_ocr(material: Material) -> None:
    """After moments atlas rebuild: same merge/ground path as card apply (sync)."""
    from app.services.resources import (
        digest_lines,
        ground_digest_lines,
        is_speech_offtopic,
        speech_unreliable,
    )

    harvest = harvest_resources(
        material.raw_text,
        duration_seconds=getattr(material, "duration_seconds", None),
    )
    tools, links = merge_card_resources(
        material.tools or [], material.links or [], harvest, raw_text=material.raw_text
    )
    material.tools = validate_card_tools(tools, material.raw_text)
    # Keep existing verified github links; drop dead ones already filtered at apply
    material.links = links or material.links
    if material.digest:
        material.digest = ground_digest_lines(
            material.digest, tools=tools, raw_text=material.raw_text
        )
    unreliable = speech_unreliable(material.raw_text or "", screen_tools=harvest.tools)
    if not unreliable:
        return
    dig = material.digest or ""
    if is_speech_offtopic(material.raw_text or "", screen_tools=harvest.tools) and harvest.tools:
        real_tools = [t for t in harvest.tools if not re.match(r"^OCR\b", t, re.I)]
        dig_l = dig.lower()
        grounded = any(
            t.lower() in dig_l or t.lower().split()[0] in dig_l for t in real_tools
        )
        if not grounded and real_tools:
            dig = "\n".join(f"- На экране: {t}" for t in real_tools[:3])
        else:
            dig = "\n".join(f"- {ln}" for ln in digest_lines(dig)[:3])
    elif dig:
        dig = "\n".join(f"- {ln}" for ln in digest_lines(dig)[:3])
    material.digest = dig


async def find_duplicate(
    session: AsyncSession,
    content_hash: str | None,
    *,
    user_id: str | None = None,
    scope_user: bool = False,
) -> Material | None:
    """Match by content_hash across all statuses (incl. failed) — never invent a second row.

    When scope_user=True, only match within the same owner (or NULL orphans if user_id is None).
    """
    if not content_hash:
        return None
    stmt = select(Material).where(Material.content_hash == content_hash)
    if scope_user:
        if user_id:
            stmt = stmt.where(Material.user_id == user_id)
        else:
            stmt = stmt.where(Material.user_id.is_(None))
    stmt = stmt.order_by(Material.created_at.asc())
    result = await session.execute(stmt)
    return result.scalars().first()


async def find_duplicate_by_hashes(
    session: AsyncSession,
    hashes: list[str] | None,
    *,
    user_id: str | None = None,
    scope_user: bool = False,
) -> Material | None:
    """First hit across candidate hashes (canonical + legacy note aliases)."""
    seen: set[str] = set()
    for h in hashes or []:
        key = (h or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        hit = await find_duplicate(session, key, user_id=user_id, scope_user=scope_user)
        if hit:
            return hit
    return None


@dataclass
class CreateMaterialOutcome:
    material: Material
    already_exists: bool = False


def needs_enqueue(material: Material, already_exists: bool = False) -> bool:
    """Whether intake should (re)queue processing for this material."""
    status = material.processing_status
    if status in {ProcessingStatus.FAILED.value, ProcessingStatus.QUEUED.value}:
        return True
    if status in {
        ProcessingStatus.PROCESSING.value,
        ProcessingStatus.AWAITING_FULL.value,
        ProcessingStatus.PREVIEW.value,
    }:
        return False
    if status == ProcessingStatus.DONE.value and (material.summary or already_exists):
        return False
    return not already_exists


async def create_material(
    session: AsyncSession,
    *,
    source_type: str,
    source_url: str | None = None,
    file_path: str | None = None,
    note_text: str | None = None,
    content_hash: str | None = None,
    user_id: str | int | None = None,
    chat_id: int | None = None,
    title: str | None = None,
    entry_kind: str | None = None,
) -> CreateMaterialOutcome:
    from app.models import EntryKind

    kind = (entry_kind or EntryKind.KNOWLEDGE.value).strip().lower()
    if kind not in {EntryKind.KNOWLEDGE.value, EntryKind.TASK.value, EntryKind.RULE.value}:
        kind = EntryKind.KNOWLEDGE.value

    owner = str(user_id).strip() if user_id is not None and str(user_id).strip() else None
    if not owner:
        from app.config import get_settings
        from app.services.sync import session_user_id

        # Admin/tray creates must not land as orphans (Google UI hides null user_id).
        # Signed in through the server → that account owns them.
        owner = session_user_id() or (get_settings().chronicum_default_owner_user_id or "").strip() or None
    from app.services.storage import note_content_hash, note_hash_aliases

    store_hash = content_hash
    lookup_hashes: list[str] = []
    if source_type == "note" and note_text:
        store_hash = note_content_hash(note_text, entry_kind=kind)
        lookup_hashes.extend(note_hash_aliases(note_text, entry_kind=kind))
    if content_hash:
        lookup_hashes.insert(0, content_hash)
    dup = await find_duplicate_by_hashes(session, lookup_hashes, user_id=owner, scope_user=True)
    if dup:
        # Backfill canonical hash on legacy rows so future lookups stay O(1).
        if store_hash and dup.content_hash != store_hash:
            dup.content_hash = store_hash
            await session.commit()
            await session.refresh(dup)
        return CreateMaterialOutcome(material=dup, already_exists=True)

    material = Material(
        id=str(uuid4()),
        title=title,
        source_type=source_type,
        entry_kind=kind,
        source_url=source_url,
        file_path=file_path,
        content_hash=store_hash,
        user_id=owner,
        telegram_chat_id=chat_id,
        raw_text=note_text if source_type == "note" else None,
        processing_status=ProcessingStatus.QUEUED.value,
    )
    session.add(material)
    await session.commit()
    await session.refresh(material)
    try:
        from app.services.sync import mark_local_change

        mark_local_change("material_create")
    except Exception:
        pass
    return CreateMaterialOutcome(material=material, already_exists=False)


async def _taxonomy(session: AsyncSession) -> tuple[list[str], list[str], dict, dict]:
    from app.services.taxonomy import load_taxonomy

    tax = await load_taxonomy(session)
    return tax.categories, tax.approved_tags, tax.cat_by_key, tax.tag_by_key


async def load_global_canon(session: AsyncSession, *, user_id: str | None = None) -> dict:
    """Owner canon from global corrections (aliases / repos / banned_tools)."""
    from app.models import Correction

    canon: dict = {"aliases": {}, "repos": {}, "banned_tools": []}
    try:
        q = select(Correction).where(Correction.scope == "global")
        if user_id is not None:
            q = q.where(Correction.user_id == user_id)
        rows = (await session.execute(q)).scalars().all()
        for r in rows:
            v = r.value if isinstance(r.value, dict) else {"value": r.value}
            if r.field == "alias":
                canon["aliases"][str(v.get("from") or "")] = str(v.get("to") or "")
            elif r.field == "repo":
                canon["repos"][str(v.get("brand") or "")] = str(v.get("url") or "")
            elif r.field == "banned_tool":
                canon["banned_tools"].append(str(v.get("value") or ""))
    except Exception:
        pass
    return canon


async def _apply_card(session: AsyncSession, material: Material, card, cat_map, tag_map) -> None:
    from app.services.taxonomy import resolve_category, resolve_tag

    locked = set(material.locked_fields or [])
    _locked_snapshot = {
        "title": material.title,
        "summary": material.summary,
        "main_idea": material.main_idea,
        "digest": material.digest,
        "tools": material.tools,
        "links": material.links,
        "score": material.usefulness_score,
    }
    canon = await load_global_canon(session, user_id=getattr(material, "user_id", None))

    if "title" not in locked:
        material.title = normalize_brand_names(card.title or "")
    if "summary" not in locked:
        material.summary = normalize_brand_names(card.summary or "")
    if "main_idea" not in locked:
        material.main_idea = normalize_brand_names(card.main_idea or "")
    from app.services.resources import (
        digest_lines,
        is_speech_offtopic,
        speech_unreliable,
        strip_weak_speech_from_raw,
    )

    harvest = harvest_resources(
        material.raw_text,
        duration_seconds=getattr(material, "duration_seconds", None),
        title=material.title or getattr(card, "title", "") or "",
    )
    is_text_doc = material.source_type in {"pdf", "article", "note"}
    if is_text_doc:
        speech_weak = False
        speech_off = False
        unreliable = False
    else:
        _, speech_weak = strip_weak_speech_from_raw(material.raw_text or "")
        speech_off = is_speech_offtopic(material.raw_text or "", screen_tools=harvest.tools)
        unreliable = speech_weak or speech_off or speech_unreliable(
            material.raw_text or "", screen_tools=harvest.tools
        )

    if getattr(card, "digest", None):
        dig = normalize_brand_names(card.digest)
        if unreliable:
            lines = digest_lines(dig)[:3]
            dig = "\n".join(f"- {ln}" for ln in lines) if lines else ""
            # Offtopic: require at least one harvested tool in digest, else rebuild
            if speech_off and harvest.tools:
                real_tools = [t for t in harvest.tools if not re.match(r"^OCR\b", t, re.I)]
                dig_l = dig.lower()
                grounded = any(
                    t.lower() in dig_l or t.lower().split()[0] in dig_l for t in real_tools
                )
                if not grounded and real_tools:
                    dig = "\n".join(f"- На экране: {t}" for t in real_tools[:3])
            # Hard cap again (LLM sometimes returns many • lines that rejoin oddly)
            dig = "\n".join(f"- {ln}" for ln in digest_lines(dig)[:3])
        material.digest = dig
    elif not material.digest and card.summary and not unreliable:
        material.digest = material.summary
    elif not material.digest and unreliable and card.summary:
        if speech_off and harvest.tools:
            material.digest = "\n".join(f"- На экране: {t}" for t in harvest.tools[:3])
        else:
            material.digest = normalize_brand_names((card.summary or "").split(".")[0][:200])
    if "digest" not in locked:
        material.key_ideas = [normalize_brand_names(x) for x in (card.key_ideas or [])]
    material.practical_takeaways = [
        normalize_brand_names(x) for x in (card.practical_takeaways or [])
    ]

    card_links = card.links or []
    if card_links and hasattr(card_links[0], "model_dump"):
        card_links = [x.model_dump() for x in card_links]
    from app.services.resources import salvage_product_names

    card_tools = list(card.tools or []) + salvage_product_names(
        material.raw_text, title=material.title or getattr(card, "title", "") or ""
    )
    tools, links = merge_card_resources(
        card_tools, card_links, harvest, raw_text=material.raw_text, canon=canon
    )
    tools = validate_card_tools(tools, material.raw_text, canon=canon)
    if "tools" not in locked:
        material.tools = tools
    if "summary" not in locked:
        material.summary = clean_and_verify_summary(
            material.summary or "",
            material.raw_text,
            main_idea=material.main_idea or "",
            tools=tools,
            source_url=material.source_url,
        )
    material.technologies = card.technologies
    if "links" not in locked:
        # Online verification: unverified links stay visible but marked
        try:
            from app.pipelines.web_reader import filter_service_links
            from app.services.verify import verify_links

            links = filter_service_links(links)
            links = await verify_links(links)
            # Dead links (verified=no, e.g. 404 slug artifacts) are noise — drop
            links = [li for li in links if li.get("verified") != "no"]
        except Exception:
            pass
        # Live repo resolution (no local lists): product named + GitHub context
        # but no repo URL in evidence → resolve via GitHub Search, similarity-gated.
        try:
            blob_l = (material.raw_text or "").lower()
            has_repo_link = any(
                "github.com/" in str(li.get("url") or "") for li in links
            )
            if not has_repo_link and re.search(
                r"github|гитхаб|репозитор|открыт\w*\s+код|open[- ]?source|опенсорс",
                blob_l,
            ):
                from app.services.verify import (
                    repo_candidate_names,
                    resolve_repo_from_candidates,
                )

                found = await resolve_repo_from_candidates(
                    repo_candidate_names(
                        tools,
                        title=material.title or "",
                        raw_text=material.raw_text or "",
                    ),
                    evidence_text=material.raw_text or "",
                )
                if found:
                    links = merge_link_items(links, [found])
        except Exception:
            pass
        material.links = links
    if material.digest:
        from app.services.resources import ground_digest_lines

        material.digest = ground_digest_lines(
            material.digest, tools=tools, raw_text=material.raw_text
        )
    # Evidence + trust gate + honest degrade
    from app.services.evidence import build_evidence, has_evidence
    from app.services.trust import apply_trust_to_material

    material.evidence = build_evidence(material.raw_text, source_type=material.source_type)
    if not has_evidence(material.raw_text, material.evidence):
        material.digest = "- Мало данных: недостаточно речи/текста для надёжного разбора."
        material.summary = (material.summary or "")[:300] or "Мало данных для разбора."
        card_score = 3
    else:
        card_score = card.usefulness_score
    apply_trust_to_material(material)
    blocks = getattr(card, "code_blocks", None) or []
    material.code_blocks = [
        b.model_dump() if hasattr(b, "model_dump") else b for b in blocks
    ]
    material.usefulness_score = card_score if "score" not in locked else material.usefulness_score
    material.usefulness_reason = card.usefulness_reason
    material.claims = [str(c).strip() for c in (getattr(card, "claims", None) or []) if str(c).strip()][:7]
    material.self_conflict = (getattr(card, "self_conflict", "") or "").strip() or None
    material.usefulness_updated_at = datetime.now(timezone.utc)

    if "category" in locked:
        cat = next((c for c in cat_map.values() if c.id == material.category_id), None)
        # keep existing category
        material.category_id = material.category_id
    else:
        cat = await resolve_category(session, card.category or "", cat_map, allow_create=False)
        if cat:
            material.category_id = cat.id
        else:
            material.category_id = None

    if "tags" in locked:
        existing_tags = [
            mt.tag.name
            for mt in (material.tags or [])
            if getattr(mt, "tag", None) and getattr(mt.tag, "name", None)
        ]
        return (cat.name if cat else None), existing_tags
    # Explicit delete (not collection.clear) — safer under sync concurrency.
    existing_links = list(
        (
            await session.execute(select(MaterialTag).where(MaterialTag.material_id == material.id))
        ).scalars().all()
    )
    for link in existing_links:
        await session.delete(link)
    await session.flush()

    seen_tag_ids: set[int] = set()
    applied_tag_names: list[str] = []
    validated_tags = validate_card_tags(
        list(card.tags or []),
        raw_text=material.raw_text,
        source_type=material.source_type or "",
        title=material.title or "",
        tools=tools,
        tag_map=tag_map,
    )
    for tag_name in validated_tags:
        tag = await resolve_tag(
            session,
            tag_name,
            tag_map,
            allow_create=True,
            auto_approve=False,
        )
        if not tag or tag.id in seen_tag_ids:
            continue
        seen_tag_ids.add(tag.id)
        applied_tag_names.append(tag.name)
        session.add(
            MaterialTag(
                material_id=material.id,
                tag_id=tag.id,
                proposed=(tag.status == TagStatus.PENDING.value),
            )
        )
    return (cat.name if cat else None), applied_tag_names


async def _refresh_search_vector(session: AsyncSession, material_id: str) -> None:
    if get_settings().is_sqlite:
        return
    await session.execute(
        text(
            """
            UPDATE materials
            SET search_vector =
              setweight(to_tsvector('russian', coalesce(title, '')), 'A') ||
              setweight(to_tsvector('simple', coalesce(title, '')), 'A') ||
              setweight(to_tsvector('russian', coalesce(summary, '')), 'A') ||
              setweight(to_tsvector('simple', coalesce(summary, '')), 'A') ||
              setweight(to_tsvector('russian', coalesce(main_idea, '')), 'B') ||
              setweight(to_tsvector('simple', coalesce(main_idea, '')), 'B') ||
              setweight(to_tsvector('russian', coalesce(raw_text, '')), 'C') ||
              setweight(to_tsvector('simple', coalesce(raw_text, '')), 'C')
            WHERE id = :id
            """
        ),
        {"id": material_id},
    )


def _decide_stage(
    source_type: str,
    duration: float | None,
    force_full: bool,
    settings,
    *,
    video_full: bool = True,
) -> str:
    if force_full or source_type not in {"youtube", "instagram", "tiktok", "video"}:
        return ProcessingStage.FULL.value
    if video_full:
        return ProcessingStage.FULL.value
    if duration is None:
        return ProcessingStage.PREVIEW.value
    if duration > settings.video_preview_threshold_min * 60:
        return ProcessingStage.PREVIEW.value
    return ProcessingStage.FULL.value


def _has_card_content(material: Material) -> bool:
    return bool(
        (material.summary or "").strip()
        or (material.digest or "").strip()
        or (material.main_idea or "").strip()
    )


def should_auto_explain(depth: str | None, trust_level: str | None = None) -> bool:
    """Only eager-build detailed explanations in `detailed` depth; compact/standard stay 1-call and build on demand."""
    return (depth or "standard").strip().lower() == "detailed"


async def process_material(session: AsyncSession, material_id: str, *, force_full: bool = False) -> Material:
    settings = get_settings()
    result = await session.execute(
        select(Material)
        .options(
            selectinload(Material.category),
            selectinload(Material.tags).selectinload(MaterialTag.tag),
        )
        .where(Material.id == material_id)
    )
    material = result.scalars().first()
    if not material:
        raise ValueError(f"Material {material_id} not found")

    had_ready_card = _has_card_content(material)
    prev_stage = material.processing_stage

    material.processing_status = ProcessingStatus.PROCESSING.value
    material.processing_stage = ProcessingProgress.FETCH.value
    material.error_message = None
    await session.commit()

    async def _set_progress(step: str) -> None:
        nonlocal material
        try:
            material.processing_stage = step
            # A progress label is cosmetic: skip it fast instead of stalling the job ~30 s
            # when another writer holds SQLite's lock.
            from app.db import flush_with_short_lock_wait

            await flush_with_short_lock_wait(session, ms=500)
            await session.commit()
        except OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            log.warning("progress_update_skipped_locked", material_id=material_id, step=step)
            try:
                await session.rollback()
            except Exception:
                pass
            reloaded = (
                await session.execute(select(Material).where(Material.id == material_id))
            ).scalars().first()
            if reloaded is not None:
                material = reloaded

    from app.services.key_pool import call_with_supported_kwargs
    from app.services.quotas import QuotaExceededError, llm_user_scope

    mat_uid = getattr(material, "user_id", None)
    try:
      with llm_user_scope(mat_uid):
        if not settings.ai_ready and not await any_provider_ready(session):
            raise RuntimeError("Нет API ключей — добавь Groq/Gemini в Настройках или .env")

        app_cfg = await call_with_supported_kwargs(get_app_settings, session, user_id=mat_uid)
        stage = _decide_stage(
            material.source_type,
            material.duration_seconds,
            force_full,
            settings,
            video_full=bool(app_cfg.get("video_full", True)),
        )

        from app.config import resolve_storage_root

        storage = resolve_storage_root(settings)
        atlas_dir = str(storage / "materials" / material_id / "atlas")

        raw_text, title, dur, audio_sec, media_path = await extract_text_for_material(
            source_type=material.source_type,
            source_url=material.source_url,
            file_path=material.file_path,
            note_text=material.raw_text,
            stage=stage,
            settings=settings,
            atlas_dir=atlas_dir if material.source_type in {"youtube", "instagram", "tiktok", "video"} else None,
            session=session,
            on_progress=_set_progress,
        )
        if dur is not None:
            material.duration_seconds = dur
        if media_path and Path(media_path).exists():
            material.file_path = media_path

        # If we requested preview but video turned out short, extractor already did full audio+OCR
        if (
            stage == ProcessingStage.PREVIEW.value
            and (material.duration_seconds or 0) <= settings.video_preview_threshold_min * 60
        ):
            stage = ProcessingStage.FULL.value

        material.raw_text = raw_text
        if title and (
            not material.title
            or material.title.startswith(f"{material.source_type}:")
            or (material.source_type == "pdf" and material.title.lower().endswith(".pdf"))
        ):
            material.title = title
        material.usage_audio_seconds = (material.usage_audio_seconds or 0) + (audio_sec or 0)
        material.processing_stage = ProcessingProgress.CARD.value
        await session.commit()

        categories, tags, cat_map, tag_map = await _taxonomy(session)
        from app.services.resources import is_speech_offtopic, strip_weak_speech_from_raw

        harvest = harvest_resources(
            raw_text,
            duration_seconds=material.duration_seconds,
        )
        screen_resources = harvest.prompt_block()
        if material.source_type in {"pdf", "article", "note"}:
            speech_weak = False
            speech_offtopic = False
        else:
            _cleaned, speech_weak = strip_weak_speech_from_raw(raw_text)
            speech_offtopic = (not speech_weak) and is_speech_offtopic(
                raw_text, screen_tools=harvest.tools
            )
        llm = await analyze_material(
            raw_text,
            categories=categories,
            tags=tags,
            preview=(stage == ProcessingStage.PREVIEW.value),
            settings=settings,
            session=session,
            personal_profile=app_cfg.get("personal_profile"),
            screen_resources=screen_resources,
            entry_kind=getattr(material, "entry_kind", None) or "knowledge",
            speech_weak=speech_weak,
            speech_offtopic=speech_offtopic,
        )
        cat_name, applied_tag_names = await _apply_card(session, material, llm.card, cat_map, tag_map)
        material.usage_tokens_in = (material.usage_tokens_in or 0) + llm.tokens_in
        material.usage_tokens_out = (material.usage_tokens_out or 0) + llm.tokens_out
        meta = dict(material.usage_meta or {})
        meta.setdefault("runs", []).append(
            {
                "stage": stage,
                "provider": llm.provider,
                "model": llm.model,
                "tokens_in": llm.tokens_in,
                "tokens_out": llm.tokens_out,
                "audio_seconds": audio_sec,
                "score": llm.card.usefulness_score,
            }
        )
        material.usage_meta = meta
        # Release SQLite writer lock before slow post-enrichment / embedding calls
        # and ensure the parsed card survives even if optional enrichment rolls back.
        await session.commit()

        target_status = ProcessingStatus.DONE.value
        if stage == ProcessingStage.PREVIEW.value:
            if llm.card.usefulness_score >= settings.video_full_score_threshold:
                return await process_material(session, material_id, force_full=True)
            target_status = ProcessingStatus.AWAITING_FULL.value
        else:
            # Enrichment based on settings (reload material after nested commits)
            try:
                app_cfg = await call_with_supported_kwargs(
                    get_app_settings, session, user_id=getattr(material, "user_id", None)
                )
                depth = app_cfg.get("default_depth") or "standard"
                result2 = await session.execute(
                    select(Material).where(Material.id == material_id)
                )
                material = result2.scalars().first() or material
                if should_auto_explain(depth, getattr(material, "trust_level", None)):
                    from app.services.enrichment import build_explanation, build_evaluation

                    await build_explanation(session, material)
                    await build_evaluation(session, material)
                if depth == "compact" and not (material.digest or "").strip():
                    from app.services.enrichment import rebuild_digest

                    await rebuild_digest(session, material)
                if (
                    app_cfg.get("auto_moments")
                    and material.source_type in {"youtube", "instagram", "tiktok", "video"}
                    and (getattr(material, "entry_kind", None) or "knowledge") == "knowledge"
                ):
                    from app.services.moments import build_key_moments

                    await _set_progress(ProcessingProgress.MOMENTS.value)
                    # Do not silently re-download full YouTube video when captions fast-path skipped downloading it
                    has_local_media = bool(material.file_path and Path(material.file_path).exists())
                    allow_dl = has_local_media or material.source_type != "youtube"
                    await build_key_moments(
                        session,
                        material,
                        video_path=material.file_path,
                        allow_download=allow_dl,
                    )
                    # Atlas OCR often improves during moments — refresh tools + offtopic digest
                    _refresh_card_after_ocr(material)
                    await session.commit()
            except Exception as e:
                log.warning("post_enrich_failed", material_id=material_id, error=str(e)[:300])
                try:
                    await session.rollback()
                except Exception:
                    pass
                reloaded = (
                    await session.execute(select(Material).where(Material.id == material_id))
                ).scalars().first()
                if reloaded is not None:
                    material = reloaded

        # Compute embedding with a clean session (no dirty writes / SQLite lock during HTTP)
        emb = None
        try:
            from app.search.embeddings import compute_embedding, material_embedding_text

            emb_text = material_embedding_text(
                material,
                category_name=cat_name,
                tag_names=applied_tag_names,
            )
            emb = await compute_embedding(emb_text, settings=settings, session=session)
        except Exception as exc:
            log.warning("material_embedding_failed", material_id=material_id, error=str(exc)[:200])

        # Persist final status, embedding, and depth stage in one short transaction
        material.processing_status = target_status
        if emb is not None:
            material.embedding = emb
        material.processing_stage = stage
        material.error_message = None
        await _refresh_search_vector(session, material.id)
        await session.commit()
        await session.refresh(material)
        try:
            from app.services.graph import invalidate_graph_cache

            invalidate_graph_cache()
        except Exception:
            pass
        # Settled card (done/preview/…) — not intermediate queued/processing ticks.
        try:
            from app.services.sync import mark_local_change

            mark_local_change(f"material_{material.processing_status}")
        except Exception:
            pass
        log.info(
            "material_processed",
            material_id=material.id,
            status=material.processing_status,
            stage=material.processing_stage,
            score=material.usefulness_score,
        )
        if stage == ProcessingStage.PREVIEW.value:
            # calibration aid: score bins near threshold
            log.info(
                "preview_score_bin",
                material_id=material.id,
                score=material.usefulness_score,
                near_threshold=4 <= (material.usefulness_score or 0) <= 6,
            )
        return material
    except Exception as e:
        log.exception(
            "material_failed",
            material_id=material_id,
            error_type=type(e).__name__,
            error=str(e)[:500],
        )
        try:
            await session.rollback()
        except Exception:
            pass
        # Fresh load — previous session state may be aborted after IntegrityError
        result = await session.execute(select(Material).where(Material.id == material_id))
        material = result.scalars().first()
        if material:
            # Only preserve DONE when a completed card ALREADY existed before this run;
            # first-run failures after saving raw_text/title must strictly be FAILED.
            if had_ready_card and _has_card_content(material):
                material.processing_status = ProcessingStatus.DONE.value
                material.processing_stage = (
                    prev_stage
                    if prev_stage in {ProcessingStage.FULL.value, ProcessingStage.PREVIEW.value}
                    else ProcessingStage.FULL.value
                )
                material.error_message = (
                    f"Повторная обработка не удалась (карточка сохранена): "
                    f"{type(e).__name__}: {str(e)[:600]}"
                )
            else:
                material.processing_status = ProcessingStatus.FAILED.value
                material.processing_stage = None
                if isinstance(e, QuotaExceededError):
                    material.error_message = e.message[:800]
                else:
                    material.error_message = f"{type(e).__name__}: {str(e)[:800]}"
            await session.commit()
            try:
                from app.services.sync import mark_local_change

                mark_local_change(f"material_{material.processing_status}")
            except Exception:
                pass
        raise
