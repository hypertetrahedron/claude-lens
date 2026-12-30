"""Tests for the transcript ingester and the storage rules it depends on.

Every fixture here is a hand-written JSONL transcript in a temporary
directory, shaped like the real ones: the field names, entry types and
nesting were read off transcripts under ~/.claude/projects rather than
invented, because the whole point of the ingester is that it agrees with what
Claude Code actually writes.

Run: python3 test_ingest.py
"""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

import db
import jsonl_ingest as ji
import sources


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

SESSION = "11111111-2222-3333-4444-555555555555"
PROJECT = "-home-someone-repo"


def entry(**kw):
    """A transcript entry with the envelope every real one carries."""
    base = {"sessionId": SESSION, "cwd": "/home/someone/repo",
            "version": "2.1.258", "gitBranch": "main",
            "entrypoint": "claude-vscode", "userType": "external",
            "isSidechain": False}
    base.update(kw)
    return base


def human(prompt_id, text, ts, blocks=None):
    content = blocks if blocks is not None else [{"type": "text", "text": text}]
    return entry(type="user", promptId=prompt_id, uuid=prompt_id, ts=None,
                 timestamp=ts, origin={"kind": "human"},
                 message={"role": "user", "content": content})


def assistant(request_id, ts, model="claude-opus-5", output=100, blocks=(),
              effort="high", speed="standard", thinking=7, stop="end_turn",
              usage_extra=None, agent=None, extra=None):
    # Shaped like a 2.1.334 entry: usage.iterations is one element per
    # sampling iteration, and requestedModel / advisorModel /
    # thinkingDurationMs ride on the entry, not in the message.
    usage = {"input_tokens": 12, "cache_creation_input_tokens": 300,
             "cache_read_input_tokens": 4000, "output_tokens": output,
             "cache_creation": {"ephemeral_5m_input_tokens": 300,
                                "ephemeral_1h_input_tokens": 0},
             "output_tokens_details": {"thinking_tokens": thinking},
             "server_tool_use": {"web_search_requests": 2,
                                 "web_fetch_requests": 1},
             "service_tier": "standard", "inference_geo": "not_available",
             "iterations": [{"input_tokens": 12, "output_tokens": output,
                             "type": "message"}],
             "speed": speed, "fallback_credit": None}
    if usage_extra:
        usage.update(usage_extra)
    e = entry(type="assistant", requestId=request_id, timestamp=ts,
              effort=effort, requestedModel=model,
              advisorModel="claude-opus-5", thinkingDurationMs=1500,
              message={"role": "assistant", "model": model,
                       "stop_reason": stop, "content": list(blocks),
                       "provider": "SomeHost", "usage": usage})
    if agent:
        e["agentId"] = agent
        e["isSidechain"] = True
    if extra:
        e.update(extra)
    return e


def api_request(ref, ts, shape, query_source="repl_main_thread", **kw):
    """The `api-request` record an assistant entry's requestRef points at.

    The real record also carries the request's params, cache-control layout
    and content digest; only the envelope the ingester reads is modelled.
    """
    e = {"type": "api-request", "sessionId": SESSION, "id": ref,
         "timestamp": ts, "version": "2.1.334", "querySource": query_source,
         "shapeHash": shape, "params": {"max_tokens": 32000}}
    e.update(kw)
    return e


ATTRIBUTION = {"attributionSkill": "acme:review",
               "attributionPlugin": "acme",
               "attributionMcpServer": "docs-server",
               "attributionMcpTool": "search"}


def tool_use(tool_id, name, inp):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": inp}


def tool_result(tool_id, ts, content, is_error=False, tool_use_result=None):
    e = entry(type="user", promptId="ignored", timestamp=ts,
              message={"role": "user",
                       "content": [{"type": "tool_result",
                                    "tool_use_id": tool_id,
                                    "content": content,
                                    "is_error": is_error}]})
    if tool_use_result is not None:
        e["toolUseResult"] = tool_use_result
    return e


def attachment(kind, ts, payload):
    return entry(type="attachment", timestamp=ts,
                 attachment=dict(payload, type=kind))


class TranscriptCase(unittest.TestCase):
    """A temp Claude directory with one project, plus a fresh database."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-ingest-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.claude_dir = os.path.join(self.tmp, ".claude")
        self.projects = os.path.join(self.claude_dir, "projects")
        os.makedirs(os.path.join(self.projects, PROJECT))
        self.con = db.connect(os.path.join(self.tmp, "metrics.db"))
        self.addCleanup(self.con.close)

    def write(self, entries, session=SESSION):
        path = os.path.join(self.projects, PROJECT, session + ".jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return path

    def write_subagent(self, agent_id, entries, session=SESSION):
        folder = os.path.join(self.projects, PROJECT, session, "subagents")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "agent-%s.jsonl" % agent_id)
        with open(path, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return path

    def ingest(self, force=True):
        return ji.ingest_tree(self.con, self.projects, force=force)

    def rows(self, sql, *args):
        return self.con.execute(sql, args).fetchall()

    def one(self, sql, *args):
        row = self.con.execute(sql, args).fetchone()
        return row[0] if row else None


# ---------------------------------------------------------------------------

class StreamedDuplicates(TranscriptCase):
    """One API request is written once per content block; the last one wins."""

    def transcript(self):
        return [
            human("p1", "do the thing", "2026-09-01T10:00:00.000Z"),
            # First block: the request has barely started streaming.
            assistant("req_A", "2026-09-01T10:00:01.000Z", output=4),
            # Final block: the complete usage for the same request.
            assistant("req_A", "2026-09-01T10:00:09.000Z", output=880),
        ]

    def test_last_chunk_wins(self):
        self.write(self.transcript())
        self.ingest()
        self.assertEqual(self.one("SELECT COUNT(*) FROM api_requests"), 1)
        self.assertEqual(self.one("SELECT output_tokens FROM api_requests"), 880)

    def test_reparse_corrects_a_stale_row(self):
        """A row captured mid-stream is repaired by re-parsing the file.

        This is the behaviour schema v8 exists for: before it, transcript
        inserts were insert-or-ignore and the stub row was permanent.
        """
        db.upsert_request(self.con, {
            "request_id": "req_A", "session_id": SESSION, "model": "claude-opus-5",
            "output_tokens": 4, "input_tokens": 12,
            "ts": "2026-09-01T10:00:01.000Z"}, "jsonl")
        self.con.commit()
        self.assertEqual(self.one("SELECT output_tokens FROM api_requests"), 4)
        self.write(self.transcript())
        self.ingest()
        self.assertEqual(self.one("SELECT output_tokens FROM api_requests"), 880)

    def test_a_smaller_row_never_wins(self):
        db.upsert_request(self.con, {
            "request_id": "req_A", "session_id": SESSION,
            "output_tokens": 5000}, "jsonl")
        self.write(self.transcript())
        self.ingest()
        self.assertEqual(self.one("SELECT output_tokens FROM api_requests"), 5000)

    def test_otel_rows_are_never_touched(self):
        db.upsert_request(self.con, {
            "request_id": "req_A", "session_id": SESSION, "output_tokens": 7,
            "cost_usd": 0.5, "cost_basis": "contracted"}, "otel")
        self.write(self.transcript())
        self.ingest()
        row = self.rows("SELECT output_tokens, cost_usd, source, cost_basis "
                        "FROM api_requests")[0]
        self.assertEqual(row, (7, 0.5, "otel", "contracted"))

    def test_new_columns_are_populated(self):
        self.write(self.transcript())
        self.ingest()
        row = self.rows(
            """SELECT effort, speed, thinking_tokens, stop_reason,
                      server_tool_requests, service_tier, inference_geo,
                      context_tokens FROM api_requests""")[0]
        self.assertEqual(row[:4], ("high", "standard", 7, "end_turn"))
        self.assertEqual(row[4], 3)          # 2 web_search + 1 web_fetch
        self.assertEqual(row[5:7], ("standard", "not_available"))
        self.assertEqual(row[7], 12 + 4000 + 300)


class NestedAgentFixture:
    """Subagent cc33, launched by subagent pa11 (not by the main thread).

    cc33's file carries every per-request field a 2.1.334 transcript writes,
    including the api-request record its requestRef points at; pa11's file
    holds the Agent call and the launch result naming cc33, which is the only
    place a parent agent can be read from.
    """

    AGENT = "cc33"
    # The agent that launched cc33: a subagent of its own, which is the only
    # case a request has a parent agent to name (the main thread is not one).
    PARENT = "pa11"

    def subagent_entries(self, request_id):
        ref = "ref-" + request_id
        return [
            entry(type="user", promptId="p1", agentId=self.AGENT,
                 isSidechain=True, timestamp="2026-09-01T10:05:00.000Z",
                 message={"role": "user", "content": "go"}),
            api_request(ref, "2026-09-01T10:05:00.500Z", "shape-1",
                        query_source="agent:builtin:general-purpose",
                        agentId=self.AGENT),
            assistant(request_id, "2026-09-01T10:05:01.000Z", agent=self.AGENT,
                      output=200, speed="fast", effort="low", thinking=42,
                      stop="tool_use",
                      extra=dict(ATTRIBUTION, requestRef=ref)),
        ]

    def write_parent(self):
        """pa11's own transcript: it calls Agent, and the result names cc33."""
        launch = "toolu_launch_cc33"
        self.write_subagent(self.PARENT, [
            entry(type="user", promptId="p1", agentId=self.PARENT,
                  isSidechain=True, timestamp="2026-09-01T10:04:00.000Z",
                  message={"role": "user", "content": "split the work"}),
            assistant("req_P", "2026-09-01T10:04:01.000Z", agent=self.PARENT,
                      blocks=[tool_use(launch, "Agent",
                                       {"subagent_type": "general-purpose",
                                        "description": "half of it",
                                        "prompt": "do half"})]),
            dict(tool_result(launch, "2026-09-01T10:06:00.000Z", "done",
                             tool_use_result={
                                 "status": "completed", "agentId": self.AGENT,
                                 "agentType": "general-purpose",
                                 "resolvedModel": "claude-sonnet-5",
                                 "totalDurationMs": 60000, "totalTokens": 9000,
                                 "totalToolUseCount": 4}),
                 agentId=self.PARENT, isSidechain=True),
        ])


class OtelThenTranscriptFillsHoles(NestedAgentFixture, TranscriptCase):
    """The live ordering: OTel writes first, the transcript arrives later.

    test_otel_rows_are_never_touched (above) only checks half of the bargain
    in db.py's storage rules - that an OTel row's own columns survive a later
    transcript ingest. This checks the other half, which is the one CLAUDE.md
    says already cost real data: every column in db.OTEL_FILLS_ONLY that the
    OTel row left NULL must come out filled with the transcript's own value,
    because in live mode the receiver writes a request seconds after it
    happens and the transcript is read later - that is the only order
    effort/speed/thinking_tokens/agent_name (etc.) are ever recoverable in.
    """

    def test_every_otel_hole_is_filled_with_the_transcripts_own_value(self):
        # req_A: OTel got here first, so every OTEL_FILLS_ONLY column starts
        # as a hole. output_tokens is deliberately lower than the transcript's
        # (150 < 200): the fill guard requires the transcript carry at least
        # as many, so this also proves the fill is not simply unconditional.
        db.upsert_request(self.con, {
            "request_id": "req_A", "session_id": SESSION,
            "query_source": "agent:builtin:general-purpose",
            "output_tokens": 150, "cost_usd": 0.75}, "otel")
        self.con.commit()
        cols = sorted(db.OTEL_FILLS_ONLY)
        before = self.rows(
            "SELECT %s FROM api_requests" % ",".join(cols))[0]
        self.assertTrue(all(v is None for v in before),
                        "fixture bug: a fill-only column was not a hole")

        # req_B never touched by OTel: ingesting the identical subagent
        # content shows what the transcript alone writes there, which is the
        # reference req_A's fill must match - so nothing here is hand-encoded.
        self.write_subagent(self.AGENT,
                            self.subagent_entries("req_A")
                            + self.subagent_entries("req_B"))
        self.write_parent()
        self.ingest()

        sql = "SELECT %s FROM api_requests WHERE request_id=?" % ",".join(cols)
        filled = self.rows(sql, "req_A")[0]
        reference = self.rows(sql, "req_B")[0]
        for col, got, want in zip(cols, filled, reference):
            self.assertIsNotNone(got, "%s stayed a hole after the transcript "
                                      "arrived" % col)
            self.assertEqual(got, want, "%s did not take the transcript's "
                                        "own value" % col)

        # The other half of the bargain: OTel-owned columns must not move.
        owned = self.rows(
            "SELECT output_tokens, cost_usd, source FROM api_requests "
            "WHERE request_id='req_A'")[0]
        self.assertEqual(owned, (150, 0.75, "otel"))


class RequestFillGuard(unittest.TestCase):
    """REQUEST_SQL_JSONL_FILL's guard: fewer output tokens must not cement a
    hole's value where no re-parse could ever move it again (COALESCE keeps
    the first non-NULL value it is given forever).
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-fill-guard-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.con = db.connect(os.path.join(self.tmp, "metrics.db"))
        self.addCleanup(self.con.close)
        db.upsert_request(self.con, {
            "request_id": "req_X", "session_id": SESSION,
            "output_tokens": 500, "cost_usd": 1.2}, "otel")
        self.con.commit()

    def holes(self):
        cols = sorted(db.OTEL_FILLS_ONLY)
        row = self.con.execute(
            "SELECT %s FROM api_requests WHERE request_id='req_X'"
            % ",".join(cols)).fetchone()
        return dict(zip(cols, row))

    def fill(self, output_tokens):
        db.upsert_request(self.con, {
            "request_id": "req_X", "output_tokens": output_tokens,
            "thinking_tokens": 7, "stop_reason": "end_turn",
            "effort": "high", "speed": "standard"}, "jsonl")

    def test_fewer_output_tokens_leaves_the_holes_null(self):
        """A half-streamed content block must not cement a wrong value."""
        self.fill(4)
        got = self.holes()
        self.assertTrue(all(v is None for v in got.values()), got)

    def test_equal_output_tokens_fills_the_holes(self):
        self.fill(500)
        got = self.holes()
        self.assertEqual(got["thinking_tokens"], 7)
        self.assertEqual(got["stop_reason"], "end_turn")

    def test_more_output_tokens_fills_the_holes(self):
        self.fill(880)
        got = self.holes()
        self.assertEqual(got["thinking_tokens"], 7)
        self.assertEqual(got["stop_reason"], "end_turn")


class PromptText(TranscriptCase):
    """The IDE prepends its own text block in front of what a person typed."""

    WRAPPER = ("<ide_opened_file>The user opened the file /home/someone/repo/"
               "src/a/very/long/path/to/some/module.py in the IDE. This may or "
               "may not be related to the current task.</ide_opened_file>")

    def test_wrapper_is_stripped_and_the_prompt_is_searchable(self):
        self.write([
            human("p1", None, "2026-09-01T10:00:00.000Z", blocks=[
                {"type": "text", "text": self.WRAPPER},
                {"type": "text", "text": "rename the widget factory"}]),
            assistant("req_A", "2026-09-01T10:00:01.000Z"),
        ])
        self.ingest()
        text = self.one("SELECT text FROM prompts WHERE prompt_id='p1'")
        self.assertEqual(text, "rename the widget factory")
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM prompts WHERE text LIKE '%widget%'"), 1)

    def test_a_wrapper_only_turn_still_gets_text(self):
        """Never store a blank row: fall back to the envelope's contents."""
        msg = {"content": [{"type": "text", "text": self.WRAPPER}]}
        self.assertIn("The user opened the file", ji.prompt_text(msg))

    def test_wrapper_alone_is_not_a_prompt(self):
        self.assertTrue(ji.is_injected_text(
            {"content": [{"type": "text", "text": self.WRAPPER}]}))
        self.assertFalse(ji.is_injected_text(
            {"content": [{"type": "text", "text": self.WRAPPER},
                         {"type": "text", "text": "hello"}]}))

    def test_ide_wrappers_are_not_injection_markers(self):
        # Removing it from INJECTED_PREFIXES is the fix; keep it removed.
        self.assertNotIn("<ide_opened_file>", ji.INJECTED_PREFIXES)


class TaskNotificationFolding(TranscriptCase):
    """A background agent reports back through a prompt nobody typed."""

    def build(self):
        self.write([
            human("p-human", "run three agents", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", blocks=[
                tool_use("toolu_1", "Agent",
                         {"description": "Survey the tools",
                          "subagent_type": "general-purpose",
                          "model": "opus", "prompt": "go"})]),
            tool_result("toolu_1", "2026-09-01T10:00:02.000Z", "launched",
                        tool_use_result={"isAsync": True,
                                         "status": "async_launched",
                                         "agentId": "aa11bb22",
                                         "description": "Survey the tools",
                                         "resolvedModel": "claude-opus-5[1m]"}),
            entry(type="user", promptId="p-notify",
                  timestamp="2026-09-01T10:05:00.000Z",
                  origin={"kind": "task-notification"},
                  message={"role": "user",
                           "content": "<task-notification>\n<task-id>x</task-id>"
                                      "\n</task-notification>"}),
        ])
        self.write_subagent("aa11bb22", [
            entry(type="user", promptId="p-notify", agentId="aa11bb22",
                  isSidechain=True, timestamp="2026-09-01T10:01:00.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_sub", "2026-09-01T10:02:00.000Z", output=555,
                      agent="aa11bb22", model="claude-opus-5"),
        ])
        self.ingest()

    def test_notification_prompt_folds_to_the_human_prompt(self):
        self.build()
        row = self.rows("SELECT injected, canonical_id, kind FROM prompts "
                        "WHERE prompt_id='p-notify'")[0]
        self.assertEqual(row, (1, "p-human", "task-notification"))

    def test_human_prompt_keeps_injected_zero(self):
        self.build()
        self.assertEqual(
            self.rows("SELECT injected, kind FROM prompts WHERE prompt_id='p-human'")[0],
            (0, "human"))

    def test_subagent_usage_hangs_off_the_notification(self):
        self.build()
        self.assertEqual(
            self.rows("SELECT prompt_id, agent_name, query_source, output_tokens "
                      "FROM api_requests WHERE request_id='req_sub'")[0],
            ("p-notify", "aa11bb22", "subagent", 555))

    def test_agents_table_is_populated(self):
        self.build()
        row = self.rows(
            """SELECT session_id, prompt_id, subagent_type, requested_model,
                      resolved_model, description, tool_use_id
               FROM agents WHERE agent_id='aa11bb22'""")[0]
        self.assertEqual(row, (SESSION, "p-human", "general-purpose", "opus",
                               "claude-opus-5[1m]", "Survey the tools",
                               "toolu_1"))

    def test_agent_id_joins_the_subagent_transcript(self):
        self.build()
        self.assertEqual(
            self.one("""SELECT COUNT(*) FROM api_requests r
                        JOIN agents a ON a.agent_id = r.agent_name"""), 1)

    def test_prompt_kind_from_text_when_no_origin_marker(self):
        self.assertEqual(
            ji.prompt_kind({}, "<task-notification>\nx"), "task-notification")
        self.assertEqual(ji.prompt_kind({"origin": {"kind": "coordinator"}}),
                         "coordinator")
        self.assertEqual(ji.prompt_kind({"origin": {"kind": "teammate"}}), "team")
        self.assertEqual(ji.prompt_kind({"origin": {"kind": "command"}}),
                         "command")
        self.assertEqual(ji.prompt_kind({"origin": {"kind": "wat"}}), "other")
        self.assertEqual(ji.prompt_kind({}, "<command-name>/loop"), "command")
        self.assertIsNone(ji.prompt_kind({}, "just a sentence"))

    def test_unknown_kinds_are_recorded_as_other(self):
        """A marker a later CLI invents must not vanish from the table."""
        for raw in ("something-new", "sdk-driver", ""):
            kind = ji.prompt_kind({"origin": {"kind": raw}})
            self.assertTrue(kind is None or kind in ji.KNOWN_KINDS, raw)
        self.assertEqual(ji.prompt_kind({"origin": {"kind": "something-new"}}),
                         "other")


class SessionEvents(TranscriptCase):

    def test_context_reading_from_the_attachment(self):
        self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            attachment("total_tokens_reminder", "2026-09-01T10:00:05.000Z",
                       {"text": "<total_tokens>14967339 tokens left</total_tokens>"}),
            assistant("req_A", "2026-09-01T10:00:06.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT prompt_id, value FROM session_events "
                      "WHERE kind='context'"),
            [("p1", 14967339)])

    def test_compaction_marker(self):
        self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            entry(type="user", promptId="p2", isCompactSummary=True,
                  timestamp="2026-09-01T11:00:00.000Z",
                  message={"role": "user",
                           "content": "This session is being continued from a "
                                      "previous conversation."}),
            assistant("req_A", "2026-09-01T11:00:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.one("SELECT detail FROM session_events WHERE kind='compact'"),
            "isCompactSummary")

    def test_model_effort_and_speed_switches(self):
        self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z",
                      model="claude-opus-5", effort="high", speed="standard"),
            assistant("req_B", "2026-09-01T10:05:00.000Z",
                      model="claude-sonnet-5", effort="low", speed="fast"),
        ])
        self.ingest()
        got = dict(self.rows("SELECT kind, detail FROM session_events "
                             "WHERE kind LIKE '%switch'"))
        self.assertEqual(got, {
            "model_switch": "claude-opus-5->claude-sonnet-5",
            "effort_switch": "high->low",
            "speed_switch": "standard->fast"})

    def test_subagent_requests_do_not_count_as_switches(self):
        self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", model="claude-opus-5"),
        ])
        self.write_subagent("bb99", [
            entry(type="user", promptId="p1", agentId="bb99", isSidechain=True,
                  timestamp="2026-09-01T10:00:02.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_S", "2026-09-01T10:00:03.000Z", agent="bb99",
                      model="claude-haiku-4-5"),
        ])
        self.ingest()
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM session_events WHERE kind='model_switch'"),
            0)

    def test_events_do_not_multiply_on_re_ingest(self):
        self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            attachment("total_tokens_reminder", "2026-09-01T10:00:05.000Z",
                       {"text": "<total_tokens>500 tokens left</total_tokens>"}),
            assistant("req_A", "2026-09-01T10:00:06.000Z"),
        ])
        self.ingest()
        self.ingest()
        self.ingest()
        self.assertEqual(self.one("SELECT COUNT(*) FROM session_events"), 1)

    def test_switch_is_recomputed_from_the_db_on_an_append(self):
        """An incremental re-ingest starts mid-session; the previous request
        is in the database, not in the part of the file being read."""
        first = [human("p1", "hello", "2026-09-01T10:00:00.000Z"),
                 assistant("req_A", "2026-09-01T10:00:01.000Z",
                           model="claude-opus-5")]
        self.write(first)
        self.ingest(force=False)
        self.write(first + [assistant("req_B", "2026-09-01T10:30:00.000Z",
                                      model="claude-sonnet-5")])
        self.ingest(force=False)
        self.assertEqual(
            self.one("SELECT detail FROM session_events WHERE kind='model_switch'"),
            "claude-opus-5->claude-sonnet-5")

    def test_a_full_reparse_does_not_invent_a_switch(self):
        """Seeding must be bounded by the timestamp, or a forced re-parse
        compares a session's first request against its own last one."""
        self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", model="claude-opus-5"),
            assistant("req_B", "2026-09-01T10:05:00.000Z", model="claude-sonnet-5"),
        ])
        self.ingest()
        self.ingest()
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM session_events WHERE kind='model_switch'"),
            1)


class SessionDescriptors(TranscriptCase):

    def test_branch_version_entrypoint_and_span(self):
        path = self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            entry(type="user", promptId="p2", permissionMode="bypassPermissions",
                  timestamp="2026-09-01T10:00:02.000Z",
                  origin={"kind": "coordinator"},
                  message={"role": "user", "content": "<coordinator>x"}),
            assistant("req_A", "2026-09-01T12:00:00.000Z"),
        ])
        self.ingest()
        row = self.rows(
            """SELECT git_branch, cli_version, entrypoint, permission_mode,
                      transcript_path, first_ts, last_ts FROM sessions""")[0]
        self.assertEqual(row[:4], ("main", "2.1.258", "claude-vscode",
                                   "bypassPermissions"))
        self.assertEqual(row[4], path)
        self.assertEqual(row[5], "2026-09-01T10:00:00.000Z")
        self.assertEqual(row[6], "2026-09-01T12:00:00.000Z")


class ToolCallSizes(TranscriptCase):

    def build(self):
        big = "x" * 5000
        self.write([
            human("p1", "read some files", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", blocks=[
                tool_use("toolu_ok", "Read", {"file_path": "/tmp/a.txt"}),
                tool_use("toolu_bad", "Bash", {"command": "false"}),
                tool_use("toolu_bash", "Bash", {"command": "echo hi"}),
                tool_use("toolu_skill", "Skill", {"skill": "dataviz"})]),
            tool_result("toolu_ok", "2026-09-01T10:00:02.000Z", big),
            tool_result("toolu_bad", "2026-09-01T10:00:03.000Z",
                        "Error: command failed", is_error=True),
            # A Bash result's real weight is in toolUseResult, which the
            # visible block only summarises.
            tool_result("toolu_bash", "2026-09-01T10:00:04.000Z", "hi",
                        tool_use_result={"stdout": "hi" * 100, "stderr": "",
                                         "interrupted": False}),
        ])
        self.ingest()

    def test_result_bytes(self):
        self.build()
        self.assertEqual(self.one("SELECT result_bytes FROM tool_calls "
                                  "WHERE tool_use_id='toolu_ok'"), 5000)
        self.assertEqual(self.one("SELECT result_bytes FROM tool_calls "
                                  "WHERE tool_use_id='toolu_bash'"), 200)

    def test_request_id_is_the_entry_that_asked(self):
        self.build()
        self.assertEqual(self.rows("SELECT DISTINCT request_id FROM "
                                   "tool_calls"), [("req_A",)])

    def test_request_id_fills_an_otel_row_and_never_replaces(self):
        """OTel's tool_result carries it only from 2.1.310: an older live
        row is a hole the transcript fills, a newer one is left alone."""
        db.insert_tool_calls(self.con, [
            ("toolu_ok", None, SESSION, None, "Read", None, "otel"),
            ("toolu_bad", None, SESSION, None, "Bash", None, "otel", None,
             None, None, None, None, None, "req_from_otel")])
        self.con.commit()
        self.build()
        self.assertEqual(
            self.rows("SELECT tool_use_id, request_id FROM tool_calls "
                      "WHERE tool_use_id IN ('toolu_ok', 'toolu_bad') "
                      "ORDER BY tool_use_id"),
            [("toolu_bad", "req_from_otel"), ("toolu_ok", "req_A")])

    def test_input_bytes_and_detail(self):
        self.build()
        row = self.rows("SELECT input_bytes, detail, tool_name FROM tool_calls "
                        "WHERE tool_use_id='toolu_skill'")[0]
        self.assertEqual(row[1:], ("dataviz", "Skill"))
        # Compact separators: the size is a property of the input, not of
        # the serialiser's spacing (and one encoder is reused per run).
        self.assertEqual(row[0], len(json.dumps({"skill": "dataviz"},
                                                separators=(",", ":"))))

    def test_is_error(self):
        self.build()
        self.assertEqual(dict(self.rows(
            "SELECT tool_use_id, is_error FROM tool_calls "
            "WHERE tool_use_id IN ('toolu_ok','toolu_bad')")),
            {"toolu_ok": 0, "toolu_bad": 1})

    def test_a_result_without_a_call_creates_no_row(self):
        self.build()
        self.assertIsNone(self.one("SELECT tool_name FROM tool_calls "
                                   "WHERE tool_use_id='toolu_missing'"))

    def test_fill_null_never_overwrites(self):
        self.build()
        db.insert_tool_call(self.con, "toolu_ok", None, None, None, "mcp_tool",
                            None, "otel", duration_ms=1234)
        self.assertEqual(self.rows(
            "SELECT tool_name, result_bytes, duration_ms FROM tool_calls "
            "WHERE tool_use_id='toolu_ok'")[0], ("Read", 5000, 1234))

    def test_content_len_handles_block_lists(self):
        self.assertEqual(ji.content_len("abc"), 3)
        self.assertEqual(ji.content_len([{"type": "text", "text": "abcd"}]), 4)
        self.assertEqual(ji.content_len(None), 0)


class FileHistoryRecovery(TranscriptCase):
    """Subagent Edit/Write calls leave no toolUseResult; the undo history does.

    Layout verified on disk: ~/.claude/file-history/<session>/<hash>@v<N>,
    where <hash> is sha256(absolute path)[:16] and each file is a full copy of
    that version.
    """

    TARGET = "/home/someone/repo/module.py"

    def build(self, versions):
        folder = os.path.join(self.claude_dir, "file-history", SESSION)
        os.makedirs(folder, exist_ok=True)
        digest = ji.backup_hash(self.TARGET)
        for number, body in versions.items():
            with open(os.path.join(folder, "%s@v%d" % (digest, number)),
                      "w", encoding="utf-8") as f:
                f.write(body)
        self.write([
            human("p1", "refactor it", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", blocks=[
                tool_use("toolu_agent", "Agent", {"subagent_type": "general-purpose",
                                                  "description": "edit"})]),
            tool_result("toolu_agent", "2026-09-01T10:00:02.000Z", "done",
                        tool_use_result={"agentId": "cc33", "status": "done",
                                         "resolvedModel": "claude-opus-5"}),
            {"type": "file-history-delta", "trackingPath": "module.py",
             "backup": {"backupFileName": None, "version": 1,
                        "backupTime": "2026-09-01T10:00:03.000Z",
                        "realParentDir": "/home/someone/repo"}},
            {"type": "file-history-snapshot", "messageId": "m1",
             "snapshot": {"messageId": "m1",
                          "timestamp": "2026-09-01T10:10:00.000Z",
                          "trackedFileBackups": {
                              "module.py": {
                                  "backupFileName": "%s@v2" % digest,
                                  "version": 2,
                                  "backupTime": "2026-09-01T10:10:00.000Z",
                                  "realParentDir": "/home/someone/repo"}}}},
        ])
        # The subagent edits the file; its user turns carry no toolUseResult,
        # so nothing about the change reaches `edits` the usual way.
        self.write_subagent("cc33", [
            entry(type="user", promptId="p1", agentId="cc33", isSidechain=True,
                  timestamp="2026-09-01T10:05:00.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_S", "2026-09-01T10:05:01.000Z", agent="cc33", blocks=[
                tool_use("toolu_edit", "Edit", {"file_path": self.TARGET,
                                                "old_string": "a",
                                                "new_string": "b"})]),
            entry(type="user", promptId="p1", agentId="cc33", isSidechain=True,
                  timestamp="2026-09-01T10:05:02.000Z",
                  message={"role": "user",
                           "content": [{"type": "tool_result",
                                        "tool_use_id": "toolu_edit",
                                        "content": "ok"}]}),
        ])
        self.ingest()

    def test_recovers_the_diff(self):
        self.build({1: "one\ntwo\nthree\n", 2: "one\nTWO\nthree\nfour\n"})
        row = self.rows(
            """SELECT prompt_id, session_id, file_path, kind, lines_added,
                      lines_removed, source FROM edits WHERE source='file-history'""")
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0][:4], ("p1", SESSION, self.TARGET, "update"))
        self.assertEqual(row[0][4:], (2, 1, "file-history"))

    def test_one_version_cannot_be_diffed(self):
        self.build({2: "one\nTWO\n"})
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM edits WHERE source='file-history'"), 0)

    def test_never_double_counts_a_measured_edit(self):
        db.insert_edit(self.con, "toolu_other", "p1", SESSION,
                       "2026-09-01T10:04:00.000Z", self.TARGET, "update",
                       9, 9, 9, None, "jsonl")
        self.build({1: "one\ntwo\n", 2: "one\nTWO\nthree\n"})
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM edits WHERE source='file-history'"), 0)

    def test_backup_hash_matches_the_cli(self):
        # Checked against a real ~/.claude/file-history entry.
        self.assertEqual(len(ji.backup_hash("/tmp/x")), 16)
        self.assertNotEqual(ji.backup_hash("/tmp/x"), ji.backup_hash("/tmp/y"))

    def test_recovery_is_idempotent(self):
        self.build({1: "one\ntwo\nthree\n", 2: "one\nTWO\nthree\nfour\n"})
        self.ingest()
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM edits WHERE source='file-history'"), 1)


class FileHistoryPathShapes(unittest.TestCase):
    """join_tracked keeps a recorded path in the flavour it was recorded in.

    The hash is taken over the exact string the CLI used, so a separator
    spliced in by the local os.path flavour makes every lookup miss. These ran
    red on Windows before join_tracked existed.
    """

    def test_posix_parent_stays_posix(self):
        self.assertEqual(
            ji.join_tracked("/home/someone/repo", "module.py"),
            "/home/someone/repo/module.py")

    def test_windows_parent_stays_windows(self):
        self.assertEqual(
            ji.join_tracked(r"Y:\projects\app", r"src\main.py"),
            r"Y:\projects\app\src\main.py")

    def test_subdirectories_are_kept_not_reduced_to_a_basename(self):
        self.assertEqual(
            ji.join_tracked("/repo", "pipeline/src/app/load.py"),
            "/repo/pipeline/src/app/load.py")
        self.assertEqual(
            ji.join_tracked(r"C:\repo", r"pipeline\src\load.py"),
            r"C:\repo\pipeline\src\load.py")

    def test_no_parent_leaves_the_relative_path(self):
        self.assertEqual(ji.join_tracked(None, "a/b.py"), "a/b.py")

    def test_hash_matches_the_cli_for_a_windows_path(self):
        """Reproduces a real backup name seen on disk."""
        full = ji.join_tracked(r"Y:\projects-software\academic-analysis",
                               r"pipeline\src\aa_pipeline\load_gsu.py")
        self.assertEqual(ji.backup_hash(full), "0aff3496a3a682c2")


class FileHistoryRealShape(TranscriptCase):
    """The shape real transcripts use, which is not the one above.

    On every snapshot checked: `realParentDir` is null, the tracked key is
    RELATIVE to the session cwd and keeps its subdirectories, and
    `backupFileName` is present and is the literal name on disk. Recovery has
    to work from the name rather than from a hash it derived itself, so these
    backups are deliberately named nothing like a hash of anything.
    """

    REL = "pipeline/src/load.py"
    ABS = "/home/someone/repo/pipeline/src/load.py"   # cwd from entry()

    def build(self, versions):
        folder = os.path.join(self.claude_dir, "file-history", SESSION)
        os.makedirs(folder, exist_ok=True)
        for name, body in versions.items():
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write(body)
        self.write([
            human("p1", "refactor it", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", blocks=[
                tool_use("toolu_agent", "Agent",
                         {"subagent_type": "general-purpose",
                          "description": "edit"})]),
            tool_result("toolu_agent", "2026-09-01T10:00:02.000Z", "done",
                        tool_use_result={"agentId": "cc33", "status": "done",
                                         "resolvedModel": "claude-opus-5"}),
            {"type": "file-history-snapshot", "messageId": "m1",
             "snapshot": {"messageId": "m1",
                          "timestamp": "2026-09-01T10:10:00.000Z",
                          "trackedFileBackups": {
                              self.REL: {"backupFileName": "notahash@v1",
                                         "version": 1,
                                         "backupTime": "2026-09-01T10:04:00.000Z",
                                         "realParentDir": None}}}},
            {"type": "file-history-snapshot", "messageId": "m2",
             "snapshot": {"messageId": "m2",
                          "timestamp": "2026-09-01T10:11:00.000Z",
                          "trackedFileBackups": {
                              self.REL: {"backupFileName": "notahash@v2",
                                         "version": 2,
                                         "backupTime": "2026-09-01T10:06:00.000Z",
                                         "realParentDir": None}}}},
        ])
        self.write_subagent("cc33", [
            entry(type="user", promptId="p1", agentId="cc33", isSidechain=True,
                  timestamp="2026-09-01T10:05:00.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_S", "2026-09-01T10:05:01.000Z", agent="cc33", blocks=[
                tool_use("toolu_edit", "Edit", {"file_path": self.ABS,
                                                "old_string": "a",
                                                "new_string": "b"})]),
            entry(type="user", promptId="p1", agentId="cc33", isSidechain=True,
                  timestamp="2026-09-01T10:05:02.000Z",
                  message={"role": "user",
                           "content": [{"type": "tool_result",
                                        "tool_use_id": "toolu_edit",
                                        "content": "ok"}]}),
        ])
        self.ingest()

    def test_recovers_from_the_recorded_backup_name(self):
        self.build({"notahash@v1": "one\ntwo\nthree\n",
                    "notahash@v2": "one\nTWO\nthree\nfour\n"})
        row = self.rows(
            """SELECT prompt_id, session_id, file_path, kind, lines_added,
                      lines_removed FROM edits WHERE source='file-history'""")
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0], ("p1", SESSION, self.ABS, "update", 2, 1))

    def test_the_stored_path_is_absolute_via_the_session_cwd(self):
        """A relative key must not be stored as the file's identity."""
        self.build({"notahash@v1": "a\n", "notahash@v2": "a\nb\n"})
        self.assertEqual(
            self.one("SELECT file_path FROM edits WHERE source='file-history'"),
            self.ABS)

    def test_recovery_is_idempotent(self):
        self.build({"notahash@v1": "a\n", "notahash@v2": "a\nb\n"})
        self.ingest()
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM edits WHERE source='file-history'"), 1)

    def test_a_missing_backup_file_is_not_trusted(self):
        """A name the transcript records but disk does not have is skipped."""
        self.build({"notahash@v1": "a\n"})      # v2 named but never written
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM edits WHERE source='file-history'"), 0)

    def test_another_spelling_of_the_same_path_is_still_measured(self):
        """The double count this pass produced against real data.

        A tool call reports the working-copy path while the snapshot's
        realParentDir can be the UNC target of the same mapped drive, so the
        strings differ and the "already measured" guard sailed straight past
        an edit that had been counted exactly once already.
        """
        db.insert_edit(self.con, "toolu_real", "p1", SESSION,
                       "2026-09-01T10:04:30.000Z",
                       r"y:\repo\pipeline\src\LOAD.py", "update",
                       2, 1, 9, None, "jsonl")
        self.build({"notahash@v1": "one\ntwo\nthree\n",
                    "notahash@v2": "one\nTWO\nthree\nfour\n"})
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM edits WHERE source='file-history'"),
            0, "the same file was counted twice under two spellings")

    def test_path_key_sees_through_drive_unc_and_case(self):
        self.assertEqual(
            ji._path_key(r"y:\repo\src\x.py"),
            ji._path_key(r"\\HOST\Share\repo\src\X.PY"))
        self.assertEqual(ji._path_key("/home/a/b/x.py"),
                         ji._path_key(r"C:\other\x.py"))
        self.assertNotEqual(ji._path_key("/repo/x.py"),
                            ji._path_key("/repo/y.py"))


SESSION2 = "66666666-7777-8888-9999-aaaaaaaaaaaa"


class FileHistoryBatching(TranscriptCase):
    """recover_file_history moved from one query per session to batched
    IN (...) reads (_edit_gaps, _session_prompts, _session_cwds,
    _measured_paths) across every session touched by one ingest pass. These
    pin that the batching still keys everything per session: a session with
    nothing to recover must not swallow, or lend its directory to, another
    session's real one.
    """

    def _write_main(self, session, target, agent_id, tracked=True):
        entries = [
            human("p1", "refactor it", "2026-09-01T10:00:00.000Z"),
            assistant("req_" + agent_id, "2026-09-01T10:00:01.000Z", blocks=[
                tool_use("toolu_agent_" + agent_id, "Agent",
                         {"subagent_type": "general-purpose",
                          "description": "edit"})]),
            tool_result("toolu_agent_" + agent_id, "2026-09-01T10:00:02.000Z",
                        "done", tool_use_result={"agentId": agent_id,
                                                 "status": "done",
                                                 "resolvedModel": "claude-opus-5"}),
        ]
        if tracked:
            digest = ji.backup_hash(target)
            name = os.path.basename(target)
            parent = os.path.dirname(target)
            entries += [
                {"type": "file-history-delta", "trackingPath": name,
                 "backup": {"backupFileName": None, "version": 1,
                            "backupTime": "2026-09-01T10:00:03.000Z",
                            "realParentDir": parent}},
                {"type": "file-history-snapshot", "messageId": "m1",
                 "snapshot": {"messageId": "m1",
                              "timestamp": "2026-09-01T10:10:00.000Z",
                              "trackedFileBackups": {
                                  name: {"backupFileName": "%s@v2" % digest,
                                        "version": 2,
                                        "backupTime": "2026-09-01T10:10:00.000Z",
                                        "realParentDir": parent}}}},
            ]
        self.write(entries, session=session)

    def _write_subagent_edit(self, session, agent_id, target, tool_use_id):
        self.write_subagent(agent_id, [
            entry(type="user", promptId="p1", agentId=agent_id,
                 isSidechain=True, timestamp="2026-09-01T10:05:00.000Z",
                 message={"role": "user", "content": "go"}),
            assistant("req_S_" + agent_id, "2026-09-01T10:05:01.000Z",
                      agent=agent_id, blocks=[
                          tool_use(tool_use_id, "Edit",
                                  {"file_path": target, "old_string": "a",
                                   "new_string": "b"})]),
            entry(type="user", promptId="p1", agentId=agent_id,
                 isSidechain=True, timestamp="2026-09-01T10:05:02.000Z",
                 message={"role": "user",
                          "content": [{"type": "tool_result",
                                      "tool_use_id": tool_use_id,
                                      "content": "ok"}]}),
        ], session=session)

    def _write_backups(self, session, target, versions):
        folder = os.path.join(self.claude_dir, "file-history", session)
        os.makedirs(folder, exist_ok=True)
        digest = ji.backup_hash(target)
        for number, body in versions.items():
            with open(os.path.join(folder, "%s@v%d" % (digest, number)),
                      "w", encoding="utf-8") as f:
                f.write(body)

    def test_two_sessions_one_pass_only_the_one_with_a_real_gap_recovers(self):
        """Session 2's edit is already measured from an ordinary tool result;
        the batched gap count must not let that erase session 1's real gap,
        or borrow session 1's recovery for session 2.
        """
        target_a = "/home/someone/repo/a.py"
        target_b = "/home/someone/repo/b.py"
        self._write_main(SESSION, target_a, "aaAA")
        self._write_subagent_edit(SESSION, "aaAA", target_a, "toolu_edit_a")
        self._write_backups(SESSION, target_a,
                            {1: "one\ntwo\n", 2: "one\nTWO\nthree\n"})

        self._write_main(SESSION2, target_b, "bbBB")
        self._write_subagent_edit(SESSION2, "bbBB", target_b, "toolu_edit_b")
        self._write_backups(SESSION2, target_b, {1: "x\ny\n", 2: "x\nY\nz\n"})
        # No gap for session 2: its edit already landed the ordinary way.
        db.insert_edit(self.con, "toolu_edit_b", "p1", SESSION2,
                       "2026-09-01T10:05:02.000Z", target_b, "update",
                       1, 0, 1, "bbBB", "jsonl")

        self.ingest()

        rows = self.rows("SELECT session_id, file_path FROM edits "
                         "WHERE source='file-history'")
        self.assertEqual(rows, [(SESSION, target_a)],
                         "session 2's already-measured edit must not "
                         "reappear, and session 1's must not be lost")

    def test_only_the_session_with_a_directory_on_disk_recovers(self):
        """Both sessions have a real gap and tracked file-history entries;
        only session 1 has a file-history directory on disk (session 2's
        was, say, never written). Session 2 must be skipped cleanly rather
        than crashing the batch or borrowing session 1's files.
        """
        target_a = "/home/someone/repo/a.py"
        target_b = "/home/someone/repo/b.py"
        self._write_main(SESSION, target_a, "aaAA")
        self._write_subagent_edit(SESSION, "aaAA", target_a, "toolu_edit_a")
        self._write_backups(SESSION, target_a,
                            {1: "one\ntwo\n", 2: "one\nTWO\nthree\n"})

        self._write_main(SESSION2, target_b, "bbBB")
        self._write_subagent_edit(SESSION2, "bbBB", target_b, "toolu_edit_b")
        # Deliberately no _write_backups() call for session 2.

        self.ingest()

        rows = self.rows("SELECT session_id, file_path FROM edits "
                         "WHERE source='file-history'")
        self.assertEqual(rows, [(SESSION, target_a)])


class SingleFileEntryPoint(TranscriptCase):
    """What the SessionEnd hook calls."""

    def test_ingests_a_main_transcript(self):
        path = self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            assistant("req_A", "2026-09-01T10:00:01.000Z", output=42),
        ])
        self.assertTrue(ji.ingest_file(self.con, path))
        self.assertEqual(self.one("SELECT output_tokens FROM api_requests"), 42)
        self.assertEqual(self.one("SELECT COUNT(*) FROM ingest_state"), 1)

    def test_ingests_a_subagent_transcript(self):
        path = self.write_subagent("dd44", [
            entry(type="user", promptId="p1", agentId="dd44", isSidechain=True,
                  timestamp="2026-09-01T10:00:00.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_S", "2026-09-01T10:00:01.000Z", agent="dd44",
                      output=13),
        ])
        ji.ingest_file(self.con, path)
        self.assertEqual(
            self.rows("SELECT agent_name, query_source, output_tokens "
                      "FROM api_requests")[0], ("dd44", "subagent", 13))

    def test_shape_detection(self):
        main = self.write([human("p1", "hi", "2026-09-01T10:00:00.000Z")])
        sub = self.write_subagent("ee55", [
            entry(type="user", promptId="p1", agentId="ee55", isSidechain=True,
                  timestamp="2026-09-01T10:00:00.000Z",
                  message={"role": "user", "content": "go"})])
        self.assertFalse(ji.is_subagent_transcript(main))
        self.assertTrue(ji.is_subagent_transcript(sub))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

# The v7 CREATE TABLE text, captured verbatim so the migration is exercised
# against what a v7 database really looks like rather than against whatever
# db.SCHEMA says today.
V7_SCHEMA = """
CREATE TABLE prompts (
    prompt_id TEXT PRIMARY KEY, session_id TEXT, project TEXT, ts TEXT,
    text TEXT DEFAULT '', source TEXT, injected INTEGER DEFAULT 0,
    canonical_id TEXT);
CREATE TABLE api_requests (
    request_id TEXT PRIMARY KEY, prompt_id TEXT, session_id TEXT, ts TEXT,
    model TEXT, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0, cache_create_tokens INTEGER DEFAULT 0,
    cache_5m_tokens INTEGER DEFAULT 0, cache_1h_tokens INTEGER DEFAULT 0,
    cost_usd REAL, duration_ms INTEGER, query_source TEXT, agent_name TEXT,
    source TEXT, model_raw TEXT, provider TEXT);
CREATE TABLE tool_calls (
    tool_use_id TEXT PRIMARY KEY, prompt_id TEXT, session_id TEXT, ts TEXT,
    tool_name TEXT, agent_name TEXT, source TEXT, detail TEXT);
CREATE TABLE edits (
    tool_use_id TEXT PRIMARY KEY, prompt_id TEXT, session_id TEXT, ts TEXT,
    file_path TEXT, kind TEXT, lines_added INTEGER DEFAULT 0,
    lines_removed INTEGER DEFAULT 0, chars_added INTEGER DEFAULT 0,
    agent_name TEXT, source TEXT);
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY, project TEXT, cwd TEXT,
    source_label TEXT DEFAULT '', title TEXT);
CREATE TABLE run_cost (
    session_id TEXT PRIMARY KEY, cost_usd REAL, runs INTEGER, source TEXT);
CREATE TABLE remote_state (
    host TEXT PRIMARY KEY, last_fetch REAL, last_error TEXT,
    fail_count INTEGER DEFAULT 0, next_attempt REAL DEFAULT 0);
CREATE TABLE ingest_state (path TEXT PRIMARY KEY, size INTEGER, mtime REAL);
"""


class MigrationToV8(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-migrate-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "v7.db")
        raw = sqlite3.connect(self.path)
        raw.executescript(V7_SCHEMA)
        raw.execute(
            """INSERT INTO api_requests
               (request_id, session_id, model, input_tokens, output_tokens,
                cache_read_tokens, cache_create_tokens, agent_name, source)
               VALUES ('req_old','s1','claude-opus-5',10,20,300,40,
                       'agent-abc123','jsonl')""")
        raw.execute("INSERT INTO tool_calls (tool_use_id, agent_name, source) "
                    "VALUES ('toolu_old','agent-abc123','jsonl')")
        raw.execute("INSERT INTO edits (tool_use_id, agent_name, source) "
                    "VALUES ('toolu_e','agent-abc123','jsonl')")
        raw.execute("INSERT INTO ingest_state VALUES ('/some/file.jsonl', 1, 2.0)")
        raw.execute("INSERT INTO prompts (prompt_id, text) VALUES ('p1','hi')")
        raw.execute("PRAGMA user_version = 7")
        raw.commit()
        raw.close()

    def migrate(self):
        con = db.connect(self.path)
        self.addCleanup(con.close)
        return con

    def test_version_is_stamped(self):
        self.assertEqual(self.migrate().execute(
            "PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)

    def test_new_columns_exist(self):
        con = self.migrate()
        for table, columns in db._V8_COLUMNS.items():
            have = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
            for name, _ in columns:
                self.assertIn(name, have, "%s.%s" % (table, name))

    def test_new_tables_and_indexes_exist(self):
        con = self.migrate()
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
        for name in ("agents", "session_events", "idx_events_session",
                     "idx_events_uniq", "idx_req_ts"):
            self.assertIn(name, names)

    def test_existing_history_gets_context_tokens(self):
        self.assertEqual(self.migrate().execute(
            "SELECT context_tokens FROM api_requests").fetchone()[0],
            10 + 300 + 40)

    def test_agent_name_prefix_is_stripped(self):
        con = self.migrate()
        for table in ("api_requests", "tool_calls", "edits"):
            self.assertEqual(
                con.execute("SELECT agent_name FROM %s" % table).fetchone()[0],
                "abc123")

    def test_ingest_state_is_cleared_to_force_a_reparse(self):
        self.assertEqual(self.migrate().execute(
            "SELECT COUNT(*) FROM ingest_state").fetchone()[0], 0)

    def test_existing_rows_survive(self):
        con = self.migrate()
        self.assertEqual(con.execute(
            "SELECT output_tokens FROM api_requests").fetchone()[0], 20)
        self.assertEqual(con.execute(
            "SELECT text FROM prompts").fetchone()[0], "hi")

    def test_a_second_open_is_a_no_op(self):
        self.migrate()
        con = db.connect(self.path)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0],
                         db.SCHEMA_VERSION)

    def test_a_newer_database_refuses_to_open(self):
        con = sqlite3.connect(self.path)
        con.execute("PRAGMA user_version = 99")
        con.commit()
        con.close()
        with self.assertRaises(RuntimeError):
            db.connect(self.path)


# The v1-era CREATE TABLE text: no user_version stamp at all (0, which
# connect() treats as version 1), no tool_calls.detail, no
# sessions.source_label/title, no remote_state (added whole in
# _migrate_to_3), no run_cost (added whole in _migrate_to_6), no
# api_requests.model_raw/provider, and none of the v8 columns or tables.
# Every migration from _migrate_to_2 to the latest has to run against this,
# in order, for a real upgrade to work - the only thing test_ingest.py
# exercised before this was the single hop from v7 to v8.
V1_SCHEMA = """
CREATE TABLE prompts (
    prompt_id TEXT PRIMARY KEY, session_id TEXT, project TEXT, ts TEXT,
    text TEXT DEFAULT '', source TEXT, injected INTEGER DEFAULT 0,
    canonical_id TEXT);
CREATE TABLE api_requests (
    request_id TEXT PRIMARY KEY, prompt_id TEXT, session_id TEXT, ts TEXT,
    model TEXT, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0, cache_create_tokens INTEGER DEFAULT 0,
    cache_5m_tokens INTEGER DEFAULT 0, cache_1h_tokens INTEGER DEFAULT 0,
    cost_usd REAL, duration_ms INTEGER, query_source TEXT, agent_name TEXT,
    source TEXT);
CREATE TABLE tool_calls (
    tool_use_id TEXT PRIMARY KEY, prompt_id TEXT, session_id TEXT, ts TEXT,
    tool_name TEXT, agent_name TEXT, source TEXT);
CREATE TABLE edits (
    tool_use_id TEXT PRIMARY KEY, prompt_id TEXT, session_id TEXT, ts TEXT,
    file_path TEXT, kind TEXT, lines_added INTEGER DEFAULT 0,
    lines_removed INTEGER DEFAULT 0, chars_added INTEGER DEFAULT 0,
    agent_name TEXT, source TEXT);
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY, project TEXT, cwd TEXT);
CREATE TABLE ingest_state (path TEXT PRIMARY KEY, size INTEGER, mtime REAL);
"""

BEDROCK_RAW_MODEL = "anthropic.claude-sonnet-4-5-20250929-v1:0"


class MigrationToV12(unittest.TestCase):
    """Gateway requests stored before the route was worked out."""

    def test_route_is_corrected_in_place_and_cost_is_kept(self):
        tmp = tempfile.mkdtemp(prefix="lens-migrate-v12-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "v11.db")
        con = db.connect(path)
        for rid, model, cost in (
                ("gen-1", "openai/gpt-x", 1.0),
                ("gen-2", "anthropic/claude-sonnet-5.5", 2.0),
                ("req_3", "acme/model-1", 3.0),
                ("req_4", "claude-opus-5", 4.0),
                ("req_5", "arn:aws:bedrock:us-east-1:1:application-"
                          "inference-profile/abc", 5.0)):
            db.upsert_request(con, {"request_id": rid, "model": model,
                                    "model_raw": model, "cost_usd": cost},
                              "otel")
        # Priced through an alias this machine no longer has.
        con.execute("UPDATE api_requests SET model = 'claude-sonnet-5', "
                    "provider = 'bedrock' WHERE request_id = 'req_5'")
        con.execute("DROP VIEW billed_requests")
        con.execute("ALTER TABLE api_requests DROP COLUMN upstream"
                    if sqlite3.sqlite_version_info >= (3, 35) else "SELECT 1")
        con.execute("DROP TABLE request_charges")
        con.execute("INSERT INTO ingest_state VALUES ('x', 1, 2.0)")
        con.execute("PRAGMA user_version = 11")
        con.commit()
        con.close()
        con = db.connect(path)
        self.addCleanup(con.close)
        self.assertEqual(con.execute(
            "SELECT request_id, model, provider, cost_usd, upstream "
            "FROM api_requests ORDER BY request_id").fetchall(), [
                ("gen-1", "openai/gpt-x", "openrouter", 1.0, None),
                ("gen-2", "claude-sonnet-5-5", "openrouter", 2.0, None),
                ("req_3", "acme/model-1", "gateway", 3.0, None),
                ("req_4", "claude-opus-5", None, 4.0, None),
                ("req_5", "claude-sonnet-5", "bedrock", 5.0, None)])
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM ingest_state").fetchone()[0], 0)


class MigrationFromV1(unittest.TestCase):
    """The full chain, v1 -> db.SCHEMA_VERSION, against a genuinely old
    database rather than the v7 fixture the other migration test starts from.

    _migrate_to_2 .. _migrate_to_7 have no coverage anywhere else: the v7
    fixture used for MigrationToV8 already carries every column those add, so
    only _migrate_to_8 and _migrate_to_9 were ever actually exercised. A real
    user upgrading a years-old metrics.db runs the whole chain in order, which
    is what this pins - deliberately never against db.SCHEMA_VERSION-hardcoded
    expectations, so it keeps testing the right thing as the schema grows.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-migrate-v1-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "v1.db")
        raw = sqlite3.connect(self.path)
        raw.executescript(V1_SCHEMA)
        # A raw Bedrock-style id, to exercise _migrate_to_7's in-place model
        # normalisation (the only migration that rewrites existing rows
        # rather than just adding a column - api_requests inserts are
        # insert-or-ignore, so a re-parse would never touch this row).
        raw.execute(
            """INSERT INTO api_requests
               (request_id, session_id, model, input_tokens, output_tokens,
                cache_read_tokens, cache_create_tokens, agent_name, source)
               VALUES ('req_old','s1',?,10,20,300,40,'agent-abc123','jsonl')""",
            (BEDROCK_RAW_MODEL,))
        raw.execute("INSERT INTO tool_calls (tool_use_id, agent_name, source) "
                    "VALUES ('toolu_old','agent-abc123','jsonl')")
        raw.execute("INSERT INTO edits (tool_use_id, agent_name, source) "
                    "VALUES ('toolu_e','agent-abc123','jsonl')")
        raw.execute("INSERT INTO sessions (session_id, project, cwd) "
                    "VALUES ('s1','proj','/work/proj')")
        raw.execute("INSERT INTO prompts (prompt_id, text) VALUES ('p1','hi')")
        raw.execute("INSERT INTO ingest_state VALUES ('/some/file.jsonl', 1, 2.0)")
        # No PRAGMA user_version at all: it defaults to 0, which is exactly
        # what a database written before version tracking existed looks like.
        raw.commit()
        raw.close()

    def migrate(self):
        con = db.connect(self.path)
        self.addCleanup(con.close)
        return con

    def test_arrives_at_the_current_schema_version(self):
        self.assertEqual(self.migrate().execute(
            "PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)

    def test_every_version_table_and_column_exists(self):
        con = self.migrate()
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
        # remote_state and run_cost are created whole partway through the
        # chain (_migrate_to_3 and _migrate_to_6); a v1 database has neither.
        for name in ("remote_state", "run_cost", "agents", "session_events",
                    "idx_events_uniq", "idx_req_session", "idx_tool_session"):
            self.assertIn(name, names, name)
        have_remote = {r[1] for r in con.execute(
            "PRAGMA table_info(remote_state)")}
        self.assertIn("fail_count", have_remote)
        self.assertIn("next_attempt", have_remote)
        have_sessions = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
        for name in ("source_label", "title", "git_branch", "cli_version",
                    "entrypoint", "permission_mode", "transcript_path",
                    "first_ts", "last_ts"):
            self.assertIn(name, have_sessions, name)
        have_tools = {r[1] for r in con.execute("PRAGMA table_info(tool_calls)")}
        self.assertIn("detail", have_tools)
        for table, columns in db._V8_COLUMNS.items():
            have = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
            for name, _ in columns:
                self.assertIn(name, have, "%s.%s" % (table, name))
        have_requests = {r[1] for r in con.execute(
            "PRAGMA table_info(api_requests)")}
        self.assertIn("model_raw", have_requests)
        self.assertIn("provider", have_requests)

    def test_the_bedrock_model_is_normalised_in_place(self):
        """_migrate_to_7's rewrite: canonical model, original kept alongside."""
        con = self.migrate()
        model, model_raw, provider = con.execute(
            "SELECT model, model_raw, provider FROM api_requests "
            "WHERE request_id='req_old'").fetchone()
        self.assertEqual(model, "claude-sonnet-4-5-20250929")
        self.assertEqual(model_raw, BEDROCK_RAW_MODEL)
        self.assertEqual(provider, "bedrock")

    def test_context_tokens_backfilled_for_old_history(self):
        self.assertEqual(self.migrate().execute(
            "SELECT context_tokens FROM api_requests WHERE request_id='req_old'"
        ).fetchone()[0], 10 + 300 + 40)

    def test_agent_name_prefix_is_stripped_on_the_way_through(self):
        con = self.migrate()
        for table in ("api_requests", "tool_calls", "edits"):
            self.assertEqual(
                con.execute("SELECT agent_name FROM %s" % table).fetchone()[0],
                "abc123")

    def test_existing_rows_survive_the_whole_chain(self):
        con = self.migrate()
        self.assertEqual(con.execute(
            "SELECT output_tokens FROM api_requests WHERE request_id='req_old'"
        ).fetchone()[0], 20)
        self.assertEqual(con.execute(
            "SELECT text FROM prompts WHERE prompt_id='p1'").fetchone()[0],
            "hi")
        self.assertEqual(con.execute(
            "SELECT project, cwd FROM sessions WHERE session_id='s1'"
        ).fetchone(), ("proj", "/work/proj"))


class BackwardCompatibleWrites(unittest.TestCase):
    """A caller built against the v7 column list must keep working."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-compat-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.con = db.connect(os.path.join(self.tmp, "m.db"))
        self.addCleanup(self.con.close)

    def test_new_columns_are_appended_to_request_cols(self):
        self.assertEqual(
            db.REQUEST_COLS[:17],
            ("request_id", "prompt_id", "session_id", "ts", "model",
             "input_tokens", "output_tokens", "cache_read_tokens",
             "cache_create_tokens", "cache_5m_tokens", "cache_1h_tokens",
             "cost_usd", "duration_ms", "query_source", "agent_name",
             "model_raw", "provider"))

    def test_a_short_request_tuple_is_padded(self):
        db.insert_requests_jsonl(self.con, [
            ("req_1", "p1", "s1", "2026-09-01T00:00:00Z", "claude-opus-5",
             1, 2, 3, 4, 0, 0, None, None, "main", None, None, None)])
        self.assertEqual(self.con.execute(
            "SELECT output_tokens, context_tokens, effort FROM api_requests"
        ).fetchone(), (2, 8, None))

    def test_a_dict_row_fills_missing_keys_with_null(self):
        db.upsert_request(self.con, {"request_id": "req_2", "output_tokens": 5},
                          "jsonl")
        self.assertEqual(self.con.execute(
            "SELECT stop_reason, cost_basis FROM api_requests "
            "WHERE request_id='req_2'").fetchone(), (None, None))

    def test_short_prompt_and_tool_tuples_are_padded(self):
        db.upsert_prompts(self.con, [("p1", "s1", "proj", None, "hi", "jsonl",
                                      0, None)])
        db.insert_tool_calls(self.con, [("toolu_1", "p1", "s1", None, "Read",
                                         None, "jsonl", None)])
        self.assertIsNone(self.con.execute(
            "SELECT kind FROM prompts").fetchone()[0])
        self.assertIsNone(self.con.execute(
            "SELECT result_bytes FROM tool_calls").fetchone()[0])

    def test_an_over_long_tuple_is_rejected(self):
        with self.assertRaises(ValueError):
            db.upsert_prompts(self.con, [tuple(range(20))])


class ResolvePath(unittest.TestCase):
    """--db, then $CLAUDE_LENS_DB, then sources.json, then the default."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-path-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.old_env = os.environ.pop(db.DB_ENV_VAR, None)
        self.addCleanup(self._restore_env)
        self.old_cfg = sources.config_db_path
        self.addCleanup(setattr, sources, "config_db_path", self.old_cfg)
        sources.config_db_path = lambda *a, **k: None

    def _restore_env(self):
        os.environ.pop(db.DB_ENV_VAR, None)
        if self.old_env is not None:
            os.environ[db.DB_ENV_VAR] = self.old_env

    def test_default(self):
        self.assertEqual(db.resolve_path(), db.DB_PATH)

    def test_config_beats_default(self):
        wanted = os.path.join(self.tmp, "from-config.db")
        sources.config_db_path = lambda *a, **k: wanted
        self.assertEqual(db.resolve_path(), wanted)

    def test_env_beats_config(self):
        sources.config_db_path = lambda *a, **k: os.path.join(self.tmp, "cfg.db")
        wanted = os.path.join(self.tmp, "from-env.db")
        os.environ[db.DB_ENV_VAR] = wanted
        self.assertEqual(db.resolve_path(), wanted)

    def test_explicit_beats_everything(self):
        sources.config_db_path = lambda *a, **k: os.path.join(self.tmp, "cfg.db")
        os.environ[db.DB_ENV_VAR] = os.path.join(self.tmp, "env.db")
        wanted = os.path.join(self.tmp, "explicit.db")
        self.assertEqual(db.resolve_path(wanted), wanted)

    def test_user_home_is_expanded(self):
        os.environ[db.DB_ENV_VAR] = os.path.join("~", "lens.db")
        self.assertEqual(db.resolve_path(),
                         os.path.join(os.path.expanduser("~"), "lens.db"))

    def test_a_broken_sources_file_is_not_fatal(self):
        path = os.path.join(self.tmp, "sources.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        sources.config_db_path = self.old_cfg
        self.assertIsNone(sources.config_db_path(path))

    def test_the_db_key_is_read_from_sources_json(self):
        path = os.path.join(self.tmp, "sources.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"db": "D:/lens/metrics.db", "remotes": []}, f)
        sources.config_db_path = self.old_cfg
        self.assertEqual(sources.config_db_path(path), "D:/lens/metrics.db")

    def test_ingest_accepts_the_db_flag(self):
        self.assertEqual(ji.parse_args(["--db", "x.db"]).db, "x.db")
        self.assertIsNone(ji.parse_args([]).db)


class OtelUpsertFillsOnly(unittest.TestCase):
    """A live row landing on a transcript row must not erase what only the
    transcript knows: the cache TTL split, thinking tokens, stop reason."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.con = db.connect(os.path.join(self.dir, "t.db"))
        self.addCleanup(self.con.close)

    def row(self, **over):
        base = {"request_id": "req_1", "prompt_id": "p1", "session_id": "s1",
                "ts": "2026-09-01T10:00:00Z", "model": "claude-opus-5",
                "input_tokens": 10, "output_tokens": 100,
                "cache_read_tokens": 1000, "cache_create_tokens": 300,
                "cache_5m_tokens": 200, "cache_1h_tokens": 100,
                "cost_usd": None, "duration_ms": None,
                "query_source": "main", "agent_name": None,
                "thinking_tokens": 40, "stop_reason": "end_turn"}
        base.update(over)
        return base

    def test_split_and_transcript_only_fields_survive_an_otel_row(self):
        db.upsert_request(self.con, self.row(), "jsonl")
        db.upsert_request(self.con, self.row(
            cache_5m_tokens=None, cache_1h_tokens=None, thinking_tokens=None,
            stop_reason=None, cost_usd=0.5, duration_ms=1234,
            effort="high", speed="standard"), "otel")
        got = self.con.execute(
            "SELECT source, cost_usd, duration_ms, cache_5m_tokens, "
            "cache_1h_tokens, thinking_tokens, stop_reason, effort "
            "FROM api_requests WHERE request_id='req_1'").fetchone()
        self.assertEqual(tuple(got),
                         ("otel", 0.5, 1234, 200, 100, 40, "end_turn", "high"))

    def test_transcript_row_never_overwrites_an_otel_row(self):
        db.upsert_request(self.con, self.row(cost_usd=0.5), "otel")
        db.upsert_request(self.con, self.row(output_tokens=999), "jsonl")
        got = self.con.execute(
            "SELECT source, output_tokens FROM api_requests").fetchone()
        self.assertEqual(tuple(got), ("otel", 100))

    def test_effort_and_speed_survive_an_otel_row_that_lacks_them(self):
        """The receiver reads both from attributes some events simply omit.

        A transcript records them per request, so replacing rather than
        filling turned a measured "high"/"fast" into NULL the moment live
        telemetry caught up - the same trap as the cache TTL split.
        """
        db.upsert_request(self.con, self.row(effort="high", speed="fast"),
                          "jsonl")
        db.upsert_request(self.con, self.row(cost_usd=0.5), "otel")
        self.assertEqual(
            tuple(self.con.execute("SELECT source, effort, speed FROM "
                                   "api_requests").fetchone()),
            ("otel", "high", "fast"))

    def test_an_otel_row_that_carries_them_still_wins(self):
        db.upsert_request(self.con, self.row(effort="high", speed="fast"),
                          "jsonl")
        db.upsert_request(self.con, self.row(effort="low", speed="slow"),
                          "otel")
        self.assertEqual(
            tuple(self.con.execute("SELECT effort, speed FROM "
                                   "api_requests").fetchone()),
            ("low", "slow"))

    def test_a_transcript_fills_a_hole_an_otel_row_left(self):
        """Live mode writes the OTel row first, so this is the usual order.

        Making OTel fill rather than replace only helps when the transcript
        was read first; a request the receiver claimed before the transcript
        was parsed had a hole nothing could ever fill.
        """
        db.upsert_request(self.con, self.row(effort=None, speed=None,
                                             thinking_tokens=None,
                                             cost_usd=0.5), "otel")
        db.upsert_request(self.con, self.row(effort="high", speed="fast",
                                             thinking_tokens=40), "jsonl")
        self.assertEqual(
            tuple(self.con.execute(
                "SELECT source, effort, speed, thinking_tokens, cost_usd "
                "FROM api_requests").fetchone()),
            ("otel", "high", "fast", 40, 0.5))

    def test_filling_a_hole_moves_no_measurement(self):
        """Only the transcript-only columns, and only where they are NULL."""
        db.upsert_request(self.con, self.row(cost_usd=0.5, duration_ms=99),
                          "otel")
        db.upsert_request(self.con, self.row(output_tokens=999, cost_usd=9.9,
                                             duration_ms=1), "jsonl")
        self.assertEqual(
            tuple(self.con.execute("SELECT source, output_tokens, cost_usd, "
                                   "duration_ms FROM api_requests").fetchone()),
            ("otel", 100, 0.5, 99))

    def test_a_transcript_cannot_overwrite_a_value_it_filled(self):
        db.upsert_request(self.con, self.row(effort=None), "otel")
        db.upsert_request(self.con, self.row(effort="high"), "jsonl")
        db.upsert_request(self.con, self.row(effort="low"), "jsonl")
        self.assertEqual(
            self.con.execute("SELECT effort FROM api_requests").fetchone()[0],
            "high")

    def test_the_batch_path_fills_holes_too(self):
        """insert_requests_jsonl is what the ingester actually calls."""
        db.upsert_request(self.con, self.row(effort=None), "otel")
        db.insert_requests_jsonl(self.con, [self.row(effort="high")])
        self.assertEqual(
            tuple(self.con.execute("SELECT source, effort FROM "
                                   "api_requests").fetchone()),
            ("otel", "high"))

    def test_transcript_reparse_corrects_a_partial_first_chunk(self):
        db.upsert_request(self.con, self.row(output_tokens=1), "jsonl")
        db.upsert_request(self.con, self.row(output_tokens=787), "jsonl")
        db.upsert_request(self.con, self.row(output_tokens=5), "jsonl")
        self.assertEqual(self.con.execute(
            "SELECT output_tokens FROM api_requests").fetchone()[0], 787)


class EventsWithoutTimestampsDedupe(unittest.TestCase):
    def test_null_ts_event_is_inserted_once(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        con = db.connect(os.path.join(d, "t.db"))
        self.addCleanup(con.close)
        for _ in range(3):
            db.insert_event(con, "s1", None, "compact", detail=None, value=None)
        con.commit()
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM session_events").fetchone()[0], 1)


# ---------------------------------------------------------------------------
# Sessions another agent started
# ---------------------------------------------------------------------------

def peer(prompt_id, text, ts):
    """A message from another Claude session, shaped like the real ones:
    isMeta, origin.kind "peer", and the harness's own opener on the text."""
    return entry(type="user", promptId=prompt_id, uuid=prompt_id, isMeta=True,
                 timestamp=ts, origin={"kind": "peer", "from": "unknown"},
                 message={"role": "user", "content": [
                     {"type": "text", "text":
                      "Another Claude session sent a message:\n" + text}]})


def notification(prompt_id, ts):
    return entry(type="user", promptId=prompt_id, timestamp=ts,
                 origin={"kind": "task-notification"},
                 message={"role": "user", "content":
                          "<task-notification>done</task-notification>"})


class PeerStartedSessions(TranscriptCase):
    """A session started by another agent has no human prompt at all.

    Real transcripts: 19 of 32 sessions holding "peer" turns opened with one,
    and requiring a human prompt before attributing anything dropped every
    request in them.
    """

    def test_usage_hangs_off_the_latest_peer_prompt(self):
        self.write([
            peer("pp1", "build the parser", "2026-09-01T10:00:00.000Z"),
            assistant("req_1", "2026-09-01T10:00:01.000Z",
                      blocks=[tool_use("toolu_1", "Read", {"file": "a"})]),
            tool_result("toolu_1", "2026-09-01T10:00:02.000Z", "abc"),
            peer("pp2", "now test it", "2026-09-01T10:05:00.000Z"),
            assistant("req_2", "2026-09-01T10:05:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT request_id, prompt_id FROM api_requests "
                      "ORDER BY request_id"),
            [("req_1", "pp1"), ("req_2", "pp2")])
        self.assertEqual(self.rows("SELECT prompt_id, result_bytes "
                                   "FROM tool_calls"), [("pp1", 3)])

    def test_peer_prompts_are_team_turns_that_stand_alone(self):
        self.write([
            peer("pp1", "go", "2026-09-01T10:00:00.000Z"),
            assistant("req_1", "2026-09-01T10:00:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT kind, injected, canonical_id FROM prompts"),
            [("team", 1, "pp1")])

    def test_a_notification_before_any_human_prompt_takes_the_usage(self):
        self.write([
            peer("pp1", "go", "2026-09-01T10:00:00.000Z"),
            notification("tn1", "2026-09-01T10:01:00.000Z"),
            assistant("req_1", "2026-09-01T10:01:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(self.one("SELECT prompt_id FROM api_requests"), "tn1")

    def test_a_peer_only_file_is_not_read_as_legacy(self):
        """Read as legacy, an origin-less plain-text user turn is a "human"
        prompt by shape - a compaction summary would have become one."""
        path = self.write([
            peer("pp1", "go", "2026-09-01T10:00:00.000Z"),
            entry(type="user", promptId="pp1", timestamp="2026-09-01T10:00:05Z",
                  message={"role": "user", "content": "Summary of earlier work"}),
            assistant("req_1", "2026-09-01T10:00:06.000Z"),
        ])
        self.assertFalse(ji.scan_header(path, SESSION)[1])
        self.ingest()
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM prompts WHERE kind='human'"), 0)
        self.assertEqual(self.one("SELECT prompt_id FROM api_requests"), "pp1")

    def test_a_human_started_session_is_unchanged(self):
        """Once a person has typed, a peer turn folds into their prompt and
        the usage after it stays theirs - exactly as before."""
        self.write([
            human("p1", "start", "2026-09-01T10:00:00.000Z"),
            assistant("req_1", "2026-09-01T10:00:01.000Z"),
            peer("pp1", "more", "2026-09-01T10:02:00.000Z"),
            assistant("req_2", "2026-09-01T10:02:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT request_id, prompt_id FROM api_requests "
                      "ORDER BY request_id"),
            [("req_1", "p1"), ("req_2", "p1")])
        self.assertEqual(
            self.rows("SELECT prompt_id, injected, canonical_id FROM prompts "
                      "ORDER BY prompt_id"),
            [("p1", 0, None), ("pp1", 1, "p1")])


class PromptsFollowTheirSession(TranscriptCase):
    """One session resumed through a mapped drive and through its UNC path
    lands in two project folders; its prompts must not split between them."""

    def test_the_second_folder_adopts_the_sessions_project(self):
        self.write([human("p1", "a", "2026-09-01T10:00:00.000Z")])
        other = os.path.join(self.projects, "--host-share-repo")
        os.makedirs(other)
        with open(os.path.join(other, SESSION + ".jsonl"), "w") as f:
            f.write(json.dumps(human("p2", "b", "2026-09-01T11:00:00Z")) + "\n")
        self.ingest()
        projects = {r[0] for r in self.rows("SELECT project FROM prompts")}
        self.assertEqual(projects, {self.one("SELECT project FROM sessions")})


# ---------------------------------------------------------------------------
# Tool calls: the transcript fills what OTel did not know
# ---------------------------------------------------------------------------

class ToolCallFillsOnConflict(unittest.TestCase):

    def setUp(self):
        d = tempfile.mkdtemp(prefix="lens-toolfill-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.con = db.connect(os.path.join(d, "t.db"))
        self.addCleanup(self.con.close)

    def transcript(self):
        db.insert_tool_calls(self.con, [(
            "toolu_1", "p_tx", "s_tx", "2026-09-01T10:00:00Z", "Read",
            "a1b2c3", "jsonl", None, 10, 200, 0, None, None)])

    def test_the_transcript_fills_identity_columns_otel_left_null(self):
        # What the receiver writes for a subagent's call: no agent name.
        db.insert_tool_call(self.con, "toolu_1", None, None, None, "Read",
                            None, "otel", duration_ms=55)
        self.transcript()
        self.assertEqual(self.con.execute(
            "SELECT prompt_id, session_id, ts, agent_name, duration_ms, "
            "input_bytes, source FROM tool_calls").fetchone(),
            ("p_tx", "s_tx", "2026-09-01T10:00:00Z", "a1b2c3", 55, 10, "otel"))

    def test_what_otel_knew_is_kept(self):
        db.insert_tool_call(self.con, "toolu_1", "p_otel", "s_otel",
                            "2026-09-01T10:00:00.5Z", "Read", None, "otel")
        self.transcript()
        self.assertEqual(self.con.execute(
            "SELECT prompt_id, session_id, ts, agent_name FROM tool_calls"
        ).fetchone(),
            ("p_otel", "s_otel", "2026-09-01T10:00:00.5Z", "a1b2c3"))


class RedactedPromptText(unittest.TestCase):
    """OTel sends the literal "<REDACTED>" when prompt logging is off."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="lens-redacted-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.con = db.connect(os.path.join(d, "t.db"))
        self.addCleanup(self.con.close)

    def text(self):
        return self.con.execute("SELECT text FROM prompts").fetchone()[0]

    def test_the_transcript_replaces_the_placeholder(self):
        db.upsert_prompt(self.con, "p1", "s1", text=db.REDACTED_PROMPT,
                         source="otel")
        db.upsert_prompts(self.con, [("p1", "s1", "proj", "t", "fix the parser",
                                      "jsonl", 0, None, "human")])
        self.assertEqual(self.text(), "fix the parser")

    def test_real_text_is_never_replaced_by_the_placeholder(self):
        db.upsert_prompt(self.con, "p1", "s1", text="fix it", source="jsonl")
        db.upsert_prompt(self.con, "p1", "s1", text=db.REDACTED_PROMPT,
                         source="otel")
        self.assertEqual(self.text(), "fix it")

    def test_an_empty_text_does_not_blank_the_placeholder(self):
        db.upsert_prompt(self.con, "p1", "s1", text=db.REDACTED_PROMPT,
                         source="otel")
        db.upsert_prompt(self.con, "p1", "s1", text="", source="jsonl")
        self.assertEqual(self.text(), db.REDACTED_PROMPT)


# ---------------------------------------------------------------------------
# The older flat subagent layout
# ---------------------------------------------------------------------------

class FlatSubagentLayout(TranscriptCase):
    """agent-<id>.jsonl straight in the project folder, beside the main
    transcripts, as an older CLI wrote it."""

    def build(self):
        main = self.write([
            human("p1", "hello", "2026-09-01T10:00:00.000Z"),
            assistant("req_M", "2026-09-01T10:00:01.000Z"),
        ])
        flat = os.path.join(self.projects, PROJECT, "agent-ab12.jsonl")
        with open(flat, "w", encoding="utf-8") as f:
            for e in (entry(type="user", promptId="p1", agentId="ab12",
                            isSidechain=True, gitBranch="side",
                            timestamp="2026-09-01T10:00:02.000Z",
                            message={"role": "user", "content": "go"}),
                      assistant("req_S", "2026-09-01T10:00:03.000Z",
                                agent="ab12", output=13)):
                f.write(json.dumps(e) + "\n")
        return main, flat

    def test_the_tree_ingests_it_as_a_subagent(self):
        main, _ = self.build()
        self.ingest()
        self.assertEqual(
            self.rows("SELECT session_id, agent_name, query_source "
                      "FROM api_requests WHERE request_id='req_S'"),
            [(SESSION, "ab12", "subagent")])
        # ...and it did not take over its parent session's descriptors.
        self.assertEqual(
            self.rows("SELECT session_id, transcript_path, git_branch "
                      "FROM sessions"), [(SESSION, main, "main")])

    def test_the_single_file_entry_point_takes_the_session_from_entries(self):
        _, flat = self.build()
        ji.ingest_file(self.con, flat)
        self.assertEqual(self.one("SELECT session_id FROM api_requests"),
                         SESSION)
        self.assertEqual(self.one("SELECT session_id FROM agents"), SESSION)

    def test_the_current_layout_still_falls_back_to_the_path(self):
        e = entry(type="user", promptId="p1", agentId="cd34", isSidechain=True,
                  timestamp="2026-09-01T10:00:00.000Z",
                  message={"role": "user", "content": "go"})
        a = assistant("req_S", "2026-09-01T10:00:01.000Z", agent="cd34")
        del e["sessionId"], a["sessionId"]
        ji.ingest_file(self.con, self.write_subagent("cd34", [e, a]))
        self.assertEqual(self.one("SELECT session_id FROM api_requests"),
                         SESSION)


class InlineAgentName(unittest.TestCase):

    def test_agent_id_beats_the_subagent_type(self):
        self.assertEqual(ji.inline_agent(
            {"isSidechain": True, "agentId": "a1b2",
             "attributionAgent": "general-purpose"}), "a1b2")

    def test_the_type_is_still_better_than_nothing(self):
        self.assertEqual(ji.inline_agent(
            {"isSidechain": True, "attributionAgent": "general-purpose"}),
            "general-purpose")


# ---------------------------------------------------------------------------
# Migrations: v7 conversion, atomic locked steps, v10
# ---------------------------------------------------------------------------

class MigrationSevenConvertsEachRowOnce(unittest.TestCase):
    """A Bedrock id and the plain id it canonicalises to, in one database:
    the plain id's UPDATE must not re-match the rows the Bedrock one just
    rewrote."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="lens-migrate-v7-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.path = os.path.join(tmp, "v1.db")
        raw = sqlite3.connect(self.path)
        raw.executescript(V1_SCHEMA)
        raw.execute("INSERT INTO api_requests (request_id, model, source) "
                    "VALUES ('r_bed', ?, 'jsonl')", (BEDROCK_RAW_MODEL,))
        raw.execute("INSERT INTO api_requests (request_id, model, source) "
                    "VALUES ('r_api', 'claude-sonnet-4-5-20250929', 'jsonl')")
        raw.commit()
        raw.close()
        self.con = db.connect(self.path)
        self.addCleanup(self.con.close)

    def models(self):
        return self.con.execute(
            "SELECT request_id, model, model_raw, provider FROM api_requests "
            "ORDER BY request_id").fetchall()

    def test_bedrock_provenance_survives(self):
        self.assertEqual(self.models(), [
            ("r_api", "claude-sonnet-4-5-20250929",
             "claude-sonnet-4-5-20250929", "anthropic"),
            ("r_bed", "claude-sonnet-4-5-20250929", BEDROCK_RAW_MODEL,
             "bedrock")])

    def test_running_it_again_changes_nothing(self):
        before = self.models()
        db._migrate_to_7(self.con)
        self.assertEqual(self.models(), before)


class MigrationSteps(unittest.TestCase):
    """Each step runs in its own write transaction and the connection never
    outlives a failure."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lens-migrate-steps-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "v9.db")
        con = db.connect(self.path)
        con.execute("INSERT INTO prompts (prompt_id, text) VALUES ('p1','hi')")
        con.execute("PRAGMA user_version = 9")
        con.commit()
        con.close()
        saved = dict(db.MIGRATIONS)
        self.addCleanup(lambda: (db.MIGRATIONS.clear(),
                                 db.MIGRATIONS.update(saved)))

    def version(self):
        raw = sqlite3.connect(self.path)
        try:
            return raw.execute("PRAGMA user_version").fetchone()[0]
        finally:
            raw.close()

    def test_a_failed_step_is_rolled_back_and_the_file_released(self):
        def broken(con):
            db._apply_schema(con)       # must not commit the step early
            con.execute("UPDATE prompts SET text='half migrated'")
            raise ValueError("boom")
        db.MIGRATIONS[10] = broken
        with self.assertRaises(ValueError):
            db.connect(self.path)
        self.assertEqual(self.version(), 9)
        raw = sqlite3.connect(self.path)
        self.assertEqual(raw.execute("SELECT text FROM prompts").fetchone()[0],
                         "hi")
        raw.close()
        # A connection left open would hold the file; on Windows this raises.
        os.rename(self.path, self.path + ".moved")

    def test_a_step_another_process_finished_is_not_run_twice(self):
        """The version is read again under the write lock: a process that saw
        v9 but waited for the lock behind one migrating to v10 must find v10
        and leave it alone."""
        raw = sqlite3.connect(self.path)
        raw.execute("PRAGMA user_version = %d" % db.SCHEMA_VERSION)
        raw.commit()
        raw.close()
        calls = []
        db.MIGRATIONS[db.SCHEMA_VERSION] = calls.append
        real = db._schema_version
        reads = []

        def stale_first_read(con):
            reads.append(1)
            return db.SCHEMA_VERSION - 1 if len(reads) == 1 else real(con)
        db._schema_version = stale_first_read
        self.addCleanup(setattr, db, "_schema_version", real)
        db.connect(self.path).close()
        self.assertEqual(calls, [])
        self.assertGreaterEqual(len(reads), 2)


class MigrationToV10(TranscriptCase):
    """From v9: the project split is repaired in place and every transcript
    is re-read, which is what completes the live rows."""

    def setUp(self):
        super().setUp()
        self.con.close()
        self.path = os.path.join(self.tmp, "metrics.db")
        raw = sqlite3.connect(self.path)
        raw.executescript("""
            INSERT INTO sessions (session_id, project) VALUES ('s1', 'unc-repo');
            INSERT INTO prompts (prompt_id, session_id, project, text)
                VALUES ('p1', 's1', 'unc-repo', 'a'),
                       ('p2', 's1', 'drive-repo', 'b'),
                       ('p3', 'orphan', 'elsewhere', 'c');
            INSERT INTO ingest_state VALUES ('/some/file.jsonl', 1, 2.0);
            PRAGMA user_version = 9;""")
        raw.commit()
        raw.close()

    def migrate(self):
        self.con = db.connect(self.path)
        self.addCleanup(self.con.close)

    def test_version_and_reparse(self):
        self.migrate()
        self.assertEqual(self.one("PRAGMA user_version"), db.SCHEMA_VERSION)
        self.assertEqual(self.one("SELECT COUNT(*) FROM ingest_state"), 0)

    def test_prompts_adopt_their_sessions_project(self):
        self.migrate()
        self.assertEqual(
            self.rows("SELECT prompt_id, project FROM prompts "
                      "ORDER BY prompt_id"),
            [("p1", "unc-repo"), ("p2", "unc-repo"), ("p3", "elsewhere")])

    def test_a_live_subagent_call_gets_its_agent_id_on_the_reparse(self):
        """The receiver wrote the call with no agent name; the transcript was
        already marked ingested under v9, so only the reset re-reads it."""
        sub = self.write_subagent("ab12", [
            entry(type="user", promptId="p1", agentId="ab12", isSidechain=True,
                  timestamp="2026-09-01T10:00:00.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_S", "2026-09-01T10:00:01.000Z", agent="ab12",
                      blocks=[tool_use("toolu_S", "Edit", {"file": "x"})]),
        ])
        raw = sqlite3.connect(self.path)
        raw.execute("INSERT INTO tool_calls (tool_use_id, session_id, "
                    "tool_name, source) VALUES ('toolu_S', ?, 'Edit', 'otel')",
                    (SESSION,))
        st = os.stat(sub)
        raw.execute("INSERT INTO ingest_state VALUES (?,?,?)",
                    (sub, st.st_size, st.st_mtime))
        raw.commit()
        raw.close()
        self.migrate()
        ji.ingest_tree(self.con, self.projects)
        self.assertEqual(self.one("SELECT agent_name FROM tool_calls"), "ab12")


# ---------------------------------------------------------------------------
# What CLIs up to 2.1.334 record (schema v11). Every record below is copied
# from the shape of a real one, with ids, names and text replaced.
# ---------------------------------------------------------------------------

def write_lines(path, entries):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")
    return path


def plugin_prompt(prompt_id, text, ts, as_user=True):
    """A turn typed into a plugin's own window. Real ones carry
    promptSource "system" and are not isMeta."""
    origin = {"kind": "plugin", "name": "acme-chat"}
    if as_user:
        origin["asUser"] = True
    return entry(type="user", promptId=prompt_id, uuid=prompt_id,
                 timestamp=ts, origin=origin, promptSource="system",
                 message={"role": "user", "content": text})


class PluginTypedPrompts(TranscriptCase):

    def test_as_user_is_a_human_prompt_and_takes_its_usage(self):
        self.write([
            human("p1", "first", "2026-09-01T10:00:00.000Z"),
            assistant("req_1", "2026-09-01T10:00:01.000Z"),
            plugin_prompt("pp1", "second, typed in the plugin",
                          "2026-09-01T10:01:00.000Z"),
            assistant("req_2", "2026-09-01T10:01:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT prompt_id, kind, injected, canonical_id "
                      "FROM prompts ORDER BY prompt_id"),
            [("p1", "human", 0, None), ("pp1", "human", 0, None)])
        self.assertEqual(self.one(
            "SELECT prompt_id FROM api_requests WHERE request_id='req_2'"),
            "pp1")

    def test_without_as_user_it_stays_injected(self):
        self.write([
            human("p1", "first", "2026-09-01T10:00:00.000Z"),
            plugin_prompt("pp1", "the plugin speaking for itself",
                          "2026-09-01T10:01:00.000Z", as_user=False),
            assistant("req_2", "2026-09-01T10:01:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(self.rows(
            "SELECT kind, injected, canonical_id FROM prompts "
            "WHERE prompt_id='pp1'"), [("other", 1, "p1")])
        self.assertEqual(self.one("SELECT prompt_id FROM api_requests"), "p1")

    def test_a_plugin_only_file_is_modern(self):
        """93 real files carry plugin markers and no human one. Read as
        legacy, an origin-less plain-text turn became a prompt by shape."""
        path = self.write([
            plugin_prompt("pp1", "go", "2026-09-01T10:00:00.000Z"),
            entry(type="user", promptId="pp1", timestamp="2026-09-01T10:00:05Z",
                  message={"role": "user", "content": "Summary of earlier"}),
            assistant("req_1", "2026-09-01T10:00:06.000Z"),
        ])
        self.assertFalse(ji.scan_header(path, SESSION)[1])
        self.ingest()
        self.assertEqual(self.rows("SELECT prompt_id FROM prompts"), [("pp1",)])

    def test_a_reparse_corrects_a_row_stored_as_injected(self):
        """What the previous ingester wrote for these turns. The prompts
        upsert never lowers `injected` and keeps the first canonical_id, so
        only the promotion undoes it - for the plugin prompt, and for the
        harness turn after it, which had been folded past it into p1."""
        for pid, kind in (("pp1", "other"), ("tn0", "task-notification"),
                          ("tn1", "task-notification")):
            db.upsert_prompt(self.con, pid, session_id=SESSION, text="x",
                             source="jsonl", injected=1, canonical_id="p1",
                             kind=kind)
        self.con.commit()
        self.write([
            human("p1", "first", "2026-09-01T10:00:00.000Z"),
            notification("tn0", "2026-09-01T10:00:30.000Z"),
            plugin_prompt("pp1", "x", "2026-09-01T10:01:00.000Z"),
            notification("tn1", "2026-09-01T10:02:00.000Z"),
            assistant("req_2", "2026-09-01T10:02:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT prompt_id, kind, injected, canonical_id "
                      "FROM prompts ORDER BY prompt_id"),
            [("p1", "human", 0, None), ("pp1", "human", 0, None),
             ("tn0", "task-notification", 1, "p1"),
             ("tn1", "task-notification", 1, "pp1")])


class ProjectNames(TranscriptCase):
    """Where a session is filed: the folder, unless only the cwd can say."""

    def write_in(self, folder, entries, session=SESSION):
        return write_lines(os.path.join(self.projects, folder,
                                        session + ".jsonl"), entries)

    def test_the_folder_rule_is_the_clis(self):
        self.assertEqual(ji.encode_cwd("C:\\Users\\me\\src\\my_app"),
                         "C--Users-me-src-my-app")
        self.assertEqual(ji.encode_cwd("/home/me/.config/app"),
                         "-home-me--config-app")
        self.assertEqual(ji.encode_cwd("\\\\NAS-1\\share\\src\\app"),
                         "--NAS-1-share-src-app")

    def test_a_folder_that_agrees_with_the_cwd_is_kept(self):
        cases = [
            # exact
            ("-home-me-src-app", "/home/me/src/app", "-home-me-src-app"),
            # the drive letter typed in lower case
            ("y--src-app", "Y:\\src\\app", "y--src-app"),
            # launched through the UNC path, cwd recorded on the mapped drive
            ("--NAS-1-share-src-app", "Y:\\src\\app", "--NAS-1-share-src-app"),
            # a cd into a subdirectory before the first entry
            ("C--src-app", "C:\\src\\app\\web", "C--src-app"),
            # no cwd at all
            ("C--src-app", None, "C--src-app"),
        ]
        for folder, cwd, want in cases:
            self.assertEqual(ji.project_for(folder, cwd), want, folder)

    def test_worktrees_fold_into_their_repository(self):
        repo = "C--src-app"
        self.assertEqual(ji.project_for(
            repo + "--claude-worktrees-fix-x",
            "C:\\src\\app\\.claude\\worktrees\\fix-x"), repo)
        # The real layout: the session started in the repo and moved into
        # the worktree, so the first cwd is the repo's.
        self.assertEqual(ji.project_for(
            repo + "--claude-worktrees-fix-x", "C:\\src\\app"), repo)

    def test_a_truncated_folder_takes_the_cwds_full_name(self):
        cwd = "/srv/" + "/".join(["deep-directory-name"] * 14)
        full = ji.encode_cwd(cwd)
        self.assertGreater(len(full), ji.FOLDER_NAME_MAX)
        folder = full[:ji.FOLDER_NAME_MAX] + "-1k3x9z"
        self.assertEqual(ji.project_for(folder, cwd), full)

    def test_a_pinned_folder_name_takes_the_cwd(self):
        """CLAUDE_CODE_PROJECT_DIR_NAME names the folder freely."""
        self.assertEqual(ji.project_for("my-pinned-name", "/work/src/app"),
                         "-work-src-app")

    def test_a_worktree_session_is_filed_under_the_repo(self):
        e = entry(cwd="/home/someone/repo/.claude/worktrees/fix-x")
        self.write_in(PROJECT + "--claude-worktrees-fix-x", [
            dict(human("p1", "go", "2026-09-01T10:00:00.000Z"),
                 cwd=e["cwd"]),
            dict(assistant("req_1", "2026-09-01T10:00:01.000Z"), cwd=e["cwd"]),
        ])
        self.ingest()
        self.assertEqual(self.one("SELECT project FROM sessions"), PROJECT)
        self.assertEqual(self.one("SELECT project FROM prompts"), PROJECT)


def cost_state(total, usage=None, unknown=False):
    """A `cost-state` record, as Claude Code writes it at process exit."""
    usage = usage or {"claude-opus-5": {
        "inputTokens": 106, "outputTokens": 3090, "thinkingTokens": 1101,
        "cacheReadInputTokens": 233517, "cacheCreationInputTokens": 18421,
        "cacheCreationEphemeral5mInputTokens": 0,
        "cacheCreationEphemeral1hInputTokens": 18421,
        "webSearchRequests": 0, "costUSD": total}}
    return {"type": "cost-state", "sessionId": SESSION, "totalCostUSD": total,
            "totalAPIDuration": 47189, "totalAPIDurationWithoutRetries": 47162,
            "totalToolDuration": 1126, "totalLinesAdded": 12,
            "totalLinesRemoved": 3, "totalDuration": 4149630,
            "startTime": 1790000000000, "modelUsage": usage,
            "hasUnknownModelCost": unknown}


class SessionRecords(TranscriptCase):
    """cost-state, titles, owner, PR links, lineage and session kind."""

    def base(self):
        return [human("p1", "go", "2026-09-01T10:00:00.000Z"),
                assistant("req_1", "2026-09-01T10:00:01.000Z")]

    def test_cost_state_is_stored_whole(self):
        gateway = {"vendor/model-x": {
            "inputTokens": 100, "outputTokens": 10, "thinkingTokens": 0,
            "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0,
            "webSearchRequests": 0, "costUSD": 0.25}}
        self.write(self.base() + [cost_state(1.5), cost_state(1.5),
                                  cost_state(2.25, gateway, unknown=True)])
        self.ingest()
        row = self.rows("SELECT session_id, cost_usd, api_ms, tool_ms, "
                        "wall_ms, lines_added, lines_removed, has_unknown, "
                        "start_ms, source, model_usage FROM cli_cost")
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0][:10], (SESSION, 2.25, 47189, 1126, 4149630,
                                       12, 3, 1, 1790000000000, "cost-state"))
        self.assertEqual(json.loads(row[0][10]), gateway)

    def test_cost_state_is_never_lowered(self):
        self.write(self.base() + [cost_state(5.0)])
        self.ingest()
        self.write(self.base() + [cost_state(4.0)])
        self.ingest()
        self.assertEqual(self.one("SELECT cost_usd FROM cli_cost"), 5.0)

    def test_titles_the_latest_of_each_wins(self):
        self.write([
            {"type": "ai-title", "aiTitle": "Draft title", "sessionId": SESSION},
            {"type": "custom-title", "customTitle": "first name",
             "sessionId": SESSION},
        ] + self.base() + [
            {"type": "custom-title", "customTitle": "renamed",
             "sessionId": SESSION},
            {"type": "ai-title", "aiTitle": "Better title",
             "sessionId": SESSION},
        ])
        self.ingest()
        self.assertEqual(self.rows("SELECT custom_title, ai_title "
                                   "FROM sessions"),
                         [("renamed", "Better title")])

    def test_owner_pr_links_and_session_kind(self):
        owner = {"type": "session-owner", "sessionId": SESSION,
                 "accountUuid": "acct-0001", "organizationUuid": "org-0001"}
        pr = {"type": "pr-link", "sessionId": SESSION, "prNumber": 42,
              "prUrl": "https://example.com/acme/app/pull/42",
              "prRepository": "acme/app",
              "timestamp": "2026-09-01T10:05:00.000Z"}
        first = dict(human("p1", "go", "2026-09-01T10:00:00.000Z"),
                     sessionKind="bg")
        self.write([owner, first,
                    dict(assistant("req_1", "2026-09-01T10:00:01.000Z"),
                         sessionKind="bg"),
                    pr, dict(pr, timestamp="2026-09-01T11:00:00.000Z"), owner])
        self.ingest()
        self.ingest()
        self.assertEqual(
            self.rows("SELECT account_uuid, org_uuid, session_kind "
                      "FROM sessions"), [("acct-0001", "org-0001", "bg")])
        self.assertEqual(
            self.rows("SELECT session_id, url, number, repo FROM pr_links"),
            [(SESSION, pr["prUrl"], 42, "acme/app")])

    def test_lineage_names_the_latest_other_session(self):
        parent = "99999999-0000-0000-0000-000000000001"
        older = "99999999-0000-0000-0000-000000000002"
        self.write([{"type": "derived-from", "v": 1, "sessionId": SESSION,
                     "sessions": [
                         {"type": "claude_code_session", "id": older,
                          "via": "clear"},
                         {"type": "claude_code_session", "id": parent,
                          "via": "fork"},
                         {"type": "claude_code_session", "id": SESSION,
                          "via": "compact"}]}] + self.base())
        self.ingest()
        self.assertEqual(self.rows("SELECT parent_session_id, derived_via "
                                   "FROM sessions"), [(parent, "fork")])

    def test_a_resume_of_itself_is_not_a_parent(self):
        self.write([{"type": "derived-from", "v": 1, "sessionId": SESSION,
                     "sessions": [{"type": "claude_code_session",
                                   "id": SESSION, "via": "resume"}]}]
                   + self.base())
        self.ingest()
        self.assertEqual(self.rows("SELECT parent_session_id, derived_via "
                                   "FROM sessions"), [(None, None)])

    def test_every_consumed_record_passes_the_prefilter(self):
        for line in (cost_state(1.0),
                     {"type": "custom-title", "customTitle": "t",
                      "sessionId": SESSION},
                     {"type": "ai-title", "aiTitle": "t", "sessionId": SESSION},
                     {"type": "session-owner", "accountUuid": "a",
                      "organizationUuid": "o", "sessionId": SESSION},
                     {"type": "pr-link", "prUrl": "u", "sessionId": SESSION},
                     {"type": "derived-from", "sessions": [],
                      "sessionId": SESSION},
                     api_request("r", "2026-09-01T10:00:00.000Z", "h"),
                     entry(type="system", subtype="turn_duration",
                           durationMs=5),
                     entry(type="system", subtype="stop_hook_summary",
                           hookCount=1),
                     entry(type="user", wakeupSource="schedule_wakeup",
                           promptId="x", isMeta=True)):
            self.assertTrue(ji.relevant(json.dumps(line, separators=(",", ":"))),
                            line["type"])

    def test_request_content_records_are_never_decoded(self):
        blob = json.dumps({"type": "api-request-blob", "sessionId": SESSION,
                           "hash": "h", "message": {"content": [
                               {"type": "tool_use", "id": "t", "name": "x"}]}},
                          separators=(",", ":"))
        self.assertFalse(ji.relevant(blob))
        shape = json.dumps({"type": "api-request-shape", "shapeHash": "h",
                            "shape": {"origin": 1, "requestId": 2}},
                           separators=(",", ":"))
        self.assertFalse(ji.relevant(shape))


class RequestDetail(TranscriptCase):
    """The v11 per-request columns, as one transcript writes them."""

    def ingest_one(self, *entries):
        self.write([human("p1", "go", "2026-09-01T10:00:00.000Z")]
                   + list(entries))
        self.ingest()

    def col(self, name, request_id="req_1"):
        return self.one("SELECT %s FROM api_requests WHERE request_id=?"
                        % name, request_id)

    def test_detail_columns(self):
        self.ingest_one(assistant("req_1", "2026-09-01T10:00:01.000Z",
                                  extra=ATTRIBUTION))
        got = self.rows(
            "SELECT web_search_requests, server_tool_requests, "
            "requested_model, advisor_model, thinking_ms, iterations, "
            "skill, plugin, mcp_server, mcp_tool FROM api_requests")[0]
        self.assertEqual(got, (2, 3, "claude-opus-5", "claude-opus-5", 1500, 1,
                               "acme:review", "acme", "docs-server", "search"))

    def test_requested_model_is_spelled_like_model(self):
        self.ingest_one(
            assistant("req_1", "2026-09-01T10:00:01.000Z", extra={
                "requestedModel": "us.anthropic.claude-opus-5-v1:0"}),
            assistant("req_2", "2026-09-01T10:00:02.000Z", extra={
                "requestedModel": "claude-opus-5[1m]"}),
            assistant("req_3", "2026-09-01T10:00:03.000Z", extra={
                "requestedModel": "vendor/model-x"}))
        self.assertEqual(self.col("requested_model"), "claude-opus-5")
        self.assertEqual(self.col("requested_model", "req_2"),
                         "claude-opus-5[1m]")
        self.assertEqual(self.col("requested_model", "req_3"), "vendor/model-x")

    def test_iterations_empty_is_zero_and_absent_is_unknown(self):
        self.ingest_one(
            assistant("req_1", "2026-09-01T10:00:01.000Z",
                      usage_extra={"iterations": []}),
            assistant("req_2", "2026-09-01T10:00:02.000Z",
                      usage_extra={"iterations": None}))
        self.assertEqual(self.col("iterations"), 0)
        self.assertIsNone(self.col("iterations", "req_2"))

    def test_shape_hash_joins_through_request_ref(self):
        self.ingest_one(
            api_request("ref-1", "2026-09-01T10:00:00.500Z", "hash-a"),
            assistant("req_1", "2026-09-01T10:00:01.000Z",
                      extra={"requestRef": "ref-1"}),
            # A record that arrives after its entry still joins.
            assistant("req_2", "2026-09-01T10:00:03.000Z",
                      extra={"requestRef": "ref-2"}),
            api_request("ref-2", "2026-09-01T10:00:02.500Z", "hash-b"),
            # No requestRef, no hash: nothing is guessed.
            assistant("req_3", "2026-09-01T10:00:04.000Z"))
        self.assertEqual(self.rows(
            "SELECT request_id, shape_hash FROM api_requests "
            "ORDER BY request_id"),
            [("req_1", "hash-a"), ("req_2", "hash-b"), ("req_3", None)])


def system(subtype, ts, **kw):
    return entry(type="system", subtype=subtype, timestamp=ts,
                 uuid="sys-" + ts, isMeta=False, level="suggestion", **kw)


class TurnAndHookEvents(TranscriptCase):

    def test_turn_duration_and_stop_hooks(self):
        self.write([
            human("p1", "go", "2026-09-01T10:00:00.000Z"),
            assistant("req_1", "2026-09-01T10:00:01.000Z"),
            system("stop_hook_summary", "2026-09-01T10:00:02.000Z",
                   hookCount=2, hookInfos=[{"command": "a.sh"},
                                           {"command": "b.sh",
                                            "durationMs": 40}],
                   hookErrors=[], preventedContinuation=False,
                   stopReason="", hasOutput=False),
            system("turn_duration", "2026-09-01T10:00:03.000Z",
                   durationMs=3200, messageCount=4),
            human("p2", "again", "2026-09-01T10:01:00.000Z"),
            system("stop_hook_summary", "2026-09-01T10:01:02.000Z",
                   hookCount=1, hookInfos=[{"command": "a.sh"}],
                   hookErrors=["a.sh exited 1:  boom\nmore"]),
            system("turn_duration", "2026-09-01T10:01:03.000Z",
                   durationMs=999, messageCount=2, isSidechain=True),
        ])
        self.ingest()
        self.assertEqual(
            self.rows("SELECT prompt_id, kind, detail, value FROM "
                      "session_events WHERE kind IN ('turn', 'stop_hooks') "
                      "ORDER BY ts"),
            [("p1", "stop_hooks", None, 2), ("p1", "turn", None, 3200),
             ("p2", "stop_hooks", "1 error: a.sh exited 1: boom more", 1)])


class ScheduledTurns(TranscriptCase):
    """A timer-fired turn: isMeta, no origin, promptSource "system", and
    the task's prompt as its text. The system record precedes it."""

    def fire(self, prompt_id, ts, wakeup="schedule_wakeup", task="35005533"):
        e = entry(type="user", promptId=prompt_id, uuid=prompt_id,
                  timestamp=ts, isMeta=True, promptSource="system",
                  wakeupSource=wakeup,
                  message={"role": "user", "content": "Reply FIRED"})
        if task:
            e["scheduledTaskId"] = task
        return e

    def test_a_scheduled_fire_is_a_scheduled_turn(self):
        self.write([
            human("p1", "set a timer", "2026-09-01T10:00:00.000Z"),
            system("scheduled_task_fire", "2026-09-01T10:30:00.000Z",
                   content="Running scheduled task", taskId="35005533",
                   cron="30 10 1 9 *", prompt="Reply FIRED"),
            self.fire("sf1", "2026-09-01T10:30:00.100Z"),
            assistant("req_1", "2026-09-01T10:30:01.000Z"),
        ])
        self.ingest()
        self.assertEqual(self.rows(
            "SELECT kind, injected, canonical_id FROM prompts "
            "WHERE prompt_id='sf1'"), [("scheduled", 1, "p1")])
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM session_events WHERE kind='scheduled'"), 1)

    def test_a_loop_wakeup_is_a_loop_turn(self):
        self.write([
            human("p1", "keep at it", "2026-09-01T10:00:00.000Z"),
            self.fire("lw1", "2026-09-01T10:10:00.000Z", wakeup="loop_wakeup",
                      task=None),
        ])
        self.ingest()
        self.assertEqual(self.one(
            "SELECT kind FROM prompts WHERE prompt_id='lw1'"), "loop")


FORK = "77777777-0000-0000-0000-000000000007"


class ForkedSessions(TranscriptCase):
    """A fork repeats some of its parent's turns under its own sessionId.
    The copied assistant entries carry requestSessionId naming the parent;
    the request must end up the parent's whichever file is read last."""

    def parent(self):
        return [
            human("p1", "start", "2026-09-01T10:00:00.000Z"),
            assistant("req_1", "2026-09-01T10:00:01.000Z", output=500,
                      blocks=[tool_use("toolu_1", "Write",
                                       {"file_path": "/a.txt"})]),
            tool_result("toolu_1", "2026-09-01T10:00:02.000Z", "ok",
                        tool_use_result={"type": "create",
                                         "filePath": "/a.txt",
                                         "content": "one\ntwo\n"}),
        ]

    def fork(self):
        copy = [dict(e, sessionId=FORK) for e in self.parent()[1:]]
        copy[0]["requestSessionId"] = SESSION
        return ([{"type": "derived-from", "v": 1, "sessionId": FORK,
                  "sessions": [{"type": "claude_code_session", "id": SESSION,
                                "via": "fork"}]},
                 dict(human("f1", "branch off", "2026-09-01T11:00:00.000Z"),
                      sessionId=FORK)]
                + copy
                + [dict(assistant("req_2", "2026-09-01T11:00:01.000Z"),
                        sessionId=FORK)])

    def check(self):
        self.assertEqual(
            self.rows("SELECT request_id, session_id, prompt_id, "
                      "output_tokens FROM api_requests ORDER BY request_id"),
            [("req_1", SESSION, "p1", 500), ("req_2", FORK, "f1", 100)])
        self.assertEqual(self.rows("SELECT session_id FROM tool_calls"),
                         [(SESSION,)])
        self.assertEqual(self.rows("SELECT session_id FROM edits"),
                         [(SESSION,)])
        self.assertEqual(self.rows(
            "SELECT parent_session_id, derived_via FROM sessions "
            "WHERE session_id=?", FORK), [(SESSION, "fork")])

    def test_parent_read_first(self):
        self.write(self.parent())
        self.ingest()
        self.write(self.fork(), session=FORK)
        self.ingest()
        self.check()

    def test_fork_read_first(self):
        self.write(self.fork(), session=FORK)
        self.ingest()
        self.write(self.parent())
        self.ingest()
        self.check()


class UnusualFileLayouts(TranscriptCase):
    """Files the recursive glob reaches that are not <session>.jsonl or
    <session>/subagents/agent-<id>.jsonl. Neither occurs on the machine this
    was written on; the layouts are the ones Claude Code documents."""

    def test_an_orphaned_branch_is_filed_under_its_session(self):
        main = self.write([human("p1", "go", "2026-09-01T10:00:00.000Z"),
                           assistant("req_1", "2026-09-01T10:00:01.000Z")])
        orphan = os.path.join(self.projects, PROJECT,
                              SESSION + ".orphaned-1790000000000-ab12.jsonl")
        write_lines(orphan, [human("p9", "abandoned branch",
                                   "2026-09-01T09:00:00.000Z"),
                             assistant("req_9", "2026-09-01T09:00:01.000Z")])
        self.ingest()
        self.assertEqual(self.rows("SELECT DISTINCT session_id FROM "
                                   "api_requests"), [(SESSION,)])
        self.assertEqual(self.rows("SELECT session_id, transcript_path "
                                   "FROM sessions"), [(SESSION, main)])

    def test_an_orphaned_file_without_session_ids_uses_the_id_part(self):
        orphan = os.path.join(self.projects, PROJECT,
                              SESSION + ".orphaned-1790000000000-ab12.jsonl")
        entries = [human("p9", "x", "2026-09-01T09:00:00.000Z"),
                   assistant("req_9", "2026-09-01T09:00:01.000Z")]
        for e in entries:
            del e["sessionId"]
        write_lines(orphan, entries)
        self.ingest()
        self.assertEqual(self.one("SELECT session_id FROM api_requests"),
                         SESSION)

    def test_a_workflow_subagent_is_found_below_subagents(self):
        path = os.path.join(self.projects, PROJECT, SESSION, "subagents",
                            "workflows", "run-0001", "agent-wf42.jsonl")
        entries = [
            entry(type="user", promptId="p1", agentId="wf42",
                  isSidechain=True, timestamp="2026-09-01T10:00:00.000Z",
                  message={"role": "user", "content": "go"}),
            assistant("req_W", "2026-09-01T10:00:01.000Z", agent="wf42")]
        for e in entries:
            del e["sessionId"]      # so only the path can name the session
        write_lines(path, entries)
        self.assertTrue(ji.is_subagent_transcript(path))
        self.assertEqual(ji.agent_id_from_path(path), "wf42")
        self.assertEqual(ji.session_from_subagent_path(path), SESSION)
        self.ingest()
        self.assertEqual(self.rows("SELECT session_id, agent_name FROM "
                                   "api_requests"), [(SESSION, "wf42")])
        self.assertEqual(self.rows("SELECT agent_id, session_id FROM agents"),
                         [("wf42", SESSION)])


class NestedAgents(NestedAgentFixture, TranscriptCase):
    """A subagent's own launch result fills the agents row and names it as
    the parent of the child's requests; a main-thread launch names none."""

    def test_the_parent_and_the_launch_totals(self):
        self.write_subagent(self.AGENT, self.subagent_entries("req_A"))
        self.write_parent()
        self.ingest()
        self.assertEqual(self.rows(
            "SELECT request_id, parent_agent_id FROM api_requests "
            "ORDER BY request_id"), [("req_A", self.PARENT), ("req_P", None)])
        self.assertEqual(self.rows(
            "SELECT subagent_type, duration_ms, tool_uses, total_tokens, "
            "tool_use_id FROM agents WHERE agent_id=?", self.AGENT),
            [("general-purpose", 60000, 4, 9000, "toolu_launch_cc33")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
