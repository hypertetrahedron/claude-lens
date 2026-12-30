"""Tests for openrouter.py. Nothing here touches the network.

Run with:  python test_openrouter.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db                               # noqa: E402
import openrouter                       # noqa: E402
import pricing                          # noqa: E402

LISTED = {"id": "acme/model-1", "pricing": {
    "prompt": "0.000002", "completion": "0.000006",
    "input_cache_read": "0.0000005", "web_search": "0.005",
    "overrides": [{"min_prompt_tokens": 200000, "prompt": "0.000004"},
                  {"utc_start": 1500, "utc_end": 100, "prompt": "0.000001"}]}}


class Prices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="claude-lens-or-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "prices.json")

    def update(self, day, *models):
        return openrouter.update_prices(
            self.path, get=lambda p: {"data": list(models)}, today=day)

    def saved(self):
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)["models"]

    def test_card(self):
        self.assertEqual(openrouter.card(LISTED["pricing"]), {
            "input": 2.0, "output": 6.0, "cache_read": 0.5,
            "web_search": 0.005,
            "tiers": [{"input": 4.0, "min_prompt": 200000},
                      {"input": 1.0, "utc": [1500, 100]}]})
        # -1 is the auto-router's "it depends", not a price
        self.assertIsNone(openrouter.card({"prompt": "-1",
                                           "completion": "-1"}))

    def test_history_grows_only_when_a_price_moves(self):
        dearer = {"id": LISTED["id"], "pricing": dict(
            LISTED["pricing"], prompt="0.000003")}
        self.assertEqual(self.update("2026-12-01", LISTED)["new"], 1)
        s = self.update("2026-12-02", LISTED)
        self.assertEqual((s["new"], s["changed"]), (0, 0))
        self.assertEqual(self.update("2026-12-03", dearer)["changed"], 1)
        # A model that leaves the list keeps the prices it had.
        self.update("2026-12-04", {"id": "acme/other",
                                   "pricing": LISTED["pricing"]})
        self.assertEqual([d for d, _ in self.saved()["acme/model-1"]],
                         ["2026-12-01", "2026-12-03"])

    def test_pricing_reads_what_this_writes(self):
        self.addCleanup(pricing.load_gateway_prices)
        self.update("2026-12-01", LISTED)
        pricing.load_gateway_prices(self.path)
        self.assertEqual(pricing.gateway_card(
            "acme/model-1", "openrouter", "2026-12-05T12:00:00Z",
            250000)["input"], 4.0)

    def test_an_unreadable_history_is_not_overwritten(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{broken")
        with self.assertRaises(ValueError):
            self.update("2026-12-01", LISTED)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")


class Charges(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="claude-lens-or-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "metrics.db")
        self.con = db.connect(self.path)
        self.addCleanup(self.con.close)
        for i, (rid, provider) in enumerate((
                ("gen-1", "openrouter"), ("gen-2", "openrouter"),
                ("req_3", "anthropic"))):
            db.upsert_request(self.con, {
                "request_id": rid, "provider": provider,
                "model": "acme/model-1", "ts": "2026-12-0%dT00:00:00Z" % (i + 1),
                "input_tokens": 1000}, "otel")
        self.con.commit()

    def test_only_openrouter_requests_are_asked_about_once(self):
        self.assertEqual(openrouter.pending(self.con), ["gen-2", "gen-1"])
        asked = []

        def get(path, key):
            asked.append((path, key))
            return {"data": {"total_cost": 0.25, "provider_name": "Acme"}}
        s = openrouter.fetch_charges(self.con, "k", ["gen-1"], get)
        self.assertEqual((s["found"], s["usd"]), (1, 0.25))
        self.assertEqual(asked, [("/generation?id=gen-1", "k")])
        self.assertEqual(openrouter.pending(self.con), ["gen-2"])
        self.assertEqual(self.con.execute(
            "SELECT cost_usd, cost_est FROM billed_requests "
            "WHERE request_id = 'gen-1'").fetchone(), (0.25, 0))

    def test_an_unknown_request_is_given_up_on(self):
        def get(path, key):
            raise openrouter.ApiError(404, "HTTP 404")
        for _ in range(openrouter.MAX_MISSING):
            self.assertIn("gen-1", openrouter.pending(self.con))
            openrouter.fetch_charges(self.con, "k", ["gen-1"], get)
        self.assertNotIn("gen-1", openrouter.pending(self.con))

    def test_a_bad_key_stops_and_a_server_error_does_not(self):
        def failing(status):
            def get(path, key):
                raise openrouter.ApiError(status, "HTTP %d" % status)
            return get
        s = openrouter.fetch_charges(self.con, "k", ["gen-1", "gen-2"],
                                     failing(500))
        self.assertEqual(s["failed"], 2)
        with self.assertRaises(openrouter.ApiError):
            openrouter.fetch_charges(self.con, "k", ["gen-1"], failing(401))
        self.assertEqual(len(openrouter.pending(self.con)), 2)

    def test_byok_adds_what_the_host_billed(self):
        self.assertEqual(openrouter.charge_of(
            {"total_cost": 0.5, "is_byok": True,
             "upstream_inference_cost": 1.0}), 1.5)
        self.assertEqual(openrouter.charge_of(
            {"total_cost": 0.5, "upstream_inference_cost": 1.0}), 0.5)
        self.assertIsNone(openrouter.charge_of(
            {"total_cost": 0.5, "is_byok": True}))

    def test_a_later_miss_does_not_erase_a_charge(self):
        def miss(path, key):
            raise openrouter.ApiError(404, "HTTP 404")
        openrouter.fetch_charges(self.con, "k", ["gen-1"], lambda p, k: {
            "data": {"total_cost": 0.25, "provider_name": "Acme"}})
        openrouter.fetch_charges(self.con, "k", ["gen-1"], miss)
        self.assertEqual(self.con.execute(
            "SELECT cost_usd, upstream FROM request_charges").fetchall(),
            [(0.25, "Acme")])

    def test_no_key_sends_nothing(self):
        saved = os.environ.pop(openrouter.KEY_VAR, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, openrouter.KEY_VAR, saved)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(openrouter.main(
                ["charges", "--db", self.path]), 2)
            self.assertEqual(openrouter.main(
                ["charges", "--dry-run", "--db", self.path]), 0)
        self.assertIn(openrouter.KEY_VAR, err.getvalue())
        self.assertIn("2 request(s)", out.getvalue())


class Fetch(unittest.TestCase):
    def test_retries_wait_as_told_then_give_up(self):
        waits = []

        def refuse(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 429, "slow down",
                                         {"Retry-After": "7"}, None)
        with self.assertRaises(openrouter.ApiError) as caught:
            openrouter.fetch("/models", sleep=waits.append, opener=refuse)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(waits, [7] * (openrouter.RETRIES - 1))

    def test_headers_carry_the_key_and_nothing_personal(self):
        seen = {}

        def opener(req, timeout):
            seen.update(req.header_items())
            # What urllib copies onto a redirected request.
            self.assertNotIn("Authorization", req.headers)
            return io.BytesIO(b"{}")
        openrouter.fetch("/models", key="k", opener=opener)
        self.assertEqual(seen, {"User-agent": "claude-lens",
                                "Accept": "application/json",
                                "Authorization": "Bearer k"})


    def test_a_malformed_key_is_refused_without_being_quoted(self):
        with self.assertRaises(openrouter.ApiError) as caught:
            openrouter.fetch("/x", key="sec\nret", opener=None)
        self.assertNotIn("sec", str(caught.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
