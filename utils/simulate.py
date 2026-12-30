"""
Recommender, part 2: watch the recommender learn, with a simulated participant.

  python utils/simulate_session.py --likes cat,dog,puppy
  python utils/simulate_session.py --likes football,nba --batches 40 --seed 3

The simulated participant watches a video to the end if it has one of the
--likes hashtags, and skips everything else after a moment. For comparison,
the script prints how often a random feed would show such a video.
"""

import argparse
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # find recommender.py
from recommender import SessionRecommender, VideoPool


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--likes", required=True, help="comma-separated hashtags the participant likes")
  ap.add_argument("--batches", type=int, default=30, help="batches of 5 videos (default 30 = 150 videos)")
  ap.add_argument("--seed", type=int, default=1)
  args = ap.parse_args()
  likes = {t.strip().lower() for t in args.likes.split(",") if t.strip()}

  pool = VideoPool()
  rec = SessionRecommender(pool, seed=args.seed)
  behaviour = random.Random(args.seed + 1)

  def liked(tiktok_id):
    return bool(likes & {t.lower() for t in pool.hashtags.get(tiktok_id, [])})

  baseline = sum(liked(t) for t in pool.ids) / len(pool)
  print(f"pool: {len(pool)} videos, {baseline:.1%} have a liked hashtag (what a random feed shows)\n")
  print("batch   liked in batch   liked so far")

  hits = shown = 0
  for b in range(1, args.batches + 1):
    batch = rec.next_batch(5)
    batch_hits = 0
    for pick in batch:
      rec.record_shown(pick.tiktok_id)
      # Liked: watched to the end (sometimes twice). Otherwise: skipped quickly.
      ratio = behaviour.uniform(1.0, 2.0) if liked(pick.tiktok_id) else behaviour.uniform(0.0, 0.15)
      rec.record_watch(pick.tiktok_id, ratio)
      batch_hits += liked(pick.tiktok_id)
    hits += batch_hits
    shown += len(batch)
    if b <= 5 or b % 5 == 0:
      print(f"{b:>5}   {batch_hits}/5{'':>12}{hits / shown:.0%}")

  print("\ntaste vectors at the end (most common hashtags in each cluster):")
  for t in rec.describe_tastes():
    print(f"  {t['taste']}: {t['videos']:>3} videos, strength {t['strength']:.2f}   {', '.join(t['top_hashtags'])}")


if __name__ == "__main__":
  main()
