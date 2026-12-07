import json
import yt_dlp
from pathlib import Path

COOKIE_FILE = "/Users/luv/.gemini/antigravity/scratch/supoclip/backend/browser_data/youtube_cookies.txt"
OUT_PATH = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/asmongold_commentary_study/dataset_raw.json")

ydl_opts = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "cookiefile": COOKIE_FILE,
    "ignoreerrors": True,
}

queries = [
    ("ytsearch25:Asmongold reacts politics shorts", "search_politics"),
    ("ytsearch25:Asmongold reacts tweet X shorts", "search_tweet"),
    ("ytsearch25:Asmongold social commentary reacts shorts", "search_social"),
    ("ytsearch25:Asmongold reacts to video shorts", "search_react"),
    ("ytsearch25:zackrawrr politics drama shorts", "search_zackrawrr"),
    ("https://www.youtube.com/@AsmongoldTV/shorts", "AsmongoldTV_shorts"),
    ("https://www.youtube.com/@LivestreamsMemes/shorts", "LivestreamsMemes_shorts"),
]

seen_ids = {}

with yt_dlp.YoutubeDL(ydl_opts) as ydl:
    for q, tag in queries:
        try:
            if q.startswith("http"):
                ydl_chan = yt_dlp.YoutubeDL({**ydl_opts, "playlistend": 30})
                info = ydl_chan.extract_info(q, download=False)
            else:
                info = ydl.extract_info(q, download=False)
            if not info or "entries" not in info:
                print(f"[{tag}] no entries")
                continue
            count = 0
            for e in info["entries"]:
                if not e or not e.get("id"):
                    continue
                vid = e["id"]
                dur = e.get("duration")
                # Keep shorts / under 185s or unknown duration (we'll inspect details)
                if dur is not None and dur > 185:
                    continue
                if vid not in seen_ids:
                    seen_ids[vid] = {
                        "id": vid,
                        "title": e.get("title"),
                        "url": e.get("url") or f"https://www.youtube.com/shorts/{vid}",
                        "channel": e.get("channel") or e.get("uploader"),
                        "channel_id": e.get("channel_id") or e.get("uploader_id"),
                        "view_count": e.get("view_count"),
                        "duration": dur,
                        "source_query": tag,
                    }
                    count += 1
            print(f"[{tag}] added {count}, total unique={len(seen_ids)}")
        except Exception as ex:
            print(f"[{tag}] error: {ex}")

# Fetch full metadata for a curated subset (top views + bottom views + diverse channels)
items = list(seen_ids.values())
print(f"Total unique candidates before full info: {len(items)}")

# Save flat list first
OUT_PATH.write_text(json.dumps(items, indent=2))
print("Saved flat dataset to", OUT_PATH)
