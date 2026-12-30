"""
Recommender, part 2: a session-based personalised feed.

Everything it knows about the participant comes from the current session:
which videos it has shown them, and how much of each they watched. Nothing
is kept after the session.

How one batch is chosen (SessionRecommender.next_batch):
  1. Memory     the last 250 videos shown, each weighted by how much was watched
  2. Tastes     the memory clustered into up to 5 taste vectors (weighted k-means)
  3. Candidates for each taste vector that was actually watched, its 200
                nearest unseen pool videos (FAISS), scored by similarity x how
                much of that taste's videos was watched
  4. Ranking    MMR picks relevant videos that aren't near-duplicates of each other
  5. Explore    1 in 5 videos is a random unseen one, so the feed can't close in
All random choices come from the experiment's seed and the batch number, so a
session can be rebuilt from its seed and its logged watch times.
"""

import json
import random
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import faiss
import numpy as np

# ---- Settings (the prototype's values) ----------------------------------------
MEMORY_SIZE = 250          # videos remembered
TASTE_VECTORS = 5          # k in k-means
KMEANS_ROUNDS = 10
MIN_WEIGHT = 0.25          # a skipped video still counts a quarter
CANDIDATES_PER_TASTE = 200
EXPLORE_SHARE = 0.2        # 1 in 5 videos is random
MMR_LAMBDA = 0.9           # 1 = relevance only, lower = more variety
NEAR_DUPLICATE = 0.85      # MMR only penalises videos more similar than this
MIN_STRENGTH = 0.15        # tastes watched less than this on average aren't recommended from


# ---- The pool's vectors -------------------------------------------------------------

class VideoPool:
  """The pool videos' hashtag vectors (from part 1) in a FAISS index."""

  def __init__(self, folder="pool"):
    data = np.load(Path(folder) / "embeddings.npz")
    self.ids = [str(i) for i in data["ids"]]
    self.vectors = np.ascontiguousarray(data["vectors"], dtype=np.float32)
    self.row_of = {tid: row for row, tid in enumerate(self.ids)}
    self.hashtags = json.loads((Path(folder) / "hashtags.json").read_text(encoding="utf-8"))
    # Inner product on unit vectors = cosine similarity; "Flat" = exact search.
    # One thread: results with equal scores then always come back in the same order.
    faiss.omp_set_num_threads(1)
    self.index = faiss.IndexFlatIP(self.vectors.shape[1])
    self.index.add(self.vectors)

  def __len__(self):
    return len(self.ids)

  def nearest(self, queries: np.ndarray, k: int):
    """For each query vector: similarities and pool rows of its k nearest videos."""
    return self.index.search(np.ascontiguousarray(queries, dtype=np.float32), min(k, len(self)))


@dataclass
class Pick:
  """One recommended video, and why it was picked (logged in part 3)."""
  tiktok_id: str
  source: str           # 'personal' or 'explore'
  similarity: float     # to the taste vector it matched (blank for explore)
  taste: int            # which taste vector it matched (-1 for explore)
  relevance: float      # similarity x that taste's strength: what MMR ranked by


# ---- One session -----------------------------------------------------------------------

class SessionRecommender:
  def __init__(self, pool: VideoPool, seed: int):
    self.pool = pool
    self.seed = seed
    self.batches = 0            # batches served so far
    self.rng = random.Random(seed)
    self.memory = []            # pool rows of the videos shown, oldest first
    self.watched = {}           # pool row -> highest watch ratio reported (0 to 1+)
    self.shown = set()          # every pool row shown this session (never repeated)
    self.tastes = np.zeros((0, pool.vectors.shape[1]), dtype=np.float32)
    self.groups = []            # for each taste vector, the memory rows in its cluster
    self.strength = np.zeros(0) # for each taste vector, how much its videos were watched (0 to 1)

  # -- what the session tells us --

  def record_shown(self, tiktok_id: str):
    row = self.pool.row_of.get(tiktok_id)
    if row is None or row in self.shown:
      return
    self.shown.add(row)
    self.memory = (self.memory + [row])[-MEMORY_SIZE:]

  def record_watch(self, tiktok_id: str, watch_ratio: float):
    row = self.pool.row_of.get(tiktok_id)
    if row is not None:
      self.watched[row] = max(self.watched.get(row, 0.0), float(watch_ratio))

  # -- step 1 + 2: memory -> taste vectors --

  def weight(self, row: int) -> float:
    watched = min(max(self.watched.get(row, 0.0), 0.0), 1.0)
    return MIN_WEIGHT + (1 - MIN_WEIGHT) * watched

  def update_tastes(self):
    """Weighted spherical k-means over the memory."""
    rows = self.memory
    vectors = self.pool.vectors[rows]
    weights = np.array([self.weight(r) for r in rows], dtype=np.float32)
    k = min(TASTE_VECTORS, len(rows))
    centres = vectors[self.rng.sample(range(len(rows)), k)].copy()

    for _ in range(KMEANS_ROUNDS):
      assigned = np.argmax(vectors @ centres.T, axis=1)   # each video joins its most similar centre
      new = centres.copy()
      for c in range(k):
        members = assigned == c
        if members.any():
          mean = np.average(vectors[members], axis=0, weights=weights[members])
          norm = np.linalg.norm(mean)
          new[c] = mean / norm if norm > 0 else centres[c]
      if np.allclose(new, centres):
        break
      centres = new

    self.tastes = centres
    self.groups = [[r for r, a in zip(rows, assigned) if a == c] for c in range(k)]
    # A taste's strength = how much of its videos was watched, on average (0 to 1).
    # Without it, a cluster of skipped videos would be recommended from as much
    # as a loved one.
    self.strength = np.array([np.mean([min(self.watched.get(r, 0.0), 1.0) for r in g]) if g else 0.0
                              for g in self.groups])

  # -- step 3 + 4: candidates -> MMR --

  def candidates(self):
    """Unseen pool videos near any taste vector. Relevance = similarity to a
    taste vector x that taste's strength; each video keeps its best."""
    sims, rows = self.pool.nearest(self.tastes, CANDIDATES_PER_TASTE + len(self.shown))
    best = {}
    for taste, (taste_sims, taste_rows) in enumerate(zip(sims, rows)):
      if self.strength[taste] < MIN_STRENGTH:
        continue   # mostly skipped: not something to show more of
      kept = 0
      for sim, row in zip(taste_sims, taste_rows):
        if row < 0 or row in self.shown:
          continue
        relevance = float(sim) * float(self.strength[taste])
        if row not in best or relevance > best[row][0]:
          best[row] = (relevance, taste, float(sim))
        kept += 1
        if kept == CANDIDATES_PER_TASTE:
          break
    # Fixed order (best first, then by row) so equal scores always resolve the same way.
    return dict(sorted(best.items(), key=lambda kv: (-kv[1][0], kv[0])))   # row -> (relevance, taste, similarity)

  def mmr(self, best: dict, count: int) -> list[int]:
    """Greedy Maximal Marginal Relevance: relevant, but not near-duplicates."""
    rows = list(best)
    relevance = np.array([best[r][0] for r in rows], dtype=np.float32)
    vectors = self.pool.vectors[rows]
    closest_picked = np.full(len(rows), -np.inf, dtype=np.float32)   # similarity to nearest pick so far
    picked = []
    for _ in range(min(count, len(rows))):
      penalty = np.where(closest_picked > NEAR_DUPLICATE, closest_picked, 0.0)
      score = MMR_LAMBDA * relevance - (1 - MMR_LAMBDA) * penalty
      score[picked] = -np.inf
      i = int(np.argmax(score))
      picked.append(i)
      closest_picked = np.maximum(closest_picked, vectors @ vectors[i])
    return [rows[i] for i in picked]

  # -- step 5 + the batch --

  def explore(self, count: int, avoid: set) -> list[int]:
    unseen = [r for r in range(len(self.pool)) if r not in self.shown and r not in avoid]
    return self.rng.sample(unseen, min(count, len(unseen)))

  def next_batch(self, count: int = 5) -> list[Pick]:
    """The next `count` videos. Until some taste has actually been watched,
    all of them are random."""
    # Each batch's random choices depend only on the seed and the batch number,
    # so the same history always gives the same batch (also after a restart).
    self.rng = random.Random(self.seed * 1_000_003 + self.batches)
    self.batches += 1
    picks = []
    if self.memory:
      self.update_tastes()
      best = self.candidates()
      n_personal = count - round(count * EXPLORE_SHARE)
      for row in self.mmr(best, n_personal):
        relevance, taste, sim = best[row]
        picks.append(Pick(self.pool.ids[row], "personal", round(sim, 4), taste, round(relevance, 4)))
    taken = {self.pool.row_of[p.tiktok_id] for p in picks}
    for row in self.explore(count - len(picks), taken):
      picks.append(Pick(self.pool.ids[row], "explore", "", -1, ""))
    self.rng.shuffle(picks)   # so the random video's position gives nothing away
    return picks

  # -- explaining the feed --

  def describe_tastes(self, top: int = 5) -> list[dict]:
    """Each taste vector in words: its most common hashtags (weighted by watching)."""
    out = []
    for c, rows in enumerate(self.groups):
      tags = Counter()
      for r in rows:
        for t in set(self.pool.hashtags.get(self.pool.ids[r], [])):
          tags[t.lower()] += self.weight(r)
      ranked = sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))   # ties: alphabetical
      out.append({"taste": c, "videos": len(rows), "strength": round(float(self.strength[c]), 2),
                  "top_hashtags": [t for t, _ in ranked[:top]]})
    return out
