"""OTLP HTTP receiver for Claude Code telemetry -> metrics.db.

Listens on 127.0.0.1:4318 (OTLP/HTTP, JSON or protobuf encoding). Claude Code
is pointed here via OTEL_EXPORTER_OTLP_ENDPOINT; from CLI 2.1.323 its protocol
defaults to http/protobuf (decoded by otlp_proto.py), and http/json still works.

Also acts as the system's scheduler:
- On startup and every RECONCILE_EVERY seconds: runs the JSONL reconciler
  (heals any gaps from receiver downtime; supplies session->project mapping).
- Every REBUILD_CHECK seconds: regenerates dashboard.html if new data arrived.

Single-instance safety: binding port 4318 fails if a receiver already runs
(see Server below - the platforms need different socket options to make that
true).

Attribute names follow https://code.claude.com/docs/en/monitoring-usage
(verified 2026-09-03); anything not in that reference is not read here.
"""
import argparse
import inspect
import json
import logging
import os
import socket
import sqlite3
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler

import build_dashboard
import db
import jsonl_ingest
import otlp_proto
import pricing
import sources

HOST, PORT = "127.0.0.1", 4318
# Seconds between dirty-checks for a dashboard rebuild. The env override
# exists so a test can watch the exit-on-code-change path in a second, not a
# minute.
REBUILD_CHECK = int(os.environ.get("CLAUDE_LENS_REBUILD_CHECK") or 60)
RECONCILE_EVERY = 3600  # seconds between JSONL reconciliation passes
                        # (hourly: file-edit stats only arrive via JSONL)


# ---------------------------------------------------------------------------
# Single-instance guard
#
# ThreadingHTTPServer inherits allow_reuse_address = 1 (SO_REUSEADDR) from
# socketserver.TCPServer. On Linux/macOS that only lets a new socket bind a
# port stuck in TIME_WAIT from a *previous* listener of the same process
# restarting - harmless, and needed so a restart does not have to wait out
# the TIME_WAIT timer. On Windows, SO_REUSEADDR means something different:
# it lets a new socket bind a port a *live* socket already owns, silently
# splitting traffic between two listeners instead of refusing the second one.
# This was reproduced directly - two ThreadingHTTPServer instances bound the
# same 127.0.0.1 port in the same process - which is exactly the scenario the
# module docstring above claims cannot happen: two scheduled-task receivers
# both ingesting and both rebuilding the dashboard.
#
# The fix is platform-specific because the two platforms need different
# things. Windows gets allow_reuse_address = False (so SO_REUSEADDR is never
# set) plus SO_EXCLUSIVEADDRUSE, which is the option that actually means
# "refuse to bind if anything, live or dead, already owns this port" and is
# only defined on Windows. Linux/macOS keep SO_REUSEADDR, because there
# TIME_WAIT was the only thing it ever bypassed.
# ---------------------------------------------------------------------------
class Server(ThreadingHTTPServer):
    allow_reuse_address = (os.name != "nt")

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


BASE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE, "receiver.log")

# The receiver owns dashboard.html: it rebuilds it about once a minute using
# whatever code it started with. Edit the builder or the template while it is
# running and your rebuild is silently overwritten by the old one, which is a
# genuinely baffling way to lose work. So the files are fingerprinted at
# startup, and once they change this process stops writing dashboard.html.
#
# By default it does not try to restart itself. Exiting and re-execing were
# both tried: Windows Task Scheduler did not restart on a non-zero exit, and a
# re-exec left nothing running at all, which is far worse than a stale page.
# So the safe half is kept - a rebuild you just ran by hand is never
# overwritten by older code - ingestion carries on, and the log says to
# restart. A supervisor with a heartbeat trigger (one that starts the receiver
# again whenever it is not running) changes that arithmetic, so
# --exit-on-code-change opts in: the receiver finishes the batch in hand, closes
# the database and exits with status 0, and the supervisor starts the new code.
# Without a supervisor that flag would leave nothing running, which is why it
# is off unless asked for.
WATCHED_FILES = ("receiver.py", "build_dashboard.py", "template.html",
                 "jsonl_ingest.py", "sources.py", "db.py", "pricing.py",
                 "report_index.py", "conversations.py", "otlp_proto.py",
                 "pricing.local.json")

log = logging.getLogger("receiver")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=2, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)

# Prompts injected by the harness (not typed by the user) get their own
# prompt.id in telemetry; fold them into the preceding human prompt. Shared
# with the transcript ingester, which needs the same list to recognise
# injected turns in transcripts too old to carry an origin marker.
INJECTED_PREFIXES = jsonl_ingest.INJECTED_PREFIXES

def code_fingerprint():
    """mtimes of the files whose changes this process cannot pick up."""
    out = {}
    for name in WATCHED_FILES:
        try:
            out[name] = os.path.getmtime(os.path.join(BASE, name))
        except OSError:
            out[name] = None
    return out


_started_with = code_fingerprint()


def code_is_stale():
    """True once a watched file differs from what this process loaded.

    Logged once, then remembered: from that point the dashboard is left alone
    so a hand-run rebuild survives, while ingestion keeps going.
    """
    global _stale
    if _stale:
        return True
    changed = [n for n, m in code_fingerprint().items()
               if m != _started_with.get(n)]
    if not changed:
        return False
    _stale = True
    log.error("code changed on disk (%s); no longer rebuilding dashboard.html "
              "- restart this receiver to pick up the new version",
              ", ".join(sorted(changed)))
    return True


_stale = False            # set once watched files change under us
_schema_seen = None       # PRAGMA user_version as of the last check


def _note_schema_version():
    """Drop the PRAGMA caches if the database was migrated under us."""
    global _schema_seen
    if _con is None:
        return
    version = _con.execute("PRAGMA user_version").fetchone()[0]
    if _schema_seen is not None and version != _schema_seen:
        reset_column_cache()
        log.info("database migrated to schema v%s; re-read its columns",
                 version)
    _schema_seen = version

_db_lock = threading.Lock()
_con = None               # opened in main(), so importing this module is free
                          # of side effects (the tests rely on that) and --db
                          # can still choose the file.


# db.resolve_path is the one implementation; this name is kept because main()
# and the tests already call it.
resolve_db = db.resolve_path


# ---------------------------------------------------------------------------
# Schema tolerance
#
# The receiver writes columns that a database migrated by an older version of
# this project does not have yet (effort, speed, cost_basis, ...). Unknown keys
# in the row dict are ignored by db.upsert_request, and the follow-up UPDATEs
# below are filtered to the columns that actually exist, so a receiver never
# fails on an out-of-date file - it simply stores less.
# ---------------------------------------------------------------------------
# Keyed on the connection object, not id(con): a closed connection's id is
# reused by the next one, and a cache hit on a stale id would report another
# database's columns. sqlite3.Connection cannot be weak-referenced and carries
# no attribute dict, so the key holds a strong reference - which is also what
# stops the id from being recycled. The receiver holds two connections for its
# lifetime, so there is nothing to reclaim; reset_column_cache() is there for
# the tests and for after a migration.
_col_cache = {}
_table_cache = {}


def columns(con, table):
    """Column names of `table`, cached per connection."""
    key = (con, table)
    cols = _col_cache.get(key)
    if cols is None:
        cols = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
        _col_cache[key] = cols
    return cols


def tables(con):
    """Table names in this database, cached per connection."""
    names = _table_cache.get(con)
    if names is None:
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        _table_cache[con] = names
    return names


def reset_column_cache():
    """Forget cached PRAGMA results (after a migration, or between tests)."""
    _col_cache.clear()
    _table_cache.clear()


def fill_nulls(con, table, key_col, key, values):
    """Fill only the NULL columns of one row, and only ones that exist.

    Used for the extra facts OTel carries about a tool call. A transcript may
    have written the same row with better information; COALESCE keeps it.
    """
    cols = [c for c, v in values.items()
            if v is not None and c in columns(con, table)]
    if not cols:
        return
    sets = ",".join("%s=COALESCE(%s,?)" % (c, c) for c in cols)
    con.execute("UPDATE %s SET %s WHERE %s=?" % (table, sets, key_col),
                [values[c] for c in cols] + [key])


# ---------------------------------------------------------------------------
# Contracted rates
#
# An organization on contracted rates sets `modelPricing` in managed settings,
# and Claude Code then reports *its* rates in cost_usd rather than list price
# (https://code.claude.com/docs/en/settings-reference#modelpricing). The
# dashboard has to say which it is showing, so every OTel row is stamped with
# the basis in force when it arrived.
#
# `modelPricing` is a managed-scope key: Claude Code ignores it in user,
# project and local settings, so only managed files are read here (the list
# is pricing.managed_settings_paths(), shared with the pricing table). A key
# in a user file changes nothing about what the CLI reports, and calling the
# rows "contracted" because of it would label list-price numbers wrongly.
# ---------------------------------------------------------------------------
SETTINGS_TTL = 300          # seconds between re-reads of the settings files

_basis = {"at": 0.0, "value": "list"}


def cost_basis(now=None, paths=None):
    """"contracted" when a managed settings file defines modelPricing."""
    now = time.time() if now is None else now
    if _basis["at"] and now - _basis["at"] < SETTINGS_TTL:
        return _basis["value"]
    value = "list"
    for path in (pricing.managed_settings_paths() if paths is None else paths):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("modelPricing"):
            value = "contracted"
            break
    _basis["at"], _basis["value"] = now, value
    return value


def attr_dict(attributes):
    """OTLP JSON attribute list -> plain dict. intValue arrives as a string."""
    out = {}
    for a in attributes or []:
        v = a.get("value", {})
        if "stringValue" in v:
            out[a["key"]] = v["stringValue"]
        elif "intValue" in v:
            out[a["key"]] = int(v["intValue"])
        elif "doubleValue" in v:
            out[a["key"]] = v["doubleValue"]
        elif "boolValue" in v:
            out[a["key"]] = v["boolValue"]
        # arrayValue / kvlistValue / bytesValue are decoded by otlp_proto but
        # nothing the receiver reads uses them, so they are left out.
    return out


def canonical_for_session(con, session_id, ts):
    """Most recent non-injected prompt in this session at/before ts."""
    row = con.execute(
        """SELECT prompt_id FROM prompts
           WHERE session_id=? AND injected=0 AND (ts IS NULL OR ts<=?)
           ORDER BY ts DESC LIMIT 1""",
        (session_id, ts),
    ).fetchone()
    return row[0] if row else None


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def request_key(attrs):
    """The id an api_request/api_error row is keyed on.

    `request_id` is the Anthropic request id and is only present when the API
    returned one - a timeout or a connection failure has none at all. Without
    a fallback those rows would all be written with a NULL primary key, which
    SQLite happily accepts as many times as it is asked, so a quiet network
    could fill the table with unjoinable rows. `client_request_id` (Claude Code
    v2.1.214+) identifies the same attempt from the client side and is used
    when the server id is missing.
    """
    return attrs.get("request_id") or attrs.get("client_request_id")


# OTel says "normal", transcripts say "standard", and both mean "not fast".
# Stored in the transcript's vocabulary so a filter or a GROUP BY sees one
# value rather than two names for the same thing.
SPEED_ALIASES = {"normal": "standard"}


def request_speed(attrs):
    speed = attrs.get("speed")
    return SPEED_ALIASES.get(speed, speed)


def request_cost(attrs):
    """cost_usd, falling back to the integer micros field."""
    cost = attrs.get("cost_usd")
    if cost is not None:
        return cost
    micros = attrs.get("cost_usd_micros")
    return None if micros is None else as_int(micros) / 1_000_000.0


# What the CLI writes in place of a value OTEL_LOG_TOOL_DETAILS is off for.
# Only the prompt/response text placeholder has been seen on the wire
# ("<REDACTED>", CLI 2.1.336); the others are the generic names the docs give
# custom skills and MCP servers, so they are treated as "unknown" rather than
# stored as if they named something.
REDACTED_NAMES = frozenset({"<redacted>", "redacted", "custom_skill", "custom",
                            "mcp", "mcp_tool", "custom_plugin", "plugin"})


def named(attrs, *keys):
    """First attribute among `keys` that names something, else None."""
    for key in keys:
        v = attrs.get(key)
        if isinstance(v, str) and v and v.strip().lower() not in REDACTED_NAMES:
            return v
    return None


def cache_split(attrs):
    """(5m, 1h) cache-write tokens, each None when the CLI did not say.

    api_request carries both from CLI 2.1.300. Older CLIs send neither, and
    NULL (not 0) is what keeps a transcript's real split: the OTel upsert
    COALESCEs these two columns, so a stored 0 would be a value to keep.
    """
    out = []
    for key in ("cache_creation_5m_tokens", "cache_creation_1h_tokens"):
        v = attrs.get(key)
        out.append(None if v is None else as_int(v, None))
    return tuple(out)


def attribution(attrs):
    """The v11 skill/plugin/mcp/agent columns an event may carry."""
    return {
        "skill": named(attrs, "skill.name", "skill_name"),
        "plugin": named(attrs, "plugin.name"),
        "mcp_server": named(attrs, "mcp_server.name", "mcp_server_name"),
        "mcp_tool": named(attrs, "mcp_tool.name", "mcp_tool_name"),
        # agent_id is the CLI's agentId - the same string as the subagent
        # transcript's file name (agent-<agentId>.jsonl), verified against a
        # real run - and absent on main-session events. agent.name, the
        # type, is deliberately not used: see request_row.
        "agent_name": attrs.get("agent_id") or None,
        "parent_agent_id": attrs.get("parent_agent_id") or None,
    }


def request_row(attrs, rid, prompt_id, session_id, ts):
    """An api_requests row dict from a claude_code.api_request event.

    Keys the current schema does not have (effort, speed, context_tokens,
    cost_basis, error) are ignored by db.upsert_request until they exist.
    """
    raw_model = attrs.get("model", "?")
    canon, provider = pricing.request_identity(raw_model, rid)
    inp = as_int(attrs.get("input_tokens"))
    cread = as_int(attrs.get("cache_read_tokens"))
    ccreate = as_int(attrs.get("cache_creation_tokens"))
    c5m, c1h = cache_split(attrs)
    return {
        "request_id": rid,
        "prompt_id": prompt_id,
        "session_id": session_id,
        "ts": ts,
        "model": canon or raw_model,
        "model_raw": raw_model,
        "provider": provider,
        "input_tokens": inp,
        "output_tokens": as_int(attrs.get("output_tokens")),
        "cache_read_tokens": cread,
        "cache_create_tokens": ccreate,
        # The split is sent from CLI 2.1.300; an older CLI sends neither and
        # the transcript is then the only source. Absent stays NULL, never 0:
        # the OTel upsert used to replace every column, and writing 0 erased
        # a transcript's real split and billed the whole cache write at the
        # 1h multiplier. db.REQUEST_SQL_OTEL COALESCEs these two, so NULL
        # means "keep whatever is known".
        "cache_5m_tokens": c5m,
        "cache_1h_tokens": c1h,
        "cost_usd": request_cost(attrs),
        "duration_ms": attrs.get("duration_ms"),
        "query_source": attrs.get("query_source"),
        # Not attrs["agent.name"]: that is the subagent *type*, and this
        # column holds the CLI's agentId, which is what joins the agents
        # table. Writing the type here replaced the id on every live
        # machine and left the join matching nothing. The type is not
        # lost - query_source carries it as `agent:builtin:<type>`. The id
        # itself comes from attrs["agent_id"] (CLI 2.1.310+), below.
        "effort": attrs.get("effort"),
        "speed": request_speed(attrs),
        "context_tokens": inp + cread + ccreate,
        # Claude Code's figure for another vendor's model is a fallback, at
        # neither list nor contracted rates.
        "cost_basis": (None if pricing.is_gateway_model(raw_model)
                       else cost_basis()),
        "error": None,
        **attribution(attrs),
    }


def error_row(attrs, rid, prompt_id, session_id, ts):
    """An api_requests row for a claude_code.api_error event: no tokens, no cost."""
    raw_model = attrs.get("model", "?")
    canon, provider = pricing.request_identity(raw_model, rid)
    status = attrs.get("status_code")
    message = attrs.get("error") or ""
    text = ("%s: %s" % (status, message)).strip(": ") if status else message
    return {
        "request_id": rid,
        "prompt_id": prompt_id,
        "session_id": session_id,
        "ts": ts,
        "model": canon or raw_model,
        "model_raw": raw_model,
        "provider": provider,
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_create_tokens": 0,
        # NULL, not 0, for the same reason request_row leaves them NULL:
        # these two fill rather than replace, and a stored 0 is a value
        # COALESCE will keep, so a transcript could never correct it.
        "cache_5m_tokens": None, "cache_1h_tokens": None,
        # A failed request bills nothing; leaving cost NULL would invite the
        # dashboard to estimate one from the (zero) tokens for no benefit.
        "cost_usd": 0.0,
        "duration_ms": attrs.get("duration_ms"),
        "query_source": attrs.get("query_source"),
        "effort": attrs.get("effort"),
        "speed": request_speed(attrs),
        "context_tokens": 0,
        "cost_basis": None,
        "error": text or "error",
        **attribution(attrs),     # agent_name is the agentId - see request_row
    }


def record_api_error(con, row):
    """Store a failed request without ever clobbering a successful one.

    A retried attempt can carry the id of an attempt that later succeeded, and
    the OTel upsert overwrites every column - so an error arriving second would
    zero out real token counts. An existing row therefore only gains the error
    text (when the schema has somewhere to put it).
    """
    rid = row["request_id"]
    seen = con.execute("SELECT 1 FROM api_requests WHERE request_id=?",
                       (rid,)).fetchone()
    if seen:
        fill_nulls(con, "api_requests", "request_id", rid,
                   {"error": row["error"]})
        return False
    db.upsert_request(con, row, "otel")
    return True


# Slash commands that mark a whole class of prompt. `command_name` is emitted
# verbatim for built-in and bundled commands; custom, plugin and MCP commands
# collapse to "custom"/"mcp" unless OTEL_LOG_TOOL_DETAILS=1.
COMMAND_KINDS = {"loop": "loop", "schedule": "scheduled",
                 "scheduled": "scheduled", "team": "team"}


def prompt_kind(injected, command_name, command_source=None):
    """prompts.kind for a live prompt event."""
    if command_name:
        return COMMAND_KINDS.get(str(command_name).lower(), "command")
    if command_source:
        return "command"
    return "other" if injected else "human"


EVENT_PREFIX = "claude_code."
COWORK_SERVICE = "cowork"

# Events Cowork sends under the same names with no prefix. Anything else from
# a cowork resource is ignored rather than guessed at.
COWORK_EVENTS = frozenset({"user_prompt", "api_request", "api_error",
                           "tool_result", "tool_decision",
                           "assistant_response"})


def event_name(body, resource):
    """The event's short name ("api_request"), or None if it is not ours.

    Claude Code prefixes every event with `claude_code.`. Cowork sends the
    same events bare, with resource service.name=cowork; that is the only
    case an unprefixed name is accepted, so some other exporter's
    `api_request` log can never land in the tables.
    """
    if body.startswith(EVENT_PREFIX):
        return body[len(EVENT_PREFIX):]
    if (resource or {}).get("service.name") == COWORK_SERVICE \
            and body in COWORK_EVENTS:
        return body
    return None


def note_session(con, session_id, attrs, resource, cowork):
    """Surface and cloud ids the receiver learns from an event.

    A session row is only touched when there is something to say about it:
    creating empty rows for every session would be noise, and the transcript
    ingest owns the rest of the columns (it COALESCEs, so ours survive).
    """
    if not session_id:
        return
    entry = attrs.get("app.entrypoint") or (resource or {}).get("app.entrypoint")
    label = sources.COWORK_LABEL if cowork else None
    if entry or label:
        db.upsert_session(con, session_id, source_label=label,
                          entrypoint=entry or None)
    ccr = attrs.get("ccr.session.id") or (resource or {}).get("ccr.session.id")
    if ccr:
        db.set_session_fields(con, session_id, ccr_session_id=ccr)


def short(value, limit=80):
    """A short, single-line, ASCII-safe-enough string for an event detail."""
    return " ".join(str(value).split())[:limit]


def store_event(con, kind, session_id, ts, prompt_id, detail=None, value=None):
    db.insert_event(con, session_id, ts, kind, prompt_id=prompt_id,
                    detail=detail or None,
                    value=None if value is None else as_int(value, None))


def hook_failed(attrs):
    return as_int(attrs.get("num_blocking")) > 0 \
        or as_int(attrs.get("num_non_blocking_error")) > 0


def handle_other_event(con, name, attrs, session_id, prompt_id, ts):
    """The newer events, stored as session_events (no tables invented).

    Nothing here stores prompt, response or error *text*: those are gated by
    OTEL_LOG_* and are not ours to keep. Counts, names and categories only.
    """
    if name == "api_refusal":
        store_event(con, "refusal", session_id, ts, prompt_id,
                    short(attrs.get("category") or ""))
    elif name == "api_retries_exhausted":
        store_event(con, "retries_exhausted", session_id, ts, prompt_id,
                    short(attrs.get("status_code") or attrs.get("error_type")
                          or attrs.get("error") or ""),
                    attrs.get("total_attempts"))
    elif name == "compaction":
        # A distinct kind from the transcript's "compact": the dashboard
        # counts "compact" (build_dashboard.MISS_EVENT_KINDS), so writing the
        # same kind from both sources would count each compaction twice - the
        # two rows differ in detail and value, so the unique index would not
        # merge them. Live-only compactions therefore show up on the page once
        # the transcript is read, as before; this row carries what only the
        # CLI says (trigger, success, post size).
        ok = str(attrs.get("success", "true")).lower() != "false"
        detail = "%s %s" % (short(attrs.get("trigger") or "?", 20),
                            "ok" if ok else "failed")
        if attrs.get("post_tokens") is not None:
            detail += " post=%d" % as_int(attrs.get("post_tokens"))
        store_event(con, "compaction", session_id, ts, prompt_id, detail,
                    attrs.get("pre_tokens"))
    elif name == "skill_activated":
        skill = attrs.get("skill.name") or attrs.get("name") or "?"
        store_event(con, "skill", session_id, ts, prompt_id,
                    "%s:%s" % (short(skill, 60),
                               short(attrs.get("invocation_trigger") or "?", 20)))
    elif name == "hook_execution_complete":
        # One per tool call when hooks are configured, so only failures are
        # kept. num_blocking is a hook that stopped the action; a
        # non-blocking error is one that failed without stopping it.
        if hook_failed(attrs):
            store_event(con, "hook_error", session_id, ts, prompt_id,
                        "%s blocking=%d error=%d" % (
                            short(attrs.get("hook_name") or "?", 60),
                            as_int(attrs.get("num_blocking")),
                            as_int(attrs.get("num_non_blocking_error"))),
                        attrs.get("total_duration_ms"))
    elif name == "retention_sweep":
        detail = "period=%s" % short(attrs.get("period_days") or "?", 10)
        for key in ("result", "skip_reason"):
            if attrs.get(key):
                detail += " %s=%s" % (key, short(attrs[key], 30))
        store_event(con, "retention_sweep", session_id, ts, prompt_id, detail,
                    attrs.get("transcripts_deleted"))
    elif name == "subagent_completed":
        agent_id = attrs.get("agent_id")
        if not agent_id:
            return
        # ts stays None on purpose: this event fires at completion, and an
        # agents row keeps its first non-NULL ts, so stamping it here would
        # pin the *end* time before the transcript supplies the launch time.
        db.upsert_agent(con, agent_id, session_id=session_id,
                        prompt_id=prompt_id,
                        subagent_type=attrs.get("agent_type"),
                        resolved_model=attrs.get("final_model"),
                        requested_model=attrs.get("requested_model"),
                        duration_ms=attrs.get("duration_ms"),
                        tool_uses=attrs.get("total_tool_uses"),
                        total_tokens=attrs.get("total_tokens"),
                        source="otel")
    # anything else (hook_registered, plugin_loaded, ...) is accepted and ignored


def handle_record(con, rec, resource=None):
    """One OTLP log record. `resource` is its resource's attribute dict."""
    body = (rec.get("body") or {}).get("stringValue", "")
    attrs = attr_dict(rec.get("attributes"))
    name = event_name(body, resource)
    if name is None:
        return
    cowork = body == name         # unprefixed: only event_name() allows that
    ts = attrs.get("event.timestamp")
    session_id = attrs.get("session.id")
    prompt_id = attrs.get("prompt.id")
    note_session(con, session_id, attrs, resource, cowork)

    if name == "user_prompt":
        if not prompt_id:
            return
        text = attrs.get("prompt", "")
        injected = 1 if text.lstrip().startswith(INJECTED_PREFIXES) else 0
        canonical = canonical_for_session(con, session_id, ts) if injected else None
        db.upsert_prompt(con, prompt_id, session_id=session_id, ts=ts,
                         text=text, source="otel", injected=injected,
                         canonical_id=canonical)
        # kind is written separately: db.upsert_prompt may not take it yet, and
        # a transcript-derived kind is never overwritten.
        fill_nulls(con, "prompts", "prompt_id", prompt_id,
                   {"kind": prompt_kind(injected, attrs.get("command_name"),
                                        attrs.get("command_source"))})
    elif name == "api_request":
        rid = request_key(attrs)
        if not rid:
            return
        db.upsert_request(con, request_row(attrs, rid, prompt_id, session_id,
                                           ts), "otel")
    elif name == "api_error":
        rid = request_key(attrs)
        if not rid:
            return          # nothing to key on; the count is not worth a
                            # row that can never be joined or deduplicated
        record_api_error(con, error_row(attrs, rid, prompt_id, session_id, ts))
    elif name == "tool_result":
        tuid = attrs.get("tool_use_id")
        if not tuid:
            return
        # agent_name is the agentId when the event carries one (subagent
        # calls only). tool_calls fills it with COALESCE, so a transcript's
        # value is never replaced. The OTel agent.name is the *type* and is
        # not used - see request_row.
        db.insert_tool_call(con, tuid, prompt_id, session_id, ts,
                            attrs.get("tool_name", "?"),
                            attrs.get("agent_id") or None, "otel",
                            request_id=attrs.get("request_id") or None)
        success = attrs.get("success")
        is_error = None
        if success is not None:
            # Documented as the string "true"/"false"; tolerate a real bool.
            is_error = 0 if str(success).lower() == "true" else 1
        # request_id (CLI 2.1.310+) is the request that asked for the call;
        # it is stored by insert_tool_call above.
        fill_nulls(con, "tool_calls", "tool_use_id", tuid, {
            "input_bytes": attrs.get("tool_input_size_bytes"),
            "result_bytes": attrs.get("tool_result_size_bytes"),
            "duration_ms": attrs.get("duration_ms"),
            "is_error": is_error,
            "error_type": attrs.get("error_type"),
        })
    elif not cowork:
        handle_other_event(con, name, attrs, session_id, prompt_id, ts)
    # assistant_response, tool_decision, ... are ignored


# Real OTel batches from a single Claude Code process are kilobytes; this is
# headroom for a busy machine's reconcile-sized burst, not an expectation of
# ever being reached. It bounds both the declared Content-Length (rejected
# before we read a byte of it) and the decompressed size of a gzip body, so
# neither a huge declared length nor a small body that expands hugely can
# pin memory or a thread.
MAX_BODY_BYTES = 32 * 1024 * 1024


PROTOBUF = "application/x-protobuf"
CONTENT_TYPES = ("application/json", PROTOBUF)

# 415s used to be invisible: a CLI that defaulted to protobuf was refused at
# WARNING and the log was the only evidence. The first refusal per content
# type is an ERROR now (so it stands out among warnings and survives log
# rotation better than a stream of identical lines), and every one is counted.
_reject_lock = threading.Lock()
rejected_types = {}         # media type -> number of 415s since startup


def note_rejected_content_type(path, media_type, raw):
    with _reject_lock:
        n = rejected_types[media_type] = rejected_types.get(media_type, 0) + 1
    if n == 1:
        log.error("rejected POST %s with content type %r (415): this receiver "
                  "accepts %s; the sender's telemetry is being dropped", path,
                  raw, " and ".join(CONTENT_TYPES))


def _content_media_type(headers):
    """Content-Type with any ';charset=...' parameter stripped, lowercased."""
    return headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


# A page left open in a browser can retry its fetch() in a loop, and each try
# used to cost a log line. The log rotates at 2 MB with two backups, so a flood
# of identical rejections pushed the real errors out of it. The first rejection
# in a window is logged in full; the rest are counted and summarised once the
# window closes, so the log still says how many there were.
ORIGIN_LOG_EVERY = 60       # seconds between Origin-rejection log lines
_origin_lock = threading.Lock()
_origin_last = None         # monotonic time of the last line written
_origin_skipped = 0         # rejections since then that were not logged


def _warn_origin(path, origin):
    global _origin_last, _origin_skipped
    with _origin_lock:
        now = time.monotonic()
        if _origin_last is not None and now - _origin_last < ORIGIN_LOG_EVERY:
            _origin_skipped += 1
            return
        skipped, _origin_skipped = _origin_skipped, 0
        _origin_last = now
    if skipped:
        log.warning("rejected POST %s carrying Origin %r (and %d more "
                    "since the last line)", path, origin, skipped)
    else:
        log.warning("rejected POST %s carrying Origin %r", path, origin)


class BodyTooLarge(Exception):
    """A request body ran past MAX_BODY_BYTES while being read."""


def read_chunked(rfile, limit):
    """Decode a Transfer-Encoding: chunked body, refusing more than `limit`.

    An OTLP exporter built on a streaming HTTP client may send its body this
    way, with no Content-Length at all, and the length-based read below would
    take that for an empty body. The cap is enforced as chunks arrive, so a
    sender cannot make us buffer more than it would have been allowed to
    declare.
    """
    out = bytearray()
    while True:
        size_line = rfile.readline(1024)
        # A chunk size may carry extensions after a semicolon; ignore them.
        size = int(size_line.split(b";", 1)[0].strip() or b"x", 16)
        if size == 0:
            # Trailers, if any, end at the blank line.
            while rfile.readline(65537).strip():
                pass
            return bytes(out)
        if len(out) + size > limit:
            raise BodyTooLarge()
        chunk = rfile.read(size)
        if len(chunk) != size:
            raise ValueError("chunked body ended early")
        out += chunk
        rfile.readline(3)       # the CRLF after the chunk data


class Handler(BaseHTTPRequestHandler):
    # StreamRequestHandler.setup() applies this to the socket. Without it, a
    # client that sends a Content-Length and then never sends the body (or
    # trickles it in a byte at a time) pins this thread in rfile.read()
    # forever; ThreadingHTTPServer spawns a new thread per connection with no
    # cap, so enough such clients is an unbounded thread leak.
    timeout = 30

    def _refuse(self, code):
        """Answer `code` to a request refused before its body was read.

        The body is read and thrown away first when it declares a length
        within the cap. Closing a connection whose body is still arriving
        makes Windows reset it (WSAECONNABORTED), and the client then sees an
        aborted connection instead of the status it was sent - a flake on CI,
        and an undiagnosable one for a real exporter. A chunked or oversized
        body is not drained; the connection is closed instead.
        """
        length = as_int(self.headers.get("Content-Length"), 0)
        if (0 < length <= MAX_BODY_BYTES and "chunked" not in
                self.headers.get("Transfer-Encoding", "").lower()):
            try:
                self.rfile.read(length)
            except OSError:
                pass
        self.send_response(code)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_POST(self):
        try:
            # A real OTLP/HTTP exporter is not a browser and never sends an
            # Origin header at all. A page the user merely has open can POST
            # here with fetch() - 127.0.0.1 is reachable from any origin, and
            # a plain-text content type keeps the browser from preflighting
            # it - so an Origin header present on this request, of any value,
            # means it did not come from the exporter.
            if self.headers.get("Origin") is not None:
                # Logged, not dropped quietly: every rejection here is either
                # an attempt worth knowing about or this check misreading a
                # real exporter, and silence would make the second one look
                # like telemetry that simply stopped arriving.
                _warn_origin(self.path, self.headers.get("Origin"))
                self._refuse(403)
                return
            # Claude Code speaks OTLP/HTTP in JSON ("application/json") or,
            # from CLI 2.1.323, protobuf ("application/x-protobuf", now the
            # default), sometimes with a charset parameter - hence comparing
            # the media type rather than the raw header. Neither is a CORS
            # "simple" content type (those are text/plain and the form
            # types), so a cross-origin fetch() trying to dodge a preflight
            # cannot produce either value: requiring one closes that route
            # even for a request that somehow carries no Origin.
            ctype = _content_media_type(self.headers)
            if ctype not in CONTENT_TYPES:
                note_rejected_content_type(self.path, ctype,
                                           self.headers.get("Content-Type"))
                self._refuse(415)
                return
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                try:
                    body = read_chunked(self.rfile, MAX_BODY_BYTES)
                except BodyTooLarge:
                    log.warning("rejected POST %s: chunked body past the %d "
                                "byte cap", self.path, MAX_BODY_BYTES)
                    self.send_response(413)
                    self.end_headers()
                    return
            else:
                length = as_int(self.headers.get("Content-Length"), 0)
                if length < 0 or length > MAX_BODY_BYTES:
                    log.warning("rejected POST %s declaring %d bytes (cap %d)",
                                self.path, length, MAX_BODY_BYTES)
                    self.send_response(413)
                    self.end_headers()
                    return
                body = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                # 16 + MAX_WBITS tells zlib to parse a gzip header/trailer (a
                # bare zlib stream uses MAX_WBITS alone). Decompressing via an
                # incremental decompressobj with a max_length caps the output
                # size directly; gzip.decompress has no such limit and would
                # happily expand a small request into as much memory as the
                # payload was crafted to demand.
                dobj = zlib.decompressobj(16 + zlib.MAX_WBITS)
                try:
                    body = dobj.decompress(body, MAX_BODY_BYTES)
                except zlib.error as exc:
                    return self.bad_request("bad gzip body (%s)" % exc)
                if dobj.unconsumed_tail:
                    log.warning("rejected POST %s: gzip body expands past "
                                "the %d byte cap", self.path, MAX_BODY_BYTES)
                    self.send_response(413)
                    self.end_headers()
                    return
            path = self.path.rstrip("/")
            is_proto = ctype == PROTOBUF
            if path == "/v1/logs":
                try:
                    payload = (otlp_proto.decode_export_logs(body) if is_proto
                               else json.loads(body))
                except (ValueError, RecursionError) as exc:
                    # ProtoError and JSONDecodeError are both ValueErrors.
                    return self.bad_request("unreadable %s body (%s)" % (
                        "protobuf" if is_proto else "JSON", exc))
                if not isinstance(payload, dict):
                    return self.bad_request("body is not an OTLP object")
                with _db_lock:
                    # _con is shared by every handler thread, so a batch that
                    # dies half way must not leave its transaction open: other
                    # writers would get "database is locked" until the next
                    # good POST, and that POST would commit the half batch
                    # whose sender was already told 500.
                    try:
                        for rl in payload.get("resourceLogs", []):
                            resource = attr_dict(
                                (rl.get("resource") or {}).get("attributes"))
                            for sl in rl.get("scopeLogs", []):
                                for rec in sl.get("logRecords", []):
                                    handle_record(_con, rec, resource)
                        _con.commit()
                    except BaseException:
                        _con.rollback()
                        raise
            elif path == "/v1/metrics" and is_proto:
                # Metrics are not collected, but a truncated body is still a
                # bad request, not a silent success.
                try:
                    otlp_proto.validate_metrics(body)
                except ValueError as exc:
                    return self.bad_request("unreadable protobuf body (%s)" % exc)
            self.send_response(200)
            if is_proto:
                # An empty ExportLogsServiceResponse is zero bytes.
                self.send_header("Content-Type", PROTOBUF)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")
        except Exception:
            log.exception("failed to process %s", self.path)
            try:
                self.send_response(500)
                self.end_headers()
            except Exception:
                pass

    def bad_request(self, why):
        """400, logged: a malformed body is a sender bug worth seeing."""
        log.warning("rejected POST %s: %s", self.path, why)
        self.send_response(400)
        self.end_headers()

    def log_message(self, *args):
        pass


# Tables whose growth means the dashboard has something new to say. agents and
# session_events are here because a reconcile can add nothing but those - a
# session that compacted, switched model or ran a subagent - and the page has
# something to show for each. A table the schema does not have yet contributes
# nothing instead of raising.
FINGERPRINT_TABLES = ("api_requests", "prompts", "tool_calls", "edits",
                      "agents", "session_events", "request_charges")


def data_fingerprint(con):
    """(count, max rowid) per table - cheap proof that data arrived.

    Rebuilding costs a full collect() plus a megabyte of HTML, so it should
    only happen when there is something to show. A row *updated* in place (an
    OTel cost correcting an estimate) moves neither number and waits for the
    next insert to be published, which on a live machine is seconds away.
    """
    present = tables(con)
    # A charge can land in a row that is already there, so those are counted.
    return tuple(
        tuple(con.execute(
            "SELECT COUNT(*), %s FROM %s"
            % ("COUNT(cost_usd)" if t == "request_charges"
               else "COALESCE(MAX(rowid),0)", t)).fetchone())
        if t in present else None
        for t in FINGERPRINT_TABLES)


def ingest_kwargs(db_path):
    """`db_path=` for jsonl_ingest.run() if it takes one."""
    try:
        params = inspect.signature(jsonl_ingest.run).parameters
    except (TypeError, ValueError):
        return {}
    return {"db_path": db_path} if "db_path" in params else {}


def reconcile(db_path=None):
    """One reconciliation pass over every configured source.

    db_path is threaded all the way through. Resolving it once in main() and
    then letting the reconciler fall back to its own default would put live
    rows in one database and transcript rows in another, and silently create
    and migrate the default file as a side effect of --db.

    Remote machines (sources.json) are fetched *before* the DB lock is taken:
    an SSH transfer can run for minutes, and holding the lock that long would
    stall the live telemetry the receiver exists to accept. The fetch touches
    only the remote_state bookkeeping, on its own short-lived connection.
    """
    db_path = db_path or resolve_db()
    cfg = sources.SourceConfig.load()
    if cfg.hosts():
        # Wrapped on its own: a remote that misbehaves, or a hiccup writing
        # its bookkeeping, must never cost us the local reconcile below -
        # that is the part that matters on this machine.
        try:
            con = db.connect(db_path)
            try:
                log.info("remote fetch: %s", jsonl_ingest.fetch_remotes(
                    con, cfg, respect_backoff=True))
            finally:
                con.close()
        except Exception:
            log.exception("remote fetch failed; continuing with local sources")
    # The ingest runs outside _db_lock. It writes on its own connection, so
    # what serialises it against live telemetry is SQLite's own one-writer
    # rule plus the 30s busy timeout both connections carry - not this lock.
    # Holding the lock here meant the whole pass, including directory
    # discovery and an os.stat per transcript, blocked every incoming request:
    # measured against a copy of the real database, one live write waited
    # 1,252ms for a 1.3s pass, where without it the worst wait was 48ms.
    # Sustained contention was checked too - three writers flat out against
    # ten back-to-back ingest passes committed 416,978 rows with no
    # SQLITE_BUSY and no failed ingest. It is also the arrangement that
    # already exists whenever someone runs jsonl_ingest.py by hand while the
    # receiver is up: two processes, one file, no shared lock.
    #
    # The lock does NOT go away, and the TODO that used to say it could was
    # wrong. It guards `_con`, which is one connection shared by every
    # ThreadingHTTPServer handler thread (check_same_thread=False). Without
    # it, four threads driving that connection raised "bad parameter or other
    # API misuse" and, worse, committed each other's half-written
    # transactions: a two-statement unit of work came out as 1,084 of one row
    # against 1,041 of the other. SQLite being compiled serialized
    # (sqlite3.threadsafety == 3) makes the calls safe, not the transactions.
    stats = jsonl_ingest.run(config=cfg, skip_remote_fetch=True,
                             **ingest_kwargs(db_path))
    # jsonl_ingest.run() opens its own connection, so it is the thing most
    # likely to have just migrated the file - and this process's cached PRAGMA
    # results still describe the schema from before. Every write here is
    # filtered to the columns those caches list, so a receiver that missed a
    # migration silently drops the new ones until someone restarts it.
    # code_is_stale() catches an edited *file*; this catches a changed
    # *database*. It reads _con, so it takes the lock.
    with _db_lock:
        _note_schema_version()
        # Opportunistic housekeeping, on the hourly pass rather than the
        # minute one. SQLite's auto-checkpoint keeps the WAL near its 1000-page
        # threshold but never shrinks the file, so metrics.db-wal parks at a
        # few megabytes for the life of the service. TRUNCATE reclaims it -
        # and only when nothing else is mid-read, which is why the result is
        # ignored: a busy return means some other connection was working, and
        # the next pass an hour from now will do just as well.
        try:
            _con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
    return stats


def build_kwargs(db_path=None):
    """What build() will accept: no self-probe (we are the receiver), our db."""
    try:
        params = inspect.signature(build_dashboard.build).parameters
    except (TypeError, ValueError):
        return {}
    out = {}
    if "check_receiver" in params:
        out["check_receiver"] = False
    if db_path and "db_path" in params:
        # build() gets our connection, but conversation pages and index.html
        # open their own; without this they would use the default database.
        out["db_path"] = db_path
    return out


def maintenance_loop(db_path=None, exit_on_change=None):
    """Reconcile hourly; rebuild the dashboard when the data actually changed.

    The rebuild runs on its own connection, outside `_db_lock`. Reading and
    rendering takes seconds, and holding the lock across it would make live
    telemetry wait on a page nobody is looking at yet; WAL lets a reader run
    beside the writer, and the read is of committed rows either way.

    `exit_on_change`, when given, is called once, the first time the code on
    disk differs from what this process loaded (--exit-on-code-change); the
    loop then ends instead of carrying on with stale code.
    """
    db_path = db_path or resolve_db()
    kwargs = build_kwargs(db_path)
    last_reconcile = 0.0
    last_fingerprint = None
    build_con = None
    while True:
        stale = code_is_stale()
        if stale and exit_on_change is not None:
            log.error("code changed on disk; exiting (status 0) so the "
                      "supervisor can start the new version")
            exit_on_change()
            return
        now = time.time()
        if now - last_reconcile >= RECONCILE_EVERY:
            # Stamped before the attempt, not after it succeeds: a reconcile
            # that keeps failing would otherwise run again - SSH fetches
            # included - on every tick instead of once an hour. The rebuild
            # below has its own try for the same reason in the other
            # direction: a broken reconcile must not stop fresh telemetry
            # reaching the page.
            last_reconcile = now
            try:
                stats = reconcile(db_path)
                log.info("reconcile: %s", stats)
            except Exception:
                log.exception("reconcile failed; retrying in %ds",
                              RECONCILE_EVERY)
        try:
            if not stale:
                with _db_lock:
                    fingerprint = (data_fingerprint(_con),
                                   pricing.refresh_gateway_prices())
                if fingerprint != last_fingerprint:
                    if build_con is None:
                        build_con = db.connect(db_path)
                    build_con.rollback()   # start from the latest snapshot
                    build_dashboard.build(build_con, **kwargs)
                    last_fingerprint = fingerprint
                    log.info("dashboard rebuilt")
        except Exception:
            log.exception("maintenance loop error")
        time.sleep(REBUILD_CHECK)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="Receive Claude Code OTel telemetry into metrics.db and "
                    "keep dashboard.html fresh.")
    ap.add_argument("--db", metavar="PATH", default=None,
                    help="metrics database to write (default: $CLAUDE_LENS_DB, "
                         "the \"db\" key in sources.json, then metrics.db)")
    ap.add_argument("--exit-on-code-change", action="store_true",
                    help="exit with status 0 once the receiver's own code "
                         "changes on disk, so a supervisor that restarts it "
                         "(a heartbeat task, systemd, launchd) picks up the "
                         "new version; without one nothing would be left "
                         "running, so this is off by default")
    ap.add_argument("--port", type=int, default=PORT, metavar="N",
                    help=f"port to listen on for OTLP/HTTP (default {PORT}); "
                         "binding it is also what keeps one receiver running")
    return ap.parse_args(argv)


def _log_uncaught(exc_type, exc, tb):
    if issubclass(exc_type, KeyboardInterrupt):
        return
    log.error("uncaught exception", exc_info=(exc_type, exc, tb))


def _log_thread_uncaught(args):
    if args.exc_type is SystemExit:
        return
    log.error("uncaught exception in thread %s",
              getattr(args.thread, "name", "?"),
              exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def main(argv=None):
    global _con
    # Under pythonw (the scheduled task) stderr goes nowhere, so a receiver
    # that failed to start - port taken, a migration that raised - used to
    # leave an empty log and no clue. Everything that would only reach stderr
    # is routed to the log first.
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_thread_uncaught
    args = parse_args(argv)
    log.info("receiver starting (port %s)", args.port)
    try:
        path = resolve_db(args.db)
        _con = db.connect(path, cross_thread=True)
        server = Server((HOST, args.port), Handler)  # fails if already running
        stop = None
        if args.exit_on_code_change:
            def stop():
                # Waiting for _db_lock lets a batch in hand commit before the
                # listener closes; shutdown() has to come from a thread other
                # than the one in serve_forever(), which this is.
                with _db_lock:
                    pass
                server.shutdown()
        threading.Thread(target=maintenance_loop, args=(path, stop),
                         daemon=True).start()
        log.info("receiver listening on %s:%s (db %s)", HOST, args.port, path)
        server.serve_forever()
        # Only reached after shutdown(): close cleanly, exit status 0.
        server.server_close()
        with _db_lock:
            _con.close()
        log.info("receiver stopped after a code change")
    except Exception:
        log.exception("receiver failed to start or crashed")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
