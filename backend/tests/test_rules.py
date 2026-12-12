"""Rule-based path: text cleanup, dedupe/cluster, sections, ranking, gate. No network."""
import json
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import edition as ed  # noqa: E402
import main  # noqa: E402
import sources  # noqa: E402
from textclean import (clean_headline, clean_text, house_style, slop_problems,  # noqa: E402
                       split_sentences, summarize_extract)

NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "raw_2026-12-11.json"


def item(title, url, source="techcrunch_ai", desc="", hours_ago=2, **kw):
    base = {"title": title, "url": url, "source": source, "source_name": source, "weight": 2.0,
            "ai_scoped": True, "kind": "feed", "description": desc,
            "published": (NOW - timedelta(hours=hours_ago)).isoformat()}
    base.update(kw)
    return base


class TextCleanTests(unittest.TestCase):
    def test_strips_html_entities_and_double_escaping(self):
        self.assertEqual(clean_text("<p>OpenAI&#8217;s <b>new</b> model</p>"), "OpenAI’s new model")
        self.assertEqual(clean_text("&lt;img src=&quot;x.png&quot;&gt;Hello &amp;amp; bye"), "Hello & bye")
        self.assertEqual(clean_text("<script>alert(1)</script>Real text"), "Real text")

    def test_removes_feed_boilerplate(self):
        self.assertEqual(clean_text("Big news. The post Big news appeared first on Example."), "Big news.")
        self.assertEqual(clean_text("arXiv:2612.1v1 Announce Type: new Abstract: We study X."), "We study X.")

    def test_repairs_mojibake(self):
        self.assertEqual(clean_text("Itâ€™s here"), "It’s here")

    def test_sentence_split_respects_abbreviations_and_decimals(self):
        s = split_sentences("The U.S. government paid $2.5 billion. Dr. Smith agreed. It shipped v1.2 today.")
        self.assertEqual(len(s), 3)
        self.assertTrue(s[0].endswith("billion."))

    def test_summary_never_cuts_mid_sentence(self):
        text = "Mozilla found 146 bugs in three weeks. Engineers review every fix before release. The rest of this sente"
        out = summarize_extract(text)
        self.assertEqual(out, "Mozilla found 146 bugs in three weeks. Engineers review every fix before release.")

    def test_truncated_single_fragment_is_dropped(self):
        self.assertEqual(summarize_extract("U.S. officials are exploring options for some of the most sough"), "")
        self.assertEqual(summarize_extract("A complete thought that the publisher cut off with an ellipsis…"), "")

    def test_summary_length_and_sentence_cap(self):
        text = " ".join(f"Sentence number {i} has a few words in it." for i in range(10))
        out = summarize_extract(text, max_chars=200)
        self.assertLessEqual(len(out), 200)
        self.assertLessEqual(len(split_sentences(out)), 3)

    def test_summary_skips_sentence_that_repeats_title(self):
        out = summarize_extract("Google releases Gemini 9. The model scores 91 on MMLU.", title="Google releases Gemini 9")
        self.assertEqual(out, "The model scores 91 on MMLU.")

    def test_no_em_dashes(self):
        self.assertEqual(house_style("It works — mostly — fine"), "It works, mostly, fine")
        self.assertEqual(house_style("pages 3–5"), "pages 3-5")
        self.assertNotIn("—", summarize_extract("A model — the biggest yet — shipped today."))

    def test_headline_cleanup(self):
        self.assertEqual(clean_headline("Show HN: Hob – an on-device assistant"), ("Hob: an on-device assistant", "Show HN"))
        self.assertEqual(clean_headline("The Exponential Time Hypothesis Is False [pdf]")[0], "The Exponential Time Hypothesis Is False")
        self.assertEqual(clean_headline("Big story | The Verge")[0], "Big story")

    def test_slop_detector(self):
        self.assertTrue(slop_problems("A game-changer that will delve into the landscape"))
        self.assertTrue(slop_problems("Fast — and cheap"))
        self.assertEqual(slop_problems("Mozilla found 146 bugs."), [])


class FuzzTests(unittest.TestCase):
    """Odd and malformed feed items must never raise."""

    def test_malformed_items(self):
        junk = [None, 42, "string", [], {}, {"title": None}, {"title": 5, "url": 7},
                {"title": "x" * 10000, "url": "http://a.b/" + "y" * 5000, "published": "not a date"},
                {"title": "<<<>>>&&&;;", "url": "https://e.com", "published": NOW.isoformat()},
                {"title": "AI model ships", "url": "javascript:alert(1)", "published": NOW.isoformat()},
                {"title": "AI model \x00\x01 ships", "url": "https://e.com/x", "published": 1797000000,
                 "description": {"value": "<p>nested</p>"}, "weight": "heavy", "hn_points": "lots"},
                {"title": "GPT \ud800 broken surrogate", "url": "https://e.com/y", "published": NOW.isoformat()}]
        clusters = ed.select_clusters(junk, NOW)
        ed.build_stories(clusters, NOW)
        sources.normalize_legacy(junk)
        sources.normalize_legacy({"not": "a list"})

    def test_random_bytes_through_cleaners(self):
        rng = random.Random(7)
        alphabet = "<>&;#/\"' \n\tabcXYZ—–…é€​\x00.!?$0123456789"
        for _ in range(400):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 300)))
            clean_text(s)
            summarize_extract(s)
            clean_headline(s)
            split_sentences(s)
            ed.normalize_url(s)
            ed.parse_time(s)

    def test_feed_parser_on_garbage(self):
        feed = sources.FEEDS[0]
        self.assertEqual(sources.parse_feed(feed, b"\x89PNG not xml at all"), [])
        rss = (b"<?xml version='1.0'?><rss><channel><item><title>OpenAI ships a model</title>"
               b"<link>https://openai.com/x</link><description>&lt;p&gt;It is fast.&lt;/p&gt;</description>"
               b"<pubDate>Thu, 10 Dec 2026 15:00:00 GMT</pubDate></item><item><title></title></item>"
               b"<item><link>broken")
        items = sources.parse_feed(feed, rss)
        self.assertEqual(items[0]["description"], "It is fast.")
        self.assertTrue(items[0]["published"].startswith("2026-12-10T15:00"))


class SelectionTests(unittest.TestCase):
    def test_same_url_and_same_story_are_clustered(self):
        items = [
            item("OpenAI releases GPT-7 with 2M token context", "https://openai.com/gpt-7?utm_source=x", "openai"),
            item("OpenAI's GPT-7 is here", "https://www.theverge.com/gpt-7", "verge_ai"),
            item("GPT-7 released", "https://openai.com/gpt-7", "hackernews", kind="hn", hn_points=900,
                 hn_comments=300, hn_url="https://news.ycombinator.com/item?id=1"),
            item("Nvidia earnings beat estimates", "https://techcrunch.com/nvidia", "techcrunch_ai"),
        ]
        clusters = ed.select_clusters(items, NOW)
        self.assertEqual(len(clusters), 2)
        stories = ed.build_stories(clusters, NOW)
        gpt = next(s for s in stories if "GPT-7" in s["headline"])
        self.assertEqual(len(gpt["sources"]), 3)
        self.assertEqual(gpt["hn_points"], 900)
        self.assertGreater(gpt["score"], next(s for s in stories if "Nvidia" in s["headline"])["score"])

    def test_reworded_duplicate_is_clustered(self):
        a = item("Police are using AI to pull over drivers for 'suspicious' behavior", "https://a.com/1", "hackernews")
        b = item('Police Are Pulling People over Because AI Deems Their Driving "Suspicious"', "https://b.com/2", "hackernews")
        self.assertEqual(len(ed.select_clusters([a, b], NOW)), 1)

    def test_generic_site_description_and_page_furniture_are_not_used(self):
        generic = item("Expanding our partnership with GSA to bring Claude to all levels of government", "https://a.com/gsa",
                       desc="Anthropic is an AI safety and research company that's working to build reliable systems.",
                       description_from="article")
        story = ed.build_stories(ed.select_clusters([generic], NOW), NOW)[0]
        self.assertEqual(story["summary"], "")
        self.assertEqual(summarize_extract("Wikipedia editors removed 4,000 AI-written articles. "
                                           "Subscribe to the Free Future Newsletter for updates."),
                         "Wikipedia editors removed 4,000 AI-written articles.")

    def test_nonbreaking_hyphen_titles_cluster(self):
        a = item("Introducing GPT\u20116.3 Astra", "https://openai.com/astra", "openai")
        b = item("OpenAI says GPT-6.3 Astra now natively understands video", "https://verge.com/astra", "verge_ai")
        self.assertEqual(len(ed.select_clusters([a, b], NOW)), 1)

    def test_ask_hn_and_shouting_are_dropped(self):
        ask = item("Technical books for learning AI?", "https://news.ycombinator.com/item?id=5", "hackernews", kind="hn")
        self.assertEqual(ed.select_clusters([ask], NOW), [])
        self.assertEqual(summarize_extract("WAKE UP: THE HOUSE IS MOVING TWO BILLS TO CRUSH OPEN MODELS RIGHT NOW!"), "")
        self.assertEqual(summarize_extract("Contribute to QwenLM/Qwen-SVG development by creating an account on GitHub."), "")

    def test_hacker_news_fills_at_most_half(self):
        hn = [item(f"Distinct LLM topic number {i} {'abcdefghijklmnopqrstuvwxyz'[i % 26] * 3}", f"https://site{i}.com/x",
                   "hackernews", kind="hn", hn_points=500, desc="A full sentence about it.") for i in range(40)]
        feeds = [item(f"Feed agent story {i} {'zyxwvutsrqponmlkjihgfedcba'[i % 26] * 4}", f"https://f{i}.com/y",
                      f"feed{i}", desc="Another full sentence.") for i in range(30)]
        for f in feeds:
            f["source_name"] = f["source"]
        stories = ed.build_stories(ed.select_clusters(hn + feeds, NOW), NOW)
        self.assertLessEqual(sum(s["sources"] == ["Hacker News"] for s in stories), 18)

    def test_different_stories_stay_apart(self):
        a = item("Jensen Huang had another bad day in Congress", "https://a.com/1")
        b = item("Here is Jensen Huang's plan to stop Nvidia chip diversion", "https://a.com/2")
        self.assertEqual(len(ed.select_clusters([a, b], NOW)), 2)

    def test_old_offtopic_and_seen_items_are_dropped(self):
        items = [
            item("AI lab ships a model", "https://x.com/old", hours_ago=100),
            item("How to bake bread", "https://x.com/bread", ai_scoped=False),
            item("Said the maintainer of a Linux distro", "https://x.com/said", ai_scoped=False),
            item("New LLM benchmark from Stanford", "https://x.com/seen"),
            item("New LLM agent framework released", "https://x.com/fresh"),
        ]
        prev = [{"url": "https://x.com/seen", "headline": "whatever"}]
        clusters = ed.select_clusters(items, NOW, previous_stories=prev)
        urls = [c[0]["url"] for c in clusters]
        self.assertEqual(urls, ["https://x.com/fresh"])

    def test_sections(self):
        cases = {
            "EU regulators open probe into OpenAI data practices": "policy",
            "Anthropic raises $5 billion at a $300B valuation": "business",
            "Google launches Gemini 4 Flash": "releases",
            "Nvidia unveils new GPU for data centers": "releases",
            "TSMC expands chip capacity for AI demand": "infra",
            "Researchers find LLMs memorize benchmark answers": "research",
            "Writing a tiny agent in 200 lines of Python": "practice",
        }
        for title, want in cases.items():
            self.assertEqual(ed.assign_section({"title": title}), want, title)
        self.assertEqual(ed.assign_section({"title": "Anything", "source": "arxiv_ai"}), "research")

    def test_per_source_cap(self):
        items = [item(f"AWS tutorial number {i} on Bedrock agents", f"https://aws.com/{i}", "aws_ai") for i in range(10)]
        stories = ed.build_stories(ed.select_clusters(items, NOW), NOW)
        self.assertLessEqual(len(stories), 4)

    def test_fixture_produces_a_paper_with_no_network(self):
        raw = sources.normalize_legacy(json.loads(FIXTURE.read_text()))
        now = datetime(2026, 12, 11, 19, tzinfo=timezone.utc)
        stories = ed.build_stories(ed.select_clusters(raw, now), now)
        ok, reason = main.check_gate(stories)
        self.assertTrue(ok, reason)
        self.assertTrue(stories[0]["summary"], "lead story should have a summary")
        for s in stories:
            self.assertNotIn("—", s["summary"] + s["headline"])
            self.assertNotIn("<", s["summary"])
            if s["summary"]:
                self.assertRegex(s["summary"], r"[.!?][\"'”’)]?$")


class GateTests(unittest.TestCase):
    def story(self, i, source, summary="A sentence."):
        return {"headline": f"h{i}", "sources": [source], "summary": summary}

    def test_empty_edition_is_refused(self):
        self.assertFalse(main.check_gate([])[0])

    def test_too_few_sources_is_refused(self):
        stories = [self.story(i, "Hacker News") for i in range(20)]
        ok, reason = main.check_gate(stories)
        self.assertFalse(ok)
        self.assertIn("sources", reason)

    def test_mostly_blank_summaries_refused(self):
        stories = [self.story(i, f"s{i % 5}", summary="") for i in range(20)]
        self.assertFalse(main.check_gate(stories)[0])

    def test_healthy_edition_passes(self):
        stories = [self.story(i, f"s{i % 5}") for i in range(12)]
        self.assertTrue(main.check_gate(stories)[0])


if __name__ == "__main__":
    unittest.main()
