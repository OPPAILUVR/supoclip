import json, statistics

lm = json.loads(open("research/livestreams_memes_study/metadata_top20.json").read())
enr = json.loads(open("research/asmongold_commentary_study/dataset_enriched.json").read())

lm_high = [x for x in lm if x["view_count"] >= 200000]
lm_low = [x for x in lm if x["view_count"] < 50000]
print("=== @LivestreamsMemes Top-20 Asmongold Study ===")
print("Total=", len(lm))
print(f"High(>=200k) n={len(lm_high)}, avg_views={statistics.mean(x['view_count'] for x in lm_high):,.0f}, avg_dur={statistics.mean(x['duration'] for x in lm_high):.1f}s, dur_range={min(x['duration'] for x in lm_high)}-{max(x['duration'] for x in lm_high)}s")
print(f"Low(<50k)   n={len(lm_low)}, avg_views={statistics.mean(x['view_count'] for x in lm_low):,.0f}, avg_dur={statistics.mean(x['duration'] for x in lm_low):.1f}s, dur_range={min(x['duration'] for x in lm_low)}-{max(x['duration'] for x in lm_low)}s")

e_high = [x for x in enr if x["view_count"] >= 200000]
e_low = [x for x in enr if x["view_count"] < 15000]
print("\n=== Enriched High (>=200k) vs Low (<15k) Commentary Dataset ===")
print(f"High n={len(e_high)}, avg_views={statistics.mean(x['view_count'] for x in e_high):,.0f}, avg_dur={statistics.mean(x['duration'] for x in e_high):.1f}s, dur_range={min(x['duration'] for x in e_high)}-{max(x['duration'] for x in e_high)}s")
print(f"Low  n={len(e_low)}, avg_views={statistics.mean(x['view_count'] for x in e_low):,.0f}, avg_dur={statistics.mean(x['duration'] for x in e_low):.1f}s, dur_range={min(x['duration'] for x in e_low)}-{max(x['duration'] for x in e_low)}s")

# Measure raw Asmon stream layout geometry from research/sample_asmon_frame.jpg
import cv2
img = cv2.imread("research/sample_asmon_frame.jpg")
h, w = img.shape[:2]
print(f"\nRaw Asmongold Frame Size: {w}x{h}")
# Check where facecam ends horizontally & starts vertically (OBS crisp dark/border edge)
# Look at bottom rows y=900..1070 along x=400..650
gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
# Detect sharp vertical edge of facecam box on bottom half (y=750..1050)
col_energy = abs(gray[750:1050, 1:].astype(float) - gray[750:1050, :-1].astype(float)).mean(axis=0)
cam_right = int(400 + col_energy[400:650].argmax())
row_energy = abs(gray[1:, 50:450].astype(float) - gray[:-1, 50:450].astype(float)).mean(axis=1)
cam_top = int(600 + row_energy[600:800].argmax())
print(f"Detected Bottom-Left Facecam Box approx: x=0..{cam_right} ({cam_right/w*100:.1f}% width), y={cam_top}..{h} ({(h-cam_top)/h*100:.1f}% height)")
