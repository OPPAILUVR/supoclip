"""Multimodal Signal Extractors: Facecam-Only Arousal, Audio Prosody, & Storyboard Grid."""

from __future__ import annotations

import logging
import subprocess
import wave
from pathlib import Path
from typing import Any, Dict, Tuple

import cv2
import numpy as np

from .buffer_manager import _ffmpeg_path

logger = logging.getLogger(__name__)


def analyze_facecam_arousal(
    video_path: str | Path,
    start_s: float = 0.0,
    duration_s: float = 30.0,
    facecam_roi: Tuple[float, float, float, float] = (0.0, 0.0, 0.28, 0.38),
) -> Dict[str, Any]:
    """Measure motion/expression arousal strictly inside the streamer's facecam ROI."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return {"facecam_arousal_score": 50.0, "peak_delta": 0.0, "mean_delta": 0.0}

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(fps / 2))  # 2 fps sampling
    start_frame = max(0, int(start_s * fps))
    end_frame = int((start_s + max(2.0, duration_s)) * fps)
    cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

    prev_gray = None
    deltas = []
    frame_idx = start_frame
    rx, ry, rw, rh = facecam_roi

    while frame_idx <= end_frame:
        if (frame_idx - start_frame) % step != 0:
            if not cap.grab():
                break
            frame_idx += 1
            continue
        ret, frame = cap.read()
        if not ret:
            break
        h, w = frame.shape[:2]
        x1, y1 = max(0, int(w * rx)), max(0, int(h * ry))
        x2, y2 = min(w, int(w * (rx + rw))), min(h, int(h * (ry + rh)))
        roi = frame[y1:y2, x1:x2]
        if roi.size > 0:
            gray = cv2.cvtColor(cv2.resize(roi, (160, 120)), cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (5, 5), 0)
            if prev_gray is not None:
                diff = cv2.absdiff(prev_gray, gray)
                deltas.append(float(np.mean(diff)))
            prev_gray = gray
        frame_idx += 1

    cap.release()
    if len(deltas) < 2:
        return {"facecam_arousal_score": 50.0, "peak_delta": 0.0, "mean_delta": 0.0}

    arr = np.array(deltas, dtype=np.float32)
    mean_d = float(np.mean(arr))
    p90_d = float(np.percentile(arr, 90))
    std_d = float(np.std(arr))
    # Dynamic facial expression spikes: normal talking ~45-60, genuine shock/jump/laughter spikes 75-95
    raw = 28.0 + min(36.0, p90_d * 1.1) + min(36.0, std_d * 2.2)
    score = round(max(0.0, min(100.0, raw)), 1)
    return {
        "facecam_arousal_score": score,
        "mean_delta": round(mean_d, 2),
        "p90_delta": round(p90_d, 2),
        "std_delta": round(std_d, 2),
    }


def analyze_audio_prosody(
    wav_path: str | Path,
    start_s: float = 0.0,
    duration_s: float = 30.0,
) -> Dict[str, Any]:
    """Analyze real vocal pitch (YIN f0), onset cadence, energy bursts, and pauses via librosa."""
    try:
        import librosa
        y, sr = librosa.load(
            str(wav_path),
            sr=16000,
            mono=True,
            offset=max(0.0, float(start_s)),
            duration=max(2.0, float(duration_s)),
        )
        if len(y) < sr:
            return {"prosody_score": 50.0, "burst_ratio": 0.0, "pitch_cv": 0.0}

        rms = librosa.feature.rms(y=y, frame_length=1024, hop_length=512)[0]
        med_rms = float(np.median(rms)) + 1e-6
        burst_ratio = float(np.mean(rms > (med_rms * 2.1)))
        voiced = rms > (med_rms * 0.45)
        pause_ratio = float(np.mean(~voiced))

        # True vocal fundamental frequency (f0) via librosa.yin (65Hz-400Hz human speech range)
        f0 = librosa.yin(y, fmin=65.0, fmax=400.0, sr=sr, frame_length=1024, hop_length=512)
        valid_f0 = f0[(voiced[: len(f0)]) & (f0 > 70.0) & (f0 < 390.0)]
        pitch_cv = (float(np.std(valid_f0)) / max(80.0, float(np.mean(valid_f0)))) if len(valid_f0) >= 6 else 0.15

        # Onset/cadence punchiness
        onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=512)
        onset_cv = float(np.std(onset_env)) / max(0.2, float(np.mean(onset_env)))

        # Real neural speech ratio via Silero VAD (distinguishes speech from game SFX/music)
        speech_ratio = None
        try:
            import silero_vad
            import torch
            from .jump_cut_editor import _get_silero_vad_model

            vad_model = _get_silero_vad_model()
            ts_list = silero_vad.get_speech_timestamps(
                torch.from_numpy(y).float(),
                vad_model,
                sampling_rate=16000,
                min_silence_duration_ms=350,
            )
            speech_samples = sum(max(0, int(t["end"]) - int(t["start"])) for t in ts_list)
            speech_ratio = round(min(1.0, speech_samples / max(1, len(y))), 3)
            # Blend VAD pause estimate with RMS pause ratio
            vad_pause_ratio = max(0.0, 1.0 - speech_ratio)
            pause_ratio = 0.65 * vad_pause_ratio + 0.35 * pause_ratio
        except Exception:
            pass

        pause_bonus = 10.0 if 0.08 <= pause_ratio <= 0.38 else 3.0
        raw = 25.0 + min(30.0, pitch_cv * 95.0) + min(22.0, burst_ratio * 115.0) + min(13.0, onset_cv * 6.0) + pause_bonus
        score = round(max(0.0, min(100.0, raw)), 1)
        out = {
            "prosody_score": score,
            "pitch_cv": round(pitch_cv, 3),
            "burst_ratio": round(burst_ratio, 3),
            "onset_cv": round(onset_cv, 3),
            "pause_ratio": round(pause_ratio, 3),
            "engine": "librosa_yin+silero_vad" if speech_ratio is not None else "librosa_yin",
        }
        if speech_ratio is not None:
            out["speech_ratio"] = speech_ratio
        return out
    except Exception as lib_err:
        logger.debug("Librosa prosody fallback to numpy: %s", lib_err)

    try:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            n_frames = wf.getnframes()
            start_idx = max(0, min(n_frames, int(start_s * sr)))
            count = max(1, min(n_frames - start_idx, int(duration_s * sr)))
            wf.setpos(start_idx)
            raw_bytes = wf.readframes(count)
    except Exception as e:
        logger.debug("Audio prosody read fallback: %s", e)
        return {"prosody_score": 50.0, "burst_ratio": 0.0, "centroid_cv": 0.0}

    samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32)
    if n_channels > 1:
        samples = samples.reshape(-1, n_channels).mean(axis=1)
    if len(samples) < sr:
        return {"prosody_score": 50.0, "burst_ratio": 0.0, "centroid_cv": 0.0}

    samples /= 32768.0
    win = max(1, int(sr * 0.25))  # 250ms windows
    n_wins = len(samples) // win
    if n_wins < 4:
        return {"prosody_score": 50.0, "burst_ratio": 0.0, "centroid_cv": 0.0}

    frames = samples[: n_wins * win].reshape(n_wins, win)
    rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-9)
    med_rms = float(np.median(rms)) + 1e-6
    burst_ratio = float(np.mean(rms > (med_rms * 2.0)))

    freqs = np.fft.rfftfreq(win, d=1.0 / sr)
    centroids = []
    voiced = rms > (med_rms * 0.5)
    for idx, f in enumerate(frames):
        if not voiced[idx]:
            continue
        mag = np.abs(np.fft.rfft(f * np.hanning(win)))
        denom = float(np.sum(mag))
        if denom > 1e-6:
            centroids.append(float(np.sum(freqs * mag) / denom))

    centroid_cv = (float(np.std(centroids)) / max(100.0, float(np.mean(centroids)))) if len(centroids) >= 4 else 0.15
    pause_ratio = float(np.mean(~voiced))

    pause_bonus = 10.0 if 0.08 <= pause_ratio <= 0.38 else 3.0
    raw = 28.0 + min(32.0, centroid_cv * 55.0) + min(30.0, burst_ratio * 120.0) + pause_bonus
    score = round(max(0.0, min(100.0, raw)), 1)
    return {
        "prosody_score": score,
        "burst_ratio": round(burst_ratio, 3),
        "centroid_cv": round(centroid_cv, 3),
        "pause_ratio": round(pause_ratio, 3),
        "engine": "numpy_fft",
    }


def build_storyboard_grid(
    video_path: str | Path,
    output_jpg: str | Path,
    total_duration_s: float = 240.0,
) -> bool:
    """Render a 4x4 storyboard contact sheet across the window for multimodal Gemini vision."""
    interval = max(4.0, total_duration_s / 16.0)
    vf = f"fps=1/{interval:.2f},scale=320:-1,tile=4x4"
    cmd = [
        _ffmpeg_path(), "-y",
        "-i", str(video_path),
        "-vf", vf,
        "-frames:v", "1",
        "-q:v", "4",
        str(output_jpg),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=20)
        return res.returncode == 0 and Path(output_jpg).exists()
    except Exception:
        return False
