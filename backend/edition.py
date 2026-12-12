"""Rule-based edition builder: no network, no LLM.

Input: normalized items from sources.py. Output: a ranked list of stories,
each with a section, a headline taken from the source title and a summary
taken from the source's own description or lede.

All rules are plain and visible here so the paper's behaviour is easy to audit.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from textclean import clean_headline, clean_text, content_tokens, summarize_extract

# ---------------------------------------------------------------------------
# Relevance
# ---------------------------------------------------------------------------
AI_TERMS = re.compile(
    r"\b(ai|a\.i\.|agi|llms?|gpt[\w.\-]*|chatgpt|claude|gemini|gemma|openai|anthropic|deepmind|"
    r"mistral|llama|qwen|deepseek|grok|xai|copilot|cursor|transformers?|neural|machine[- ]learning|"
    r"deep[- ]learning|diffusion|generative|genai|agents?|agentic|inference|fine-?tun\w*|"
    r"embeddings?|rag|reinforcement learning|rlhf|chatbots?|language models?|foundation models?|"
    r"multimodal|reasoning models?|model weights|open[- ]weights?|tokens?|gpus?|tpus?|nvidia|cuda|"
    r"hugging ?face|pytorch|tensorflow|vllm|ollama|robotics?|humanoid|self-driving|autonomous|"
    r"computer vision|speech recognition|text-to-\w+|data ?cent(er|re)s?|hallucinat\w*|"
    r"prompts?|mcp|vibe[- ]coding|superintelligence|alignment)\b",
    re.I,
)


def _num(value, default: float = 0.0) -> float:
    try:
        f = float(value)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def is_ai_related(item: dict) -> bool:
    if item.get("ai_scoped"):
        return True
    text = f"{item.get('title', '')} {item.get('url', '')}"
    return bool(AI_TERMS.search(text))


# ---------------------------------------------------------------------------
# Sections: first matching rule wins, in this order.
# ---------------------------------------------------------------------------
SECTIONS = [
    ("policy", "Policy, Law & Safety", re.compile(
        r"\b(regulat\w*|law(s|suit|suits|makers)?|legislat\w*|court|judge|sue[sd]?|lawsuit|congress|senate|"
        r"parliament|eu|european commission|ftc|doj|sec|antitrust|ban(s|ned)?|copyright|privacy|gdpr|"
        r"export controls?|sanction\w*|government|ministry|white house|pentagon|military|weapons?|"
        r"safety|security|vulnerabilit\w*|exploit\w*|leak\w*|breach\w*|jailbreak\w*|deepfakes?|"
        r"misinformation|election|surveillance|police|testif\w*|probe|investigat\w*|risk report|"
        r"govt|act|nationaliz\w*|licens\w*)\b", re.I)),
    ("business", "Business & Money", re.compile(
        r"(\$\d[\d.,]*\s?(billion|million|bn|[mbk])\b|\b(raises?|raised|funding|seed round|series [a-f]|"
        r"valuation|valued at|acquir\w*|acquisition|merger|ipo|s-1|revenue|profits?|earnings|stock|"
        r"share price|investors?|investment|layoffs?|lays off|market share)\b)", re.I)),
    ("releases", "Releases & Launches", re.compile(
        r"\b(launch(es|ed|ing)?|releas(es|ed|ing)|introduc(es|ed|ing)|unveil\w*|announc(es|ed|ing)|"
        r"now available|available now|open[- ]sources|open[- ]sourced|rolls? out|rolling out|debuts?|"
        r"(gpt|claude|gemini|gemma|llama|qwen|deepseek|grok|mistral|glm|phi|kimi)[- ]?\d[\w.\-]*|"
        r"v\d+(\.\d+)+|version \d)\b", re.I)),
    ("infra", "Chips & Infrastructure", re.compile(
        r"\b(gpus?|tpus?|chips?|semiconductor\w*|nvidia|amd|intel|tsmc|asml|data ?cent(er|re)s?|"
        r"compute|clusters?|supercomputer\w*|power grid|energy|cooling|inference cost|latency|"
        r"throughput|gpu kernels?|cuda|hbm|memory bandwidth)\b", re.I)),
    ("research", "Research", re.compile(
        r"\b(arxiv|paper|study|studies|researchers?|benchmarks?|dataset\w*|theorem|proof|"
        r"we propose|experiment\w*|evaluation|preprint|survey of|findings?)\b|\[pdf\]", re.I)),
]
DEFAULT_SECTION = ("practice", "Tools & Practice")
SECTION_ORDER = [s[0] for s in SECTIONS] + [DEFAULT_SECTION[0]]
SECTION_TITLES = {key: title for key, title, _ in SECTIONS}
SECTION_TITLES[DEFAULT_SECTION[0]] = DEFAULT_SECTION[1]
# Present releases first on the page even though policy/business win ties above.
DISPLAY_ORDER = ["releases", "policy", "business", "research", "infra", "practice"]


def assign_section(story: dict) -> str:
    if story.get("source") in ("arxiv_ai", "arxiv"):
        return "research"
    # Title decides first; the description only breaks a tie when the title is silent.
    for text in (story.get("title", ""), f"{story.get('title', '')} {story.get('description', '')}"):
        for key, _title, pattern in SECTIONS:
            if pattern.search(text):
                return key
    return DEFAULT_SECTION[0]


# ---------------------------------------------------------------------------
# URL and date helpers
# ---------------------------------------------------------------------------
_TRACKING = re.compile(r"^(utm_\w+|ref|ref_src|source|fbclid|gclid|mc_cid|mc_eid|cmpid|guccounter|via)$", re.I)


def normalize_url(url: str) -> str:
    try:
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            return ""
        p = urlparse(url)
        host = p.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host.startswith("m."):
            host = host[2:]
        query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)])
        path = re.sub(r"/+$", "", p.path) or ""
        if host in ("arxiv.org", "export.arxiv.org"):
            host = "arxiv.org"
            path = re.sub(r"^/(pdf|html)/", "/abs/", path)
            path = re.sub(r"(v\d+)?(\.pdf)?$", "", path)
        return urlunparse(("https", host, path, "", query, ""))
    except Exception:
        return ""


def parse_time(value) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        text = str(value).strip()
        if text.isdigit():
            return datetime.fromtimestamp(int(text), tz=timezone.utc)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Clustering: the same story from several sources becomes one entry.
# ---------------------------------------------------------------------------
def _versioned(tokens: set) -> set:
    return {t for t in tokens if any(c.isdigit() for c in t) and any(c.isalpha() for c in t)}


def same_story(a_tokens: set, b_tokens: set) -> bool:
    shared = a_tokens & b_tokens
    if not shared:
        return False
    union = a_tokens | b_tokens
    jaccard = len(shared) / len(union)
    if len(shared) >= 3 and jaccard >= 0.3:
        return True
    # A shared model/version token (gpt-6.1, glm-5.3) plus one more shared word.
    return bool(_versioned(shared)) and len(shared) >= 2


def cluster(items: list[dict]) -> list[list[dict]]:
    clusters: list[dict] = []
    by_url: dict[str, int] = {}
    for item in items:
        url = normalize_url(item.get("url", ""))
        tokens = content_tokens(clean_text(item.get("title", "")))
        target = by_url.get(url) if url else None
        if target is None:
            for idx, c in enumerate(clusters):
                if same_story(tokens, c["tokens"]):
                    target = idx
                    break
        if target is None:
            clusters.append({"items": [item], "tokens": set(tokens)})
            target = len(clusters) - 1
        else:
            clusters[target]["items"].append(item)
            clusters[target]["tokens"] |= tokens if len(clusters[target]["items"]) < 3 else set()
        if url:
            by_url[url] = target
    return [c["items"] for c in clusters]


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------
def score_cluster(items: list[dict], now: datetime) -> float:
    """score = best source weight + 1.5 per extra distinct source + HN popularity + freshness."""
    weights = [float(i.get("weight") or 1.0) for i in items]
    sources = {i.get("source") for i in items}
    points = max(int(i.get("hn_points") or 0) for i in items)
    comments = max(int(i.get("hn_comments") or 0) for i in items)
    hn = 0.0
    if points:
        hn = min(4.0, 1.4 * math.log10(points + 1)) + min(1.0, 0.3 * math.log10(comments + 1))
    times = [t for t in (parse_time(i.get("published")) for i in items) if t]
    fresh = 0.0
    if times:
        age_h = max(0.0, (now - min(times)).total_seconds() / 3600)
        fresh = max(0.0, 1.0 - age_h / 48)
    has_text = any(len(clean_text(i.get("description", ""))) >= 60 for i in items)
    return round(max(weights) + 1.5 * (len(sources) - 1) + hn + fresh + (0.3 if has_text else 0.0), 3)


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------
def _pick_text_item(items: list[dict]) -> dict:
    """The member whose description makes the best summary (official/news over HN)."""
    def quality(i):
        desc = clean_text(i.get("description", ""))
        return (len(desc) >= 60, float(i.get("weight") or 1.0), min(len(desc), 400))
    return max(items, key=quality)


def compose_story(items: list[dict], now: datetime) -> dict:
    lead = max(items, key=lambda i: (float(i.get("weight") or 1.0), int(i.get("hn_points") or 0)))
    feed_items = [i for i in items if i.get("kind") != "hn"]
    title_item = max(feed_items, key=lambda i: float(i.get("weight") or 1.0)) if feed_items else lead
    headline, kicker = clean_headline(title_item.get("title", ""))
    text_item = _pick_text_item(items)
    summary = summarize_extract(text_item.get("description", ""), title=headline)
    if summary and text_item.get("description_from") == "article" and not content_tokens(summary) & content_tokens(
            " ".join(i.get("title", "") for i in items)):
        # A page's generic site description ("X is an AI safety company...") says nothing about the story.
        summary = ""
    hn = max(items, key=lambda i: int(i.get("hn_points") or 0))
    url = next((i.get("url") for i in [title_item] + items if str(i.get("url", "")).startswith("http")), "")
    names = []
    for i in sorted(items, key=lambda i: -float(i.get("weight") or 1.0)):
        name = i.get("source_name") or i.get("source") or ""
        if name and name not in names:
            names.append(name)
    times = [t for t in (parse_time(i.get("published")) for i in items) if t]
    story = {
        "headline": headline or "Untitled",
        "kicker": kicker,
        "summary": summary,
        "url": url,
        "source_title": clean_text(title_item.get("title", "")),
        "source_text": clean_text(text_item.get("description", ""))[:1500],
        "sources": names,
        "hn_url": hn.get("hn_url") or "",
        "hn_points": int(hn.get("hn_points") or 0),
        "hn_comments": int(hn.get("hn_comments") or 0),
        "published": min(times).isoformat() if times else "",
        "score": score_cluster(items, now),
        "written_by": "rules",
    }
    story["section"] = assign_section({**title_item, "title": f"{title_item.get('title', '')} {story['kicker']}",
                                       "description": story["source_text"]})
    return story


def recent_keys(previous_stories: list[dict]) -> tuple[set, list]:
    urls, token_sets = set(), []
    for s in previous_stories:
        u = normalize_url(s.get("url", ""))
        if u:
            urls.add(u)
        h = normalize_url(s.get("hn_url", ""))
        if h:
            urls.add(h)
        token_sets.append(content_tokens(s.get("source_title") or s.get("headline") or ""))
    return urls, token_sets


def select_clusters(items: list[dict], now: datetime, window_hours: float = 48,
                    previous_stories: list[dict] | None = None) -> list[list[dict]]:
    """Filter, dedupe against recent editions, cluster and rank. Never raises on bad items."""
    seen_urls, seen_tokens = recent_keys(previous_stories or [])
    oldest = now - timedelta(hours=window_hours)
    newest = now + timedelta(hours=6)
    keep = []
    for item in items:
        try:
            if not isinstance(item, dict):
                continue
            title = clean_text(item.get("title", ""))
            url = str(item.get("url") or "")
            if len(title) < 8 or not url.startswith(("http://", "https://")):
                continue
            item = {**item, "title": title, "url": url,
                    "description": clean_text(item.get("description", "")),
                    "weight": _num(item.get("weight"), 1.0) or 1.0,
                    "hn_points": int(_num(item.get("hn_points"))),
                    "hn_comments": int(_num(item.get("hn_comments"))),
                    "source_name": clean_text(item.get("source_name") or item.get("source") or ""),
                    "hn_url": str(item.get("hn_url") or "")}
            published = parse_time(item.get("published"))
            if published is None or not (oldest <= published <= newest):
                continue
            if not is_ai_related(item):
                continue
            if item.get("kind") == "hn" and "news.ycombinator.com/item" in url:
                continue  # Ask/Tell HN self-posts are discussions, not news
            keep.append(item)
        except Exception:
            continue

    ranked = []
    for members in cluster(keep):
        urls = {normalize_url(m.get("url", "")) for m in members} | {normalize_url(m.get("hn_url", "")) for m in members}
        urls.discard("")
        if urls & seen_urls:
            continue
        tokens = content_tokens(members[0].get("title", ""))
        if any(same_story(tokens, prev) for prev in seen_tokens):
            continue
        ranked.append((score_cluster(members, now), members))
    ranked.sort(key=lambda x: -x[0])
    return [members for _, members in ranked]


def build_stories(clusters: list[list[dict]], now: datetime, max_stories: int = 36,
                  per_source_cap: int = 4) -> list[dict]:
    """Turn ranked clusters into stories, capping any single source for variety."""
    stories, per_source = [], {}
    title_only, title_only_cap = 0, max(4, max_stories // 4)
    # Hacker News alone may fill at most half the paper, so publishers and labs stay visible.
    hn_only, hn_only_cap = 0, max_stories // 2
    for members in clusters:
        try:
            story = compose_story(members, now)
        except Exception:
            continue
        primary = story["sources"][0] if story["sources"] else ""
        cap = 2 if primary.lower().startswith("arxiv") else per_source_cap
        if primary == "Hacker News":
            # HN links to many sites: cap per linked site instead (e.g. at most 2 from github.com).
            primary = "hn:" + (urlparse(story["url"]).netloc.lower().removeprefix("www.") or "?")
            cap = 2
        if per_source.get(primary, 0) >= cap:
            continue
        is_hn_only = story["sources"] == ["Hacker News"]
        if is_hn_only and hn_only >= hn_only_cap:
            continue
        if not story["summary"]:
            # Headline-only stories are kept to a minority of the paper.
            if title_only >= title_only_cap:
                continue
            title_only += 1
        hn_only += is_hn_only
        per_source[primary] = per_source.get(primary, 0) + 1
        stories.append(story)
        if len(stories) >= max_stories:
            break
    # A story we can describe is more useful on the front page than one we can only name.
    stories.sort(key=lambda s: -(s["score"] + (1.0 if s["summary"] else 0.0)))
    return stories


def brief(stories: list[dict]) -> str:
    """A short factual line for the top of the paper."""
    if not stories:
        return ""
    sources = {n for s in stories for n in s.get("sources", [])}
    return f"{len(stories)} stories from {len(sources)} sources."
