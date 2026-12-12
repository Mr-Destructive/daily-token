"""AI-first story writer with provider discovery, health tracking and validation.

How a run works:
  1. Load providers from llm_providers.json; keep those whose key env var is set.
  2. Ask each provider's /models catalog which models it serves now (free ones
     only for OpenRouter). If a catalog cannot be read, use its static list.
  3. Order candidates by their recorded health (output/llm_health.json):
     successes first, failures sink, models in cooldown are skipped. Providers
     are interleaved so one provider cannot use up the whole budget.
  4. Send stories in small batches. Validate every result; a rejected story is
     retried once on the next candidate, then keeps its rule-based text.
  5. Record what happened (success, 429, 401, timeout, garbage, rejected
     output) back into the health file with exponential cooldowns.

The rule-based text in edition.py is always computed first, so a total LLM
outage only changes who wrote the words, never whether the paper exists.
"""
from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from textclean import (clean_text, content_tokens, house_style, numbers_in, slop_problems,
                       split_sentences)

REGISTRY_PATH = Path(__file__).with_name("llm_providers.json")

EXCLUDE_MODELS = re.compile(
    r"embed|whisper|tts|speech|audio|transcri|image|imagen|dall|sora|veo|lyria|vision-only|guard|"
    r"moderation|rerank|ocr|realtime|search|computer-use|deep-research|clip|safety|bge|e5-|"
    r"native-audio|live|preview-tts|aqa|codestral|devstral|coder|thinking|reasoner|reasoning|\bo1\b|\bo3\b|r1\b",
    re.I,
)

SYSTEM_PROMPT = (
    "You write the news briefs for a daily AI newspaper read by engineers. "
    "Use only facts stated in the source text. Write plain, specific English: who did what, "
    "with the numbers the source gives. No opinions, no hype, no predictions, no filler. "
    "Never use em dashes. Never use these words: game-changer, delve, landscape, groundbreaking, "
    "revolutionary, unprecedented, seamless, unlock, transformative, pivotal, underscores."
)

USER_TEMPLATE = """For each item below, write:
- "headline": at most 14 words. Say who did what. If the source title is already clear and specific, keep it.
- "summary": 1 or 2 sentences, at most 55 words, stating the concrete facts from the source text.
Do not add any name, number or claim that is not in the source text. If the source text says too little, return the source title as the headline and an empty summary.

Return only JSON in this shape: {{"items": [{{"id": "...", "headline": "...", "summary": "..."}}]}}

ITEMS:
{items}"""


# ---------------------------------------------------------------------------
# Validation: poor output is a failure, not a result.
# ---------------------------------------------------------------------------
_ALLOWED_CAPS = {"ai", "api", "apis", "llm", "llms", "gpu", "gpus", "cpu", "us", "u.s", "eu", "uk", "ceo", "cto",
                 "it", "a", "i", "the", "in", "on", "an", "and", "for", "its", "new", "open", "how", "why", "what"}
_REFUSAL = re.compile(r"\b(i can(no|')t|i am unable|i'm unable|as an ai|i'm sorry|i apologi[sz]e|no information|"
                      r"not enough information|cannot (provide|determine)|insufficient)\b", re.I)


def _proper_nouns(text: str) -> set:
    names = set()
    for sentence in split_sentences(text) or [text]:
        words = re.findall(r"[A-Za-z][\w.\-+']*", sentence)
        for idx, word in enumerate(words):
            if idx == 0:
                continue
            if word[0].isupper() and word.lower().strip(".'") not in _ALLOWED_CAPS:
                names.add(word.lower().strip(".'").replace("'s", ""))
    return names


def validate(story: dict, out: dict) -> tuple[bool, str]:
    """Check one LLM result against its source. Returns (ok, reason)."""
    if not isinstance(out, dict):
        return False, "not an object"
    headline = house_style(clean_text(out.get("headline", "")))
    summary = house_style(clean_text(out.get("summary", "")))
    raw = f"{out.get('headline', '')} {out.get('summary', '')}"
    if not headline:
        return False, "empty headline"
    if not 12 <= len(headline) <= 120:
        return False, f"headline length {len(headline)}"
    if summary:
        if not 40 <= len(summary) <= 400:
            return False, f"summary length {len(summary)}"
        if len(split_sentences(summary)) > 3:
            return False, "too many sentences"
        if not re.search(r"[.!?][\"'”’)]?$", summary):
            return False, "summary not a complete sentence"
    if _REFUSAL.search(raw):
        return False, "refusal"
    problems = slop_problems(str(raw))
    if problems:
        return False, problems[0]
    source = f"{story.get('source_title', '')} {story.get('headline', '')} {story.get('source_text', '')}"
    src_tokens = content_tokens(source)
    out_tokens = content_tokens(f"{headline} {summary}")
    if out_tokens:
        overlap = len(out_tokens & src_tokens) / len(out_tokens)
        if overlap < 0.45:
            return False, f"off-topic (overlap {overlap:.2f})"
    if not content_tokens(headline) & content_tokens(f"{story.get('source_title', '')} {story.get('source_text', '')}"):
        return False, "headline unrelated to source"
    extra_numbers = numbers_in(f"{headline} {summary}") - numbers_in(source)
    if extra_numbers:
        return False, f"numbers not in source: {sorted(extra_numbers)[:3]}"
    src_lower = source.lower()
    extra_names = {n for n in _proper_nouns(f"{headline}. {summary}") if n not in src_lower}
    if extra_names:
        return False, f"names not in source: {sorted(extra_names)[:3]}"
    return True, "ok"


def parse_reply(text: str) -> dict:
    """Pull {id: {headline, summary}} out of a model reply. Tolerates code fences and prose."""
    if not isinstance(text, str) or not text.strip():
        return {}
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"```(?:json)?", "", text)
    data = None
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                data = json.loads(text[start:end + 1])
                break
            except ValueError:
                continue
    if isinstance(data, dict):
        data = data.get("items", [data] if "headline" in data else [])
    result = {}
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get("id") is not None:
            result[str(item["id"])] = item
    return result


# ---------------------------------------------------------------------------
# Health state
# ---------------------------------------------------------------------------
COOLDOWN = {  # kind: (base seconds, cap seconds)
    "rate_limit": (1800, 6 * 3600),
    "auth": (24 * 3600, 24 * 3600),
    "not_found": (3 * 86400, 7 * 86400),
    "timeout": (3600, 7 * 86400),
    "server": (3600, 7 * 86400),
    "network": (1800, 86400),
    "garbage": (2 * 3600, 7 * 86400),
    "poor": (2 * 3600, 7 * 86400),
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


class Health:
    def __init__(self, path: Path | None, now: datetime | None = None):
        self.path = path
        self.now = now or datetime.now(timezone.utc)
        self.data = {"models": {}, "providers": {}}
        if path and path.exists():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    self.data["models"] = dict(loaded.get("models") or {})
                    self.data["providers"] = dict(loaded.get("providers") or {})
            except Exception:
                pass
        self.events: list[str] = []

    def model(self, key: str) -> dict:
        return self.data["models"].setdefault(key, {
            "successes": 0, "failures": 0, "consecutive_failures": 0, "rejected": 0,
            "latency_ms": None, "last_success": None, "last_failure": None,
            "last_error": "", "cooldown_until": None, "last_seen": None,
        })

    def provider(self, name: str) -> dict:
        return self.data["providers"].setdefault(name, {"cooldown_until": None, "last_error": "", "catalog_models": 0, "catalog_at": None})

    def in_cooldown(self, entry: dict) -> bool:
        until = entry.get("cooldown_until")
        if not until:
            return False
        try:
            return datetime.fromisoformat(until) > self.now
        except ValueError:
            return False

    def score(self, key: str) -> float:
        m = self.data["models"].get(key)
        if not m:
            return 0.5
        return (m["successes"] + 1) / (m["successes"] + m["failures"] + m["rejected"] + 2)

    def on_probation(self, key: str) -> bool:
        m = self.data["models"].get(key)
        return bool(m and m.get("consecutive_failures"))

    def success(self, key: str, latency_ms: float, accepted: int, rejected: int):
        m = self.model(key)
        m["successes"] += accepted
        m["rejected"] += rejected
        m["consecutive_failures"] = 0
        m["cooldown_until"] = None
        m["last_success"] = _iso(self.now)
        m["latency_ms"] = round(latency_ms if m["latency_ms"] is None else 0.7 * m["latency_ms"] + 0.3 * latency_ms)
        self.events.append(f"{key}: ok ({accepted} accepted, {rejected} rejected, {latency_ms:.0f} ms)")

    def failure(self, key: str, kind: str, detail: str, rejected: int = 0, provider: str | None = None):
        m = self.model(key)
        m["failures"] += 1
        m["rejected"] += rejected
        m["consecutive_failures"] += 1
        m["last_failure"] = _iso(self.now)
        m["last_error"] = f"{kind}: {detail}"[:200]
        base, cap = COOLDOWN.get(kind, (3600, 7 * 86400))
        seconds = min(cap, base * 2 ** (m["consecutive_failures"] - 1))
        m["cooldown_until"] = _iso(self.now + timedelta(seconds=seconds))
        if kind == "auth" and provider:
            p = self.provider(provider)
            p["cooldown_until"] = m["cooldown_until"]
            p["last_error"] = m["last_error"]
        self.events.append(f"{key}: {kind} ({detail[:80]}) -> cooldown {seconds // 60} min")

    def prune(self, keep_days: int = 30):
        cutoff = self.now - timedelta(days=keep_days)
        for key in list(self.data["models"]):
            seen = self.data["models"][key].get("last_seen")
            try:
                if not seen or datetime.fromisoformat(seen) < cutoff:
                    del self.data["models"][key]
            except ValueError:
                del self.data["models"][key]

    def save(self):
        if self.path:
            self.prune()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=1, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Transport (replaceable in tests)
# ---------------------------------------------------------------------------
class CallError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


def http_json(method: str, url: str, headers: dict, payload: dict | None, timeout: float):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "User-Agent": "DailyTokenBot/2.0", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4_000_000)
    except urllib.error.HTTPError as err:
        code = err.code
        kind = ("rate_limit" if code == 429 else "auth" if code in (401, 402, 403) else
                "not_found" if code in (400, 404, 410, 422) else "server")
        detail = ""
        try:
            detail = err.read(300).decode("utf-8", "replace")
        except Exception:
            pass
        raise CallError(kind, f"HTTP {code} {detail}".strip())
    except (socket.timeout, TimeoutError):
        raise CallError("timeout", f"no reply in {timeout}s")
    except urllib.error.URLError as err:
        if isinstance(err.reason, (socket.timeout, TimeoutError)):
            raise CallError("timeout", f"no reply in {timeout}s")
        raise CallError("network", str(err.reason)[:120])
    except Exception as err:
        raise CallError("network", f"{type(err).__name__}: {err}"[:120])
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        raise CallError("garbage", "response is not JSON")


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def load_registry(path: Path = REGISTRY_PATH) -> list[dict]:
    try:
        return json.loads(path.read_text()).get("providers", [])
    except Exception as err:
        print(f"   LLM registry unreadable ({err}); AI disabled for this run")
        return []


def enabled_providers(registry: list[dict], env=os.environ) -> list[dict]:
    out = []
    for p in registry:
        key = env.get(p.get("key_env", ""), "").strip()
        base = p.get("base_url") or env.get(p.get("base_url_env", ""), "").strip()
        if key and base:
            out.append({**p, "api_key": key, "base_url": base.rstrip("/"),
                        "pinned_model": env.get(p.get("model_env", ""), "").strip()})
    return out


def read_catalog(provider: dict, payload) -> list[str]:
    kind = provider.get("catalog", "openai")
    rows = payload.get("data", payload.get("models", [])) if isinstance(payload, dict) else payload
    models = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("id") or row.get("name") or "")
        prefix = provider.get("strip_prefix")
        if prefix and mid.startswith(prefix):
            mid = mid[len(prefix):]
        if not mid:
            continue
        if kind == "openrouter":
            pricing = row.get("pricing") or {}
            free = mid.endswith(":free") or (str(pricing.get("prompt")) in ("0", "0.0") and str(pricing.get("completion")) in ("0", "0.0"))
            if not free or (row.get("context_length") or 8192) < 8192:
                continue
        if kind == "github":
            outputs = row.get("supported_output_modalities") or ["text"]
            if "text" not in outputs or row.get("rate_limit_tier") not in (None, "low", "high"):
                continue
        if EXCLUDE_MODELS.search(mid):
            continue
        models.append(mid)
    return models


def rank_models(provider: dict, models: list[str]) -> list[str]:
    prefer = [re.compile(p, re.I) for p in provider.get("prefer", [])]

    def size(mid):
        # Unknown new models: bigger usually writes better; tiny models (<7B) go last.
        m = re.findall(r"(\d+(?:\.\d+)?)b\b", mid.lower())
        return float(m[-1]) if m else 30.0

    def key(mid):
        for idx, pat in enumerate(prefer):
            if pat.search(mid):
                return (idx, 0.0, mid)
        b = size(mid)
        return (len(prefer), -(b if b >= 7 else b - 1000), mid)
    ordered = sorted(dict.fromkeys(models), key=key)
    pinned = provider.get("pinned_model")
    if pinned:
        ordered = [pinned] + [m for m in ordered if m != pinned]
    return ordered


def discover(providers: list[dict], health: Health, transport=http_json, timeout: float = 10) -> list[dict]:
    """Return candidate dicts {provider, model, key} in the order they should be tried."""
    def fetch(p):
        url = p.get("models_url") or f"{p['base_url']}/models"
        try:
            payload = transport("GET", url, {"Authorization": f"Bearer {p['api_key']}", **p.get("headers", {})}, None, timeout)
            return p, read_catalog(p, payload), ""
        except CallError as err:
            return p, None, f"{err.kind}: {err.detail}"[:160]
        except Exception as err:
            return p, None, f"{type(err).__name__}: {err}"[:160]

    per_provider: list[tuple[dict, list[str]]] = []
    with ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
        for p, models, error in pool.map(fetch, providers):
            pstate = health.provider(p["name"])
            if models is None and error.startswith("auth"):
                # The key itself is rejected: no point trying any model today.
                pstate["cooldown_until"] = _iso(health.now + timedelta(hours=24))
                pstate["last_error"] = f"catalog: {error}"
                health.events.append(f"{p['name']}: key rejected by catalog ({error[:60]}); provider skipped for 24h")
                continue
            if models is None:
                # Catalog down: fall back to the static list plus models that worked recently.
                known = [k.split("|", 1)[1] for k, v in health.data["models"].items()
                         if k.startswith(p["name"] + "|") and v.get("last_success")]
                models = list(p.get("static_models", [])) + known
                pstate["last_error"] = f"catalog: {error}"
                health.events.append(f"{p['name']}: catalog unavailable ({error}); using {len(models)} known models")
            else:
                pstate["catalog_models"] = len(models)
                pstate["catalog_at"] = _iso(health.now)
                if not models:
                    health.events.append(f"{p['name']}: catalog lists no usable models")
            if health.in_cooldown(pstate):
                health.events.append(f"{p['name']}: provider in cooldown until {pstate['cooldown_until']}")
                continue
            ranked = []
            for mid in rank_models(p, models)[: int(p.get("max_models", 4)) + 6]:
                key = f"{p['name']}|{mid}"
                health.model(key)["last_seen"] = _iso(health.now)
                if health.in_cooldown(health.model(key)):
                    continue
                ranked.append({"provider": p, "model": mid, "key": key})
            ranked.sort(key=lambda c: -health.score(c["key"]))  # stable: keeps preference order on ties
            per_provider.append((p, ranked[: int(p.get("max_models", 4))]))

    # Interleave providers, best provider first, so one provider cannot take the whole budget.
    per_provider.sort(key=lambda pr: -max([health.score(c["key"]) for c in pr[1]] or [0]))
    ordered, depth = [], max([len(r) for _, r in per_provider] or [0])
    for i in range(depth):
        for _, ranked in per_provider:
            if i < len(ranked):
                ordered.append(ranked[i])
    return ordered


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
def _chat(candidate: dict, stories: list[tuple[str, dict]], transport, timeout: float) -> tuple[str, float]:
    p = candidate["provider"]
    lines = []
    for sid, s in stories:
        lines.append(json.dumps({"id": sid, "source": (s.get("sources") or [""])[0],
                                 "source_title": s.get("source_title") or s.get("headline", ""),
                                 "source_text": (s.get("source_text") or "")[:900]}, ensure_ascii=False))
    payload = {
        "model": candidate["model"],
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": USER_TEMPLATE.format(items="\n".join(lines))}],
        "temperature": 0.2,
        "max_tokens": 220 * len(stories) + 200,
    }
    started = time.monotonic()
    reply = transport("POST", f"{p['base_url']}/chat/completions",
                      {"Authorization": f"Bearer {p['api_key']}", **p.get("headers", {})}, payload, timeout)
    latency = (time.monotonic() - started) * 1000
    try:
        message = reply["choices"][0]["message"]
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    except (KeyError, IndexError, TypeError, AttributeError):
        raise CallError("garbage", "no choices in reply")
    return str(content), latency


def _probe_demoted(candidates, stories, health, transport, report, max_calls, deadline, call_timeout, log, limit=2):
    """Give up to `limit` demoted models whose cooldown has ended one cheap single-story call.

    Their output is only validated, not used: this keeps their health current so a
    recovered model is ready the day the current favourite fails.
    """
    sample = next(((str(i), s) for i, s in enumerate(stories) if len(s.get("source_text") or "") >= 80), None)
    if not sample:
        return
    probed = 0
    for cand in candidates:
        if probed >= limit or report["calls"] >= max_calls + limit or time.monotonic() > deadline:
            break
        if not health.on_probation(cand["key"]) or health.in_cooldown(health.model(cand["key"])):
            continue
        probed += 1
        report["calls"] += 1
        try:
            text, latency = _chat(cand, [sample], transport, min(call_timeout, 20))
        except CallError as err:
            health.failure(cand["key"], err.kind, f"probe: {err.detail}", provider=cand["provider"]["name"])
            continue
        ok, reason = validate(sample[1], parse_reply(text).get(sample[0]))
        if ok:
            health.success(cand["key"], latency, 1, 0)
            log(f"   AI: probe of {cand['key']} passed; it is healthy again")
        else:
            health.failure(cand["key"], "poor", f"probe: {reason}", rejected=1)


def write_with_ai(stories: list[dict], health: Health, providers: list[dict] | None = None,
                  transport=http_json, max_calls: int = 14, run_seconds: float = 240,
                  call_timeout: float = 45, log=print) -> dict:
    """Rewrite headline/summary of stories in place where an LLM gives a valid result.

    Returns a report dict. Never raises.
    """
    report = {"candidates": [], "calls": 0, "by_model": {}, "rules": 0, "rejections": [], "events": health.events}
    try:
        providers = enabled_providers(load_registry()) if providers is None else providers
        if not providers:
            log("   AI: no provider keys configured; every story uses the rule-based text")
            report["rules"] = len(stories)
            return report
        candidates = discover(providers, health, transport=transport)
        report["candidates"] = [c["key"] for c in candidates]
        log(f"   AI: {len(candidates)} candidate models: " + ", ".join(report["candidates"][:8]))

        # Only stories with real source text are worth sending; a title alone invites invention.
        pending = [(str(i), s) for i, s in enumerate(stories) if len(s.get("source_text") or "") >= 80]
        attempts = {sid: 0 for sid, _ in pending}
        deadline = time.monotonic() + run_seconds
        for cand in candidates:
            if not pending or report["calls"] >= max_calls or time.monotonic() > deadline:
                break
            size = 1 if health.on_probation(cand["key"]) else int(cand["provider"].get("batch", 5))
            carry = []  # stories this model wrote badly: retried once on the *next* candidate
            while pending and report["calls"] < max_calls and time.monotonic() < deadline:
                batch, pending = pending[:size], pending[size:]
                report["calls"] += 1
                try:
                    text, latency = _chat(cand, batch, transport, min(call_timeout, max(5, deadline - time.monotonic())))
                except CallError as err:
                    health.failure(cand["key"], err.kind, err.detail, provider=cand["provider"]["name"])
                    log(f"   AI: {cand['key']} failed: {err.kind} {err.detail[:80]}")
                    pending = batch + pending
                    break
                results = parse_reply(text)
                if not results:
                    health.failure(cand["key"], "garbage", "reply had no parsable items")
                    log(f"   AI: {cand['key']} returned unparsable output")
                    pending = batch + pending
                    break
                accepted, rejected = 0, 0
                for sid, story in batch:
                    ok, reason = validate(story, results.get(sid))
                    if ok:
                        out = results[sid]
                        story["headline"] = house_style(clean_text(out["headline"])).rstrip(".")
                        new_summary = house_style(clean_text(out.get("summary", "")))
                        if new_summary or not story.get("summary"):
                            story["summary"] = new_summary
                        story["written_by"] = f"{cand['provider']['name']}/{cand['model']}"
                        accepted += 1
                    else:
                        rejected += 1
                        attempts[sid] += 1
                        report["rejections"].append(f"{cand['key']} story {sid}: {reason}")
                        if attempts[sid] < 2:
                            carry.append((sid, story))
                if accepted == 0 or rejected > accepted:
                    health.failure(cand["key"], "poor", f"{rejected}/{len(batch)} results rejected", rejected=rejected)
                    log(f"   AI: {cand['key']} output rejected ({rejected}/{len(batch)}); moving on")
                    break
                health.success(cand["key"], latency, accepted, rejected)
                if size == 1:  # probation passed
                    size = int(cand["provider"].get("batch", 5))
            pending = carry + pending
        _probe_demoted(candidates, stories, health, transport, report, max_calls, deadline, call_timeout, log)
    except Exception as err:  # the paper must never depend on this module behaving
        log(f"   AI: unexpected error, keeping rule-based text: {type(err).__name__}: {err}")
    for s in stories:
        if s.get("written_by", "rules") == "rules":
            report["rules"] += 1
        else:
            report["by_model"][s["written_by"]] = report["by_model"].get(s["written_by"], 0) + 1
    return report
