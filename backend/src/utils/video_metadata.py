import os
import subprocess
import shutil
import logging
from pathlib import Path
from typing import List, Optional, Dict

logger = logging.getLogger(__name__)

import re

STREAMER_TAGS: Dict[str, List[str]] = {}

STREAMER_PROFILES: Dict[str, Dict[str, str]] = {}

DEFAULT_TAKEDOWN_EMAIL = os.getenv("TAKEDOWN_EMAIL", "contact@example.com")

GLOBAL_CORE_TAGS = ["#shorts", "#twitch", "#kick", "#streamer", "#funny", "#viral", "#clips", "#trending", "#fyp"]

def get_streamer_profile(
    streamer_name: str,
    channel_handle: Optional[str] = None,
    channel_url: Optional[str] = None
) -> Dict[str, str]:
    """Resolves rich profile info (display name, @handle, stream url) for attribution."""
    clean = re.sub(r"[^a-zA-Z0-9]", "", streamer_name).lower() if streamer_name else ""
    for key, prof in STREAMER_PROFILES.items():
        if key in clean or clean in key:
            return prof
    handle = channel_handle or (f"@{clean}" if clean else "@streamer")
    if not handle.startswith("@"):
        handle = f"@{handle}"
    url = channel_url or f"https://www.twitch.tv/{clean}"
    return {
        "display_name": streamer_name.title() if streamer_name else "Streamer",
        "handle": handle,
        "youtube": handle,
        "url": url
    }

_TITLE_PROPER_NAMES: Dict[str, str] = {}

_TOPIC_HASHTAGS = [
    (("gta 6", "gta6", "gta vi", "rockstar"), "#GTA6"),
    (("trump", "election", "voting", "uniparty", "politics", "senate", "governor"), "#Politics"),
    (("nvidia", "jensen huang", "nvda", "ai ", "gpu"), "#Tech"),
    (("csgo", "cs2", "skin", "crate", "gambl"), "#CS2"),
    (("wow", "world of warcraft", "blizzard", "azeroth"), "#WoW"),
    (("twitch", "kick", "stream", "chat"), "#Twitch"),
    (("tiktok", "viral", "react"), "#Reaction"),
]


def format_clean_youtube_title(title: str, streamer_name: str = "") -> str:
    """Normalizes spacing and removes trailing #shorts from visible YouTube titles."""
    cleaned = re.sub(r"\s*#shorts\b", "", (title or "").strip(), flags=re.IGNORECASE).strip()
    if not cleaned:
        cleaned = f"{streamer_name or 'Streamer'} Stream Moment"

    for raw, proper in _TITLE_PROPER_NAMES.items():
        cleaned = re.sub(rf"\b{re.escape(raw)}\b", proper, cleaned, flags=re.IGNORECASE)

    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned[:95].rstrip()


def _extract_clean_summary(title: str, streamer_name: str, hook_text: str, reasoning: str) -> str:
    """Builds a natural 1-2 sentence context line from title + spoken quote (never internal AI reasoning)."""
    prof = get_streamer_profile(streamer_name)
    display = prof["display_name"].split(" (")[0]
    clean_t = format_clean_youtube_title(title, streamer_name)

    spoken = re.sub(r"\s+", " ", (hook_text or "").strip())
    # Only include a short spoken quote if it looks like real speech (no timestamps/jargon)
    if (
        len(spoken.split()) >= 6
        and not re.search(r"\b(intensity|ratio|kinetic|midpoint|retention|sensory|virality)\b", spoken, re.IGNORECASE)
        and not re.search(r"\[\d{1,2}:\d{2}\]", spoken)
    ):
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", spoken) if len(s.strip().split()) >= 4]
        quote = (sentences[0] if sentences else spoken)[:140].rstrip(" ,;:-")
        if quote and quote[-1] not in ".!?":
            quote += "..."
        return f'{display} reacts live on stream — {clean_t}. "{quote}"'

    return f"{display} reacts live on stream: {clean_t}."


def _build_targeted_hashtags(streamer_name: str, context_text: str) -> str:
    """Selects 3-5 focused creator + topic hashtags ending with #Shorts."""
    prof = get_streamer_profile(streamer_name)
    handle_tag = "#" + re.sub(r"[^a-zA-Z0-9]", "", prof["display_name"].split(" (")[0])
    tags = [handle_tag] if len(handle_tag) > 1 else []

    lower_ctx = context_text.lower()
    for keywords, hashtag in _TOPIC_HASHTAGS:
        if hashtag not in tags and any(k in lower_ctx for k in keywords):
            tags.append(hashtag)
        if len(tags) >= 4:
            break

    if "#Shorts" not in tags:
        tags.append("#Shorts")
    return " ".join(tags[:10])


def build_viral_youtube_description(
    title: str,
    streamer_name: str,
    hook_text: str = "",
    reasoning: str = "",
    channel_handle: Optional[str] = None,
    channel_url: Optional[str] = None,
    takedown_email: Optional[str] = None,
    custom_tags: Optional[List[str]] = None
) -> str:
    """
    Constructs a semantic, high-CTR YouTube Shorts description:
    1. Concise 1-2 sentence topic summary for YouTube's content classifier.
    2. Streamer attribution with @handle and channel link.
    3. Fair Use disclaimer with takedown email.
    4. 3-5 focused creator + topic hashtags (including #Shorts).
    """
    prof = get_streamer_profile(streamer_name, channel_handle, channel_url)
    email = takedown_email or DEFAULT_TAKEDOWN_EMAIL
    clean_title = format_clean_youtube_title(title, streamer_name)
    summary = _extract_clean_summary(clean_title, streamer_name, hook_text, reasoning)
    hashtags = _build_targeted_hashtags(streamer_name, f"{clean_title} {summary} {hook_text}")

    desc = f"""{summary}

🎮 {prof['display_name']} ({prof['handle']})
📺 Watch: {prof['url']}

Copyright Disclaimer Under Section 107 of the Copyright Act 1976. For removal: {email}

{hashtags}"""
    return desc.strip()

def get_streamer_tags(streamer_name: str) -> List[str]:
    """Return focused, creator-derived search tags."""
    clean = re.sub(r"[^a-zA-Z0-9]", "", streamer_name or "").lower()
    if not clean:
        return []
    custom = [t.lstrip("#") for t in STREAMER_TAGS.get(clean, [])]
    if custom:
        return custom
    return [clean, f"{clean} clips", f"{clean} highlights"]

def strip_and_embed_video_metadata(
    video_path: Path,
    title: str,
    streamer_name: str,
    custom_tags: Optional[List[str]] = None,
    description: Optional[str] = None
) -> bool:
    """
    1. Removes all previous encoder metadata (-map_metadata -1).
    2. Keeps file headers 100% clean with zero spam tag injections.
    Replaces video_path in-place atomically.
    """
    if not video_path.exists():
        logger.warning("strip_and_embed_video_metadata: Video file not found: %s", video_path)
        return False

    temp_out = video_path.with_name(f"meta_clean_{video_path.name}")
    
    cmd = [
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-map_metadata", "-1",
        "-c", "copy",
        "-metadata", f"title={title}",
        "-metadata", f"artist={streamer_name}",
        "-metadata:s:v:0", "handler_name=VideoHandler",
        "-metadata:s:v:0", "language=eng",
        "-metadata:s:a:0", "language=eng",
        str(temp_out)
    ]
    
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        if temp_out.exists() and temp_out.stat().st_size > 1000:
            shutil.move(str(temp_out), str(video_path))
            logger.info("Successfully stripped and embedded metadata for %s into %s", streamer_name, video_path.name)
            return True
        else:
            logger.warning("Metadata embed output was empty: %s", temp_out)
            if temp_out.exists():
                temp_out.unlink(missing_ok=True)
            return False
    except Exception as e:
        logger.error("Failed to embed metadata into %s: %s", video_path, e)
        if temp_out.exists():
            temp_out.unlink(missing_ok=True)
        return False
