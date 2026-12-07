import json
import sys
import subprocess
from pathlib import Path
import yt_dlp
import whisper

# Ensure backend src is importable for SensoryAnalyzer check
BACKEND_ROOT = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/backend")
sys.path.insert(0, str(BACKEND_ROOT))
from src.utils.sensory_analyzer import SensoryAnalyzer

STUDY_DIR = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/asmongold_commentary_study")
VIDEOS_DIR = STUDY_DIR / "videos"
VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
COOKIE_FILE = str(BACKEND_ROOT / "browser_data" / "youtube_cookies.txt")

# Curated High-View vs Low-View Asmongold political/social/tweet/reaction clips
TARGETS = [
    # --- HIGH VIEW VERTICAL SHORTS (@LivestreamsMemes - Politics/Social/Tweets/React) ---
    ("HuYC3porNgM", "high_vertical", "How The Average American Feels (Social/Econ)"),
    ("VCmQUYUYDfg", "high_vertical", "Are We Doomed? (Social/React)"),
    ("soMFSfcud0I", "high_vertical", "History Class Forgot This Part"),
    ("GXcmBCGSxoE", "high_vertical", "SpaceX Did It Again (X/Tweet React)"),
    ("-wV_9MehzIo", "high_vertical", "Those Who Forget History..."),
    ("CnD902EkY4U", "high_vertical", "You Can't Make This Up (Political X/TPUSA)"),
    # --- HIGH VIEW COMMENTARY / POLITICS CLIPS ---
    ("QOmCvf6sUNo", "high_horizontal", "Huge political tiktoker just ruined his life.."),
    ("V20fHLSfREM", "high_politics_short", "Hasan Piker vs Asmongold Midterm Results"),
    # --- LOW VIEW VERTICAL SHORTS (Same @LivestreamsMemes channel!) ---
    ("N_YkJp0l2u0", "low_vertical", "She Lost The Plot"),
    ("aLzvKgeuF9k", "low_vertical", "The Uncomfortable Truth..."),
    ("7oIqV13DDZ4", "low_vertical", "Casual Racism"),
    ("W6nXRMy43SI", "low_vertical", "She Has No Shame"),
    # --- LOW VIEW CROSS-CHANNEL POLITICS / TWEET / DRAMA ---
    ("aJ3fBFoHgy8", "low_other", "Asmongold TROLLS Pokimane On Twitter"),
    ("uwq7BYpGDKE", "low_other", "Asmongold RAGE QUITS Over Election Fallout"),
    ("MqRhHPb5YJw", "low_other", "The Reason Asmongold gets involved in drama"),
]

print("Loading Whisper base model...")
w_model = whisper.load_model("base")

results = []

for vid, bucket, note in TARGETS:
    url = f"https://www.youtube.com/watch?v={vid}"
    out_mp4 = VIDEOS_DIR / f"{vid}.mp4"

    # Try without cookies first (public Shorts), fallback to cookies
    info = None
    for use_cookie in [False, True]:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "merge_output_format": "mp4",
            "outtmpl": str(VIDEOS_DIR / f"{vid}.%(ext)s"),
        }
        if use_cookie:
            opts["cookiefile"] = COOKIE_FILE
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=not out_mp4.exists())
            if info:
                break
        except Exception as e:
            print(f"[{vid}] download attempt (cookie={use_cookie}) failed: {e}")

    if not out_mp4.exists():
        # Check if webm/mkv downloaded
        matches = list(VIDEOS_DIR.glob(f"{vid}.*"))
        if matches:
            out_mp4 = matches[0]
        else:
            print(f"[{vid}] SKIPPED (no file)")
            continue

    # Extract clean wav for Whisper
    wav_path = VIDEOS_DIR / f"{vid}.wav"
    if not wav_path.exists():
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(out_mp4), "-vn", "-ac", "1", "-ar", "16000", str(wav_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
        )

    # Transcribe with word timestamps
    tr = w_model.transcribe(str(wav_path), language="en", fp16=False, word_timestamps=True)
    segments = tr.get("segments", [])
    full_text = (tr.get("text") or "").strip()

    # Compute WPM, pauses, 0-3s hook text, last-3s ending text
    words = []
    for seg in segments:
        for w in seg.get("words", []):
            words.append(w)

    dur = float(info.get("duration") or 0) if info else 0.0
    if dur <= 0 and segments:
        dur = float(segments[-1].get("end", 0))

    hook_0_3 = " ".join(w["word"].strip() for w in words if w.get("start", 99) <= 3.5)
    hook_0_5 = " ".join(w["word"].strip() for w in words if w.get("start", 99) <= 5.0)
    tail_5 = " ".join(w["word"].strip() for w in words if w.get("end", 0) >= max(0.0, dur - 5.0))
    first_word_t = words[0]["start"] if words else None
    last_word_t = words[-1]["end"] if words else None
    wpm = (len(words) / (dur / 60.0)) if dur > 0 else 0.0

    # Gaps > 1.2s (dead air / reaction watch pauses)
    pauses = []
    for idx in range(1, len(words)):
        gap = words[idx]["start"] - words[idx-1]["end"]
        if gap >= 1.2:
            pauses.append({"at": round(words[idx-1]["end"], 2), "gap_s": round(gap, 2)})

    # Run SupoClip SensoryAnalyzer on opening 10s
    try:
        sensory = SensoryAnalyzer.analyze_sensory_features(
            video_path=str(out_mp4), start_s=0.0, clip_duration=min(10.0, max(2.0, dur))
        )
    except Exception as e:
        sensory = {"error": str(e)}

    rec = {
        "id": vid,
        "bucket": bucket,
        "note": note,
        "title": info.get("title") if info else note,
        "channel": (info.get("channel") or info.get("uploader")) if info else None,
        "upload_date": info.get("upload_date") if info else None,
        "view_count": info.get("view_count") if info else None,
        "like_count": info.get("like_count") if info else None,
        "comment_count": info.get("comment_count") if info else None,
        "duration": dur,
        "width": info.get("width") if info else None,
        "height": info.get("height") if info else None,
        "description": (info.get("description") or "")[:300] if info else "",
        "first_word_s": round(first_word_t, 2) if first_word_t is not None else None,
        "last_word_s": round(last_word_t, 2) if last_word_t is not None else None,
        "word_count": len(words),
        "wpm": round(wpm, 1),
        "pauses_ge_1_2s": pauses,
        "hook_0_3_5s": hook_0_3,
        "hook_0_5s": hook_0_5,
        "tail_last_5s": tail_5,
        "full_transcript": full_text,
        "segments": [{"start": round(s["start"], 2), "end": round(s["end"], 2), "text": s["text"].strip()} for s in segments],
        "sensory_opening_10s": sensory,
    }
    results.append(rec)
    print(f"[{bucket:18s}] {vid} | views={str(rec['view_count']):>9s} | dur={dur:5.1f}s | wpm={wpm:5.1f} | first_w={rec['first_word_s']}s | sensory={sensory.get('composite_sensory_score')} (m={sensory.get('motion_score_first_1_5s')}, f={sensory.get('facial_change_max')}, a={sensory.get('acoustic_flux_score')}) | {rec['title']}")

out_json = STUDY_DIR / "analyzed_clips.json"
out_json.write_text(json.dumps(results, indent=2))
print(f"\nSaved {len(results)} full clip analyses to {out_json}")
