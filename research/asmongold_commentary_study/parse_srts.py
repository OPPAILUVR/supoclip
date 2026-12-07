import re, json, subprocess
from pathlib import Path

STUDY_DIR = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/asmongold_commentary_study")
subs_dir = STUDY_DIR / "subs"
frames_dir = STUDY_DIR / "frames"
frames_dir.mkdir(parents=True, exist_ok=True)

raw = {x["id"]: x for x in json.loads((STUDY_DIR / "dataset_raw.json").read_text())}
enr = {x["id"]: x for x in json.loads((STUDY_DIR / "dataset_enriched.json").read_text())}

def parse_srt(p):
    txt = p.read_text(errors="ignore")
    blocks = re.split(r"\n\s*\n", txt.strip())
    lines = []
    segs = []
    for b in blocks:
        parts = [l.strip() for l in b.splitlines() if l.strip()]
        if len(parts) >= 3 and "-->" in parts[1]:
            t = parts[1]
            body = " ".join(parts[2:])
            body = re.sub(r"<[^>]+>", "", body).strip()
            # YouTube auto-subs repeat rolling lines; deduplicate overlapping fragments
            if body and (not lines or body != lines[-1]):
                lines.append(body)
                segs.append((t, body))
    # Clean exact duplicate word overlaps across rolling captions
    clean_words = []
    for _, line in segs:
        ws = line.split()
        if not clean_words:
            clean_words.extend(ws)
        else:
            # Find overlap up to 6 words
            ov = 0
            for k in range(min(6, len(clean_words), len(ws)), 0, -1):
                if clean_words[-k:] == ws[:k]:
                    ov = k
                    break
            clean_words.extend(ws[ov:])
    return " ".join(clean_words), segs

out = []
for srt in sorted(subs_dir.glob("*.srt")):
    vid = srt.name.split(".")[0]
    meta = enr.get(vid) or raw.get(vid) or {}
    full, segs = parse_srt(srt)
    words = full.split()
    dur = meta.get("duration") or 0
    wpm = round(len(words) / (dur / 60.0), 1) if dur else None
    vc = meta.get("view_count")
    title = meta.get("title")
    out.append({
        "id": vid,
        "title": title,
        "channel": meta.get("channel"),
        "views": vc,
        "dur": dur,
        "wpm": wpm,
        "word_count": len(words),
        "first_lines": segs[:5],
        "last_lines": segs[-5:],
        "full_text": full,
    })
    print(f"=== {vid} | views={vc} | dur={dur}s | wpm={wpm} | {title} ===")
    print("FULL:", full[:450], ("..." if len(full) > 450 else ""))
    print("TAIL:", full[-200:] if len(full) > 200 else full)
    print()

(STUDY_DIR / "srt_transcripts.json").write_text(json.dumps(out, indent=2))

# Extract 1s, 30%, 60%, 90% frames from downloaded videos
for vdir in [STUDY_DIR / "videos", Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/livestreams_memes_study/videos")]:
    for mp4 in sorted(vdir.glob("*.mp4")):
        vid = mp4.stem
        # Get duration via ffprobe
        pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(mp4)], capture_output=True, text=True)
        try:
            d = float(pr.stdout.strip())
        except Exception:
            d = 30.0
        for label, t in [("t01", 1.0), ("t35", max(2.0, d*0.35)), ("t70", max(3.0, d*0.70)), ("end", max(1.0, d-1.5))]:
            out_img = frames_dir / f"{vid}_{label}.jpg"
            if not out_img.exists():
                subprocess.run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(mp4), "-frames:v", "1", "-q:v", "3", str(out_img)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

# Convert webp thumbnails to jpg for inspection
for wp in subs_dir.glob("*.webp"):
    out_jpg = frames_dir / f"{wp.stem}_thumb.jpg"
    if not out_jpg.exists():
        subprocess.run(["ffmpeg", "-y", "-i", str(wp), str(out_jpg)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

print("Frames extracted:", len(list(frames_dir.glob("*.jpg"))))
