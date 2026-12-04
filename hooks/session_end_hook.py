"""Claude Code hook entry point: ingest what just happened, refresh the page.

Claude Code runs this with the hook payload on stdin
(https://code.claude.com/docs/en/hooks): session_id, transcript_path, cwd,
hook_event_name and event-specific fields. The file keeps its old name so
existing settings.json entries keep working; `hook_event_name` picks the work:

- SessionEnd (and any payload without an event name): ingest
  `transcript_path`, then rebuild the page unless a receiver owns it.
- SubagentStop: ingest `agent_transcript_path` alone; no rebuild.
- StopFailure: record a `stop_failure` session event (detail = the error).
- SessionStart (resume|fork): record a `resume` session event.

Why a hook rather than a watcher: Anthropic documents the transcript JSONL
layout as internal and subject to change, and points at hooks as the supported
way to react to a session. This keeps the *timing* supported even though the
parsing is still our own.

Rules this file lives by:
- **Never fails the session.** Every path exits 0; nothing is raised out of
  main(). A usage dashboard is not worth an error at the end of someone's work.
- **Nothing on stdout.** Hook stdout is interpreted (JSON control fields), so
  anything the ingester or builder prints is captured and logged instead.
- **Fast.** SessionEnd hooks share a 1.5 second budget unless the settings give
  a longer per-hook `timeout`; see the README. `--no-build` keeps it to the
  ingest alone.
"""
import argparse
import contextlib
import io
import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

HOOK_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HOOK_DIR)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

LOG_PATH = os.path.join(HOOK_DIR, "hook.log")
LOG_BYTES = 1_000_000       # one megabyte, then rotate


def get_log():
    log = logging.getLogger("claude_lens.session_end")
    if not log.handlers:
        log.setLevel(logging.INFO)
        try:
            handler = RotatingFileHandler(LOG_PATH, maxBytes=LOG_BYTES,
                                          backupCount=1, encoding="utf-8")
        except OSError:
            handler = logging.NullHandler()
        else:
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.propagate = False       # never reach a root handler on stdout
    return log


def read_payload(stream=None):
    """The hook JSON from stdin. Anything unreadable is an empty payload.

    Real stdin is read as bytes and decoded as UTF-8: on Windows the text
    layer decodes with the ANSI code page and garbles every non-ASCII prompt
    path.
    """
    try:
        if stream is None:
            buf = getattr(sys.stdin, "buffer", None)
            raw = (buf.read().decode("utf-8", "replace") if buf is not None
                   else sys.stdin.read())
        else:
            raw = stream.read()
    except Exception:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def resolve_db(explicit=None):
    # Imported here rather than at module scope: this hook must not pay for
    # loading the storage layer on the paths that exit before touching it.
    import db
    return db.resolve_path(explicit)


def ingest(con, path):
    """Ingest one transcript. Returns the entry point that was used.

    Prefers the single-file entry point; falls back to the whole-tree run only
    if this project has neither (in which case the hook is doing far more work
    than it should, and says so in the log).
    """
    import jsonl_ingest
    fn = getattr(jsonl_ingest, "ingest_file", None)
    if fn is not None:
        fn(con, path)
        return "ingest_file"
    fn = getattr(jsonl_ingest, "ingest_main_file", None)
    if fn is not None:
        fn(con, path)
        mark = getattr(jsonl_ingest, "mark_ingested", None)
        if mark is not None:
            # So the next full pass skips a file nothing will append to.
            try:
                mark(con, path)
            except Exception:
                pass
        return "ingest_main_file"
    jsonl_ingest.run()
    return "run"


def rebuild(db_path=None):
    """Rebuild dashboard.html unless a receiver owns it. Returns what it did.

    db_path is passed through when the builder accepts it: with --db the
    transcript went into that database, so the page must be rendered from
    the same one rather than from the default metrics.db.
    """
    import build_dashboard
    if build_dashboard.receiver_running():
        return "skipped (receiver listening on 127.0.0.1:4318)"
    kwargs = {}
    try:
        import inspect
        params = inspect.signature(build_dashboard.build).parameters
        if "check_receiver" in params:
            kwargs["check_receiver"] = False
        if db_path and "db_path" in params:
            kwargs["db_path"] = db_path
    except (TypeError, ValueError):
        pass
    build_dashboard.build(**kwargs)
    return "rebuilt"


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="Claude Code SessionEnd hook: ingest the finished "
                    "transcript and refresh the dashboard.")
    ap.add_argument("--db", metavar="PATH", default=None,
                    help="metrics database to write (default: $CLAUDE_LENS_DB, "
                         "the \"db\" key in sources.json, then metrics.db)")
    ap.add_argument("--transcript", metavar="PATH", default=None,
                    help="transcript to ingest instead of the one named in the "
                         "hook payload (for testing)")
    ap.add_argument("--no-build", action="store_true",
                    help="ingest only; leave dashboard.html to the next build")
    return ap.parse_args(argv)


def _utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _text(value):
    return value if isinstance(value, str) and value else None


def _number(value):
    if isinstance(value, bool):
        return None
    return value if isinstance(value, (int, float)) else None


def event_row(payload):
    """The `session_events` arguments for a StopFailure / SessionStart
    payload, or None when the payload is not one (or has no session)."""
    session = _text(payload.get("session_id"))
    if not session:
        return None
    name = payload.get("hook_event_name")
    if name == "StopFailure":
        return {"kind": "stop_failure", "prompt_id": _text(
            payload.get("prompt_id")),
            "detail": _text(payload.get("error")) or "unknown", "value": None}
    if name == "SessionStart":
        source = _text(payload.get("source"))
        if source not in ("resume", "fork"):
            return None
        parts = [source]
        expired = payload.get("prompt_cache_likely_expired")
        if isinstance(expired, bool):
            parts.append("cache likely expired" if expired
                         else "cache likely warm")
        idle = _number(payload.get("seconds_since_last_response"))
        if idle is not None:
            parts.append("idle %ds" % idle)
        usd = payload.get("estimated_cache_write_usd")
        if _number(usd) is not None:
            # The CLI's guess at what rewriting the cache would cost; kept as
            # text so it is never summed as if it had been spent.
            parts.append("estimated cache write ~$%.4f" % usd)
        ctx = _number(payload.get("context_tokens"))
        return {"kind": "resume", "prompt_id": None,
                "detail": "; ".join(parts),
                "value": int(ctx) if ctx is not None else None}
    return None


def handle(payload, args, log, started):
    """Do the work for one payload. May raise; main() swallows it."""
    session = payload.get("session_id") or "?"
    name = payload.get("hook_event_name") or "SessionEnd"
    if name in ("StopFailure", "SessionStart"):
        row = event_row(payload)
        if row is None:
            log.info("session=%s %s: nothing to record", session, name)
            return
        noise = io.StringIO()
        with contextlib.redirect_stdout(noise):
            import db
            con = db.connect(resolve_db(args.db))
            try:
                db.insert_event(con, payload["session_id"], _utc_now(),
                                row["kind"], row["prompt_id"], row["detail"],
                                row["value"])
                con.commit()
            finally:
                con.close()
        log.info("session=%s %s recorded %s (%s); %.2fs", session, name,
                 row["kind"], row["detail"], time.time() - started)
        return
    if name == "SubagentStop":
        path = args.transcript or payload.get("agent_transcript_path")
        build = False
    else:
        path = args.transcript or payload.get("transcript_path")
        build = not args.no_build
    if not path:
        log.info("session=%s %s: no transcript path in payload; nothing to do",
                 session, name)
        return
    if not os.path.exists(path):
        log.info("session=%s %s: transcript is gone (%s)", session, name, path)
        return
    # db.connect() prints when it migrates, and build() prints notices.
    # Hook stdout is interpreted by Claude Code, so it goes to the log.
    noise = io.StringIO()
    with contextlib.redirect_stdout(noise):
        import db
        con = db.connect(resolve_db(args.db))
        try:
            used = ingest(con, path)
            con.commit()
        finally:
            con.close()
        built = ("not requested" if not build
                 else rebuild(resolve_db(args.db)))
    text = noise.getvalue().strip()
    log.info("session=%s %s ingested %s via %s; dashboard %s; %.2fs%s",
             session, name, os.path.basename(path), used, built,
             time.time() - started, ("; " + text.replace(chr(10), " ")
                                     if text else ""))


def main(argv=None, stream=None):
    log = get_log()
    started = time.time()
    try:
        args = parse_args(argv)
        handle(read_payload(stream), args, log, started)
    except (Exception, SystemExit):
        # Never let a reporting tool break the end of a session. SystemExit is
        # named because it is not an Exception: argparse raises it (exit 2) on
        # a bad flag, and the .sh wrapper execs this script, so it would have
        # become the hook's own exit status.
        log.exception("hook failed after %.2fs", time.time() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
