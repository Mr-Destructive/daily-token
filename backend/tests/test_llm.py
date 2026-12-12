"""AI routing: discovery, validation, health state and fallback, with a fake provider registry."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import llm  # noqa: E402

T0 = datetime(2026, 12, 12, 3, tzinfo=timezone.utc)


def story(i):
    return {
        "headline": f"Acme releases Model{i} with 128K context",
        "source_title": f"Acme releases Model{i} with 128K context",
        "source_text": (f"Acme released Model{i}, an open-weight model with a 128K token context window. "
                        f"It is available on Hugging Face under an Apache 2.0 license. Acme says it beats its previous model on coding tests."),
        "summary": f"Acme released Model{i}, an open-weight model with a 128K token context window.",
        "sources": ["Acme"], "written_by": "rules",
    }


def good_reply(payload):
    items = []
    for line in payload["messages"][1]["content"].split("ITEMS:\n", 1)[1].splitlines():
        src = json.loads(line)
        items.append({"id": src["id"], "headline": src["source_title"],
                      "summary": "Acme released an open-weight model with a 128K token context window, available on Hugging Face."})
    return {"choices": [{"message": {"content": "```json\n" + json.dumps({"items": items}) + "\n```"}}]}


def offtopic_reply(payload):
    ids = [json.loads(l)["id"] for l in payload["messages"][1]["content"].split("ITEMS:\n", 1)[1].splitlines()]
    return {"choices": [{"message": {"content": json.dumps({"items": [
        {"id": i, "headline": "Weather turns cold across Europe this weekend",
         "summary": "Forecasters expect snow in several capitals by Sunday."} for i in ids]})}}]}


class FakeWorld:
    """Pretend providers. behaviour maps provider name -> what its chat endpoint does."""

    def __init__(self, behaviour, catalogs):
        self.behaviour, self.catalogs, self.log = behaviour, catalogs, []

    def __call__(self, method, url, headers, payload, timeout):
        name = url.split("//", 1)[1].split(".", 1)[0]
        if method == "GET":
            cat = self.catalogs.get(name)
            if cat is None:
                raise llm.CallError("server", "HTTP 503")
            return {"data": [{"id": m} for m in cat]}
        self.log.append(f"{name}|{payload['model']}")
        b = self.behaviour[name]
        if b == "401":
            raise llm.CallError("auth", "HTTP 401 invalid key")
        if b == "429":
            raise llm.CallError("rate_limit", "HTTP 429")
        if b == "timeout":
            raise llm.CallError("timeout", f"no reply in {timeout}s")
        if b == "garbage":
            return {"choices": [{"message": {"content": "Sure! Here are your summaries: blah"}}]}
        if b == "offtopic":
            return offtopic_reply(payload)
        return good_reply(payload)


def providers(*names):
    return [{"name": n, "base_url": f"https://{n}.example/v1", "api_key": "k", "catalog": "openai",
             "prefer": [], "static_models": [], "batch": 3, "pinned_model": ""} for n in names]


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "llm_health.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_once(self, world, names, now, n=6):
        health = llm.Health(self.path, now=now)
        stories = [story(i) for i in range(n)]
        report = llm.write_with_ai(stories, health, providers=providers(*names), transport=world, log=lambda *_: None)
        health.save()
        return stories, report, health

    def test_failing_providers_are_skipped_and_good_one_writes(self):
        names = ["unauth", "limited", "slow", "junk", "offtopic", "good"]
        world = FakeWorld({"unauth": "401", "limited": "429", "slow": "timeout", "junk": "garbage",
                           "offtopic": "offtopic", "good": "ok"},
                          {n: [f"{n}-model"] for n in names})
        stories, report, health = self.run_once(world, names, T0)
        self.assertEqual(report["by_model"], {"good/good-model": 6})
        self.assertEqual(report["rules"], 0)
        m = health.data["models"]
        self.assertEqual(m["good|good-model"]["successes"], 6)
        self.assertIn("auth", m["unauth|unauth-model"]["last_error"])
        self.assertIn("rate_limit", m["limited|limited-model"]["last_error"])
        self.assertIn("timeout", m["slow|slow-model"]["last_error"])
        self.assertIn("garbage", m["junk|junk-model"]["last_error"])
        self.assertIn("poor", m["offtopic|offtopic-model"]["last_error"])
        self.assertGreater(m["offtopic|offtopic-model"]["rejected"], 0)
        # 401 puts the whole provider on cooldown; 429 is only a short cooldown.
        self.assertTrue(health.in_cooldown(health.data["providers"]["unauth"]))
        until_429 = datetime.fromisoformat(m["limited|limited-model"]["cooldown_until"])
        self.assertEqual(until_429 - T0, timedelta(minutes=30))

        # Next day: the healthy model goes first and failed ones sit out their cooldown.
        world.log.clear()
        stories, report, health = self.run_once(world, names, T0 + timedelta(hours=1))
        self.assertEqual(world.log[0], "good|good-model")
        self.assertNotIn("unauth|unauth-model", world.log)  # provider cooldown (24h)
        self.assertNotIn("junk|junk-model", world.log)       # 2h cooldown still running

    def test_rejected_story_is_retried_on_a_different_model(self):
        world = FakeWorld({"bad": "offtopic", "good": "ok"}, {"bad": ["m"], "good": ["m"]})
        stories, report, health = self.run_once(world, ["bad", "good"], T0, n=3)
        self.assertEqual(world.log, ["bad|m", "good|m"])
        self.assertTrue(all(s["written_by"] == "good/m" for s in stories))
        self.assertEqual(health.data["models"]["bad|m"]["rejected"], 3)

    def test_rate_limited_model_is_reprobed_with_one_story_after_cooldown(self):
        world = FakeWorld({"limited": "429"}, {"limited": ["m"]})
        self.run_once(world, ["limited"], T0)
        world.behaviour["limited"] = "ok"
        world.log.clear()
        health = llm.Health(self.path, now=T0 + timedelta(hours=2))
        stories = [story(i) for i in range(5)]
        llm.write_with_ai(stories, health, providers=providers("limited"), transport=world, log=lambda *_: None)
        # First call is a 1-story probe, then full batches resume.
        self.assertEqual(len(world.log), 3)  # 1 + 3 + 1
        self.assertEqual(health.data["models"]["limited|m"]["consecutive_failures"], 0)
        self.assertTrue(all(s["written_by"] == "limited/m" for s in stories))

    def test_everything_down_means_rule_based_text_and_no_exception(self):
        world = FakeWorld({"a": "timeout", "b": "429"}, {"a": ["x"], "b": None})
        stories, report, _ = self.run_once(world, ["a", "b"], T0)
        self.assertEqual(report["rules"], len(stories))
        self.assertTrue(all(s["written_by"] == "rules" for s in stories))
        self.assertTrue(all(s["summary"] for s in stories))

    def test_catalog_down_falls_back_to_static_and_known_models(self):
        world = FakeWorld({"p": "ok"}, {"p": ["m-new"]})
        self.run_once(world, ["p"], T0)
        world.catalogs["p"] = None
        world.log.clear()
        self.run_once(world, ["p"], T0 + timedelta(days=1))
        self.assertEqual(world.log[0], "p|m-new")

    def test_model_that_leaves_the_catalog_is_not_called_and_is_pruned(self):
        world = FakeWorld({"p": "ok"}, {"p": ["old-model"]})
        self.run_once(world, ["p"], T0)
        world.catalogs["p"] = ["new-model"]
        world.log.clear()
        self.run_once(world, ["p"], T0 + timedelta(days=1))
        self.assertEqual(set(world.log), {"p|new-model"})
        _, _, health = self.run_once(world, ["p"], T0 + timedelta(days=40))
        self.assertNotIn("p|old-model", health.data["models"])

    def test_no_keys_means_no_calls(self):
        health = llm.Health(None, now=T0)
        stories = [story(1)]
        report = llm.write_with_ai(stories, health, providers=[], log=lambda *_: None)
        self.assertEqual(report["rules"], 1)

    def test_enabled_providers_reads_env(self):
        reg = [{"name": "a", "base_url": "https://a/v1", "key_env": "A_KEY"},
               {"name": "c", "base_url_env": "C_URL", "key_env": "C_KEY"}]
        got = llm.enabled_providers(reg, env={"A_KEY": "1", "C_KEY": "2"})
        self.assertEqual([p["name"] for p in got], ["a"])
        got = llm.enabled_providers(reg, env={"C_KEY": "2", "C_URL": "https://c/v1/"})
        self.assertEqual(got[0]["base_url"], "https://c/v1")

    def test_registry_file_is_valid(self):
        reg = llm.load_registry()
        self.assertGreaterEqual(len(reg), 5)
        for p in reg:
            self.assertIn("key_env", p)
            self.assertTrue(p.get("base_url") or p.get("base_url_env"))


class CatalogTests(unittest.TestCase):
    def test_openrouter_keeps_only_free_chat_models(self):
        payload = {"data": [
            {"id": "meta-llama/llama-3.3-70b-instruct:free", "context_length": 131072, "pricing": {"prompt": "0", "completion": "0"}},
            {"id": "openai/gpt-5", "context_length": 400000, "pricing": {"prompt": "0.00001", "completion": "0.00004"}},
            {"id": "qwen/qwen3-32b", "context_length": 32000, "pricing": {"prompt": "0", "completion": "0"}},
            {"id": "openai/text-embedding-3:free", "pricing": {"prompt": "0", "completion": "0"}},
        ]}
        got = llm.read_catalog({"catalog": "openrouter"}, payload)
        self.assertEqual(got, ["meta-llama/llama-3.3-70b-instruct:free", "qwen/qwen3-32b"])

    def test_github_catalog_and_preference(self):
        payload = [{"id": "openai/gpt-4.1", "supported_output_modalities": ["text"], "rate_limit_tier": "high"},
                   {"id": "openai/gpt-4.1-mini", "supported_output_modalities": ["text"], "rate_limit_tier": "low"},
                   {"id": "openai/text-embedding-3-small", "supported_output_modalities": ["embeddings"]}]
        prov = {"catalog": "github", "prefer": ["gpt-4\\.1-mini"]}
        self.assertEqual(llm.rank_models(prov, llm.read_catalog(prov, payload)), ["openai/gpt-4.1-mini", "openai/gpt-4.1"])

    def test_gemini_prefix_strip(self):
        got = llm.read_catalog({"catalog": "openai", "strip_prefix": "models/"}, {"data": [{"id": "models/gemini-2.5-flash"}]})
        self.assertEqual(got, ["gemini-2.5-flash"])


class ValidationTests(unittest.TestCase):
    def test_accepts_faithful_rewrite(self):
        ok, why = llm.validate(story(1), {"headline": "Acme releases Model1 with a 128K context window",
                                          "summary": "Acme released Model1, an open-weight model available on Hugging Face under Apache 2.0."})
        self.assertTrue(ok, why)

    def test_rejects(self):
        s = story(1)
        cases = {
            "invented number": {"headline": "Acme releases Model1", "summary": "Acme released Model1, which has 70 billion parameters and runs fast."},
            "invented name": {"headline": "Acme releases Model1", "summary": "Acme and Microsoft released Model1, an open-weight model on Hugging Face."},
            "em dash": {"headline": "Acme releases Model1 — finally", "summary": ""},
            "slop": {"headline": "Acme releases groundbreaking Model1", "summary": ""},
            "refusal": {"headline": "Acme releases Model1 today", "summary": "I'm sorry, but I cannot provide a summary of this article."},
            "off topic": {"headline": "Weather turns cold across Europe", "summary": "Forecasters expect snow in several capitals by Sunday."},
            "empty": {"headline": "", "summary": ""},
            "fragment": {"headline": "Acme releases Model1 today", "summary": "Acme released Model1, an open-weight model with a context window of"},
            "not a dict": "garbage",
            "shouting": {"headline": "Acme releases Model1 today", "summary": "ACME RELEASED MODEL1, AN OPEN-WEIGHT MODEL ON HUGGING FACE!"},
            "profanity": {"headline": "Acme releases Model1 today", "summary": "Acme released the damn fucking Model1 on Hugging Face."},
        }
        for name, out in cases.items():
            ok, why = llm.validate(s, out)
            self.assertFalse(ok, f"{name} should be rejected")

    def test_parse_reply_variants(self):
        self.assertEqual(llm.parse_reply('<think>hmm</think>{"items":[{"id":"1","headline":"h"}]}')["1"]["headline"], "h")
        self.assertEqual(llm.parse_reply('Here: [{"id": 2, "headline": "x"}]')["2"]["headline"], "x")
        self.assertEqual(llm.parse_reply("no json here"), {})
        self.assertEqual(llm.parse_reply(None), {})


if __name__ == "__main__":
    unittest.main()
