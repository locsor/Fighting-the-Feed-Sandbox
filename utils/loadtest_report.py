"""
Summarise a load-test session: did TikTok start rate-limiting, and when?

Usage (from the project folder, after the test):
  python utils/loadtest_report.py                    # newest data/Ploadtest_* folder
  python utils/loadtest_report.py data/Ploadtest_seed3

Prints a minute-by-minute table (videos shown, player errors by code) and, for
a random-watch run (loadtest=2), how the planned watch times compare with what
views.csv logged. Writes the table to <folder>/loadtest_report.csv.
"""
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path


def rows(path: Path) -> list[dict]:
  if not path.exists():
    return []
  with path.open(newline="", encoding="utf-8") as f:
    return list(csv.DictReader(f))


def main() -> None:
  if len(sys.argv) > 1:
    folder = Path(sys.argv[1])
  else:
    runs = sorted(Path("data").glob("Ploadtest_*"), key=lambda p: p.stat().st_mtime)
    if not runs:
      sys.exit("No data/Ploadtest_* folder. Run the test with /feed?pid=loadtest&loadtest=1 first.")
    folder = runs[-1]

  views = rows(folder / "views.csv")
  diags = rows(folder / "diagnostics.csv")
  events = rows(folder / "events.csv")
  start = next((float(e["t_s"]) for e in events if e["event"] == "loadtest_start"), 0.0)

  shown, errors, codes = Counter(), defaultdict(Counter), set()
  for v in views:
    if v["visit"] == "1":
      shown[max(0, int((float(v["shown_s"]) - start) // 60))] += 1
  for d in diags:
    if d["event"] == "player_error":
      code = str(json.loads(d["detail"] or "{}").get("code", "?"))
      codes.add(code)
      errors[max(0, int((float(d["t_s"]) - start) // 60))][code] += 1

  minutes = range(max(list(shown) + list(errors) + [0]) + 1)
  codes = sorted(codes)
  table = [{"minute": m + 1, "videos_shown": shown[m], **{f"error_{c}": errors[m][c] for c in codes}}
           for m in minutes]

  print(f"{folder}\n")
  print("minute  videos  " + "  ".join(f"err {c}" for c in codes))
  for r in table:
    print(f"{r['minute']:>6}  {r['videos_shown']:>6}  " +
          "  ".join(f"{r[f'error_{c}']:>7}" for c in codes))
  first_limit = next((float(d["t_s"]) for d in diags if d["event"] == "rate_limited"), None)
  print(f"\nvideos shown: {sum(shown.values())}")
  print("RESULT: " + (f"rate-limited (error 2005) first at {(first_limit - start) / 60:.1f} min"
                      if first_limit is not None else "no rate limiting (no error 2005)"))

  # Random-watch runs: planned time vs logged watch time, per kind of plan.
  plans = [e for e in events if e["event"] == "loadtest_plan"]
  if plans:
    watched = {}
    for v in views:
      watched.setdefault(v["tiktok_id"], float(v["watch_s"] or 0))
    by_kind = defaultdict(list)
    for p in plans:
      if p["tiktok_id"] in watched:
        by_kind[json.loads(p["detail"])["kind"]].append(watched[p["tiktok_id"]])
    print("\nrandom watch: logged watch time by plan")
    for kind, ws in sorted(by_kind.items()):
      print(f"  {kind:<8} {len(ws):>4} videos, mean {sum(ws) / len(ws):6.1f} s")

  out = folder / "loadtest_report.csv"
  with out.open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=list(table[0]) if table else ["minute"])
    w.writeheader()
    w.writerows(table)
  print(f"\nwritten to {out}")


if __name__ == "__main__":
  main()
