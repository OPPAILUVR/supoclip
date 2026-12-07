"""Unit & media verification tests for per-streamer SFace model registry and post-render verification."""

from pathlib import Path
import subprocess

import cv2
import numpy as np
import pytest

from src.media import streamer_face_model as sfm
from src.media.layouts import build_live_clip_layout


SAMPLE_ASMON = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/sample_asmon_raw.mp4")
SAMPLE_CASEOH = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/twitch_reference/twitch_clip.mp4")
ZAP_BAD_CLIP = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/backend/clips/live_004732aa_1795642044_5496a080.mp4")


@pytest.fixture
def isolated_face_store(tmp_path, monkeypatch):
    store_file = tmp_path / "streamer_face_profiles.json"
    monkeypatch.setattr(sfm, "PROFILES_FILE_PATH", store_file)
    with sfm._REGISTRY_LOCK:
        sfm._PROFILES_MEM.clear()
        sfm._ALIAS_TO_KEY.clear()
        sfm._LOADED_MTIME_NS = -1
    yield store_file
    with sfm._REGISTRY_LOCK:
        sfm._PROFILES_MEM.clear()
        sfm._ALIAS_TO_KEY.clear()
        sfm._LOADED_MTIME_NS = -1


def test_enroll_persist_and_reload_in_memory(isolated_face_store):
    if not SAMPLE_ASMON.exists():
        pytest.skip("sample_asmon_raw.mp4 not present")

    prof = sfm.enroll_streamer_from_video_file(
        SAMPLE_ASMON,
        streamer_name="asmong_test",
        streamer_id="test-asmon-id",
        channel_handle="zackrawrr_test",
        platform="twitch",
    )
    assert prof is not None
    assert isolated_face_store.exists()
    assert len(prof["embeddings"]) >= 1

    # Verify in-memory alias resolution works via id, handle, and name.
    assert sfm.get_streamer_face_profile(streamer_id="test-asmon-id") is not None
    assert sfm.get_streamer_face_profile(streamer_name="asmong_test") is not None
    assert sfm.get_streamer_face_profile(channel_handle="@zackrawrr_test") is not None

    # Simulate a second worker process clearing memory cache and reloading from JSON automatically.
    with sfm._REGISTRY_LOCK:
        sfm._PROFILES_MEM.clear()
        sfm._ALIAS_TO_KEY.clear()
        sfm._LOADED_MTIME_NS = -1
    reloaded = sfm.get_streamer_face_profile("asmong_test")
    assert reloaded is not None
    assert np.isclose(np.linalg.norm(reloaded["centroid"]), 1.0, atol=1e-3)

    assert sfm.delete_streamer_face_profile(streamer_id="test-asmon-id") is True
    assert sfm.get_streamer_face_profile("asmong_test") is None


def test_face_model_first_selection_and_post_render_verification(isolated_face_store, tmp_path):
    if not SAMPLE_ASMON.exists():
        pytest.skip("sample_asmon_raw.mp4 not present")

    prof = sfm.enroll_streamer_from_video_file(
        SAMPLE_ASMON,
        streamer_name="asmong",
        streamer_id="asmon-test-1",
        channel_handle="zackrawrr",
        platform="twitch",
    )
    assert prof is not None

    # Layout detection uses saved face model FIRST and locks Asmongold on top.
    layout = build_live_clip_layout("40_60", SAMPLE_ASMON, 1920, 1080, streamer_name="asmong", streamer_id="asmon-test-1")
    assert layout["layout_type"] == "twitch_vertical_40_60"
    assert layout.get("identity_sim", 0.0) >= sfm.IDENTITY_MATCH_THRESHOLD

    # Render a short 3s vertical test clip and verify it passes post-render face verification.
    rendered = tmp_path / "rendered_good.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-t", "3", "-i", str(SAMPLE_ASMON),
            "-filter_complex", layout["video_filter"], "-map", "[vout]",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(rendered),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ok_check = sfm.verify_rendered_clip_face_layout(
        rendered, SAMPLE_ASMON, streamer_name="asmong", streamer_id="asmon-test-1", layout_type=layout["layout_type"]
    )
    assert ok_check["verified"] is True
    assert ok_check["needs_repair"] is False
    assert (ok_check.get("top_identity_sim") or 0.0) >= sfm.IDENTITY_VERIFY_THRESHOLD


def test_post_render_verification_flags_wrong_streamer_on_top(isolated_face_store):
    if not SAMPLE_ASMON.exists() or not ZAP_BAD_CLIP.exists():
        pytest.skip("Sample assets not present")

    sfm.enroll_streamer_from_video_file(
        SAMPLE_ASMON,
        streamer_name="asmong",
        streamer_id="asmon-test-badcheck",
        channel_handle="zackrawrr",
        platform="twitch",
    )
    # In ZAP_BAD_CLIP, xQc was put on top instead of Asmongold -> post-render verification must NOT mark it identity-verified.
    res = sfm.verify_rendered_clip_face_layout(
        ZAP_BAD_CLIP,
        SAMPLE_ASMON,
        streamer_name="asmong",
        streamer_id="asmon-test-badcheck",
        layout_type="twitch_vertical_40_60",
    )
    assert res["verified"] is False
    assert res["needs_repair"] is True
    assert res["repair_filter"] is not None
    assert (res.get("best_source_sim") or 0.0) >= sfm.IDENTITY_MATCH_THRESHOLD


def test_caseoh_model_rejects_asmongold(isolated_face_store):
    if not SAMPLE_CASEOH.exists() or not SAMPLE_ASMON.exists():
        pytest.skip("Sample assets not present")
    prof = sfm.enroll_streamer_from_video_file(
        SAMPLE_CASEOH,
        streamer_name="caseoh",
        streamer_id="caseoh-test-1",
        channel_handle="caseoh_",
        platform="twitch",
    )
    assert prof is not None
    # Verify Asmongold's clip is NOT misidentified as CaseOh.
    cap = cv2.VideoCapture(str(SAMPLE_ASMON))
    ok, frame = cap.read()
    cap.release()
    assert ok
    faces = sfm.extract_faces_and_embeddings(frame)
    asmon_sims = [sfm.score_embedding_against_profile(emb, prof) for _, emb in faces if emb is not None]
    assert asmon_sims and max(asmon_sims) < sfm.IDENTITY_MATCH_THRESHOLD
