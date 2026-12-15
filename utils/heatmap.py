"""
Click heatmap for the feed page, built from the study's mouse.csv logs.

Usage (from the project folder):
  python utils/heatmap.py                              # every session in data/
  python utils/heatmap.py data/P7_seed12          # one or more session folders
  python utils/heatmap.py --video 7301234567890123456   # clicks on one video only
  python utils/heatmap.py --kind move                  # mouse movement instead of clicks
  python utils/heatmap.py --background shot.png        # draw over a real screenshot
  python utils/heatmap.py --out clicks.png --size 1440x900 --sigma 20

Needs: numpy, Pillow  (pip install numpy pillow)

How positions are matched across screen sizes
---------------------------------------------
The feed's layout does not simply stretch with the window: the sidebar is always
72px wide; the video is 9:16 and its height is the window height minus 40px; the
action column sits 16px right of the video, pinned 28px from the bottom, with
fixed pixel spacing. So each point is first expressed relative to the part of the
layout it belongs to, then drawn at the same spot on one reference window size:
  sidebar          px from the top (or bottom, for settings/More)
  right of video   px from the video's right edge and from the window's bottom
  video and left   scaled with the video's height
Keep these numbers in step with css/feed.css.
"""
import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

# ---- Layout of the feed page (css/common.css + css/feed.css) ----------------
SIDEBAR_W = 72        # --sidebar-w
VIDEO_MARGIN = 20     # video is 20px off the top and bottom: --video-h = 100vh - 40px
ACTIONS_GAP = 16      # action column starts 16px right of the video
ACTIONS_W = 64        # roughly the width of the action column (48px circles + labels)
ACTIONS_BOTTOM = 28   # the action column is pinned 28px from the bottom of the window
ACTION_STEP = 82      # 48px circle + 4px gap + 16px label + 14px gap between buttons
TIMELINE_H = 22       # our timeline bar along the bottom of the video


def layout(vw: float, vh: float) -> dict:
  """Positions of the feed's parts for a given window size."""
  video_h = vh - 2 * VIDEO_MARGIN
  video_w = video_h * 9 / 16
  cx = SIDEBAR_W + (vw - SIDEBAR_W) / 2
  left = cx - video_w / 2
  right = cx + video_w / 2
  return {"vw": vw, "vh": vh, "video_h": video_h, "video_w": video_w, "cx": cx,
          "left": left, "right": right, "top": VIDEO_MARGIN, "bottom": VIDEO_MARGIN + video_h,
          "actions_left": right + ACTIONS_GAP, "actions_right": right + ACTIONS_GAP + ACTIONS_W}


def region(x: float, y: float, L: dict) -> str:
  """Which part of the feed a point falls on."""
  if x < SIDEBAR_W:
    return "sidebar"
  if L["left"] <= x <= L["right"] and L["top"] <= y <= L["bottom"]:
    return "timeline" if y >= L["bottom"] - TIMELINE_H else "video"
  if L["actions_left"] <= x <= L["actions_right"] and y >= L["vh"] / 3:
    return "action column"
  return "elsewhere"


def to_reference(x: float, y: float, src: dict, ref: dict) -> tuple[float, float]:
  """Move a point from its own window size to the reference window size."""
  if x < SIDEBAR_W:
    # Sidebar icons hang from the top; settings/More sit at the bottom.
    y2 = y if y < src["vh"] / 2 else ref["vh"] - (src["vh"] - y)
    return x, y2
  if x > src["right"]:
    # Action column and beyond: fixed px from the video's edge and the bottom.
    return ref["right"] + (x - src["right"]), ref["vh"] - (src["vh"] - y)
  # The video (and anything left of it) scales with the video's height.
  u = (x - src["cx"]) / src["video_h"]
  v = (y - src["top"]) / src["video_h"]
  return ref["cx"] + u * ref["video_h"], ref["top"] + v * ref["video_h"]


def load_points(folders: list[Path], kind: str, video: str | None = None):
  points, sizes, regions, sessions = [], Counter(), Counter(), 0
  for folder in folders:
    path = folder / "mouse.csv"
    if not path.exists():
      continue
    sessions += 1
    for r in csv.DictReader(path.open(encoding="utf-8")):
      if kind != "both" and r.get("kind") != kind:
        continue
      if r.get("page", "feed") != "feed":       # the layout below is the feed's
        continue
      if video and r.get("tiktok_id") != video:
        continue
      try:
        x, y, vw, vh = (float(r[k]) for k in ("x", "y", "vw", "vh"))
      except (KeyError, TypeError, ValueError):
        continue
      if vw <= SIDEBAR_W or vh <= 2 * VIDEO_MARGIN:
        continue
      L = layout(vw, vh)
      points.append((x, y, L))
      sizes[(int(vw), int(vh))] += 1
      regions[region(x, y, L)] += 1
  return points, sizes, regions, sessions


def gaussian_blur(a: np.ndarray, sigma: float) -> np.ndarray:
  """Blur with a Gaussian via FFT (fast enough for screen-sized images)."""
  h, w = a.shape
  pad = int(3 * sigma)
  H, W = h + 2 * pad, w + 2 * pad
  yy = np.fft.fftfreq(H)[:, None]
  xx = np.fft.fftfreq(W)[None, :]
  kernel = np.exp(-2 * (np.pi * sigma) ** 2 * (xx ** 2 + yy ** 2))
  big = np.zeros((H, W)); big[pad:pad + h, pad:pad + w] = a
  return np.real(np.fft.ifft2(np.fft.fft2(big) * kernel))[pad:pad + h, pad:pad + w]


def colourise(heat: np.ndarray) -> Image.Image:
  """Transparent where nothing happened, then blue -> green -> yellow -> red."""
  stops = np.array([[0.0, 0, 0, 255, 0], [0.15, 0, 120, 255, 120], [0.4, 0, 230, 120, 170],
                    [0.7, 255, 230, 0, 200], [1.0, 255, 30, 30, 230]])
  t = np.clip(heat, 0, 1)
  out = np.zeros(t.shape + (4,), dtype=np.uint8)
  for c in range(4):
    out[..., c] = np.interp(t, stops[:, 0], stops[:, c + 1]).astype(np.uint8)
  return Image.fromarray(out, "RGBA")


def sketch(ref: dict) -> Image.Image:
  """A plain drawing of the feed layout, used when no screenshot is given."""
  W, H = int(ref["vw"]), int(ref["vh"])
  img = Image.new("RGB", (W, H), (0, 0, 0))
  d = ImageDraw.Draw(img)
  grey, dim = (70, 70, 70), (40, 40, 40)
  d.line([(SIDEBAR_W, 0), (SIDEBAR_W, H)], fill=dim, width=1)
  y = 20
  for size in (26, 40) + (32,) * 10:            # logo, search, nav icons, avatar
    d.ellipse([SIDEBAR_W / 2 - size / 4, y, SIDEBAR_W / 2 + size / 4, y + size / 2], outline=grey)
    y += size + 8
  for i, size in enumerate((26, 19)):            # settings, More at the bottom
    yy = H - 60 + i * 30
    d.ellipse([SIDEBAR_W / 2 - size / 2, yy, SIDEBAR_W / 2 + size / 2, yy + size], outline=grey)
  d.rounded_rectangle([ref["left"], ref["top"], ref["right"], ref["bottom"]], radius=16, fill=(18, 18, 18), outline=grey)
  d.line([(ref["left"] + 8, ref["bottom"] - 4), (ref["right"] - 8, ref["bottom"] - 4)], fill=grey, width=2)
  ax = ref["actions_left"] + 24
  share_y = ref["vh"] - ACTIONS_BOTTOM - 16 - 4 - 24          # centre of the lowest circle
  centres = [share_y - k * ACTION_STEP for k in (3, 2, 1, 0)]   # like, comment, favourite, share
  centres.insert(0, centres[0] - 72)                           # author avatar above them
  for cy in centres:
    d.ellipse([ax - 24, cy - 24, ax + 24, cy + 24], outline=grey)
  return img


def main() -> None:
  ap = argparse.ArgumentParser(description="Click heatmap from the study's mouse.csv files.")
  ap.add_argument("folders", nargs="*", help="session folders (default: every folder in data/)")
  ap.add_argument("--kind", choices=["click", "move", "both"], default="click")
  ap.add_argument("--size", help="reference window size, e.g. 1440x900 (default: the most common one)")
  ap.add_argument("--sigma", type=float, default=18, help="blur radius in pixels (default 18)")
  ap.add_argument("--background", help="screenshot of the feed at the reference size to draw over")
  ap.add_argument("--out", default="heatmap.png")
  ap.add_argument("--video", help="only this TikTok video ID")
  args = ap.parse_args()

  folders = [Path(f) for f in args.folders] or sorted(p for p in Path("data").glob("*") if p.is_dir())
  points, sizes, regions, sessions = load_points(folders, args.kind, args.video)
  if not points:
    sys.exit(f"No {args.kind} points found in {len(folders)} folder(s).")

  if args.size:
    W, H = (int(v) for v in args.size.lower().split("x"))
  elif args.background:
    W, H = Image.open(args.background).size
  else:
    W, H = sizes.most_common(1)[0][0]
  ref = layout(W, H)

  counts = np.zeros((H, W))
  for x, y, L in points:
    rx, ry = to_reference(x, y, L, ref)
    if 0 <= rx < W and 0 <= ry < H:
      counts[int(ry), int(rx)] += 1

  heat = gaussian_blur(counts, args.sigma)
  heat = heat / heat.max() if heat.max() > 0 else heat
  base = Image.open(args.background).convert("RGB").resize((W, H)) if args.background else sketch(ref)
  base = Image.blend(base, Image.new("RGB", (W, H), (0, 0, 0)), 0.35).convert("RGBA")
  Image.alpha_composite(base, colourise(heat)).convert("RGB").save(args.out)

  total = sum(regions.values())
  print(f"{len(points)} {args.kind} points from {sessions} session(s), drawn at {W}x{H} -> {args.out}")
  print("Window sizes seen: " + ", ".join(f"{w}x{h} ({n})" for (w, h), n in sizes.most_common(5)))
  print("Where they landed:")
  for name, n in regions.most_common():
    print(f"  {name:14} {n:6}  ({100 * n / total:.0f}%)")


if __name__ == "__main__":
  main()
