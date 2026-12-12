"""Collect stories from Hacker News and RSS/Atom feeds.

Every source is optional. A feed that times out, 404s, rate-limits or sends
garbage is logged in the health report and skipped. Uses only the standard
library for HTTP (system CA store, no pinned certificate bundle to go stale)
plus feedparser for feed formats.
"""
from __future__ import annotations

import gzip
import json
import re
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import feedparser

from edition import parse_time
from textclean import clean_text

USER_AGENT = "Mozilla/5.0 (compatible; DailyTokenBot/2.0; +https://github.com/Mr-Destructive/daily-token)"

# weight: how much a story from this source counts in ranking (see edition.score_cluster).
# ai_scoped: every item is about AI, so skip the keyword filter.
FEEDS = [
    {"key": "openai", "name": "OpenAI", "url": "https://openai.com/news/rss.xml", "weight": 3.0, "ai_scoped": True},
    {"key": "deepmind", "name": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml", "weight": 3.0, "ai_scoped": True},
    {"key": "google_ai", "name": "Google", "url": "https://blog.google/technology/ai/rss/", "weight": 2.5, "ai_scoped": True},
    {"key": "google_research", "name": "Google Research", "url": "https://research.google/blog/rss/", "weight": 2.0, "ai_scoped": True},
    {"key": "huggingface", "name": "Hugging Face", "url": "https://huggingface.co/blog/feed.xml", "weight": 2.0, "ai_scoped": True},
    {"key": "microsoft_ai", "name": "Microsoft", "url": "https://news.microsoft.com/source/topics/ai/feed/", "weight": 2.0, "ai_scoped": True},
    {"key": "nvidia_press", "name": "NVIDIA", "url": "https://nvidianews.nvidia.com/releases.xml", "weight": 1.5, "ai_scoped": False},
    {"key": "nvidia_developer", "name": "NVIDIA Developer", "url": "https://developer.nvidia.com/blog/feed", "weight": 1.2, "ai_scoped": True},
    {"key": "aws_ai", "name": "AWS Machine Learning", "url": "https://aws.amazon.com/blogs/machine-learning/feed/", "weight": 1.0, "ai_scoped": True},
    {"key": "bair", "name": "Berkeley AI Research", "url": "https://bair.berkeley.edu/blog/feed.xml", "weight": 2.0, "ai_scoped": True},
    {"key": "techcrunch_ai", "name": "TechCrunch", "url": "https://techcrunch.com/category/artificial-intelligence/feed/", "weight": 2.5, "ai_scoped": True},
    {"key": "verge_ai", "name": "The Verge", "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "weight": 2.5, "ai_scoped": True},
    {"key": "ars_ai", "name": "Ars Technica", "url": "https://arstechnica.com/ai/feed/", "weight": 2.5, "ai_scoped": True},
    {"key": "techreview_ai", "name": "MIT Technology Review", "url": "https://www.technologyreview.com/topic/artificial-intelligence/feed", "weight": 2.5, "ai_scoped": True},
    {"key": "wired_ai", "name": "Wired", "url": "https://www.wired.com/feed/tag/ai/latest/rss", "weight": 2.0, "ai_scoped": True},
    {"key": "register_ai", "name": "The Register", "url": "https://www.theregister.com/software/ai_ml/headlines.atom", "weight": 2.0, "ai_scoped": True},
    {"key": "simonwillison", "name": "Simon Willison", "url": "https://simonwillison.net/atom/everything/", "weight": 1.8, "ai_scoped": False},
    {"key": "arxiv_ai", "name": "arXiv cs.AI", "url": "https://rss.arxiv.org/rss/cs.AI", "weight": 0.6, "ai_scoped": True},
]
# Removed: VentureBeat (429 to automated clients), ZDNet (mostly non-AI consumer how-tos),
# HTML scraping of lab news pages (broke whenever a site's markup changed).

HN_WEIGHT = 1.0
HN_MIN_POINTS = 15


def http_get(url: str, timeout: float = 15, max_bytes: int = 3_000_000, headers: dict | None = None) -> tuple[int, bytes, dict]:
    """GET with a hard timeout and size cap. Returns (status, body, headers). Raises on network errors."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(max_bytes)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            status = resp.status
    except urllib.error.HTTPError as err:
        return err.code, b"", {k.lower(): v for k, v in (err.headers or {}).items()}
    enc = hdrs.get("content-encoding", "")
    try:
        if "gzip" in enc:
            body = gzip.decompress(body)
        elif "deflate" in enc:
            body = zlib.decompress(body, -zlib.MAX_WBITS)
    except Exception:
        pass
    return status, body, hdrs


# ---------------------------------------------------------------------------
# Feeds
# ---------------------------------------------------------------------------
def _entry_time(entry) -> str:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                return datetime(*value[:6], tzinfo=timezone.utc).isoformat()
            except Exception:
                pass
    return str(entry.get("published") or entry.get("updated") or "")


def parse_feed(feed: dict, body: bytes) -> list[dict]:
    parsed = feedparser.parse(body)
    items = []
    for entry in parsed.entries[:60]:
        try:
            desc = entry.get("summary") or ""
            if not desc and entry.get("content"):
                desc = entry["content"][0].get("value", "")
            items.append({
                "title": clean_text(entry.get("title", "")),
                "url": str(entry.get("link") or ""),
                "published": _entry_time(entry),
                "description": clean_text(desc)[:2000],
                "source": feed["key"],
                "source_name": feed["name"],
                "weight": feed["weight"],
                "ai_scoped": feed["ai_scoped"],
                "kind": "feed",
            })
        except Exception:
            continue
    return items


def fetch_feed(feed: dict, since: datetime, until: datetime) -> tuple[list[dict], dict]:
    started = time.monotonic()
    health = {"source": feed["key"], "url": feed["url"], "status": "error", "http": None, "items": 0, "in_window": 0, "error": ""}
    try:
        status, body, _ = http_get(feed["url"], timeout=15)
        health["http"] = status
        if status != 200:
            health["error"] = f"HTTP {status}"
            return [], health
        items = parse_feed(feed, body)
        health["items"] = len(items)
        in_window = []
        for item in items:
            t = parse_time(item["published"])
            if t and since <= t <= until:
                in_window.append(item)
        health["in_window"] = len(in_window)
        health["status"] = "ok" if items else "empty"
        if not items:
            health["error"] = "no entries parsed"
        return in_window, health
    except Exception as err:
        health["error"] = f"{type(err).__name__}: {err}"[:200]
        return [], health
    finally:
        health["seconds"] = round(time.monotonic() - started, 1)


# ---------------------------------------------------------------------------
# Hacker News (Algolia search API: works for today and for past dates)
# ---------------------------------------------------------------------------
def _hn_item(hit: dict) -> dict | None:
    title = hit.get("title") or ""
    url = hit.get("url") or ""
    oid = hit.get("objectID") or hit.get("id")
    if not title or not oid:
        return None
    hn_url = f"https://news.ycombinator.com/item?id={oid}"
    created = hit.get("created_at_i") or hit.get("time")
    return {
        "title": clean_text(title),
        "url": url or hn_url,
        "published": datetime.fromtimestamp(int(created), tz=timezone.utc).isoformat() if created else "",
        "description": clean_text(hit.get("story_text") or hit.get("text") or "")[:2000],
        "source": "hackernews",
        "source_name": "Hacker News",
        "weight": HN_WEIGHT,
        "ai_scoped": False,
        "kind": "hn",
        "hn_url": hn_url,
        "hn_points": int(hit.get("points") or hit.get("score") or 0),
        "hn_comments": int(hit.get("num_comments") or hit.get("descendants") or 0),
    }


def fetch_hn(since: datetime, until: datetime) -> tuple[list[dict], dict]:
    health = {"source": "hackernews", "url": "hn.algolia.com", "status": "error", "http": None, "items": 0, "in_window": 0, "error": ""}
    started = time.monotonic()
    items: dict[str, dict] = {}
    try:
        lo, hi = int(since.timestamp()), int(until.timestamp())
        for page in range(3):
            url = ("https://hn.algolia.com/api/v1/search?tags=story&hitsPerPage=200&page=%d"
                   "&numericFilters=created_at_i>%d,created_at_i<%d,points>=%d") % (page, lo, hi, HN_MIN_POINTS)
            status, body, _ = http_get(url, timeout=20)
            health["http"] = status
            if status != 200:
                health["error"] = f"HTTP {status}"
                break
            data = json.loads(body.decode("utf-8", errors="replace"))
            for hit in data.get("hits", []):
                item = _hn_item(hit)
                if item:
                    items[item["hn_url"]] = item
            if page + 1 >= int(data.get("nbPages") or 0):
                break
    except Exception as err:
        health["error"] = f"{type(err).__name__}: {err}"[:200]
    if not items and until > datetime.now(timezone.utc) - timedelta(hours=2):
        # Fallback for live runs: the official Firebase API.
        try:
            status, body, _ = http_get("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=15)
            ids = json.loads(body)[:200] if status == 200 else []

            def one(i):
                try:
                    s, b, _ = http_get(f"https://hacker-news.firebaseio.com/v0/item/{i}.json", timeout=10)
                    return json.loads(b) if s == 200 else None
                except Exception:
                    return None

            with ThreadPoolExecutor(max_workers=16) as pool:
                for raw in pool.map(one, ids):
                    if raw and not raw.get("dead") and not raw.get("deleted"):
                        item = _hn_item({**raw, "objectID": raw.get("id")})
                        if item and item["hn_points"] >= HN_MIN_POINTS:
                            items[item["hn_url"]] = item
            health["error"] = (health["error"] + "; used Firebase fallback").strip("; ")
        except Exception as err:
            health["error"] = (health["error"] + f"; Firebase: {err}").strip("; ")[:200]
    health["items"] = health["in_window"] = len(items)
    health["status"] = "ok" if items else ("empty" if not health["error"] else "error")
    health["seconds"] = round(time.monotonic() - started, 1)
    return list(items.values()), health


# ---------------------------------------------------------------------------
# Collect
# ---------------------------------------------------------------------------
def collect(since: datetime, until: datetime, feeds: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    feeds = FEEDS if feeds is None else feeds
    items: list[dict] = []
    health: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch_feed, f, since, until) for f in feeds]
        hn_future = pool.submit(fetch_hn, since, until)
        for fut in futures + [hn_future]:
            try:
                got, h = fut.result(timeout=90)
            except Exception as err:
                got, h = [], {"source": "?", "status": "error", "error": str(err)[:200], "items": 0, "in_window": 0}
            items.extend(got)
            health.append(h)
    return items, health


def format_health(health: list[dict]) -> str:
    lines = ["Feed health:"]
    ok = sum(1 for h in health if h.get("status") == "ok")
    for h in sorted(health, key=lambda h: (h.get("status") != "ok", h.get("source", ""))):
        mark = "OK " if h.get("status") == "ok" else "!! "
        lines.append(f"  {mark}{h.get('source', '?'):<18} http={h.get('http')} items={h.get('items', 0):<3} "
                     f"in_window={h.get('in_window', 0):<3} {h.get('seconds', '')}s {h.get('error', '')}")
    lines.append(f"  {ok}/{len(health)} sources healthy")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Article enrichment: fill thin summaries from the article page itself.
# ---------------------------------------------------------------------------
class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.paragraphs: list[str] = []
        self._in_p = 0
        self._buf: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:description", "description", "twitter:description") and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag in ("script", "style", "nav", "header", "footer", "aside", "form"):
            self._skip += 1
        elif tag == "p" and not self._skip:
            self._in_p += 1
            self._buf = []

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "header", "footer", "aside", "form") and self._skip:
            self._skip -= 1
        elif tag == "p" and self._in_p:
            self._in_p -= 1
            text = clean_text(" ".join(self._buf))
            if len(text) >= 80 and len(self.paragraphs) < 6:
                self.paragraphs.append(text)

    def handle_data(self, data):
        if self._in_p and not self._skip:
            self._buf.append(data)


def _decode(body: bytes, headers: dict) -> str:
    m = re.search(r"charset=([\w\-]+)", headers.get("content-type", ""), re.I)
    if not m:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", body[:4000], re.I)
        charset = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    else:
        charset = m.group(1)
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def article_text(url: str, timeout: float = 8) -> str:
    """Meta description and first paragraphs of an article. '' on any failure."""
    try:
        if not url.startswith(("http://", "https://")) or re.search(r"\.(pdf|zip|mp4|mp3|png|jpe?g|gif)(\?|$)", url, re.I):
            return ""
        status, body, headers = http_get(url, timeout=timeout, max_bytes=800_000,
                                         headers={"Accept": "text/html,application/xhtml+xml"})
        if status != 200 or "html" not in headers.get("content-type", "html"):
            return ""
        parser = _MetaParser()
        parser.feed(_decode(body, headers))
        meta = next((clean_text(parser.meta[k]) for k in ("og:description", "description", "twitter:description")
                     if len(clean_text(parser.meta.get(k, ""))) >= 60), "")
        # Prefer the meta description; fall back to the opening paragraphs. Never glue them
        # together: a meta description often lacks final punctuation and would merge sentences.
        return meta or " ".join(parser.paragraphs[:2])
    except Exception:
        return ""


def enrich(clusters: list[list[dict]], limit: int = 45, budget_seconds: float = 90) -> int:
    """Fetch article text for top clusters whose members have no usable description."""
    targets = []
    for members in clusters[:limit]:
        if not any(len(m.get("description") or "") >= 80 for m in members):
            url = next((m["url"] for m in members if m.get("url", "").startswith("http") and "news.ycombinator.com" not in m["url"]), "")
            if url:
                targets.append((members, url))
    done = 0
    deadline = time.monotonic() + budget_seconds
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [(members, pool.submit(article_text, url)) for members, url in targets]
        for members, fut in futures:
            try:
                text = fut.result(timeout=max(0.1, deadline - time.monotonic()))
            except Exception:
                text = ""
            if text:
                for m in members:
                    if len(m.get("description") or "") < 80:
                        m["description"] = text[:2000]
                        m["description_from"] = "article"
                done += 1
    return done


# ---------------------------------------------------------------------------
# Legacy raw_news.json (before Dec 2026) -> normalized items
# ---------------------------------------------------------------------------
_LEGACY_FEED = {f["key"]: f for f in FEEDS}


def normalize_legacy(raw: list) -> list[dict]:
    out = []
    for s in raw if isinstance(raw, list) else []:
        try:
            if not isinstance(s, dict):
                continue
            if s.get("kind") in ("hn", "feed"):
                out.append(s)
            elif s.get("id") and s.get("hn_url") or s.get("source") in (None, "hackernews", "HackerNews"):
                item = _hn_item({"objectID": s.get("id"), "title": s.get("title"), "url": s.get("url"),
                                 "created_at_i": s.get("time"), "points": s.get("score"),
                                 "num_comments": s.get("descendants")})
                if item:
                    out.append(item)
            else:
                feed = _LEGACY_FEED.get(s.get("source"), {"key": s.get("source"), "name": str(s.get("source", "")).replace("_", " ").title(),
                                                           "weight": 1.0, "ai_scoped": False})
                out.append({
                    "title": clean_text(s.get("title", "")),
                    "url": s.get("url") or s.get("link") or "",
                    "published": s.get("published", ""),
                    "description": clean_text(s.get("summary", "")),
                    "source": feed["key"], "source_name": feed["name"], "weight": feed["weight"],
                    "ai_scoped": feed["ai_scoped"], "kind": "feed",
                })
        except Exception:
            continue
    return out
