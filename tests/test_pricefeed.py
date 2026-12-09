"""The live price feed: parsing LiteLLM's list, layering it, and failing safe.

No test here touches the network -- every fetch is a stand-in function.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from wcstats.pricefeed import (MIN_ROWS, merge, resolve_prices,  # noqa: E402
                               rows_from_litellm)
from wcstats.spend import Spend, event_cost, load_prices, match_price  # noqa: E402


def entry(provider, inp, out, cache_read=None, cache_write=None, mode="chat"):
    e = {"litellm_provider": provider, "mode": mode,
         "input_cost_per_token": inp / 1e6, "output_cost_per_token": out / 1e6}
    if cache_read is not None:
        e["cache_read_input_token_cost"] = cache_read / 1e6
    if cache_write is not None:
        e["cache_creation_input_token_cost"] = cache_write / 1e6
    return e


def padded(doc):
    """A feed big enough to clear MIN_ROWS, so resolve_prices accepts it."""
    out = {f"filler-model-{i}": entry("openai", 1, 2) for i in range(MIN_ROWS)}
    out.update(doc)
    return out


class TestParse(unittest.TestCase):
    def rows(self, doc):
        return {r["pattern"]: r for r in rows_from_litellm(doc)}

    def test_first_party_chat_models_only(self):
        rows = self.rows({
            "claude-x-1": entry("anthropic", 3, 15, 0.3, 3.75),
            "bedrock/claude-x-1": entry("bedrock", 9, 9),
            "azure/gpt-x": entry("azure", 9, 9),
            "text-embedding-x": entry("openai", 0.1, 0, mode="embedding"),
            "gpt-x": entry("openai", 1, 8, 0.1),
            "xai/grok-x": entry("xai", 2, 10, 0.5),
        })
        self.assertEqual(set(rows), {"claude-x-1", "gpt-x", "grok-x"})
        self.assertEqual(rows["claude-x-1"]["cache_write"], 3.75)
        self.assertEqual(rows["grok-x"]["source"], "xai")
        self.assertTrue(all(r["basis"] == "feed" for r in rows.values()))

    def test_bare_key_beats_its_namespaced_twin(self):
        rows = self.rows({"gemini/gemini-x": entry("gemini", 9, 9),
                          "gemini-x": entry("gemini", 1, 2)})
        self.assertEqual(rows["gemini-x"]["input"], 1)
        rows = self.rows({"gemini-x": entry("gemini", 1, 2),
                          "gemini/gemini-x": entry("gemini", 9, 9)})
        self.assertEqual(rows["gemini-x"]["input"], 1)

    def test_missing_cache_rates_fall_back_the_way_rate_cards_do(self):
        """No cache-read rate means no discount (the -pro models); no
        cache-write rate means writing a cache costs nothing."""
        r = self.rows({"gpt-x-pro": entry("openai", 30, 180)})["gpt-x-pro"]
        self.assertEqual((r["cache_read"], r["cached_input"], r["cache_write"]),
                         (30, 30, 0.0))

    def test_dated_only_ids_get_an_undated_alias(self):
        rows = self.rows({"claude-y-20260101": entry("anthropic", 1, 5, 0.1, 1.25),
                          "claude-z-20260101": entry("anthropic", 9, 9),
                          "claude-z": entry("anthropic", 2, 4)})
        self.assertEqual(rows["claude-y"]["input"], 1)
        self.assertEqual(rows["claude-z"]["input"], 2, "the feed's own row wins")

    def test_garbage_is_skipped_not_fatal(self):
        rows = self.rows({"a": None, "b": "x", "c": {"litellm_provider": "openai"},
                          "d": entry("openai", 1, 2) | {"input_cost_per_token": True},
                          "ft:gpt-x:org": entry("openai", 1, 2),
                          "sample_spec": {"litellm_provider": "openai"}})
        self.assertEqual(rows, {})
        self.assertEqual(rows_from_litellm([]), [])


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cache = os.path.join(self.tmp, "prices-live.json")
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_live_feed_layers_over_bundled_and_is_cached(self):
        feed = padded({"claude-fable-5-2": entry("anthropic", 8, 40, 0.2, 10),
                       "claude-opus-5": entry("anthropic", 1, 1, 1, 1)})
        rows, info = resolve_prices(self.cache, offline=False, fetch=lambda url: feed)
        self.assertEqual(info["source"], "live")
        self.assertTrue(os.path.exists(self.cache))
        # The regression that motivated the feed: a new point release used to
        # fall through to claude-fable-5 and bill at last generation's rate.
        self.assertEqual(match_price("claude-fable-5-2", rows)["input"], 8)
        # Same pattern on both sides: the feed wins.
        self.assertEqual(match_price("claude-opus-5", rows)["basis"], "feed")
        # Rows only the bundled table has survive: internal ids, family fallbacks.
        self.assertEqual(match_price("codex-auto-review", rows)["basis"], "inferred")
        self.assertEqual(match_price("claude-opus-9", rows)["pattern"], "claude-opus")

    def test_failed_fetch_uses_the_last_good_copy(self):
        feed = padded({"gpt-new": entry("openai", 3, 9)})
        resolve_prices(self.cache, offline=False, fetch=lambda url: feed)

        def down(url):
            raise OSError("no route to host")
        rows, info = resolve_prices(self.cache, offline=False, fetch=down)
        self.assertEqual(info["source"], "cached")
        self.assertIn("no route", info["error"])
        self.assertEqual(match_price("gpt-new", rows)["input"], 3)

    def test_no_feed_and_no_cache_is_the_bundled_table(self):
        def down(url):
            raise ValueError("bad json")
        rows, info = resolve_prices(self.cache, offline=False, fetch=down)
        self.assertEqual(info["source"], "bundled")
        self.assertEqual(rows, load_prices())

    def test_a_shrunken_feed_does_not_replace_a_whole_one(self):
        """A format change that leaves a handful of parseable rows must not
        overwrite the cache and drop every other model to unpriced."""
        resolve_prices(self.cache, offline=False, fetch=lambda url: padded({}))
        rows, info = resolve_prices(
            self.cache, offline=False,
            fetch=lambda url: {"gpt-x": entry("openai", 1, 2)})
        self.assertEqual(info["source"], "cached")
        self.assertIn("format", info["error"])

    def test_offline_never_calls_fetch(self):
        def boom(url):
            raise AssertionError("fetched while offline")
        _, info = resolve_prices(self.cache, offline=True, fetch=boom)
        self.assertEqual((info["source"], info["error"]), ("bundled", "offline"))

    def test_no_cache_path_is_bundled_only_even_with_a_cache_on_disk(self):
        """--demo: the same page on every machine, whatever was fetched before."""
        resolve_prices(self.cache, offline=False, fetch=lambda url: padded({}))

        def boom(url):
            raise AssertionError("fetched for a bundled-only run")
        rows, info = resolve_prices(None, offline=False, fetch=boom)
        self.assertEqual(info["source"], "bundled")
        self.assertEqual(rows, load_prices())

    def test_env_var_means_offline(self):
        os.environ["VIBECHECKUP_OFFLINE"] = "1"
        self.addCleanup(os.environ.pop, "VIBECHECKUP_OFFLINE", None)

        def boom(url):
            raise AssertionError("fetched while offline")
        _, info = resolve_prices(self.cache, fetch=boom)
        self.assertEqual(info["source"], "bundled")

    def test_corrupt_cache_is_ignored(self):
        with open(self.cache, "w") as fh:
            fh.write("{not json")

        def down(url):
            raise OSError("offline")
        _, info = resolve_prices(self.cache, offline=False, fetch=down)
        self.assertEqual(info["source"], "bundled")


class TestSpendCarriesProvenance(unittest.TestCase):
    def test_render_says_where_each_rate_came_from(self):
        rows = merge(rows_from_litellm({"gpt-new": entry("openai", 2, 8, 0.2)}),
                     load_prices())
        info = {"source": "live", "feed": "LiteLLM"}
        sp = Spend(rows, info)
        for model in ("gpt-new", "claude-opus-9", "mystery-1"):
            sp.add({"tool": "codex", "model": model, "usage": {"input": 1_000_000}})
        out = sp.render()
        basis = {m["model"]: m["basis"] for m in out["by_model"]}
        self.assertEqual(basis, {"gpt-new": "feed", "claude-opus-9": "inferred",
                                 "mystery-1": None})
        self.assertEqual(out["prices"], info)
        self.assertAlmostEqual(
            event_cost({"input": 1_000_000}, "gpt-new", "codex", rows), 2.0)
        json.dumps(out)  # stats.json must still serialize


if __name__ == "__main__":
    unittest.main()
