"""Auto Jump-Cut Silence Removal using Silero VAD (with librosa fallback) + FFmpeg trim/concat + subtitle remapping."""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .buffer_manager import _ffmpeg_path

logger = logging.getLogger(__name__)

_VAD_LOCK = threading.Lock()
_VAD_MODEL = None


def _get_silero_vad_model():
    global _VAD_MODEL
    if _VAD_MODEL is not None:
        return _VAD_MODEL
    with _VAD_LOCK:
        if _VAD_MODEL is None:
            import silero_vad
            _VAD_MODEL = silero_vad.load_silero_vad()
    return _VAD_MODEL


def compute_keep_intervals(
    wav_path: str | Path,
    clip_duration_s: float,
    min_silence_s: float = 0.45,
    pad_s: float = 0.10,
    top_db: float = 32.0,
    min_output_duration_s: float = 30.0,
    offset_s: float = 0.0,
    read_duration_s: float | None = None,
) -> List[Tuple[float, float]]:
    """Return (start, end) intervals to keep, removing dead-air silences > min_silence_s."""
    dur = max(1.0, float(clip_duration_s))
    try:
        import librosa
        y, sr = librosa.load(
            str(wav_path),
            sr=16000,
            mono=True,
            offset=max(0.0, float(offset_s)),
            duration=float(read_duration_s) if read_duration_s is not None else None,
        )
        if len(y) < sr:
            return [(0.0, dur)]
    except Exception as e:
        logger.debug("Jump-cut audio load fallback: %s", e)
        return [(0.0, dur)]

    raw_intervals: List[Tuple[int, int]] = []
    vad_intervals: List[Tuple[int, int]] = []
    try:
        import silero_vad
        import torch

        model = _get_silero_vad_model()
        wav_tensor = torch.from_numpy(y).float()
        ts_list = silero_vad.get_speech_timestamps(
            wav_tensor,
            model,
            sampling_rate=16000,
            min_silence_duration_ms=max(200, int(min_silence_s * 1000)),
            speech_pad_ms=max(40, int(pad_s * 1000)),
        )
        vad_intervals = [(int(t["start"]), int(t["end"])) for t in ts_list]
    except Exception as vad_err:
        logger.debug("Silero VAD jump-cut fallback to librosa: %s", vad_err)

    # Fuse Silero VAD (speech) + librosa (high-energy non-speech reactions like laughs/screams)
    lib_intervals: List[Tuple[int, int]] = []
    try:
        # Use stricter top_db when VAD succeeded so only loud reaction bursts are added; full top_db on fallback
        eff_top_db = min(top_db, 22.0) if vad_intervals else top_db
        lib_intervals = [
            (int(s), int(e))
            for s, e in librosa.effects.split(y, top_db=eff_top_db, frame_length=1024, hop_length=256)
        ]
    except Exception as e:
        logger.debug("Jump-cut librosa split fallback: %s", e)

    raw_intervals = sorted(vad_intervals + lib_intervals, key=lambda pair: pair[0])

    if len(raw_intervals) == 0:
        return [(0.0, dur)]

    # Expand each active audio interval by pad_s and merge gaps <= min_silence_s
    padded: List[Tuple[float, float]] = []
    for s_idx, e_idx in raw_intervals:
        s_t = max(0.0, (s_idx / 16000.0) - pad_s)
        e_t = min(dur, (e_idx / 16000.0) + pad_s)
        if not padded:
            padded.append((s_t, e_t))
        else:
            prev_s, prev_e = padded[-1]
            if s_t - prev_e <= min_silence_s:
                padded[-1] = (prev_s, max(prev_e, e_t))
            else:
                padded.append((s_t, e_t))

    # Filter tiny <0.25s blips and enforce minimum output duration
    kept = [(round(s, 3), round(e, 3)) for s, e in padded if (e - s) >= 0.25]
    if len(kept) <= 1 or len(kept) > 22:
        return [(0.0, dur)]

    kept_dur = sum(e - s for s, e in kept)
    removed_s = dur - kept_dur
    if kept_dur < min_output_duration_s or removed_s < 1.5:
        return [(0.0, dur)]

    return kept


def _map_clip_time(t_rel: float, keep_intervals: List[Tuple[float, float]]) -> float:
    """Map a clip-relative timestamp onto the concatenated jump-cut timeline."""
    acc = 0.0
    for ks, ke in keep_intervals:
        seg_len = ke - ks
        if t_rel <= ks:
            return acc
        if t_rel <= ke:
            return acc + (t_rel - ks)
        acc += seg_len
    return acc


def remap_segments_for_keep_intervals(
    segments: List[Dict[str, Any]],
    clip_start_s: float,
    clip_end_s: float,
    keep_intervals: List[Tuple[float, float]],
) -> List[Dict[str, Any]]:
    """Shift Whisper segment & word timestamps to match the jump-cut timeline (relative to clip_start_s)."""
    remapped: List[Dict[str, Any]] = []
    for seg in segments:
        ss = float(seg.get("start", 0.0))
        se = float(seg.get("end", 0.0))
        if se <= clip_start_s or ss >= clip_end_s:
            continue
        rel_s = max(0.0, ss - clip_start_s)
        rel_e = min(clip_end_s - clip_start_s, se - clip_start_s)
        new_s = clip_start_s + _map_clip_time(rel_s, keep_intervals)
        new_e = clip_start_s + _map_clip_time(rel_e, keep_intervals)
        if new_e <= new_s + 0.05:
            continue

        new_seg = dict(seg)
        new_seg["start"] = new_s
        new_seg["end"] = new_e
        if seg.get("words"):
            new_words = []
            for w in seg["words"]:
                ws = float(w.get("start", ss))
                we = float(w.get("end", se))
                if we <= clip_start_s or ws >= clip_end_s:
                    continue
                nw_s = clip_start_s + _map_clip_time(max(0.0, ws - clip_start_s), keep_intervals)
                nw_e = clip_start_s + _map_clip_time(min(clip_end_s - clip_start_s, we - clip_start_s), keep_intervals)
                if nw_e > nw_s:
                    nw = dict(w)
                    nw["start"] = nw_s
                    nw["end"] = nw_e
                    new_words.append(nw)
            new_seg["words"] = new_words
        remapped.append(new_seg)
    return remapped


def apply_jump_cuts_ffmpeg(
    input_mp4: Path,
    output_mp4: Path,
    keep_intervals: List[Tuple[float, float]],
    has_audio: bool = True,
) -> bool:
    """Concatenate kept intervals with FFmpeg trim/atrim + setpts."""
    if len(keep_intervals) <= 1:
        return False

    parts: List[str] = []
    concat_inputs: List[str] = []
    for idx, (ks, ke) in enumerate(keep_intervals):
        parts.append(f"[0:v]trim=start={ks:.3f}:end={ke:.3f},setpts=PTS-STARTPTS[v{idx}];")
        if has_audio:
            parts.append(f"[0:a]atrim=start={ks:.3f}:end={ke:.3f},asetpts=PTS-STARTPTS[a{idx}];")
            concat_inputs.append(f"[v{idx}][a{idx}]")
        else:
            concat_inputs.append(f"[v{idx}]")

    n = len(keep_intervals)
    if has_audio:
        parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[vout][aout]")
        maps = ["-map", "[vout]", "-map", "[aout]"]
    else:
        parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=0[vout]")
        maps = ["-map", "[vout]"]

    cmd = [
        _ffmpeg_path(), "-y",
        "-i", str(input_mp4),
        "-filter_complex", "".join(parts),
        *maps,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-pix_fmt", "yuv420p",
        str(output_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return res.returncode == 0 and output_mp4.exists()
