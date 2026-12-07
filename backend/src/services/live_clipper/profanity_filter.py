"""Hybrid Profanity & Context-Risk Filter for Live Clips.

Combines:
1. Local ``better-profanity`` dictionary (with harmless commentary/gaming words
   whitelisted) + explicit bad-word stems + Whisper-masked token matching
   (e.g. ``f***``, ``f***ing``) at <1ms and 0 AI tokens.
2. Context-aware ``extra_censor_phrases`` supplied by Gemini inside its existing
   moment-detection response (``censor_words``), matching single words or exact
   multi-word phrases (e.g. ``"10 year old"`` only when dangerous in context).
"""

from __future__ import annotations

import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_EXACT_BAD_WORDS = {
    "fuck", "fucked", "fucker", "fuckers", "fucking", "fuckin", "fucks", "fuk", "fk",
    "motherfucker", "motherfuckers", "motherfucking", "clusterfuck", "dumbass", "jackass",
    "smartass", "asshole", "assholes",
    "shit", "shits", "shitting", "shitty", "shithead", "bullshit", "horseshit", "dipshit", "batshit", "apeshit",
    "bitch", "bitches", "bitching", "bitchy", "sonofabitch",
    "cunt", "cunts", "bastard", "bastards", "dick", "dicks", "dickhead", "cock", "cocks", "cocksucker",
    "pussy", "pussies", "whore", "whores", "slut", "sluts", "skank",
    "retard", "retards", "retarded", "faggot", "faggots", "fag", "fags",
    "nigger", "niggers", "nigga", "niggas", "tranny", "chink", "spic", "kike", "dyke",
}

# Whisper often transcribes profanity with asterisks like f***, f***ing, s***, b****, r*****.
_MASKED_PROFANITY_RE = re.compile(
    r"^(?:f\*+(?:ing|in|er|ers|ed|s)?|sh?\*+t?(?:ty|ting|s)?|b\*+(?:es|ing)?|c\*+(?:ts?)?|d\*+k|p\*+y|r\*+(?:ed|s)?|n\*+(?:s|a)?|a\*+hole)$",
    re.IGNORECASE,
)

# Mild/normal words in better-profanity's default 916-word set that appear safely
# in normal gaming, news, and reaction commentary (never censor unless Gemini flags in context).
_SAFE_WHITELIST = [
    "arian", "aryan", "ass", "asses", "booty", "bra", "breasts", "boob", "boobs",
    "butt", "cowgirl", "cowgirls", "crap", "damn", "damned", "dammit", "dong",
    "drunk", "dummy", "enlargement", "erect", "erotic", "fart", "fat", "fatass",
    "foobar", "fubar", "gay", "gays", "god", "goddam", "goddamn", "goddammit",
    "goddamned", "hell", "he11", "herpes", "hitler", "hiv", "hooch", "homo",
    "hump", "humped", "humping", "jerk", "kill", "klan", "kkk", "len", "leper",
    "lesbian", "lesbians", "lmao", "lmfao", "moron", "murder", "naked", "nazi",
    "nazism", "nimrod", "ninny", "nude", "nudes", "omg", "organ", "ovary",
    "panties", "panty", "pawn", "pee", "peepee", "piss", "pissed", "playboy",
    "pms", "poop", "pot", "potty", "prude", "queer", "queers", "rectal", "rectum",
    "reich", "revue", "rum", "sadism", "sadist", "schizo", "screw", "screwed",
    "screwing", "scum", "seaman", "seamen", "sex", "sexual", "shoot", "slave",
    "sniper", "souse", "soused", "stfu", "stoned", "strip", "stroke", "stupid",
    "suck", "sucked", "sucking", "tampon", "testicle", "thug", "tinkle", "trashy",
    "turd", "ugly", "undies", "urinal", "urine", "uterus", "uzi", "virgin",
    "vodka", "vomit", "vulgar", "weed", "weirdo", "willy", "willies", "woody", "wtf",
]

_TOKEN_STRIP_RE = re.compile(r"^[^a-zA-Z0-9*]+|[^a-zA-Z0-9*]+$")
_BP_LOCK = threading.Lock()
_BP_ENGINE = None


def _get_better_profanity():
    global _BP_ENGINE
    if _BP_ENGINE is not None:
        return _BP_ENGINE
    with _BP_LOCK:
        if _BP_ENGINE is None:
            try:
                from better_profanity import Profanity
                eng = Profanity()
                eng.load_censor_words(whitelist_words=_SAFE_WHITELIST)
                _BP_ENGINE = eng
            except Exception:
                _BP_ENGINE = False
    return _BP_ENGINE


def _normalize_token(raw_word: str) -> str:
    return _TOKEN_STRIP_RE.sub("", (raw_word or "").strip()).lower()


def _split_phrase_tokens(phrase: str) -> List[str]:
    clean = re.sub(r"[-_/]+", " ", (phrase or "").strip().lower())
    out: List[str] = []
    for part in clean.split():
        tok = _normalize_token(part)
        if tok:
            out.append(tok)
    return out


def is_profane_word(raw_word: str) -> bool:
    """Return True if a single token is profanity, a slur, or Whisper-masked profanity."""
    tok = _normalize_token(raw_word)
    if not tok:
        return False
    if tok in _EXACT_BAD_WORDS:
        return True
    if "*" in tok and _MASKED_PROFANITY_RE.match(tok):
        return True
    bp = _get_better_profanity()
    if bp and bp.contains_profanity(tok):
        return True
    return False


def get_profane_token_indices(
    raw_tokens: Sequence[str],
    extra_censor_phrases: Optional[Sequence[str]] = None,
) -> Set[int]:
    """Return token indices matching local profanity rules OR exact Gemini context phrases."""
    flagged: Set[int] = set()
    norm_toks: List[str] = []
    for idx, raw in enumerate(raw_tokens):
        tok = _normalize_token(raw)
        norm_toks.append(tok)
        if is_profane_word(raw):
            flagged.add(idx)

    if not extra_censor_phrases or not norm_toks:
        return flagged

    # Flatten hyphenated tokens per index (e.g., "10-year-old" -> ["10","year","old"])
    sub_tokens: List[str] = []
    sub_to_idx: List[int] = []
    for idx, raw in enumerate(raw_tokens):
        parts = _split_phrase_tokens(raw)
        if not parts:
            parts = [""]
        for p in parts:
            sub_tokens.append(p)
            sub_to_idx.append(idx)

    for phrase in extra_censor_phrases:
        p_toks = _split_phrase_tokens(str(phrase))
        k = len(p_toks)
        if k == 0:
            continue
        if k == 1:
            target = p_toks[0]
            for s_pos, s_tok in enumerate(sub_tokens):
                if s_tok == target:
                    flagged.add(sub_to_idx[s_pos])
            continue
        limit = len(sub_tokens) - k + 1
        for i in range(max(0, limit)):
            if sub_tokens[i : i + k] == p_toks:
                for j in range(i, i + k):
                    flagged.add(sub_to_idx[j])

    return flagged


def mask_profane_word(raw_word: str) -> str:
    """Replace an unmasked word with first letter + asterisks while keeping punctuation."""
    raw = (raw_word or "").strip()
    m = re.match(r"^([^a-zA-Z0-9*]*)([a-zA-Z0-9*]+)([^a-zA-Z0-9*]*)$", raw)
    if not m:
        return "***"
    prefix, core, suffix = m.groups()
    if "*" in core:
        return raw
    masked = core[0] + ("*" * max(2, len(core) - 1))
    return f"{prefix}{masked}{suffix}"


def censor_profanity_text(
    text: str,
    extra_censor_phrases: Optional[Sequence[str]] = None,
) -> str:
    """Mask any profane words or context-flagged phrases inside a string."""
    if not text:
        return ""
    tokens = text.split()
    flagged = get_profane_token_indices(tokens, extra_censor_phrases=extra_censor_phrases)
    if not flagged:
        return " ".join(tokens)
    return " ".join(mask_profane_word(w) if idx in flagged else w for idx, w in enumerate(tokens))


def extract_profanity_intervals(
    segments: Sequence[Dict[str, Any]],
    start_s: float,
    end_s: float,
    pad_before_s: float = 0.05,
    pad_after_s: float = 0.06,
    merge_gap_s: float = 0.15,
    max_intervals: int = 40,
    extra_censor_phrases: Optional[Sequence[str]] = None,
) -> List[Tuple[float, float]]:
    """Return clip-relative (start, end) intervals in seconds for bad words/phrases in ``segments``."""
    clip_dur = max(0.0, float(end_s) - float(start_s))
    if clip_dur <= 0.0 or not segments:
        return []

    word_items: List[Tuple[str, float, float]] = []
    for seg in segments:
        ss = float(seg.get("start", 0.0))
        se = float(seg.get("end", 0.0))
        if se <= start_s or ss >= end_s:
            continue
        words = seg.get("words")
        if words:
            for w in words:
                ws = float(w.get("start", ss))
                we = float(w.get("end", se))
                if we <= start_s or ws >= end_s:
                    continue
                word_items.append((str(w.get("word", "")), ws, we))

    if not word_items:
        return []

    flagged = get_profane_token_indices(
        [item[0] for item in word_items],
        extra_censor_phrases=extra_censor_phrases,
    )
    if not flagged:
        return []

    raw_ranges: List[Tuple[float, float]] = []
    for idx in sorted(flagged):
        _, ws, we = word_items[idx]
        rel_s = max(0.0, (ws - start_s) - pad_before_s)
        rel_e = min(clip_dur, max(rel_s + 0.12, (we - start_s) + pad_after_s))
        raw_ranges.append((rel_s, rel_e))

    merged: List[Tuple[float, float]] = []
    for rs, re_t in raw_ranges:
        if not merged:
            merged.append((round(rs, 3), round(re_t, 3)))
        else:
            ps, pe = merged[-1]
            if rs - pe <= merge_gap_s:
                merged[-1] = (ps, round(max(pe, re_t), 3))
            else:
                merged.append((round(rs, 3), round(re_t, 3)))

    return merged[:max_intervals]
