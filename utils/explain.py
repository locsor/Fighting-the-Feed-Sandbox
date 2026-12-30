"""
Why did the personal feed show what it showed? Reads one session folder and
prints, in order:
  1. the videos watched most of the way, their hashtags, and their nearest
     videos in the pool (what "more like this" can find at all)
  2. each batch: the taste vectors behind it, and every video picked

  python utils/explain_session.py data/P7_seed7
"""

import csv
import json
import sys
from pathlib import Path

import numpy as np


def rows(path: Path) -> list[dict]:
  if not path.exists():
    return []
  with path.open(newline="", encoding="utf-8") as f:
    return list(csv.DictReader(f))


def main():
  if len(sys.argv) != 2:
    sys.exit(__doc__)
  folder = Path(sys.argv[1])
  info = json.loads((folder / "session.json").read_text(encoding="utf-8"))
  mode = info.get("feed_mode", "random")
  print(f"{folder.name}: feed mode {mode}")
  if not (folder / "recommendations.csv").exists():
    print("  No recommendations.csv: the recommender was never asked for videos, so this\n"
          "  session got the random feed." + (" (feed mode is personal: check that app.js\n"
          "  sends &folder= to /recommend.)" if mode == "personal" else "") + "\n")
  tags = json.loads(Path("pool/hashtags.json").read_text(encoding="utf-8"))
  data = np.load("pool/embeddings.npz")
  ids = [str(i) for i in data["ids"]]
  vectors = data["vectors"]
  row_of = {t: i for i, t in enumerate(ids)}
  show = lambda tid: " ".join("#" + t for t in tags.get(tid, [])) or "(no hashtags)"

  # 1. What was watched, and what's similar to it in the pool.
  views = rows(folder / "views.csv")
  print("VIDEOS WATCHED AT LEAST HALF WAY (watch ratio, feed place, hashtags)")
  for v in views:
    ratio = float(v["watch_ratio"] or 0)
    if ratio < 0.5:
      continue
    print(f"\n  {ratio:4.2f}  #{v['feed_order']:<3} {show(v['tiktok_id'])}")
    if v["tiktok_id"] in row_of:
      sims = vectors @ vectors[row_of[v["tiktok_id"]]]
      sims[row_of[v["tiktok_id"]]] = -1
      print("        nearest in the pool:")
      for i in np.argsort(-sims)[:5]:
        print(f"          {sims[i]:.2f}  {show(ids[i])}")
  skipped = sum(float(v["watch_ratio"] or 0) < 0.15 for v in views)
  print(f"\n  ({skipped} of {len(views)} views were skips, under 15%)")

  # 2. Batch by batch: the tastes, then the picks.
  tastes = rows(folder / "tastes.csv")
  picks = rows(folder / "recommendations.csv")
  for batch in sorted({int(p["batch"]) for p in picks}):
    print(f"\nBATCH {batch}")
    for t in (t for t in tastes if int(t["batch"]) == batch):
      active = "used   " if float(t["strength"]) >= 0.15 else "ignored"
      print(f"  taste {t['taste']}  {active} strength {float(t['strength']):.2f}, "
            f"{t['videos']:>3} videos   {t['top_hashtags']}")
    for p in (p for p in picks if int(p["batch"]) == batch):
      why = (f"taste {p['taste']}, similarity {float(p['similarity']):.2f}"
             if p["source"] == "personal" else "random")
      print(f"    #{p['feed_order']:<3} {p['source']:<8} {why:<28} {show(p['tiktok_id'])}")


if __name__ == "__main__":
  main()
