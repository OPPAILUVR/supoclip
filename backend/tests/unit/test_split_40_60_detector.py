"""Unit tests for 40/60 Split multi-face reaction stream disambiguation."""

from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from src.media.layouts.split_40_60 import detector as split_detector
from src.media.layouts.split_40_60.filter_builder import build_corner_40_60_filter


def _draw_synthetic_browser_reaction(
    n_frames: int = 12,
    w: int = 640,
    h: int = 360,
    *,
    host_leaning_closer: bool = False,
    include_xqc_top_left: bool = True,
    include_hasan_bottom_right: bool = True,
):
    """Create synthetic frames: bottom-left OBS host webcam over Chrome + taskbar + inner cams."""
    frames = []
    detections_per_frame = []
    # Host face in bottom-left OBS box [0..176, 230..360] (cx=0.16, cy=0.74)
    host_h = 84.0 if host_leaning_closer else 64.0  # 0.233*h vs 0.178*h
    host_w = host_h * 0.72
    host_cx, host_cy = int(w * 0.16), int(h * 0.74)

    for i in range(n_frames):
        frame = np.full((h, w, 3), 24, dtype=np.uint8)
        # Alternating webpage backgrounds to simulate scrolling/scene cuts (dark -> bright white -> dark)
        if i % 3 == 1:
            frame[:, :] = (235, 235, 235)
        # Chrome top bars spanning full width (y=12, y=28)
        cv2.line(frame, (0, 12), (w - 1, 12), (200, 200, 200), 1)
        cv2.line(frame, (0, 28), (w - 1, 28), (180, 180, 180), 1)
        # Windows taskbar spanning bottom (y=344)
        cv2.line(frame, (0, 344), (w - 1, 344), (210, 210, 210), 1)
        # Chatterino chat border on right (x=548)
        cv2.line(frame, (548, 30), (548, 344), (160, 160, 160), 1)

        faces = []
        # Inner cam 1: xQc top-left inside Chrome (closer to (0, 0) than host is to (0, h)!)
        if include_xqc_top_left and i < int(n_frames * 0.5):
            # Subtle brightness shift inside fake video
            cv2.rectangle(frame, (10, 32), (140, 120), (60, 55, 70), -1)
            fx, fy, fw, fh = 68.0, 52.0, 30.0, 40.0  # cx=83 (0.13), cy=72 (0.20) -> cdist=0.30!
            faces.append((fx, fy, fw, fh, 0.92))

        # Inner cam 2: Hasan bottom-right inside player (left of Chatterino, above taskbar)
        if include_hasan_bottom_right and i >= 2:
            cv2.rectangle(frame, (380, 235), (540, 340), (45, 45, 85), -1)
            faces.append((430.0, 260.0, 34.0, 44.0, 0.90))

        # Draw Host OBS webcam overlay ON TOP of browser & taskbar at bottom-left [0..176, 228..360]
        cv2.rectangle(frame, (0, 228), (176, h - 1), (38, 32, 28), -1)
        # Host slightly moves inside webcam so face is live
        dx = (i % 4) - 1.5
        cv2.circle(frame, (int(host_cx + dx), host_cy), int(host_w * 0.45), (160, 130, 115), -1)
        cv2.line(frame, (176, 228), (176, h - 1), (95, 95, 95), 1)
        faces.append((host_cx + dx - host_w / 2, host_cy - host_h / 2, host_w, host_h, 0.94))

        frames.append(frame)
        detections_per_frame.append(faces)
    return frames, detections_per_frame


class _FakeCapture:
    def __init__(self, frames):
        self.frames = frames
        self.pos = 0

    def isOpened(self):
        return True

    def get(self, prop):
        if prop == cv2.CAP_PROP_FRAME_COUNT:
            return len(self.frames) * 15
        if prop == cv2.CAP_PROP_FPS:
            return 30.0
        return 0.0

    def set(self, prop, val_ms):
        idx = int(round((val_ms / 1000.0) * 2))
        self.pos = max(0, min(len(self.frames) - 1, idx))

    def read(self):
        if 0 <= self.pos < len(self.frames):
            return True, self.frames[self.pos]
        return False, None

    def release(self):
        pass


class _FakeDetector:
    def __init__(self, frames, detections_per_frame):
        self._map = {id(fr.data) if False else i: dets for i, (fr, dets) in enumerate(zip(frames, detections_per_frame))}
        self._frames = frames

    def detect(self, frame):
        for i, fr in enumerate(self._frames):
            if np.array_equal(fr, frame):
                return self._map[i]
        return []


@pytest.mark.parametrize("host_leaning_closer", [False, True])
def test_host_bottom_left_webcam_beats_browser_reaction_cams(tmp_path, host_leaning_closer):
    frames, dets = _draw_synthetic_browser_reaction(host_leaning_closer=host_leaning_closer)
    fake_cap = _FakeCapture(frames)
    fake_det = _FakeDetector(frames, dets)

    with patch.object(split_detector.cv2, "VideoCapture", return_value=fake_cap), \
         patch.object(split_detector, "open_yunet_detector", return_value=fake_det):
        res = split_detector.detect_streamer_layout(tmp_path / "reaction.mp4", 640, 360, max_samples=12)

    assert res is not None
    assert res["layout_type"] == "twitch_vertical_40_60"
    # Must crop bottom-left host (x=0, y >= 150), NOT top-left xQc (y=0) or right Hasan!
    crop_part = res["video_filter"].split("[camsrc]crop=")[1].split(",")[0]
    cw, ch, cx, cy = [int(v) for v in crop_part.split(":")]
    assert cx == 0
    assert cy >= 150


def test_filter_builder_clears_measured_obs_box():
    webcam = {"cx": 307.0, "cy": 797.0, "w": 135.0, "h": 190.0, "obs_inner_x": 536}
    res = build_corner_40_60_filter(1920, 1080, webcam)
    game_crop = res["video_filter"].split("[gamesrc]crop=")[1].split(",")[0]
    gw, gh, gx, gy = [int(v) for v in game_crop.split(":")]
    assert gx >= 536


def test_sample_asmon_raw_selects_bottom_left_webcam():
    vpath = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/sample_asmon_raw.mp4")
    if not vpath.exists():
        pytest.skip("sample_asmon_raw.mp4 not present")
    res = split_detector.detect_streamer_layout(vpath, 1920, 1080)
    assert res is not None
    assert res["layout_type"] == "twitch_vertical_40_60"
    crop_part = res["video_filter"].split("[camsrc]crop=")[1].split(",")[0]
    cw, ch, cx, cy = [int(v) for v in crop_part.split(":")]
    assert cx == 0
    assert cy >= 580


def test_twitch_clip_caseoh_selects_top_left_webcam():
    vpath = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/twitch_reference/twitch_clip.mp4")
    if not vpath.exists():
        pytest.skip("twitch_clip.mp4 not present")
    res = split_detector.detect_streamer_layout(vpath, 1920, 1080)
    assert res is not None
    assert res["layout_type"] == "twitch_vertical_40_60"
    crop_part = res["video_filter"].split("[camsrc]crop=")[1].split(",")[0]
    cw, ch, cx, cy = [int(v) for v in crop_part.split(":")]
    assert cx == 0
    assert cy <= 260


def test_recreated_asmon_counters_hasan_uses_40_60_not_side_by_side():
    raw = Path("/Users/luv/.gemini/antigravity/brain/f8c2c488-830f-4375-9e1e-3e37c7a0d8a2/scratch/asmon_bug/raw_24ea0acc.mp4")
    if not raw.exists():
        pytest.skip("raw_24ea0acc.mp4 not present")
    res = split_detector.detect_streamer_layout(raw, 1920, 1080, streamer_name="asmong", streamer_id="004732aa-748c-47fc-a78b-8c8b0e78368e")
    assert res is not None
    assert res["layout_type"] == "twitch_vertical_40_60"
    assert (res.get("identity_sim") or 0.0) >= 0.36
    crop_part = res["video_filter"].split("[camsrc]crop=")[1].split(",")[0]
    cw, ch, cx, cy = [int(v) for v in crop_part.split(":")]
    assert cx == 0
    assert cy >= 580
