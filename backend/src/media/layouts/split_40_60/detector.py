"""Universal Streamer Facecam + Gameplay Detection for 40/60 Split Vertical Layout."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np

from ...face_detection import open_yunet_detector
from ...streamer_face_model import (
    IDENTITY_MATCH_THRESHOLD,
    compute_face_embedding,
    enroll_streamer_from_frames,
    get_streamer_face_profile,
    score_embedding_against_profile,
)
from .filter_builder import (
    build_corner_40_60_filter,
    build_fullscreen_9_16_filter,
    build_side_by_side_filter,
)

logger = logging.getLogger(__name__)


def _cluster_face_detections(
    face_detections: List[Dict[str, Any]],
    width: int,
    height: int,
    total_sampled: int,
) -> List[Dict[str, Any]]:
    """Cluster face boxes across sampled frames without same-frame double counting."""
    tol_x = max(120.0, width * 0.10)
    tol_y = max(100.0, height * 0.10)
    clusters: List[Dict[str, Any]] = []
    for d in face_detections:
        bx, by, bw, bh, _ = d["box"]
        cx, cy = bx + bw / 2, by + bh / 2
        fidx = d["frame_idx"]
        best_cluster = None
        best_dist = float("inf")
        for c in clusters:
            if fidx in c["frame_idxs"]:
                continue
            dx, dy = abs(cx - c["cx"]), abs(cy - c["cy"])
            if dx < tol_x and dy < tol_y:
                dist = dx + dy
                if dist < best_dist:
                    best_dist = dist
                    best_cluster = c
        if best_cluster is not None:
            best_cluster["boxes"].append(d["box"])
            best_cluster["frame_idxs"].add(fidx)
            best_cluster["cx"] = float(np.mean([b[0] + b[2] / 2 for b in best_cluster["boxes"]]))
            best_cluster["cy"] = float(np.mean([b[1] + b[3] / 2 for b in best_cluster["boxes"]]))
        else:
            clusters.append({"cx": cx, "cy": cy, "boxes": [d["box"]], "frame_idxs": {fidx}})

    min_count = max(2, int(np.ceil(total_sampled * 0.25)))
    max_std_x = max(65.0, width * 0.065)
    max_std_y = max(65.0, height * 0.065)
    stable_clusters: List[Dict[str, Any]] = []
    for c in clusters:
        n = len(c["frame_idxs"])
        if n < min_count:
            continue
        cx, cy = c["cx"], c["cy"]
        med_w = float(np.median([b[2] for b in c["boxes"]]))
        med_h = float(np.median([b[3] for b in c["boxes"]]))
        std_x = float(np.std([b[0] + b[2] / 2 for b in c["boxes"]]))
        std_y = float(np.std([b[1] + b[3] / 2 for b in c["boxes"]]))
        if std_x < max_std_x and std_y < max_std_y:
            stable_clusters.append({
                "cx": cx,
                "cy": cy,
                "w": med_w,
                "h": med_h,
                "count": n,
                "presence": n / max(1, total_sampled),
                "std_x": std_x,
                "std_y": std_y,
                "h_frac": med_h / height,
                "w_frac": med_w / width,
                "cx_frac": cx / width,
                "cy_frac": cy / height,
            })
    return stable_clusters


def _find_side_by_side_divider(
    frames_spread: List[np.ndarray],
    primary: Dict[str, Any],
    width: int,
) -> Optional[int]:
    """Find a true full-height vertical stream divider (ignoring inset browser players)."""
    if not frames_spread:
        return None
    grads = [
        np.abs(cv2.Sobel(g_frame, cv2.CV_64F, 1, 0, ksize=3))
        for g_frame in frames_spread
    ]
    median_2d = np.median(grads, axis=0)
    col_mean = np.mean(median_2d, axis=0)
    s_start, s_end = int(width * 0.32), int(width * 0.68)
    search_region = col_mean[s_start:s_end]
    if len(search_region) == 0:
        return None
    peak_idx = int(np.argmax(search_region))
    peak_val = float(search_region[peak_idx])
    median_val = float(np.median(search_region))
    if peak_val <= max(12.0, median_val * 2.2):
        return None
    candidate_div = s_start + peak_idx
    # Require the seam to span most of the frame height so portrait browser embeds don't qualify.
    band = median_2d[:, max(0, candidate_div - 1):min(width, candidate_div + 2)].max(axis=1)
    if float(np.mean(band >= 8.0)) < 0.70:
        return None
    if (candidate_div < primary["cx"] and primary["cx_frac"] > 0.52) or (
        candidate_div > primary["cx"] and primary["cx_frac"] < 0.48
    ):
        logger.info("Found strong vertical stream divider at x=%d (ratio=%.3f)", candidate_div, candidate_div / width)
        return candidate_div
    return None


def _compute_temporal_gradients(
    frames_spread: List[np.ndarray],
) -> tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    """Median absolute spatial gradients across frames to isolate persistent OBS overlay edges."""
    if not frames_spread:
        return None, None
    floats = [f.astype(np.float32) for f in frames_spread]
    vgrad = np.median([np.abs(np.diff(g, axis=1)) for g in floats], axis=0)
    hgrad = np.median([np.abs(np.diff(g, axis=0)) for g in floats], axis=0)
    return vgrad, hgrad


def _measure_face_motion(
    frames_spread: List[np.ndarray],
    c: Dict[str, Any],
    width: int,
    height: int,
) -> Optional[float]:
    """Measure average inter-frame pixel change inside a candidate's face region."""
    if len(frames_spread) < 2:
        return None
    x0 = max(0, int(c["cx"] - c["w"] * 0.45))
    x1 = min(width, int(c["cx"] + c["w"] * 0.45))
    y0 = max(0, int(c["cy"] - c["h"] * 0.45))
    y1 = min(height, int(c["cy"] + c["h"] * 0.45))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    diffs = [
        float(np.mean(np.abs(frames_spread[i + 1][y0:y1, x0:x1].astype(np.float32) - frames_spread[i][y0:y1, x0:x1].astype(np.float32))))
        for i in range(len(frames_spread) - 1)
    ]
    return float(np.mean(diffs)) if diffs else None


def _score_corner_candidate(
    c: Dict[str, Any],
    width: int,
    height: int,
    vgrad: Optional[np.ndarray],
    hgrad: Optional[np.ndarray],
    face_motion: Optional[float],
) -> Dict[str, Any]:
    """Score a corner face cluster on how likely it is to be the host's live OBS webcam."""
    diag = float(np.hypot(width / 2, height / 2))
    cdist = float(
        min(
            np.hypot(width - c["cx"], c["cy"]),
            np.hypot(c["cx"], c["cy"]),
            np.hypot(width - c["cx"], height - c["cy"]),
            np.hypot(c["cx"], height - c["cy"]),
        )
        / diag
    )
    is_left = c["cx"] < width / 2
    is_top = c["cy"] < height / 2
    fx0 = max(0.0, c["cx"] - c["w"] / 2)
    fx1 = min(float(width), c["cx"] + c["w"] / 2)
    fy0 = max(0.0, c["cy"] - c["h"] / 2)
    fy1 = min(float(height), c["cy"] + c["h"] / 2)

    obs_inner_x: Optional[int] = None
    has_outer_x_barrier = False
    has_outer_y_barrier = False

    if vgrad is not None and hgrad is not None:
        y_band_0 = max(0, int(fy0 - c["h"] * 0.4))
        y_band_1 = min(height, int(fy1 + c["h"] * 0.4))
        if y_band_1 > y_band_0:
            # 1. Measure sharp stationary OBS inner vertical border.
            if is_left:
                xa, xb = int(fx1 + c["w"] * 0.05), min(width - 1, int(c["cx"] + c["w"] * 4.5))
            else:
                xa, xb = max(0, int(c["cx"] - c["w"] * 4.5)), int(fx0 - c["w"] * 0.05)
            if xb - xa >= 6:
                prof = vgrad[y_band_0:y_band_1, xa:xb].mean(axis=0)
                peak = float(prof.max())
                if peak >= max(10.0, float(np.median(prof)) * 2.2):
                    cand_ix = xa + int(np.argmax(prof)) + 1
                    obs_w = cand_ix if is_left else (width - cand_ix)
                    if 0.14 * width <= obs_w <= 0.36 * width:
                        obs_inner_x = cand_ix

            # 2. Check for a vertical UI seam (browser sidebar / chat pane) outside the face.
            if is_left:
                oxa, oxb = 2, max(2, int(fx0 - c["w"] * 0.1))
            else:
                oxa, oxb = min(width - 2, int(fx1 + c["w"] * 0.1)), width - 2
            if oxb - oxa >= 4:
                ox_prof = (vgrad[y_band_0:y_band_1, oxa:oxb] >= 12.0).mean(axis=0)
                if float(ox_prof.max()) >= 0.65:
                    has_outer_x_barrier = True

        # 3. Check for a screen-spanning horizontal UI seam (Chrome tabs/URL or OS taskbar) outside face.
        cx0 = max(0, int(c["cx"] - c["w"] * 1.2))
        cx1 = min(width, int(c["cx"] + c["w"] * 1.2))
        mid0, mid1 = int(width * 0.36), int(width * 0.64)
        if is_top:
            oya, oyb = 2, min(int(height * 0.16), max(2, int(fy0 - c["h"] * 0.05)))
        else:
            oya, oyb = max(int(height * 0.84), min(height - 2, int(fy1 + c["h"] * 0.05))), height - 2
        if oyb - oya >= 3 and cx1 > cx0 and mid1 > mid0:
            near_edge = hgrad[oya:oyb, cx0:cx1].mean(axis=1)
            mid_edge = hgrad[oya:oyb, mid0:mid1].mean(axis=1)
            for row_i in range(len(near_edge)):
                if near_edge[row_i] >= 14.0 and mid_edge[row_i] >= 12.0:
                    has_outer_y_barrier = True
                    break

    side_margin = (fx0 / width) if is_left else ((width - fx1) / width)
    score = c["presence"] * 3.0
    score += (1.0 - min(1.0, cdist / 0.58)) * 0.9
    if has_outer_x_barrier:
        score -= 1.2
    elif side_margin < 0.18:
        score += 0.8
    if has_outer_y_barrier:
        score -= 1.2
    if obs_inner_x is not None:
        score += 0.5
    if face_motion is not None and face_motion < 1.0 and c["std_x"] < 1.5 and c["std_y"] < 1.5:
        score -= 2.0

    id_sim = c.get("identity_sim")
    if id_sim is not None:
        if id_sim >= IDENTITY_MATCH_THRESHOLD:
            score += 5.0 + id_sim * 3.0
        elif id_sim < 0.30:
            score -= 3.5

    return {
        **c,
        "corner_dist": cdist,
        "obs_inner_x": obs_inner_x,
        "has_outer_x_barrier": has_outer_x_barrier,
        "has_outer_y_barrier": has_outer_y_barrier,
        "face_motion": face_motion,
        "host_score": float(score),
    }


def _attach_cluster_identity(
    stable_clusters: List[Dict[str, Any]],
    face_detections: List[Dict[str, Any]],
    bgr_by_fidx: Dict[int, np.ndarray],
    profile: Optional[Dict[str, Any]],
) -> None:
    """Compute SFace similarity for each cluster against the saved streamer profile first."""
    if profile is None:
        return
    for c in stable_clusters:
        # Collect candidate detections matching this cluster center cleanly without mutating clusters.
        matched_rows: List[Tuple[int, np.ndarray]] = []
        seen_fidx: set[int] = set()
        for d in face_detections:
            fidx = d["frame_idx"]
            if fidx in seen_fidx:
                continue
            row = d["raw_row"]
            if row is None or not np.any(row[4:14] != 0.0):
                continue
            bx, by, bw, bh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
            if abs((bx + bw / 2) - c["cx"]) < max(120.0, c["w"] * 2.5) and abs((by + bh / 2) - c["cy"]) < max(100.0, c["h"] * 2.5):
                matched_rows.append((fidx, row))
                seen_fidx.add(fidx)

        matched_rows.sort(key=lambda item: float(item[1][14]), reverse=True)
        sims: List[float] = []
        for fidx, row in matched_rows[:5]:
            bgr = bgr_by_fidx.get(fidx)
            if bgr is None:
                continue
            emb = compute_face_embedding(bgr, row)
            if emb is not None:
                sims.append(score_embedding_against_profile(emb, profile))
        if sims:
            best_sim = float(np.percentile(sims, 75))
            c["identity_sim"] = round(best_sim, 4)
            c["identity_match"] = best_sim >= IDENTITY_MATCH_THRESHOLD


def detect_streamer_layout(
    video_path: Path,
    width: int,
    height: int,
    max_samples: int = 24,
    streamer_name: Optional[str] = None,
    streamer_id: Optional[str] = None,
    force_identity_only: bool = False,
) -> Optional[Dict[str, Any]]:
    """Detect streamer layout and build the optimal 9:16 layout filter.

    Runs the streamer's saved face model FIRST when available so multi-face reaction
    videos always lock onto the host streamer's face. Returns dict with video_filter,
    mode, caption_y, layout_type (and identity_sim when matched) or None.
    """
    if width < 320 or height < 240:
        return None

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    duration = total_frames / fps if fps > 0 else 0.0

    if duration < 1.0:
        cap.release()
        return None

    detector = open_yunet_detector()
    if not detector:
        cap.release()
        return None

    # Look up saved in-memory streamer face model FIRST.
    face_profile = get_streamer_face_profile(streamer_name, streamer_id=streamer_id)

    sample_count = min(max_samples, max(8, int(duration * 2)))
    sample_times = np.linspace(0.4, max(0.4, duration - 0.4), sample_count)
    face_detections: List[Dict[str, Any]] = []
    spread_indices = set(np.linspace(0, max(0, sample_count - 1), min(8, sample_count), dtype=int).tolist())
    frames_spread: List[np.ndarray] = []
    bgr_spread_frames: List[np.ndarray] = []
    bgr_by_fidx: Dict[int, np.ndarray] = {}
    has_landmarks_fn = hasattr(detector, "detect_with_landmarks")
    frames_read = 0

    try:
        for idx, t in enumerate(sample_times):
            cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            fidx = frames_read
            frames_read += 1
            if idx in spread_indices:
                frames_spread.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
                bgr_spread_frames.append(frame)
            if has_landmarks_fn:
                raw_rows = detector.detect_with_landmarks(frame)
                for row in raw_rows:
                    if float(row[14]) >= 0.65:
                        box = (float(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[14]))
                        face_detections.append({"t": t, "frame_idx": fidx, "box": box, "raw_row": row})
                        if fidx not in bgr_by_fidx and (face_profile is not None or len(bgr_by_fidx) < 12):
                            bgr_by_fidx[fidx] = frame
            else:
                boxes = detector.detect(frame)
                for b in boxes:
                    if b[4] >= 0.65:
                        face_detections.append({"t": t, "frame_idx": fidx, "box": b, "raw_row": None})
    finally:
        cap.release()

    if not face_detections or frames_read == 0:
        return None

    stable_clusters = _cluster_face_detections(face_detections, width, height, frames_read)
    if not stable_clusters:
        return None

    _attach_cluster_identity(stable_clusters, face_detections, bgr_by_fidx, face_profile)

    if force_identity_only and face_profile is not None:
        id_clusters = [c for c in stable_clusters if c.get("identity_match")]
        if not id_clusters:
            return None
        stable_clusters = id_clusters

    stable_clusters.sort(
        key=lambda x: (
            1 if x.get("identity_match") else 0,
            x.get("identity_sim") or 0.0,
            x["count"],
            -x["std_x"],
        ),
        reverse=True,
    )
    primary = stable_clusters[0]

    # CASE 1: Side-by-Side Split Stream
    divider_x = _find_side_by_side_divider(frames_spread, primary, width)
    side_candidates = [
        c for c in stable_clusters
        if c["h_frac"] >= 0.22 and (c["cx_frac"] > 0.52 or c["cx_frac"] < 0.48)
    ]
    has_corner_identity_match = any(
        c.get("identity_match") and c["h_frac"] < 0.34 and (c["cx_frac"] < 0.36 or c["cx_frac"] > 0.64)
        for c in stable_clusters
    )
    if side_candidates and divider_x is not None:
        side_matched = [c for c in side_candidates if c.get("identity_match")]
        # Only use side-by-side when it actually contains the tracked streamer (or no corner match exists).
        if side_matched or not has_corner_identity_match:
            chosen_side = side_matched[0] if side_matched else side_candidates[0]
            face_on_right = chosen_side["cx"] > divider_x
            out = build_side_by_side_filter(width, height, divider_x, face_on_right)
            if chosen_side.get("identity_sim") is not None:
                out["identity_sim"] = chosen_side["identity_sim"]
            return out

    # CASE 2: Corner Facecam Overlay (40/60 Vertical Split)
    vgrad, hgrad = _compute_temporal_gradients(frames_spread)
    corner_candidates: List[Dict[str, Any]] = []
    for c in stable_clusters:
        max_h = 0.34 if c.get("identity_match") else 0.28
        if c["h_frac"] >= max_h or not (c["cx_frac"] < 0.36 or c["cx_frac"] > 0.64):
            continue
        motion = _measure_face_motion(frames_spread, c, width, height)
        scored = _score_corner_candidate(c, width, height, vgrad, hgrad, motion)
        if scored["corner_dist"] < 0.58:
            corner_candidates.append(scored)

    if corner_candidates:
        corner_candidates.sort(key=lambda x: (x["host_score"], x["count"], -x["corner_dist"]), reverse=True)
        winner = corner_candidates[0]
        logger.info(
            "Selected corner webcam at cx=%.3f cy=%.3f (presence=%.2f score=%.2f id_sim=%s obs_x=%s barriers=%s/%s) among %d candidate(s)",
            winner["cx_frac"],
            winner["cy_frac"],
            winner["presence"],
            winner["host_score"],
            winner.get("identity_sim"),
            winner["obs_inner_x"],
            winner["has_outer_x_barrier"],
            winner["has_outer_y_barrier"],
            len(corner_candidates),
        )
        # Auto-enroll into memory if no face model existed yet and host cam is strongly confident.
        if (
            face_profile is None
            and streamer_name
            and streamer_name != "streamer"
            and bgr_spread_frames
            and winner["host_score"] >= 3.2
            and winner["presence"] >= 0.60
        ):
            hint = (
                max(0.0, winner["cx"] - max(120.0, winner["w"] * 2.0)),
                max(0.0, winner["cy"] - max(100.0, winner["h"] * 2.0)),
                min(float(width), winner["cx"] + max(120.0, winner["w"] * 2.0)),
                min(float(height), winner["cy"] + max(100.0, winner["h"] * 2.0)),
            )
            enroll_streamer_from_frames(
                bgr_spread_frames,
                streamer_name=streamer_name,
                streamer_id=streamer_id,
                source_label="live_auto",
                hint_box=hint,
            )

        out = build_corner_40_60_filter(width, height, winner)
        if winner.get("identity_sim") is not None:
            out["identity_sim"] = winner["identity_sim"]
        return out

    # CASE 3: Single Camera / Fullscreen / Just Chatting
    if primary["h_frac"] >= 0.16 and 0.20 <= primary["cx_frac"] <= 0.80:
        out = build_fullscreen_9_16_filter(width, height, primary["cx"])
        if primary.get("identity_sim") is not None:
            out["identity_sim"] = primary["identity_sim"]
        return out

    logger.info("Single camera / full-screen broadcast detected (no split separation needed).")
    return None
