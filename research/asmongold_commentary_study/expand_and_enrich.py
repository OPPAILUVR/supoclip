import json
import yt_dlp
from pathlib import Path

COOKIE_FILE = "/Users/luv/.gemini/antigravity/scratch/supoclip/backend/browser_data/youtube_cookies.txt"
RAW_PATH = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/asmongold_commentary_study/dataset_raw.json")
ENRICHED_PATH = Path("/Users/luv/.gemini/antigravity/scratch/supoclip/research/asmongold_commentary_study/dataset_enriched.json")

existing = {x["id"]: x for x in json.loads(RAW_PATH.read_text())}

# 1. Query public channels and hashtag shorts without cookies blocking authcheck
ydl_flat = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "ignoreerrors": True,
    "extractor_args": {"youtubetab": {"skip": ["authcheck"]}},
    "playlistend": 50,
}

extra_sources = [
    ("https://www.youtube.com/@AsmongoldTV/shorts", "AsmongoldTV_shorts"),
    ("https://www.youtube.com/@LivestreamsMemes/shorts", "LivestreamsMemes_shorts_50"),
    ("ytsearch30:Asmongold reacts #shorts", "search_reacts_hash"),
    ("ytsearch30:Asmongold politics #shorts", "search_politics_hash"),
    ("ytsearch30:Asmongold twitter #shorts", "search_twitter_hash"),
    ("ytsearch30:Asmongold commentary #shorts", "search_commentary_hash"),
]

with yt_dlp.YoutubeDL(ydl_flat) as ydl:
    for src, tag in extra_sources:
        info = ydl.extract_info(src, download=False)
        if not info or "entries" not in info:
            print(f"[{tag}] 0 entries")
            continue
        added = 0
        for e in info["entries"]:
            if not e or not e.get("id"):
                continue
            vid = e["id"]
            dur = e.get("duration")
            if dur is not None and dur > 185:
                continue
            if vid not in existing:
                existing[vid] = {
                    "id": vid,
                    "title": e.get("title"),
                    "url": e.get("url") or f"https://www.youtube.com/shorts/{vid}",
                    "channel": e.get("channel") or e.get("uploader"),
                    "view_count": e.get("view_count"),
                    "duration": dur,
                    "source_query": tag,
                }
                added += 1
        print(f"[{tag}] added {added}, total={len(existing)}")

items = list(existing.values())
# Filter out items whose title looks unrelated if any, keep known Asmon titles or LivestreamsMemes/AsmongoldTV
print("Total candidates:", len(items))

# Sort by view_count to inspect spread, fetch full metadata for top 20 + bottom 20 (with valid view counts)
with_views = [x for x in items if x.get("view_count") is not None]
without_views = [x for x in items if x.get("view_count") is None]
with_views.sort(key=lambda x: x["view_count"], reverse=True)

print(f"With view_count: {len(with_views)}, Without: {len(without_views)}")
for x in with_views[:10]:
    print("  TOP:", x["view_count"], x["duration"], x.get("channel"), "|", x["title"])
for x in with_views[-15:]:
    print("  LOW:", x["view_count"], x["duration"], x.get("channel"), "|", x["title"])

# Also enrich the 'without_views' up to 25 + top 15 + bottom 15 to get exact duration, upload_date, description, like_count, aspect_ratio
to_enrich = with_views[:15] + with_views[-15:] + without_views[:20]
seen_e = set()
dedup_enrich = []
for x in to_enrich:
    if x["id"] not in seen_e:
        seen_e.add(x["id"])
        dedup_enrich.append(x)

ydl_full = {
    "quiet": True,
    "no_warnings": True,
    "ignoreerrors": True,
    "cookiefile": COOKIE_FILE,
}

enriched = []
with yt_dlp.YoutubeDL(ydl_full) as ydl:
    for item in dedup_enrich:
        url = f"https://www.youtube.com/watch?v={item['id']}"
        info = ydl.extract_info(url, download=False)
        if not info:
            continue
        dur = info.get("duration") or 0
        if dur > 185 or dur < 5:
            continue
        w = info.get("width")
        h = info.get("height")
        enriched.append({
            "id": item["id"],
            "title": info.get("title"),
            "channel": info.get("channel") or info.get("uploader"),
            "view_count": info.get("view_count") or 0,
            "like_count": info.get("like_count") or 0,
            "comment_count": info.get("comment_count") or 0,
            "duration": dur,
            "upload_date": info.get("upload_date"),
            "description": (info.get("description") or "")[:400],
            "width": w,
            "height": h,
            "is_vertical": (h > w) if (w and h) else None,
            "fps": info.get("fps"),
            "source_query": item.get("source_query"),
            "url": f"https://www.youtube.com/shorts/{item['id']}" if (w and h and h > w) else url,
        })

enriched.sort(key=lambda x: x["view_count"], reverse=True)
ENRICHED_PATH.write_text(json.dumps(enriched, indent=2))
print(f"Saved {len(enriched)} enriched short/clip records to {ENRICHED_PATH}")
