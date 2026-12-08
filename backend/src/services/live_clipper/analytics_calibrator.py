"""Weak-Supervision Channel Analytics Calibrator from Uploaded YouTube Shorts."""

from __future__ import annotations

import os
import json
import logging
import subprocess
import time
from pathlib import Path
from statistics import median
from typing import Any, Dict, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CALIBRATION_PATH = Path(__file__).resolve().parent / "channel_calibration.json"
DEFAULT_CHANNEL_SHORTS_URL = os.getenv("YOUTUBE_CHANNEL_SHORTS_URL", "").strip()
_CACHE_TTL_S = 12 * 3600


def _duration_bucket(dur: float) -> str:
    if dur < 60.0:
        return "30_60"
    if dur <= 120.0:
        return "60_120"
    return "120_175"


def load_calibration() -> Dict[str, Any]:
    if CALIBRATION_PATH.exists():
        try:
            return json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"updated_at": 0, "topic_bonuses": {}, "duration_bonuses": {}}


def get_channel_calibration_bonus(topic_niche: Optional[str], duration_s: float) -> float:
    """Return learned (-6..+8) adjustment based on your uploaded Shorts' real YouTube views."""
    cal = load_calibration()
    bonus = 0.0
    if topic_niche:
        bonus += float((cal.get("topic_bonuses") or {}).get(topic_niche, 0.0))
    bucket = _duration_bucket(float(duration_s or 60.0))
    bonus += float((cal.get("duration_bonuses") or {}).get(bucket, 0.0))
    return round(max(-6.0, min(8.0, bonus)), 1)


async def refresh_channel_calibration_if_stale(
    db: AsyncSession,
    channel_shorts_url: str = DEFAULT_CHANNEL_SHORTS_URL,
) -> Dict[str, Any]:
    """Fetch recent uploaded Shorts views via yt-dlp --flat-playlist and update topic/duration weights."""
    cal = load_calibration()
    if not channel_shorts_url:
        return cal
    now = time.time()
    if now - float(cal.get("updated_at") or 0) < _CACHE_TTL_S:
        return cal

    ytdlp = Path(__file__).resolve().parents[3] / ".venv" / "bin" / "yt-dlp"
    ytdlp_cmd = str(ytdlp) if ytdlp.exists() else "yt-dlp"

    yt_views_by_title: Dict[str, int] = {}
    try:
        res = subprocess.run(
            [ytdlp_cmd, "--flat-playlist", "--playlist-end", "80", "--dump-json", "--no-warnings", channel_shorts_url],
            capture_output=True, text=True, timeout=30,
        )
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                t = (obj.get("title") or "").strip().lower()
                vc = int(obj.get("view_count") or 0)
                if t and vc > 0:
                    yt_views_by_title[t] = vc
            except Exception:
                pass
    except Exception as e:
        logger.debug("Channel analytics fetch skipped: %s", e)
        return cal

    if len(yt_views_by_title) < 5:
        cal["updated_at"] = now
        CALIBRATION_PATH.write_text(json.dumps(cal, indent=2), encoding="utf-8")
        return cal

    matched = []
    try:
        rows = (
            await db.execute(
                text("SELECT hook_title, duration, workflow_meta FROM generated_clips WHERE hook_title IS NOT NULL ORDER BY created_at DESC LIMIT 200")
            )
        ).fetchall()
        for r in rows:
            t_norm = (r.hook_title or "").strip().lower()
            if t_norm in yt_views_by_title:
                meta = r.workflow_meta if isinstance(r.workflow_meta, dict) else json.loads(r.workflow_meta or "{}")
                matched.append({
                    "views": yt_views_by_title[t_norm],
                    "topic": meta.get("topic_niche") or "other",
                    "bucket": _duration_bucket(float(r.duration or 60.0)),
                })
    except Exception as e:
        logger.debug("Channel calibration DB match failed: %s", e)

    if len(matched) < 5:
        cal["updated_at"] = now
        CALIBRATION_PATH.write_text(json.dumps(cal, indent=2), encoding="utf-8")
        return cal

    overall_med = max(1.0, median(m["views"] for m in matched))
    topic_groups: Dict[str, list[int]] = {}
    dur_groups: Dict[str, list[int]] = {}
    for m in matched:
        topic_groups.setdefault(m["topic"], []).append(m["views"])
        dur_groups.setdefault(m["bucket"], []).append(m["views"])

    topic_bonuses = {}
    for k, vs in topic_groups.items():
        if len(vs) >= 2:
            ratio = median(vs) / overall_med
            topic_bonuses[k] = round(max(-4.0, min(5.0, (ratio - 1.0) * 3.0)), 1)

    dur_bonuses = {}
    for k, vs in dur_groups.items():
        if len(vs) >= 2:
            ratio = median(vs) / overall_med
            dur_bonuses[k] = round(max(-2.0, min(3.0, (ratio - 1.0) * 2.0)), 1)

    cal = {
        "updated_at": now,
        "matched_clips": len(matched),
        "overall_median_views": overall_med,
        "topic_bonuses": topic_bonuses,
        "duration_bonuses": dur_bonuses,
    }
    CALIBRATION_PATH.write_text(json.dumps(cal, indent=2), encoding="utf-8")
    logger.info("Updated channel analytics calibration from %d matched Shorts (median %.0f views)", len(matched), overall_med)
    return cal
