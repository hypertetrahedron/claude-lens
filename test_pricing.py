"""Tests for pricing.py: rates, cache multipliers, fast mode, retirement.

Run with `python test_pricing.py`. Stdlib only, like everything else here.

These are arithmetic tests against a published rate card, and that is the
point: every number the dashboard shows for a backfilled row comes out of this
table, and a wrong multiplier is invisible - it produces a plausible figure.
The per-MTok assertions below are written the way the pricing page states
them ("cache reads at $0.25/MTok") so a rate change is a one-line diff here.

pricing.py holds module-level tables and a memo keyed on them, so every test
that mutates a table restores it and calls _rebuild_indexes() afterwards -
otherwise the memo answers a later test from a table that no longer exists.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pricing

MTOK = 1_000_000


class TableState(unittest.TestCase):
    """Restores every mutable pricing table after each test."""

    def setUp(self):
        self._saved = {
            "PRICES": dict(pricing.PRICES),
            "INTRO_PRICES": dict(pricing.INTRO_PRICES),
            "FAST_PRICES": dict(pricing.FAST_PRICES),
            "CACHE_READ_MULT_BY_MODEL": dict(pricing.CACHE_READ_MULT_BY_MODEL),
            "UNSPLIT_CACHE_MULT": dict(pricing.UNSPLIT_CACHE_MULT),
            "MODEL_ALIASES": dict(pricing.MODEL_ALIASES),
            "MANAGED_PRICING": dict(pricing.MANAGED_PRICING),
            "PROVIDER_PRICES": {k: dict(v)
                                for k, v in pricing.PROVIDER_PRICES.items()},
        }
        self._saved_managed = (dict(pricing.MANAGED_STATE),
                               pricing._IGNORE_MANAGED[0],
                               set(pricing._MANAGED_EXACT))

    def tearDown(self):
        pricing.PRICES.clear()
        pricing.PRICES.update(self._saved["PRICES"])
        for name in ("INTRO_PRICES", "FAST_PRICES", "CACHE_READ_MULT_BY_MODEL",
                     "UNSPLIT_CACHE_MULT", "MODEL_ALIASES", "MANAGED_PRICING"):
            table = getattr(pricing, name)
            table.clear()
            table.update(self._saved[name])
        pricing.PROVIDER_PRICES.clear()
        for provider, table in self._saved["PROVIDER_PRICES"].items():
            pricing.PROVIDER_PRICES[provider] = table
        pricing.MANAGED_STATE.clear()
        pricing.MANAGED_STATE.update(self._saved_managed[0])
        pricing._IGNORE_MANAGED[0] = self._saved_managed[1]
        pricing._MANAGED_EXACT.clear()
        pricing._MANAGED_EXACT.update(self._saved_managed[2])
        pricing._rebuild_indexes()


class CacheReadRates(TableState):
    """Cache reads are not 0.1x input on every model any more."""

    def cache_read_per_mtok(self, model, **kw):
        return pricing.estimate_cost(model, cache_read=MTOK, **kw)

    def test_fable_5_1_reads_cache_at_a_quarter_dollar(self):
        self.assertAlmostEqual(
            self.cache_read_per_mtok("claude-fable-5-1"), 0.25, places=9,
            msg="Claude Fable 5.1 cache reads are $0.25/MTok, not $1.00")

    def test_mythos_5_1_matches_fable_5_1(self):
        self.assertAlmostEqual(
            self.cache_read_per_mtok("claude-mythos-5-1"), 0.25, places=9)

    def test_fable_5_still_reads_at_the_usual_tenth(self):
        """The discount is per model: fable-5 and fable-5-1 differ 4x."""
        self.assertAlmostEqual(
            self.cache_read_per_mtok("claude-fable-5"), 1.00, places=9)

    def test_every_other_model_is_a_tenth(self):
        for model in ("claude-opus-5", "claude-opus-4-8", "claude-sonnet-5",
                      "claude-haiku-4-5", "claude-mythos-5"):
            rate = pricing.resolve(model)
            self.assertEqual(rate.cache_read_mult, 0.1, model)

    def test_the_multiplier_follows_the_prefix_scan(self):
        """Decorated and dated ids get the model's multiplier, not the default."""
        for raw in ("claude-fable-5-1[1m]", "claude-fable-5-1-20260401",
                    "claude-mythos-5-1[1m]"):
            self.assertEqual(pricing.resolve(raw).cache_read_mult, 0.025, raw)

    def test_cache_writes_scale_off_the_same_input_rate(self):
        """A 1h cache write is 2x input; nothing model-specific about it."""
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-fable-5-1", cache_1h=MTOK),
            20.0, places=9)


class SonnetFiveIsPermanentlyCheap(TableState):
    """The 1 Sept 2026 rise was cancelled; $2/$10 is the standing rate."""

    def test_two_and_ten_on_any_date(self):
        for ts in (None, "2026-01-01T00:00:00Z", "2026-08-31T23:59:59Z",
                   "2026-09-01T00:00:00Z", "2027-06-01T00:00:00Z"):
            self.assertEqual(pricing.lookup("claude-sonnet-5", ts=ts),
                             (2.0, 10.0), repr(ts))

    def test_no_promotion_is_live(self):
        self.assertEqual(pricing.INTRO_PRICES, {},
                         "a live promotion needs an end date and a test")

    def test_the_marketplaces_keep_their_own_card(self):
        for provider in ("bedrock", "vertex"):
            self.assertEqual(
                pricing.lookup("claude-sonnet-5", provider=provider),
                (3.0, 15.0), provider)


class IntroPricing(TableState):
    """The promotion mechanism, exercised with a model that does not exist."""

    MODEL = "claude-promo-9"

    def setUp(self):
        TableState.setUp(self)
        pricing.PRICES[self.MODEL] = (4.0, 20.0)
        pricing.PROVIDER_PRICES[pricing.ANTHROPIC][self.MODEL] = (4.0, 20.0)
        pricing.PROVIDER_PRICES[pricing.BEDROCK][self.MODEL] = (4.0, 20.0)
        pricing.INTRO_PRICES[self.MODEL] = ("2026-09-01", (1.0, 5.0))
        pricing._rebuild_indexes()

    def test_promo_rate_before_the_end_date(self):
        self.assertEqual(pricing.lookup(self.MODEL, ts="2026-08-31T23:00:00Z"),
                         (1.0, 5.0))

    def test_list_rate_from_the_end_date(self):
        """The date is exclusive: the first instant of it is full price."""
        self.assertEqual(pricing.lookup(self.MODEL, ts="2026-09-01T00:00:00Z"),
                         (4.0, 20.0))

    def test_no_timestamp_means_list_rate(self):
        self.assertEqual(pricing.lookup(self.MODEL), (4.0, 20.0))

    def test_promotions_are_first_party_only(self):
        self.assertEqual(
            pricing.lookup(self.MODEL, ts="2026-08-01", provider="bedrock"),
            (4.0, 20.0), "a marketplace has its own rate card")

    def test_dated_ids_inherit_the_promotion(self):
        self.assertEqual(
            pricing.lookup(self.MODEL + "-20260701", ts="2026-08-01"),
            (1.0, 5.0))


class FastMode(TableState):
    """speed="fast" is 2x list, on two models, on the first party only."""

    def test_opus_5_doubles(self):
        self.assertEqual(pricing.lookup("claude-opus-5", speed="fast"),
                         (10.0, 50.0))
        self.assertEqual(pricing.lookup("claude-opus-5"), (5.0, 25.0))

    def test_opus_4_8_doubles(self):
        self.assertEqual(pricing.lookup("claude-opus-4-8", speed="fast"),
                         (10.0, 50.0))

    def test_no_other_model_has_a_fast_tier(self):
        for model in ("claude-opus-4-7", "claude-sonnet-5", "claude-fable-5-1",
                      "claude-haiku-4-5"):
            standard = pricing.lookup(model)
            self.assertEqual(pricing.lookup(model, speed="fast"), standard,
                             model + " has no fast mode to bill for")
            self.assertIsNone(pricing.resolve(model).fast_inp, model)

    def test_fast_mode_is_first_party_only(self):
        """Fast mode is not offered on Bedrock, Vertex or Foundry."""
        for provider in ("bedrock", "vertex"):
            self.assertEqual(
                pricing.lookup("claude-opus-5", speed="fast", provider=provider),
                (5.0, 25.0), provider)
            self.assertIsNone(
                pricing.resolve("claude-opus-5", provider=provider).fast_inp)

    def test_bedrock_decorated_id_stays_at_standard(self):
        raw = "us.anthropic.claude-opus-5-20260101-v1:0"
        self.assertEqual(pricing.lookup(raw, speed="fast"), (5.0, 25.0))

    def test_cache_multipliers_apply_on_top_of_the_fast_rate(self):
        """A fast-mode cache read is 0.1x the *fast* input rate."""
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-opus-5", cache_read=MTOK,
                                  speed="fast"),
            1.0, places=9)
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-opus-5", cache_read=MTOK), 0.5,
            places=9)
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-opus-5", cache_1h=MTOK, speed="fast"),
            20.0, places=9)

    def test_one_rate_can_bill_a_mixed_batch(self):
        """cost_at(speed=...) is why a Rate carries the fast price too."""
        rate = pricing.resolve("claude-opus-5")
        self.assertAlmostEqual(pricing.cost_at(rate, output_tokens=MTOK),
                               25.0, places=9)
        self.assertAlmostEqual(
            pricing.cost_at(rate, output_tokens=MTOK, speed="fast"),
            50.0, places=9)

    def test_billing_fast_twice_is_not_four_times(self):
        rate = pricing.resolve("claude-opus-5", speed="fast")
        self.assertAlmostEqual(
            pricing.cost_at(rate, output_tokens=MTOK, speed="fast"),
            50.0, places=9)

    def test_speed_on_a_model_without_one_is_a_no_op(self):
        rate = pricing.resolve("claude-haiku-4-5")
        self.assertAlmostEqual(
            pricing.cost_at(rate, output_tokens=MTOK, speed="fast"),
            5.0, places=9)


class DataResidency(TableState):
    """inference_geo="us" carries a 1.1x surcharge on 4.6-and-later models."""

    def test_premium_applies_to_input_and_output(self):
        inp, out = pricing.lookup("claude-opus-4-6", inference_geo="us")
        self.assertAlmostEqual(inp, 5.5, places=9)
        self.assertAlmostEqual(out, 27.5, places=9)

    def test_older_models_cannot_pin_and_are_not_surcharged(self):
        for model in ("claude-sonnet-4-5", "claude-haiku-4-5",
                      "claude-opus-4-5"):
            self.assertEqual(pricing.lookup(model, inference_geo="us"),
                             pricing.lookup(model), model)

    def test_premium_is_first_party_only(self):
        self.assertEqual(
            pricing.lookup("claude-opus-5", inference_geo="us",
                           provider="bedrock"),
            (5.0, 25.0))

    def test_it_compounds_with_fast_mode(self):
        inp, out = pricing.lookup("claude-opus-5", speed="fast",
                                  inference_geo="us")
        self.assertAlmostEqual(inp, 11.0, places=9)
        self.assertAlmostEqual(out, 55.0, places=9)

    def test_any_other_geo_is_ignored(self):
        for geo in (None, "", "eu", "global"):
            self.assertEqual(pricing.lookup("claude-opus-5", inference_geo=geo),
                             (5.0, 25.0), repr(geo))


class PrefixResolution(TableState):
    """Dated and decorated ids resolve to the base entry, longest prefix wins."""

    def test_dated_ids(self):
        cases = {
            "claude-opus-5-20260601": (5.0, 25.0),
            "claude-fable-5-1-20260401": (10.0, 50.0),
            "claude-haiku-4-5-20251001": (1.0, 5.0),
            "claude-opus-4-20250514": (15.0, 75.0),
            "claude-sonnet-4-20250514": (3.0, 15.0),
        }
        for raw, want in cases.items():
            self.assertEqual(pricing.lookup(raw), want, raw)

    def test_one_million_context_decoration(self):
        """[1m] is a context decoration, not a long-context premium."""
        for base in ("claude-opus-5", "claude-fable-5-1", "claude-sonnet-5",
                     "claude-mythos-5-1"):
            self.assertEqual(pricing.lookup(base + "[1m]"),
                             pricing.lookup(base), base)

    def test_point_one_does_not_lose_to_its_own_prefix(self):
        """claude-fable-5 is a prefix of claude-fable-5-1; longest must win."""
        self.assertEqual(pricing.resolve("claude-fable-5").cache_read_mult, 0.1)
        self.assertEqual(pricing.resolve("claude-fable-5-1").cache_read_mult,
                         0.025)
        self.assertEqual(pricing.resolve("claude-mythos-5").cache_read_mult, 0.1)
        self.assertEqual(pricing.resolve("claude-mythos-5-1").cache_read_mult,
                         0.025)

    def test_unknown_models_are_none_not_zero(self):
        self.assertIsNone(pricing.resolve("claude-nonesuch-7"))
        self.assertIsNone(pricing.lookup(""))
        self.assertIsNone(pricing.estimate_cost(None, input_tokens=1000))


class PrefixBoundary(TableState):
    """A prefix match must end where a decoration starts, not mid-version."""

    def test_a_longer_version_is_not_its_shorter_neighbour(self):
        for raw in ("claude-opus-5-7", "claude-sonnet-5-7", "claude-opus-4-10",
                    "claude-haiku-4-12"):
            self.assertIsNone(pricing.resolve(raw), raw)
            self.assertEqual(pricing.status(raw), "unknown", raw)

    def test_opus_5_5_is_not_opus_5(self):
        self.assertEqual(pricing.lookup("claude-opus-5-5"), (4.0, 20.0))
        self.assertEqual(pricing.lookup("claude-opus-5"), (5.0, 25.0))
        self.assertEqual(pricing.lookup("claude-sonnet-5-5"), (2.0, 10.0))

    def test_opus_4_10_does_not_match_the_retired_4_1(self):
        self.assertIsNone(pricing.retired_on("claude-opus-4-10"))
        self.assertEqual(pricing.retired_on("claude-opus-4-1-20250805"),
                         "2026-08-05")

    def test_decorated_ids_still_resolve(self):
        cases = {
            "claude-haiku-4-5-20251001": (1.0, 5.0),
            "claude-opus-5[1m]": (5.0, 25.0),
            "claude-opus-5-5[1m]": (4.0, 20.0),
            "claude-opus-5-5-20260901": (4.0, 20.0),
            "claude-opus-4-5@20251101": (5.0, 25.0),
            "claude-opus-5-5@20260901": (4.0, 20.0),
            "us.anthropic.claude-opus-4-5-20251101-v1:0": (5.0, 25.0),
            "anthropic.claude-haiku-4-5-20251001-v1:0": (1.0, 5.0),
            "claude-opus-5-latest": (5.0, 25.0),
        }
        for raw, want in cases.items():
            self.assertEqual(pricing.lookup(raw), want, raw)

    def test_an_unknown_future_id_is_unpriced_not_estimated(self):
        self.assertIsNone(pricing.estimate_cost("claude-opus-5-7",
                                                input_tokens=1000))
        self.assertEqual(pricing.status("claude-opus-5-7"), "unknown")
        # ... and the overhead estimate falls back rather than borrowing
        self.assertEqual(pricing.tool_prompt_tokens("claude-opus-5-7"),
                         pricing.TOOL_PROMPT_DEFAULT)


class FivePointFiveRates(TableState):
    """Claude 5.5, first-party list prices per MTok."""

    def test_list_prices(self):
        self.assertEqual(pricing.lookup("claude-opus-5-5"), (4.0, 20.0))
        self.assertEqual(pricing.lookup("claude-sonnet-5-5"), (2.0, 10.0))
        self.assertEqual(pricing.lookup("claude-haiku-5-5"), (0.1, 0.5))

    def test_opus_cache_read_is_twenty_cents(self):
        self.assertEqual(pricing.resolve("claude-opus-5-5").cache_read_mult, 0.05)
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-opus-5-5", cache_read=MTOK), 0.20)

    def test_sonnet_reads_at_a_twentieth_and_haiku_at_a_tenth(self):
        # $0.10/MTok, not $0.20: see CliCostAgreement.
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-sonnet-5-5", cache_read=MTOK), 0.10)
        # A tenth of a million: a whole million would be a long prompt.
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-haiku-5-5", cache_read=MTOK // 10),
            0.001)

    def test_opus_fast_mode_is_eight_and_forty(self):
        self.assertEqual(pricing.lookup("claude-opus-5-5", speed="fast"),
                         (8.0, 40.0))
        # first-party only, and no other 5.5 model has a fast tier
        self.assertEqual(
            pricing.lookup("us.anthropic.claude-opus-5-5-v1:0", speed="fast"),
            (4.0, 20.0))
        self.assertEqual(pricing.lookup("claude-sonnet-5-5", speed="fast"),
                         (2.0, 10.0))

    def test_region_pinning_surcharge(self):
        got = pricing.lookup("claude-opus-5-5", inference_geo="us")
        self.assertAlmostEqual(got[0], 4.4)
        self.assertAlmostEqual(got[1], 22.0)


class LongPrompt(TableState):
    """Claude Haiku 5.5's second rate card, chosen per request by prompt size.

    $0.10/$0.50 up to 100K prompt tokens, $0.50/$2.50 beyond - output too, and
    cache multipliers on the higher input rate.
    """

    LIMIT = pricing.LONG_PROMPT_TOKENS

    def test_at_the_line_is_the_short_card(self):
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-haiku-5-5", input_tokens=self.LIMIT,
                                  output_tokens=MTOK),
            self.LIMIT * 0.1 / MTOK + 0.5)

    def test_one_past_the_line_is_five_times_everything(self):
        got = pricing.estimate_cost("claude-haiku-5-5",
                                    input_tokens=self.LIMIT + 1,
                                    output_tokens=MTOK)
        self.assertAlmostEqual(got, (self.LIMIT + 1) * 0.5 / MTOK + 2.5)

    def test_cached_tokens_count_toward_the_prompt(self):
        # 10 fresh + 100K read is over the line; the read bills at 0.1x of
        # the long input rate, and the 1h write at 2x of it.
        got = pricing.estimate_cost("claude-haiku-5-5", input_tokens=10,
                                    cache_read=self.LIMIT)
        self.assertAlmostEqual(got, (10 * 0.5 + self.LIMIT * 0.05) / MTOK)
        got = pricing.estimate_cost("claude-haiku-5-5", cache_read=self.LIMIT,
                                    cache_1h=1)
        self.assertAlmostEqual(got, (self.LIMIT * 0.05 + 1.0) / MTOK)

    def test_cost_at_leaves_the_decision_to_the_caller(self):
        # A sum over many small requests is not a long prompt.
        rate = pricing.resolve("claude-haiku-5-5")
        self.assertAlmostEqual(pricing.cost_at(rate, input_tokens=MTOK), 0.1)
        self.assertAlmostEqual(
            pricing.cost_at(rate, input_tokens=MTOK, long_prompt=True), 0.5)
        self.assertTrue(pricing.is_long(rate, self.LIMIT + 1))
        self.assertFalse(pricing.is_long(rate, self.LIMIT))

    def test_other_models_have_one_card(self):
        for model in ("claude-haiku-4-5", "claude-sonnet-5-5", "claude-opus-5-5"):
            rate = pricing.resolve(model)
            self.assertIsNone(rate.long_mult)
            self.assertFalse(pricing.is_long(rate, 10 * MTOK))
            self.assertEqual(
                pricing.cost_at(rate, input_tokens=MTOK, long_prompt=True),
                pricing.cost_at(rate, input_tokens=MTOK))

    def test_composes_with_residency_and_partners(self):
        rate = pricing.resolve("claude-haiku-5-5", inference_geo="us")
        self.assertAlmostEqual(
            pricing.cost_at(rate, output_tokens=MTOK, long_prompt=True), 2.75)
        rate = pricing.resolve("anthropic.claude-haiku-5-5")
        self.assertEqual(rate.long_mult, 5.0)

    def test_sql_key_matches_is_long(self):
        import sqlite3
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE api_requests (input_tokens, "
                    "cache_read_tokens, cache_create_tokens)")
        con.executemany("INSERT INTO api_requests VALUES (?,?,?)",
                        [(self.LIMIT, None, None), (1, self.LIMIT, None),
                         (None, None, self.LIMIT + 1), (5, 5, 5)])
        got = [r[0] for r in con.execute(
            "SELECT " + pricing.LONG_PROMPT_SQL + " FROM api_requests")]
        self.assertEqual(got, [0, 1, 1, 0])


class EstimateCostProvider(TableState):
    """estimate_cost bills the provider the id resolved to."""

    def test_the_resolved_provider_picks_the_unsplit_multiplier(self):
        pricing.UNSPLIT_CACHE_MULT["bedrock"] = 1.25
        # No provider passed: the Bedrock id decides it, not the default.
        self.assertAlmostEqual(
            pricing.estimate_cost("us.anthropic.claude-haiku-4-5-20251001-v1:0",
                                  cache_unsplit=MTOK), 1.25)
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-haiku-4-5", cache_unsplit=MTOK), 2.0)


class Retirement(TableState):
    def test_retired_models_keep_their_rates(self):
        """Old transcripts still need costing; retirement is an annotation."""
        for model in pricing.RETIRED:
            self.assertIsNotNone(pricing.lookup(model), model)

    def test_status(self):
        cases = {
            "claude-opus-5": "active",
            "claude-fable-5-1[1m]": "active",
            "claude-fable-5-2": "active",
            "claude-sonnet-4-5-20250929": "retired",
            "claude-sonnet-4-6": "active",
            "claude-opus-4-1-20250805": "retired",
            "claude-opus-4-20250514": "retired",
            "claude-sonnet-4-20250514": "retired",
            "claude-3-7-sonnet-20250219": "retired",
            "claude-3-5-haiku-20241022": "retired",
            "claude-3-haiku-20240307": "retired",
            "claude-nonesuch-7": "unknown",
            "<synthetic>": "unknown",
            "": "unknown",
        }
        for model, want in cases.items():
            self.assertEqual(pricing.status(model), want, model)

    def test_retirement_dates(self):
        cases = {
            "claude-opus-4-1": "2026-08-05",
            "claude-opus-4-20250514": "2026-06-15",
            "claude-sonnet-4-20250514": "2026-06-15",
            "claude-3-7-sonnet": "2026-02-19",
            "claude-3-5-haiku": "2026-02-19",
            "claude-3-haiku": "2026-04-20",
        }
        for model, want in cases.items():
            self.assertEqual(pricing.retired_on(model), want, model)

    def test_a_date_free_retirement_is_still_retired(self):
        self.assertEqual(pricing.status("claude-3-opus"), "retired")
        self.assertIsNone(pricing.retired_on("claude-3-opus"))

    def test_an_unknown_model_has_no_date(self):
        self.assertIsNone(pricing.retired_on("claude-nonesuch-7"))


class ToolPromptOverhead(TableState):
    def test_published_figures(self):
        cases = {
            "claude-opus-5": 286,
            "claude-opus-4-8": 290,
            "claude-opus-4-7": 675,
            "claude-opus-4-6": 497,
            "claude-opus-4-5": 496,
            "claude-sonnet-5": 354,
            "claude-sonnet-4-6": 497,
            "claude-sonnet-4-5": 496,
            "claude-haiku-4-5": 496,
        }
        for model, want in cases.items():
            self.assertEqual(pricing.tool_prompt_tokens(model), want, model)

    def test_prefix_and_decoration(self):
        self.assertEqual(pricing.tool_prompt_tokens("claude-opus-5-20260601"), 286)
        self.assertEqual(pricing.tool_prompt_tokens("claude-opus-5[1m]"), 286)
        self.assertEqual(
            pricing.tool_prompt_tokens("us.anthropic.claude-sonnet-5-20260101-v1:0"),
            354)

    def test_default_for_anything_else(self):
        for model in ("claude-fable-5-1", "claude-mythos-5-1", "claude-3-opus",
                      "claude-nonesuch-7", "<synthetic>", "", None):
            self.assertEqual(pricing.tool_prompt_tokens(model), 400, repr(model))


class Overrides(TableState):
    """pricing.local.json merges over the built-in tables; nothing is replaced."""

    def setUp(self):
        TableState.setUp(self)
        self.tmp = tempfile.mkdtemp(prefix="claude-lens-pricing-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        TableState.tearDown(self)

    def write(self, obj):
        path = os.path.join(self.tmp, "pricing.local.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    def test_absent_file_is_a_no_op(self):
        pricing.load_overrides(os.path.join(self.tmp, "nope.json"))
        self.assertEqual(pricing.lookup("claude-opus-5"), (5.0, 25.0))

    def test_malformed_file_is_a_no_op(self):
        path = os.path.join(self.tmp, "bad.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(pricing.load_overrides(path), {})
        self.assertEqual(pricing.lookup("claude-opus-5"), (5.0, 25.0))

    def test_prices_are_per_provider(self):
        pricing.load_overrides(self.write(
            {"prices": {"bedrock": {"claude-opus-5": [9.0, 9.0]}}}))
        self.assertEqual(pricing.lookup("claude-opus-5", provider="bedrock"),
                         (9.0, 9.0))
        self.assertEqual(pricing.lookup("claude-opus-5", provider="anthropic"),
                         (5.0, 25.0), "an override for one provider must not leak")

    def test_cache_read_mult_override(self):
        pricing.load_overrides(self.write(
            {"cache_read_mult": {"claude-opus-5": 0.05}}))
        self.assertEqual(pricing.resolve("claude-opus-5").cache_read_mult, 0.05)
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-opus-5", cache_read=MTOK), 0.25,
            places=9)

    def test_fast_prices_override(self):
        pricing.load_overrides(self.write(
            {"fast_prices": {"claude-sonnet-5": [4.0, 20.0]}}))
        self.assertEqual(pricing.lookup("claude-sonnet-5", speed="fast"),
                         (4.0, 20.0))
        self.assertEqual(pricing.lookup("claude-sonnet-5"), (2.0, 10.0))

    def test_unsplit_cache_multiplier_override(self):
        pricing.load_overrides(self.write(
            {"unsplit_cache_multiplier": {"bedrock": 1.25}}))
        self.assertAlmostEqual(
            pricing.estimate_cost("claude-haiku-4-5", cache_unsplit=MTOK,
                                  provider="bedrock"),
            1.25, places=9)

    def test_model_alias_override(self):
        arn = "arn:aws:bedrock:us-east-1:1:application-inference-profile/abc"
        self.assertIsNone(pricing.lookup(arn))
        pricing.load_overrides(self.write({"model_aliases": {arn: "claude-opus-5"}}))
        self.assertEqual(pricing.lookup(arn), (5.0, 25.0))

    def test_garbage_entries_are_skipped_not_fatal(self):
        pricing.load_overrides(self.write({
            "prices": {"anthropic": {"claude-opus-5": "not-a-pair"}},
            "cache_read_mult": {"claude-opus-5": "nope"},
            "fast_prices": {"claude-opus-5": [1.0]},
        }))
        self.assertEqual(pricing.lookup("claude-opus-5"), (5.0, 25.0))
        self.assertEqual(pricing.resolve("claude-opus-5").cache_read_mult, 0.1)
        self.assertEqual(pricing.lookup("claude-opus-5", speed="fast"),
                         (10.0, 50.0))

    def test_the_memo_is_cleared_when_a_table_moves(self):
        """A stale memo answers from a table that no longer exists."""
        self.assertEqual(pricing.lookup("claude-opus-5"), (5.0, 25.0))
        pricing.PROVIDER_PRICES["anthropic"]["claude-opus-5-turbo"] = (1.0, 2.0)
        pricing._rebuild_indexes()
        self.assertEqual(pricing.lookup("claude-opus-5-turbo"), (1.0, 2.0))


class FableFivePointTwo(TableState):
    """The `fable` alias's model, unpriced until 2026-12."""

    def test_list_rate(self):
        self.assertEqual(pricing.lookup("claude-fable-5-2"), (8.0, 40.0))
        self.assertEqual(pricing.lookup("claude-fable-5-2[1m]"), (8.0, 40.0))
        self.assertEqual(pricing.lookup("claude-mythos-5-2"), (8.0, 40.0))

    def test_cache_reads_at_a_fortieth(self):
        self.assertEqual(pricing.resolve("claude-fable-5-2").cache_read_mult,
                         0.025)

    def test_fast_mode(self):
        self.assertEqual(pricing.lookup("claude-fable-5-2", speed="fast"),
                         (16.0, 80.0))

    def test_not_confused_with_fable_5(self):
        self.assertEqual(pricing.lookup("claude-fable-5"), (10.0, 50.0))


class GatewaySpelling(TableState):
    """`anthropic/claude-sonnet-5.5`, as an LLM gateway names the model."""

    def test_resolves_to_the_first_party_model(self):
        self.assertEqual(pricing.canonical_model("anthropic/claude-sonnet-5.5"),
                         ("claude-sonnet-5-5", "anthropic"))
        self.assertEqual(pricing.lookup("anthropic/claude-opus-5.5"),
                         (4.0, 20.0))

    def test_other_gateway_models_stay_unpriced(self):
        self.assertIsNone(pricing.lookup("deepseek/deepseek-v4.1-flash"))


class ClaudeFivePointSix(TableState):
    def test_published_cards(self):
        for model, card, fast in (
                ("claude-opus-5-6", (4.0, 20.0), (8.0, 40.0)),
                ("claude-sonnet-5-6", (2.0, 10.0), (2.0, 10.0))):
            self.assertEqual(pricing.lookup(model), card)
            self.assertEqual(pricing.lookup(model, speed="fast"), fast)
            self.assertEqual(pricing.resolve(model).cache_read_mult, 0.05)
            self.assertAlmostEqual(
                pricing.lookup(model, inference_geo="us")[0], card[0] * 1.1)
            self.assertEqual(pricing.tool_prompt_tokens(model), 285)

    def test_mythos_has_a_fast_tier(self):
        self.assertEqual(pricing.lookup("claude-mythos-5-2", speed="fast"),
                         (16.0, 80.0))


class GatewayCards(TableState):
    M = "acme/model-1"

    def setUp(self):
        super().setUp()
        history = dict(pricing.GATEWAY_HISTORY)
        local = {k: dict(v) for k, v in pricing.GATEWAY_LOCAL.items()}

        def restore():
            pricing.GATEWAY_HISTORY.clear()
            pricing.GATEWAY_HISTORY.update(history)
            for k, v in local.items():
                pricing.GATEWAY_LOCAL[k].clear()
                pricing.GATEWAY_LOCAL[k].update(v)
        self.addCleanup(restore)
        pricing.GATEWAY_HISTORY.clear()
        for table in pricing.GATEWAY_LOCAL.values():
            table.clear()

    def cost(self, inp=1000000, ts="2026-12-20T12:00:00Z", model=None,
             provider="openrouter", **kw):
        args = dict(output_tokens=0, cache_read=0, cache_write=0, cache_5m=0,
                    cache_1h=0, searches=0)
        args.update(kw)
        return pricing.gateway_cost(model or self.M, provider, ts, inp, **args)

    def test_identity(self):
        ident = pricing.request_identity
        self.assertEqual(ident(self.M, "gen-1"), (self.M, "openrouter"))
        self.assertEqual(ident(self.M, "req_1"), (self.M, "gateway"))
        self.assertEqual(ident("anthropic/claude-sonnet-5.5", "gen-1"),
                         ("claude-sonnet-5-5", "openrouter"))
        self.assertEqual(ident("claude-opus-5-6", "req_1"),
                         ("claude-opus-5-6", "anthropic"))

    def test_variants_are_their_own_products(self):
        self.assertIsNone(pricing.lookup("claude-opus-5-7:free"))
        self.assertIsNone(pricing.lookup("claude-opus-5-5:batch"))
        self.assertIsNone(pricing.lookup("anthropic/claude-opus-5.5:batch"))
        pricing.GATEWAY_HISTORY[self.M] = [["2026-12-01",
                                            {"input": 1.0, "output": 2.0}]]
        self.assertIsNone(self.cost(model=self.M + ":free"))
        self.assertIsNone(self.cost(model=self.M + "-mini"))

    def test_a_request_keeps_the_price_of_its_day(self):
        pricing.GATEWAY_HISTORY[self.M] = [
            ["2026-12-10", {"input": 1.0, "output": 2.0}],
            ["2026-12-20", {"input": 3.0, "output": 6.0}]]
        for day, want in (("2026-12-01", 1.0), ("2026-12-19", 1.0),
                          ("2026-12-20", 3.0), ("2027-01-05", 3.0)):
            self.assertEqual(self.cost(ts=day + "T00:00:00Z"), want, day)

    def test_prompt_size_and_time_tiers(self):
        pricing.GATEWAY_HISTORY[self.M] = [["2026-12-01", {
            "input": 1.0, "output": 2.0,
            "tiers": [{"min_prompt": 200000, "input": 2.0}]}]]
        self.assertAlmostEqual(self.cost(199999), 0.199999)
        self.assertAlmostEqual(self.cost(200000), 0.4)
        self.assertAlmostEqual(self.cost(0, cache_read=200000), 0.4)
        pricing.GATEWAY_HISTORY[self.M] = [["2026-12-01", {
            "input": 1.0, "output": 2.0,
            "tiers": [{"utc": [1500, 100], "input": 4.0}]}]]
        for hhmm, want in (("14:59", 1.0), ("15:00", 4.0), ("00:59", 4.0),
                           ("01:00", 1.0)):
            self.assertEqual(self.cost(ts="2026-12-20T%s:00Z" % hhmm), want)

    def test_a_tier_needs_every_condition_and_reads_utc(self):
        pricing.GATEWAY_HISTORY[self.M] = [
            ["2026-12-01", {"input": 1.0, "output": 2.0}],
            ["2026-12-20", {"input": 3.0, "output": 6.0, "tiers": [
                {"min_prompt": 200000, "utc": [1500, 1700], "input": 9.0}]}]]
        at = "2026-12-20T16:00:00Z"
        self.assertAlmostEqual(self.cost(1000, ts=at), 0.003)
        self.assertAlmostEqual(self.cost(200000, ts=at), 1.8)
        # 00:30+02:00 is still the 19th in UTC, before the price rose.
        self.assertEqual(self.cost(ts="2026-12-20T00:30:00+02:00"), 1.0)

    def test_the_group_key_follows_the_day_and_the_hour(self):
        pricing.GATEWAY_HISTORY[self.M] = [
            ["2026-12-01", {"input": 1.0, "output": 2.0, "tiers": [
                {"min_prompt": 200000, "input": 2.0},
                {"utc": [1500, 1700], "input": 5.0}]}],
            ["2026-12-20", {"input": 1.0, "output": 2.0}]]

        def key(ts, prompt):
            return pricing.gateway_tier(self.M, "openrouter", ts, prompt)
        self.assertNotEqual(key("2026-12-05T01:00:00Z", 1),
                            key("2026-12-05T01:00:00Z", 300000))
        self.assertNotEqual(key("2026-12-05T01:00:00Z", 1),
                            key("2026-12-05T16:00:00Z", 1))
        self.assertEqual(key("2026-12-21T01:00:00Z", 1),
                         key("2026-12-21T16:00:00Z", 300000))

    def test_cache_and_search_rates(self):
        pricing.GATEWAY_HISTORY[self.M] = [["2026-12-01", {
            "input": 1.0, "output": 2.0, "cache_read": 0.1,
            "cache_write": 1.5, "web_search": 0.02}]]
        self.assertAlmostEqual(
            self.cost(0, cache_read=10**6, cache_write=10**6, searches=2),
            0.1 + 1.5 + 0.04)
        # With no cache rates listed, cached tokens are ordinary input.
        pricing.GATEWAY_HISTORY[self.M] = [["2026-12-01",
                                            {"input": 1.0, "output": 2.0}]]
        self.assertAlmostEqual(
            self.cost(0, cache_read=10**6, cache_write=10**6), 2.0)

    def test_local_prices_win_and_are_the_only_ones_off_openrouter(self):
        pricing.GATEWAY_HISTORY[self.M] = [["2026-12-01",
                                            {"input": 1.0, "output": 2.0}]]
        self.assertIsNone(self.cost(provider="gateway"))
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "p.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"prices": {
                "openrouter": {self.M: [5.0, 6.0]},
                "gateway": {self.M: {"input": 7.0, "output": 8.0},
                            "acme/bad": {"input": -1, "output": 1}}}}, f)
        pricing.load_overrides(path)
        self.assertEqual(self.cost(), 5.0)
        self.assertEqual(self.cost(provider="gateway"), 7.0)
        self.assertIsNone(self.cost(provider="gateway", model="acme/bad"))
        self.assertEqual(pricing.lookup(self.M, provider="openrouter"),
                         (5.0, 6.0))


class AnnouncedRetirement(TableState):
    """A future retirement date is a deprecation, not a retirement yet."""

    def test_active_until_the_day(self):
        self.assertEqual(pricing.status("claude-opus-4-5-20251101",
                                        today="2027-01-21"), "active")
        self.assertEqual(pricing.status("claude-opus-4-5-20251101",
                                        today="2027-01-22"), "retired")
        self.assertEqual(pricing.retired_on("claude-opus-4-5"), "2027-01-22")


class WebSearchFee(unittest.TestCase):
    def test_ten_dollars_a_thousand(self):
        self.assertAlmostEqual(pricing.web_search_cost(1000), 10.0)
        self.assertEqual(pricing.web_search_cost(None), 0)


class CliCostAgreement(TableState):
    """These tables against Claude Code's own arithmetic.

    Each case is one model's line from a real transcript's `cost-state`
    record - the CLI's measured session total - with the token counts it was
    computed from (CLI 2.1.33x, 2026-11). Billing those counts here must give
    the CLI's figure. This is what caught Sonnet 5.5's cache reads at twice
    their rate and web searches not being billed at all; when a rate card
    changes, add a case rather than loosening the tolerance.
    """

    CASES = [
        # model, input, output, cache read, 5m write, 1h write, searches, CLI $
        ("claude-opus-5-5", 2196, 36596, 9906176, 0, 235184, 0,
         4.603411200000003),
        ("claude-sonnet-5-5", 64, 40601, 1761983, 285726, 0, 0,
         1.2966513000000002),
        # Every request short of 100K tokens: the totals are a session's sum,
        # so the short-prompt card is stated rather than inferred from them.
        ("claude-haiku-5-5", 12, 248, 116991, 0, 50879, 0, 0.01147091),
        ("claude-haiku-5-5", 29822, 2186, 0, 0, 0, 2, 0.0240752),
        ("claude-haiku-5-5", 649770, 45966, 0, 0, 0, 44, 0.5279600000000001),
    ]

    def test_matches_the_cli(self):
        pricing._IGNORE_MANAGED[0] = True      # list price, whatever the host
        for model, inp, out, cr, c5, c1, searches, want in self.CASES:
            rate = pricing.resolve(model)
            got = (pricing.cost_at(rate, inp, out, cr, c5, c1)
                   + pricing.web_search_cost(searches))
            self.assertAlmostEqual(got, want, places=7, msg=model)


class ManagedModelPricing(TableState):
    """Managed `modelPricing`: the rates the CLI itself bills at."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        pricing._IGNORE_MANAGED[0] = False

    def write(self, name, payload):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return path

    def test_an_override_row_is_used_exactly(self):
        path = self.write("managed-settings.json", {"modelPricing": {
            "overrides": {"claude-sonnet-4-6": {
                "input": 2.4, "output": 12, "cacheRead": 0.24,
                "cacheWrite": 3}}}})
        pricing.load_managed_pricing([path])
        # A dated snapshot and a Bedrock spelling of the model are covered.
        for model in ("claude-sonnet-4-6", "claude-sonnet-4-6-20260101"):
            rate = pricing.resolve(model, speed="fast", inference_geo="us")
            self.assertEqual((rate.inp, rate.out), (2.4, 12), model)
        cost = pricing.estimate_cost("claude-sonnet-4-6", 1_000_000, 0,
                                     1_000_000, 1_000_000, 1_000_000)
        self.assertAlmostEqual(cost, 2.4 + 0.24 + 3 + 3)
        self.assertTrue(pricing.managed_pricing_active())

    def test_split_write_keys(self):
        path = self.write("m.json", {"modelPricing": {"overrides": {
            "claude-opus-5-5": {"input": 4, "output": 20, "cacheRead": 0.2,
                                "cacheWrite5m": 5, "cacheWrite1h": 8}}}})
        pricing.load_managed_pricing([path])
        self.assertAlmostEqual(pricing.estimate_cost(
            "claude-opus-5-5", 0, 0, 0, 1_000_000, 1_000_000), 13.0)

    def test_multiplier_scales_models_without_a_row(self):
        path = self.write("m.json", {"modelPricing": {"multiplier": 0.5}})
        pricing.load_managed_pricing([path])
        self.assertEqual(pricing.lookup("claude-opus-5-5"), (2.0, 10.0))
        self.assertEqual(pricing.lookup("claude-opus-5-5", speed="fast"),
                         (4.0, 20.0))

    def test_a_partial_row_is_skipped(self):
        path = self.write("m.json", {"modelPricing": {"overrides": {
            "claude-opus-5-5": {"input": 1, "output": 2}}}})
        pricing.load_managed_pricing([path])
        self.assertEqual(pricing.lookup("claude-opus-5-5"), (4.0, 20.0))
        self.assertFalse(pricing.managed_pricing_active())

    def test_an_unknown_id_becomes_priced(self):
        path = self.write("m.json", {"modelPricing": {"overrides": {
            "acme/house-model": {"input": 1, "output": 2, "cacheRead": 0.1,
                                 "cacheWrite": 1.25}}}})
        pricing.load_managed_pricing([path])
        self.assertEqual(pricing.lookup("acme/house-model"), (1, 2))

    def test_drop_ins_win_over_the_base_file(self):
        base = self.write("a.json", {"modelPricing": {"multiplier": 0.5}})
        drop = self.write("b.json", {"modelPricing": {"multiplier": 0.8}})
        pricing.load_managed_pricing([base, drop])
        self.assertEqual(pricing.lookup("claude-opus-5-5"), (3.2, 16.0))

    def test_local_file_can_opt_out(self):
        path = self.write("m.json", {"modelPricing": {"multiplier": 0.5}})
        pricing.load_managed_pricing([path])
        pricing.load_overrides(self.write("local.json",
                                          {"ignore_managed_pricing": True}))
        self.assertEqual(pricing.lookup("claude-opus-5-5"), (4.0, 20.0))

    def test_paths_cover_drop_ins(self):
        d = os.path.join(self.tmp, "ClaudeCode")
        os.makedirs(os.path.join(d, "managed-settings.d"))
        open(os.path.join(d, "managed-settings.d", "10-rates.json"), "w").close()
        paths = pricing.managed_settings_paths([d])
        self.assertEqual([os.path.basename(p) for p in paths],
                         ["managed-settings.json", "10-rates.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
