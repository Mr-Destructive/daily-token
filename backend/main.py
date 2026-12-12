"""The Daily Token: build today's edition and re-render the site.

  python backend/main.py                      # today's edition (UTC date)
  python backend/main.py --date 2026-10-28    # build or backfill one date from historical sources
  python backend/main.py --raw FILE --offline # replay saved items with no network at all
  python backend/main.py --render-only        # re-render every page from stored editions

Exit codes: 0 = edition written (or already existed), 2 = sanity gate failed
(nothing published), 1 = crash.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import edition as ed  # noqa: E402
import llm  # noqa: E402
import render  # noqa: E402
import sources  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
MIN_STORIES = 10
MIN_SOURCES = 3
WINDOW_HOURS = 48


def check_gate(stories: list[dict], min_stories: int = MIN_STORIES, min_sources: int = MIN_SOURCES) -> tuple[bool, str]:
    """Refuse to publish an edition that is empty or comes from too few places."""
    n = len(stories)
    distinct = {s["sources"][0] for s in stories if s.get("sources")}
    if n < min_stories:
        return False, f"only {n} stories (need {min_stories})"
    if len(distinct) < min_sources:
        return False, f"only {len(distinct)} distinct sources (need {min_sources})"
    with_text = sum(1 for s in stories if s.get("summary"))
    if with_text < n // 3:
        return False, f"only {with_text}/{n} stories have a summary"
    return True, f"{n} stories from {len(distinct)} sources"


def edition_dir(site_dir: Path, day: date) -> Path:
    return site_dir / "archive" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"


def previous_stories(site_dir: Path, day: date, editions: int = 7) -> list[dict]:
    older = [e for e in render.load_editions(site_dir / "archive") if e["date"] < day.isoformat()]
    return [s for e in older[-editions:] for s in e.get("stories", [])]


def load_raw(path: Path) -> list[dict]:
    data = json.loads(path.read_text())
    if isinstance(data, dict):
        data = data.get("items", [])
    return sources.normalize_legacy(data)


def run(args) -> int:
    site_dir = Path(args.site_dir)
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    if args.render_only:
        print("Rendering site:", render.build_site(site_dir))
        return 0

    raw_items = None
    if args.raw:
        raw_items = load_raw(Path(args.raw))
    if args.date:
        day = date.fromisoformat(args.date)
        now = datetime(day.year, day.month, day.day, 6, tzinfo=timezone.utc)
    elif raw_items:
        times = [t for t in (ed.parse_time(i.get("published")) for i in raw_items) if t]
        now = (max(times) if times else datetime.now(timezone.utc)) + timedelta(hours=1)
        day = now.date()
    else:
        now = datetime.now(timezone.utc)
        day = now.date()

    out_dir = edition_dir(site_dir, day)
    if (out_dir / "edition.json").exists() and not args.force:
        print(f"Edition for {day} already exists; nothing to do (use --force to rebuild).")
        return 0

    print(f"The Daily Token: building the edition for {day} (window ends {now:%Y-%m-%d %H:%M} UTC)")
    since = now - timedelta(hours=WINDOW_HOURS)
    feed_health: list[dict] = []
    if raw_items is None:
        print("[1/5] Collecting sources...")
        raw_items, feed_health = sources.collect(since, now + timedelta(hours=6))
        print(sources.format_health(feed_health))
    else:
        print(f"[1/5] Using {len(raw_items)} saved items from {args.raw}")

    print("[2/5] Selecting, deduplicating and ranking...")
    prev = previous_stories(site_dir, day)
    clusters = ed.select_clusters(raw_items, now, WINDOW_HOURS, prev)
    print(f"   {len(raw_items)} items -> {len(clusters)} distinct AI stories not seen in the last 7 editions")

    enriched = 0
    if not args.offline:
        print("[3/5] Fetching article text for stories with thin feed descriptions...")
        enriched = sources.enrich(clusters)
        print(f"   filled {enriched} descriptions from article pages")
        # Saved after enrichment so `--raw output/raw_news.json --offline` reproduces this run.
        selected = [m for members in clusters for m in members]
        (state_dir / "raw_news.json").write_text(json.dumps({"collected_at": now.isoformat(), "items": selected}, indent=1))
    stories = ed.build_stories(clusters, now)

    ai_report = {"by_model": {}, "rules": len(stories), "calls": 0}
    health = llm.Health(state_dir / "llm_health.json")
    if args.offline or args.no_ai:
        print("[4/5] AI writing skipped (offline/--no-ai); rule-based text for every story")
    else:
        print("[4/5] Writing headlines and summaries with AI (rule-based text is the fallback)...")
        ai_report = llm.write_with_ai(stories, health)
        for event in health.events:
            print(f"   health: {event}")
        for rejection in ai_report.get("rejections", [])[:20]:
            print(f"   rejected: {rejection}")
        health.save()
    print(f"   written by: {json.dumps(ai_report['by_model'])}; rule-based: {ai_report['rules']}")

    ok, reason = check_gate(stories, args.min_stories, args.min_sources)
    status = {
        "date": day.isoformat(), "ran_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "published": ok, "gate": reason, "stories": len(stories), "enriched": enriched,
        "ai": {k: ai_report.get(k) for k in ("by_model", "rules", "calls", "candidates")},
        "feeds": feed_health, "seconds": round(time.monotonic() - started, 1),
    }
    (state_dir / "health.json").write_text(json.dumps(status, indent=1) + "\n")
    if not ok:
        print(f"[5/5] SANITY GATE FAILED: {reason}. Nothing published.")
        return 2

    print(f"[5/5] Gate passed ({reason}). Writing edition and rendering site...")
    payload = {
        "format": 2, "date": day.isoformat(), "generated_at": status["ran_at"],
        "brief": ed.brief(stories),
        "stories": [{k: v for k, v in s.items() if k != "source_text"} for s in stories],
        "stats": {"items": len(raw_items), "clusters": len(clusters), "enriched": enriched,
                  "ai_by_model": ai_report["by_model"], "rule_based": ai_report["rules"]},
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "edition.json").write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    print("   ", render.build_site(site_dir))
    print(f"Done in {time.monotonic() - started:.0f}s.")
    return 0


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--date", help="edition date YYYY-MM-DD (default: today, UTC)")
    p.add_argument("--raw", help="use saved items instead of fetching")
    p.add_argument("--offline", action="store_true", help="no network: no article fetches, no AI")
    p.add_argument("--no-ai", action="store_true", help="skip AI writing")
    p.add_argument("--force", action="store_true", help="rebuild an edition that already exists")
    p.add_argument("--render-only", action="store_true", help="only re-render the site")
    p.add_argument("--min-stories", type=int, default=int(os.environ.get("MIN_STORIES", MIN_STORIES)))
    p.add_argument("--min-sources", type=int, default=MIN_SOURCES)
    p.add_argument("--site-dir", default=str(REPO / "docs"))
    p.add_argument("--state-dir", default=str(REPO / "output"))
    return p.parse_args(argv)


if __name__ == "__main__":
    try:
        sys.exit(run(parse_args()))
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
