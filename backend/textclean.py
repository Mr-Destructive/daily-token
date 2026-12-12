"""Text cleanup and house style shared by the rule-based writer and the LLM validator.

Everything here is pure and must never raise on odd input: feeds send HTML
fragments, broken entities, mojibake, None, numbers and lists.
"""
from __future__ import annotations

import html
import re
import unicodedata
from html.parser import HTMLParser

# Words and phrases that mark machine-written filler. Used to reject LLM output.
BANNED_PHRASES = (
    "game-changer", "game changer", "game-changing", "delve", "delves", "tapestry",
    "landscape", "paradigm", "groundbreaking", "revolutionary", "revolutionize",
    "cutting-edge", "cutting edge", "unprecedented", "seamless", "seamlessly",
    "unlock", "unleash", "harness the power", "in today's", "ever-evolving",
    "fast-paced", "testament to", "a new era", "the future of", "it's worth noting",
    "it is worth noting", "in conclusion", "moreover", "furthermore", "navigate the",
    "realm", "transformative", "pivotal", "underscores", "showcasing", "boasts",
    "sobering", "quietly", "stark reminder", "double-edged", "crucial role",
)

_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "inc", "ltd", "co",
    "corp", "no", "fig", "approx", "dept", "est", "gen", "gov", "jan", "feb", "mar",
    "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "e.g", "i.e", "u.s",
    "u.k", "u.n", "a.i", "al",
}

_BOILERPLATE = [
    re.compile(r"\bThe post .{0,300}? appeared first on .{0,120}?\.?\s*$", re.I | re.S),
    re.compile(r"\b(Continue reading|Read more|Read the full (story|article)|Click here)\b.*$", re.I | re.S),
    re.compile(r"^arXiv:\S+\s+Announce Type:\s*\S+\s+Abstract:\s*", re.I),
    re.compile(r"\bComments\s*$"),
    re.compile(r"\s*(\[\s*(…|\.\.\.)\s*\]|\[\s*more\s*\])\s*$", re.I),
]

_WS = re.compile(r"\s+")
# Page furniture that leaks into ledes: newsletter prompts, bylines, cookie notes.
_JUNK_SENTENCE = re.compile(
    r"\b(subscribe|newsletter|sign up|log in|cookies?|notifications|all rights reserved|"
    r"click here|follow us|share this|advertisement|is (an? |the )?[\w' ]{0,40}(editor|reporter|writer|correspondent)\b|"
    r"this (article|page) is about|see here|by creating an account on github|"
    r"fuck\w*|shit\w*)\b", re.I)


def _shouting(sentence: str) -> bool:
    letters = [c for c in sentence if c.isalpha()]
    return len(letters) >= 20 and sum(c.isupper() for c in letters) / len(letters) > 0.4
_NUMBER = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
_TOKEN = re.compile(r"[a-z0-9][a-z0-9.+\-']*[a-z0-9+]|[a-z0-9]")

STOPWORDS = frozenset(
    """a an and are as at be been but by can could did do does for from had has have he her his how
    i if in into is it its just more most new not now of on or our out over own says said she so
    than that the their them then there these they this those through to too under up us very was
    we were what when where which while who why will with would you your about after again all also
    any because before being between both during each few further here only other same some such
    show hn ask tell launch via get gets got make makes made use using used one two first way ways""".split()
)


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "template", "svg", "figure", "figcaption", "iframe"}
    _BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self.skip += 1
        elif tag in self._BLOCK:
            self.parts.append(" \n ")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self.skip:
            self.skip -= 1
        elif tag in self._BLOCK:
            self.parts.append(" \n ")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def as_text(value) -> str:
    """Coerce anything a feed might hand us into a str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return " ".join(as_text(v) for v in value)
    if isinstance(value, dict):
        return as_text(value.get("value") or value.get("text") or "")
    return str(value)


def fix_mojibake(text: str) -> str:
    """Repair UTF-8 text that was decoded as Latin-1 (e.g. 'Ã©' -> 'é')."""
    if not text or not re.search(r"[ÃÂâ][\x80-\xbf€™œ“”˜]", text):
        return text
    try:
        fixed = text.encode("cp1252", errors="strict").decode("utf-8", errors="strict")
        return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        try:
            return text.encode("latin-1", errors="strict").decode("utf-8", errors="strict")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text


def strip_html(value) -> str:
    text = as_text(value)
    if not text:
        return ""
    # Feeds sometimes escape their HTML once or twice (&amp;lt;img&amp;gt;), so alternate
    # tag stripping and unescaping until the text stops changing.
    for _ in range(3):
        if "<" in text and ">" in text:
            parser = _TextExtractor()
            try:
                parser.feed(text)
                parser.close()
                text = "".join(parser.parts)
            except Exception:
                text = re.sub(r"<[^>]*>", " ", text)
        if "&" not in text:
            break
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    if re.search(r"<[a-zA-Z/][^>]*>", text):
        text = re.sub(r"<[a-zA-Z/][^>]*>", " ", text)
    return text


def normalize_space(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace(" ", " ").replace("​", "").replace("﻿", "")
    # Non-breaking and other hyphen variants (GPT\u20116.3) become a plain hyphen.
    text = re.sub("[\u2010\u2011\u2012\u2212\u00ad]", "-", text)
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    return _WS.sub(" ", text).strip()


def house_style(text: str) -> str:
    """Apply punctuation rules: no em dashes, straight spacing."""
    if not text:
        return ""
    # Em dash and spaced en dash become commas; unspaced en dash in ranges (3–5) becomes a hyphen.
    text = re.sub(r"\s*—\s*", ", ", text)
    text = re.sub(r"\s+–\s+", ", ", text)
    text = re.sub(r"(?<=\d)–(?=\d)", "-", text)
    text = text.replace("–", "-")
    text = re.sub(r",\s*,", ",", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"^,\s*", "", text)
    return text.strip()


def clean_text(value) -> str:
    """HTML fragment or plain text -> one clean line of prose."""
    text = strip_html(value)
    text = fix_mojibake(text)
    text = normalize_space(text)
    for pattern in _BOILERPLATE:
        text = pattern.sub("", text).strip()
    return text


def split_sentences(text: str) -> list[str]:
    """Split prose into sentences without breaking on abbreviations or decimals."""
    text = normalize_space(text or "")
    if not text:
        return []
    sentences: list[str] = []
    start = 0
    for match in re.finditer(r"[.!?]+[\"'”’)\]]*(?=\s+|$)", text):
        end = match.end()
        chunk = text[start:end].strip()
        before = text[start:match.start()].rstrip()
        last_word = re.split(r"\s", before)[-1].lower().strip("(\"'“‘") if before else ""
        nxt = text[end:end + 3].strip()
        is_abbrev = (
            match.group(0).startswith(".")
            and (last_word in _ABBREVIATIONS or re.fullmatch(r"[a-z]", last_word or "x") is not None
                 or re.fullmatch(r"(?:[a-z]\.)+[a-z]?", last_word or "") is not None)
        )
        lower_next = bool(nxt) and nxt[0].islower()
        if (is_abbrev or lower_next) and end < len(text):
            continue
        if chunk:
            sentences.append(chunk)
        start = end
    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def _complete(sentence: str) -> bool:
    return bool(re.search(r"[.!?][\"'”’)\]]*$", sentence))


def summarize_extract(text: str, max_chars: int = 320, max_sentences: int = 3, title: str = "") -> str:
    """Build a 1-3 sentence summary from a description or lede.

    Only whole sentences are used. A trailing fragment (publisher truncation
    with '…' or no final punctuation) is dropped. Never cuts mid-word.
    """
    text = house_style(clean_text(text))
    if not text:
        return ""
    sentences = split_sentences(text)
    # Drop a trailing fragment that the publisher cut off.
    # Drop a trailing fragment: the publisher (or an old scraper) cut it off, and we
    # cannot know how the sentence ended.
    if sentences and (sentences[-1].endswith(("…", "...")) or not _complete(sentences[-1])):
        sentences.pop()
    sentences = [x for x in sentences if not _JUNK_SENTENCE.search(x) and not _shouting(x)]
    title_tokens = content_tokens(title)
    chosen: list[str] = []
    total = 0
    for sentence in sentences:
        if len(sentence) < 12 and not chosen:
            continue
        # Skip a first sentence that just repeats the headline.
        if not chosen and title_tokens and _overlap(content_tokens(sentence), title_tokens) >= 0.85:
            continue
        if chosen and total + 1 + len(sentence) > max_chars:
            break
        if not chosen and len(sentence) > max_chars + 140:
            return ""  # a single run-on sentence is too long to quote cleanly
        chosen.append(sentence)
        total += len(sentence) + 1
        if len(chosen) >= max_sentences:
            break
    return " ".join(chosen).strip()


def _overlap(a: set, b: set) -> float:
    if not a:
        return 0.0
    return len(a & b) / len(a)


def stem(token: str) -> str:
    for suffix in ("'s", "’s"):
        if token.endswith(suffix):
            token = token[: -len(suffix)]
    if len(token) > 5 and token.endswith("ies"):
        return token[:-3] + "y"
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def content_tokens(text: str) -> set:
    text = (text or "").lower().replace("’", "'")
    return {stem(t) for t in _TOKEN.findall(text) if t not in STOPWORDS and (len(t) > 2 or any(c.isdigit() for c in t))}


def numbers_in(text: str) -> set:
    out = set()
    for raw in _NUMBER.findall(text or ""):
        value = raw.replace(",", "").rstrip(".")
        if value.endswith(".0"):
            value = value[:-2]
        if value:
            out.add(value)
    return out


_SITE_SUFFIX = re.compile(r"\s+[|]\s+[^|]{2,40}$")
_HN_PREFIX = re.compile(r"^(show|ask|tell|launch)\s+hn\s*[:\-–—]\s*", re.I)
_TAGS = re.compile(r"\s*\[(pdf|video|audio|slides|paper)\]\s*", re.I)


def clean_headline(value) -> tuple[str, str]:
    """Return (headline, kicker). Keeps the source's words; removes noise."""
    text = clean_text(value)
    kicker = ""
    m = _HN_PREFIX.match(text)
    if m:
        kicker = m.group(1).title() + " HN"
        text = text[m.end():]
    tags = _TAGS.findall(text)
    if tags:
        kicker = kicker or tags[0].upper()
        text = _TAGS.sub(" ", text)
    text = _SITE_SUFFIX.sub("", text)
    text = re.sub(r"\s+[–—]\s+", ": ", text)
    text = house_style(text)
    text = normalize_space(text).strip(" .:;,-")
    if len(text) > 140:
        cut = text[:140].rsplit(" ", 1)[0]
        text = cut.rstrip(" ,;:-")
    return text, kicker


def slop_problems(text: str) -> list[str]:
    """Return style violations found in generated text (empty list = clean)."""
    problems = []
    lower = (text or "").lower()
    if "—" in text or " – " in text:
        problems.append("em dash")
    for sentence in split_sentences(text or "") or [text or ""]:
        if _JUNK_SENTENCE.search(sentence):
            problems.append("boilerplate or profanity")
            break
        if _shouting(sentence):
            problems.append("shouting")
            break
    for phrase in BANNED_PHRASES:
        if re.search(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])", lower):
            problems.append(f"banned phrase: {phrase}")
    return problems
