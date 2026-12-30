"""
Make the fixed video pool the study feed is drawn from: pool/videos.csv.

Run from the project folder, on a machine that has metadata.pkl:

  python utils/prep_pool.py                 # 5000 videos
  python utils/prep_pool.py --n 300         # a smaller pool
  python utils/prep_pool.py --recheck       # check every pool video again; swap out dead ones
  python utils/prep_pool.py --drop data/dead_videos.csv   # swap out videos the feed reported

The file has one column, tiktok_id (the number at the end of a TikTok video URL).

How it picks:
  1. Videos sql/video_liveness.sqlite already knows are alive (about 2900).
  2. If that's not enough, random videos from metadata.pkl are checked with
     TikTok's oEmbed, one at a time with a pause, until there are enough.
     (~0.5 s each: topping 2900 up to 5000 takes about 25 minutes.)
  3. If there are more than --n alive, a fixed sample of them (always the same
     for the same cache, see --pick-seed).
The result is sorted by tiktok_id. main.py shuffles that list with the
experiment's seed, so the same file + the same seed = the same feed.

Changing the pool changes every feed. Do it between studies, not between
participants; the old file is kept as pool/videos_<time>.csv, and main.py saves
a fingerprint of the pool in each session.json so you can tell which was used.
"""

import argparse
import csv
import json
import pickle
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

POOL_FILE = Path("pool/videos.csv")
OEMBED = "https://www.tiktok.com/oembed?url="


def normalize(url: str) -> str:
  for old in ("https://tiktok.com/", "http://tiktok.com/"):
    if url.startswith(old):
      return "https://www.tiktok.com/" + url[len(old):]
  return url


ID_IN_URL = re.compile(r"/video/(\d+)")


def tiktok_id(url: str) -> str:
  m = ID_IN_URL.search(url or "")
  return m.group(1) if m else ""


def rows_for_ids(urls, wanted: set[str]) -> dict[str, int]:
  """metadata row number for each wanted TikTok ID (one pass over the URLs)."""
  found = {}
  if not wanted:
    return found
  for i, u in enumerate(urls):
    tid = tiktok_id(u)
    if tid in wanted:
      found[tid] = i
      if len(found) == len(wanted):
        break
  return found


def read_pool_ids(path: Path) -> list[str]:
  """IDs in a pool file, new (tiktok_id) or old (video_id,url) format."""
  with path.open(newline="", encoding="utf-8") as f:
    rows = list(csv.DictReader(f))
  if rows and "tiktok_id" in rows[0]:
    return [r["tiktok_id"] for r in rows]
  return [tiktok_id(r.get("url", "")) for r in rows]


def check(url: str) -> int | None:
  """1 alive, 0 dead, None = couldn't tell (rate limit, network)."""
  req = urllib.request.Request(OEMBED + urllib.parse.quote(normalize(url), safe=""),
                               headers={"User-Agent": "Mozilla/5.0 (study pool check)"})
  try:
    with urllib.request.urlopen(req, timeout=5) as r:
      data = json.loads(r.read() or b"{}")
      return 1 if isinstance(data, dict) and data.get("html") else 0
  except urllib.error.HTTPError as e:
    if e.code in (400, 404):
      return 0
    if e.code in (403, 429):
      print(f"  rate limited ({e.code}), waiting 60 s")
      time.sleep(60)
    return None
  except Exception:
    return None


def check_many(vids, url_of, workers, delay):
  """Check several videos at once; gives back (video, result) pairs in order."""
  def one(vid):
    res = check(url_of(vid))
    time.sleep(delay)
    return vid, res
  with ThreadPoolExecutor(workers) as pool:
    yield from pool.map(one, vids)


class Cache:
  def __init__(self, path: str):
    self.con = sqlite3.connect(path)
    self.con.execute("CREATE TABLE IF NOT EXISTS status (video_id INTEGER PRIMARY KEY,"
                     " alive INTEGER NOT NULL, checked_at REAL NOT NULL)")

  def known(self) -> dict[int, int]:
    return {int(v): int(a) for v, a in self.con.execute("SELECT video_id, alive FROM status")}

  def mark(self, vid: int, alive: int):
    self.con.execute("INSERT OR REPLACE INTO status VALUES (?, ?, ?)", (vid, alive, time.time()))
    self.con.commit()


def main():
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument("--n", type=int, default=5000, help="pool size (default 5000)")
  ap.add_argument("--metadata", default="metadata.pkl")
  ap.add_argument("--cache", default="sql/video_liveness.sqlite")
  ap.add_argument("--delay", type=float, default=0.5, help="seconds between oEmbed checks")
  ap.add_argument("--workers", type=int, default=8, help="checks running at the same time")
  ap.add_argument("--pick-seed", type=int, default=0, help="which sample, when more are alive than --n")
  ap.add_argument("--recheck", action="store_true", help="check every video in the current pool again")
  ap.add_argument("--drop", help="CSV with a video_id column (e.g. data/dead_videos.csv) to mark dead")
  a = ap.parse_args()

  print(f"loading {a.metadata} ...")
  with open(a.metadata, "rb") as f:
    metadata = pickle.load(f)
  ids, urls = metadata[0], metadata[1]
  total = len(ids)
  url_of = lambda vid: normalize(urls[vid])   # metadata[0][i] == i (build_index.py)
  cache = Cache(a.cache)

  old_ids = read_pool_ids(POOL_FILE) if POOL_FILE.exists() else []
  dropped_ids: set[str] = set()
  if a.drop:
    with open(a.drop, newline="", encoding="utf-8") as f:
      dropped_ids = {r["tiktok_id"] for r in csv.DictReader(f) if r.get("tiktok_id")}
  print("matching IDs to metadata rows ...")
  row_of = rows_for_ids(urls, set(old_ids) | dropped_ids)
  for tid in dropped_ids:
    if tid in row_of:
      cache.mark(row_of[tid], 0)
  if dropped_ids:
    print(f"marked {len(dropped_ids)} reported videos as dead")

  if a.recheck and old_ids:
    current = [row_of[t] for t in old_ids if t in row_of]
    print(f"re-checking {len(current)} pool videos, {a.workers} at a time")
    for i, (vid, res) in enumerate(check_many(current, url_of, a.workers, a.delay), 1):
      if res is not None:
        cache.mark(vid, res)
      if i % 500 == 0:
        print(f"  {i}/{len(current)}")

  known = cache.known()
  alive = sorted(v for v, ok in known.items() if ok == 1 and 0 <= v < total)
  print(f"cache: {len(known)} checked, {len(alive)} alive")

  rng = random.Random(12345)
  checked = 0
  while len(alive) < a.n:
    # a round of unchecked random videos, checked several at a time
    batch = set()
    while len(batch) < a.workers * 25:
      vid = int(ids[rng.randrange(total)])
      if vid not in known:
        batch.add(vid)
    for vid, res in check_many(sorted(batch), url_of, a.workers, a.delay):
      checked += 1
      if res is not None:
        cache.mark(vid, res)
        known[vid] = res
        if res == 1:
          alive.append(vid)
      if checked % 500 == 0:
        print(f"  checked {checked} new, {len(alive)}/{a.n} alive")

  # Keep the pool as stable as possible: current pool videos that are still
  # alive stay in, the sample only fills the gaps.
  alive_set = set(alive)
  keep = [row_of[t] for t in old_ids if t in row_of and row_of[t] in alive_set][: a.n]
  rest = sorted(set(alive) - set(keep))
  chosen = sorted(keep + random.Random(a.pick_seed).sample(rest, a.n - len(keep)))

  POOL_FILE.parent.mkdir(exist_ok=True)
  if POOL_FILE.exists():
    backup = POOL_FILE.with_name(f"videos_{datetime.now():%Y-%m-%dT%H-%M-%S}.csv")
    POOL_FILE.rename(backup)
    print(f"old pool kept as {backup}")
  ids = sorted({tiktok_id(url_of(vid)) for vid in chosen} - {""}, key=int)
  with POOL_FILE.open("w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["tiktok_id"])
    for tid in ids:
      w.writerow([tid])
  chosen = ids
  print(f"wrote {POOL_FILE}: {len(chosen)} videos ({len(keep)} kept from the old pool)")


if __name__ == "__main__":
  try:
    main()
  except KeyboardInterrupt:
    sys.exit("stopped; everything checked so far is saved in the cache, run again to carry on")
