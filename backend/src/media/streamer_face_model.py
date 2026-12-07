"""Per-streamer facial identity registry, enrollment, matching, and post-render verification.

Uses OpenCV SFace (`face_recognition_sface_2021dec.onnx`) paired with YuNet 5-point landmarks
to build a persistent 128-D face embedding profile per tracked streamer. Profiles are kept in
memory (`_PROFILES_MEM`) for O(1) lookup during clip creation and synced atomically with
`streamer_face_profiles.json` across backend/worker processes.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from .face_detection import open_yunet_detector

logger = logging.getLogger(__name__)

SFACE_MODEL_PATH = Path(__file__).parent / "models" / "face_recognition_sface_2021dec.onnx"
PROFILES_FILE_PATH = Path(__file__).parent / "streamer_face_profiles.json"

# OpenCV's recommended SFace cosine threshold is 0.363; 0.36 balances pose shifts cleanly.
IDENTITY_MATCH_THRESHOLD = 0.36
IDENTITY_VERIFY_THRESHOLD = 0.34
MAX_STORED_EMBEDDINGS = 6

_REGISTRY_LOCK = threading.RLock()
_SFACE_LOCK = threading.Lock()
_SFACE_INSTANCE: Optional[Any] = None

# Live in-memory cache (keyed by canonical profile_key, plus lowercase alias lookup).
_PROFILES_MEM: Dict[str, Dict[str, Any]] = {}
_ALIAS_TO_KEY: Dict[str, str] = {}
_LOADED_MTIME_NS: int = -1


def _normalize_key(value: Optional[str]) -> str:
    return (value or "").strip().lower().lstrip("@")


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    return (arr / norm) if norm > 1e-8 else arr


def _open_sface_recognizer() -> Optional[Any]:
    global _SFACE_INSTANCE
    if _SFACE_INSTANCE is not None:
        return _SFACE_INSTANCE
    if not SFACE_MODEL_PATH.is_file():
        logger.warning("SFace model not found at %s; face recognition disabled", SFACE_MODEL_PATH)
        return None
    try:
        _SFACE_INSTANCE = cv2.FaceRecognizerSF.create(str(SFACE_MODEL_PATH), "")
        return _SFACE_INSTANCE
    except Exception as exc:
        logger.warning("Failed to initialize SFace recognizer (%s)", exc)
        return None


def _rebuild_aliases_unlocked() -> None:
    _ALIAS_TO_KEY.clear()
    for pkey, prof in _PROFILES_MEM.items():
        for cand in (
            pkey,
            prof.get("streamer_id"),
            prof.get("streamer_name"),
            prof.get("channel_handle"),
            *(prof.get("aliases") or []),
        ):
            nk = _normalize_key(cand)
            if nk:
                _ALIAS_TO_KEY.setdefault(nk, pkey)


def _deserialize_profile(pkey: str, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    centroid_raw = raw.get("centroid")
    samples_raw = raw.get("embeddings") or []
    if not centroid_raw and not samples_raw:
        return None
    samples = [_l2_normalize(v) for v in samples_raw if len(v) == 128]
    if centroid_raw and len(centroid_raw) == 128:
        centroid = _l2_normalize(centroid_raw)
    elif samples:
        centroid = _l2_normalize(np.mean(samples, axis=0))
    else:
        return None
    return {
        "profile_key": pkey,
        "streamer_id": raw.get("streamer_id"),
        "streamer_name": raw.get("streamer_name") or pkey,
        "channel_handle": raw.get("channel_handle"),
        "platform": raw.get("platform"),
        "aliases": list(raw.get("aliases") or []),
        "centroid": centroid,
        "embeddings": samples or [centroid],
        "sample_count": int(raw.get("sample_count") or len(samples) or 1),
        "source_label": raw.get("source_label") or "auto",
        "updated_at": raw.get("updated_at"),
    }


def _ensure_loaded_unlocked() -> None:
    """Sync `_PROFILES_MEM` from disk whenever another process updates `streamer_face_profiles.json`."""
    global _LOADED_MTIME_NS
    if not PROFILES_FILE_PATH.exists():
        if _LOADED_MTIME_NS != 0:
            _PROFILES_MEM.clear()
            _ALIAS_TO_KEY.clear()
            _LOADED_MTIME_NS = 0
        return
    try:
        mtime = PROFILES_FILE_PATH.stat().st_mtime_ns
    except OSError:
        return
    if mtime == _LOADED_MTIME_NS:
        return
    try:
        data = json.loads(PROFILES_FILE_PATH.read_text(encoding="utf-8"))
        raw_profiles = data.get("profiles") if isinstance(data, dict) else {}
        loaded: Dict[str, Dict[str, Any]] = {}
        for pkey, raw in (raw_profiles or {}).items():
            parsed = _deserialize_profile(pkey, raw)
            if parsed is not None:
                loaded[pkey] = parsed
        _PROFILES_MEM.clear()
        _PROFILES_MEM.update(loaded)
        _rebuild_aliases_unlocked()
        _LOADED_MTIME_NS = mtime
    except Exception as exc:
        logger.warning("Failed to reload %s: %s", PROFILES_FILE_PATH, exc)


def _persist_unlocked() -> None:
    global _LOADED_MTIME_NS
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "profiles": {
            pkey: {
                "streamer_id": prof.get("streamer_id"),
                "streamer_name": prof.get("streamer_name"),
                "channel_handle": prof.get("channel_handle"),
                "platform": prof.get("platform"),
                "aliases": prof.get("aliases") or [],
                "centroid": [round(float(x), 6) for x in prof["centroid"].tolist()],
                "embeddings": [
                    [round(float(x), 6) for x in emb.tolist()]
                    for emb in prof["embeddings"]
                ],
                "sample_count": prof.get("sample_count", len(prof["embeddings"])),
                "source_label": prof.get("source_label", "auto"),
                "updated_at": prof.get("updated_at"),
            }
            for pkey, prof in _PROFILES_MEM.items()
        },
    }
    PROFILES_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = PROFILES_FILE_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, PROFILES_FILE_PATH)
    try:
        _LOADED_MTIME_NS = PROFILES_FILE_PATH.stat().st_mtime_ns
    except OSError:
        pass


# Load any existing profiles into memory on module import.
with _REGISTRY_LOCK:
    _ensure_loaded_unlocked()


def list_streamer_face_profiles() -> List[Dict[str, Any]]:
    """Return metadata summaries for all enrolled streamer face profiles."""
    with _REGISTRY_LOCK:
        _ensure_loaded_unlocked()
        return [
            {
                "profile_key": p["profile_key"],
                "streamer_id": p.get("streamer_id"),
                "streamer_name": p.get("streamer_name"),
                "channel_handle": p.get("channel_handle"),
                "platform": p.get("platform"),
                "sample_count": p.get("sample_count", 0),
                "embedding_count": len(p.get("embeddings") or []),
                "source_label": p.get("source_label"),
                "updated_at": p.get("updated_at"),
            }
            for p in _PROFILES_MEM.values()
        ]


def get_streamer_face_profile(
    streamer_name: Optional[str] = None,
    streamer_id: Optional[str] = None,
    channel_handle: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch enrolled streamer face profile from in-memory cache."""
    with _REGISTRY_LOCK:
        _ensure_loaded_unlocked()
        for raw_key in (streamer_id, channel_handle, streamer_name):
            nk = _normalize_key(raw_key)
            if not nk:
                continue
            pkey = _ALIAS_TO_KEY.get(nk)
            if pkey and pkey in _PROFILES_MEM:
                return _PROFILES_MEM[pkey]
        return None


def upsert_streamer_face_profile(
    streamer_name: str,
    embeddings: Sequence[np.ndarray],
    *,
    streamer_id: Optional[str] = None,
    channel_handle: Optional[str] = None,
    platform: Optional[str] = None,
    source_label: str = "auto",
) -> Optional[Dict[str, Any]]:
    """Save or merge normalized 128-D face embeddings into memory and disk store."""
    clean_embs = [_l2_normalize(e) for e in embeddings if np.asarray(e).size == 128]
    if not clean_embs:
        return None

    with _REGISTRY_LOCK:
        _ensure_loaded_unlocked()
        existing = get_streamer_face_profile(streamer_name, streamer_id=streamer_id, channel_handle=channel_handle)
        pkey = existing["profile_key"] if existing else (
            _normalize_key(channel_handle) or _normalize_key(streamer_name) or _normalize_key(streamer_id)
        )
        if not pkey:
            return None

        # Keep existing diverse embeddings consistent with the dominant cluster, then append new diverse ones.
        kept: List[np.ndarray] = []
        if existing and source_label == "auto_refine":
            kept.extend(existing["embeddings"][:MAX_STORED_EMBEDDINGS])
        for cand in clean_embs:
            if len(kept) >= MAX_STORED_EMBEDDINGS:
                break
            if not kept or max(float(np.dot(cand, k)) for k in kept) < 0.93:
                kept.append(cand)
        if not kept:
            kept = [clean_embs[0]]

        centroid = _l2_normalize(np.mean(kept, axis=0))
        aliases = set(existing.get("aliases", []) if existing else [])
        for a in (streamer_id, streamer_name, channel_handle):
            na = _normalize_key(a)
            if na:
                aliases.add(na)

        prof = {
            "profile_key": pkey,
            "streamer_id": streamer_id or (existing.get("streamer_id") if existing else None),
            "streamer_name": streamer_name or (existing.get("streamer_name") if existing else pkey),
            "channel_handle": channel_handle or (existing.get("channel_handle") if existing else None),
            "platform": platform or (existing.get("platform") if existing else None),
            "aliases": sorted(aliases),
            "centroid": centroid,
            "embeddings": kept,
            "sample_count": len(clean_embs),
            "source_label": source_label,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _PROFILES_MEM[pkey] = prof
        _rebuild_aliases_unlocked()
        _persist_unlocked()
        logger.info(
            "Saved face model for streamer '%s' (key=%s, stored=%d embeddings, source=%s)",
            prof["streamer_name"], pkey, len(kept), source_label,
        )
        return prof


def delete_streamer_face_profile(
    streamer_id: Optional[str] = None,
    streamer_name: Optional[str] = None,
    channel_handle: Optional[str] = None,
) -> bool:
    """Remove a streamer's face profile from memory and persistent store."""
    with _REGISTRY_LOCK:
        _ensure_loaded_unlocked()
        prof = get_streamer_face_profile(streamer_name, streamer_id=streamer_id, channel_handle=channel_handle)
        if not prof:
            return False
        _PROFILES_MEM.pop(prof["profile_key"], None)
        _rebuild_aliases_unlocked()
        _persist_unlocked()
        return True


def compute_face_embedding(frame_bgr: np.ndarray, raw_face_row: np.ndarray) -> Optional[np.ndarray]:
    """Extract normalized 128-D SFace embedding for one 15-element YuNet detection row."""
    rec = _open_sface_recognizer()
    if rec is None or raw_face_row is None or len(raw_face_row) < 15:
        return None
    try:
        with _SFACE_LOCK:
            aligned = rec.alignCrop(frame_bgr, np.asarray(raw_face_row, dtype=np.float32))
            feat = rec.feature(aligned)
        return _l2_normalize(feat)
    except Exception:
        return None


def score_embedding_against_profile(emb: np.ndarray, profile: Dict[str, Any]) -> float:
    """Return max cosine similarity of an embedding against a streamer's stored embeddings."""
    if emb is None or not profile:
        return -1.0
    norm_emb = _l2_normalize(emb)
    refs = [profile["centroid"], *profile.get("embeddings", [])]
    return float(max(float(np.dot(norm_emb, ref)) for ref in refs))


def extract_faces_and_embeddings(
    frame_bgr: np.ndarray,
    detector: Optional[Any] = None,
    min_det_score: float = 0.65,
) -> List[Tuple[np.ndarray, Optional[np.ndarray]]]:
    """Detect faces with 5 landmarks and compute normalized SFace embeddings."""
    det = detector or open_yunet_detector()
    if det is None or frame_bgr is None:
        return []
    if hasattr(det, "detect_with_landmarks"):
        raw_faces = det.detect_with_landmarks(frame_bgr)
    else:
        raw_faces = [
            np.array([b[0], b[1], b[2], b[3], *([0.0] * 10), b[4]], dtype=np.float32)
            for b in det.detect(frame_bgr)
        ]
    out: List[Tuple[np.ndarray, Optional[np.ndarray]]] = []
    for row in raw_faces:
        if float(row[14]) < min_det_score:
            continue
        emb = compute_face_embedding(frame_bgr, row) if np.any(row[4:14] != 0.0) else None
        out.append((row, emb))
    return out


def enroll_streamer_from_frames(
    frames_bgr: Sequence[np.ndarray],
    streamer_name: str,
    *,
    streamer_id: Optional[str] = None,
    channel_handle: Optional[str] = None,
    platform: Optional[str] = None,
    source_label: str = "frames",
    hint_box: Optional[Tuple[float, float, float, float]] = None,
) -> Optional[Dict[str, Any]]:
    """Extract and cluster face embeddings across frames to isolate the host streamer."""
    detector = open_yunet_detector()
    if detector is None:
        return None

    observations: List[Dict[str, Any]] = []
    for fidx, frame in enumerate(frames_bgr):
        if frame is None:
            continue
        fh, fw = frame.shape[:2]
        for row, emb in extract_faces_and_embeddings(frame, detector=detector, min_det_score=0.68):
            if emb is None:
                continue
            cx = float(row[0] + row[2] / 2)
            cy = float(row[1] + row[3] / 2)
            if hint_box is not None:
                hx0, hy0, hx1, hy1 = hint_box
                if not (hx0 <= cx <= hx1 and hy0 <= cy <= hy1):
                    continue
            diag = float(np.hypot(fw / 2, fh / 2))
            cdist = float(
                min(
                    np.hypot(cx, cy),
                    np.hypot(fw - cx, cy),
                    np.hypot(cx, fh - cy),
                    np.hypot(fw - cx, fh - cy),
                ) / max(1.0, diag)
            )
            observations.append({
                "frame_idx": fidx,
                "emb": emb,
                "score": float(row[14]),
                "h_frac": float(row[3]) / max(1, fh),
                "corner_dist": cdist,
                "in_corner": cdist < 0.56 and float(row[3]) / max(1, fh) < 0.30,
            })

    if not observations:
        return None

    # Cluster by cosine similarity (>= 0.42) so identical streamer across frames/positions groups together.
    groups: List[List[Dict[str, Any]]] = []
    for obs in observations:
        matched_group = None
        best_sim = 0.42
        for g in groups:
            centroid = _l2_normalize(np.mean([x["emb"] for x in g], axis=0))
            sim = float(np.dot(obs["emb"], centroid))
            if sim > best_sim:
                best_sim = sim
                matched_group = g
        if matched_group is not None:
            matched_group.append(obs)
        else:
            groups.append([obs])

    # Rank identity groups: distinct frame count, corner webcam preference, and detection quality.
    def _group_rank(g: List[Dict[str, Any]]) -> Tuple[float, float, float]:
        distinct_frames = len({x["frame_idx"] for x in g})
        corner_ratio = float(np.mean([1.0 if x["in_corner"] else 0.0 for x in g]))
        mean_score = float(np.mean([x["score"] for x in g]))
        return (distinct_frames + corner_ratio * 0.75, corner_ratio, mean_score)

    best_group = max(groups, key=_group_rank)
    best_group.sort(key=lambda x: x["score"], reverse=True)
    return upsert_streamer_face_profile(
        streamer_name=streamer_name,
        embeddings=[x["emb"] for x in best_group],
        streamer_id=streamer_id,
        channel_handle=channel_handle,
        platform=platform,
        source_label=source_label,
    )


def enroll_streamer_from_video_file(
    video_path: Path,
    streamer_name: str,
    *,
    streamer_id: Optional[str] = None,
    channel_handle: Optional[str] = None,
    platform: Optional[str] = None,
    source_label: str = "video",
    max_frames: int = 8,
    hint_box: Optional[Tuple[float, float, float, float]] = None,
) -> Optional[Dict[str, Any]]:
    """Sample frames evenly from a local video file and enroll the host streamer's face."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None
    frames: List[np.ndarray] = []
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        duration = total / fps if fps > 0 else 0.0
        if duration <= 0.4:
            return None
        for t in np.linspace(0.3, max(0.3, duration - 0.3), max_frames):
            cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000)
            ok, frame = cap.read()
            if ok and frame is not None:
                frames.append(frame)
    finally:
        cap.release()
    return enroll_streamer_from_frames(
        frames,
        streamer_name=streamer_name,
        streamer_id=streamer_id,
        channel_handle=channel_handle,
        platform=platform,
        source_label=source_label,
        hint_box=hint_box,
    )


def _grab_remote_frame(media_url: str, timestamp_s: int, ffmpeg_bin: str = "ffmpeg") -> Optional[np.ndarray]:
    """Grab one BGR frame at `timestamp_s` from a live or VOD URL via ffmpeg pipe."""
    cmd = [
        ffmpeg_bin, "-y",
        "-ss", str(max(0, int(timestamp_s))),
        "-i", media_url,
        "-vframes", "1",
        "-f", "image2pipe",
        "-vcodec", "png",
        "-",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=14)
        if res.returncode != 0 or not res.stdout:
            return None
        arr = np.frombuffer(res.stdout, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _download_image_frame(url: str) -> Optional[np.ndarray]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            arr = np.frombuffer(resp.read(), dtype=np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def enroll_streamer_from_channel(
    platform: str,
    channel_url: str,
    streamer_name: str,
    *,
    streamer_id: Optional[str] = None,
    channel_handle: Optional[str] = None,
    stream_url: Optional[str] = None,
    ffmpeg_bin: str = "ffmpeg",
) -> Optional[Dict[str, Any]]:
    """Build a streamer's face model from live stream URL, latest VOD archives, or channel thumbnails."""
    frames: List[np.ndarray] = []

    if stream_url:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for fr in pool.map(lambda s: _grab_remote_frame(stream_url, s, ffmpeg_bin), (0, 2, 4)):
                if fr is not None:
                    frames.append(fr)
        if frames:
            prof = enroll_streamer_from_frames(
                frames,
                streamer_name=streamer_name,
                streamer_id=streamer_id,
                channel_handle=channel_handle,
                platform=platform,
                source_label="live_probe",
            )
            if prof is not None:
                return prof

    # Offline channel fallback: inspect latest VOD / stream archive via yt-dlp.
    try:
        import yt_dlp
        from ..services.live_clipper.cookies_and_probe import get_youtube_cookies_file
    except Exception:
        return None

    clean_handle = (channel_handle or "").strip().lstrip("@")
    plat = (platform or "").lower()
    if plat == "twitch" and clean_handle:
        probe_targets = [f"https://www.twitch.tv/{clean_handle}/videos?filter=archives&sort=time"]
    elif plat == "youtube" and clean_handle:
        base = channel_url.removesuffix("/live").rstrip("/")
        probe_targets = [f"{base}/streams", f"{base}/videos"]
    else:
        probe_targets = [channel_url]

    cookie_file = get_youtube_cookies_file()
    flat_opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlist_items": "1",
    }
    if cookie_file:
        flat_opts["cookiefile"] = cookie_file

    target_video_url: Optional[str] = None
    thumb_url: Optional[str] = None
    for target in probe_targets:
        try:
            with yt_dlp.YoutubeDL(flat_opts) as ydl:
                info = ydl.extract_info(target, download=False)
            if not info:
                continue
            entries = info.get("entries") or []
            entry = entries[0] if entries else info
            target_video_url = entry.get("url") or entry.get("webpage_url")
            thumb_url = entry.get("thumbnail") or (
                (entry.get("thumbnails") or [{}])[-1].get("url") if entry.get("thumbnails") else None
            )
            if target_video_url:
                break
        except Exception:
            continue

    if target_video_url:
        vod_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "format": "best[height<=1080]/best",
        }
        if cookie_file:
            vod_opts["cookiefile"] = cookie_file
        try:
            with yt_dlp.YoutubeDL(vod_opts) as ydl:
                vinfo = ydl.extract_info(target_video_url, download=False)
            vod_stream_url = vinfo.get("url") if vinfo else None
            dur = float((vinfo or {}).get("duration") or 1800)
            if not thumb_url and vinfo:
                thumb_url = vinfo.get("thumbnail")
            if vod_stream_url:
                stamps = [int(t) for t in np.linspace(min(300, max(10, dur * 0.12)), min(max(60, dur * 0.80), 3600), 5)]
                with ThreadPoolExecutor(max_workers=5) as pool:
                    for fr in pool.map(lambda s: _grab_remote_frame(vod_stream_url, s, ffmpeg_bin), stamps):
                        if fr is not None:
                            frames.append(fr)
        except Exception as exc:
            logger.debug("VOD stream sampling notice for %s: %s", streamer_name, exc)

    if not frames and thumb_url:
        thumb_img = _download_image_frame(thumb_url)
        if thumb_img is not None:
            frames.append(thumb_img)

    if not frames:
        return None

    return enroll_streamer_from_frames(
        frames,
        streamer_name=streamer_name,
        streamer_id=streamer_id,
        channel_handle=channel_handle,
        platform=platform,
        source_label="channel_vod",
    )


def verify_rendered_clip_face_layout(
    rendered_video_path: Path,
    source_video_path: Path,
    streamer_name: str,
    streamer_id: Optional[str] = None,
    layout_type: str = "twitch_vertical_40_60",
) -> Dict[str, Any]:
    """Post-render verification: confirm the saved streamer's face appears in the top tile.

    If a streamer face model exists and the rendered top panel shows either no face or a wrong
    person while `source_video_path` contains a verified corner match for that streamer, builds
    a repaired `40_60` filter locked to the streamer's face cluster.
    """
    profile = get_streamer_face_profile(streamer_name, streamer_id=streamer_id)
    if not rendered_video_path.exists():
        return {"verified": False, "needs_repair": False, "reason": "missing_rendered_video"}

    detector = open_yunet_detector()
    if detector is None:
        return {"verified": True, "needs_repair": False, "reason": "no_face_detector"}

    cap = cv2.VideoCapture(str(rendered_video_path))
    if not cap.isOpened():
        return {"verified": False, "needs_repair": False, "reason": "unreadable_rendered_video"}

    top_faces_found = 0
    frames_checked = 0
    top_sims: List[float] = []
    is_split = layout_type in {"twitch_vertical_40_60", "side_by_side"} or layout_type.startswith("deterministic_40_60")

    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        duration = total / fps if fps > 0 else 0.0
        sample_times = np.linspace(0.3, max(0.3, duration - 0.3), 6) if duration > 0.6 else [0.0]
        for t in sample_times:
            cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            frames_checked += 1
            rh, rw = frame.shape[:2]
            roi = frame[: min(rh, int(rh * 0.42)), :] if is_split else frame
            found = extract_faces_and_embeddings(roi, detector=detector, min_det_score=0.60)
            if found:
                top_faces_found += 1
                if profile is not None:
                    best_frame_sim = max(
                        (score_embedding_against_profile(emb, profile) for _, emb in found if emb is not None),
                        default=-1.0,
                    )
                    if best_frame_sim >= -0.5:
                        top_sims.append(best_frame_sim)
    finally:
        cap.release()

    if frames_checked == 0:
        return {"verified": False, "needs_repair": False, "reason": "no_frames_read"}

    top_presence = top_faces_found / frames_checked
    top_identity_sim = float(np.percentile(top_sims, 75)) if top_sims else None

    # No enrolled model yet -> pass as long as top tile contains a face (or crop layout).
    if profile is None:
        ok = top_presence >= 0.25 or layout_type == "crop_ambient_blur"
        return {
            "verified": ok,
            "needs_repair": False,
            "has_face_model": False,
            "top_face_presence": round(top_presence, 3),
            "top_identity_sim": None,
            "reason": "verified_no_model" if ok else "no_face_in_top_tile",
        }

    identity_ok = top_identity_sim is not None and top_identity_sim >= IDENTITY_VERIFY_THRESHOLD
    if top_presence >= 0.25 and identity_ok:
        return {
            "verified": True,
            "needs_repair": False,
            "has_face_model": True,
            "top_face_presence": round(top_presence, 3),
            "top_identity_sim": round(top_identity_sim, 3),
            "reason": "verified_identity_match",
        }

    # Verification failed or ambiguous: check source_video_path for a stronger streamer face match.
    repair_filter: Optional[Dict[str, Any]] = None
    best_source_sim: Optional[float] = None
    if source_video_path.exists():
        from .ffmpeg import ffprobe_video_size
        from .layouts.split_40_60.detector import detect_streamer_layout

        try:
            sw, sh = ffprobe_video_size(source_video_path)
            if sw >= 320 and sh >= 240:
                candidate_layout = detect_streamer_layout(
                    source_video_path,
                    sw,
                    sh,
                    max_samples=24,
                    streamer_name=streamer_name,
                    streamer_id=streamer_id,
                    force_identity_only=True,
                )
                if candidate_layout is not None:
                    best_source_sim = candidate_layout.get("identity_sim")
                    if best_source_sim is not None and best_source_sim >= IDENTITY_MATCH_THRESHOLD:
                        if top_identity_sim is None or best_source_sim > top_identity_sim + 0.10:
                            repair_filter = candidate_layout
        except Exception as exc:
            logger.warning("Post-render source recheck failed for %s: %s", streamer_name, exc)

    if repair_filter is not None:
        return {
            "verified": False,
            "needs_repair": True,
            "has_face_model": True,
            "top_face_presence": round(top_presence, 3),
            "top_identity_sim": round(top_identity_sim, 3) if top_identity_sim is not None else None,
            "best_source_sim": round(best_source_sim, 3) if best_source_sim is not None else None,
            "repair_filter": repair_filter,
            "reason": "top_tile_mismatch_repaired_from_face_model",
        }

    verified_soft = top_presence >= 0.25 and (
        top_identity_sim is None or best_source_sim is None or best_source_sim < IDENTITY_MATCH_THRESHOLD
    )
    return {
        "verified": verified_soft,
        "needs_repair": False,
        "has_face_model": True,
        "top_face_presence": round(top_presence, 3),
        "top_identity_sim": round(top_identity_sim, 3) if top_identity_sim is not None else None,
        "reason": "verified_soft_fallback" if verified_soft else "top_tile_missing_streamer_face",
    }
