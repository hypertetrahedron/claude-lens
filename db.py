"""SQLite storage shared by the OTel receiver, the JSONL backfill, and the
dashboard generator.

Dedupe strategy:
- api_requests keyed by the Anthropic request_id. Both sources see the same id,
  so OTel + JSONL never double count. OTel rows win on conflict (they carry an
  authoritative cost_usd); a JSONL row can only overwrite another JSONL row,
  and only when it carries at least as many output tokens (schema v8) - which
  is how a re-parse corrects a row written from a half-streamed request.
- tool_calls keyed by tool_use_id (toolu_...), present in both sources.
- prompts keyed by prompt_id; conflicting inserts merge, filling missing fields.
"""
import os
import sqlite3

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "metrics.db")

# Environment override for the database location, so a machine whose checkout
# sits on a network share can keep SQLite's WAL on local disk.
DB_ENV_VAR = "CLAUDE_LENS_DB"


def resolve_path(explicit=None):
    """Where metrics.db lives: --db, then $CLAUDE_LENS_DB, then sources.json.

    Every entry point resolves through this so one setting moves the database
    for the ingester, the receiver, the dashboard and the digest at once.
    `connect()` keeps its own default, so callers that pass a path explicitly
    (tests, migrations against a copy) are unaffected.
    """
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    env = os.environ.get(DB_ENV_VAR)
    if env:
        return os.path.abspath(os.path.expanduser(env))
    try:
        import sources
        configured = sources.config_db_path()
    except Exception:                       # sources.py absent or unreadable
        configured = None
    if configured:
        return os.path.abspath(os.path.expanduser(configured))
    return DB_PATH

# ---------------------------------------------------------------------------
# query_source vocabulary
#
# The transcript and OTel each name the same thing differently, and OTel wins
# every conflict - so a row both sources saw ends up spelled the telemetry
# way, while a row only the transcript ever saw keeps the transcript's word.
# Any query that means "the main conversation" or "a subagent" has to check
# both spellings or it silently keeps only whichever source never overlapped.
# This is the one place that vocabulary is written down, so both the ingester
# (which seeds a session's model/effort/speed from its own past rows) and the
# dashboard (which reports on them) stay in sync when a CLI update adds a
# third spelling.
#
# main conversation: transcript says "main", OTel says "repl_main_thread".
MAIN_QUERY_SOURCES = ("main", "repl_main_thread")
MAIN_QS_SQL = ("(query_source IS NULL OR query_source IN ("
               + ", ".join("'%s'" % q for q in MAIN_QUERY_SOURCES) + "))")

# subagents: transcript says "subagent", OTel says "agent:builtin:<type>" (or
# any other "agent:..." shape). There is deliberately no tuple of literals to
# go with these two: OTel's spelling carries the subagent type inside the
# value, so no finite list can express it, and a constant that looked like one
# would invite precisely the `IN (...)` this vocabulary exists to prevent.
SUBAGENT_QS_SQL = "(query_source = 'subagent' OR query_source LIKE 'agent:%')"


def is_subagent_qs(value):
    """SUBAGENT_QS_SQL's twin, for the same test in Python."""
    return bool(value) and (value == "subagent" or value.startswith("agent:"))


# Requests a plugin made through the CLI's own model access (CLI 2.1.324):
# neither the main conversation nor a subagent, and not one of the CLI's own
# helpers either, so they get a group of their own in side_requests(). Kept
# as a named tuple of spellings for the same reason MAIN_QUERY_SOURCES is.
PLUGIN_QUERY_SOURCES = ("plugin_model_complete", "plugin_model_classify")


def qs_group(qs):
    """"main", "subagent", "plugin" or "side" for an api_requests.query_source.

    "side" is everything else the CLI sends on its own account - titles, away
    summaries, prompt suggestions, the web search and fetch helpers, compaction
    - which runs against its own context and is part of a prompt's bill but
    not of its conversation.
    """
    if qs is None or qs in MAIN_QUERY_SOURCES:
        return "main"
    if is_subagent_qs(qs):
        return "subagent"
    if qs in PLUGIN_QUERY_SOURCES:
        return "plugin"
    return "side"


# ---------------------------------------------------------------------------
# Schema versioning (stored in SQLite's PRAGMA user_version).
#
# A database with user_version 0 predates version tracking and is treated as
# VERSION 1. connect() migrates any older database up to SCHEMA_VERSION before
# returning, so every entry point (ingester, receiver, dashboard, digest) is
# covered automatically.
#
# To change the schema: add a _migrate_to_N() function, register it in
# MIGRATIONS, bump SCHEMA_VERSION, update the CREATE TABLE statements below to
# match (fresh databases are created current and stamped directly), and add a
# line to the changelog here and in README.md.
#
# Version changelog:
#   1 — initial schema (implicit; user_version 0)
#   2 — tool_calls.detail column (skill name for Skill calls); tool-name
#       upserts so transcript-derived specifics (mcp__server__tool, skill
#       names) upgrade generic live-telemetry rows; clears ingest_state to
#       force a one-time transcript re-parse that backfills both.
#   3 — multi-source ingest: sessions.source_label records which Claude
#       directory (or remote machine) a session came from, and remote_state
#       tracks the last successful SSH fetch per host so transfers stay
#       incremental. Existing rows keep an empty label = the primary
#       ~/.claude, which is exactly what they were.
#   4 - remote_state.fail_count / next_attempt: a host that cannot be reached
#       (missing key, powered off, no Claude directory) is backed off instead
#       of retried on every pass, so a misconfigured remote costs the
#       background receiver nothing.
#   5 - no column change: clears ingest_state to force one re-parse of every
#       transcript. Transcripts written before the origin marker existed had
#       their human prompts go unrecognised, so their API usage was dropped
#       entirely; the ingester now recognises them, and only a re-parse can
#       backfill what was missed.
#   6 - sessions.title (the human-readable name Claude Desktop gives a
#       session), run_cost (CLI-reported cost per session, used only where it
#       provably covers every run), and an index on api_requests.session_id
#       so per-session work stops being a full scan.
#   7 - provider awareness: api_requests.provider and .model_raw. Claude Code
#       can reach the same model through the Anthropic API, Bedrock or Vertex,
#       and each decorates the id differently; ids are now stored canonically
#       with the original kept alongside. Existing rows are normalised in
#       place, which is the only way to reprice Bedrock history - api_requests
#       rows are insert-or-ignore, so a re-parse would never touch them.
#   8 - what a request cost and what it was doing: api_requests gains effort,
#       speed, thinking_tokens, stop_reason, server_tool_requests,
#       service_tier, inference_geo, context_tokens, cost_basis and error;
#       tool_calls gains input_bytes, result_bytes, is_error, duration_ms and
#       error_type; sessions gains git_branch, cli_version, entrypoint,
#       permission_mode, transcript_path, first_ts and last_ts; prompts gains
#       kind. New tables `agents` (one row per subagent launch, with the
#       requested and resolved model) and `session_events` (context readings,
#       compactions, model/effort/speed switches). Transcript inserts stop
#       being insert-or-ignore: a JSONL row now updates an existing JSONL row
#       when it carries at least as many output tokens, so re-parsing corrects
#       rows captured mid-stream. Clears ingest_state to force that re-parse,
#       and strips the `agent-` filename prefix from agent_name so subagent
#       rows join the new agents table on agentId.
#   9 - repairs two columns that live telemetry had been overwriting, and
#       indexes the two lookups that were still full scans. OTel wrote the
#       subagent *type* into agent_name where a transcript writes the CLI's
#       agentId, so a live machine lost the only value that joins the agents
#       table; agent_name now fills rather than replaces, the receiver stops
#       writing the type (query_source already carries it), and OTel rows
#       holding a type are cleared so a re-parse can put the id back. OTel
#       rows written before the cache-TTL fix stored 0/0 for the 5m/1h split,
#       which COALESCE reads as a value rather than a hole and so no re-parse
#       could ever correct; those are reset to NULL and refilled. Adds
#       idx_tool_session and idx_prompts_session. Clears ingest_state.
#       (The re-parse restored api_requests.agent_name only: tool_calls
#       did not fill agent_name on conflict until v10.)
#  10 - no column change: lets a transcript complete rows it used to be shut
#       out of, then clears ingest_state so a re-parse does. Usage in a
#       session started by another agent ("peer" turns, no human prompt) was
#       dropped and is now attributed to the latest prompt; tool_calls fill
#       prompt_id, session_id, ts and agent_name on conflict, so a live
#       subagent call gets the transcript's agentId (and the file-history
#       pass, which needs it, runs for live sessions); prompt text OTel stored
#       as "<REDACTED>" is replaced by the transcript's. Prompts adopt their
#       session's project, so one session reached through two spellings of
#       its cwd is no longer split across two projects. Migrations now run
#       one locked transaction per step.
#  11 - what CLIs up to 2.1.334 record that this schema had no place for.
#       api_requests gains web_search_requests (server_tool_requests sums
#       searches with fetches, and only searches carry a fee), requested_model,
#       advisor_model, thinking_ms, iterations, shape_hash (the CLI's hash of
#       the request's cacheable shape), parent_agent_id and the attribution
#       columns skill / plugin / mcp_server / mcp_tool. sessions gains
#       custom_title (/rename), ai_title, account_uuid, org_uuid,
#       parent_session_id + derived_via (fork / compact lineage),
#       session_kind and ccr_session_id. agents gains duration_ms, tool_uses
#       and total_tokens; tool_calls gains request_id (the request that asked
#       for the call). New tables cli_cost (the transcript's cost-state
#       record: the CLI's own measured session total) and pr_links. Worktree
#       sessions are folded into their repository's project in place, and
#       ingest_state is cleared so a re-parse fills the new columns.
#  12 - third-party models behind a gateway. api_requests gains upstream (the
#       host that served the request, the transcript's message.provider), and
#       provider is set to "openrouter" for every request with an OpenRouter
#       generation id and "gateway" for any other vendor/model id. New table
#       request_charges holds what OpenRouter says it charged (openrouter.py
#       charges). cost_usd is untouched: for these models it is Claude Code's
#       fallback figure, and billed_requests is what replaces it when read.
#       Clears ingest_state so a re-parse fills upstream.
# ---------------------------------------------------------------------------
SCHEMA_VERSION = 12

SCHEMA = """
CREATE TABLE IF NOT EXISTS prompts (
    prompt_id     TEXT PRIMARY KEY,
    session_id    TEXT,
    project       TEXT,
    ts            TEXT,
    text          TEXT DEFAULT '',
    source        TEXT,
    injected      INTEGER DEFAULT 0,
    canonical_id  TEXT,
    kind          TEXT
);
CREATE TABLE IF NOT EXISTS api_requests (
    request_id        TEXT PRIMARY KEY,
    prompt_id         TEXT,
    session_id        TEXT,
    ts                TEXT,
    model             TEXT,
    input_tokens      INTEGER DEFAULT 0,
    output_tokens     INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_create_tokens INTEGER DEFAULT 0,
    cache_5m_tokens   INTEGER DEFAULT 0,
    cache_1h_tokens   INTEGER DEFAULT 0,
    cost_usd          REAL,
    duration_ms       INTEGER,
    query_source      TEXT,
    agent_name        TEXT,
    source            TEXT,
    model_raw         TEXT,
    provider          TEXT,
    effort            TEXT,
    speed             TEXT,
    thinking_tokens   INTEGER,
    stop_reason       TEXT,
    server_tool_requests INTEGER,
    service_tier      TEXT,
    inference_geo     TEXT,
    context_tokens    INTEGER,
    cost_basis        TEXT,
    error             TEXT,
    web_search_requests INTEGER,
    requested_model   TEXT,
    advisor_model     TEXT,
    thinking_ms       INTEGER,
    iterations        INTEGER,
    shape_hash        TEXT,
    parent_agent_id   TEXT,
    skill             TEXT,
    plugin            TEXT,
    mcp_server        TEXT,
    mcp_tool          TEXT,
    upstream          TEXT
);
CREATE TABLE IF NOT EXISTS tool_calls (
    tool_use_id TEXT PRIMARY KEY,
    prompt_id   TEXT,
    session_id  TEXT,
    ts          TEXT,
    tool_name   TEXT,
    agent_name  TEXT,
    source      TEXT,
    detail      TEXT,
    input_bytes  INTEGER,
    result_bytes INTEGER,
    is_error     INTEGER,
    duration_ms  INTEGER,
    error_type   TEXT,
    request_id   TEXT
);
CREATE TABLE IF NOT EXISTS edits (
    tool_use_id  TEXT PRIMARY KEY,
    prompt_id    TEXT,
    session_id   TEXT,
    ts           TEXT,
    file_path    TEXT,
    kind         TEXT,
    lines_added  INTEGER DEFAULT 0,
    lines_removed INTEGER DEFAULT 0,
    chars_added  INTEGER DEFAULT 0,
    agent_name   TEXT,
    source       TEXT
);
CREATE INDEX IF NOT EXISTS idx_edit_prompt ON edits(prompt_id);
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    project      TEXT,
    cwd          TEXT,
    source_label TEXT DEFAULT '',
    title        TEXT,
    git_branch      TEXT,
    cli_version     TEXT,
    entrypoint      TEXT,
    permission_mode TEXT,
    transcript_path TEXT,
    first_ts        TEXT,
    last_ts         TEXT,
    custom_title    TEXT,
    ai_title        TEXT,
    account_uuid    TEXT,
    org_uuid        TEXT,
    parent_session_id TEXT,
    derived_via     TEXT,
    session_kind    TEXT,
    ccr_session_id  TEXT
);
-- One row per subagent launch. `agent_id` is the CLI's agentId, which is also
-- what api_requests.agent_name / tool_calls.agent_name carry for work done in
-- <session>/subagents/agent-<agentId>.jsonl, so the two join directly.
CREATE TABLE IF NOT EXISTS agents (
    agent_id       TEXT PRIMARY KEY,
    session_id     TEXT,
    prompt_id      TEXT,
    ts             TEXT,
    subagent_type  TEXT,
    requested_model TEXT,
    resolved_model TEXT,
    description    TEXT,
    tool_use_id    TEXT,
    source         TEXT,
    duration_ms    INTEGER,
    tool_uses      INTEGER,
    total_tokens   INTEGER
);
-- Things that happened to a session rather than to one request: how much
-- context was in play, when it was compacted, and when the model, effort or
-- speed changed under it. `value` is kind-specific (tokens for "context").
CREATE TABLE IF NOT EXISTS session_events (
    id         INTEGER PRIMARY KEY,
    session_id TEXT,
    prompt_id  TEXT,
    ts         TEXT,
    kind       TEXT,
    detail     TEXT,
    value      INTEGER
);
-- Re-ingesting a transcript must not multiply its events, and the table has
-- no natural key, so identity is the whole tuple. Every column is COALESCEd:
-- SQLite treats NULLs as distinct in a UNIQUE index, so a bare column here
-- would let an event with no timestamp - a compaction summary entry carries
-- none - be re-inserted on every re-parse until the session claimed hundreds
-- of compactions.
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_uniq
    ON session_events(COALESCE(session_id,''), COALESCE(ts,''),
                      COALESCE(kind,''), COALESCE(detail,''),
                      COALESCE(value,-1));
CREATE INDEX IF NOT EXISTS idx_events_session ON session_events(session_id, ts);
-- Cost a CLI reported for a whole session, with the number of runs it covers.
-- Only trusted when `runs` matches the prompts actually seen for that session;
-- a partial record would silently under-report. See build_dashboard.collect().
CREATE TABLE IF NOT EXISTS run_cost (
    session_id TEXT PRIMARY KEY,
    cost_usd   REAL,
    runs       INTEGER,
    source     TEXT
);
-- The transcript's `cost-state` record: Claude Code's own running total for a
-- session, at the rates it bills (list, or a managed modelPricing). It is a
-- measurement of the session, not of any prompt, and it covers models this
-- project cannot price (gateway models), so it is kept whole rather than
-- spread over rows. model_usage is the record's per-model JSON as written.
-- A later record replaces an earlier one only when it is at least as large:
-- the total only grows within a session.
CREATE TABLE IF NOT EXISTS cli_cost (
    session_id    TEXT PRIMARY KEY,
    cost_usd      REAL,
    model_usage   TEXT,
    api_ms        INTEGER,
    tool_ms       INTEGER,
    wall_ms       INTEGER,
    lines_added   INTEGER,
    lines_removed INTEGER,
    has_unknown   INTEGER,
    start_ms      INTEGER,
    source        TEXT
);
-- Pull requests a session opened or worked on (the transcript's pr-link).
CREATE TABLE IF NOT EXISTS pr_links (
    session_id TEXT,
    url        TEXT,
    number     INTEGER,
    repo       TEXT,
    ts         TEXT,
    PRIMARY KEY (session_id, url)
);
-- What a gateway says one request really cost, fetched by its own id
-- (openrouter.py charges). `missing` counts the times it had no record of it.
CREATE TABLE IF NOT EXISTS request_charges (
    request_id TEXT PRIMARY KEY,
    cost_usd   REAL,
    upstream   TEXT,
    fetched_at TEXT,
    missing    INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS remote_state (
    host         TEXT PRIMARY KEY,
    last_fetch   REAL,
    last_error   TEXT,
    fail_count   INTEGER DEFAULT 0,
    next_attempt REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ingest_state (
    path  TEXT PRIMARY KEY,
    size  INTEGER,
    mtime REAL
);
CREATE INDEX IF NOT EXISTS idx_req_prompt ON api_requests(prompt_id);
CREATE INDEX IF NOT EXISTS idx_tool_prompt ON tool_calls(prompt_id);
CREATE INDEX IF NOT EXISTS idx_prompt_ts ON prompts(ts);
CREATE INDEX IF NOT EXISTS idx_req_session ON api_requests(session_id);
CREATE INDEX IF NOT EXISTS idx_req_ts ON api_requests(ts);
-- Both of these cover a (session_id, ts) walk that was reaching the table
-- through a scan and a temp B-tree sort. cache_scan() takes tool_calls in
-- session/ts order on every rebuild, and tool_calls grows faster than any
-- other table here; the receiver's canonical_for_session() takes prompts the
-- same way once per injected event, on the live path, inside the write lock.
CREATE INDEX IF NOT EXISTS idx_tool_session ON tool_calls(session_id, ts);
CREATE INDEX IF NOT EXISTS idx_prompts_session ON prompts(session_id, ts);
"""


def _apply_schema(con):
    """SCHEMA, one statement at a time, inside the caller's transaction.

    executescript() would be shorter, but it COMMITs before it starts. A
    migration calling it ended the transaction connect() opens around each
    step, so a failure after that point left the database half migrated with
    user_version still claiming the old version - and released the lock that
    keeps a second process from migrating the same file at the same time.
    """
    buf = ""
    for line in SCHEMA.splitlines(True):
        buf += line
        if sqlite3.complete_statement(buf):
            con.execute(buf)
            buf = ""


def _migrate_to_2(con):
    """tool_calls.detail + one-time re-parse to backfill skill/MCP names."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(tool_calls)")]
    if "detail" not in cols:
        con.execute("ALTER TABLE tool_calls ADD COLUMN detail TEXT")
    con.execute("DELETE FROM ingest_state")


def _migrate_to_3(con):
    """sessions.source_label + remote_state (multi-source ingest)."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)")]
    if "source_label" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN source_label TEXT DEFAULT ''")
    con.execute("""CREATE TABLE IF NOT EXISTS remote_state (
                       host       TEXT PRIMARY KEY,
                       last_fetch REAL,
                       last_error TEXT)""")


def _migrate_to_4(con):
    """remote_state gains failure backoff (fail_count + next_attempt)."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(remote_state)")]
    if "fail_count" not in cols:
        con.execute("ALTER TABLE remote_state ADD COLUMN fail_count INTEGER DEFAULT 0")
    if "next_attempt" not in cols:
        con.execute("ALTER TABLE remote_state ADD COLUMN next_attempt REAL DEFAULT 0")


def _migrate_to_5(con):
    """One-time re-parse so legacy transcripts are picked up (see changelog)."""
    con.execute("DELETE FROM ingest_state")


def _migrate_to_6(con):
    """sessions.title, run_cost, and an index on api_requests.session_id."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)")]
    if "title" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN title TEXT")
    con.execute("""CREATE TABLE IF NOT EXISTS run_cost (
                       session_id TEXT PRIMARY KEY,
                       cost_usd   REAL,
                       runs       INTEGER,
                       source     TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_req_session "
                "ON api_requests(session_id)")


def _migrate_to_7(con):
    """api_requests.provider / .model_raw, and normalise the ids already stored.

    Rewriting in place rather than re-parsing: api_requests rows from
    transcripts are insert-or-ignore, so a re-parse leaves an existing row's
    model untouched and Bedrock history would stay uncosted forever.
    """
    import pricing
    cols = [r[1] for r in con.execute("PRAGMA table_info(api_requests)")]
    if "model_raw" not in cols:
        con.execute("ALTER TABLE api_requests ADD COLUMN model_raw TEXT")
    if "provider" not in cols:
        con.execute("ALTER TABLE api_requests ADD COLUMN provider TEXT")
    seen = [r[0] for r in con.execute(
        "SELECT DISTINCT model FROM api_requests WHERE model IS NOT NULL")]
    # `model_raw IS NULL` is what makes each row convert exactly once. The
    # list above is taken up front, so when it holds both a Bedrock id and
    # the plain id that Bedrock id canonicalises to, the later UPDATE would
    # re-match the rows the earlier one had just rewritten - overwriting
    # their model_raw with the canonical id and their provider with
    # "anthropic", the only record that they went through Bedrock.
    for raw in seen:
        canon, provider = pricing.canonical_model(raw)
        if canon is None and provider is None:
            continue                      # "<synthetic>" and friends: leave be
        con.execute(
            """UPDATE api_requests SET model=?, model_raw=?, provider=?
               WHERE model=? AND model_raw IS NULL""",
            (canon or raw, raw, provider, raw))


_V8_COLUMNS = {
    "api_requests": [
        ("effort", "TEXT"), ("speed", "TEXT"), ("thinking_tokens", "INTEGER"),
        ("stop_reason", "TEXT"), ("server_tool_requests", "INTEGER"),
        ("service_tier", "TEXT"), ("inference_geo", "TEXT"),
        ("context_tokens", "INTEGER"), ("cost_basis", "TEXT"),
        ("error", "TEXT")],
    "tool_calls": [
        ("input_bytes", "INTEGER"), ("result_bytes", "INTEGER"),
        ("is_error", "INTEGER"), ("duration_ms", "INTEGER"),
        ("error_type", "TEXT")],
    "sessions": [
        ("git_branch", "TEXT"), ("cli_version", "TEXT"),
        ("entrypoint", "TEXT"), ("permission_mode", "TEXT"),
        ("transcript_path", "TEXT"), ("first_ts", "TEXT"),
        ("last_ts", "TEXT")],
    "prompts": [("kind", "TEXT")],
}


def _migrate_to_8(con):
    """Per-request effort/speed/context, tool sizes, agents and session events.

    The re-parse is the point of the release as much as the columns are: every
    new field is only in the transcripts, and the upsert rule that lands with
    it (a JSONL row may replace a JSONL row with no more output tokens) means
    a re-parse can finally correct rows written from a half-streamed request.
    """
    for table, columns in _V8_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    _apply_schema(con)                      # new tables + indexes
    # Fill context_tokens for history that will never be re-parsed (the
    # transcript is gone); rows that are re-parsed get the same answer.
    con.execute("""UPDATE api_requests SET context_tokens =
                     COALESCE(input_tokens,0) + COALESCE(cache_read_tokens,0)
                     + COALESCE(cache_create_tokens,0)
                   WHERE context_tokens IS NULL""")
    # Subagent work used to be labelled by its transcript's filename; the
    # agents table is keyed on the CLI's agentId, so drop the file prefix and
    # the two join without a rule to remember.
    for table in ("api_requests", "tool_calls", "edits"):
        con.execute(f"UPDATE {table} SET agent_name = substr(agent_name, 7) "
                    f"WHERE agent_name LIKE 'agent-%'")
    con.execute("DELETE FROM ingest_state")


def _migrate_to_9(con):
    """Undo two things live telemetry wrote over, and index two hot walks.

    Both repairs have to happen here rather than by re-parsing, for the same
    reason: the damage is a value, and every rule in this file that lets a
    transcript correct an OTel row only fills a NULL. Clearing the bad values
    is what turns them back into holes the next parse can fill.
    """
    _apply_schema(con)                      # new indexes
    # OTel stored 0/0 for the cache-TTL split before it learned to leave the
    # split alone. Zero is a measurement - COALESCE keeps it - so these rows
    # would have been billed at the unsplit 1h multiplier forever.
    con.execute("""UPDATE api_requests SET cache_5m_tokens = NULL,
                                           cache_1h_tokens = NULL
                   WHERE source = 'otel' AND cache_create_tokens > 0
                     AND COALESCE(cache_5m_tokens, 0) = 0
                     AND COALESCE(cache_1h_tokens, 0) = 0""")
    # An agent_name that does not join the agents table is a subagent type
    # written by OTel over the transcript's agentId. Clearing it lets the
    # re-parse below put the id back; the type is not lost, query_source
    # carries it. Rows whose transcript is gone keep a NULL, which is honest -
    # the type they held was never the thing this column means. That held
    # for api_requests at once; tool_calls ignored agent_name on conflict, so
    # its rows stayed NULL until v10 made the column fill and re-parsed.
    for table in ("api_requests", "tool_calls", "edits"):
        con.execute(f"""UPDATE {table} SET agent_name = NULL
                        WHERE source = 'otel' AND agent_name IS NOT NULL
                          AND agent_name NOT IN (SELECT agent_id FROM agents)""")
    con.execute("DELETE FROM ingest_state")


def _migrate_to_10(con):
    """Re-parse every transcript under rules that can complete what was missed.

    Nothing here rewrites a measurement, and the re-parse is safe for the
    reason every earlier one was: a transcript row can raise another
    transcript row but never lower it, it can only fill the holes in an OTel
    row, and the prompts, tool_calls and agents upserts fill rather than
    replace. The rows it touches gain what the old rules withheld - usage in
    peer-started sessions, a live tool call's agent id, prompt text OTel had
    redacted - and keep everything they already had.

    The project repair is done in place, because it is the one thing a
    re-parse cannot reach: prompts.project is first-writer-wins, so a prompt
    already filed under the other spelling of its session's cwd would keep it
    however often the transcript was read.
    """
    con.execute("""UPDATE prompts SET project =
                     (SELECT s.project FROM sessions s
                      WHERE s.session_id = prompts.session_id)
                   WHERE EXISTS (SELECT 1 FROM sessions s
                                 WHERE s.session_id = prompts.session_id
                                   AND s.project IS NOT NULL
                                   AND s.project IS NOT prompts.project)""")
    con.execute("DELETE FROM ingest_state")


# Where Claude Code puts a worktree session: <repo>/.claude/worktrees/<name>.
# The projects folder name encodes every non-alphanumeric as "-", so the
# marker in a stored project name is this.
WORKTREE_MARKER = "--claude-worktrees-"

_V11_COLUMNS = {
    "api_requests": (
        ("web_search_requests", "INTEGER"), ("requested_model", "TEXT"),
        ("advisor_model", "TEXT"), ("thinking_ms", "INTEGER"),
        ("iterations", "INTEGER"), ("shape_hash", "TEXT"),
        ("parent_agent_id", "TEXT"), ("skill", "TEXT"), ("plugin", "TEXT"),
        ("mcp_server", "TEXT"), ("mcp_tool", "TEXT")),
    "sessions": (
        ("custom_title", "TEXT"), ("ai_title", "TEXT"),
        ("account_uuid", "TEXT"), ("org_uuid", "TEXT"),
        ("parent_session_id", "TEXT"), ("derived_via", "TEXT"),
        ("session_kind", "TEXT"), ("ccr_session_id", "TEXT")),
    "agents": (
        ("duration_ms", "INTEGER"), ("tool_uses", "INTEGER"),
        ("total_tokens", "INTEGER")),
    "tool_calls": (("request_id", "TEXT"),),
}


def _migrate_to_11(con):
    """New columns and tables for CLI 2.1.334, worktrees folded, re-parse.

    cli_cost and pr_links already exist by now: _prepare() runs SCHEMA (all
    CREATE ... IF NOT EXISTS) before any migration. The columns have to be
    added by hand, because CREATE TABLE IF NOT EXISTS leaves an existing
    table's columns alone.

    The worktree repair is in place for the reason v10's project repair was:
    prompts.project and sessions.project are first-writer-wins, so a re-parse
    would leave every worktree session filed under its own project.
    """
    for table, cols in _V11_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, kind in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    for table in ("prompts", "sessions"):
        con.execute(
            f"UPDATE {table} SET project = substr(project, 1, "
            f"instr(project, ?) - 1) WHERE instr(project, ?) > 1",
            (WORKTREE_MARKER, WORKTREE_MARKER))
    con.execute("DELETE FROM ingest_state")


def _migrate_to_12(con):
    """api_requests.upstream, and the route of every gateway request.

    provider is corrected in place because an OTel row wins every conflict: a
    re-parse could never change it. request_charges already exists (_prepare).
    """
    import pricing
    have = {r[1] for r in con.execute("PRAGMA table_info(api_requests)")}
    if "upstream" not in have:
        con.execute("ALTER TABLE api_requests ADD COLUMN upstream TEXT")
    for raw, is_or in con.execute(
            "SELECT DISTINCT COALESCE(model_raw, model), "
            "substr(request_id, 1, 4) = 'gen-' FROM api_requests "
            "WHERE substr(request_id, 1, 4) = 'gen-' "
            "OR instr(COALESCE(model_raw, model), '/') > 0").fetchall():
        canon, provider = pricing.request_identity(raw, "gen-" if is_or else "")
        if provider not in pricing.GATEWAY_PROVIDERS:
            continue            # a Bedrock ARN has a "/" too: not ours to touch
        # A contracted rate only ever covered models the organisation listed.
        if pricing.is_gateway_model(raw):
            con.execute("UPDATE api_requests SET cost_basis = NULL "
                        "WHERE COALESCE(model_raw, model) = ?", (raw,))
        con.execute(
            "UPDATE api_requests SET model = ?, model_raw = ?, provider = ? "
            "WHERE COALESCE(model_raw, model) = ? "
            "AND (substr(request_id, 1, 4) = 'gen-') = ?",
            (canon or raw, raw, provider, raw, is_or))
    con.execute("DELETE FROM ingest_state")


MIGRATIONS = {2: _migrate_to_2, 3: _migrate_to_3, 4: _migrate_to_4,
              5: _migrate_to_5, 6: _migrate_to_6, 7: _migrate_to_7,
              8: _migrate_to_8, 9: _migrate_to_9, 10: _migrate_to_10,
              11: _migrate_to_11, 12: _migrate_to_12}

# A request that went through a gateway, for a WHERE on api_requests. The id
# and model tests cover a row written with no route worked out, by a receiver
# still running the code from before v12.
GATEWAY_SQL = ("(COALESCE(provider, '') IN ('openrouter', 'gateway')"
               " OR substr(request_id, 1, 4) = 'gen-'"
               " OR is_vendor_model(model))")

# api_requests as money should be read. Everything that adds up cost selects
# from this and not from the table, so one place decides what a cost is:
#
#   - a gateway's own charge for the request, when it has been fetched;
#   - for another vendor's model, gateway_cost(): Claude Code has no rate for
#     it and reports a fallback Opus figure, which is nobody's price
#     (unless the row was stamped "contracted": then it did have a rate);
#   - otherwise Claude Code's figure, or NULL for the reader to estimate.
#
# cost_est is 1 where cost_usd is an estimate (or NULL), 0 where somebody
# measured it; charged is 1 only for the gateway's own figure. long_prompt is the request's price tier: with the model, it is
# what a GROUP BY needs to keep differently priced requests apart. cli_usd is
# Claude Code's figure, whatever it was worth.
_BILLED_VIEW = """CREATE TEMP VIEW IF NOT EXISTS billed_requests AS
SELECT request_id, prompt_id, session_id, ts, model, input_tokens,
       output_tokens, cache_read_tokens, cache_create_tokens, cache_5m_tokens,
       cache_1h_tokens, query_source, agent_name, model_raw,
       {provider} AS provider, effort,
       speed, thinking_tokens, stop_reason, server_tool_requests,
       inference_geo, context_tokens, error, web_search_requests, skill,
       plugin, mcp_server,
       COALESCE({charge_upstream}, upstream) AS upstream,
       cost_usd AS cli_usd,
       CASE WHEN {charged} THEN {charge}
            WHEN {ours} THEN gateway_cost(
                model, {provider}, ts, COALESCE(input_tokens, 0),
                COALESCE(output_tokens, 0), COALESCE(cache_read_tokens, 0),
                COALESCE(cache_create_tokens, 0), COALESCE(cache_5m_tokens, 0),
                COALESCE(cache_1h_tokens, 0), web_search_requests)
            ELSE cost_usd END AS cost_usd,
       CASE WHEN {charged} THEN 0
            WHEN {ours} THEN 1
            ELSE cost_usd IS NULL END AS cost_est,
       {charged} AS charged,
       CASE WHEN is_vendor_model(model)
            THEN gateway_tier(model, {provider}, ts, {prompt})
            ELSE {long} END AS long_prompt
  FROM main.api_requests"""


def _add_billing(con):
    """The pricing functions and the billed_requests view, per connection."""
    import pricing
    for name, nargs, fn in (("is_vendor_model", 1, pricing.is_vendor_model),
                            ("gateway_cost", 10, pricing.gateway_cost),
                            ("gateway_tier", 4, pricing.gateway_tier)):
        con.create_function(name, nargs, fn)
    charge, charge_upstream = (
        f"(SELECT c.{col} FROM main.request_charges c "
        "WHERE c.request_id = api_requests.request_id)"
        for col in ("cost_usd", "upstream"))
    # The generation id settles the route whatever the column says.
    is_or = "(substr(request_id, 1, 4) = 'gen-')"
    con.execute(_BILLED_VIEW.format(
        charge=charge, charge_upstream=f"CASE WHEN {is_or} THEN {charge_upstream} END",
        provider=f"(CASE WHEN {is_or} THEN 'openrouter' ELSE provider END)",
        ours=f"((is_vendor_model(model) AND COALESCE(cost_basis, '') <> "
             f"'contracted') OR ({is_or} AND cost_usd IS NULL))",
        charged=f"({is_or} AND {charge} IS NOT NULL)",
        prompt="(COALESCE(input_tokens, 0) + COALESCE(cache_read_tokens, 0)"
               " + COALESCE(cache_create_tokens, 0))",
        long=pricing.LONG_PROMPT_SQL))


def project_from_folder(name):
    """The project a projects-folder name belongs to, worktrees folded in.

    `C--src-app--claude-worktrees-fix-x` is a worktree of `C--src-app`, and
    its usage is that repository's. A name with no worktree marker (or one
    that is nothing but the marker) comes back unchanged.
    """
    if not name:
        return name
    at = name.find(WORKTREE_MARKER)
    return name[:at] if at > 0 else name


def connect(path=DB_PATH, cross_thread=False):
    # cross_thread=True is safe only when the caller serializes all access
    # (the receiver guards every use with a lock).
    con = sqlite3.connect(path, timeout=30, check_same_thread=not cross_thread)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    # The default page cache is 2MB (cache_size=-2000) and mmap is off - fine
    # for a small database, but collect() makes 4-5 full passes over
    # api_requests/tool_calls/prompts/edits/session_events on every rebuild,
    # the receiver triggers a rebuild up to once a minute, and the working set
    # here is already well past 10MB. 20MB of page cache keeps those repeat
    # scans from re-reading pages off disk every time; memory-mapping the file
    # lets SQLite read pages straight out of the OS cache instead of copying
    # them through its own, which matters most for exactly this read-heavy,
    # rarely-written workload.
    con.execute("PRAGMA cache_size=-20000")
    # mmap_size is a request, not a guarantee: SQLite silently uses less (or
    # none) when the platform can't back it - a 32-bit build, a filesystem
    # that doesn't support mmap, WSL's view of a Windows drive - and that is
    # fine to ignore. What isn't fine is a platform where even naming the
    # pragma raises, so the attempt is wrapped rather than left to break
    # connect() on whatever machine that turns out to be.
    try:
        con.execute("PRAGMA mmap_size=268435456")
    except sqlite3.Error:
        pass
    # Any failure from here on closes the connection before it propagates.
    # A migration that raised used to leave the file open, which on Windows
    # locks it (and blocks rmtree of a test's directory) until the process
    # exits.
    try:
        _prepare(con, path)
        _add_billing(con)
    except BaseException:
        try:
            con.rollback()
        finally:
            con.close()
        raise
    return con


def _schema_version(con):
    version = con.execute("PRAGMA user_version").fetchone()[0]
    return version or 1  # 0 = a database from before version tracking


def _prepare(con, path):
    """Create a fresh database current, or migrate an old one up to date."""
    fresh = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prompts'"
    ).fetchone() is None
    con.executescript(SCHEMA)
    if fresh:
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.commit()
        return
    version = _schema_version(con)
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"metrics.db is schema v{version} but this code only knows "
            f"v{SCHEMA_VERSION} - update the project before running.")
    # One write transaction per step, with the version read again inside it.
    # The receiver and an ingest run started together would otherwise both
    # see the old version and both run the step, and not every step survives
    # running twice. BEGIN IMMEDIATE takes the write lock up front, so the
    # second process waits and then finds the step already done. Each step is
    # atomic too: if it raises, the rollback leaves the database at exactly
    # the version user_version claims.
    while version < SCHEMA_VERSION:
        con.execute("BEGIN IMMEDIATE")
        version = _schema_version(con)
        if version >= SCHEMA_VERSION:
            con.commit()
            break
        version += 1
        MIGRATIONS[version](con)
        con.execute(f"PRAGMA user_version = {version}")
        con.commit()
        # Name the file: the tests and any --db run migrate copies, and a
        # message that always says "metrics.db" reads as if the real one had
        # just been rewritten.
        print(f"{os.path.basename(path)} migrated to schema v{version}")


PROMPT_COLS = ("prompt_id", "session_id", "project", "ts", "text", "source",
               "injected", "canonical_id", "kind")

# What the CLI's telemetry sends as the `prompt` attribute when
# OTEL_LOG_USER_PROMPTS is off: this literal string, not an empty one. It is a
# placeholder rather than text, so the upsert treats it as a hole exactly as
# it treats ''. Otherwise the receiver, which writes a prompt seconds after it
# is typed, pinned the placeholder in place and the transcript's real text,
# read later, could never replace it.
REDACTED_PROMPT = "<REDACTED>"

PROMPT_SQL = f"""INSERT INTO prompts (prompt_id, session_id, project, ts, text, source, injected, canonical_id, kind)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(prompt_id) DO UPDATE SET
             session_id   = COALESCE(prompts.session_id, excluded.session_id),
             project      = COALESCE(prompts.project, excluded.project),
             ts           = COALESCE(prompts.ts, excluded.ts),
             text         = CASE
               WHEN COALESCE(prompts.text, '') IN ('', '{REDACTED_PROMPT}')
                    AND COALESCE(excluded.text, '') <> ''
               THEN excluded.text ELSE prompts.text END,
             injected     = MAX(prompts.injected, excluded.injected),
             canonical_id = COALESCE(prompts.canonical_id, excluded.canonical_id),
             kind         = COALESCE(excluded.kind, prompts.kind)
        """


def _pad(row, width):
    """A caller's tuple widened to `width` with NULLs.

    Columns are only ever appended, so a tuple built against an older column
    list stays valid; the receiver and any out-of-tree caller keep working
    across a schema bump instead of raising a binding error.
    """
    if type(row) is tuple and len(row) == width:
        return row
    row = tuple(row)
    if len(row) == width:
        return row
    if len(row) > width:
        raise ValueError(f"row has {len(row)} values, expected at most {width}")
    return row + (None,) * (width - len(row))


def upsert_prompt(con, prompt_id, session_id=None, project=None, ts=None,
                  text="", source=None, injected=0, canonical_id=None,
                  kind=None):
    con.execute(
        PROMPT_SQL,
        (prompt_id, session_id, project, ts, text, source, injected,
         canonical_id, kind),
    )


def upsert_prompts(con, rows):
    """Batch of PROMPT_SQL parameter tuples, applied in order."""
    con.executemany(PROMPT_SQL, (_pad(r, len(PROMPT_COLS)) for r in rows))


# Column order used by every api_requests write. The two statements below are
# built once at import instead of being re-assembled (four string joins) on
# every row: the transcript ingester writes tens of thousands per run.
#
# New columns are appended, never inserted: a caller that builds a positional
# tuple against an older column list is padded rather than broken.
REQUEST_COLS = ("request_id", "prompt_id", "session_id", "ts", "model",
                "input_tokens", "output_tokens", "cache_read_tokens",
                "cache_create_tokens", "cache_5m_tokens", "cache_1h_tokens",
                "cost_usd", "duration_ms", "query_source", "agent_name",
                "model_raw", "provider",
                # v8
                "effort", "speed", "thinking_tokens", "stop_reason",
                "server_tool_requests", "service_tier", "inference_geo",
                "context_tokens", "cost_basis", "error",
                # v11
                "web_search_requests", "requested_model", "advisor_model",
                "thinking_ms", "iterations", "shape_hash", "parent_agent_id",
                "skill", "plugin", "mcp_server", "mcp_tool",
                # v12
                "upstream")
_REQ_PLACEHOLDERS = ",".join("?" * len(REQUEST_COLS))
_REQ_NAMES = ",".join(REQUEST_COLS)
_CTX_IDX = REQUEST_COLS.index("context_tokens")
_TOKEN_IDX = (REQUEST_COLS.index("input_tokens"),
              REQUEST_COLS.index("cache_read_tokens"),
              REQUEST_COLS.index("cache_create_tokens"))

# Columns an OTel event may not carry. It has one cache-write total and no
# TTL split, and it knows nothing of thinking tokens, stop reasons, server
# tool use, service tier or inference geo - all of which only the transcript
# records. Overwriting them with NULL when a live row lands on top of a
# transcript row would, for the cache split, silently bill the whole write at
# the 1h rate; so these fill rather than replace, and everything else still
# takes the OTel value (it carries the CLI's own cost).
#
# effort and speed are here for the same reason even though the receiver does
# read both: it reads them from event attributes that are simply absent on
# some events, and `attrs.get` then hands over None. A transcript records
# them for every request, so replacing rather than filling turned a measured
# "high"/"fast" into an unknown as soon as live telemetry caught up with it.
# agent_name is the same bargain read from the other side. Both sources write
# it, but they write different things: a transcript writes the CLI's agentId,
# which is what joins the agents table, and OTel's `agent.name` is the subagent
# *type*. Replacing therefore turned 36 distinct ids into 3 type names and cost
# every span, model and description the join would have supplied. The receiver
# no longer sends the type at all - query_source already carries it as
# `agent:builtin:<type>` - and filling rather than replacing means that even if
# it did, the id would survive it.
#
# The v11 columns are all here. Most only a transcript records. The four
# attribution columns and parent_agent_id are sent by OTel too, but only when
# OTEL_LOG_TOOL_DETAILS is on (and from CLI 2.1.273 / 2.1.310), so an event
# without them is the ordinary case and must not erase a transcript's value.
OTEL_FILLS_ONLY = frozenset({
    "cache_5m_tokens", "cache_1h_tokens", "thinking_tokens", "stop_reason",
    "server_tool_requests", "service_tier", "inference_geo",
    "effort", "speed", "agent_name",
    "web_search_requests", "requested_model", "advisor_model", "thinking_ms",
    "iterations", "shape_hash", "parent_agent_id",
    "skill", "plugin", "mcp_server", "mcp_tool", "upstream"})


def _otel_assignment(col):
    if col in OTEL_FILLS_ONLY:
        return f"{col}=COALESCE(excluded.{col},api_requests.{col})"
    return f"{col}=excluded.{col}"


REQUEST_SQL_OTEL = (
    f"INSERT INTO api_requests ({_REQ_NAMES}, source)\n"
    f"VALUES ({_REQ_PLACEHOLDERS}, 'otel')\n"
    "ON CONFLICT(request_id) DO UPDATE SET "
    + ",".join(_otel_assignment(c) for c in REQUEST_COLS[1:])
    + ", source='otel'")

# Transcript rows may correct each other but never an OTel row, and only
# upwards: one API request is written to the transcript once per content block
# and the last block carries the final usage, so the row with the most output
# tokens is the complete one. Without the guard, re-parsing a file whose first
# chunk was captured live would overwrite the full figures with a stub.
REQUEST_SQL_JSONL = (
    f"INSERT INTO api_requests ({_REQ_NAMES}, source)\n"
    f"VALUES ({_REQ_PLACEHOLDERS}, 'jsonl')\n"
    "ON CONFLICT(request_id) DO UPDATE SET "
    + ",".join(f"{c}=excluded.{c}" for c in REQUEST_COLS[1:])
    + "\nWHERE api_requests.source='jsonl'"
      " AND excluded.output_tokens >= api_requests.output_tokens")

# The mirror of OTEL_FILLS_ONLY, and the second half of the same bargain. An
# OTel row wins every conflict because it carries the CLI's own cost - but a
# NULL is not a conflict. For the columns only a transcript records, an OTel
# row that arrived without them left a hole nothing could ever fill, because
# the guard above stops a transcript write at any row marked 'otel'.
#
# That is the ordinary order in live mode: the receiver writes a request
# seconds after it happens and the ingest reads the transcript later, so
# making OTel fill rather than replace only helps when the transcript is read
# first. This fills the holes and nothing else - COALESCE keeps every value
# already there, so no measurement can move, and `source` stays 'otel'.
#
# It carries the same "raise, never lower" guard as REQUEST_SQL_JSONL, and for
# a sharper reason: COALESCE cements the first non-NULL value it is given, so a
# hole filled from a half-streamed content block stays filled with that value
# forever. Re-parsing - the repair this project relies on everywhere else -
# cannot move it afterwards. Only the block carrying the complete usage should
# be allowed to fill the hole.
REQUEST_SQL_JSONL_FILL = (
    f"INSERT INTO api_requests ({_REQ_NAMES}, source)\n"
    f"VALUES ({_REQ_PLACEHOLDERS}, 'jsonl')\n"
    "ON CONFLICT(request_id) DO UPDATE SET "
    + ",".join(f"{c}=COALESCE(api_requests.{c},excluded.{c})"
               for c in sorted(OTEL_FILLS_ONLY))
    + "\nWHERE api_requests.source='otel'"
      " AND excluded.output_tokens >= api_requests.output_tokens")


def _with_context(vals):
    """context_tokens, computed at insert when the caller did not supply it."""
    if vals[_CTX_IDX] is None:
        vals[_CTX_IDX] = sum((vals[i] or 0) for i in _TOKEN_IDX)
    return vals


def upsert_request(con, row, source):
    """One api_requests row from a dict of column names. OTel wins conflicts.

    Unknown-to-the-caller columns default to NULL, so a producer written
    against an older schema keeps working.
    """
    vals = _with_context([row.get(c) for c in REQUEST_COLS])
    if source == "otel":
        con.execute(REQUEST_SQL_OTEL, vals)
        return
    con.execute(REQUEST_SQL_JSONL, vals)
    con.execute(REQUEST_SQL_JSONL_FILL, vals)


def insert_requests_jsonl(con, rows):
    """Batch of REQUEST_COLS-ordered tuples (or dicts) from transcripts.

    The ingester already hands over full-width tuples with context_tokens
    filled, and it hands over tens of thousands per run, so that case passes
    straight through; only a short tuple or a dict pays for normalisation.
    """
    width = len(REQUEST_COLS)

    def prepared():
        for row in rows:
            if type(row) is tuple and len(row) == width \
                    and row[_CTX_IDX] is not None:
                yield row
            elif isinstance(row, dict):
                yield _with_context([row.get(c) for c in REQUEST_COLS])
            else:
                yield _with_context(list(_pad(row, width)))

    con.executemany(REQUEST_SQL_JSONL, prepared())
    # Second pass so an OTel row missing a transcript-only column can still
    # be completed; it touches only rows already marked 'otel'. prepared() is
    # a generator, so it has to be rebuilt rather than reused.
    con.executemany(REQUEST_SQL_JSONL_FILL, prepared())


TOOL_CALL_COLS = ("tool_use_id", "prompt_id", "session_id", "ts", "tool_name",
                  "agent_name", "source", "detail",
                  # v8
                  "input_bytes", "result_bytes", "is_error", "duration_ms",
                  "error_type",
                  # v11: the API request whose response asked for this call.
                  # OTel's tool_result carries it from CLI 2.1.310; in a
                  # transcript it is the requestId of the entry holding the
                  # tool_use block.
                  "request_id")

# The two sources know different halves of a tool call: the transcript has the
# input and result bytes and the specific name, OTel has the duration and the
# error type. Neither is ever authoritative over the other, so each write fills
# NULLs and leaves everything already known alone.
#
# That includes the identifying columns. The receiver writes a tool call
# seconds after it runs, with no agent_name (OTel's is the subagent type, not
# what the column means), and the transcript, read later, is the only source
# of the agentId. Leaving these out of the update meant a live subagent call
# never got one - and the file-history pass, which finds subagent edit calls
# by agent_name, never ran for a live session at all.
TOOL_CALL_SQL = """INSERT INTO tool_calls
           (tool_use_id, prompt_id, session_id, ts, tool_name, agent_name, source, detail,
            input_bytes, result_bytes, is_error, duration_ms, error_type,
            request_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(tool_use_id) DO UPDATE SET
             prompt_id    = COALESCE(tool_calls.prompt_id, excluded.prompt_id),
             session_id   = COALESCE(tool_calls.session_id, excluded.session_id),
             ts           = COALESCE(tool_calls.ts, excluded.ts),
             agent_name   = COALESCE(tool_calls.agent_name, excluded.agent_name),
             tool_name = CASE
               WHEN tool_calls.tool_name = 'mcp_tool'
                    AND excluded.tool_name LIKE 'mcp__%'
               THEN excluded.tool_name ELSE tool_calls.tool_name END,
             detail       = COALESCE(tool_calls.detail, excluded.detail),
             input_bytes  = COALESCE(tool_calls.input_bytes, excluded.input_bytes),
             result_bytes = COALESCE(tool_calls.result_bytes, excluded.result_bytes),
             is_error     = COALESCE(tool_calls.is_error, excluded.is_error),
             duration_ms  = COALESCE(tool_calls.duration_ms, excluded.duration_ms),
             error_type   = COALESCE(tool_calls.error_type, excluded.error_type),
             request_id   = COALESCE(tool_calls.request_id, excluded.request_id)"""


def insert_tool_call(con, tool_use_id, prompt_id, session_id, ts, tool_name,
                     agent_name, source, detail=None, input_bytes=None,
                     result_bytes=None, is_error=None, duration_ms=None,
                     error_type=None, request_id=None):
    # OTel tool_result events name MCP calls generically ('mcp_tool') and know
    # nothing of skill names; the transcript carries the specifics. On conflict,
    # let a specific name upgrade the generic one and fill missing fields.
    con.execute(
        TOOL_CALL_SQL,
        (tool_use_id, prompt_id, session_id, ts, tool_name, agent_name, source,
         detail, input_bytes, result_bytes, is_error, duration_ms, error_type,
         request_id),
    )


def insert_tool_calls(con, rows):
    """Batch of TOOL_CALL_SQL parameter tuples, applied in order."""
    width = len(TOOL_CALL_COLS)
    con.executemany(TOOL_CALL_SQL, (_pad(r, width) for r in rows))


AGENT_SQL = """INSERT INTO agents
           (agent_id, session_id, prompt_id, ts, subagent_type,
            requested_model, resolved_model, description, tool_use_id, source,
            duration_ms, tool_uses, total_tokens)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(agent_id) DO UPDATE SET
             session_id      = COALESCE(agents.session_id, excluded.session_id),
             prompt_id       = COALESCE(agents.prompt_id, excluded.prompt_id),
             ts              = COALESCE(agents.ts, excluded.ts),
             subagent_type   = COALESCE(agents.subagent_type, excluded.subagent_type),
             requested_model = COALESCE(agents.requested_model, excluded.requested_model),
             resolved_model  = COALESCE(agents.resolved_model, excluded.resolved_model),
             description     = COALESCE(agents.description, excluded.description),
             tool_use_id     = COALESCE(agents.tool_use_id, excluded.tool_use_id),
             duration_ms     = COALESCE(agents.duration_ms, excluded.duration_ms),
             tool_uses       = COALESCE(agents.tool_uses, excluded.tool_uses),
             total_tokens    = COALESCE(agents.total_tokens, excluded.total_tokens)"""

AGENT_COLS = ("agent_id", "session_id", "prompt_id", "ts", "subagent_type",
              "requested_model", "resolved_model", "description",
              "tool_use_id", "source", "duration_ms", "tool_uses",
              "total_tokens")


def upsert_agent(con, agent_id, session_id=None, prompt_id=None, ts=None,
                 subagent_type=None, requested_model=None, resolved_model=None,
                 description=None, tool_use_id=None, source="jsonl",
                 duration_ms=None, tool_uses=None, total_tokens=None):
    """One subagent launch. The launch and its result are two transcript
    entries and the subagent's own file is a third, so every write fills gaps
    rather than replacing what an earlier one already established."""
    con.execute(AGENT_SQL, (agent_id, session_id, prompt_id, ts, subagent_type,
                            requested_model, resolved_model, description,
                            tool_use_id, source, duration_ms, tool_uses,
                            total_tokens))


def upsert_agents(con, rows):
    """Batch of AGENT_SQL parameter tuples."""
    width = len(AGENT_COLS)
    con.executemany(AGENT_SQL, (_pad(r, width) for r in rows))


# session_events has no natural key, so re-ingesting a transcript would
# otherwise multiply its events; idx_events_uniq makes the whole tuple the
# identity and this insert is a no-op on the second pass.
EVENT_SQL = """INSERT OR IGNORE INTO session_events
           (session_id, prompt_id, ts, kind, detail, value)
           VALUES (?,?,?,?,?,?)"""

EVENT_COLS = ("session_id", "prompt_id", "ts", "kind", "detail", "value")


def insert_event(con, session_id, ts, kind, prompt_id=None, detail=None,
                 value=None):
    con.execute(EVENT_SQL, (session_id, prompt_id, ts, kind, detail, value))


def insert_events(con, rows):
    """Batch of EVENT_SQL parameter tuples (session_id, prompt_id, ts, kind,
    detail, value)."""
    width = len(EVENT_COLS)
    con.executemany(EVENT_SQL, (_pad(r, width) for r in rows))


EDIT_SQL = """INSERT OR IGNORE INTO edits
           (tool_use_id, prompt_id, session_id, ts, file_path, kind,
            lines_added, lines_removed, chars_added, agent_name, source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)"""


def insert_edit(con, tool_use_id, prompt_id, session_id, ts, file_path, kind,
                lines_added, lines_removed, chars_added, agent_name, source):
    con.execute(
        EDIT_SQL,
        (tool_use_id, prompt_id, session_id, ts, file_path, kind,
         lines_added, lines_removed, chars_added, agent_name, source),
    )


def insert_edits(con, rows):
    """Batch of EDIT_SQL parameter tuples."""
    con.executemany(EDIT_SQL, rows)


def set_session_title(con, session_id, title):
    """Name a session (Claude Desktop shows one; the CLI does not)."""
    con.execute(
        """INSERT INTO sessions (session_id, title) VALUES (?,?)
           ON CONFLICT(session_id) DO UPDATE SET title = excluded.title""",
        (session_id, title))


def set_run_cost(con, session_id, cost_usd, runs, source):
    """Record a CLI-reported cost covering `runs` completed runs."""
    con.execute(
        """INSERT INTO run_cost (session_id, cost_usd, runs, source)
           VALUES (?,?,?,?)
           ON CONFLICT(session_id) DO UPDATE SET
             cost_usd = excluded.cost_usd, runs = excluded.runs,
             source = excluded.source""",
        (session_id, cost_usd, runs, source))


# v11 session descriptors, each with how a second write treats the first.
# "last" = the newest value wins (a /rename, a regenerated title); "fill" =
# the first value known is kept (who owns a session, where it came from).
SESSION_V11 = (("custom_title", "last"), ("ai_title", "last"),
               ("account_uuid", "fill"), ("org_uuid", "fill"),
               ("parent_session_id", "fill"), ("derived_via", "fill"),
               ("session_kind", "fill"), ("ccr_session_id", "fill"))


def set_session_fields(con, session_id, **fields):
    """Set v11 session descriptors (SESSION_V11). None leaves a column alone."""
    rules = dict(SESSION_V11)
    unknown = set(fields) - set(rules)
    if unknown:
        raise ValueError("not a v11 session column: %s" % sorted(unknown))
    cols = [c for c, _ in SESSION_V11 if fields.get(c) is not None]
    if not cols:
        return
    sets = ",".join(
        f"{c}=excluded.{c}" if rules[c] == "last"
        else f"{c}=COALESCE(sessions.{c},excluded.{c})" for c in cols)
    con.execute(
        f"INSERT INTO sessions (session_id, {','.join(cols)}) "
        f"VALUES (?{',?' * len(cols)}) "
        f"ON CONFLICT(session_id) DO UPDATE SET {sets}",
        [session_id] + [fields[c] for c in cols])


CLI_COST_COLS = ("session_id", "cost_usd", "model_usage", "api_ms", "tool_ms",
                 "wall_ms", "lines_added", "lines_removed", "has_unknown",
                 "start_ms", "source")
CLI_COST_SQL = (
    f"INSERT INTO cli_cost ({','.join(CLI_COST_COLS)}) "
    f"VALUES ({','.join('?' * len(CLI_COST_COLS))}) "
    "ON CONFLICT(session_id) DO UPDATE SET "
    + ",".join(f"{c}=excluded.{c}" for c in CLI_COST_COLS[1:])
    + " WHERE excluded.cost_usd >= cli_cost.cost_usd")


def upsert_cli_cost(con, rows):
    """cost-state records, as CLI_COST_COLS tuples. Raise, never lower."""
    con.executemany(CLI_COST_SQL, (_pad(r, len(CLI_COST_COLS)) for r in rows))


PR_LINK_SQL = """INSERT OR IGNORE INTO pr_links (session_id, url, number, repo, ts)
                 VALUES (?,?,?,?,?)"""


def insert_pr_links(con, rows):
    """(session_id, url, number, repo, ts) tuples; a repeat is a no-op."""
    con.executemany(PR_LINK_SQL, (_pad(r, 5) for r in rows))


def upsert_session(con, session_id, project=None, cwd=None, source_label=None,
                   git_branch=None, cli_version=None, entrypoint=None,
                   permission_mode=None, transcript_path=None, first_ts=None,
                   last_ts=None):
    # source_label is authoritative on every write: it names the Claude
    # directory the transcript was just read from, so a session whose origin
    # is renamed (a host alias changed in ~/.ssh/config, a folder relabeled)
    # re-labels instead of keeping a stale prefix. NULL = caller doesn't know.
    #
    # The v8 descriptors follow "last seen wins" where the answer can change
    # during a session (branch, CLI version, permission mode) and MIN/MAX for
    # the timestamps, so a transcript ingested in two passes still reports the
    # full span.
    con.execute(
        """INSERT INTO sessions (session_id, project, cwd, source_label,
             git_branch, cli_version, entrypoint, permission_mode,
             transcript_path, first_ts, last_ts)
           VALUES (?,?,?,COALESCE(?,''),?,?,?,?,?,?,?)
           ON CONFLICT(session_id) DO UPDATE SET
             project      = COALESCE(sessions.project, excluded.project),
             cwd          = COALESCE(sessions.cwd, excluded.cwd),
             source_label = COALESCE(?, sessions.source_label),
             git_branch      = COALESCE(excluded.git_branch, sessions.git_branch),
             cli_version     = COALESCE(excluded.cli_version, sessions.cli_version),
             entrypoint      = COALESCE(excluded.entrypoint, sessions.entrypoint),
             permission_mode = COALESCE(excluded.permission_mode, sessions.permission_mode),
             transcript_path = COALESCE(excluded.transcript_path, sessions.transcript_path),
             first_ts = MIN(COALESCE(excluded.first_ts, sessions.first_ts),
                            COALESCE(sessions.first_ts, excluded.first_ts)),
             last_ts  = MAX(COALESCE(excluded.last_ts, sessions.last_ts),
                            COALESCE(sessions.last_ts, excluded.last_ts))""",
        (session_id, project, cwd, source_label, git_branch, cli_version,
         entrypoint, permission_mode, transcript_path, first_ts, last_ts,
         source_label),
    )


REMOTE_STATE_DEFAULT = {"last_fetch": 0.0, "last_error": None,
                        "fail_count": 0, "next_attempt": 0.0}


def get_remote_state(con, host):
    """Fetch bookkeeping for one host; defaults for a host never contacted."""
    row = con.execute(
        """SELECT last_fetch, last_error, fail_count, next_attempt
           FROM remote_state WHERE host=?""", (host,)).fetchone()
    if not row:
        return dict(REMOTE_STATE_DEFAULT)
    return {"last_fetch": row[0] or 0.0, "last_error": row[1],
            "fail_count": row[2] or 0, "next_attempt": row[3] or 0.0}


def all_remote_state(con):
    """Every host's bookkeeping, for `--remote-status`."""
    return [{"host": r[0], "last_fetch": r[1] or 0.0, "last_error": r[2],
             "fail_count": r[3] or 0, "next_attempt": r[4] or 0.0}
            for r in con.execute(
                """SELECT host, last_fetch, last_error, fail_count, next_attempt
                   FROM remote_state ORDER BY host""")]


def record_remote_success(con, host, when):
    """Clear the failure state and advance the incremental watermark."""
    con.execute(
        """INSERT INTO remote_state
             (host, last_fetch, last_error, fail_count, next_attempt)
           VALUES (?,?,NULL,0,0)
           ON CONFLICT(host) DO UPDATE SET
             last_fetch = excluded.last_fetch,
             last_error = NULL, fail_count = 0, next_attempt = 0""",
        (host, when))


def record_remote_failure(con, host, error, next_attempt):
    """Count the failure and park the host until `next_attempt`.

    last_fetch is deliberately left alone: whatever this attempt would have
    brought is simply requested again by the run that eventually succeeds.
    """
    con.execute(
        """INSERT INTO remote_state
             (host, last_fetch, last_error, fail_count, next_attempt)
           VALUES (?,NULL,?,1,?)
           ON CONFLICT(host) DO UPDATE SET
             last_error   = excluded.last_error,
             fail_count   = remote_state.fail_count + 1,
             next_attempt = excluded.next_attempt""",
        (host, error, next_attempt))
