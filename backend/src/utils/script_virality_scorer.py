"""Universal Script & Topic Virality Scorer.

Trained on 5,460 deduplicated YouTube Shorts across 7 evergreen niches:
- crime_justice_karen (median 2.7M views)
- tech_ai_future (median 2.6M views)
- creator_internet_drama (median 1.0M views)
- money_career_scam (median 132K views)
- relationship_dating_drama (median 107.5K views)
- politics_society (median 75.5K views)
- gaming_industry (median 558 views)

Scores any clip transcript + title/description on:
1. Universal cross-niche speech patterns (pattern-interrupts, open loops, pacing, hook strength)
2. Topic recognition (`detected_topics`) + empirical `topic_heat_bonus`
3. Penalties for filler/vague starts and chat-dependent references
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Empirical topic keyword map & heat bonus (0..12) from 5,460-Short 7-niche study
NICHE_TOPIC_KEYWORDS: Dict[str, List[str]] = {
    "crime_justice_karen": [
        "arrest", "arrested", "police", "cop", "cops", "bodycam", "prison", "jail",
        "courtroom", "judge", "lawsuit", "sued", "karen", "entitled", "karma",
        "shoplifting", "crime", "criminal", "guilty", "verdict", "sentenced", "felony",
    ],
    "tech_ai_future": [
        "ai", "artificial intelligence", "chatgpt", "openai", "claude", "gemini",
        "robot", "robotics", "automation", "algorithm", "software", "tech", "silicon valley",
        "nvidia", "apple", "tesla", "quantum", "future", "replacing jobs",
    ],
    "creator_internet_drama": [
        "youtuber", "streamer", "twitch", "tiktoker", "influencer", "exposed", "cancelled",
        "canceled", "hypocrisy", "clout", "drama", "apology", "banned", "demonetized",
        "mrbeast", "kick", "youtube", "creator", "subscribers", "views",
    ],
    "money_career_scam": [
        "scam", "scammer", "fraud", "ponzi", "crypto", "bitcoin", "money", "millionaire",
        "billionaire", "rich", "poor", "salary", "fired", "layoffs", "job", "career",
        "debt", "bankrupt", "tax", "taxes", "rent", "invest", "stock",
    ],
    "relationship_dating_drama": [
        "dating", "cheating", "cheated", "marriage", "divorce", "wife", "husband",
        "girlfriend", "boyfriend", "red flag", "red flags", "breakup", "toxic",
        "relationship", "loyal", "loyalty", "men", "women",
    ],
    "politics_society": [
        "government", "law", "laws", "free speech", "censorship", "president", "election",
        "congress", "senate", "policy", "taxpayer", "culture", "society", "protest",
        "rights", "constitution", "border", "economy",
    ],
    "gaming_industry": [
        "game", "games", "gaming", "devs", "developer", "developers", "studio",
        "steam", "playstation", "xbox", "nintendo", "boycott", "microtransactions",
        "dlc", "patch", "nerf", "buff", "esports", "gta",
    ],
}

NICHE_TOPIC_HEAT_BONUS: Dict[str, float] = {
    "crime_justice_karen": 12.0,
    "tech_ai_future": 11.0,
    "creator_internet_drama": 8.0,
    "money_career_scam": 5.0,
    "relationship_dating_drama": 4.0,
    "politics_society": 3.0,
    "gaming_industry": 1.0,
    "gameplay_callout": -10.0,
    "other": 0.0,
}

# Cross-niche speech patterns winning in >= 3-6 of 7 niches
CROSS_NICHE_TRIGGERS: Dict[str, float] = {
    "wait": 6.0,
    "weird": 5.0,
    "guess": 5.0,
    "why": 4.0,
    "how many": 6.0,
    "you guys": 4.0,
    "one of": 4.0,
    "you think": 4.5,
    "can you": 4.0,
    "actually": 3.0,
    "literally": 3.0,
    "insane": 4.0,
    "crazy": 3.5,
    "exposed": 5.0,
    "illegal": 5.0,
    "secret": 4.5,
    "truth": 4.0,
    "never": 3.0,
    "always": 2.5,
}

FILLER_STARTS = (
    "um ", "uh ", "so yeah", "anyway", "okay so", "alright guys", "hey guys",
    "what's up guys", "yo chat", "chat ", "like i said",
)

VAGUE_STARTS = (
    "this is", "that is", "it is", "there is", "here is", "look at this",
)

CHAT_DEPENDENT_PHRASES = (
    "chat", "read chat", "donations", "subathon", "tts", "mods", "ban him",
    "clip that", "check discord",
)


def detect_topics(text: str) -> List[tuple[str, int]]:
    """Return matched (topic, hit_count) pairs ordered by hit count."""
    lower = text.lower()
    hits: List[tuple[str, int]] = []
    for niche, keywords in NICHE_TOPIC_KEYWORDS.items():
        count = 0
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", lower):
                count += 1
        if count > 0:
            hits.append((niche, count))
    hits.sort(key=lambda x: (-x[1], -NICHE_TOPIC_HEAT_BONUS.get(x[0], 0.0)))
    return hits


def score_clip_script(
    transcript: str,
    duration_seconds: float,
    title: str = "",
    description: str = "",
    sensory_passed: Optional[bool] = None,
    topic_niche: Optional[str] = None,
    content_mode: Optional[str] = None,
    self_contained_score: Optional[float] = None,
    hook_strength_score: Optional[float] = None,
    debate_trigger_score: Optional[float] = None,
) -> Dict[str, Any]:
    """Score a clip transcript + metadata using universal cross-niche patterns, semantic rubric, & topic heat."""
    clean = (transcript or "").strip()
    words = re.findall(r"[a-zA-Z0-9']+", clean)
    word_count = len(words)
    dur = max(1.0, float(duration_seconds or 1.0))
    pace_wps = round(word_count / dur, 2)

    lower_transcript = clean.lower()
    combined_text = f"{title} {description} {clean}".strip()

    # 1. Base score + Pace score (sweet spot: 2.2 - 4.2 wps)
    score = 42.0
    if 2.2 <= pace_wps <= 4.2:
        pace_bonus = 16.0
    elif 1.6 <= pace_wps < 2.2 or 4.2 < pace_wps <= 5.0:
        pace_bonus = 8.0
    else:
        pace_bonus = -6.0
    score += pace_bonus

    # 2. Opening hook check (first 12 words)
    first_12 = " ".join(w.lower() for w in words[:12])
    filler_start = any(lower_transcript.startswith(f) for f in FILLER_STARTS)
    vague_start = any(lower_transcript.startswith(v) for v in VAGUE_STARTS)
    if filler_start:
        score -= 12.0
    elif vague_start:
        score -= 5.0
    else:
        score += 6.0

    # 3. Chat dependence penalty
    chat_hits = sum(1 for p in CHAT_DEPENDENT_PHRASES if re.search(rf"\b{re.escape(p)}\b", lower_transcript))
    chat_dependent = chat_hits >= 2
    if chat_dependent:
        score -= 12.0

    # 4. Cross-niche speech triggers (capped low so stray single words never override full-script context)
    mode_norm = (content_mode or "").strip().lower()
    speech_signals: List[str] = []
    trigger_bonus = 0.0
    dominant_trigger = "none"
    best_trig_w = 0.0
    for trig, weight in CROSS_NICHE_TRIGGERS.items():
        if re.search(rf"\b{re.escape(trig)}\b", lower_transcript):
            speech_signals.append(trig)
            trigger_bonus += weight * 0.4
            if weight > best_trig_w:
                best_trig_w = weight
                dominant_trigger = trig
    if any(h in first_12 for h in ("how many", "you guys", "one of", "you think", "can you")):
        trigger_bonus += 2.5
    if mode_norm in ("gameplay_callout", "chat_banter"):
        trigger_bonus = 0.0
    trigger_bonus = min(8.0, trigger_bonus)
    score += trigger_bonus

    # 5. Universal Topic Recognition + Empirical Topic Heat Bonus
    if topic_niche and topic_niche in NICHE_TOPIC_HEAT_BONUS:
        detected_topics = [topic_niche]
        topic_heat_bonus = NICHE_TOPIC_HEAT_BONUS[topic_niche]
        score += topic_heat_bonus
    else:
        topic_hits = detect_topics(combined_text)
        detected_topics = [n for n, _ in topic_hits]
        topic_heat_bonus = 0.0
        if topic_hits:
            top_niche, top_count = topic_hits[0]
            base_heat = NICHE_TOPIC_HEAT_BONUS.get(top_niche, 0.0)
            topic_heat_bonus = round(base_heat if top_count >= 2 else base_heat * 0.35, 1)
            score += topic_heat_bonus

    # 5b. Semantic Content Mode & Rubric Adjustment (full-script context > single words)
    if mode_norm == "gameplay_callout":
        score -= 18.0
    elif mode_norm in ("chat_banter", "stream_chatter"):
        score -= 18.0
    elif mode_norm in ("reaction_opinion", "story_rant"):
        score += 5.0

    if self_contained_score is not None and hook_strength_score is not None and debate_trigger_score is not None:
        semantic_avg = (float(self_contained_score) + float(hook_strength_score) + float(debate_trigger_score)) / 3.0
        score = (score * 0.35) + (semantic_avg * 0.65)

    # 6. Sensory bonus if provided
    if sensory_passed is True:
        score += 4.0
    elif sensory_passed is False:
        score -= 4.0

    final_score = round(max(0.0, min(100.0, score)), 1)
    if final_score >= 80:
        tier = "S"
    elif final_score >= 65:
        tier = "A"
    elif final_score >= 50:
        tier = "B"
    else:
        tier = "C"

    return {
        "score": final_score,
        "tier": tier,
        "pace_wps": pace_wps,
        "word_count": word_count,
        "filler_start": filler_start,
        "vague_start": vague_start,
        "chat_dependent": chat_dependent,
        "dominant_trigger": dominant_trigger,
        "speech_signals": speech_signals[:8],
        "detected_topics": detected_topics[:3],
        "topic_heat_bonus": topic_heat_bonus,
        "breakdown": {
            "pace_bonus": pace_bonus,
            "trigger_bonus": round(trigger_bonus, 1),
            "topic_heat_bonus": topic_heat_bonus,
        },
    }
