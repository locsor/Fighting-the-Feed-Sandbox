"""
Server for the "Fighting the Feed" study sandbox.

  uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1

The feed is a fixed list of TikTok videos (pool/videos.csv) shuffled with one
seed per experiment, so any session's feed can be rebuilt from its seed.
Each experiment gets a data folder, data/P<participant>_seed<seed>/:
  session.json     facts about the session (start, end, browser, settings)
  views.csv        one row each time a video was on screen
  videos.csv       one row per video (views added up)
  events.csv       everything else that happened, in time order
  mouse.csv        mouse moves and clicks
  diagnostics.csv  player errors

Optional settings: FIRST_SEED (seed for an empty data/ folder, default 1)
and SESSION_MINUTES (default 30).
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
FIRST_SEED = int(os.environ.get("FIRST_SEED", "1"))
SESSION_MINUTES = float(os.environ.get("SESSION_MINUTES", "30"))

EVENT_FIELDS = ["t_s", "time", "page", "event", "tiktok_id", "detail"]
VIEW_FIELDS = ["tiktok_id", "feed_order", "visit", "shown_s", "left_s", "shown_time",
               "watch_s", "duration_s", "watch_ratio", "loops", "muted"]
VIDEO_FIELDS = ["tiktok_id", "feed_order", "first_shown_s", "visits", "watch_s",
                "duration_s", "watch_ratio", "loops"]
MOUSE_FIELDS = ["t_s", "time", "page", "kind", "x", "y", "vw", "vh", "tiktok_id"]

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


# ---- Files and times ------------------------------------------------------------

def session_dir(folder: str) -> Path:
  if parse_folder(folder or "") is None or not (DATA_DIR / folder).is_dir():
    raise HTTPException(status_code=400, detail="unknown session folder")
  return DATA_DIR / folder


def next_seed() -> int:
  seeds = [parsed[1] for f in DATA_DIR.glob("P*") if (parsed := parse_folder(f.name))]
  return max(seeds) + 1 if seeds else FIRST_SEED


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
def start(pid: str, tz_offset_min: int = 0, tz: str = ""):
  """Start an experiment: next seed, a new data folder, session.json."""
  if not is_participant(pid):
    raise HTTPException(status_code=400, detail="bad participant number")
  with _lock:
    seed = next_seed()
    folder = f"P{pid}_seed{seed}"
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
        "video_list": {"file": str(POOL_FILE), "videos": len(POOL)},
    }
    info["started_at"] = Clock(info).iso(started_ms)
    (DATA_DIR / folder).mkdir(parents=True)
    write_json(DATA_DIR / folder / "session.json", info)
  print(f"experiment started: {folder}")
  return {"folder": folder, "seed": seed, "started_ms": started_ms,
          "session_minutes": SESSION_MINUTES}


@app.get("/recommend")
def recommend(seed: int, offset: int = 0, count: int = 5):
  """The next videos of this seed's feed, from place `offset` on."""
  count = max(1, min(count, 10))
  offset = max(0, offset)
  return {"tiktok_id": feed_slice(seed, offset, count),
          "order": list(range(offset, offset + count))}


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
