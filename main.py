"""
Server for the "Fighting the Feed" study sandbox.

  uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1

The feed comes from a fixed list of TikTok videos (pool/videos.csv), in one of
two modes, chosen on the landing page for each experiment:
  random    the list shuffled with the experiment's seed
  personal  recommender.py: learns from what the participant watches this session
            (needs pool/embeddings.npz from utils/build_pool_embeddings.py)
Either way, a session's feed can be rebuilt from its seed (and, for personal,
its logged watch times).
Each experiment gets a data folder, data/P<participant>_seed<seed>/:
  session.json     facts about the session (start, end, browser, settings)
  views.csv        one row each time a video was on screen
  videos.csv       one row per video (views added up)
  events.csv       everything else that happened, in time order
  mouse.csv        mouse moves and clicks
  diagnostics.csv  player errors
  recommendations.csv, tastes.csv   personal mode: what was picked and why

Each experiment's seed is its participant number, so participant 7 always gets
seed 7. A second experiment with the same participant goes in P7_seed7_2.

Optional setting: SESSION_MINUTES (default 30).
"""

import csv
import json
import os
import random
import threading
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

POOL_FILE = Path("pool/videos.csv")
DATA_DIR = Path("data")
SESSION_MINUTES = float(os.environ.get("SESSION_MINUTES", "30"))
FEED_MODES = ("random", "personal")

EVENT_FIELDS = ["t_s", "time", "page", "event", "tiktok_id", "detail"]
VIEW_FIELDS = ["tiktok_id", "feed_order", "visit", "shown_s", "left_s", "shown_time",
               "watch_s", "duration_s", "watch_ratio", "loops", "muted"]
VIDEO_FIELDS = ["tiktok_id", "feed_order", "first_shown_s", "visits", "watch_s",
                "duration_s", "watch_ratio", "loops"]
MOUSE_FIELDS = ["t_s", "time", "page", "kind", "x", "y", "vw", "vh", "tiktok_id"]
PICK_FIELDS = ["t_s", "time", "batch", "feed_order", "tiktok_id", "source", "taste",
               "similarity", "relevance"]
TASTE_FIELDS = ["batch", "taste", "videos", "strength", "top_hashtags"]

_lock = threading.Lock()   # one request at a time touches the data files


# ---- Small checks -------------------------------------------------------------

def is_tiktok_id(text) -> bool:
  text = str(text or "")
  return text.isascii() and text.isdigit() and 6 <= len(text) <= 25


def valid_id(value) -> str:
  return str(value) if is_tiktok_id(value) else ""


def is_participant(text: str) -> bool:
  return text.isascii() and text.isalnum() and 1 <= len(text) <= 40


def parse_folder(name: str):
  """'P7_seed12' or 'P7_seed12_2' -> ('7', 12); anything else -> None."""
  if not name.startswith("P") or "_seed" not in name:
    return None
  participant, rest = name[1:].split("_seed", 1)
  seed, _, copy = rest.partition("_")
  if not is_participant(participant) or not (seed.isascii() and seed.isdigit()):
    return None
  if copy and not (copy.isascii() and copy.isdigit()):
    return None
  return participant, int(seed)


# ---- The video pool and the seeded feed ---------------------------------------

def load_pool() -> list[str]:
  if not POOL_FILE.exists():
    raise SystemExit(f"{POOL_FILE} is missing. Make it with: python utils/prep_pool.py")
  with POOL_FILE.open(newline="", encoding="utf-8") as f:
    ids = [row["tiktok_id"].strip() for row in csv.DictReader(f)]
  if not all(is_tiktok_id(i) for i in ids) or len(ids) != len(set(ids)):
    raise SystemExit(f"{POOL_FILE} must hold unique TikTok IDs in a tiktok_id column")
  return sorted(ids, key=int)   # a fixed starting order, so a seed always gives the same feed


POOL = load_pool()
print(f"video pool: {len(POOL)} videos")


@lru_cache(maxsize=64)
def shuffled_pool(seed: int, round_: int) -> tuple[str, ...]:
  """The pool in this seed's order. After the last video, a new round reshuffles."""
  order = list(POOL)
  random.Random(seed * 100_000 + round_).shuffle(order)
  return tuple(order)


def feed_slice(seed: int, offset: int, count: int) -> list[str]:
  n = len(POOL)
  return [shuffled_pool(seed, i // n)[i % n] for i in range(offset, offset + count)]


# ---- The personal feed --------------------------------------------------------------
# One SessionRecommender per experiment, kept in memory. After a server
# restart it is rebuilt from the session's own files: recommendations.csv (what
# was shown) and views.csv (how much was watched).

VIDEO_POOL = None   # the pool's hashtag vectors; None = personal feed not available
if Path("pool/embeddings.npz").exists():
  from recommender import SessionRecommender, VideoPool
  VIDEO_POOL = VideoPool()
  if set(VIDEO_POOL.ids) != set(POOL):
    raise SystemExit("pool/embeddings.npz doesn't match pool/videos.csv: "
                     "run python utils/build_pool_embeddings.py")
  print("personal feed: available")
else:
  print("personal feed: not available (run python utils/build_pool_embeddings.py)")

recommenders: dict[str, "SessionRecommender"] = {}


def read_rows(path: Path) -> list[dict]:
  if not path.exists():
    return []
  with path.open(newline="", encoding="utf-8") as f:
    return list(csv.DictReader(f))


def watch_ratio(view: dict) -> float:
  watch, duration = number(view.get("watch_s")), number(view.get("duration_s"))
  return watch / duration if watch != "" and duration else 0.0


def recommender_for(folder: str, seed: int) -> "SessionRecommender":
  if folder not in recommenders:
    rec = SessionRecommender(VIDEO_POOL, seed)
    d = DATA_DIR / folder
    picks = read_rows(d / "recommendations.csv")
    for p in picks:
      rec.record_shown(p["tiktok_id"])
    for v in read_rows(d / "views.csv"):
      rec.record_watch(v["tiktok_id"], watch_ratio(v))
    rec.batches = len({p["batch"] for p in picks})
    recommenders[folder] = rec
  return recommenders[folder]


def personal_batch(folder: str, seed: int, offset: int, count: int) -> list[str]:
  """The next videos for this participant; logs each pick and the tastes behind it."""
  d = session_dir(folder)
  rec = recommender_for(folder, seed)
  picks = rec.next_batch(count)
  batch = rec.batches
  for p in picks:
    rec.record_shown(p.tiktok_id)

  clock = Clock(read_json(d / "session.json"))
  now = round(datetime.now(timezone.utc).timestamp() * 1000)
  append_rows(d / "recommendations.csv", PICK_FIELDS, [
      {"t_s": clock.t_s(now), "time": clock.time(now), "batch": batch,
       "feed_order": offset + i, "tiktok_id": p.tiktok_id, "source": p.source,
       "taste": p.taste if p.taste >= 0 else "", "similarity": p.similarity,
       "relevance": p.relevance}
      for i, p in enumerate(picks)])
  append_rows(d / "tastes.csv", TASTE_FIELDS, [
      {"batch": batch, **t, "top_hashtags": " ".join(t["top_hashtags"])}
      for t in rec.describe_tastes()])
  return [p.tiktok_id for p in picks]


# ---- Files and times ------------------------------------------------------------

def session_dir(folder: str) -> Path:
  if parse_folder(folder or "") is None or not (DATA_DIR / folder).is_dir():
    raise HTTPException(status_code=400, detail="unknown session folder")
  return DATA_DIR / folder


def read_json(path: Path) -> dict:
  try:
    return json.loads(path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return {}


def write_json(path: Path, data: dict) -> None:
  tmp = path.with_suffix(".tmp")   # write then swap: never a half-written file
  tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
  tmp.replace(path)


def append_rows(path: Path, fields: list[str], rows: list[dict]) -> None:
  if not rows:
    return
  new_file = not path.exists()
  with path.open("a", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
    if new_file:
      w.writeheader()
    w.writerows(rows)


def merge(into: dict, new: dict) -> dict:
  for k, v in new.items():
    if isinstance(v, dict) and isinstance(into.get(k), dict):
      merge(into[k], v)
    else:
      into[k] = v
  return into


def number(v, digits=3):
  try:
    return round(float(v), digits)
  except (TypeError, ValueError):
    return ""


class Clock:
  """The page's millisecond timestamps as seconds since the start (t_s) and as
  the participant's own clock time (time)."""

  def __init__(self, info: dict):
    self.start_ms = info.get("started_ms", 0)
    self.tz = timezone(timedelta(minutes=info.get("utc_offset_min", 0)))

  def t_s(self, ms) -> str:
    v = number(ms, 0)
    return f"{(v - self.start_ms) / 1000:.3f}" if v != "" else ""

  def time(self, ms) -> str:
    v = number(ms, 0)
    return datetime.fromtimestamp(v / 1000, self.tz).strftime("%H:%M:%S.%f")[:-3] if v != "" else ""

  def iso(self, ms) -> str:
    return datetime.fromtimestamp(ms / 1000, self.tz).isoformat(timespec="seconds")


def write_videos(d: Path) -> None:
  """videos.csv = views.csv added up per video."""
  per: dict[str, dict] = {}
  with (d / "views.csv").open(newline="", encoding="utf-8") as f:
    for r in csv.DictReader(f):
      v = per.setdefault(r["tiktok_id"], {
          "tiktok_id": r["tiktok_id"], "feed_order": r["feed_order"],
          "first_shown_s": r["shown_s"], "visits": 0, "watch_s": 0.0,
          "duration_s": "", "loops": 0})
      v["visits"] += 1
      v["watch_s"] += float(r["watch_s"] or 0)
      v["loops"] += int(r["loops"] or 0)
      if r["duration_s"]:
        v["duration_s"] = float(r["duration_s"])
  rows = sorted(per.values(), key=lambda v: float(v["first_shown_s"] or 0))
  for v in rows:
    v["watch_s"] = round(v["watch_s"], 3)
    v["watch_ratio"] = round(v["watch_s"] / v["duration_s"], 3) if v["duration_s"] else ""
  with (d / "videos.csv").open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=VIDEO_FIELDS)
    w.writeheader()
    w.writerows(rows)


# ---- Pages ---------------------------------------------------------------------

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/js", StaticFiles(directory="js"), name="js")
app.mount("/css", StaticFiles(directory="css"), name="css")


@app.get("/")
async def landing():
  return FileResponse("static/landing.html")


@app.get("/feed")
async def feed():
  return FileResponse("static/index.html")


@app.get("/inbox")
async def inbox():
  return FileResponse("static/inbox.html")


# ---- API -------------------------------------------------------------------------

@app.post("/start")
def start(pid: str, tz_offset_min: int = 0, tz: str = "", feed_mode: str = "random"):
  """Start an experiment: next seed, a new data folder, session.json."""
  if not is_participant(pid):
    raise HTTPException(status_code=400, detail="bad participant number")
  if feed_mode not in FEED_MODES:
    raise HTTPException(status_code=400, detail="feed_mode must be random or personal")
  if feed_mode == "personal" and VIDEO_POOL is None:
    raise HTTPException(status_code=400, detail="personal feed not set up on this server")
  with _lock:
    seed = int(pid) if pid.isdigit() else 0   # the participant number is the seed
    folder = base = f"P{pid}_seed{seed}"
    copy = 1
    while (DATA_DIR / folder).exists():        # same participant again: keep both
      copy += 1
      folder = f"{base}_{copy}"
    started_ms = round(datetime.now(timezone.utc).timestamp() * 1000)
    info = {
        "folder": folder,
        "participant": pid,
        "seed": seed,
        "status": "in progress",
        "started_ms": started_ms,
        "timezone": tz or None,
        "utc_offset_min": -int(tz_offset_min),   # the browser gives minutes *behind* UTC
        "session_minutes": SESSION_MINUTES,
        "feed_mode": feed_mode,
        "video_list": {"file": str(POOL_FILE), "videos": len(POOL)},
    }
    info["started_at"] = Clock(info).iso(started_ms)
    (DATA_DIR / folder).mkdir(parents=True)
    write_json(DATA_DIR / folder / "session.json", info)
  print(f"experiment started: {folder}")
  return {"folder": folder, "seed": seed, "started_ms": started_ms,
          "session_minutes": SESSION_MINUTES, "feed_mode": feed_mode}


@app.get("/recommend")
def recommend(seed: int, offset: int = 0, count: int = 5, folder: str = ""):
  """The next videos for the feed, numbered from place `offset` on.
  Random mode: the seed's shuffled order. Personal mode: the recommender."""
  count = max(1, min(count, 10))
  offset = max(0, offset)
  mode = read_json(session_dir(folder) / "session.json").get("feed_mode") if folder else "random"
  if mode == "personal":
    with _lock:
      ids = personal_batch(folder, seed, offset, count)
  else:
    ids = feed_slice(seed, offset, count)
  return {"tiktok_id": ids, "order": list(range(offset, offset + len(ids)))}


@app.post("/mark_dead/{tiktok_id}")
def mark_dead(tiktok_id: str, reason: str = ""):
  """A video that won't play, listed so it can be replaced in the pool later."""
  if not is_tiktok_id(tiktok_id):
    raise HTTPException(status_code=400, detail="bad id")
  with _lock:
    append_rows(DATA_DIR / "dead_videos.csv", ["time", "tiktok_id", "reason"],
                [{"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "tiktok_id": tiktok_id, "reason": reason[:40]}])
  return {"ok": True}


@app.post("/log")
async def log_batch(request: Request):
  """A batch from a page: {folder, events, views, mouse, meta}."""
  try:
    payload = json.loads(await request.body())
  except ValueError:
    raise HTTPException(status_code=400, detail="bad json")
  d = session_dir(str(payload.get("folder", "")))

  with _lock:
    info = read_json(d / "session.json")
    clock = Clock(info)
    stamp = lambda ms: {"t_s": clock.t_s(ms), "time": clock.time(ms)}

    events, diags = [], []
    for e in payload.get("events", [])[:5000]:
      detail = e.get("detail")
      row = {**stamp(e.get("t")), "page": str(e.get("page", ""))[:20],
             "event": str(e.get("event", ""))[:60],
             "tiktok_id": valid_id(e.get("tiktok_id")),
             "detail": json.dumps(detail, separators=(", ", ": "), ensure_ascii=False) if detail else ""}
      (diags if e.get("diag") else events).append(row)
    append_rows(d / "events.csv", EVENT_FIELDS, events)
    append_rows(d / "diagnostics.csv", EVENT_FIELDS, diags)

    views = []
    for v in payload.get("views", [])[:2000]:
      watch, dur = number(v.get("watch_s")), number(v.get("duration_s"))
      views.append({
          "tiktok_id": valid_id(v.get("tiktok_id")),
          "feed_order": v.get("feed_order", ""), "visit": v.get("visit", ""),
          "shown_s": clock.t_s(v.get("shown")), "left_s": clock.t_s(v.get("left")),
          "shown_time": clock.time(v.get("shown")),
          "watch_s": watch, "duration_s": dur,
          "watch_ratio": round(watch / dur, 3) if watch != "" and dur else "",
          "loops": v.get("loops", 0), "muted": bool(v.get("muted"))})
    append_rows(d / "views.csv", VIEW_FIELDS, views)
    if views:
      write_videos(d)
      # The personal feed learns from each view as soon as it arrives.
      if d.name in recommenders:
        for v in views:
          recommenders[d.name].record_watch(v["tiktok_id"], watch_ratio(v))

    mouse = [{**stamp(m.get("t")), "page": str(m.get("page", ""))[:20],
              "kind": m.get("kind", ""), "x": m.get("x", ""), "y": m.get("y", ""),
              "vw": m.get("vw", ""), "vh": m.get("vh", ""),
              "tiktok_id": valid_id(m.get("tiktok_id"))}
             for m in payload.get("mouse", [])[:20000]]
    append_rows(d / "mouse.csv", MOUSE_FIELDS, mouse)

    # session.json: facts the page reported, and when it was last heard from.
    meta = payload.get("meta")
    if isinstance(meta, dict):
      if "ended_ms" in meta:
        meta["ended_at"] = clock.iso(meta.pop("ended_ms"))
      merge(info, meta)
    times = [x["t"] for x in payload.get("events", []) + payload.get("mouse", [])
             if isinstance(x.get("t"), (int, float))]
    if times:
      info["last_activity_s"] = round((max(times) - clock.start_ms) / 1000, 1)
    write_json(d / "session.json", info)

  return {"ok": True}
