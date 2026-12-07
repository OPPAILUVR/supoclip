# SupoClip & AI Live Clipper — Standing Project Rules

All agents working inside `/Users/luv/.gemini/antigravity/scratch/supoclip` (and syncing to `ai-live-clipper`) MUST follow these non-negotiable project rules:

## 1. Live Database Integrity & Test Safety
- **NEVER run `pytest` integration tests against the live `supoclip` PostgreSQL database.** `backend/tests/conftest.py` blocks mutating the live `supoclip` DB unless `TEST_DATABASE_URL` points to an isolated test DB.
- **Keep `generated_clips` and `live_stream_events` synchronized:**
  - Whenever clip scores are re-ranked or repaired, update **BOTH** `generated_clips` (`virality_score`, `hook_score`, `relevance_score`, `workflow_meta`) **AND** `live_stream_events` (`virality_score`) — never overwrite re-ranked scores with stale initial generation scores.
  - Preserve `live_stream_events.clip_id` links (`get_streamer_clips` in `src/services/live_clipper/streamer_repository.py` queries `JOIN generated_clips c ON c.id = e.clip_id`). Leaving `clip_id = NULL` hides clips in `/live` even when the count appears non-zero.
  - Cross-check `@ASMONDADDY/shorts` and upload logs before restoring or modifying `workflow_meta.uploaded` so published Shorts are never re-uploaded.

## 2. Protected Features (Do Not Alter Unless Explicitly Requested)
- **YouTube Description & Metadata:** Do not alter `src/utils/video_metadata.py` formatting, Section 107 attribution, no-hashtags-in-description rule, or streamer tags.
- **40/60 Vertical Layout:** Do not alter `src/media/layouts/split_40_60/` or `verify_rendered_clip_face_layout`.
- **Thumbnail Maker:** Do not alter `src/services/thumbnail/` (`generate_viral_thumbnail`).

## 3. Live Stream Clipping Pipeline Architecture
- **Continuous Capture:** FFmpeg rolling chunk recording must keep running uninterrupted in the background during evaluation and rendering.
- **Chunk Batching & Carry-Over:** Evaluate batches of 8 completed 1-minute chunks; carry unfinished end-of-window reactions/chunks into the next batch; enforce **1 topic = 1 clip** (never split a single reaction into multiple clips to hit a quota).
- **Audio & Signal Libraries:** Use **Silero VAD + Librosa** fused (`jump_cut_editor.py` keeps speech + high-energy reaction bursts; `multimodal_signals.py` runs `librosa_yin+silero_vad`). Do **not** wire slow/conflicting libraries (`easyocr`, `scenedetect`, `mediapipe`, `faster-whisper`/`av`, multiple `opencv-*` wheels, `demucs`) into the live loop.
- **Profanity & Slur Filter (`profanity_filter.py`):** Hybrid filter combining local `better-profanity` (mild/gaming/commentary whitelist) + Whisper-masked regex (`f***`) + Gemini context-aware `censor_words` inside the existing moment prompt. Bleeps audio (`1000 Hz`) during `_render_vertical_clip_ffmpeg` and masks burned ASS captions, banners, and quotes — never censoring innocent age/family words unless flagged in a dangerous context.
- **No Unrequested QA Worker:** Do not add or activate a separate Worker 4 (`clip_qa_worker`) unless the user explicitly asks for it.

## 4. GitHub Repositories
- **`OPPAILUVR/supoclip`**: Monorepo at `/Users/luv/.gemini/antigravity/scratch/supoclip`.
- **`OPPAILUVR/ai-live-clipper`**: Standalone backend at `/Users/luv/.gemini/antigravity/scratch/live-clipper` — sync `backend/src/`, `backend/assets/`, `backend/pyproject.toml` directly to root **without** a `supoclip/` wrapper folder and excluding `.env`, `clips/`, `uploads/`, `browser_data/`, and `__pycache__`.
