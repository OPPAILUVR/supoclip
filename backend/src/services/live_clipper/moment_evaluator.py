"""Sliding AI Moment Detection, Sensory Scoring, Layout Rendering, & Thumbnailing."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ...ai import AntigravityDirectModel
from ...media.ffmpeg import ffprobe_has_audio, ffprobe_video_size
from ...media.layouts import build_live_clip_layout
from ...media.streamer_face_model import verify_rendered_clip_face_layout
from ...utils.motion_analyzer import analyze_visual_actions
from ...utils.script_virality_scorer import score_clip_script
from ...utils.sensory_analyzer import SensoryAnalyzer
from ...utils.video_metadata import get_streamer_tags, strip_and_embed_video_metadata
from ..thumbnail_generator import generate_viral_thumbnail
from .analytics_calibrator import get_channel_calibration_bonus, refresh_channel_calibration_if_stale
from .buffer_manager import (
    CLIPS_DIR,
    ActiveLiveSession,
    _ffmpeg_path,
    _ffprobe_path,
    _is_valid_mp4,
    clean_analysis_artifacts,
)
from .chat_tracker import get_chat_velocity_window
from .context_trimmer import apply_context_preroll_and_postroll
from .jump_cut_editor import apply_jump_cuts_ffmpeg, compute_keep_intervals, remap_segments_for_keep_intervals
from .multimodal_signals import analyze_audio_prosody, analyze_facecam_arousal, build_storyboard_grid
from .profanity_filter import censor_profanity_text, extract_profanity_intervals
from .streamer_repository import record_event
from .subtitles_and_titles import (
    _whisper_async_lock,
    build_live_clip_ass,
    get_whisper_model,
    sanitize_clip_hook_title,
)

logger = logging.getLogger(__name__)

_DEDUP_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", "of",
    "with", "is", "are", "was", "were", "be", "have", "has", "had", "do", "does",
    "did", "it", "this", "that", "i", "you", "he", "she", "they", "we", "so",
    "just", "like", "yeah", "uh", "um", "what", "when", "if", "not", "no", "yes",
}


def _content_words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if len(w) > 2 and w not in _DEDUP_STOPWORDS]


def _is_duplicate_transcript(candidate_text: str, recent_texts: List[str], word_thresh: float = 0.35, gram_thresh: float = 0.20) -> bool:
    """Return True if candidate_text substantially overlaps any recently clipped transcript."""
    cand_words = _content_words(candidate_text)
    if len(cand_words) < 6:
        return False
    cand_set = set(cand_words)
    cand_grams = {" ".join(cand_words[i : i + 4]) for i in range(max(0, len(cand_words) - 3))}
    for prev in recent_texts:
        prev_words = _content_words(prev)
        if len(prev_words) < 6:
            continue
        prev_set = set(prev_words)
        union = len(cand_set | prev_set)
        if union > 0 and (len(cand_set & prev_set) / union) >= word_thresh:
            return True
        if cand_grams:
            prev_grams = {" ".join(prev_words[i : i + 4]) for i in range(max(0, len(prev_words) - 3))}
            if prev_grams and (len(cand_grams & prev_grams) / min(len(cand_grams), len(prev_grams))) >= gram_thresh:
                return True
    return False


async def _load_recent_clip_state(db: AsyncSession, session: ActiveLiveSession) -> List[str]:
    """Load recent clip transcripts and restore cooldown/chunk watermark from DB across restarts."""
    recent_texts: List[str] = []
    try:
        res = await db.execute(
            text("""
                SELECT created_at, text, hook_title, workflow_meta
                FROM generated_clips
                WHERE task_id = :task_id
                ORDER BY created_at DESC
                LIMIT 20
            """),
            {"task_id": session.task_id},
        )
        rows = res.fetchall()
        for idx, row in enumerate(rows):
            created_at, hook_txt, hook_title, wf_meta = row
            meta_dict: Dict[str, Any] = {}
            if isinstance(wf_meta, dict):
                meta_dict = wf_meta
            elif isinstance(wf_meta, str) and wf_meta.strip():
                try:
                    meta_dict = json.loads(wf_meta)
                except Exception:
                    meta_dict = {}
            if idx == 0:
                if not session.last_clipped_time and created_at is not None:
                    try:
                        session.last_clipped_time = created_at.timestamp()
                    except Exception:
                        pass
                if not session.last_clipped_chunk and meta_dict.get("source_chunk_end"):
                    session.last_clipped_chunk = str(meta_dict["source_chunk_end"])
            stored_tx = str(meta_dict.get("clip_transcript") or "").strip()
            combined = f"{stored_tx} {hook_txt or ''} {hook_title or ''}".strip()
            if combined:
                recent_texts.append(combined)
    except Exception as e:
        logger.debug("Failed loading recent clip state for %s: %s", session.streamer_name, e)
    return recent_texts

DEFAULT_BGM_PATH = Path(__file__).resolve().parents[3] / "assets" / "bgm" / "default_bgm.mp3"
DEFAULT_BGM_VOLUME = 0.15
DEFAULT_SFX_PATH = Path(__file__).resolve().parents[3] / "assets" / "sfx" / "transition_whoosh.wav"


def _apply_cold_open_hook_and_sfx(
    clip_dest: Path,
    analysis_dir: Path,
    rel_start_s: float,
    rel_end_s: float,
    line1: str,
    line2: str,
) -> bool:
    """Prepend a 1.5-3.5s cold-open verdict hook with Cyan/White banner and transition SFX."""
    from PIL import Image, ImageDraw, ImageFont

    hook_dur = rel_end_s - rel_start_s
    if hook_dur < 1.2 or hook_dur > 4.5 or not (line1 or line2):
        return False

    banner_png = analysis_dir / f"hook_banner_{clip_dest.stem}.png"
    hook_final = analysis_dir / f"hook_final_{clip_dest.stem}.mp4"
    concat_txt = analysis_dir / f"hook_concat_{clip_dest.stem}.txt"
    merged_out = analysis_dir / f"hook_merged_{clip_dest.stem}.mp4"
    sfx_out = analysis_dir / f"hook_sfx_{clip_dest.stem}.mp4"

    try:
        w, h = ffprobe_video_size(clip_dest)
        if w <= 0 or h <= 0:
            w, h = 1080, 1920

        font_candidates = [
            "/System/Library/Fonts/Supplemental/Arial Black.ttf",
            "/System/Library/Fonts/Supplemental/Impact.ttf",
            "/Library/Fonts/Arial Bold.ttf",
        ]
        font_path = next((p for p in font_candidates if Path(p).exists()), None)
        font_hook = ImageFont.truetype(font_path, 62) if font_path else ImageFont.load_default()

        def _draw_stroked(draw_obj, text_val, cx, cy, fill_rgba):
            fnt = font_hook
            if font_path:
                sz = 62
                while sz > 32:
                    fnt = ImageFont.truetype(font_path, sz)
                    bbox = draw_obj.textbbox((0, 0), text_val, font=fnt)
                    if (bbox[2] - bbox[0]) <= (w - 80):
                        break
                    sz -= 4
            bbox = draw_obj.textbbox((0, 0), text_val, font=fnt)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw_obj.text(
                (cx - tw // 2, cy - th // 2),
                text_val,
                font=fnt,
                fill=fill_rgba,
                stroke_width=8,
                stroke_fill=(0, 0, 0, 255),
            )

        # Render the static RGBA banner once instead of running PIL over every video frame.
        banner_img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw_obj = ImageDraw.Draw(banner_img)
        if line1:
            _draw_stroked(draw_obj, line1.upper(), w // 2, 720, (56, 232, 255, 255))
        if line2:
            _draw_stroked(draw_obj, line2.upper(), w // 2, 805, (255, 255, 255, 255))
        banner_img.save(banner_png)

        subprocess.run(
            [
                _ffmpeg_path(), "-y",
                "-ss", f"{rel_start_s:.2f}", "-t", f"{hook_dur:.2f}",
                "-i", str(clip_dest),
                "-i", str(banner_png),
                "-filter_complex", "[0:v][1:v]overlay=0:0:eof_action=repeat[vout]",
                "-map", "[vout]", "-map", "0:a?",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                "-r", "60", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                "-c:a", "aac", "-b:a", "192k",
                str(hook_final),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        concat_txt.write_text(f"file '{hook_final}'\nfile '{clip_dest}'\n")
        subprocess.run(
            [_ffmpeg_path(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged_out)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        if DEFAULT_SFX_PATH.exists():
            delay_ms = int(max(0.0, hook_dur - 0.14) * 1000)
            subprocess.run(
                [
                    _ffmpeg_path(), "-y", "-i", str(merged_out), "-i", str(DEFAULT_SFX_PATH),
                    "-filter_complex", f"[1:a]adelay={delay_ms}|{delay_ms},volume=0.85[sfx];[0:a][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]",
                    "-map", "0:v:0", "-map", "[aout]",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(sfx_out),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            sfx_out.replace(clip_dest)
        else:
            merged_out.replace(clip_dest)
        return True
    except Exception as hook_err:
        logger.warning("Cold-open hook stitch failed for %s: %s", clip_dest.name, hook_err)
        return False
    finally:
        for tmp_p in (banner_png, hook_final, concat_txt, merged_out, sfx_out):
            tmp_p.unlink(missing_ok=True)


def _build_ffmpeg_render_cmd(
    temp_source: Path,
    video_filter: str,
    mode: str,
    subs_frag: Optional[str],
    has_audio: bool,
    encode_args: List[str],
    censor_intervals: Optional[List[Tuple[float, float]]] = None,
) -> List[str]:
    """Builds an FFmpeg render command with optional BGM and profanity audio bleeps."""
    use_bgm = has_audio and DEFAULT_BGM_PATH.exists()
    bleep_list = list(censor_intervals or []) if has_audio else []
    use_bleep = len(bleep_list) > 0

    cmd = [_ffmpeg_path(), "-y", "-i", str(temp_source)]
    next_idx = 1
    bgm_idx = None
    beep_idx = None
    if use_bgm:
        cmd.extend(["-stream_loop", "-1", "-i", str(DEFAULT_BGM_PATH)])
        bgm_idx = next_idx
        next_idx += 1
    if use_bleep:
        cmd.extend(["-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=44100"])
        beep_idx = next_idx
        next_idx += 1

    if mode == "complex":
        v_chain = f"{video_filter};[vout]{subs_frag}[v]" if subs_frag else video_filter
        v_out = "[v]" if subs_frag else "[vout]"
    else:
        vf = f"{video_filter},{subs_frag}" if subs_frag else video_filter
        v_chain = f"[0:v]{vf}[v]"
        v_out = "[v]"

    if use_bgm or use_bleep:
        a_parts: List[str] = []
        mix_inputs: List[str] = []
        if use_bleep:
            expr = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in bleep_list)
            a_parts.append(f"[0:a]volume='if({expr},0,1)':eval=frame[a_clean]")
            a_parts.append(f"[{beep_idx}:a]volume='if({expr},0.16,0)':eval=frame[a_beep]")
            mix_inputs.extend(["[a_clean]", "[a_beep]"])
        else:
            mix_inputs.append("[0:a]")
        if use_bgm:
            a_parts.append(f"[{bgm_idx}:a]volume={DEFAULT_BGM_VOLUME:.2f}[a_bgm]")
            mix_inputs.append("[a_bgm]")
        a_parts.append(
            f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:dropout_transition=2:normalize=0[aout]"
        )
        a_chain = ";".join(a_parts)
        cmd.extend(["-filter_complex", f"{v_chain};{a_chain}", "-map", v_out, "-map", "[aout]", "-c:a", "aac", "-b:a", "128k"])
    else:
        if mode == "complex" or subs_frag:
            cmd.extend(["-filter_complex", v_chain, "-map", v_out])
        else:
            cmd.extend(["-vf", video_filter])
        if has_audio:
            cmd.extend(["-map", "0:a", "-c:a", "aac", "-b:a", "128k"])

    cmd.extend(encode_args)
    return cmd


def _render_vertical_clip_ffmpeg(
    temp_source: Path,
    clip_dest: Path,
    layout: Dict[str, Any],
    ass_path: Path,
    has_audio: bool,
    streamer_name: str,
    censor_intervals: Optional[List[Tuple[float, float]]] = None,
) -> None:
    """Render vertical 9:16 clip with burned ASS subtitles, profanity bleeps, and BGM."""
    video_filter = layout["video_filter"]
    mode = layout["mode"]
    escaped_ass = str(ass_path.resolve()).replace(":", "\\:").replace("'", "\\'")
    subs_frag = f"subtitles=filename='{escaped_ass}'"

    encode_args = [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-r", "60",
        "-g", "60",
        "-keyint_min", "60",
        "-sc_threshold", "0",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-colorspace", "bt709",
        "-movflags", "+faststart",
        "-shortest",
        str(clip_dest),
    ]

    render_cmd = _build_ffmpeg_render_cmd(
        temp_source, video_filter, mode, subs_frag, has_audio, encode_args, censor_intervals=censor_intervals
    )

    try:
        subprocess.run(render_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except subprocess.CalledProcessError as render_exc:
        logger.warning(
            "Subtitle burn render failed for %s (rc=%s): %s. Rendering clean vertical layout without burned subs...",
            streamer_name, render_exc.returncode, (render_exc.stderr or "")[-300:],
        )
        retry_cmd = _build_ffmpeg_render_cmd(
            temp_source, video_filter, mode, None, has_audio, encode_args, censor_intervals=censor_intervals
        )
        subprocess.run(retry_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def evaluate_buffer_for_moments(
    db: AsyncSession,
    session: ActiveLiveSession,
    min_virality: int = 0,
) -> List[Dict[str, Any]]:
    """Transcribe latest buffer window, analyze with Gemini Flash, cut viral moments, and clean artifacts."""
    analysis_dir = session.buffer_dir / "analysis"
    try:
        return await _evaluate_buffer_inner(db, session, min_virality, analysis_dir)
    finally:
        clean_analysis_artifacts(analysis_dir)


async def _evaluate_buffer_inner(
    db: AsyncSession,
    session: ActiveLiveSession,
    min_virality: int,
    analysis_dir: Path,
) -> List[Dict[str, Any]]:
    """Internal moment evaluation and rendering routine."""
    recent_clip_texts = await _load_recent_clip_state(db, session)

    now_ts = time.time()
    chunk_items = sorted(
        ((p, p.stat()) for p in session.buffer_dir.glob("chunk_*.mp4")),
        key=lambda item: item[1].st_mtime,
    )
    if len(chunk_items) < 2:
        return []

    completed_items = chunk_items[:-1]
    present_names = {p.name for p, _ in chunk_items}
    for cached_name in list(session.validated_chunks.keys()):
        if cached_name not in present_names:
            session.validated_chunks.pop(cached_name, None)

    # Filter completed chunks AFTER last evaluated batch first so we only ffprobe new chunks (and cache valid ones).
    if session.last_clipped_time:
        candidate_items = [(c, st) for c, st in completed_items if st.st_mtime > session.last_clipped_time]
    elif session.last_clipped_chunk:
        candidate_items = [(c, st) for c, st in completed_items if c.name > session.last_clipped_chunk]
    else:
        candidate_items = completed_items

    fresh_chunks: List[Path] = []
    for c, st in candidate_items:
        sig = (st.st_size, int(st.st_mtime))
        if session.validated_chunks.get(c.name) == sig:
            fresh_chunks.append(c)
        elif await asyncio.to_thread(_is_valid_mp4, c):
            session.validated_chunks[c.name] = sig
            fresh_chunks.append(c)

    if len(fresh_chunks) < 8:
        logger.debug(
            "Batching fresh chunks for %s (%d/8 ready)",
            session.streamer_name, len(fresh_chunks),
        )
        return []

    latest_chunk = fresh_chunks[-1]
    latest_chunk_key = f"{latest_chunk.name}:{int(latest_chunk.stat().st_mtime)}"
    if session.last_checked_chunk == latest_chunk_key:
        return []
    if session.last_ai_call_time and (now_ts - session.last_ai_call_time) < 300:
        return []

    session.last_checked_chunk = latest_chunk_key
    analysis_dir.mkdir(exist_ok=True)

    # 1-minute local trigger check (0 AI quota): only merge window & call Gemini if the new 1-min chunk has real activity.
    probe_wav = analysis_dir / "probe_1m.wav"
    try:
        probe_extract = await asyncio.to_thread(
            subprocess.run,
            [_ffmpeg_path(), "-y", "-i", str(latest_chunk), "-vn", "-ac", "1", "-ar", "16000", str(probe_wav)],
            capture_output=True, text=True,
        )
        if probe_extract.returncode != 0 or not probe_wav.exists():
            return []
        model = get_whisper_model()
        async with _whisper_async_lock:
            chunk_whisper = await asyncio.to_thread(
                model.transcribe, str(probe_wav), fp16=False, language="en"
            )
        chunk_text = " ".join(
            s.get("text", "").strip() for s in chunk_whisper.get("segments", []) if s.get("text", "").strip()
        )
        chunk_words = len(chunk_text.split())
        chunk_eval = score_clip_script(chunk_text, 60.0) if chunk_words >= 15 else {"dominant_trigger": "neutral"}
        chunk_flux = await asyncio.to_thread(
            SensoryAnalyzer.compute_acoustic_spectral_flux, str(probe_wav), 0.0, 10.0
        )
        if chunk_words < 30 and chunk_eval.get("dominant_trigger") == "neutral" and chunk_flux < 45.0:
            logger.info(
                "Skipping Gemini for %s on quiet 1-min chunk %s (words=%d, trigger=neutral, flux=%.1f)",
                session.streamer_name, latest_chunk.name, chunk_words, chunk_flux,
            )
            return []
        logger.info(
            "1-min chunk %s passed local speech probe for %s (words=%d, trigger=%s, flux=%.1f); checking 3 visual frames...",
            latest_chunk.name, session.streamer_name, chunk_words, chunk_eval.get("dominant_trigger"), chunk_flux,
        )
    except Exception as probe_err:
        logger.debug("1-min probe notice for %s: %s", session.streamer_name, probe_err)
    finally:
        probe_wav.unlink(missing_ok=True)

    # 3-frame visual check on the 1-min chunk (start=1s, mid=30s, end=58s) in parallel
    frame_paths = [
        analysis_dir / "probe_frame_start.jpg",
        analysis_dir / "probe_frame_mid.jpg",
        analysis_dir / "probe_frame_end.jpg",
    ]
    try:
        await asyncio.gather(*(
            asyncio.to_thread(
                subprocess.run,
                [_ffmpeg_path(), "-y", "-ss", ts, "-i", str(latest_chunk), "-vframes", "1", "-q:v", "4", str(fpath)],
                capture_output=True,
                timeout=10,
            )
            for ts, fpath in zip(["1", "30", "58"], frame_paths)
        ))
        if all(p.exists() for p in frame_paths):
            vision_agent = AntigravityDirectModel(model_name="antigravity:gemini-1.5-flash")
            vision_prompt = (
                f"Use read_file to inspect these 3 frames from a 1-minute live stream chunk of {session.streamer_name}:\n"
                f"1. Start (1s): {frame_paths[0]}\n"
                f"2. Middle (30s): {frame_paths[1]}\n"
                f"3. End (58s): {frame_paths[2]}\n\n"
                "Classify each frame as one of:\n"
                "- \"gameplay\": actively playing a video game (game HUD, 3D/2D game world)\n"
                "- \"browser_reaction\": watching/reacting to Twitter/X, YouTube, Reddit, TikTok, news article, or video player in a browser\n"
                "- \"just_chatting\": full-screen/talking-head commentary without active gameplay\n\n"
                "Respond ONLY with JSON:\n"
                "{\"start_state\": \"gameplay|browser_reaction|just_chatting\", \"mid_state\": \"...\", \"end_state\": \"...\"}"
            )
            v_resp = await vision_agent.request(vision_prompt)
            v_raw = ""
            for p in getattr(v_resp, "parts", []):
                if hasattr(p, "content") and p.content:
                    v_raw = p.content
                    break
            v_match = re.search(r"\{.*\}", v_raw, re.DOTALL)
            if v_match:
                v_json = json.loads(v_match.group(0))
                s_st = str(v_json.get("start_state", "")).lower()
                m_st = str(v_json.get("mid_state", "")).lower()
                e_st = str(v_json.get("end_state", "")).lower()
                logger.info(
                    "3-frame visual check for %s (%s): start=%s, mid=%s, end=%s",
                    session.streamer_name, latest_chunk.name, s_st, m_st, e_st,
                )
                if s_st == "gameplay" and m_st == "gameplay" and e_st == "gameplay":
                    session.reaction_start_chunk = None
                    logger.info("Skipping %s (%s): all 3 frames are gameplay", session.streamer_name, latest_chunk.name)
                    return []
                if (s_st == "gameplay" or m_st == "gameplay") and e_st in ("browser_reaction", "just_chatting"):
                    session.reaction_start_chunk = latest_chunk_key
                    logger.info(
                        "Detected gaming -> %s transition in %s for %s; waiting for next chunk(s) to build complete reaction clip",
                        e_st, latest_chunk.name, session.streamer_name,
                    )
                    return []
    except Exception as vis_probe_err:
        logger.debug("3-frame visual check notice for %s: %s", session.streamer_name, vis_probe_err)
    finally:
        for fpath in frame_paths:
            fpath.unlink(missing_ok=True)

    candidate_pool = fresh_chunks
    if session.reaction_start_chunk:
        for idx, c in enumerate(fresh_chunks):
            if f"{c.name}:{int(c.stat().st_mtime)}" == session.reaction_start_chunk:
                candidate_pool = fresh_chunks[idx:]
                break

    num_chunks = 8 if len(candidate_pool) >= 8 else len(candidate_pool)
    eligible_chunks = candidate_pool[-num_chunks:]

    concat_list_file = analysis_dir / "concat_list.txt"
    with open(concat_list_file, "w") as f:
        for c in eligible_chunks:
            f.write(f"file '{c.resolve()}'\n")

    merged_video = analysis_dir / "recent_window.mp4"
    merged_audio = analysis_dir / "recent_window.wav"

    await asyncio.to_thread(
        subprocess.run,
        [
            _ffmpeg_path(), "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_list_file),
            "-c", "copy",
            "-fflags", "+genpts",
            "-avoid_negative_ts", "make_zero",
            str(merged_video),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    if not await asyncio.to_thread(ffprobe_has_audio, merged_video):
        logger.debug("No audio track detected in live stream window for %s, skipping", session.streamer_name)
        return []

    res = await asyncio.to_thread(
        subprocess.run,
        [_ffmpeg_path(), "-y", "-i", str(merged_video), "-vn", "-ac", "1", "-ar", "16000", str(merged_audio)],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        logger.warning("Failed to extract audio from %s: %s", merged_video, res.stderr)
        return []

    if not merged_audio.exists() or merged_audio.stat().st_size < 8000:
        logger.debug("Extracted audio for %s is empty or too short, skipping", session.streamer_name)
        return []

    try:
        model = get_whisper_model()
        async with _whisper_async_lock:
            whisper_result = await asyncio.to_thread(
                model.transcribe,
                str(merged_audio),
                language="en",
                fp16=False,
                word_timestamps=True,
            )
    except Exception as whisper_err:
        logger.warning("Whisper transcription failed for %s: %s", session.streamer_name, whisper_err)
        return []

    segments = whisper_result.get("segments", [])
    if not segments:
        return []

    transcript_lines = []
    for s in segments:
        start_m, start_s = divmod(int(s["start"]), 60)
        end_m, end_s = divmod(int(s["end"]), 60)
        text_line = s.get("text", "").strip()
        if text_line:
            transcript_lines.append(f"[{start_m:02d}:{start_s:02d} - {end_m:02d}:{end_s:02d}] {text_line}")

    if not transcript_lines or len(transcript_lines) < 2:
        return []

    full_transcript = "\n".join(transcript_lines)

    # Run visual action detection and storyboard contact sheet in parallel
    storyboard_path = analysis_dir / "storyboard.jpg"
    win_dur_s = max(60.0, float(len(eligible_chunks) * 60))
    vis_task = asyncio.to_thread(analyze_visual_actions, merged_video, 4)
    sb_task = asyncio.to_thread(build_storyboard_grid, merged_video, storyboard_path, win_dur_s)
    vis_res, sb_res = await asyncio.gather(vis_task, sb_task, return_exceptions=True)

    if isinstance(vis_res, Exception):
        logger.warning("Visual action analysis failed for %s: %s", session.streamer_name, vis_res)
        visual_summary = "Visual tracking unavailable."
    else:
        visual_lines = [f"[{e['time']}] {e['type']}: {e['detail']}" for e in vis_res]
        visual_summary = "\n".join(visual_lines) if visual_lines else "Stable stream camera motion with consistent posture."

    has_storyboard = bool(sb_res) if not isinstance(sb_res, Exception) else False

    # Refresh channel analytics weak-supervision calibration (at most every 12h)
    try:
        await refresh_channel_calibration_if_stale(db)
    except Exception:
        pass

    # Live chat velocity & emote spikes for this exact buffer window
    win_start_ts = eligible_chunks[0].stat().st_mtime - 60.0 if eligible_chunks else time.time() - 300.0
    win_end_ts = eligible_chunks[-1].stat().st_mtime if eligible_chunks else time.time()
    chat_metrics = get_chat_velocity_window(session.streamer_id, win_start_ts, win_end_ts)
    if chat_metrics.get("available"):
        chat_summary = (
            f"Messages/sec: {chat_metrics['msgs_per_sec']} (baseline {chat_metrics['baseline_mps']}, "
            f"spike_ratio={chat_metrics['spike_ratio']}x, hype_ratio={chat_metrics['hype_ratio']}), "
            f"peak chat explosion timestamps: {', '.join(chat_metrics['peak_offsets']) or 'none'}"
        )
    else:
        chat_summary = "Live chat telemetry warming up or unavailable."

    storyboard_clause = (
        f"\nVISUAL STORYBOARD (4x4 grid across this window — use read_file to inspect {storyboard_path} so you can see what is on screen, whether they are reacting to a video/tweet or playing a game, and their facial expressions):\n"
        if has_storyboard
        else ""
    )

    recent_titles_raw: List[str] = []
    try:
        recent_titles_q = await db.execute(
            text("SELECT hook_title FROM generated_clips WHERE hook_title IS NOT NULL ORDER BY created_at DESC LIMIT 100")
        )
        recent_titles_raw = list(dict.fromkeys(r[0] for r in recent_titles_q.fetchall() if r[0]))
        recent_titles_clause = "\n".join(f"- {t}" for t in recent_titles_raw[:20]) if recent_titles_raw else "None"
    except Exception as title_err:
        logger.debug("Could not fetch recent titles for uniqueness: %s", title_err)
        try:
            await db.rollback()
        except Exception:
            pass
        recent_titles_clause = "None"

    prompt = f"""You are an elite viral short-form director clipping live content for "{session.streamer_name}".
Analyze this 2-5 minute window from their ongoing live broadcast using spoken speech, live chat spikes, visual storyboard, AND computer vision action data.
{storyboard_clause}
TRANSCRIPT:
{full_transcript}

LIVE CHAT VELOCITY & EMOTE BURSTS:
{chat_summary}

FRAME-BY-FRAME VISUAL & EMOTIONAL ACTIONS:
{visual_summary}

UNIVERSAL MULTI-MODAL VIRALITY MATRIX (APPLIES COLLECTIVELY TO ALL STREAMERS & CONTENT):
This collective intelligence is derived from 500+ top-performing clips across all genres (gaming, IRL, commentary, podcast, chess, comedy, drama). Apply ALL of these dimensions simultaneously regardless of who is on screen:

1. DURATION & CONTEXTUAL STORY ARC (DYNAMIC CONTEXT-BASED, STRICT MIN 30s, UP TO 175s FOR STORYTELLING/RANTS):
   - You MUST keep every video ABOVE 30 seconds (strict minimum: 30.0s).
   - Long-form reaction/storytelling clips (especially Asmongold reaction breakdowns, rants, and debates like @LivestreamsMemes):
     * Allow clips to run naturally between 60s and 175s (up to 3 minutes) so the complete 4-act story arc unfolds: Setup (0-20s) -> Reaction (5s) -> Monologue/Rant (45-90s) -> Punchline & Payoff (10-15s).
     * NEVER truncate before the punchline or resolution!
   - For quick, high-energy clips (sudden blunders, jumpscares), 30 to 60 seconds is fine.
   - Adjust duration dynamically between 30 and 175 seconds to capture the complete context.
   - HARD LIMIT: Never exceed 175.0 seconds (YouTube Shorts 3-minute limit).

2. MULTI-MODAL PHYSICAL & VISUAL ACTIONS (CV Optical Flow + Facial Tracking):
   - ACUTE SHOCK & OUTRAGE EMPHASIS: Frame-by-frame cascade data across 1,000 videos proves wide-eyed shock and sudden physical disbelief outperform mild laughter by 9.38x (and 23.3x in top viral tiers). Prioritize high-arousal facial distortion, mouth-open screams, standing up, knocking chairs, violent desk slams, and intense camera stares.
   - When visual kinetic spikes occur, correlate them with the accompanying speech to capture the exact peak.

3. UNIVERSAL NARRATIVE & EMOTIONAL HOOK ARCHETYPES:
   - Impending Doom & Instant Regret: Confidently boasting or celebrating 2 seconds before catastrophic failure or defeat.
   - Interpersonal & Relationship Conflict: Sibling banter, dating confessions, awkward relationship gossip, breaking character, exposing private secrets, uncomfortable interrogations.
   - Cynical Video/Chat Reactions: Reacting to external videos, TikToks, or chat takes, building tension, and landing a devastating, cynical, or hilarious punchline right at the end.
   - Accidental Reveals & "Caught in 4K": Hot mic moments, forgetting the camera is on, studio accidents, breaking props, showing something forbidden on screen.
   - Ego Clash & Rage Tilt: Heated arguments, competitive meltdowns, screaming at opponents or chat.
   - STRICTLY DOWN-RANK: Quiet menu navigation, silent technical gameplay, reading chat without a strong reaction, or passive background listening.

4. THE 0-3s INSTANT HOOK:
   - Clip start_time must land directly on the first provocative question, sudden scream, or visual shock. Zero dead air.

5. STRICT CUTTING BOUNDARIES — WHERE TO CUT AND WHERE NOT TO CUT:
   - CRITICAL ZERO-DEFECT RULE: NEVER end a clip on an unfinished thought, introductory clause, dangling connective, or mid-sentence explanation.
   - WHERE NOT TO CUT (ABSOLUTELY FORBIDDEN):
     * NEVER cut when the speaker ends on: "and", "but", "because", "why", "so", "if", "when", "that", "like", "or", "though", "with", "to".
     * NEVER cut on an introductory clause: "And let me...", "Let me tell you...", "The reason why...", "Here's what happens...", "Watch this...", "Here it comes...", "Why I would not...".
     * NEVER cut right as the streamer begins explaining their reasoning!
     * NEVER artificially compress a clip to 15s-20s for "loop rate".
   - WHERE TO CUT (THE PERFECT OUT-POINT):
     * Cut ONLY after a complete, standalone sentence that ends with a period (.), question mark (?), or exclamation mark (!).
     * Allow 0.8s - 1.5s of natural pause/laughter decay after the last word so the final syllable is never chopped.

6. TOPIC SHIFT & NARRATIVE BOUNDARY DETECTION (ONE TOPIC = ONE CLIP):
   - Detect distinct topic boundaries from introduction to conclusive verdict without bleeding unrelated prior chatter.
   - CRITICAL: It is NOT compulsory to return multiple clips. If the entire window is about ONE video, tweet, or topic, return ONLY 1 complete clip! NEVER split one reaction or rant into 2 or 3 clips. Only return a 2nd/3rd clip if the streamer clearly finishes the first topic and switches to a completely unrelated video/story.
   - CROSS-WINDOW CARRY-OVER: If a new reaction/video begins in the last ~90 seconds of this window and is STILL ONGOING at the end of the window, DO NOT return an incomplete/truncated clip for it — stop at the previous finished topic so the next batch captures all of the new reaction cleanly from start to finish!

7. EVERGREEN WHAT-TO-CLIP vs WHAT-TO-SKIP RULES (FROM 6-MONTH TOPIC-AGNOSTIC STUDY):
   - CLIP: Self-contained clips with a clear narrative turn/reversal ("but", "actually", "turns out", "instead"), direct 2nd-person/question hooks, and dense spoken commentary (>= 2.15 words/sec) that anyone scrolling understands in 3 seconds.
   - SKIP (DO NOT RETURN):
     * Chat-dependent derailments ("chat saying...", arguing with unseen Twitch chat comments).
     * Sparse gameplay / NPC chatter with flat reaction or low speech density.
     * Filler/stumbled openings ("um", "uh", "so people...", "like look...") or unanchored pronouns ("it/that/they" with no clear subject).
     * Unedited third-party videos/monologues where "{session.streamer_name}" is not actively reacting or delivering a verdict.

CRITICAL REQUIREMENT - 100% UNIQUE, CURIOSITY-FORCING TITLES ("hook_title"), DESCRIPTIVE THUMBNAIL HOOK ("thumbnail_hook"), & COLD-OPEN HOOK:
- Every "hook_title" (YouTube title) MUST be 3 to 6 words + a single "😭" emoji at the end (NO quotes, NO hashtags like #shorts, NEVER spoil who or what happened — use pure open-loop curiosity/reaction phrases).
- Style examples ONLY (DO NOT reuse or copy these exact phrases — always invent a fresh, distinct reaction/curiosity phrase tailored to the clip's emotion): "Nobody Could've Expected This 😭", "This Is Actually Insane 😭", "Not One Lie Told 😭", "He Got What He Deserved 😭".
- Every "thumbnail_hook" (burned onto the thumbnail image) MUST be a descriptive 4–7 word headline naming who/what happened (plain text, NO quotes, NO hashtags, NO emojis, e.g. "Asmongold Exposes Pokimane Selective Outrage").
- Also pick a 1.5s–3.5s (5–10 word) sharpest verdict/reaction sentence from inside this clip ("cold_open_start" / "cold_open_end") to play as a cold-open hook BEFORE the main clip starts, and split that spoken hook into 2 short uppercase banner lines ("cold_open_line1" and "cold_open_line2", 2–4 words each).
- DO NOT repeat or resemble:
{recent_titles_clause}

Respond ONLY with a JSON array of objects (score each moment honestly 0-100; do NOT omit moments for having a lower score):
[
  {{
    "start_time": "MM:SS",
    "end_time": "MM:SS",
    "hook_title": "Unique 3-6 word curiosity title 😭",
    "thumbnail_hook": "Descriptive 4-7 word headline for thumbnail",
    "cold_open_start": "MM:SS",
    "cold_open_end": "MM:SS",
    "cold_open_line1": "2-4 WORD CYAN HOOK",
    "cold_open_line2": "2-4 WORD WHITE HOOK",
    "hook": "Opening spoken sentence or immediate hook",
    "virality_score": 88,
    "topic_niche": "crime_justice_karen | tech_ai_future | creator_internet_drama | money_career_scam | relationship_dating_drama | politics_society | gaming_industry | gameplay_callout | personal_routine | other",
    "content_mode": "reaction_opinion | story_rant | gameplay_callout | chat_banter | stream_chatter",
    "self_contained_score": 85,
    "hook_strength_score": 88,
    "debate_trigger_score": 82,
    "is_gameplay": false,
    "action_archetype": "Visual action type e.g. Chair Jump / Screaming / Sister Banter",
    "censor_words": [],
    "reason": "Why this specific moment will explode in views"
  }}
]
(Set "is_gameplay" to true if the streamer is actively playing a video game during this moment, or false if it is Just Chatting / IRL / commentary / reacting without active gameplay. ALWAYS read and judge the FULL transcript context of the moment from start to finish — never classify a topic or score virality from isolated words. Set "censor_words" to [] for normal clips; ONLY list exact spoken words/phrases in this moment if they pose a YouTube Child Safety, self-harm, or severe policy-strike risk in context — never list innocent age/family words in harmless context. STRICT "SO WHAT?" TEST: If the streamer is just talking about their own daily schedule, personal routine, eating dinner, taking calls, stream plans, or mundane life updates with NO external controversy, viral conflict, or universally relatable argument, classify content_mode="stream_chatter" and score virality_score <= 45 and self_contained_score <= 40. Score routine gameplay callouts "gameplay_callout" <= 55; reserve 80+ ONLY for self-contained reaction/opinion/story moments with a clear viral payoff.)
"""

    session.last_ai_call_time = time.time()
    agent = AntigravityDirectModel(model_name="antigravity:gemini-1.5-flash")
    try:
        ai_resp = await agent.request(prompt)
        raw_text = ""
        for p in getattr(ai_resp, "parts", []):
            if hasattr(p, "content") and p.content:
                raw_text = p.content
                break
        if not raw_text:
            raw_text = str(ai_resp)

        json_match = re.search(r"\[\s*\{.*\}\s*\]", raw_text, re.DOTALL)
        if not json_match:
            return []
        candidate_moments = json.loads(json_match.group(0))
    except Exception as e:
        logger.warning("AI moment detection failed for %s: %s", session.streamer_name, e)
        return []

    generated_clips = []
    accepted_intervals: List[tuple[float, float]] = []
    window_dur_s = float(len(eligible_chunks) * 60) if eligible_chunks else 480.0
    carry_over_start_s: Optional[float] = None
    for moment in candidate_moments:
        if bool(moment.get("is_gameplay", False)) or str(moment.get("content_mode") or "").strip().lower() == "gameplay_callout":
            logger.info(
                "Skipping gameplay clip '%s' for %s (gameplay clipping disabled)",
                moment.get("hook_title"),
                session.streamer_name,
            )
            if eligible_chunks:
                session.last_clipped_chunk = eligible_chunks[-1].name
            continue

        score = moment.get("virality_score", 0)
        if score < min_virality:
            continue

        start_str = moment.get("start_time", "00:00")
        end_str = moment.get("end_time", "00:30")
        moment_key = f"{start_str}_{end_str}"
        if moment_key in session.analyzed_timestamps:
            continue

        def _to_sec(t_str: str) -> float:
            p = [float(x) for x in t_str.split(":")]
            return p[0] * 60 + p[1] if len(p) == 2 else float(p[0])

        raw_start_s = max(0.0, _to_sec(start_str))
        raw_end_s = max(raw_start_s + 5.0, _to_sec(end_str))

        # Cross-window carry-over guard: if a new reaction starts near the end and hits the window boundary unfinished, defer it to the next batch.
        if raw_start_s >= max(60.0, window_dur_s - 105.0) and raw_end_s >= (window_dur_s - 8.0):
            logger.info(
                "Deferring unfinished edge reaction '%s' (%.1fs-%.1fs / %.1fs) to next batch for full context",
                moment.get("hook_title"), raw_start_s, raw_end_s, window_dur_s,
            )
            carry_over_start_s = raw_start_s if carry_over_start_s is None else min(carry_over_start_s, raw_start_s)
            continue

        start_s, end_s, duration = apply_context_preroll_and_postroll(
            start_s=raw_start_s,
            end_s=raw_end_s,
            segments=segments,
            min_duration=30.0,
            max_duration=175.0,
            target_sweet_spot=60.0,
        )
        # Skip if this candidate overlaps >15s with an already-accepted clip in this same window
        if any(min(end_s, ae) - max(start_s, as_) > 15.0 for as_, ae in accepted_intervals):
            logger.info("Skipping overlapping moment '%s' in same window for %s", moment.get("hook_title"), session.streamer_name)
            continue

        sensory_metrics: Dict[str, Any] = {}
        try:
            sensory_metrics, facecam_metrics, prosody_metrics = await asyncio.gather(
                asyncio.to_thread(
                    SensoryAnalyzer.analyze_sensory_features,
                    str(merged_video),
                    start_s,
                    min(10.0, duration),
                    str(merged_audio),
                ),
                asyncio.to_thread(analyze_facecam_arousal, merged_video, start_s, min(60.0, duration)),
                asyncio.to_thread(analyze_audio_prosody, merged_audio, start_s, min(60.0, duration)),
            )
            if sensory_metrics.get("is_passive_dead_air", False):
                logger.info(
                    "Low sensory moment for %s (motion=%.1f, flux=%.1f); keeping and scoring anyway",
                    session.streamer_name,
                    sensory_metrics.get("motion_score_first_1_5s", 0.0),
                    sensory_metrics.get("acoustic_flux_score", 0.0),
                )

            # Evaluate topic-agnostic script quality on the selected window
            window_text = " ".join(
                str(seg.get("text", "")).strip()
                for seg in segments
                if float(seg.get("end", 0.0)) >= start_s and float(seg.get("start", 0.0)) <= end_s
            ).strip()
            script_eval = None
            if len(window_text.split()) >= 15:
                script_eval = score_clip_script(
                    transcript=window_text,
                    duration_seconds=duration,
                    title=str(moment.get("hook_title") or ""),
                    sensory_passed=bool(sensory_metrics.get("sensory_passed", False)),
                    topic_niche=moment.get("topic_niche"),
                    content_mode=moment.get("content_mode"),
                    self_contained_score=moment.get("self_contained_score"),
                    hook_strength_score=moment.get("hook_strength_score"),
                    debate_trigger_score=moment.get("debate_trigger_score"),
                )
                if script_eval.get("chat_dependent") or script_eval["score"] < 55:
                    logger.info(
                        "Low-script-quality moment '%s' (script=%d, pace=%.2f w/s, chat=%s, filler=%s); keeping and scoring anyway",
                        moment.get("hook_title"),
                        script_eval["score"],
                        script_eval["pace_wps"],
                        script_eval.get("chat_dependent"),
                        script_eval.get("filler_start"),
                    )

            sensory_score = sensory_metrics.get("composite_sensory_score", 50.0)
            facecam_score = float(facecam_metrics.get("facecam_arousal_score", 50.0))
            prosody_score = float(prosody_metrics.get("prosody_score", 50.0))
            multimodal_sensory = (facecam_score * 0.45) + (prosody_score * 0.35) + (sensory_score * 0.20)

            sc_s = moment.get("self_contained_score")
            hs_s = moment.get("hook_strength_score")
            db_s = moment.get("debate_trigger_score")
            if sc_s is not None and hs_s is not None and db_s is not None:
                semantic_ai = (float(score) * 0.40) + (float(sc_s) * 0.25) + (float(hs_s) * 0.20) + (float(db_s) * 0.15)
            else:
                semantic_ai = float(score)

            chat_score = float(chat_metrics.get("chat_spike_score", 50.0)) if chat_metrics.get("available") else None
            channel_bonus = get_channel_calibration_bonus(moment.get("topic_niche"), duration)

            if script_eval is not None and chat_score is not None:
                calibrated_score = int(round((semantic_ai * 0.38) + (script_eval["score"] * 0.27) + (multimodal_sensory * 0.20) + (chat_score * 0.15) + channel_bonus))
            elif script_eval is not None:
                calibrated_score = int(round((semantic_ai * 0.42) + (script_eval["score"] * 0.33) + (multimodal_sensory * 0.25) + channel_bonus))
            else:
                calibrated_score = int(round((semantic_ai * 0.60) + (multimodal_sensory * 0.40) + channel_bonus))
            if bool(moment.get("is_gameplay", False)) or str(moment.get("content_mode") or "").lower() in ("gameplay_callout", "stream_chatter"):
                calibrated_score -= 20
            score = min(100, max(0, calibrated_score))
            moment["virality_score"] = score
            moment["multimodal_breakdown"] = {
                "facecam_arousal": facecam_metrics,
                "audio_prosody": prosody_metrics,
                "chat_metrics": chat_metrics,
                "channel_bonus": channel_bonus,
                "topic_niche": moment.get("topic_niche"),
                "content_mode": moment.get("content_mode"),
            }
            if score < min_virality:
                logger.info(
                    "Moment '%s' calibrated score %d is below min_virality %d; keeping anyway",
                    moment.get("hook_title"),
                    score,
                    min_virality,
                )
        except Exception as sensory_err:
            logger.warning("Sensory analysis fallback for %s: %s", session.streamer_name, sensory_err)

        start_m, start_rem = divmod(int(start_s), 60)
        end_m, end_rem = divmod(int(end_s), 60)
        start_str = f"{start_m:02d}:{start_rem:02d}"
        end_str = f"{end_m:02d}:{end_rem:02d}"

        clip_id = str(uuid.uuid4())
        clip_filename = f"live_{session.streamer_id[:8]}_{int(time.time())}_{clip_id[:8]}.mp4"
        clip_dest = CLIPS_DIR / clip_filename
        CLIPS_DIR.mkdir(parents=True, exist_ok=True)

        clip_transcript = " ".join(
            s.get("text", "").strip()
            for s in segments
            if s.get("start", 0) <= end_s and s.get("end", 0) >= start_s
        )
        if _is_duplicate_transcript(clip_transcript, recent_clip_texts):
            logger.info(
                "Skipping duplicate clip for %s (transcript overlaps a recent clip); advancing chunk watermark",
                session.streamer_name,
            )
            if eligible_chunks:
                session.last_clipped_chunk = eligible_chunks[-1].name
            continue
        moment["hook_title"] = await sanitize_clip_hook_title(
            raw_title=moment.get("hook_title") or "",
            streamer_name=session.streamer_name,
            transcript=clip_transcript,
            reasoning=moment.get("reason") or "",
            db=db,
            existing_titles=recent_titles_raw,
        )
        if moment["hook_title"] and moment["hook_title"] not in recent_titles_raw:
            recent_titles_raw.insert(0, moment["hook_title"])

        temp_source = analysis_dir / f"source_{clip_id[:8]}.mp4"
        extract_cmd = [
            _ffmpeg_path(), "-y",
            "-ss", str(start_s), "-to", str(end_s),
            "-i", str(merged_video),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            "-pix_fmt", "yuv420p",
            "-avoid_negative_ts", "make_zero",
            "-fflags", "+genpts",
            str(temp_source),
        ]
        await asyncio.to_thread(
            subprocess.run, extract_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        # Auto jump-cut silence removal (>0.45s dead-air gaps) directly from merged_audio + subtitle timestamp remapping
        clip_segments = segments
        clip_end_s = end_s
        has_audio = await asyncio.to_thread(ffprobe_has_audio, temp_source)
        try:
            keep_intervals = await asyncio.to_thread(
                compute_keep_intervals,
                merged_audio,
                duration,
                offset_s=start_s,
                read_duration_s=duration,
            )
            if len(keep_intervals) > 1:
                jc_source = analysis_dir / f"source_jc_{clip_id[:8]}.mp4"
                ok = await asyncio.to_thread(apply_jump_cuts_ffmpeg, temp_source, jc_source, keep_intervals, has_audio)
                if ok:
                    jc_source.replace(temp_source)
                    clip_segments = remap_segments_for_keep_intervals(segments, start_s, end_s, keep_intervals)
                    new_dur = sum(e - s for s, e in keep_intervals)
                    logger.info(
                        "Applied %d auto jump-cuts for %s (%.1fs -> %.1fs)",
                        len(keep_intervals) - 1, session.streamer_name, duration, new_dur,
                    )
                    duration = new_dur
                    clip_end_s = start_s + new_dur
        except Exception as jc_err:
            logger.debug("Auto jump-cut skipped for %s: %s", session.streamer_name, jc_err)

        src_w, src_h = await asyncio.to_thread(ffprobe_video_size, temp_source)
        logger.info("Source video dimensions for %s: %dx%d", session.streamer_name, src_w, src_h)

        layout = await asyncio.to_thread(
            build_live_clip_layout,
            clip_format=getattr(session, "clip_format", "40_60") or "40_60",
            video_path=temp_source,
            src_w=src_w,
            src_h=src_h,
            streamer_name=session.streamer_name,
            streamer_id=session.streamer_id,
        )
        caption_y = layout.get("caption_y", 0.85)

        extra_censor_words = [
            str(w).strip() for w in (moment.get("censor_words") or []) if str(w).strip()
        ]
        censor_intervals = extract_profanity_intervals(
            clip_segments,
            start_s,
            clip_end_s,
            extra_censor_phrases=extra_censor_words,
        )
        if censor_intervals:
            logger.info(
                "Profanity/risk filter matched %d audio interval(s) for %s",
                len(censor_intervals), session.streamer_name,
            )

        ass_path = analysis_dir / f"clip_{clip_id[:8]}.ass"
        build_live_clip_ass(
            segments=clip_segments,
            start_s=start_s,
            end_s=clip_end_s,
            hook_title=moment.get("hook_title") or "",
            output_ass=ass_path,
            caption_y=caption_y if caption_y is not None else 0.82,
            extra_censor_phrases=extra_censor_words,
        )

        await asyncio.to_thread(
            _render_vertical_clip_ffmpeg,
            temp_source,
            clip_dest,
            layout,
            ass_path,
            has_audio,
            session.streamer_name,
            censor_intervals,
        )

        # Post-render verification: ensure the host streamer's face is actually in the top tile.
        face_verification = await asyncio.to_thread(
            verify_rendered_clip_face_layout,
            clip_dest,
            temp_source,
            session.streamer_name,
            session.streamer_id,
            layout.get("layout_type", "twitch_vertical_40_60"),
        )
        if face_verification.get("needs_repair") and face_verification.get("repair_filter"):
            repaired_layout = face_verification["repair_filter"]
            logger.warning(
                "Post-render verification detected wrong top face for %s (%s); re-rendering with face-model lock",
                session.streamer_name,
                face_verification.get("reason"),
            )
            repaired_caption_y = repaired_layout.get("caption_y", caption_y)
            if repaired_caption_y != caption_y:
                build_live_clip_ass(
                    segments=clip_segments,
                    start_s=start_s,
                    end_s=clip_end_s,
                    hook_title=moment.get("hook_title") or "",
                    output_ass=ass_path,
                    caption_y=repaired_caption_y if repaired_caption_y is not None else 0.82,
                    extra_censor_phrases=extra_censor_words,
                )
            await asyncio.to_thread(
                _render_vertical_clip_ffmpeg,
                temp_source,
                clip_dest,
                repaired_layout,
                ass_path,
                has_audio,
                session.streamer_name,
                censor_intervals,
            )
            face_verification = await asyncio.to_thread(
                verify_rendered_clip_face_layout,
                clip_dest,
                temp_source,
                session.streamer_name,
                session.streamer_id,
                repaired_layout.get("layout_type", "twitch_vertical_40_60"),
            )
            face_verification["repaired"] = True
        else:
            face_verification["repaired"] = False

        # Prepend 0-3.5s cold-open verdict hook + Cyan/White banner + whoosh SFX
        try:
            co_start_str = str(moment.get("cold_open_start") or "").strip()
            co_end_str = str(moment.get("cold_open_end") or "").strip()
            co_l1 = censor_profanity_text(
                str(moment.get("cold_open_line1") or "").strip(),
                extra_censor_phrases=extra_censor_words,
            )
            co_l2 = censor_profanity_text(
                str(moment.get("cold_open_line2") or "").strip(),
                extra_censor_phrases=extra_censor_words,
            )
            if co_start_str and co_end_str and (co_l1 or co_l2):
                co_abs_start = _to_sec(co_start_str)
                co_abs_end = _to_sec(co_end_str)
                rel_s = max(0.0, co_abs_start - start_s)
                rel_e = min(duration, co_abs_end - start_s)
                if rel_e - rel_s >= 1.2:
                    stitched = await asyncio.to_thread(
                        _apply_cold_open_hook_and_sfx,
                        clip_dest,
                        analysis_dir,
                        rel_s,
                        rel_e,
                        co_l1,
                        co_l2,
                    )
                    if stitched:
                        logger.info("Applied cold-open hook + banner + SFX to %s (%.2fs)", clip_dest.name, rel_e - rel_s)
        except Exception as co_exc:
            logger.warning("Skipping cold-open hook for %s: %s", clip_dest.name, co_exc)

        face_verification.pop("repair_filter", None)
        logger.info(
            "Post-render face verification for %s: verified=%s reason=%s top_sim=%s repaired=%s",
            session.streamer_name,
            face_verification.get("verified"),
            face_verification.get("reason"),
            face_verification.get("top_identity_sim"),
            face_verification.get("repaired"),
        )

        hook_title_clean = censor_profanity_text(
            moment.get("hook_title") or f"Highlight from {session.streamer_name}",
            extra_censor_phrases=extra_censor_words,
        )
        thumbnail_hook_clean = censor_profanity_text(
            moment.get("thumbnail_hook") or hook_title_clean,
            extra_censor_phrases=extra_censor_words,
        )
        streamer_tags = get_streamer_tags(session.streamer_name)
        try:
            strip_and_embed_video_metadata(
                video_path=clip_dest,
                title=hook_title_clean,
                streamer_name=session.streamer_name,
                custom_tags=streamer_tags,
            )
        except Exception as meta_err:
            logger.warning("Metadata embedding failed for %s: %s", clip_dest.name, meta_err)

        thumb_dest = None
        try:
            thumb_dest = generate_viral_thumbnail(
                video_path=clip_dest,
                hook_title=thumbnail_hook_clean,
                streamer_name=session.streamer_name,
            )
            logger.info("Generated high-CTR viral thumbnail for clip %s: %s", clip_id, thumb_dest.name)
        except Exception as th_err:
            logger.warning("Thumbnail generation notice for %s: %s", clip_dest.name, th_err)

        order_res = await db.execute(
            text("SELECT COALESCE(MAX(clip_order), 0) + 1 FROM generated_clips WHERE task_id = :task_id"),
            {"task_id": session.task_id},
        )
        next_order = order_res.scalar() or 1

        source_chunk_idx = min(len(eligible_chunks) - 1, max(0, int(end_s // 60))) if eligible_chunks else 0
        source_chunk_end = eligible_chunks[source_chunk_idx].name if eligible_chunks else None

        clip_workflow_meta = {
            "tags": streamer_tags,
            "streamer": session.streamer_name,
            "platform": session.platform,
            "is_gameplay": bool(moment.get("is_gameplay", False)),
            "thumbnail_hook": thumbnail_hook_clean,
            "clip_transcript": clip_transcript,
            "source_chunk_end": source_chunk_end,
            "topic_niche": moment.get("topic_niche"),
            "content_mode": moment.get("content_mode"),
            "multimodal_breakdown": moment.get("multimodal_breakdown"),
            "action_archetype": moment.get("action_archetype") or "Dynamic Stream Highlight",
            "sensory_analysis": sensory_metrics,
            "thumbnail_path": str(thumb_dest) if thumb_dest else None,
            "face_verification": face_verification,
            "metadata_embedded": True,
            "youtube_ready": True,
        }

        await db.execute(
            text("""
                INSERT INTO generated_clips (
                    id, task_id, filename, file_path, start_time, end_time, duration,
                    relevance_score, virality_score, hook_score, hook_title, reasoning, text, clip_order, workflow_meta
                ) VALUES (
                    :id, :task_id, :filename, :path, :start_time, :end_time, :duration,
                    :relevance, :score, :score, :hook_title, :reason, :text, :clip_order, :wf_meta
                )
            """),
            {
                "id": clip_id,
                "task_id": session.task_id,
                "filename": clip_filename,
                "path": str(clip_dest),
                "start_time": start_str,
                "end_time": end_str,
                "duration": duration,
                "relevance": float(score) / 100.0,
                "score": score,
                "hook_title": hook_title_clean,
                "reason": moment.get("reason") or "Standout live moment",
                "text": censor_profanity_text(
                    moment.get("hook") or "",
                    extra_censor_phrases=extra_censor_words,
                ),
                "clip_order": next_order,
                "wf_meta": json.dumps(clip_workflow_meta),
            },
        )

        await db.execute(
            text("""
                UPDATE tasks
                SET generated_clips_ids = array_append(COALESCE(generated_clips_ids, '{}'), :clip_id),
                    status = 'completed',
                    progress = 100
                WHERE id = :task_id
            """),
            {"task_id": session.task_id, "clip_id": clip_id},
        )

        await record_event(
            db,
            streamer_id=session.streamer_id,
            event_type="clip_generated",
            title=moment.get("hook_title"),
            virality_score=score,
            task_id=session.task_id,
            clip_id=clip_id,
            details=moment,
        )

        if score >= 95:
            logger.info(
                "ULTRA-VIRAL CLIP (Score %d >= 95) detected: '%s'! Queued for prioritized upload.",
                score, hook_title_clean,
            )

        logger.info("Successfully generated live clip: %s (Virality %s)", clip_filename, score)
        session.analyzed_timestamps.add(moment_key)
        accepted_intervals.append((start_s, end_s))
        if clip_transcript:
            recent_clip_texts.append(clip_transcript)
        generated_clips.append({"clip_id": clip_id, "filename": clip_filename, **moment})
        if len(generated_clips) >= 3:
            break

    # Advance watermark cleanly so any reaction starting after the last clip (or carried over from window end) stays in the next batch
    if eligible_chunks:
        if carry_over_start_s is not None:
            carry_idx = max(0, min(len(eligible_chunks) - 1, int(carry_over_start_s // 60)))
            wm_idx = max(0, carry_idx - 1)
            wm_chunk = eligible_chunks[wm_idx]
        elif accepted_intervals:
            max_end_s = max(ae for _, ae in accepted_intervals)
            end_idx = max(0, min(len(eligible_chunks) - 1, int(max_end_s // 60)))
            wm_chunk = eligible_chunks[end_idx]
        else:
            wm_idx = max(0, len(eligible_chunks) - 2)
            wm_chunk = eligible_chunks[wm_idx]
        session.last_clipped_time = wm_chunk.stat().st_mtime
        session.last_clipped_chunk = wm_chunk.name
        logger.info("Advanced batch watermark to %s (carrying trailing chunks into next 8-min window)", wm_chunk.name)

    return generated_clips
