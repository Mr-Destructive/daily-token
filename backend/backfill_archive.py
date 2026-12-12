"""Rebuild missing or empty editions for a date range.

  python backend/backfill_archive.py 2026-10-28 2026-12-11
  python backend/backfill_archive.py 2026-12-02 2026-12-02 --no-ai

A date is rebuilt when it has no edition, or its stored edition has no stories
(the Oct 28 - Dec 11 2026 outage). Editions with stories are left alone unless
--force. Hacker News is searched by date (Algolia), so past days get real
stories; RSS feeds only keep recent posts, so older days lean on Hacker News.
Run `python backend/check_links.py docs` afterwards, then commit docs/.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import main  # noqa: E402


def stored_story_count(day_dir: Path) -> int:
    for name in ("edition.json", "newspaper.json"):
        path = day_dir / name
        if path.exists():
            try:
                data = json.loads(path.read_text())
            except Exception:
                return 0
            if "stories" in data:
                return len(data["stories"])
            return sum(len((p or {}).get("stories", [])) for p in (data.get("pages") or {}).values())
    return 0


def main_cli(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("start")
    p.add_argument("end")
    p.add_argument("--force", action="store_true", help="also rebuild editions that have stories")
    p.add_argument("--no-ai", action="store_true")
    p.add_argument("--min-stories", type=int, default=8)
    p.add_argument("--min-sources", type=int, default=1, help="RSS feeds only keep recent posts, so old dates are mostly Hacker News")
    p.add_argument("--site-dir", default=str(main.REPO / "docs"))
    p.add_argument("--state-dir", default=str(main.REPO / "output"))
    args = p.parse_args(argv)

    day, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    results = {}
    while day <= end:
        day_dir = main.edition_dir(Path(args.site_dir), day)
        if stored_story_count(day_dir) and not args.force:
            results[day.isoformat()] = "kept (has stories)"
        else:
            run_args = ["--date", day.isoformat(), "--force", "--site-dir", args.site_dir, "--state-dir", args.state_dir,
                        "--min-stories", str(args.min_stories), "--min-sources", str(args.min_sources)]
            if args.no_ai:
                run_args.append("--no-ai")
            try:
                code = main.run(main.parse_args(run_args))
            except Exception as err:
                code = f"crash: {err}"
            results[day.isoformat()] = {0: "built", 2: "gate failed, not published"}.get(code, str(code))
        print(f"== {day}: {results[day.isoformat()]}")
        day += timedelta(days=1)
    print(json.dumps(results, indent=1))
    return 0 if all(not str(v).startswith("crash") for v in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main_cli())
