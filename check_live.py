"""Quick verification of live OTel ingestion (used during setup/testing).

Answers two questions: is telemetry arriving at all, and is it carrying the
newer attributes (effort, speed, cost basis, context size). A fill rate of 0%
on a column that exists usually means the CLI is older than the attribute, or
that OTEL_LOG_TOOL_DETAILS is off for the ones it gates.
"""
import argparse
import os

import db

# Columns worth reporting on, per table: the ones the receiver only started
# writing with schema v8. A column missing from the schema is reported as such
# rather than skipped silently - it means this database has not been migrated.
FILL_COLUMNS = {
    "api_requests": ("effort", "speed", "cost_basis", "context_tokens",
                     "duration_ms", "cost_usd", "error"),
    "tool_calls": ("input_bytes", "result_bytes", "duration_ms", "is_error",
                   "error_type"),
    "prompts": ("kind",),
}


def ascii_only(value):
    """Anything derived from user data, made safe for a Windows console.

    This tool prints prompt text, tool names and agent names, none of which
    are ours to constrain. A cp1252 console - or any redirected stdout on
    Windows - raises UnicodeEncodeError on the first smart quote or em dash,
    which killed the report halfway through exactly when someone was using it
    to work out why telemetry looked wrong.
    """
    return str(value).encode("ascii", "replace").decode("ascii")


LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "receiver.log")


def rejections(log_path, keep=3):
    """(415 lines, 400 lines) from receiver.log, newest last, `keep` each.

    A 415 means the sender used a content type the receiver does not accept,
    a 400 that it sent a body that would not decode. Both used to drop the
    sender's telemetry with nothing on screen but a log line; this puts them
    next to the fill rates, where someone wondering why nothing arrived
    is already looking. Returns (None, None) when there is no log to read.
    """
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None, None
    r415 = [l for l in lines if "rejected POST" in l and "content type" in l]
    r400 = [l for l in lines if "rejected POST" in l
            and ("unreadable" in l or "bad gzip" in l or "not an OTLP" in l)]
    return r415, r400


def columns(con, table):
    return {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}


def fill_rates(con, table, limit):
    """(column, filled, total, present) over the newest `limit` OTel rows."""
    have = columns(con, table)
    total = con.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM %s WHERE source='otel' "
        "ORDER BY ts DESC LIMIT ?)" % table, (limit,)).fetchone()[0]
    out = []
    for col in FILL_COLUMNS[table]:
        if col not in have:
            out.append((col, 0, total, False))
            continue
        filled = con.execute(
            "SELECT COUNT(*) FROM (SELECT %s AS v FROM %s WHERE source='otel' "
            "ORDER BY ts DESC LIMIT ?) WHERE v IS NOT NULL" % (col, table),
            (limit,)).fetchone()[0]
        out.append((col, filled, total, True))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Show what live OTel ingestion has stored recently.")
    ap.add_argument("--db", metavar="PATH", default=None,
                    help="metrics database to read (default: $CLAUDE_LENS_DB, "
                         "the \"db\" key in sources.json, then metrics.db)")
    ap.add_argument("--limit", type=int, default=20, metavar="N",
                    help="rows to print per table (default 20)")
    ap.add_argument("--recent", type=int, default=200, metavar="N",
                    help="newest rows the fill rates are measured over "
                         "(default 200)")
    ap.add_argument("--log", metavar="PATH", default=LOG_PATH,
                    help="receiver.log to scan for rejected requests "
                         "(default: next to this script)")
    args = ap.parse_args(argv)

    path = db.resolve_path(args.db)
    con = db.connect(path)
    try:
        _report(con, path, args)
    finally:
        con.close()


def _report(con, path, args):
    print("db:", path)
    for table in ("prompts", "api_requests", "tool_calls"):
        n = con.execute("SELECT COUNT(*) FROM %s WHERE source='otel'"
                        % table).fetchone()[0]
        print("otel %s: %d" % (table, n))

    print("")
    if not any(con.execute("SELECT COUNT(*) FROM %s WHERE source='otel'"
                           % t).fetchone()[0]
               for t in ("prompts", "api_requests", "tool_calls")):
        print("No live rows at all: the receiver is not running, or Claude "
              "Code is not pointed at it (see the README's live mode section).")
        print("")
    print("Fill rates over the newest %d otel rows per table:" % args.recent)
    missing = []
    for table in ("api_requests", "tool_calls", "prompts"):
        for col, filled, total, present in fill_rates(con, table, args.recent):
            if not present:
                missing.append("%s.%s" % (table, col))
                print("  %-26s not in this schema" % ("%s.%s" % (table, col)))
                continue
            pct = (100.0 * filled / total) if total else 0.0
            print("  %-26s %5d / %-5d  %5.1f%%"
                  % ("%s.%s" % (table, col), filled, total, pct))
    if missing:
        print("")
        print("NOTE: %d column(s) are absent - this database predates schema "
              "v8. Run any entry point once to migrate it." % len(missing))

    print("")
    print("The dollar figure is what Claude Code sent; for a third-party "
          "model that is a fallback the dashboard does not use.")
    for r in con.execute(
            """SELECT substr(prompt_id,1,8), model, input_tokens, output_tokens,
                      cache_read_tokens, round(cost_usd,5), query_source,
                      agent_name
               FROM api_requests WHERE source='otel'
               ORDER BY ts DESC LIMIT ?""", (args.limit,)):
        print("REQ:", ascii_only(r))
    for r in con.execute(
            """SELECT substr(prompt_id,1,8), injected, substr(canonical_id,1,8),
                      substr(text,1,60) FROM prompts WHERE source='otel'
               ORDER BY ts DESC LIMIT ?""", (args.limit,)):
        print("PROMPT:", ascii_only(r))
    for r in con.execute(
            """SELECT tool_use_id, tool_name, source FROM tool_calls
               WHERE source='otel' ORDER BY ts DESC LIMIT ?""", (args.limit,)):
        print("TOOL:", ascii_only(r))

    r415, r400 = rejections(args.log)
    print("")
    if r415 is None:
        print("receiver.log: not found at %s" % ascii_only(args.log))
    else:
        print("receiver.log: %d rejected for content type (415), %d for an "
              "unreadable body (400)" % (len(r415), len(r400)))
        for line in (r415[-3:] + r400[-3:]):
            print("  " + ascii_only(line)[:200])
        if r415:
            print("  A 415 means a sender is using a content type this "
                  "receiver does not accept; its telemetry is being dropped.")


if __name__ == "__main__":
    main()
