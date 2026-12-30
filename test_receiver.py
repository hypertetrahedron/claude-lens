"""Tests for the OTel receiver and the SessionEnd hook.

Run with `python3 test_receiver.py`.

Synthetic OTLP/HTTP JSON payloads go through `receiver.handle_record` into a
temporary database, and the stored rows are checked. Columns that a newer
schema adds are asserted only when the database actually has them, so this is
green both before and after the schema lands; whatever was skipped is printed
at the end rather than passing in silence.
"""
import gzip
import http.client
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import struct
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db                                             # noqa: E402
import jsonl_ingest
import sources
import otlp_proto
import receiver                                       # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(BASE, "hooks", "session_end_hook.py")

SKIPPED = set()          # "table.column" pairs this schema does not have yet


def tearDownModule():
    if SKIPPED:
        print("\nColumns not in this schema, assertions skipped: "
              + ", ".join(sorted(SKIPPED)))
    else:
        print("\nAll schema v%d columns present; nothing skipped."
              % db.SCHEMA_VERSION)


def record(body, attrs):
    """A synthetic OTLP/HTTP JSON log record."""
    def value(v):
        if isinstance(v, bool):
            return {"boolValue": v}
        if isinstance(v, int):
            return {"intValue": str(v)}     # OTLP/JSON sends ints as strings
        if isinstance(v, float):
            return {"doubleValue": v}
        return {"stringValue": str(v)}
    return {"body": {"stringValue": body},
            "attributes": [{"key": k, "value": value(v)}
                           for k, v in attrs.items() if v is not None]}


class ReceiverCase(unittest.TestCase):
    """A temp database plus the helpers for schema-tolerant assertions."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lens-receiver-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        receiver.reset_column_cache()
        self.addCleanup(receiver.reset_column_cache)
        self.con = db.connect(os.path.join(self.dir, "metrics.db"))
        self.addCleanup(self.con.close)

    def feed(self, body, attrs):
        receiver.handle_record(self.con, record(body, attrs))
        self.con.commit()

    def row(self, table, key_col, key):
        cols = sorted(receiver.columns(self.con, table))
        r = self.con.execute(
            "SELECT %s FROM %s WHERE %s=?" % (",".join(cols), table, key_col),
            (key,)).fetchone()
        return dict(zip(cols, r)) if r else None

    def check(self, table, row, expected):
        """Assert every expected column, skipping ones the schema lacks."""
        have = receiver.columns(self.con, table)
        for col, want in expected.items():
            if col not in have:
                SKIPPED.add("%s.%s" % (table, col))
                continue
            self.assertEqual(row[col], want, "%s.%s" % (table, col))


class ApiRequest(ReceiverCase):
    ATTRS = {
        "event.timestamp": "2026-09-01T10:00:00.000Z",
        "session.id": "sess-1",
        "prompt.id": "prompt-1",
        "model": "claude-sonnet-4-5-20250929",
        "cost_usd": 0.0123,
        "duration_ms": 4200,
        "input_tokens": 100,
        "output_tokens": 250,
        "cache_read_tokens": 9000,
        "cache_creation_tokens": 400,
        "request_id": "req_abc",
        "speed": "fast",
        "effort": "high",
        "query_source": "repl_main_thread",
        "agent.name": "Explore",
    }

    def test_core_columns(self):
        self.feed("claude_code.api_request", self.ATTRS)
        r = self.row("api_requests", "request_id", "req_abc")
        self.assertIsNotNone(r)
        self.assertEqual(r["prompt_id"], "prompt-1")
        self.assertEqual(r["session_id"], "sess-1")
        self.assertEqual(r["input_tokens"], 100)
        self.assertEqual(r["output_tokens"], 250)
        self.assertEqual(r["cache_read_tokens"], 9000)
        self.assertEqual(r["cache_create_tokens"], 400)
        self.assertAlmostEqual(r["cost_usd"], 0.0123)
        self.assertEqual(r["duration_ms"], 4200)
        # agent.name is the subagent *type*; agent_name holds the CLI's
        # agentId, which only a transcript knows. Storing the type here
        # replaced the id and broke the join to the agents table.
        self.assertIsNone(r["agent_name"])
        self.assertEqual(r["source"], "otel")
        self.assertEqual(r["model_raw"], "claude-sonnet-4-5-20250929")

    def test_new_columns(self):
        self.feed("claude_code.api_request", self.ATTRS)
        r = self.row("api_requests", "request_id", "req_abc")
        self.check("api_requests", r, {
            "effort": "high",
            "speed": "fast",
            # input + cache_read + cache_create
            "context_tokens": 9500,
            "cost_basis": receiver.cost_basis(),
            "error": None,
        })

    def test_cost_from_micros(self):
        attrs = dict(self.ATTRS)
        del attrs["cost_usd"]
        attrs["cost_usd_micros"] = 12300
        self.feed("claude_code.api_request", attrs)
        r = self.row("api_requests", "request_id", "req_abc")
        self.assertAlmostEqual(r["cost_usd"], 0.0123)

    def test_client_request_id_is_the_fallback_key(self):
        attrs = dict(self.ATTRS)
        del attrs["request_id"]
        attrs["client_request_id"] = "cli-uuid-1"
        self.feed("claude_code.api_request", attrs)
        self.assertIsNotNone(self.row("api_requests", "request_id",
                                      "cli-uuid-1"))

    def test_no_id_stores_nothing(self):
        attrs = dict(self.ATTRS)
        del attrs["request_id"]
        self.feed("claude_code.api_request", attrs)
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM api_requests")
            .fetchone()[0], 0)

    def test_agent_name_stays_null_but_the_type_survives_in_query_source(self):
        """The type used to be written into agent_name, which is the CLI's
        agentId column and the only thing that joins the agents table (see
        CLAUDE.md's schema v9 note - it turned 36 distinct ids into 3 type
        names and broke every join). request_row() must never write it there
        again, and losing the type outright would be just as bad, so it has
        to still be readable off query_source.
        """
        attrs = dict(self.ATTRS, request_id="req_sub",
                    query_source="agent:builtin:general-purpose")
        self.feed("claude_code.api_request", attrs)
        r = self.row("api_requests", "request_id", "req_sub")
        self.assertIsNone(r["agent_name"])
        self.assertEqual(r["query_source"], "agent:builtin:general-purpose")
        self.assertTrue(db.is_subagent_qs(r["query_source"]))

    def test_speed_normal_is_stored_as_standard(self):
        """OTel's word for "not fast" is "normal"; the transcript's is
        "standard", and build_dashboard's switch detector and the fast-mode
        price multiplier both compare against the transcript's spelling.
        Storing OTel's own word here would fork live data into two spellings
        of the same thing that nothing joins - test_core_columns never
        exercises this because its fixture already uses "fast".
        """
        attrs = dict(self.ATTRS, request_id="req_speed", speed="normal")
        self.feed("claude_code.api_request", attrs)
        r = self.row("api_requests", "request_id", "req_speed")
        self.check("api_requests", r, {"speed": "standard"})


class ApiError(ReceiverCase):
    ATTRS = {
        "event.timestamp": "2026-09-01T10:05:00.000Z",
        "session.id": "sess-1",
        "prompt.id": "prompt-1",
        "model": "claude-sonnet-4-5-20250929",
        "error": "Overloaded",
        "status_code": 529,
        "duration_ms": 800,
        "attempt": 2,
        "request_id": "req_err",
    }

    def test_row_with_error_and_zero_tokens(self):
        self.feed("claude_code.api_error", self.ATTRS)
        r = self.row("api_requests", "request_id", "req_err")
        self.assertIsNotNone(r)
        self.assertEqual(r["input_tokens"], 0)
        self.assertEqual(r["output_tokens"], 0)
        self.assertEqual(r["cost_usd"], 0.0)
        self.assertEqual(r["duration_ms"], 800)
        self.check("api_requests", r, {"error": "529: Overloaded",
                                       "context_tokens": 0})

    def test_no_request_id_is_dropped(self):
        attrs = dict(self.ATTRS)
        del attrs["request_id"]
        self.feed("claude_code.api_error", attrs)
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM api_requests")
            .fetchone()[0], 0)

    def test_error_never_zeroes_a_successful_row(self):
        self.feed("claude_code.api_request", dict(ApiRequest.ATTRS,
                                                  **{"request_id": "req_err"}))
        self.feed("claude_code.api_error", self.ATTRS)
        r = self.row("api_requests", "request_id", "req_err")
        self.assertEqual(r["output_tokens"], 250)
        self.check("api_requests", r, {"error": "529: Overloaded"})


class ToolResult(ReceiverCase):
    ATTRS = {
        "event.timestamp": "2026-09-01T10:06:00.000Z",
        "session.id": "sess-1",
        "prompt.id": "prompt-1",
        "tool_name": "Bash",
        "tool_use_id": "toolu_1",
        "success": "false",
        "duration_ms": 1500,
        "error_type": "Error:ENOENT",
        "tool_input_size_bytes": 220,
        "tool_result_size_bytes": 40960,
    }

    def test_stores_sizes_and_failure(self):
        self.feed("claude_code.tool_result", self.ATTRS)
        r = self.row("tool_calls", "tool_use_id", "toolu_1")
        self.assertIsNotNone(r)
        self.assertEqual(r["tool_name"], "Bash")
        self.assertEqual(r["source"], "otel")
        self.check("tool_calls", r, {
            "input_bytes": 220,
            "result_bytes": 40960,
            "duration_ms": 1500,
            "is_error": 1,
            "error_type": "Error:ENOENT",
        })

    def test_success_is_not_an_error(self):
        self.feed("claude_code.tool_result",
                  dict(self.ATTRS, success="true", error_type=None))
        r = self.row("tool_calls", "tool_use_id", "toolu_1")
        self.check("tool_calls", r, {"is_error": 0})

    def test_no_tool_use_id_is_dropped(self):
        attrs = dict(self.ATTRS)
        del attrs["tool_use_id"]
        self.feed("claude_code.tool_result", attrs)
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM tool_calls")
            .fetchone()[0], 0)


class UserPrompt(ReceiverCase):
    BASE_ATTRS = {
        "event.timestamp": "2026-09-01T09:59:00.000Z",
        "session.id": "sess-1",
        "prompt.id": "prompt-1",
        "prompt": "add a test for the receiver",
        "prompt_length": 27,
    }

    def test_human_prompt(self):
        self.feed("claude_code.user_prompt", self.BASE_ATTRS)
        r = self.row("prompts", "prompt_id", "prompt-1")
        self.assertEqual(r["text"], "add a test for the receiver")
        self.assertEqual(r["injected"], 0)
        self.check("prompts", r, {"kind": "human"})

    def test_command_prompt(self):
        self.feed("claude_code.user_prompt",
                  dict(self.BASE_ATTRS, command_name="compact",
                       command_source="builtin"))
        r = self.row("prompts", "prompt_id", "prompt-1")
        self.check("prompts", r, {"kind": "command"})

    def test_known_command_kinds(self):
        self.assertEqual(receiver.prompt_kind(0, "loop", "builtin"), "loop")
        self.assertEqual(receiver.prompt_kind(0, "schedule", "builtin"),
                         "scheduled")
        self.assertEqual(receiver.prompt_kind(1, None, None), "other")
        self.assertEqual(receiver.prompt_kind(0, None, None), "human")

    def test_injected_prompt_folds_into_the_human_one(self):
        self.feed("claude_code.user_prompt", self.BASE_ATTRS)
        injected = receiver.INJECTED_PREFIXES[0] + " something"
        self.feed("claude_code.user_prompt",
                  dict(self.BASE_ATTRS, **{"prompt.id": "prompt-2",
                                           "prompt": injected,
                                           "event.timestamp":
                                               "2026-09-01T10:01:00.000Z"}))
        r = self.row("prompts", "prompt_id", "prompt-2")
        self.assertEqual(r["injected"], 1)
        self.assertEqual(r["canonical_id"], "prompt-1")


class CostBasis(unittest.TestCase):
    """modelPricing counts only from managed settings (the CLI ignores it
    anywhere else), so the tests point cost_basis at files of their own."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lens-settings-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self._env = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = self.dir
        self.addCleanup(self._restore)

    def _restore(self):
        if self._env is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = self._env
        receiver._basis["at"] = 0.0

    def write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        receiver._basis["at"] = 0.0     # force a re-read
        return path

    def test_list_by_default(self):
        p = self.write("managed-settings.json",
                       {"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "1"}})
        self.assertEqual(receiver.cost_basis(paths=[p]), "list")

    def test_a_gateway_request_is_routed_and_declares_no_basis(self):
        row = receiver.request_row({"model": "acme/model-1", "cost_usd": 1.0},
                                   "gen-1", "p", "s", "2026-12-01T00:00:00Z")
        self.assertEqual((row["model"], row["provider"], row["cost_basis"]),
                         ("acme/model-1", "openrouter", None))

    def test_contracted_with_managed_model_pricing(self):
        p = self.write("managed-settings.json",
                       {"modelPricing": {"multiplier": 0.85}})
        self.assertEqual(receiver.cost_basis(paths=[p]), "contracted")

    def test_user_settings_model_pricing_does_not_count(self):
        # The CLI ignores modelPricing in user settings, so its cost_usd is
        # still list price and labelling it "contracted" would be wrong.
        self.write("settings.json", {"modelPricing": {"multiplier": 0.85}})
        self.assertEqual(receiver.cost_basis(), "list")

    def test_default_paths_are_the_managed_ones(self):
        self.assertEqual(receiver.pricing.managed_settings_paths(),
                         receiver.pricing.managed_settings_paths())
        for p in receiver.pricing.managed_settings_paths():
            self.assertNotEqual(os.path.basename(p), "settings.json")

    def test_missing_settings_file_is_list(self):
        receiver._basis["at"] = 0.0
        self.assertEqual(receiver.cost_basis(
            paths=[os.path.join(self.dir, "none.json")]), "list")

    def test_result_is_cached(self):
        p = self.write("managed-settings.json",
                       {"modelPricing": {"multiplier": 0.85}})
        self.assertEqual(receiver.cost_basis(paths=[p]), "contracted")
        os.remove(p)
        # No re-read inside the TTL, so the answer is unchanged.
        self.assertEqual(receiver.cost_basis(paths=[p]), "contracted")


class ReconcileLocking(ReceiverCase):
    """Where _db_lock is held, and where it deliberately is not.

    The lock exists for `_con`, which every ThreadingHTTPServer handler thread
    shares. It was also being held across the whole reconcile, so directory
    discovery and an os.stat per transcript blocked incoming telemetry for the
    length of a full ingest. The ingest writes on its own connection, so
    SQLite's one-writer rule already serialises it.
    """

    def setUp(self):
        super().setUp()
        self._real_run = jsonl_ingest.run
        self._real_load = sources.SourceConfig.load
        self._real_con = receiver._con
        receiver._con = self.con
        def restore():
            jsonl_ingest.run = self._real_run
            sources.SourceConfig.load = self._real_load
            receiver._con = self._real_con
        self.addCleanup(restore)
        sources.SourceConfig.load = staticmethod(lambda *a, **k: _NoHosts())

    def test_the_ingest_does_not_run_under_the_lock(self):
        """A held lock here stalls every POST for the length of the pass."""
        seen = {}

        def fake_run(*a, **kw):
            seen["locked"] = receiver._db_lock.locked()
            return {"scanned": 0, "ingested": 0}

        jsonl_ingest.run = fake_run
        receiver.reconcile(os.path.join(self.dir, "metrics.db"))
        self.assertIs(seen["locked"], False)

    def test_the_lock_is_free_again_afterwards(self):
        """_note_schema_version takes it after the ingest; it must give it back."""
        jsonl_ingest.run = lambda *a, **kw: {"scanned": 0, "ingested": 0}
        receiver.reconcile(os.path.join(self.dir, "metrics.db"))
        self.assertFalse(receiver._db_lock.locked())

    def test_a_failing_ingest_does_not_strand_the_lock(self):
        """An exception out of run() must not leave every POST blocked."""
        def boom(*a, **kw):
            raise RuntimeError("ingest exploded")

        jsonl_ingest.run = boom
        with self.assertRaises(RuntimeError):
            receiver.reconcile(os.path.join(self.dir, "metrics.db"))
        self.assertFalse(receiver._db_lock.locked())


class _NoHosts:
    """Stand-in SourceConfig: no remotes, so reconcile skips the SSH branch."""

    def hosts(self):
        return []


class Fingerprint(ReceiverCase):
    def test_changes_only_when_rows_arrive(self):
        first = receiver.data_fingerprint(self.con)
        self.assertEqual(first, receiver.data_fingerprint(self.con))
        receiver.handle_record(self.con, record("claude_code.api_request",
                                                ApiRequest.ATTRS))
        self.con.commit()
        second = receiver.data_fingerprint(self.con)
        self.assertNotEqual(first, second)
        # The same request again is an update, not an insert: neither the count
        # nor the max rowid moves, and no rebuild is triggered.
        receiver.handle_record(self.con, record("claude_code.api_request",
                                                ApiRequest.ATTRS))
        self.con.commit()
        self.assertEqual(second, receiver.data_fingerprint(self.con))

    def test_covers_every_table_the_dashboard_reads(self):
        # agents and session_events are included because a reconcile can add
        # nothing but those (a subagent launch, a compaction) and the page has
        # something new to show for each.
        self.assertEqual(set(receiver.FINGERPRINT_TABLES),
                         {"api_requests", "prompts", "tool_calls", "edits",
                          "agents", "session_events", "request_charges"})

    def test_a_charge_filling_an_existing_row_is_noticed(self):
        self.con.execute("INSERT INTO request_charges (request_id, missing) "
                         "VALUES ('gen-1', 1)")
        before = receiver.data_fingerprint(self.con)
        self.con.execute("UPDATE request_charges SET cost_usd = 0.5")
        self.assertNotEqual(receiver.data_fingerprint(self.con), before)

    def test_missing_fingerprint_table_contributes_none(self):
        self.con.execute("DROP TABLE session_events")
        self.con.commit()
        receiver.reset_column_cache()
        fp = receiver.data_fingerprint(self.con)
        self.assertEqual(len(fp), len(receiver.FINGERPRINT_TABLES))
        self.assertIsNone(fp[receiver.FINGERPRINT_TABLES.index("session_events")])


TRANSCRIPT = [
    {"type": "user", "sessionId": "hook-sess", "cwd": "/tmp/proj",
     "promptId": "hook-prompt", "uuid": "u1",
     "timestamp": "2026-09-01T12:00:00.000Z",
     "origin": {"kind": "human"},
     "message": {"role": "user", "content": "hello from a hook test"}},
    {"type": "assistant", "sessionId": "hook-sess", "promptId": "hook-prompt",
     "requestId": "req_hook", "timestamp": "2026-09-01T12:00:05.000Z",
     "message": {"model": "claude-sonnet-4-5-20250929",
                 "usage": {"input_tokens": 12, "output_tokens": 34,
                           "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0}}},
]


class SessionEndHook(unittest.TestCase):
    """The hook is run as a real subprocess: stdin handling is the point."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lens-hook-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.db = os.path.join(self.dir, "metrics.db")
        proj = os.path.join(self.dir, "projects", "-tmp-proj")
        os.makedirs(proj)
        self.transcript = os.path.join(proj, "hook-sess.jsonl")
        with open(self.transcript, "w", encoding="utf-8") as f:
            for entry in TRANSCRIPT:
                f.write(json.dumps(entry) + "\n")

    def run_hook(self, payload):
        return subprocess.run(
            [sys.executable, HOOK, "--db", self.db, "--no-build"],
            input=json.dumps(payload), capture_output=True, text=True,
            timeout=120)

    def test_ingests_the_transcript_named_on_stdin(self):
        proc = self.run_hook({"session_id": "hook-sess",
                              "transcript_path": self.transcript,
                              "cwd": "/tmp/proj",
                              "hook_event_name": "SessionEnd",
                              "reason": "clear"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "hooks must not write to stdout")
        con = db.connect(self.db)
        self.addCleanup(con.close)
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM prompts WHERE prompt_id=?",
                        ("hook-prompt",)).fetchone()[0], 1)
        r = con.execute("SELECT output_tokens FROM api_requests "
                        "WHERE request_id=?", ("req_hook",)).fetchone()
        self.assertIsNotNone(r, "the assistant turn should have been ingested")
        self.assertEqual(r[0], 34)

    def test_missing_transcript_still_exits_zero(self):
        proc = self.run_hook({"session_id": "gone",
                              "transcript_path": os.path.join(self.dir,
                                                              "nope.jsonl")})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_bad_arguments_still_exit_zero(self):
        """argparse raises SystemExit(2), which `except Exception` misses."""
        proc = subprocess.run(
            [sys.executable, HOOK, "--db", self.db, "--no-such-flag"],
            input="{}", capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_garbage_stdin_still_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, HOOK, "--db", self.db, "--no-build"],
            input="not json at all", capture_output=True, text=True,
            timeout=120)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_empty_stdin_still_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, HOOK, "--db", self.db, "--no-build"],
            input="", capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_payload_parsing(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("session_end_hook", HOOK)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        import io as _io
        self.assertEqual(mod.read_payload(_io.StringIO('{"a": 1}')), {"a": 1})
        self.assertEqual(mod.read_payload(_io.StringIO("[]")), {})
        self.assertEqual(mod.read_payload(_io.StringIO("  ")), {})
        self.assertEqual(mod.read_payload(_io.StringIO("{oops")), {})


class HttpSurface(unittest.TestCase):
    """The real request path, not handle_record() called directly.

    Every other test in this file drives receiver.handle_record straight, so
    none of them would notice a wrong path, a missing gzip decode, or one of
    the hardening checks (Origin, content type, size cap) silently dropped -
    all of which return 200 while quietly ingesting nothing, which is
    indistinguishable from telemetry that simply stopped arriving.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lens-receiver-http-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        receiver.reset_column_cache()
        self.addCleanup(receiver.reset_column_cache)
        # These tests deliberately send the requests the receiver is meant to
        # refuse, and every refusal is logged. receiver.log is the *live*
        # service's log, so without this a test run leaves warnings there that
        # read exactly like a real page attacking localhost:4318 - the one
        # place someone would look to find out whether that had happened.
        receiver.log.propagate = False
        self._old_level = receiver.log.level
        receiver.log.setLevel(logging.CRITICAL)
        self.addCleanup(receiver.log.setLevel, self._old_level)
        # do_POST reads these two module globals directly (see receiver.py's
        # Handler), so the real HTTP path can only be tested by pointing them
        # at a temp database the way main() would, then restoring them.
        self._old_con = receiver._con
        self._old_lock = receiver._db_lock
        receiver._con = db.connect(os.path.join(self.dir, "metrics.db"),
                                   cross_thread=True)
        receiver._db_lock = threading.Lock()
        self.server = HTTPServer(("127.0.0.1", 0), receiver.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        # shutdown()+server_close() release the ephemeral port even if a test
        # fails partway through; join() with a timeout keeps a misbehaving
        # handler from hanging the whole suite instead of just this test.
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        receiver._con.close()
        receiver._con = self._old_con
        receiver._db_lock = self._old_lock

    def payload(self):
        rec = record("claude_code.api_request",
                     dict(ApiRequest.ATTRS, request_id="req_http"))
        return json.dumps(
            {"resourceLogs": [{"scopeLogs": [{"logRecords": [rec]}]}]}
        ).encode("utf-8")

    def post(self, path, body, headers=None):
        """POST `body` and return (status, response bytes).

        A short client-side timeout so a hang in do_POST fails this test
        instead of the whole suite.
        """
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = {"Content-Type": "application/json"}
            if headers:
                hdrs.update(headers)
            conn.request("POST", path, body=body, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def count(self):
        return receiver._con.execute(
            "SELECT COUNT(*) FROM api_requests").fetchone()[0]

    def test_a_plain_post_is_ingested(self):
        status, _ = self.post("/v1/logs", self.payload())
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 1)

    def test_gzip_encoded_body_is_decoded_and_ingested(self):
        status, _ = self.post("/v1/logs", gzip.compress(self.payload()),
                              headers={"Content-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 1)

    def test_a_wrong_path_is_ignored(self):
        """200 (it might be some other OTLP signal this receiver does not
        collect), but nothing must land in the database - the only half of
        this that a drifted path check would get silently wrong.
        """
        status, _ = self.post("/v1/traces", self.payload())
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 0)

    def test_an_origin_header_is_rejected(self):
        """A page the user has open can fetch() to 127.0.0.1; a real
        OTLP/HTTP exporter never sends this header at all."""
        status, _ = self.post("/v1/logs", self.payload(),
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.count(), 0)

    def test_a_non_json_content_type_is_rejected(self):
        status, _ = self.post("/v1/logs", self.payload(),
                              headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        self.assertEqual(self.count(), 0)

    def test_an_over_cap_content_length_is_rejected(self):
        """Rejected off the declared header alone, before a byte of the body
        is read - so this does not actually send MAX_BODY_BYTES of data."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/v1/logs", skip_accept_encoding=True)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length",
                          str(receiver.MAX_BODY_BYTES + 1))
            conn.endheaders()
            resp = conn.getresponse()
            status = resp.status
            resp.read()
        finally:
            conn.close()
        self.assertEqual(status, 413)
        self.assertEqual(self.count(), 0)

    def test_a_chunked_body_is_decoded_and_ingested(self):
        """No Content-Length at all: it used to be read as an empty body."""
        body = self.payload()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/v1/logs",
                         body=iter([body[:50], body[50:200], body[200:]]),
                         headers={"Content-Type": "application/json"},
                         encode_chunked=True)
            resp = conn.getresponse()
            status = resp.status
            resp.read()
        finally:
            conn.close()
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 1)

    def test_a_chunked_body_past_the_cap_is_rejected(self):
        old = receiver.MAX_BODY_BYTES
        receiver.MAX_BODY_BYTES = 100
        self.addCleanup(setattr, receiver, "MAX_BODY_BYTES", old)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/v1/logs", body=iter([b"x" * 60, b"x" * 60]),
                         headers={"Content-Type": "application/json"},
                         encode_chunked=True)
            resp = conn.getresponse()
            status = resp.status
            resp.read()
        finally:
            conn.close()
        self.assertEqual(status, 413)

    def test_a_failed_batch_leaves_no_transaction_open(self):
        """_con is shared: a half batch must be rolled back, not left for the
        next good POST to commit while its own sender was told 500."""
        recs = [record("claude_code.api_request",
                       dict(ApiRequest.ATTRS, request_id="req_half_%d" % i))
                for i in range(2)]
        body = json.dumps(
            {"resourceLogs": [{"scopeLogs": [{"logRecords": recs}]}]}
        ).encode("utf-8")
        real = receiver.handle_record
        calls = []

        def flaky(con, rec):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("second record exploded")
            return real(con, rec)

        receiver.handle_record = flaky
        self.addCleanup(setattr, receiver, "handle_record", real)
        status, _ = self.post("/v1/logs", body)
        self.assertEqual(status, 500)
        self.assertFalse(receiver._con.in_transaction)
        self.assertEqual(self.count(), 0)
        # Another connection can take the write lock straight away.
        path = os.path.join(self.dir, "metrics.db")
        other = sqlite3.connect(path, timeout=0.5)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()
        # ... and the next good POST carries only its own record.
        receiver.handle_record = real
        status, _ = self.post("/v1/logs", self.payload())
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 1)


class OriginLogging(unittest.TestCase):
    """A page retrying fetch() must not be able to bury the real errors."""

    def setUp(self):
        self._saved = (receiver._origin_last, receiver._origin_skipped)
        receiver._origin_last, receiver._origin_skipped = None, 0
        self.addCleanup(lambda: setattr(receiver, "_origin_last",
                                        self._saved[0]))
        self.addCleanup(lambda: setattr(receiver, "_origin_skipped",
                                        self._saved[1]))

    def test_a_flood_is_logged_once_then_summarised(self):
        with self.assertLogs("receiver", level="WARNING") as cm:
            for _ in range(50):
                receiver._warn_origin("/v1/logs", "http://evil.example")
            self.assertEqual(len(cm.records), 1)
            # Close the window, as a minute going by would.
            receiver._origin_last -= receiver.ORIGIN_LOG_EVERY + 1
            receiver._warn_origin("/v1/logs", "http://evil.example")
        self.assertEqual(len(cm.records), 2)
        self.assertIn("49 more", cm.records[1].getMessage())


class StartupLogging(unittest.TestCase):
    """Under pythonw stderr goes nowhere, so the log is the only witness."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lens-receiver-start-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self._hooks = (sys.excepthook, threading.excepthook)
        self.addCleanup(lambda: (setattr(sys, "excepthook", self._hooks[0]),
                                 setattr(threading, "excepthook",
                                         self._hooks[1])))
        self._con = receiver._con
        self.addCleanup(setattr, receiver, "_con", self._con)

    def test_a_port_already_taken_is_logged_and_exits_nonzero(self):
        blocker = socket.socket()
        self.addCleanup(blocker.close)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        with self.assertLogs("receiver", level="INFO") as cm:
            with self.assertRaises(SystemExit) as ctx:
                receiver.main(["--port", str(port), "--db",
                               os.path.join(self.dir, "metrics.db")])
        self.assertEqual(ctx.exception.code, 1)
        text = "\n".join(cm.output)
        self.assertIn("receiver starting", text)
        self.assertIn("failed to start", text)
        if receiver._con is not None and receiver._con is not self._con:
            receiver._con.close()

    def test_a_database_that_will_not_open_is_logged(self):
        real = db.connect

        def boom(*a, **kw):
            raise RuntimeError("migration exploded")
        db.connect = boom
        self.addCleanup(setattr, db, "connect", real)
        with self.assertLogs("receiver", level="INFO") as cm:
            with self.assertRaises(SystemExit):
                receiver.main(["--port", "0", "--db",
                               os.path.join(self.dir, "metrics.db")])
        self.assertIn("migration exploded", "\n".join(cm.output))

    def test_uncaught_exceptions_reach_the_log(self):
        with self.assertLogs("receiver", level="ERROR") as cm:
            receiver._log_uncaught(ValueError, ValueError("main thread"), None)
            receiver._log_thread_uncaught(threading.ExceptHookArgs(
                (RuntimeError, RuntimeError("worker"), None, None)))
        text = "\n".join(cm.output)
        self.assertIn("main thread", text)
        self.assertIn("worker", text)


class MaintenanceLoop(unittest.TestCase):
    """One tick at a time: time.sleep is the loop's only exit."""

    class _Done(Exception):
        pass

    def run_ticks(self, ticks, reconcile):
        from unittest import mock
        sleeps = []

        def fake_sleep(_):
            sleeps.append(1)
            if len(sleeps) >= ticks:
                raise self._Done()

        builds = []
        with mock.patch.object(receiver, "reconcile", reconcile), \
                mock.patch.object(receiver, "code_is_stale", lambda: False), \
                mock.patch.object(receiver, "_con", object()), \
                mock.patch.object(receiver, "data_fingerprint",
                                  lambda con: (1,)), \
                mock.patch.object(receiver.db, "connect",
                                  lambda *a, **kw: mock.MagicMock()), \
                mock.patch.object(receiver.build_dashboard, "build",
                                  lambda *a, **kw: builds.append(1)), \
                mock.patch.object(receiver.time, "sleep", fake_sleep), \
                self.assertLogs("receiver", level="INFO"):
            with self.assertRaises(self._Done):
                receiver.maintenance_loop("unused.db")
        return builds

    def test_a_failing_reconcile_does_not_block_the_rebuild(self):
        def boom(*a, **kw):
            raise RuntimeError("ssh hung")
        builds = self.run_ticks(1, boom)
        self.assertEqual(builds, [1])

    def test_a_failing_reconcile_is_not_retried_every_tick(self):
        calls = []

        def boom(*a, **kw):
            calls.append(1)
            raise RuntimeError("ssh hung")
        self.run_ticks(4, boom)
        self.assertEqual(len(calls), 1)


class CliFlags(unittest.TestCase):
    def test_receiver_help_does_not_hang(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(BASE, "receiver.py"), "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--db", proc.stdout)
        self.assertIn("--port", proc.stdout)

    def test_receiver_parses_db_and_port(self):
        args = receiver.parse_args(["--db", "/tmp/x.db", "--port", "4319"])
        self.assertEqual(args.db, "/tmp/x.db")
        self.assertEqual(args.port, 4319)

    def test_check_live_help(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(BASE, "check_live.py"), "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--db", proc.stdout)

    def test_importing_the_receiver_opens_no_database(self):
        # A module-level db.connect() would create (and migrate) metrics.db
        # just by importing, which the tests above must not do.
        self.assertIsNone(receiver._con)

# ---------------------------------------------------------------------------
# A test-only protobuf encoder. It is written from the field numbers in the
# OTLP .proto files, independently of otlp_proto's decoder, so a mistake in
# one is not silently mirrored by the other.
# ---------------------------------------------------------------------------
def pb_varint(n):
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_ld(field, payload):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return pb_varint(field << 3 | 2) + pb_varint(len(payload)) + payload


def pb_any(v):
    if isinstance(v, bool):
        return pb_varint(2 << 3) + pb_varint(int(v))
    if isinstance(v, int):
        return pb_varint(3 << 3) + pb_varint(v)
    if isinstance(v, float):
        return pb_varint(4 << 3 | 1) + struct.pack("<d", v)
    if isinstance(v, bytes):
        return pb_ld(7, v)
    if isinstance(v, list):
        return pb_ld(5, b"".join(pb_ld(1, pb_any(x)) for x in v))
    if isinstance(v, dict):
        return pb_ld(6, b"".join(pb_ld(1, pb_kv(k, x)) for k, x in v.items()))
    return pb_ld(1, str(v))


def pb_kv(k, v):
    return pb_ld(1, k) + pb_ld(2, pb_any(v))


def pb_record(body, attrs, nanos=1_780_000_000_000_000_000, extra=b""):
    out = pb_varint(1 << 3 | 1) + nanos.to_bytes(8, "little")
    out += pb_varint(2 << 3) + pb_varint(9)                  # severity_number
    out += pb_ld(3, "INFO")
    out += pb_ld(5, pb_ld(1, body))
    for k, v in attrs.items():
        if v is not None:
            out += pb_ld(6, pb_kv(k, v))
    out += pb_varint(8 << 3 | 5) + (1).to_bytes(4, "little")  # flags (fixed32)
    out += pb_ld(12, "ignored_event_name")
    return out + extra


def pb_logs(records, resource=None):
    """ExportLogsServiceRequest bytes for [(body, attrs)] under one resource."""
    res = b"".join(pb_ld(1, pb_kv(k, v)) for k, v in (resource or {}).items())
    scope = pb_ld(1, pb_ld(1, "test-scope")) + b"".join(
        pb_ld(2, pb_record(b, a)) for b, a in records)
    return pb_ld(1, pb_ld(1, res) + pb_ld(2, scope) + pb_ld(3, "schema"))


class ProtoDecoder(unittest.TestCase):
    def test_every_value_type_round_trips(self):
        attrs = {"s": "café", "i": 42, "neg": -7, "big": 1 << 40,
                 "f": 1.5, "b": True, "off": False, "arr": ["a", 2],
                 "kv": {"x": "y"}, "raw": b"\x00\x01"}
        payload = otlp_proto.decode_export_logs(
            pb_logs([("claude_code.x", attrs)], {"service.name": "svc"}))
        rl = payload["resourceLogs"][0]
        self.assertEqual(receiver.attr_dict(rl["resource"]["attributes"]),
                         {"service.name": "svc"})
        rec = rl["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(rec["body"], {"stringValue": "claude_code.x"})
        self.assertEqual(rec["timeUnixNano"], "1780000000000000000")
        got = receiver.attr_dict(rec["attributes"])
        self.assertEqual(got["s"], "café")
        self.assertEqual(got["i"], 42)
        self.assertEqual(got["neg"], -7)
        self.assertEqual(got["big"], 1 << 40)
        self.assertEqual(got["f"], 1.5)
        self.assertIs(got["b"], True)
        self.assertIs(got["off"], False)
        by_key = {a["key"]: a["value"] for a in rec["attributes"]}
        self.assertEqual(by_key["arr"]["arrayValue"]["values"],
                         [{"stringValue": "a"}, {"intValue": "2"}])
        self.assertEqual(by_key["kv"]["kvlistValue"]["values"],
                         [{"key": "x", "value": {"stringValue": "y"}}])
        self.assertEqual(by_key["raw"], {"bytesValue": "AAE="})

    def test_unknown_fields_of_every_wire_type_are_skipped(self):
        extra = (pb_varint(90 << 3) + pb_varint(5)               # varint
                 + pb_varint(91 << 3 | 1) + b"\x00" * 8          # fixed64
                 + pb_ld(92, b"junk")                            # delimited
                 + pb_varint(93 << 3 | 5) + b"\x00" * 4)         # fixed32
        rec = pb_record("claude_code.user_prompt", {"prompt.id": "p"},
                        extra=extra)
        buf = pb_ld(1, pb_ld(2, pb_ld(2, rec)) + pb_varint(9 << 3) + b"\x01")
        payload = otlp_proto.decode_export_logs(buf)
        out = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(out["body"]["stringValue"], "claude_code.user_prompt")

    def test_an_empty_request_is_valid(self):
        self.assertEqual(otlp_proto.decode_export_logs(b""),
                         {"resourceLogs": []})

    def test_malformed_input_raises_proto_error_only(self):
        good = pb_logs([("claude_code.x", {"k": "v"})])
        cases = {"truncated": good[:-3],
                 "bad length": pb_varint(1 << 3 | 2) + pb_varint(999) + b"x",
                 "endless varint": b"\x08" + b"\xff" * 12,
                 "group wire type": pb_varint(1 << 3 | 3),
                 "field zero": b"\x00\x01"}
        for name, buf in cases.items():
            with self.assertRaises(otlp_proto.ProtoError, msg=name):
                otlp_proto.decode_export_logs(buf)

    def test_random_garbage_never_raises_anything_else(self):
        import random
        rnd = random.Random(7)
        for _ in range(300):
            buf = bytes(rnd.randrange(256) for _ in range(rnd.randrange(40)))
            try:
                otlp_proto.decode_export_logs(buf)
            except otlp_proto.ProtoError:
                pass

    def test_deep_nesting_is_refused_not_recursed(self):
        v = pb_ld(1, "x")
        for _ in range(otlp_proto.MAX_DEPTH + 5):
            v = pb_ld(6, pb_ld(1, pb_ld(1, "k") + pb_ld(2, v)))
        rec = pb_ld(6, pb_ld(1, "deep") + pb_ld(2, v))
        buf = pb_ld(1, pb_ld(2, pb_ld(2, rec)))
        with self.assertRaises(otlp_proto.ProtoError):
            otlp_proto.decode_export_logs(buf)


# A real api_request / tool_result / subagent_completed trio captured from
# CLI 2.1.336 over http/protobuf, decoded and re-encoded by sanitise_capture()
# below with every identifier (user, org, account, session, prompt, request
# and agent ids, email) replaced by a fake value. Prompt text was off, so none
# was present.
REAL_CAPTURE = (
    "CqwZCoUBChQKCWhvc3QuYXJjaBIHCgVhbWQ2NAoUCgdvcy50eXBlEgkKB3dpbmRvd3MKGgoK"
    "b3MudmVyc2lvbhIMCgoxMC4wLjI2MzAwCh0KDHNlcnZpY2UubmFtZRINCgtjbGF1ZGUtY29k"
    "ZQocCg9zZXJ2aWNlLnZlcnNpb24SCQoHMi4xLjMzNhKZGAoMCgp0ZXN0LXNjb3BlErsJCQAA"
    "MrSR1LMYEAkaBElORk8qGQoXY2xhdWRlX2NvZGUuYXBpX3JlcXVlc3QyTQoHdXNlci5pZBJC"
    "CkAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
    "MDAwMDAwMDAwMDAwMjQKCnNlc3Npb24uaWQSJgokMDAwMDAwMDAtMDAwMC00MDAwLTgwMDAt"
    "MDAwMDAwMDAwMDAxMjkKD29yZ2FuaXphdGlvbi5pZBImCiQwMDAwMDAwMC0wMDAwLTQwMDAt"
    "ODAwMC0wMDAwMDAwMDAwMDIyIAoKdXNlci5lbWFpbBISChB1c2VyQGV4YW1wbGUuY29tMjsK"
    "EXVzZXIuYWNjb3VudF91dWlkEiYKJDAwMDAwMDAwLTAwMDAtNDAwMC04MDAwLTAwMDAwMDAw"
    "MDAwMzIeCg91c2VyLmFjY291bnRfaWQSCwoJdXNlcl9GQUtFMiIKEmFudGhyb3BpYy5wcm92"
    "aWRlchIMCgpmaXJzdFBhcnR5Mh8KGWFudGhyb3BpYy5jdXN0b21fYmFzZV91cmwSAhAAMhcK"
    "DmFudGhyb3BpYy5wbGFuEgUKA21heDIjCg10ZXJtaW5hbC50eXBlEhIKEHdpbmRvd3MtdGVy"
    "bWluYWwyGwoKZXZlbnQubmFtZRINCgthcGlfcmVxdWVzdDItCg9ldmVudC50aW1lc3RhbXAS"
    "GgoYMjAyNi0xMi0wNFQxMzo1NzoxNy4wNzZaMhYKDmV2ZW50LnNlcXVlbmNlEgQKAjMwMjMK"
    "CXByb21wdC5pZBImCiQwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDQyGwoF"
    "bW9kZWwSEgoQY2xhdWRlLWhhaWt1LTUtNTITCgxpbnB1dF90b2tlbnMSAwoBMjIVCg1vdXRw"
    "dXRfdG9rZW5zEgQKAjc3MhgKEWNhY2hlX3JlYWRfdG9rZW5zEgMKATAyIAoVY2FjaGVfY3Jl"
    "YXRpb25fdG9rZW5zEgcKBTIxOTk2MiMKGGNhY2hlX2NyZWF0aW9uXzVtX3Rva2VucxIHCgUy"
    "MTk5NjIfChhjYWNoZV9jcmVhdGlvbl8xaF90b2tlbnMSAwoBMDIVCghjb3N0X3VzZBIJIdYU"
    "EnpH12Y/MhkKD2Nvc3RfdXNkX21pY3JvcxIGCgQyNzg4MhUKC2R1cmF0aW9uX21zEgYKBDEy"
    "MTAyEAoHdHRmdF9tcxIFCgM5OTAyHAoKcmVxdWVzdF9pZBIOCgxyZXFfRkFLRTAwMDEyOwoR"
    "Y2xpZW50X3JlcXVlc3RfaWQSJgokMDAwMDAwMDAtMDAwMC00MDAwLTgwMDAtMDAwMDAwMDAw"
    "MDA1MhEKBXNwZWVkEggKBm5vcm1hbDIvCgxxdWVyeV9zb3VyY2USHwodYWdlbnQ6YnVpbHRp"
    "bjpnZW5lcmFsLXB1cnBvc2UyEgoGZWZmb3J0EggKBm1lZGl1bTIfCgphZ2VudC5uYW1lEhEK"
    "D2dlbmVyYWwtcHVycG9zZTIfCghhZ2VudF9pZBITChFhRkFLRWFnZW50MDAwMDAwMUUBAAAA"
    "YhJpZ25vcmVkX2V2ZW50X25hbWUS+wYJAAAytJHUsxgQCRoESU5GTyoZChdjbGF1ZGVfY29k"
    "ZS50b29sX3Jlc3VsdDJNCgd1c2VyLmlkEkIKQDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
    "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAyNAoKc2Vzc2lvbi5pZBIm"
    "CiQwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEyOQoPb3JnYW5pemF0aW9u"
    "LmlkEiYKJDAwMDAwMDAwLTAwMDAtNDAwMC04MDAwLTAwMDAwMDAwMDAwMjIgCgp1c2VyLmVt"
    "YWlsEhIKEHVzZXJAZXhhbXBsZS5jb20yOwoRdXNlci5hY2NvdW50X3V1aWQSJgokMDAwMDAw"
    "MDAtMDAwMC00MDAwLTgwMDAtMDAwMDAwMDAwMDAzMh4KD3VzZXIuYWNjb3VudF9pZBILCgl1"
    "c2VyX0ZBS0UyIgoSYW50aHJvcGljLnByb3ZpZGVyEgwKCmZpcnN0UGFydHkyHwoZYW50aHJv"
    "cGljLmN1c3RvbV9iYXNlX3VybBICEAAyFwoOYW50aHJvcGljLnBsYW4SBQoDbWF4MiMKDXRl"
    "cm1pbmFsLnR5cGUSEgoQd2luZG93cy10ZXJtaW5hbDIbCgpldmVudC5uYW1lEg0KC3Rvb2xf"
    "cmVzdWx0Mi0KD2V2ZW50LnRpbWVzdGFtcBIaChgyMDI2LTEyLTA0VDEzOjU3OjE3LjE2M1oy"
    "FgoOZXZlbnQuc2VxdWVuY2USBAoCMzIyMwoJcHJvbXB0LmlkEiYKJDAwMDAwMDAwLTAwMDAt"
    "NDAwMC04MDAwLTAwMDAwMDAwMDAwNDITCgl0b29sX25hbWUSBgoEQmFzaDIfCgt0b29sX3Vz"
    "ZV9pZBIQCg50b29sdV9GQUtFMDAwMTIRCgdzdWNjZXNzEgYKBHRydWUyEwoLZHVyYXRpb25f"
    "bXMSBAoCODYyHQoVdG9vbF9pbnB1dF9zaXplX2J5dGVzEgQKAjU1Mh0KFnRvb2xfcmVzdWx0"
    "X3NpemVfYnl0ZXMSAwoBMjIcCgpyZXF1ZXN0X2lkEg4KDHJlcV9GQUtFMDAwMTIfCghhZ2Vu"
    "dF9pZBITChFhRkFLRWFnZW50MDAwMDAwMUUBAAAAYhJpZ25vcmVkX2V2ZW50X25hbWUSzAcJ"
    "AAAytJHUsxgQCRoESU5GTyogCh5jbGF1ZGVfY29kZS5zdWJhZ2VudF9jb21wbGV0ZWQyTQoH"
    "dXNlci5pZBJCCkAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
    "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMjQKCnNlc3Npb24uaWQSJgokMDAwMDAwMDAtMDAwMC00"
    "MDAwLTgwMDAtMDAwMDAwMDAwMDAxMjkKD29yZ2FuaXphdGlvbi5pZBImCiQwMDAwMDAwMC0w"
    "MDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDIyIAoKdXNlci5lbWFpbBISChB1c2VyQGV4YW1w"
    "bGUuY29tMjsKEXVzZXIuYWNjb3VudF91dWlkEiYKJDAwMDAwMDAwLTAwMDAtNDAwMC04MDAw"
    "LTAwMDAwMDAwMDAwMzIeCg91c2VyLmFjY291bnRfaWQSCwoJdXNlcl9GQUtFMiIKEmFudGhy"
    "b3BpYy5wcm92aWRlchIMCgpmaXJzdFBhcnR5Mh8KGWFudGhyb3BpYy5jdXN0b21fYmFzZV91"
    "cmwSAhAAMhcKDmFudGhyb3BpYy5wbGFuEgUKA21heDIjCg10ZXJtaW5hbC50eXBlEhIKEHdp"
    "bmRvd3MtdGVybWluYWwyIgoKZXZlbnQubmFtZRIUChJzdWJhZ2VudF9jb21wbGV0ZWQyLQoP"
    "ZXZlbnQudGltZXN0YW1wEhoKGDIwMjYtMTItMDRUMTM6NTc6MTguNDgzWjIWCg5ldmVudC5z"
    "ZXF1ZW5jZRIECgI0MTIzCglwcm9tcHQuaWQSJgokMDAwMDAwMDAtMDAwMC00MDAwLTgwMDAt"
    "MDAwMDAwMDAwMDA0Mh8KCmFnZW50X3R5cGUSEQoPZ2VuZXJhbC1wdXJwb3NlMhoKDGFnZW50"
    "LnNvdXJjZRIKCghidWlsdC1pbjIRCgtpc19idWlsdF9pbhICEAEyDgoIaXNfYXN5bmMSAhAB"
    "MhcKDHRvdGFsX3Rva2VucxIHCgUyNDcyMDIWCg90b3RhbF90b29sX3VzZXMSAwoBMTIVCgtk"
    "dXJhdGlvbl9tcxIGCgQyNjg0MhsKBW1vZGVsEhIKEGNsYXVkZS1oYWlrdS01LTUyIQoLZmlu"
    "YWxfbW9kZWwSEgoQY2xhdWRlLWhhaWt1LTUtNTITCg1tb2RlbF9zd2FwcGVkEgIQADIfCghh"
    "Z2VudF9pZBITChFhRkFLRWFnZW50MDAwMDAwMUUBAAAAYhJpZ25vcmVkX2V2ZW50X25hbWUa"
    "BnNjaGVtYQ==")


class RealCapture(ReceiverCase):
    def records(self):
        import base64
        payload = otlp_proto.decode_export_logs(
            base64.b64decode(REAL_CAPTURE))
        rl = payload["resourceLogs"][0]
        res = receiver.attr_dict(rl["resource"]["attributes"])
        return res, rl["scopeLogs"][0]["logRecords"]

    def test_resource_and_events(self):
        res, recs = self.records()
        self.assertEqual(res["service.name"], "claude-code")
        for rec in recs:
            receiver.handle_record(self.con, rec, res)
        self.con.commit()
        reqs = self.con.execute(
            "SELECT query_source, agent_name, cache_5m_tokens, "
            "cache_1h_tokens, source FROM api_requests").fetchall()
        self.assertEqual(reqs, [("agent:builtin:general-purpose",
                                 "aFAKEagent0000001", 21996, 0, "otel")])
        self.assertEqual(self.con.execute(
            "SELECT agent_name, input_bytes FROM tool_calls").fetchone(),
            ("aFAKEagent0000001", 55))
        self.assertEqual(self.con.execute(
            "SELECT subagent_type, resolved_model, duration_ms, tool_uses, "
            "total_tokens FROM agents").fetchone(),
            ("general-purpose", "claude-haiku-5-5", 2684, 1, 24720))


class FiveMinuteOneHourSplit(ReceiverCase):
    BASE = dict(ApiRequest.ATTRS, request_id="req_split",
                cache_creation_tokens=1000)

    def test_split_is_stored_when_sent(self):
        self.feed("claude_code.api_request",
                  dict(self.BASE, cache_creation_5m_tokens=250,
                       cache_creation_1h_tokens=750))
        r = self.row("api_requests", "request_id", "req_split")
        self.assertEqual((r["cache_5m_tokens"], r["cache_1h_tokens"]),
                         (250, 750))

    def test_zero_is_a_value_when_sent(self):
        self.feed("claude_code.api_request",
                  dict(self.BASE, cache_creation_5m_tokens=0,
                       cache_creation_1h_tokens=1000))
        r = self.row("api_requests", "request_id", "req_split")
        self.assertEqual((r["cache_5m_tokens"], r["cache_1h_tokens"]),
                         (0, 1000))

    def test_absent_stays_null_and_keeps_a_transcripts_split(self):
        db.upsert_request(self.con, {
            "request_id": "req_split", "session_id": "sess-1", "model": "m",
            "input_tokens": 1, "output_tokens": 1, "cache_create_tokens": 1000,
            "cache_5m_tokens": 400, "cache_1h_tokens": 600}, "jsonl")
        self.feed("claude_code.api_request", self.BASE)
        r = self.row("api_requests", "request_id", "req_split")
        self.assertEqual((r["cache_5m_tokens"], r["cache_1h_tokens"]),
                         (400, 600))

    def test_absent_is_null_on_a_fresh_row(self):
        self.feed("claude_code.api_request", self.BASE)
        r = self.row("api_requests", "request_id", "req_split")
        self.assertIsNone(r["cache_5m_tokens"])
        self.assertIsNone(r["cache_1h_tokens"])


class Attribution(ReceiverCase):
    BASE = dict(ApiRequest.ATTRS, request_id="req_attr")

    def test_names_and_agent_ids_are_stored(self):
        self.feed("claude_code.api_request", dict(
            self.BASE, **{"skill.name": "my-skill", "plugin.name": "my-plugin",
                          "mcp_server.name": "srv", "mcp_tool.name": "tool",
                          "agent_id": "aabc123", "parent_agent_id": "aroot9"}))
        r = self.row("api_requests", "request_id", "req_attr")
        self.check("api_requests", r, {
            "skill": "my-skill", "plugin": "my-plugin", "mcp_server": "srv",
            "mcp_tool": "tool", "agent_name": "aabc123",
            "parent_agent_id": "aroot9"})

    def test_redaction_placeholders_are_unknown_not_names(self):
        self.feed("claude_code.api_request", dict(
            self.BASE, **{"skill.name": "custom_skill",
                          "mcp_server.name": "mcp",
                          "plugin.name": "<REDACTED>"}))
        r = self.row("api_requests", "request_id", "req_attr")
        self.check("api_requests", r, {"skill": None, "mcp_server": None,
                                       "plugin": None})

    def test_main_session_events_have_no_agent_name(self):
        self.feed("claude_code.api_request", self.BASE)
        r = self.row("api_requests", "request_id", "req_attr")
        self.assertIsNone(r["agent_name"])

    def test_a_later_event_without_them_keeps_what_is_known(self):
        self.feed("claude_code.api_request",
                  dict(self.BASE, **{"skill.name": "my-skill",
                                     "agent_id": "aabc123"}))
        self.feed("claude_code.api_request", self.BASE)
        r = self.row("api_requests", "request_id", "req_attr")
        self.check("api_requests", r, {"skill": "my-skill",
                                       "agent_name": "aabc123"})

    def test_api_error_and_tool_result_carry_the_agent_id(self):
        self.feed("claude_code.api_error", {
            "event.timestamp": "2026-09-01T10:00:00.000Z",
            "session.id": "s", "prompt.id": "p", "request_id": "req_err",
            "model": "claude-sonnet-4-5", "status_code": "529",
            "error": "overloaded", "agent_id": "aerr1"})
        self.feed("claude_code.tool_result", {
            "session.id": "s", "prompt.id": "p", "tool_use_id": "toolu_1",
            "tool_name": "Bash", "success": "true", "agent_id": "atool1",
            "request_id": "req_err"})
        self.assertEqual(self.row("api_requests", "request_id",
                                  "req_err")["agent_name"], "aerr1")
        self.assertEqual(self.row("tool_calls", "tool_use_id",
                                  "toolu_1")["agent_name"], "atool1")


class ToolResultRequestId(ReceiverCase):
    def test_request_id_is_stored(self):
        self.feed("claude_code.tool_result", {
            "session.id": "s", "prompt.id": "p", "tool_use_id": "toolu_r",
            "tool_name": "Bash", "success": "true", "request_id": "req_r"})
        self.assertEqual(self.row("tool_calls", "tool_use_id",
                                  "toolu_r")["request_id"], "req_r")

    def test_absent_stays_null(self):
        self.feed("claude_code.tool_result", {
            "session.id": "s", "prompt.id": "p", "tool_use_id": "toolu_n",
            "tool_name": "Bash", "success": "true"})
        self.assertIsNone(self.row("tool_calls", "tool_use_id",
                                   "toolu_n")["request_id"])


class NewEvents(ReceiverCase):
    T = {"event.timestamp": "2026-09-01T10:00:00.000Z", "session.id": "s1",
         "prompt.id": "p1"}

    def events(self, kind=None):
        q = "SELECT kind, detail, value, prompt_id FROM session_events"
        if kind:
            return self.con.execute(q + " WHERE kind=?", (kind,)).fetchall()
        return self.con.execute(q).fetchall()

    def test_refusal(self):
        self.feed("claude_code.api_refusal", dict(self.T, category="cyber"))
        self.assertEqual(self.events(), [("refusal", "cyber", None, "p1")])

    def test_retries_exhausted(self):
        self.feed("claude_code.api_retries_exhausted",
                  dict(self.T, status_code="529", total_attempts=11))
        self.assertEqual(self.events(),
                         [("retries_exhausted", "529", 11, "p1")])

    def test_compaction_is_its_own_kind_so_it_is_not_counted_twice(self):
        self.feed("claude_code.compaction", dict(
            self.T, trigger="auto", success=True, pre_tokens=180000,
            post_tokens=22000))
        self.assertEqual(self.events(),
                         [("compaction", "auto ok post=22000", 180000, "p1")])
        self.assertNotIn("compact", [e[0] for e in self.events()])

    def test_failed_compaction(self):
        self.feed("claude_code.compaction", dict(
            self.T, trigger="manual", success="false", pre_tokens=5))
        self.assertEqual(self.events(),
                         [("compaction", "manual failed", 5, "p1")])

    def test_skill_activated(self):
        self.feed("claude_code.skill_activated", dict(
            self.T, **{"skill.name": "demo",
                       "invocation_trigger": "user-slash"}))
        self.assertEqual(self.events("skill")[0][1], "demo:user-slash")

    def test_only_failed_hooks_are_stored(self):
        ok = dict(self.T, hook_name="PreToolUse:Bash", num_hooks=1,
                  num_success=1, num_blocking=0, num_non_blocking_error=0,
                  total_duration_ms=5)
        self.feed("claude_code.hook_execution_complete", ok)
        self.assertEqual(self.events(), [])
        self.feed("claude_code.hook_execution_complete",
                  dict(ok, num_success=0, num_blocking=1))
        self.feed("claude_code.hook_execution_complete",
                  dict(ok, num_success=0, num_non_blocking_error=1,
                       hook_name="Stop"))
        self.assertEqual(sorted(e[1] for e in self.events("hook_error")),
                         ["PreToolUse:Bash blocking=1 error=0",
                          "Stop blocking=0 error=1"])

    def test_retention_sweep(self):
        self.feed("claude_code.retention_sweep", {
            "event.timestamp": "2026-09-01T10:00:00.000Z", "period_days": 30,
            "transcripts_deleted": 4, "result": "ok"})
        self.assertEqual(self.events(), [("retention_sweep",
                                          "period=30 result=ok", 4, None)])

    def test_a_repeat_event_does_not_multiply(self):
        for _ in range(3):
            self.feed("claude_code.api_refusal", dict(self.T, category="x"))
        self.assertEqual(len(self.events()), 1)

    def test_subagent_completed_fills_the_agents_table(self):
        self.feed("claude_code.subagent_completed", dict(
            self.T, agent_id="aabc123", agent_type="Explore",
            final_model="claude-haiku-5-5", duration_ms=2000,
            total_tool_uses=3, total_tokens=9000))
        self.assertEqual(self.con.execute(
            "SELECT subagent_type, resolved_model, duration_ms, tool_uses, "
            "total_tokens, ts, session_id FROM agents").fetchall(),
            [("Explore", "claude-haiku-5-5", 2000, 3, 9000, None, "s1")])

    def test_subagent_completed_never_overwrites_the_transcript(self):
        db.upsert_agent(self.con, "aabc123", session_id="s1",
                        ts="2026-09-01T09:59:00Z", subagent_type="Explore",
                        resolved_model="claude-haiku-5-5", duration_ms=1999)
        self.feed("claude_code.subagent_completed", dict(
            self.T, agent_id="aabc123", agent_type="other",
            duration_ms=2000, total_tokens=9000))
        self.assertEqual(self.con.execute(
            "SELECT subagent_type, duration_ms, total_tokens, ts "
            "FROM agents").fetchone(),
            ("Explore", 1999, 9000, "2026-09-01T09:59:00Z"))

    def test_subagent_completed_without_an_id_is_ignored(self):
        self.feed("claude_code.subagent_completed", dict(self.T))
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM agents").fetchone()[0], 0)

    def test_unknown_events_are_accepted_quietly(self):
        for name in ("hook_registered", "plugin_loaded", "brand_new_thing"):
            self.feed("claude_code." + name, dict(self.T))
        self.assertEqual(self.events(), [])


class SurfaceAndCloudIds(ReceiverCase):
    def test_entrypoint_and_ccr_session(self):
        self.feed("claude_code.api_request", dict(
            ApiRequest.ATTRS, request_id="req_e", **{
                "app.entrypoint": "claude-vscode", "ccr.session.id": "ccr_1"}))
        r = self.row("sessions", "session_id", "sess-1")
        self.assertEqual(r["entrypoint"], "claude-vscode")
        self.check("sessions", r, {"ccr_session_id": "ccr_1"})

    def test_entrypoint_may_come_from_the_resource(self):
        rec = record("claude_code.api_request",
                     dict(ApiRequest.ATTRS, request_id="req_e2"))
        receiver.handle_record(self.con, rec, {"app.entrypoint": "cli"})
        self.assertEqual(self.row("sessions", "session_id",
                                  "sess-1")["entrypoint"], "cli")

    def test_a_session_nobody_described_gets_no_row(self):
        self.feed("claude_code.api_request",
                  dict(ApiRequest.ATTRS, request_id="req_e3"))
        self.assertIsNone(self.row("sessions", "session_id", "sess-1"))


class Cowork(ReceiverCase):
    RES = {"service.name": "cowork"}
    T = {"event.timestamp": "2026-09-01T10:00:00.000Z", "session.id": "cw-1",
         "prompt.id": "cp-1"}

    def feed_cowork(self, name, attrs, resource=None):
        receiver.handle_record(self.con, record(name, attrs),
                               self.RES if resource is None else resource)
        self.con.commit()

    def test_unprefixed_events_are_ingested_for_a_cowork_resource(self):
        self.feed_cowork("user_prompt", dict(self.T, prompt="hello"))
        self.feed_cowork("api_request", dict(
            self.T, model="claude-sonnet-4-5", input_tokens=10,
            output_tokens=5, request_id="req_cw", cost_usd=0.01))
        self.feed_cowork("tool_result", dict(
            self.T, tool_use_id="toolu_cw", tool_name="Read", success="true"))
        self.assertEqual(self.row("prompts", "prompt_id", "cp-1")["text"],
                         "hello")
        self.assertEqual(self.row("api_requests", "request_id",
                                  "req_cw")["input_tokens"], 10)
        self.assertIsNotNone(self.row("tool_calls", "tool_use_id", "toolu_cw"))

    def test_the_session_is_labelled_as_cowork(self):
        self.feed_cowork("api_request", dict(
            self.T, model="m", request_id="req_cw2"))
        self.assertEqual(self.row("sessions", "session_id",
                                  "cw-1")["source_label"],
                         sources.COWORK_LABEL)

    def test_unprefixed_names_from_any_other_service_are_ignored(self):
        self.feed_cowork("api_request", dict(
            self.T, model="m", request_id="req_x"), resource={})
        self.feed_cowork("api_request", dict(
            self.T, model="m", request_id="req_x"),
            resource={"service.name": "somebody-else"})
        self.assertIsNone(self.row("api_requests", "request_id", "req_x"))

    def test_cowork_does_not_run_the_claude_code_only_events(self):
        self.feed_cowork("api_refusal", dict(self.T, category="x"))
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM session_events").fetchone()[0], 0)

    def test_prefixed_events_still_work_under_a_cowork_resource(self):
        self.feed_cowork("claude_code.api_request", dict(
            self.T, model="m", request_id="req_cw3"))
        self.assertIsNotNone(self.row("api_requests", "request_id", "req_cw3"))


class ProtobufOverHttp(HttpSurface):
    """The real request path with application/x-protobuf.

    Inherits HttpSurface's tests (the JSON ones run again, harmlessly) so the
    server setup is shared.
    """
    PB = "application/x-protobuf"

    def pb_payload(self):
        return pb_logs([("claude_code.api_request",
                         dict(ApiRequest.ATTRS, request_id="req_pb"))],
                       {"service.name": "claude-code"})

    def post_raw(self, path, body, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.getheader("Content-Type")
        finally:
            conn.close()

    def test_protobuf_logs_are_ingested_and_answered_in_kind(self):
        status, body, ctype = self.post_raw(
            "/v1/logs", self.pb_payload(), {"Content-Type": self.PB})
        self.assertEqual((status, body, ctype), (200, b"", self.PB))
        self.assertEqual(self.count(), 1)

    def test_content_type_with_a_charset_parameter(self):
        status, _, _ = self.post_raw(
            "/v1/logs", self.pb_payload(),
            {"Content-Type": self.PB + "; charset=binary"})
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 1)

    def test_gzip_protobuf(self):
        status, _, _ = self.post_raw(
            "/v1/logs", gzip.compress(self.pb_payload()),
            {"Content-Type": self.PB, "Content-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(self.count(), 1)

    def test_json_is_still_answered_in_json(self):
        status, body, ctype = self.post_raw(
            "/v1/logs", self.payload(), {"Content-Type": "application/json"})
        self.assertEqual((status, body, ctype),
                         (200, b"{}", "application/json"))

    def test_a_truncated_protobuf_body_is_a_400_and_stores_nothing(self):
        status, _, _ = self.post_raw(
            "/v1/logs", self.pb_payload()[:-5], {"Content-Type": self.PB})
        self.assertEqual(status, 400)
        self.assertEqual(self.count(), 0)

    def test_malformed_json_is_a_400_not_a_500(self):
        status, _, _ = self.post_raw("/v1/logs", b"{not json",
                                     {"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_a_bad_gzip_body_is_a_400(self):
        status, _, _ = self.post_raw(
            "/v1/logs", b"definitely not gzip",
            {"Content-Type": self.PB, "Content-Encoding": "gzip"})
        self.assertEqual(status, 400)

    def test_metrics_protobuf_is_accepted_and_ignored(self):
        status, body, ctype = self.post_raw(
            "/v1/metrics", self.pb_payload(), {"Content-Type": self.PB})
        self.assertEqual((status, body, ctype), (200, b"", self.PB))
        self.assertEqual(self.count(), 0)

    def test_truncated_metrics_protobuf_is_a_400(self):
        status, _, _ = self.post_raw(
            "/v1/metrics", self.pb_payload()[:-5], {"Content-Type": self.PB})
        self.assertEqual(status, 400)

    def test_an_origin_header_is_still_refused_for_protobuf(self):
        status, _, _ = self.post_raw(
            "/v1/logs", self.pb_payload(),
            {"Content-Type": self.PB, "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.count(), 0)

    def test_cors_simple_types_remain_refused(self):
        for ctype in ("text/plain", "application/x-www-form-urlencoded",
                      "multipart/form-data"):
            status, _, _ = self.post_raw("/v1/logs", self.pb_payload(),
                                         {"Content-Type": ctype})
            self.assertEqual(status, 415, ctype)
        self.assertEqual(self.count(), 0)


class RejectionVisibility(unittest.TestCase):
    def setUp(self):
        receiver.rejected_types.clear()
        self.addCleanup(receiver.rejected_types.clear)

    def test_first_rejection_per_type_is_an_error_and_all_are_counted(self):
        with self.assertLogs("receiver", level="ERROR") as cm:
            receiver.note_rejected_content_type("/v1/logs", "text/plain",
                                                "text/plain")
            receiver.note_rejected_content_type("/v1/logs", "text/plain",
                                                "text/plain")
            receiver.note_rejected_content_type("/v1/logs", "image/png",
                                                "image/png")
        self.assertEqual(len(cm.records), 2)       # one per content type
        self.assertEqual(cm.records[0].levelname, "ERROR")
        self.assertEqual(receiver.rejected_types,
                         {"text/plain": 2, "image/png": 1})


class CheckLiveRejections(unittest.TestCase):
    def test_reports_415s_and_400s_from_the_log(self):
        import check_live
        d = tempfile.mkdtemp(prefix="lens-log-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        path = os.path.join(d, "receiver.log")
        with open(path, "w", encoding="utf-8") as f:
            f.write("t INFO dashboard rebuilt\n"
                    "t ERROR rejected POST /v1/logs with content type "
                    "'text/plain' (415): x\n"
                    "t WARNING rejected POST /v1/logs: unreadable protobuf "
                    "body (truncated)\n")
        r415, r400 = check_live.rejections(path)
        self.assertEqual((len(r415), len(r400)), (1, 1))
        self.assertIsNone(check_live.rejections(os.path.join(d, "no"))[0])


class ExitOnCodeChange(unittest.TestCase):
    class _Done(Exception):
        pass

    def run_loop(self, stale, exit_on_change):
        from unittest import mock
        calls = []
        sleeps = []

        def fake_sleep(_):
            sleeps.append(1)
            if len(sleeps) > 3:
                raise self._Done()

        with mock.patch.object(receiver, "reconcile", lambda *a, **k: {}), \
                mock.patch.object(receiver, "code_is_stale", lambda: stale), \
                mock.patch.object(receiver, "_con", object()), \
                mock.patch.object(receiver, "data_fingerprint",
                                  lambda con: (1,)), \
                mock.patch.object(receiver.db, "connect",
                                  lambda *a, **kw: mock.MagicMock()), \
                mock.patch.object(receiver.build_dashboard, "build",
                                  lambda *a, **kw: None), \
                mock.patch.object(receiver.time, "sleep", fake_sleep), \
                self.assertLogs("receiver", level="INFO") as cm:
            try:
                receiver.maintenance_loop(
                    "unused.db", (lambda: calls.append(1))
                    if exit_on_change else None)
                ended = True
            except self._Done:
                ended = False
        return calls, ended, [r.getMessage() for r in cm.records]

    def test_exits_once_when_the_flag_is_set(self):
        calls, ended, logs = self.run_loop(stale=True, exit_on_change=True)
        self.assertEqual(calls, [1])
        self.assertTrue(ended)
        self.assertTrue(any("exiting" in m for m in logs))

    def test_without_the_flag_it_keeps_running(self):
        calls, ended, _ = self.run_loop(stale=True, exit_on_change=False)
        self.assertEqual(calls, [])
        self.assertFalse(ended)

    def test_a_fresh_process_does_not_exit(self):
        calls, ended, _ = self.run_loop(stale=False, exit_on_change=True)
        self.assertEqual((calls, ended), ([], False))

    def test_the_flag_parses(self):
        self.assertFalse(receiver.parse_args([]).exit_on_code_change)
        self.assertTrue(receiver.parse_args(
            ["--exit-on-code-change"]).exit_on_code_change)

    def test_a_real_process_exits_0_when_its_code_changes(self):
        # The whole path: start the receiver on a spare port with a scratch
        # database, touch a watched file in a copy of the tree, expect status
        # 0 and a clean stop. A copy, so the live code's mtime is not moved
        # and the live receiver.log / dashboard.html are not written to.
        d = tempfile.mkdtemp(prefix="lens-exit-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        tree = os.path.join(d, "tree")
        os.mkdir(tree)
        for name in os.listdir(BASE):
            if name.endswith((".py", ".html", ".json")) \
                    and name not in ("dashboard.html", "index.html"):
                shutil.copy(os.path.join(BASE, name), tree)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        empty = os.path.join(d, "claude-home")      # nothing to reconcile
        os.mkdir(empty)
        env = dict(os.environ, CLAUDE_CONFIG_DIR=empty,
                   CLAUDE_LENS_REBUILD_CHECK="1")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(tree, "receiver.py"),
             "--db", os.path.join(d, "x.db"), "--port", str(port),
             "--exit-on-code-change"], cwd=tree, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        import time as _t
        deadline = _t.time() + 60
        while _t.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), 0.5).close()
                break
            except OSError:
                _t.sleep(0.3)
        else:
            self.fail("receiver never listened")
        future = _t.time() + 100
        os.utime(os.path.join(tree, "pricing.py"), (future, future))
        self.assertEqual(proc.wait(timeout=60), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
