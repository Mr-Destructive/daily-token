"""Render the whole static site from stored edition data.

The site is a pure function of docs/archive/YYYY/MM/DD/{edition.json | newspaper.json}.
Every run re-renders every page, so prev/next links and the archive index are
always current. All links are relative, so the site works under any subpath
(it is served at /daily-token/).
"""
from __future__ import annotations

import html
import json
import os
import re
from datetime import date, datetime, timezone
from email.utils import format_datetime
from pathlib import Path

from edition import DISPLAY_ORDER, SECTION_TITLES

SITE_URL = os.environ.get("SITE_URL", "https://dev.meetgor.com/daily-token/").rstrip("/") + "/"
NAME = "The Daily Token"
FRONT_COUNT = 5


def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def safe_href(url) -> str:
    url = str(url or "").strip()
    return esc(url) if url.startswith(("http://", "https://")) else ""


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
_LEGACY_SECTIONS = {
    1: "Front Page", 2: "Model Architectures", 3: "Research", 4: "Lab Outputs", 5: "Inference",
    6: "AI & LLM Overview", 7: "Releases & Launches", 8: "Insights", 9: "Labs & Safety",
    10: "Benchmarks", 11: "Infra & Cost", 12: "Policy, Law & Safety", 13: "Corrections",
}


def _legacy(data: dict, day: date) -> dict:
    stories = []
    for page_id, page in (data.get("pages") or {}).items():
        try:
            cat = int(page_id)
        except ValueError:
            cat = 0
        for s in (page or {}).get("stories", []) or []:
            if not isinstance(s, dict):
                continue
            stories.append({
                "headline": s.get("generated_headline") or s.get("original_title") or "Untitled",
                "summary": s.get("summary") or "",
                "url": s.get("url") or "",
                "sources": [s.get("source") or ""],
                "hn_url": s.get("hn_url") or "",
                "hn_points": 0, "hn_comments": 0,
                "section_title": _LEGACY_SECTIONS.get(cat, "News"),
                "score": float(s.get("significance_score") or 0),
                "written_by": "legacy",
            })
    stories.sort(key=lambda s: -s["score"])
    return {"date": day.isoformat(), "format": 1, "stories": stories, "brief": "", "legacy": True}


def load_editions(archive_root: Path) -> list[dict]:
    """All editions, oldest first. Unreadable editions are skipped with a note."""
    editions = []
    for day_dir in sorted(archive_root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]")):
        try:
            y, m, d = (int(p) for p in day_dir.parts[-3:])
            day = date(y, m, d)
        except ValueError:
            continue
        try:
            if (day_dir / "edition.json").exists():
                ed = json.loads((day_dir / "edition.json").read_text())
                ed["date"] = day.isoformat()
            elif (day_dir / "newspaper.json").exists():
                ed = _legacy(json.loads((day_dir / "newspaper.json").read_text()), day)
            else:
                continue
        except Exception as err:
            print(f"   ! skipping unreadable edition {day}: {err}")
            continue
        for s in ed.get("stories", []):
            s.setdefault("section_title", SECTION_TITLES.get(s.get("section", ""), "News"))
        editions.append(ed)
    for number, ed in enumerate(editions, start=1):
        ed["number"] = number
    return editions


def edition_path(day: str) -> str:
    return f"archive/{day[0:4]}/{day[5:7]}/{day[8:10]}/newspaper.html"


def long_date(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}"


def short_date(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d.strftime('%b')} {d.day}, {d.year}"


# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------
CSS = """
:root{--ink:#1b1916;--paper:#fbf8f1;--rule:#cfc6b6;--muted:#6b6358;--accent:#8a2a1c;
--serif:"Iowan Old Style","Palatino Linotype",Palatino,"Book Antiqua",Georgia,"Times New Roman",serif;
--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#e9e4da;color:var(--ink);font-family:var(--serif);font-size:18px;line-height:1.5}
a{color:inherit}
.paper{max-width:1180px;margin:0 auto;background:var(--paper);padding:20px 40px 40px;min-height:100vh}
.topnav,.bottomnav{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
font-family:var(--sans);font-size:14px;color:var(--muted);padding:8px 0}
.topnav{border-bottom:1px solid var(--rule)}
.bottomnav{border-top:1px solid var(--rule);margin-top:32px}
.topnav a,.bottomnav a{color:var(--ink);text-decoration:none;padding:6px 0}
.topnav a:hover,.bottomnav a:hover{color:var(--accent);text-decoration:underline}
.off{color:#aaa197}
.masthead{text-align:center;padding:18px 0 10px;border-bottom:4px double var(--ink)}
.masthead h1{font-size:clamp(40px,8vw,76px);line-height:1;margin:0;font-weight:700;letter-spacing:-.5px}
.masthead h1 a{text-decoration:none}
.dateline{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;font-family:var(--sans);
font-size:13px;letter-spacing:.06em;text-transform:uppercase;border-top:1px solid var(--ink);margin-top:14px;padding-top:6px}
.brief{font-family:var(--sans);font-size:15px;color:var(--muted);margin:14px 0 0;text-align:center}
.front{margin-top:22px}
.front .lead{max-width:860px;margin:0 auto 22px;text-align:center}
.front .lead h2{font-size:clamp(28px,4.4vw,46px);line-height:1.1;margin:0 0 12px}
.front .lead p.sum{font-size:21px;line-height:1.45;margin:0 auto 8px;max-width:760px}
.front .row{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:0;border-top:1px solid var(--ink)}
.front .row article{padding:14px 18px 4px;border-left:1px solid var(--rule)}
.front .row article:first-child{border-left:0;padding-left:0}
.front .row article:last-child{padding-right:0}
h2,h3{font-weight:700;margin:0 0 6px}
h3{font-size:22px;line-height:1.2}
h2 a,h3 a{text-decoration:none}
h2 a:hover,h3 a:hover{text-decoration:underline;color:var(--accent)}
p.sum{margin:0 0 6px}
.kicker{font-family:var(--sans);font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--accent);margin-bottom:4px}
.meta{font-family:var(--sans);font-size:13px;color:var(--muted)}
.meta a{color:var(--muted)}
.section{margin-top:28px}
.section>h2{font-family:var(--sans);font-size:14px;letter-spacing:.12em;text-transform:uppercase;
border-top:2px solid var(--ink);border-bottom:1px solid var(--ink);padding:6px 0;margin:0 0 16px}
.cols{column-count:3;column-gap:32px;column-rule:1px solid var(--rule)}
.cols article{break-inside:avoid;padding-bottom:16px;margin-bottom:16px;border-bottom:1px solid var(--rule)}
.empty{font-size:20px;text-align:center;padding:60px 0;color:var(--muted)}
.colophon{font-family:var(--sans);font-size:13px;color:var(--muted);margin-top:18px;line-height:1.5}
.archive h2{font-family:var(--sans);font-size:14px;letter-spacing:.12em;text-transform:uppercase;border-bottom:1px solid var(--ink);padding:6px 0;margin:28px 0 8px}
.archive ol{list-style:none;padding:0;margin:0}
.archive li{display:grid;grid-template-columns:11em 1fr;gap:16px;padding:8px 0;border-bottom:1px solid var(--rule)}
.archive li a.d{font-family:var(--sans);font-size:15px;font-weight:600;text-decoration:none}
.archive li a.d:hover{color:var(--accent);text-decoration:underline}
.archive .lead{color:var(--ink)}
@media (max-width:900px){.cols{column-count:2}.front .row{grid-template-columns:repeat(2,minmax(0,1fr))}
.front .row article:nth-child(3){border-left:0;padding-left:0}}
@media (max-width:600px){body{font-size:17px}.paper{padding:10px 16px 28px}.cols{column-count:1}
.front .lead{text-align:left}.front .lead p.sum{font-size:18px}
.front .row{grid-template-columns:1fr}.front .row article{border-left:0;padding:12px 0 4px;border-bottom:1px solid var(--rule)}
.topnav .off{display:none}.archive li{grid-template-columns:1fr;gap:2px}.dateline{justify-content:center}}
"""


def page(title: str, body: str, description: str = "", feed_href: str = "feed.xml") -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="alternate" type="application/rss+xml" title="{NAME}" href="{feed_href}">
<style>{CSS}</style>
</head>
<body>
<div class="paper">
{body}
</div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Edition page
# ---------------------------------------------------------------------------
def _meta_line(s: dict) -> str:
    parts = []
    sources = [x for x in s.get("sources", []) if x]
    if sources:
        main = esc(sources[0])
        parts.append(main + (f" (also {esc(', '.join(sources[1:3]))})" if len(sources) > 1 else ""))
    hn = safe_href(s.get("hn_url"))
    if hn:
        pts, com = int(s.get("hn_points") or 0), int(s.get("hn_comments") or 0)
        label = f"{pts} points on HN" if pts else "HN discussion"
        parts.append(f'<a href="{hn}">{label}</a>')
    return " · ".join(parts)


def _story(s: dict, heading: str = "h3") -> str:
    href = safe_href(s.get("url")) or safe_href(s.get("hn_url"))
    headline = esc(s.get("headline"))
    title = f'<a href="{href}">{headline}</a>' if href else headline
    kicker = f'<div class="kicker">{esc(s["kicker"])}</div>' if s.get("kicker") else ""
    summary = f'<p class="sum">{esc(s["summary"])}</p>' if s.get("summary") else ""
    meta = _meta_line(s)
    return f'<article>{kicker}<{heading}>{title}</{heading}>{summary}<div class="meta">{meta}</div></article>'


def _nav(base: str, prev_ed: dict | None, next_ed: dict | None, cls: str, here: str) -> str:
    prev = (f'<a href="{base}{edition_path(prev_ed["date"])}" rel="prev">&larr; {short_date(prev_ed["date"])}</a>'
            if prev_ed else '<span class="off">&larr; No earlier edition</span>')
    nxt = (f'<a href="{base}{edition_path(next_ed["date"])}" rel="next">{short_date(next_ed["date"])} &rarr;</a>'
           if next_ed else '<span class="off">Latest edition</span>')
    middle = f'<a href="{base}index.html">Today</a> · <a href="{base}archive/index.html">Archive</a>'
    if here:
        middle += f" · {here}"
    return f'<nav class="{cls}">{prev}<span>{middle}</span>{nxt}</nav>'


def _colophon(ed: dict) -> str:
    stories = ed.get("stories", [])
    if ed.get("legacy"):
        return "This edition was produced by an earlier version of the generator."
    by = {}
    for s in stories:
        if s.get("summary"):
            by[s.get("written_by", "rules")] = by.get(s.get("written_by", "rules"), 0) + 1
    rules = by.pop("rules", 0)
    parts = [f"{n} written by {esc(k)}" for k, n in sorted(by.items(), key=lambda kv: -kv[1])]
    if rules:
        parts.append(f"{rules} quoted from the source's own description (rule-based fallback)")
    text = "Headlines link to the original reporting."
    if parts:
        text += " Summaries: " + "; ".join(parts) + "."
    return text


def render_edition(ed: dict, prev_ed: dict | None, next_ed: dict | None, base: str, is_home: bool) -> str:
    stories = ed.get("stories", [])
    day = ed["date"]
    here = f'<a href="{base}{edition_path(day)}">Permalink</a>' if is_home else ""
    head = _nav(base, prev_ed, next_ed, "topnav", here)
    head += (f'<header class="masthead"><h1><a href="{base}index.html">{NAME}</a></h1>'
             f'<div class="dateline"><span>{long_date(day)}</span><span>No. {ed.get("number", "")}</span>'
             f'<span>AI news, collected daily</span></div></header>')
    if ed.get("brief"):
        head += f'<p class="brief">{esc(ed["brief"])}</p>'
    if not stories:
        body = ('<p class="empty">No stories were published for this date. '
                'The generator failed that day; see the archive for other editions.</p>')
    else:
        front, rest = stories[:FRONT_COUNT], stories[FRONT_COUNT:]
        body = '<section class="front"><div class="lead">' + _story(front[0], "h2") + '</div><div class="row">'
        body += "".join(_story(s) for s in front[1:]) + "</div></section>"
        groups: dict[str, list] = {}
        order = [SECTION_TITLES[k] for k in DISPLAY_ORDER]
        for s in rest:
            groups.setdefault(s.get("section_title") or "News", []).append(s)
        for title in order + [t for t in groups if t not in order]:
            if groups.get(title):
                body += f'<section class="section"><h2>{esc(title)}</h2><div class="cols">'
                body += "".join(_story(s) for s in groups[title]) + "</div></section>"
    foot = f'<p class="colophon">{_colophon(ed)}</p>' if stories else ""
    foot += _nav(base, prev_ed, next_ed, "bottomnav", "")
    lead = stories[0]["headline"] if stories else ""
    return page(f"{NAME}: {long_date(day)}", head + body + foot, description=lead, feed_href=f"{base}feed.xml")


# ---------------------------------------------------------------------------
# Archive, feed, 404
# ---------------------------------------------------------------------------
def render_archive(editions: list[dict]) -> str:
    base = "../"
    body = (f'<nav class="topnav"><a href="{base}index.html">&larr; Today\'s edition</a>'
            f'<span>{len(editions)} editions</span><a href="{base}feed.xml">RSS</a></nav>'
            f'<header class="masthead"><h1><a href="{base}index.html">{NAME}</a></h1>'
            f'<div class="dateline"><span>Archive</span><span>Every edition, newest first</span></div></header>'
            '<div class="archive">')
    month = None
    for ed in reversed(editions):
        d = date.fromisoformat(ed["date"])
        label = f"{d.strftime('%B')} {d.year}"
        if label != month:
            if month is not None:
                body += "</ol>"
            body += f"<h2>{label}</h2><ol>"
            month = label
        stories = ed.get("stories", [])
        lead = esc(stories[0]["headline"]) if stories else '<span class="off">No stories (generator outage)</span>'
        count = f" <span class=\"meta\">· {len(stories)} stories</span>" if stories else ""
        body += (f'<li><a class="d" href="{base}{edition_path(ed["date"])}">{d.strftime("%a")}, {short_date(ed["date"])}</a>'
                 f'<span class="lead">{lead}{count}</span></li>')
    if month is not None:
        body += "</ol>"
    body += "</div>"
    return page(f"Archive: {NAME}", body, description="Every edition of The Daily Token", feed_href=f"{base}feed.xml")


def render_feed(editions: list[dict]) -> str:
    items = []
    for ed in list(reversed(editions))[:14]:
        stories = ed.get("stories", [])
        if not stories:
            continue
        link = SITE_URL + edition_path(ed["date"])
        desc = "".join(f"<p><a href=\"{safe_href(s.get('url'))}\">{esc(s.get('headline'))}</a><br>{esc(s.get('summary'))}</p>"
                       for s in stories[:15])
        when = datetime.fromisoformat(ed["date"]).replace(hour=6, tzinfo=timezone.utc)
        items.append(f"<item><title>{esc(NAME)}, {esc(long_date(ed['date']))}</title><link>{esc(link)}</link>"
                     f"<guid isPermaLink=\"true\">{esc(link)}</guid><pubDate>{format_datetime(when)}</pubDate>"
                     f"<description>{esc(desc)}</description></item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
            f"<title>{NAME}</title><link>{esc(SITE_URL)}</link><description>AI news, collected daily.</description>"
            + "".join(items) + "</channel></rss>\n")


def render_404() -> str:
    # Absolute site URL: a 404 page can be served at any depth.
    body = (f'<header class="masthead"><h1><a href="{esc(SITE_URL)}">{NAME}</a></h1></header>'
            f'<p class="empty">That page does not exist. Try <a href="{esc(SITE_URL)}">today\'s edition</a> '
            f'or the <a href="{esc(SITE_URL)}archive/index.html">archive</a>.</p>')
    return page(f"Not found: {NAME}", body)


REDIRECT = ('<!DOCTYPE html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="0; url={0}">'
            '<link rel="canonical" href="{0}"><title>Redirecting</title></head>'
            '<body><p><a href="{0}">Continue to {1}</a></p></body></html>\n')


def _write(path: Path, text: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(errors="replace") == text:
        return False
    path.write_text(text)
    return True


def build_site(site_dir: Path) -> dict:
    """Render every page. Returns counts."""
    archive_root = site_dir / "archive"
    editions = load_editions(archive_root)
    changed = 0
    for i, ed in enumerate(editions):
        prev_ed = editions[i - 1] if i > 0 else None
        next_ed = editions[i + 1] if i + 1 < len(editions) else None
        day_dir = archive_root / ed["date"][0:4] / ed["date"][5:7] / ed["date"][8:10]
        changed += _write(day_dir / "newspaper.html", render_edition(ed, prev_ed, next_ed, "../../../../", False))
        changed += _write(day_dir / "index.html", REDIRECT.format("newspaper.html", "this edition"))
    if editions:
        latest = editions[-1]
        prev_ed = editions[-2] if len(editions) > 1 else None
        changed += _write(site_dir / "index.html", render_edition(latest, prev_ed, None, "", True))
    changed += _write(site_dir / "newspaper.html", REDIRECT.format("index.html", "today's edition"))
    changed += _write(archive_root / "index.html", render_archive(editions))
    changed += _write(site_dir / "feed.xml", render_feed(editions))
    changed += _write(site_dir / "404.html", render_404())
    changed += _write(site_dir / ".nojekyll", "")
    return {"editions": len(editions), "files_changed": changed}


if __name__ == "__main__":
    import sys
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "docs"
    print(build_site(target))
