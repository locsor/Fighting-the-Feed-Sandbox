"""
Recommender, part 1: give every video in the study pool a vector that
describes what it's about, from its hashtags, so similar videos are close.

  python utils/build_pool_embeddings.py

Reads   metadata.pkl         (made by build_index.py; only the hashtags are used)
        pool/videos.csv      (the study pool)
Writes  pool/embeddings.npz  ids + one vector per pool video
        pool/hashtags.json   each pool video's hashtags, to explain recommendations

How the vectors are made (built from the pool alone, not all 10M videos):
  1. Clean    lower case, letters and digits only ("#MLB" -> "mlb")
  2. Filter   drop generic tags that say nothing about content: #fyp, #foryou,
              #viral... and any tag on more than 5% of pool videos; drop tags on
              only one video (they can't match anything)
  3. Weight   TF-IDF: a tag counts more the fewer videos have it, so #baseball
              outweighs #family
  4. Compress SVD to 128 numbers per video, which also lets related tags that
              often appear together (#nhl, #hockey) count as similar
  5. Scale    unit length, so a dot product is cosine similarity
"""

import ast
import csv
import json
import pickle
from collections import Counter
from pathlib import Path

import numpy as np
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

POOL_FILE = Path("pool/videos.csv")
OUT_VECTORS = Path("pool/embeddings.npz")
OUT_TAGS = Path("pool/hashtags.json")

DIMENSIONS = 128
MAX_SHARE = 0.05            # a tag on more than 5% of videos is too common to mean much
GENERIC_STARTS = ("fyp", "foryou", "foru", "viral", "trend", "parati", "xyz", "tiktok", "capcut", "explore")


def id_from_url(url: str) -> str:
  """'https://www.tiktok.com/@user/video/7301234567890123456' -> '7301234567890123456'"""
  if "/video/" not in url:
    return ""
  return url.split("/video/", 1)[1].split("?")[0].split("/")[0]


def clean_text(text: str) -> str:
  """Some hashtags hold emoji split into two broken halves ("surrogates"),
  which can't be saved as UTF-8. Rejoin the halves; replace any left over with \ufffd."""
  return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def parse_tags(raw) -> list[str]:
  """The dataset stores hashtags as text such as "['dance', 'fyp']"."""
  if not isinstance(raw, list):
    try:
      raw = ast.literal_eval(clean_text(raw or "[]"))
    except (ValueError, SyntaxError):
      return []
  return [clean_text(str(t)) for t in raw] if isinstance(raw, list) else []


def normalise(tag: str) -> str:
  """'#MLB' -> 'mlb', 'cosleepingbebes💙' -> 'cosleepingbebes'"""
  return "".join(c for c in tag.lower() if c.isalnum())


def main():
  with POOL_FILE.open(newline="", encoding="utf-8") as f:
    pool_ids = sorted((row["tiktok_id"] for row in csv.DictReader(f)), key=int)
  wanted = set(pool_ids)
  print(f"pool: {len(pool_ids)} videos")

  # Each pool video's hashtags, from one pass over the dataset's URLs.
  print("loading metadata.pkl ...")
  with open("metadata.pkl", "rb") as f:
    _, urls, raw_tags = pickle.load(f)
  tags = {}
  for row, url in enumerate(urls):
    tid = id_from_url(url)
    if tid in wanted:
      tags[tid] = parse_tags(raw_tags[row])
      if len(tags) == len(wanted):
        break
  missing = [t for t in pool_ids if t not in tags]
  if missing:
    raise SystemExit(f"{len(missing)} pool videos are not in metadata.pkl, e.g. {missing[:3]}")

  # 1-2. Clean and filter.
  cleaned = {t: sorted({normalise(x) for x in tags[t]} - {""}) for t in pool_ids}
  videos_with = Counter(x for t in pool_ids for x in cleaned[t])
  too_common = {x for x, n in videos_with.items() if n > MAX_SHARE * len(pool_ids)}
  generic = {x for x in videos_with if x.startswith(GENERIC_STARTS)} | too_common
  kept = {t: [x for x in cleaned[t] if x not in generic and videos_with[x] >= 2] for t in pool_ids}

  # 3-5. TF-IDF, SVD, unit length.
  tfidf = TfidfVectorizer(analyzer=lambda tag_list: tag_list, sublinear_tf=True)
  X = tfidf.fit_transform([kept[t] for t in pool_ids])
  dims = min(DIMENSIONS, X.shape[1] - 1)
  vectors = TruncatedSVD(dims, random_state=42).fit_transform(X)
  vectors = normalize(vectors).astype(np.float32)   # all-zero rows stay zero

  OUT_VECTORS.parent.mkdir(exist_ok=True)
  np.savez(OUT_VECTORS, ids=np.array(pool_ids), vectors=vectors)
  OUT_TAGS.write_text(json.dumps(tags, ensure_ascii=False), encoding="utf-8")
  print(f"wrote {OUT_VECTORS} ({vectors.shape[0]} x {vectors.shape[1]}) and {OUT_TAGS}")

  # Checks worth knowing about.
  print(f"\nhashtags: {len(videos_with)} different, {len(tfidf.vocabulary_)} used")
  print("  dropped as generic, most common first: " +
        ", ".join(f"#{x}" for x, _ in videos_with.most_common() if x in generic)[:300])
  no_tags = sum(not kept[t] for t in pool_ids)
  print(f"videos with no usable hashtags (only ever shown as random picks): {no_tags} "
        f"({no_tags / len(pool_ids):.0%})")

  print("\nexamples: a video and its five nearest pool videos")
  show = lambda t: " ".join("#" + x for x in tags[t])[:110]
  examples = [i for i, t in enumerate(pool_ids) if len(kept[t]) >= 2][:3]
  for e in examples:
    sims = vectors @ vectors[e]
    sims[e] = -1
    print(f"\n  {show(pool_ids[e])}")
    for i in np.argsort(-sims)[:5]:
      print(f"    {sims[i]:.2f}  {show(pool_ids[i])}")


if __name__ == "__main__":
  main()
