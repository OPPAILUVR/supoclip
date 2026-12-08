#!/usr/bin/env python3
"""
Upload Pre-Flight Checklist Validator for SupoClip.

Implements every check from upload_checklist.md as executable Python code.
The upload worker calls `run_preflight(clip, description, thumb_path)` before
touching YouTube. If ANY check fails, the clip stays local.

Checklist sections:
  1. Video File Integrity
  2. Duration
  3. Title
  4. Description
  5. Thumbnail
  6. Allowed Streamers
  7-10. (Visibility, Timing, Duplicates, Metadata are enforced at upload time)
"""

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

logger = logging.getLogger("PreflightChecklist")

# ─── Section 6: Streamer Allow / Block Filtering (User-Configurable via .env) ───
def _parse_csv_env(name: str) -> set[str]:
    raw = os.environ.get(name, "")
    return {item.strip().lower().lstrip("@") for item in raw.split(",") if item.strip()}


APPROVED_STREAMERS: set[str] = _parse_csv_env("APPROVED_STREAMERS")
BLOCKED_STREAMERS: set[str] = _parse_csv_env("BLOCKED_STREAMERS")


def _is_streamer_in_db(streamer_name: str) -> bool:
    """Check if streamer is an active monitored streamer in PostgreSQL database."""
    if not streamer_name:
        return False
    try:
        import psycopg2
        db_url = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/supoclip")
        clean_url = db_url.replace("+asyncpg", "")
        conn = psycopg2.connect(clean_url, connect_timeout=3)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM live_streamers WHERE is_active = true AND (LOWER(name) = %s OR LOWER(channel_handle) LIKE %s)",
                (streamer_name.lower(), f"%{streamer_name.lower()}%")
            )
            found = cur.fetchone() is not None
        conn.close()
        return found
    except Exception:
        return False


class CheckResult:
    """One pass/fail result from a single checklist item."""
    def __init__(self, section: str, check: str, passed: bool, detail: str = ""):
        self.section = section
        self.check = check
        self.passed = passed
        self.detail = detail

    def __repr__(self):
        status = "✅" if self.passed else "❌"
        return f"{status} [{self.section}] {self.check}: {self.detail}"


def _probe_video(file_path: Path) -> Optional[Dict]:
    """Run ffprobe and return parsed JSON, or None on failure."""
    try:
        cmd = [
            "ffprobe", "-v", "quiet",
            "-print_format", "json",
            "-show_format", "-show_streams",
            str(file_path)
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            return json.loads(result.stdout)
    except Exception as e:
        logger.warning("ffprobe failed for %s: %s", file_path, e)
    return None


def run_preflight(
    clip: Dict[str, Any],
    description: str,
    thumb_path: Optional[Path],
    file_path: Path,
) -> Tuple[bool, List[CheckResult]]:
    """
    Runs the full pre-flight checklist against a clip BEFORE it touches YouTube.

    Returns:
        (all_passed: bool, results: list of CheckResult)
    """
    results: List[CheckResult] = []

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 1: Video File Integrity
    # ═══════════════════════════════════════════════════════════════════

    # 1a. File exists
    file_exists = file_path.exists()
    results.append(CheckResult("File Integrity", "File exists on disk", file_exists,
                               str(file_path) if file_exists else f"MISSING: {file_path}"))
    if not file_exists:
        # Can't run remaining checks without the file
        return False, results

    # 1b. File is not empty
    file_size = file_path.stat().st_size
    not_empty = file_size > 0
    results.append(CheckResult("File Integrity", "File is not empty", not_empty,
                               f"{file_size:,} bytes"))

    # 1c & 1d. Has video stream + Has audio stream + duration
    probe = _probe_video(file_path)
    has_video = False
    has_audio = False
    duration = 0.0

    if probe:
        streams = probe.get("streams", [])
        for s in streams:
            if s.get("codec_type") == "video":
                has_video = True
            if s.get("codec_type") == "audio":
                has_audio = True
        fmt = probe.get("format", {})
        try:
            duration = float(fmt.get("duration", 0))
        except (ValueError, TypeError):
            duration = 0.0
    else:
        results.append(CheckResult("File Integrity", "ffprobe readable", False,
                                   "ffprobe returned no data"))
        return False, results

    results.append(CheckResult("File Integrity", "Has video stream", has_video,
                               "video track found" if has_video else "NO VIDEO TRACK"))
    results.append(CheckResult("File Integrity", "Has audio stream", has_audio,
                               "audio track found" if has_audio else "NO AUDIO TRACK — zero-audio clips must never upload"))

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 2: Duration
    # ═══════════════════════════════════════════════════════════════════

    min_ok = duration >= 30.0
    results.append(CheckResult("Duration", "Minimum 30 seconds", min_ok,
                               f"{duration:.1f}s" + ("" if min_ok else " — TOO SHORT, rejected")))

    context_ok = 30.0 <= duration <= 180.0
    results.append(CheckResult("Duration", "Context-appropriate length (30–180s)", context_ok,
                               f"{duration:.1f}s" + ("" if context_ok else " — outside preferred range (soft warning)")))
    # Duration 30-180s complies with YouTube Shorts official 3-minute limit (expanded Oct 2024).

    shorts_ok = duration <= 180.0
    results.append(CheckResult("Duration", "Under 180 seconds (YouTube Shorts 3-min limit)", shorts_ok,
                               f"{duration:.1f}s" + ("" if shorts_ok else " — EXCEEDS 180s, cannot be a Short")))

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 3: Title
    # ═══════════════════════════════════════════════════════════════════

    title = clip.get("title") or ""

    title_not_empty = len(title.strip()) > 0
    results.append(CheckResult("Title", "Title is not empty", title_not_empty,
                               f"'{title[:50]}'" if title_not_empty else "EMPTY TITLE"))

    has_shorts_tag = "#shorts" in title.lower() or "#shorts" in description.lower()
    results.append(CheckResult("Title", "Includes #Shorts tag (title or description)", has_shorts_tag,
                               "yes" if has_shorts_tag else "missing #Shorts tag"))

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 4: Description
    # ═══════════════════════════════════════════════════════════════════

    desc_not_empty = len(description.strip()) > 50
    results.append(CheckResult("Description", "Description is not empty (>50 chars)", desc_not_empty,
                               f"{len(description)} chars" if desc_not_empty else f"ONLY {len(description)} chars — too short"))

    has_attribution = "🎮" in description
    results.append(CheckResult("Description", "Contains streamer attribution", has_attribution,
                               "found" if has_attribution else "MISSING streamer attribution line"))

    has_stream_link = "📺" in description
    results.append(CheckResult("Description", "Contains original stream link", has_stream_link,
                               "found" if has_stream_link else "MISSING stream link line"))

    has_fair_use = "Section 107" in description or "Copyright Disclaimer" in description
    results.append(CheckResult("Description", "Contains fair use disclaimer", has_fair_use,
                               "found" if has_fair_use else "MISSING Section 107 / Copyright Disclaimer"))

    # No hashtags check — user explicitly wants NO hashtags in descriptions

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 5: Thumbnail
    # ═══════════════════════════════════════════════════════════════════

    thumb_generated = thumb_path is not None and Path(thumb_path).exists()
    results.append(CheckResult("Thumbnail", "Thumbnail was generated", thumb_generated,
                               str(thumb_path) if thumb_generated else "NO THUMBNAIL FILE"))

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 6: Allowed Streamers
    # ═══════════════════════════════════════════════════════════════════

    streamer = (clip.get("workflow_meta") or {}).get("streamer", "").lower().strip()
    blocked = BLOCKED_STREAMERS | _parse_csv_env("BLOCKED_STREAMERS")
    approved = APPROVED_STREAMERS | _parse_csv_env("APPROVED_STREAMERS")
    streamer_blocked = streamer in blocked
    in_db = _is_streamer_in_db(streamer)
    streamer_approved = (
        in_db
        or (streamer in approved)
        or (not approved and bool(streamer) and streamer != "unknown")
    )

    if streamer_blocked:
        results.append(CheckResult("Allowed Streamers", "Streamer is allowed", False,
                                   f"BLOCKED: '{streamer}' is in BLOCKED_STREAMERS — do not upload"))
    elif streamer_approved:
        results.append(CheckResult("Allowed Streamers", "Streamer is allowed", True,
                                   f"'{streamer}' ✓"))
    else:
        results.append(CheckResult("Allowed Streamers", "Streamer is allowed", False,
                                   f"UNKNOWN: '{streamer}' is not active in DB or APPROVED_STREAMERS"))

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 9 (partial): DB cross-check
    # ═══════════════════════════════════════════════════════════════════

    meta = clip.get("workflow_meta") or {}
    already_uploaded = str(meta.get("uploaded", "")).lower() == "true"
    results.append(CheckResult("No Duplicates", "DB workflow_meta.uploaded is not true", not already_uploaded,
                               "not uploaded yet" if not already_uploaded else "ALREADY MARKED UPLOADED — skip"))

    # ═══════════════════════════════════════════════════════════════════
    # SECTION 10: Empirical Script Virality Gate (66-Short Rubric)
    # ═══════════════════════════════════════════════════════════════════

    clip_text = (clip.get("text") or "").strip()
    clip_words = clip_text.split()
    manual_priority = int(meta.get("upload_priority") or 0) > 0
    if len(clip_words) >= 80 and duration > 0:
        from src.utils.script_virality_scorer import score_clip_script
        sensory_ok = (meta.get("sensory_analysis") or {}).get("sensory_passed")
        sv = score_clip_script(
            transcript=clip_text,
            duration_seconds=duration,
            title=title,
            description=description,
            sensory_passed=sensory_ok if isinstance(sensory_ok, bool) else None,
        )
        script_ok = sv["score"] >= 65 or manual_priority
        results.append(
            CheckResult(
                "Script Quality",
                "Empirical script virality >= 65",
                script_ok,
                f"score={sv['score']}/100 (pace={sv['pace_wps']} w/s, filler={sv['filler_start']}, contrast={sv['contrast_hits']}, stance={sv['stance_hits']})",
            )
        )

    # ═══════════════════════════════════════════════════════════════════
    # VERDICT
    # ═══════════════════════════════════════════════════════════════════

    # Hard-fail checks (soft warning for 30-58s range is non-blocking)
    hard_fail_checks = [r for r in results if not r.passed and "Context-appropriate" not in r.check]
    all_passed = len(hard_fail_checks) == 0

    return all_passed, results


def log_checklist_results(results: List[CheckResult], clip_title: str) -> None:
    """Logs every checklist result for audit trail."""
    logger.info("┌─── PRE-FLIGHT CHECKLIST for '%s' ───", clip_title[:40])
    for r in results:
        logger.info("│ %s", r)
    passed = all(r.passed or "Context-appropriate" in r.check for r in results)
    if passed:
        logger.info("└─── ✅ ALL CHECKS PASSED — cleared for upload ───")
    else:
        failed = [r for r in results if not r.passed and "Context-appropriate" not in r.check]
        logger.error("└─── ❌ %d CHECK(S) FAILED — clip stays LOCAL ───", len(failed))
        for f in failed:
            logger.error("    BLOCKED BY: %s", f)
