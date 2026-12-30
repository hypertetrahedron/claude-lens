"""Aggregate metrics.db into a self-contained static dashboard.html.

One row per user prompt (injected harness turns folded into their parent
prompt), with per-model token/cost breakdowns, tool-call counts, file-edit
stats, and subagent attribution. All filtering/summarizing happens client-side
in the template. `collect()` is shared with digest.py.
"""
import argparse
import hashlib
import heapq
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.request import pathname2url

import conversations
import db
import pricing
import report_index
import sources

# prompts.kind for a prompt a person typed; every other kind is the harness
# speaking on someone's behalf (see collect()).
HUMAN_KIND = "human"
# sessions.session_kind for a session that ran in the background, and the
# pkind its otherwise-human prompts are shown with.
BACKGROUND_SESSION_KINDS = ("bg",)
BACKGROUND_KIND = "background"

# Product a row came from, used by the dashboard's product selector.
CODE_KIND = "code"
COWORK_KIND = "cowork"

BASE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(BASE, "template.html")
OUTPUT = os.path.join(BASE, "dashboard.html")

MAX_TEXT = 400

# The payload is parsed by the browser on every load and every auto-refresh,
# and each prompt costs roughly a kilobyte. Newest rows are kept; the UI says
# so when anything was dropped, so a shrinking "All" view is never a mystery.
DEFAULT_MAX_ROWS = 8000

# How many of the newest prompts get a conversation page written for them.
# Each page is a few tens of kilobytes and is only rewritten when its
# transcript moved, so this is a disk budget rather than a payload one.
DEFAULT_CONVERSATIONS = 300

# ccusage-style billing blocks: a block opens on the first request after the
# previous one closed and runs for five hours. Only the recent past is worth
# computing - a block from last spring cannot be spent - so the scan is
# bounded, and the burn rate for the open block is measured over half an hour.
#
# The 5h rate-limit window tile is the open block, not a second computation of
# its own: two scans with different look-back and different request filters
# disagreed about where a block began and which requests were in it.
BLOCK_HOURS = 5
BLOCK_DAYS = 30
BURN_WINDOW_MIN = 30

# Cache-miss classification. A request is a miss when most of its input was
# written to the cache rather than read from it, and the request before it did
# read from the cache - i.e. there was a warm cache and this request missed it.
# The prompt cache lives 60 minutes for the main conversation on the Anthropic
# API and 5 minutes everywhere else, which is what makes an idle gap a cause.
MISS_SHARE = 0.5
MAIN_TTL_MIN = 60
OTHER_TTL_MIN = 5

# session_events kinds that can explain a cache miss, in the order they are
# checked; "compact" is the only one that is not also visible on the requests.
MISS_EVENT_KINDS = ("compact", "model_switch", "effort_switch", "speed_switch")

# What the main conversation and a subagent call themselves - db.py owns this
# vocabulary (jsonl_ingest.py needs it too, to seed a session's model/effort/
# speed from its own past rows) and this module just uses it. A transcript
# writes "main"/"subagent"; the CLI's own telemetry writes "repl_main_thread"
# for the same requests and "agent:builtin:<type>" for the same subagents, and
# an OTel row wins every conflict, so a request both sources saw ends up
# labelled the telemetry way. Filtering on "main" alone therefore kept only
# the requests OTel never saw - on a live-monitored machine under a tenth of
# the conversation - and the context curve drawn from what was left jumped
# days at a time and invented idle-gap cache misses across the holes.
# Anything not named here (sdk, away_summary, prompt_suggestion, the search
# and title-generation helpers) is a genuine side thread against its own
# context and stays out.
MAIN_QUERY_SOURCES = db.MAIN_QUERY_SOURCES
MAIN_QS_SQL = db.MAIN_QS_SQL
SUBAGENT_QS_SQL = db.SUBAGENT_QS_SQL
is_subagent_qs = db.is_subagent_qs

PLUGIN_QUERY_SOURCES = db.PLUGIN_QUERY_SOURCES
qs_group = db.qs_group


# session_events kinds that end a turn badly without being an API error: a
# Stop hook that failed, a refusal, and a request the CLI gave up retrying.
# They count in the errors tile beside the API errors, per prompt.
TURN_FAILURE_KINDS = ("stop_failure", "refusal", "retries_exhausted")
TURN_KIND = "turn"                      # value = the turn's wall time, ms
HOOK_KINDS = ("stop_hooks", "hook_error")
RETENTION_SWEEP_KIND = "retention_sweep"

# The cache-miss cause "the request's shape changed": the CLI hashes the
# cacheable part of each request (system prompt, tool list) and a different
# hash from the previous main-thread request means the prefix the cache held
# no longer matches. Behind a switch because it is only worth naming while
# real data shows it explaining misses. Measured on a full v11 re-parse
# (2026-12-04, 34k main-thread requests, 15k with a hash): of the misses that
# were otherwise "unknown" and had a hash on both sides, 21 of 22 changed
# shape, against 86 of 15,139 cache hits (0.6%) - so it is a cause, not
# noise. Unknown misses fell from 60 to 39; the rest predate the hash.
SHAPE_CAUSE = True

# The CLI's per-session total (cli_cost) may stand in for a model this project
# cannot price only when it demonstrably covers the same requests: its token
# count for that model has to agree with the one summed here to within this.
CLI_FILL_TOLERANCE = 0.02

# Reconciling the rate table against Claude Code's own per-model figures: a
# model whose estimate and the CLI's figure differ by more than this across
# recent sessions is named in the notice bar. Below the floor a few cents of
# rounding would read as a stale rate card.
RECONCILE_DAYS = 30
RECONCILE_TOLERANCE = 0.02
RECONCILE_MIN_USD = 0.05

# The WebSearch tool runs its own model request (query_source
# web_search_tool), and that request is never written to the transcript - only
# telemetry and the CLI's cost-state see it. A transcript-only session that
# searched is therefore estimated low by however much those searches cost.
WEB_SEARCH_TOOL = "WebSearch"
# How far Claude Code's own figure has to exceed this page's estimate before
# a session that used WebSearch is told why.
CLI_GAP_TOLERANCE = 0.02

# Claude Code deletes transcripts older than cleanupPeriodDays.
DEFAULT_CLEANUP_DAYS = 30
# A sentinel for "no prompt seen yet in this session" that no prompt id can
# equal - None cannot be used, because a request with a NULL prompt_id is a
# real case and must not read as the start of a turn.
_NO_PROMPT = object()

# The context series carries one point per main-conversation request, so a
# long history is a lot of points. Past the cap whole sessions are dropped,
# oldest first, and the page says so.
CTX_CAP = 200000

# Anthropic's published figure for what Claude Code costs per active developer
# per day, so a user can tell "expensive" from "ordinary" without guessing.
BASELINE = {"usd_per_active_day": 13, "p90": 30,
            "source": "https://code.claude.com/docs/en/costs"}

# Everything collect() works out that is not a per-prompt row: the context
# series, per-session and per-prompt cache-miss figures, billing blocks, tool
# error rates, the tool-use system prompt overhead and the cost basis. Held
# here rather than returned so collect()'s two-value contract - which digest.py
# and the tests rely on - does not change. build() reads it straight after.
EXTRAS = {}

# Models seen during the last collect() that pricing.py has no entry for,
# as {model: {"rows", "uncosted_rows", "tokens"}}. A new model launch lands
# here: backfilled rows fall back to $0.00 and OTel rows keep their reported
# total but lose the cost-composition split, so both under-report silently
# unless we say something. Populated by collect(), reported by warn_unpriced().
UNPRICED = {}

# Rows whose cost was re-derived from a CLI-reported session total during the
# last collect(). The total is exact; each row holds its share of it, scaled
# by that row's own estimate, so these rows stay flagged estimated. Surfaced
# in the payload's notices and in build()'s result so a run says how much of
# it came from the CLI's figure rather than from the rate table.
REPRICED = {"rows": 0}

# Provider -> request count from the last collect(). Bedrock and Vertex users
# have no Claude subscription, so the plan gauges and the 5h rate-limit block
# describe nothing for them and the dashboard hides those tiles.
PROVIDERS = {}

# Unpriced models whose $0.00 rows were filled from Claude Code's own
# per-session figure during the last collect(): {model: {"rows", "usd",
# "sessions"}}. See fill_from_cli_cost().
CLI_FILLED = {}


def parse_ts(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def note_unpriced(model, tokens, uncosted, provider=None, calls=1):
    """Record `calls` unpriced requests for `model` (one GROUP BY group).

    `calls` is the request count of the group being folded in, not the
    number of times this function was called - collect() calls it once per
    (model, provider, ...) group, so without this the stderr warning and the
    payload's unpriced[].rows undercount every model with more than one
    request.
    """
    e = UNPRICED.setdefault(model or "?",
                            {"rows": 0, "uncosted_rows": 0, "tokens": 0,
                             "provider": provider, "filled_rows": 0})
    e["rows"] += calls
    e["uncosted_rows"] += calls if uncosted else 0
    e["tokens"] += tokens
    if provider and not e.get("provider"):
        e["provider"] = provider


def warn_unpriced(stream=sys.stderr):
    """Print a warning for unpriced models that actually billed tokens.

    Zero-token entries are placeholders rather than real models (Claude Code
    writes '<synthetic>' rows for harness-generated turns), so they are ignored
    to keep the warning free of false positives.
    """
    real = {m: e for m, e in UNPRICED.items() if e["tokens"] > 0}
    if not real:
        return real
    # ASCII only: this goes to a console that may be cp1252 (Windows default).
    print(f"WARNING: no pricing entry for {len(real)} model(s) in pricing.py.",
          file=stream)
    for m, e in sorted(real.items(), key=lambda kv: -kv[1]["tokens"]):
        note = (f", {e['uncosted_rows']:,} counted as $0.00"
                if e["uncosted_rows"] else ", cost breakdown omitted")
        if e.get("filled_rows"):
            note += (f", {e['filled_rows']:,} costed from Claude Code's "
                     "own session figure")
        print(f"  {m:<28} {e['rows']:>6,} rows, "
              f"{e['tokens'] / 1e6:.1f}M tokens{note}", file=stream)
    print("  Add them to PRICES (vendor/model ids: run openrouter.py prices, or\n"
          "  use pricing.local.json); the next build reprices all history.",
          file=stream)
    return real


def resolve_map(con):
    """prompt_id -> canonical prompt_id (folding injected turns)."""
    m = {}
    for pid, canon, injected in con.execute(
            "SELECT prompt_id, canonical_id, injected FROM prompts"):
        m[pid] = canon if (injected and canon) else pid
    return m


def current_window(blocks, now=None):
    """The open billing block as the 5h-window tile's figures, or None if idle.

    Derived from compute_blocks() rather than scanned separately, so the tile
    and the block table cannot count different requests (the old scan skipped
    requests with no prompt id, and started its chain from a 36 hour look-back,
    which can put the block boundaries in a different place). `est` is true
    when any request in it was costed by estimate, and `unpriced` counts the
    requests that were counted as $0.00 because their model has no rate.
    """
    now = now or datetime.now(timezone.utc)
    if not blocks or not now < blocks[-1]["end"]:
        return None
    b = blocks[-1]
    return {
        "start": b["start"].isoformat(timespec="seconds"),
        "end": b["end"].isoformat(timespec="seconds"),
        "out": b["out"],
        "cost": round(b["cost"], 4),
        "requests": b["calls"],
        "est": b["est"],
        "unpriced": b["unpriced"],
    }


def _since_clause(sql, since, args=()):
    """`sql` with a ts lower bound appended, and the parameter tuple for it."""
    if not since:
        return sql, tuple(args)
    return sql + " AND ts >= ?", tuple(args) + (since,)


def cache_write_cost(rate, c5, c1, unsplit, provider, long_prompt=False):
    """USD for one request's cache-creation tokens alone."""
    if rate.write_5m is not None:       # absolute rates, as in cost_at()
        return (c5 * rate.write_5m + (c1 + unsplit) * rate.write_1h) / 1e6
    mult = pricing.UNSPLIT_CACHE_MULT.get(provider or pricing.ANTHROPIC,
                                          pricing.CACHE_WRITE_1H_MULT)
    inp = pricing.prices(rate, long_prompt=long_prompt)[0]
    return (c5 * pricing.CACHE_WRITE_5M_MULT
            + c1 * pricing.CACHE_WRITE_1H_MULT
            + unsplit * mult) * inp / 1e6


def cache_scan(con, since=None, canon=None):
    """One ordered pass over main-conversation requests.

    Two things come out of it that a GROUP BY cannot produce, because both
    depend on what the *previous* request in the same session did:

    - the context series the dashboard plots (one point per request, carrying
      the measured `context_tokens` rather than anything inferred);
    - whether each request missed the prompt cache, and why.

    A miss is a request whose input was mostly written to the cache while the
    request before it was reading from one: the cache was warm and this
    request did not use it. The cause is the first explanation that fits -
    the model, effort or speed changed under the session, a compaction landed
    between the two, the session simply sat idle past the cache's TTL, or
    (SHAPE_CAUSE) the CLI's hash of the request's cacheable shape differs
    from the previous request's. "unknown" is left as itself rather than
    guessed at.

    Returns (per_prompt, per_session, ctx) where per_prompt maps a *canonical*
    prompt id (per `canon`, folding injected turns onto their parent - see
    resolve_map()) to [misses, miss_cost] and ctx maps a session id to a list
    of [t, ctx, cr, cw, model, miss, cause, event, turn, tools, terr, tl]
    points.

    `turn` is 1 on the first request of each prompt, which is what lets the
    session timeline show where one turn ends and the next begins; it is the
    *canonical* prompt that counts, so an injected turn does not read as a
    new one. `tools` and `terr` are the tool calls, and the failed ones, that
    landed between the previous request and this one - which is exactly the
    set whose results this request is carrying, so the density lane and the
    context curve are measuring the same thing at the same x. `tl` is the
    same calls broken down by tool, [name, calls, failed, duration_ms,
    result_bytes] each, most-called first, which is what the timeline's tool
    lane reports under the pointer.

    `canon` defaults to resolve_map(con) when not passed by a caller that
    already has it.

    Subagent requests are excluded: they run against their own context, so
    mixing them into the session's series would draw a sawtooth that never
    happened.
    """
    canon = resolve_map(con) if canon is None else canon
    events = defaultdict(list)
    for sid, ts, kind in con.execute(
            "SELECT session_id, ts, kind FROM session_events "
            "WHERE kind IN (?,?,?,?) ORDER BY session_id, ts",
            MISS_EVENT_KINDS):
        if sid:
            events[sid].append((ts or "", kind))

    # The main conversation's own tool calls. A subagent's are its own work
    # and belong to its bar on the timeline, not to the turn that launched it,
    # so agent_name has to be NULL here for the same reason subagent requests
    # are left out of the series.
    tools = defaultdict(list)
    tsql, targs = _since_clause(
        "SELECT session_id, ts, COALESCE(is_error, 0), tool_name, detail, "
        "duration_ms, result_bytes FROM tool_calls "
        "WHERE session_id IS NOT NULL AND agent_name IS NULL", since)
    for sid, ts, bad, name, detail, ms, rbytes in con.execute(
            tsql + " ORDER BY session_id, ts", targs):
        # Spelled the way the prompt rows spell it (see collect()), so a skill
        # reads the same in the timeline as in the prompt's own tool list.
        display = (f"Skill:{detail}" if (name == "Skill" and detail)
                   else (name or "?"))
        tools[sid].append((ts or "", bad, display, ms, rbytes))

    sql, args = _since_clause(
        """SELECT session_id, prompt_id, ts, model, provider, effort, speed,
                  inference_geo, COALESCE(cache_read_tokens, 0),
                  COALESCE(cache_create_tokens, 0),
                  COALESCE(cache_5m_tokens, 0), COALESCE(cache_1h_tokens, 0),
                  COALESCE(context_tokens, 0), shape_hash
             FROM api_requests
            WHERE session_id IS NOT NULL
              AND """ + MAIN_QS_SQL, since)
    sql += " ORDER BY session_id, ts"

    resolve = pricing.resolve
    per_prompt = defaultdict(lambda: [0, 0.0])
    per_session = {}
    ctx = {}
    cur = prev = None
    last_pid = _NO_PROMPT
    evs, ei, points, stats = [], 0, [], None
    tls, ti = [], 0

    for (sid, pid, ts, model, provider, effort, speed, geo, cr, cw, c5, c1,
         ctx_tokens, shape) in con.execute(sql, args):
        if sid != cur:
            cur, prev, last_pid = sid, None, _NO_PROMPT
            evs, ei = events.get(sid) or [], 0
            tls, ti = tools.get(sid) or [], 0
            points = ctx.setdefault(sid, [])
            stats = per_session.setdefault(sid, {
                "misses": 0, "miss_cost": 0.0, "peak_ctx": 0,
                "compactions": sum(1 for _, k in evs if k == "compact"),
                "switches": sum(1 for _, k in evs if k == "model_switch")})
        # Events that fell between the previous request and this one. The
        # pointer only moves forward, so the whole session costs one pass.
        seen = []
        while ei < len(evs) and evs[ei][0] <= (ts or ""):
            seen.append(evs[ei][1])
            ei += 1
        n_tools = n_terr = 0
        by_name = {}
        while ti < len(tls) and tls[ti][0] <= (ts or ""):
            _, bad, name, ms, rbytes = tls[ti]
            n_tools += 1
            n_terr += 1 if bad else 0
            # [name, calls, failed, duration ms, result bytes]. A duration or
            # size is None until some call of that name reported one, so a sum
            # is never a zero standing in for "not recorded".
            agg = by_name.get(name)
            if agg is None:
                agg = by_name[name] = [name, 0, 0, None, None]
            agg[1] += 1
            agg[2] += 1 if bad else 0
            if ms is not None:
                agg[3] = (agg[3] or 0) + ms
            if rbytes is not None:
                agg[4] = (agg[4] or 0) + rbytes
            ti += 1
        tool_list = sorted(by_name.values(), key=lambda a: (-a[1], a[0]))
        dt = parse_ts(ts)
        # "normal" and "standard" both mean the request was not fast mode;
        # without this a standard->NULL pair (or vice versa) reads as a
        # switch and pre-empts the real cause.
        speed_n = "standard" if speed == "normal" else speed
        if ctx_tokens > stats["peak_ctx"]:
            stats["peak_ctx"] = ctx_tokens
        miss, cause = 0, None
        if prev is not None and cw > MISS_SHARE * (cr + cw) and prev[0] > 0:
            miss = 1
            ttl = (MAIN_TTL_MIN
                   if provider in (None, pricing.ANTHROPIC) else OTHER_TTL_MIN)
            gap = ((dt - prev[4]).total_seconds() / 60.0
                   if (dt and prev[4]) else None)
            if model != prev[1]:
                cause = "model_switch"
            elif effort is not None and prev[2] is not None and effort != prev[2]:
                cause = "effort_switch"
            elif speed_n is not None and prev[3] is not None and speed_n != prev[3]:
                cause = "speed_switch"
            elif "compact" in seen:
                cause = "compact"
            elif gap is not None and gap > ttl:
                cause = "idle_gap"
            elif (SHAPE_CAUSE and shape is not None and prev[5] is not None
                  and shape != prev[5]):
                # Checked after the idle gap: an expired cache is a complete
                # explanation on its own, and a model or effort switch moves
                # the hash too, so those are named for what they were.
                cause = "shape_change"
            else:
                cause = "unknown"
            rate = resolve(model, ts, provider, speed, geo, ctx_tokens)
            if rate is not None:
                cost = cache_write_cost(rate, c5, c1, max(cw - c5 - c1, 0),
                                        provider,
                                        pricing.is_long(rate, ctx_tokens))
                stats["miss_cost"] += cost
                if pid:
                    per_prompt[canon.get(pid, pid)][1] += cost
            stats["misses"] += 1
            if pid:
                per_prompt[canon.get(pid, pid)][0] += 1
        # A request with no prompt id at all cannot start a turn - saying it
        # did would put a boundary on every such request in a row.
        cpid = canon.get(pid, pid) if pid else None
        turn = 1 if (cpid is not None and cpid != last_pid) else 0
        if cpid is not None:
            last_pid = cpid
        points.append([int(dt.timestamp()) if dt else None, ctx_tokens, cr, cw,
                       model, miss, cause, seen[0] if seen else None, turn,
                       n_tools, n_terr, tool_list])
        prev = (cr, model, effort, speed_n, dt, shape)
    return per_prompt, per_session, ctx


def agent_spans(con, since=None):
    """When each subagent ran, per session: {session_id: [span, ...]}.

    A subagent's requests carry the CLI's agentId in `api_requests.agent_name`,
    so the launch-to-last-request span is a group-by on that column - the
    `agents` table is joined only for the things a request does not know (what
    type of agent it was, what the user asked it for). The span *starts* at
    the agents row's own timestamp where there is one, because that is the
    moment the Agent tool was called; the first request is a second or two
    later and, for an agent whose requests were never ingested, is not there
    at all.

    There is no end timestamp anywhere - a subagent stops when it stops - so
    the last request is the end, and a one-request agent gets a zero-length
    span the timeline widens to a visible minimum rather than a bar of the
    wrong length.

    Cost is priced here rather than read off the rows: transcript-sourced
    subagent requests carry no cost_usd at all, so summing that column
    reported every jsonl-only subagent as free.
    """
    # `since` bounds this half too. It is not only the fallback below that
    # would otherwise leak: an agent launched months before the window would
    # come back through it as a request-less span, and one whose requests are
    # in the window would have its span dragged back to a launch outside it.
    # collect(con, since=...) is a real call shape - digest.py builds the
    # weekly report with it - so the two queries have to agree on the cutoff.
    meta = {}
    meta_sql, meta_args = _since_clause(
        "SELECT agent_id, session_id, ts, subagent_type, "
        "COALESCE(resolved_model, requested_model), description "
        "FROM agents WHERE 1=1", since)
    for aid, sid, ts, typ, model, desc in con.execute(meta_sql, meta_args):
        meta[aid] = (sid, ts, typ, model, desc)

    sql, args = _since_clause(
        """SELECT session_id, agent_name, model, provider, speed,
                  inference_geo, cost_usd IS NULL, MAX(cost_est), COUNT(*),
                  SUM(COALESCE(input_tokens, 0)),
                  SUM(COALESCE(output_tokens, 0)),
                  SUM(COALESCE(cache_read_tokens, 0)),
                  SUM(COALESCE(cache_create_tokens, 0)),
                  SUM(COALESCE(cache_5m_tokens, 0)),
                  SUM(COALESCE(cache_1h_tokens, 0)),
                  SUM(MAX(COALESCE(cache_create_tokens, 0)
                          - COALESCE(cache_5m_tokens, 0)
                          - COALESCE(cache_1h_tokens, 0), 0)),
                  SUM(cost_usd), MIN(ts), MAX(ts),
                  SUM(COALESCE(web_search_requests, 0)), long_prompt
             FROM billed_requests
            WHERE agent_name IS NOT NULL AND session_id IS NOT NULL""", since)
    acc = {}
    for (sid, aid, model, provider, speed, geo, nocost, est, calls, inp, out,
         cr, cw, c5, c1, unsplit, cost, ts_min, ts_max, searches,
         long_prompt) in con.execute(
            sql + """ GROUP BY session_id, agent_name, model, provider, speed,
                               inference_geo, cost_usd IS NULL, cost_est,
                               substr(ts, 1, 10), long_prompt""", args):
        rate = pricing.resolve(model, ts_min, provider, speed, geo)
        if nocost:
            # The per-search fee is billed whatever the model: Claude Code's
            # own figure (cost_usd, when there is one) already includes it.
            cost = (0.0 if rate is None else pricing.cost_at(
                rate, inp, out, cr, c5, c1, unsplit, provider,
                long_prompt=bool(long_prompt))) + pricing.web_search_cost(
                    searches, model)
        a = acc.get((sid, aid))
        if a is None:
            a = acc[(sid, aid)] = {"agent": aid, "t0": ts_min, "t1": ts_max,
                                   "calls": 0, "out": 0, "cost": 0.0,
                                   "model": model, "est": bool(est)}
        a["calls"] += calls
        a["out"] += out or 0
        a["cost"] += cost or 0.0
        a["est"] = a["est"] or bool(est)
        if ts_min and ts_min < a["t0"]:
            a["t0"] = ts_min
        if ts_max and ts_max > a["t1"]:
            a["t1"] = ts_max

    # Agents the requests never mentioned: launched, but their transcript was
    # not ingested (or never written). They still belong on the timeline -
    # leaving them off would say the turn ran nothing.
    for aid, (sid, ts, typ, model, desc) in meta.items():
        if sid and ts and (sid, aid) not in acc:
            acc[(sid, aid)] = {"agent": aid, "t0": ts, "t1": ts, "calls": 0,
                               "out": 0, "cost": 0.0, "model": model,
                               "est": False}

    out_by_session = defaultdict(list)
    for (sid, aid), a in acc.items():
        sid_m, ts_m, typ, model_m, desc = meta.get(aid, (None,) * 5)
        if ts_m and (a["t0"] is None or ts_m < a["t0"]):
            a["t0"] = ts_m
        t0, t1 = parse_ts(a["t0"]), parse_ts(a["t1"])
        if not t0:
            continue
        out_by_session[sid].append({
            "session": sid,
            "t0": int(t0.timestamp()),
            "t1": int((t1 or t0).timestamp()),
            "type": typ,
            "desc": desc,
            "model": model_m or a["model"],
            "calls": a["calls"],
            "out": a["out"],
            "cost": round(a["cost"], 4),
            "est": 1 if a["est"] else 0,
        })
    for spans in out_by_session.values():
        spans.sort(key=lambda s: (s["t0"], s["t1"]))
    return dict(out_by_session)


def compute_blocks(con, now=None, days=BLOCK_DAYS, factors=None,
                   fill_rates=None):
    """ccusage-style 5h billing blocks over the recent past, newest last.

    The 5h window tile is the open block (see current_window()). A block opens
    at the floored hour of the first request after the previous block closed,
    and runs BLOCK_HOURS. Every request counts, prompt id or not. The open
    block also gets a burn rate - tokens and dollars per minute over the
    last BURN_WINDOW_MIN - and a projection of what it will have cost by the
    time it closes, which is the number that tells you to slow down while
    there is still something to slow down for.

    A block's cost is only exact when every request in it carried the CLI's
    own figure, so each block says whether any was estimated (`est`) and how
    many requests were counted at $0.00 because their model has no rate
    (`unpriced`) - an unknown cost is not a zero one. Requests a gateway
    served are left out: they never touch the subscription limit a block
    describes, and one of them must not open a block either. `factors` is
    session_id -> the scale reprice_from_run_cost() applied to that session's
    rows; applying it here keeps a block from disagreeing with the prompts
    inside it, and a scaled request is an estimate of its share, so it is
    flagged as one. `fill_rates` is (session_id, model) -> USD per token for
    the unpriced models fill_from_cli_cost() costed from Claude Code's own
    session figure, for the same reason.
    """
    now = now or datetime.now(timezone.utc)
    factors = factors or {}
    fill_rates = fill_rates or {}
    cutoff = now - timedelta(days=days)
    cutoff_day = (cutoff - timedelta(days=1)).strftime("%Y-%m-%d")
    burn_since = now - timedelta(minutes=BURN_WINDOW_MIN)
    cost_at = pricing.cost_at
    # A month of a heavy history is tens of thousands of requests, and all but
    # a handful share one of a dozen (model, provider, speed, region, day)
    # combinations - so the Rate is looked up once per combination rather than
    # once per request. The day is in the key because promotional pricing
    # turns over at a date boundary.
    rates = {}

    blocks = []
    end = None
    burn_tokens = burn_usd = 0.0
    for (ts, sid, model, provider, speed, geo, inp, out, cr, cw, c5, c1,
         cost, searches) in con.execute(
            """SELECT ts, session_id, model, provider, speed, inference_geo,
                      COALESCE(input_tokens, 0), COALESCE(output_tokens, 0),
                      COALESCE(cache_read_tokens, 0),
                      COALESCE(cache_create_tokens, 0),
                      COALESCE(cache_5m_tokens, 0),
                      COALESCE(cache_1h_tokens, 0), cost_usd,
                      COALESCE(web_search_requests, 0)
                 FROM api_requests
                WHERE ts >= ? AND NOT """ + db.GATEWAY_SQL + """
                ORDER BY ts""",
            (cutoff_day,)):
        dt = parse_ts(ts)
        if not dt or dt < cutoff:
            continue
        est = unpriced = False
        if cost is None:
            est = True
            key = (model, provider, speed, geo, ts[:10] if ts else None)
            try:
                rate = rates[key]
            except KeyError:
                rate = rates[key] = pricing.resolve(model, ts, provider, speed,
                                                    geo)
            fill = fill_rates.get((sid, model)) if rate is None else None
            if fill is not None:
                # An unpriced model whose session total Claude Code measured:
                # the same per-token share of it the prompt rows were given.
                cost = fill * (inp + out + cr + cw)
            elif rate is None:
                cost = 0.0
                # Zero-token rows are placeholders ('<synthetic>'), not a
                # model that billed anything - same rule as warn_unpriced().
                unpriced = (inp + out + cr + cw) > 0
            else:
                cost = cost_at(rate, inp, out, cr, c5, c1,
                               max(cw - c5 - c1, 0), provider,
                               long_prompt=pricing.is_long(rate,
                                                           inp + cr + cw))
            cost += pricing.web_search_cost(searches)
        f = factors.get(sid)
        if f is not None:
            cost *= f
            est = True
        if end is None or dt >= end:
            start = dt.replace(minute=0, second=0, microsecond=0)
            end = start + timedelta(hours=BLOCK_HOURS)
            blocks.append({"start": start, "end": end, "calls": 0,
                           "cost": 0.0, "out": 0, "inp": 0, "cr": 0, "cw": 0,
                           "models": set(), "est": False, "unpriced": 0})
            # Burn only ever describes the block currently open, so a new
            # block starting resets it - otherwise a block only a few
            # minutes old would still carry requests from the one before it.
            burn_tokens = burn_usd = 0.0
        b = blocks[-1]
        b["calls"] += 1
        b["cost"] += cost
        b["est"] = b["est"] or est
        b["unpriced"] += 1 if unpriced else 0
        b["out"] += out
        b["inp"] += inp + cr + cw
        b["cr"] += cr
        b["cw"] += cw
        if model:
            b["models"].add(model)
        # The burn rate only ever looks at the last half hour, so only that
        # much is kept - the alternative held every request of the month.
        if dt >= burn_since:
            burn_tokens += out + inp + cr + cw
            burn_usd += cost

    burn = None
    for b in blocks:
        b["active"] = now < b["end"]
    if blocks and blocks[-1]["active"]:
        b = blocks[-1]
        left = max((b["end"] - now).total_seconds() / 60.0, 0.0)
        # A block only a few minutes old has not had BURN_WINDOW_MIN of
        # history yet - dividing by the full 30 minutes would under-report
        # its rate, so the divisor is however long the block has actually
        # been open, capped at the window and floored at one minute.
        since_start = (now - b["start"]).total_seconds() / 60.0
        divisor = max(1.0, min(BURN_WINDOW_MIN, since_start))
        burn = {
            "window_min": BURN_WINDOW_MIN,
            "minutes_left": round(left, 1),
            "tokens_per_min": round(burn_tokens / divisor, 1),
            "usd_per_min": round(burn_usd / divisor, 6),
            "projected_cost": round(
                b["cost"] + burn_usd / divisor * left, 4),
        }
    return blocks, burn


def tool_errors(con, since=None, until=None):
    """Per-tool call/error counts, plus whatever the API itself refused.

    `until` is an exclusive upper bound, for a caller that reports on a window
    rather than on everything since `since` (digest.py: collect()'s `since`
    carries a margin before the week, so it is not the week's start).
    """
    sql, args = _since_clause(
        "SELECT tool_name, COUNT(*), SUM(COALESCE(is_error, 0)) "
        "FROM tool_calls WHERE 1=1", since)
    if until:
        sql, args = sql + " AND ts < ?", args + (until,)
    tools = []
    for name, calls, errs in con.execute(sql + " GROUP BY tool_name", args):
        errs = errs or 0
        if calls:
            tools.append([name or "?", calls, errs, round(errs / calls, 4)])
    tools.sort(key=lambda t: (-t[2], -t[1], t[0]))
    sql, args = _since_clause(
        "SELECT error, COUNT(*) FROM api_requests WHERE error IS NOT NULL",
        since)
    if until:
        sql, args = sql + " AND ts < ?", args + (until,)
    kinds = [[str(e), n] for e, n in con.execute(sql + " GROUP BY error", args)]
    kinds.sort(key=lambda k: -k[1])
    # Turns that ended badly without an API error - a Stop hook that failed,
    # a refusal, retries given up on. The dashboard counts these per prompt;
    # this is the same tally for a caller with no rows (digest.py's week).
    sql, args = _since_clause(
        "SELECT kind, COUNT(*) FROM session_events WHERE kind IN ("
        + ",".join("?" * len(TURN_FAILURE_KINDS)) + ")", since,
        TURN_FAILURE_KINDS)
    if until:
        sql, args = sql + " AND ts < ?", args + (until,)
    fails = {k: n for k, n in con.execute(sql + " GROUP BY kind", args)}
    return {"tools": tools, "api": sum(k[1] for k in kinds),
            "api_kinds": kinds[:10], "turn_fails": fails}


def tool_overhead(con, since=None):
    """The tool-use system prompt, which every request pays for again.

    Claude Code re-sends its tool definitions on every request; the published
    per-model token counts live in pricing.TOOL_PROMPT_TOKENS. Charged at the
    uncached input rate, which over-states it whenever the block was cached -
    it usually is - so this is an upper bound and is labelled as one.
    """
    sql, args = _since_clause(
        # The published sizes are Claude's; nobody has measured another
        # vendor's model, so those requests are left out, not guessed at.
        "SELECT model, COUNT(*), MIN(ts), provider FROM api_requests "
        "WHERE model IS NOT NULL AND NOT is_vendor_model(model)", since)
    by_model, tokens, usd = [], 0, 0.0
    for model, n, ts, provider in con.execute(
            sql + " GROUP BY model, provider", args):
        per = pricing.tool_prompt_tokens(model)
        t = per * n
        rate = pricing.resolve(model, ts, provider)
        c = 0.0 if rate is None else t * rate.inp / 1e6
        by_model.append([model, n, per, t, round(c, 4)])
        tokens += t
        usd += c
    by_model.sort(key=lambda m: -m[3])
    return {"by_model": by_model, "tokens": tokens, "usd": round(usd, 4)}


def cost_basis(con, since=None):
    """"list", "contracted", "mixed" or None over the rows that declare one."""
    sql, args = _since_clause(
        "SELECT cost_basis, COUNT(*) FROM api_requests "
        "WHERE cost_basis IS NOT NULL AND NOT is_vendor_model(model)", since)
    seen = {b: n for b, n in con.execute(sql + " GROUP BY cost_basis", args)}
    if not seen:
        return None
    if len(seen) == 1:
        return next(iter(seen))
    return "mixed"


def session_name(custom_title, title, ai_title):
    """What a session is called: the user's own /rename first, then the name
    Claude Desktop gives it, then the one the CLI generated. A name somebody
    chose beats one a model guessed."""
    return custom_title or title or ai_title or None


def account_hash(account_uuid):
    """A short, stable stand-in for an account id. Enough to tell two accounts
    apart on one machine, and nothing that names the person behind either."""
    if not account_uuid:
        return None
    return hashlib.sha256(str(account_uuid).encode("utf-8")).hexdigest()[:8]


def session_lookups(con):
    """Per-session display facts as five dicts keyed by session_id:
    (project, kind, title, meta, slug_display).

    Split out of collect() because it is a self-contained read that
    depends on nothing collect() has worked out yet.
    """
    session_project = {}
    session_kind = {}
    session_title = {}
    session_meta = {}
    slug_display = {}
    for (sid, proj, cwd, label, title, first_ts, last_ts, custom, ai, entry,
         account, parent, via, skind) in con.execute(
            "SELECT session_id, project, cwd, source_label, title, "
            "first_ts, last_ts, custom_title, ai_title, entrypoint, "
            "account_uuid, parent_session_id, derived_via, session_kind "
            "FROM sessions"):
        name = session_name(custom, title, ai)
        if name:
            session_title[sid] = name
        session_meta[sid] = {"first_ts": first_ts, "last_ts": last_ts,
                             "entry": entry, "account": account_hash(account),
                             "parent": parent, "via": via, "skind": skind}
        label = label or ""
        base = os.path.basename((cwd or "").rstrip("\\/"))
        disp = f"{label}/{base}" if (label and base) else (base or proj)
        session_project[sid] = disp
        # Which Claude product produced this row. Recorded explicitly rather
        # than inferred from the name prefix in the UI, so a local folder that
        # happens to be called "cowork" can't be mistaken for the desktop app.
        session_kind[sid] = COWORK_KIND if label == sources.COWORK_LABEL else CODE_KIND
        if proj and disp:
            slug_display[proj] = disp
    return (session_project, session_kind, session_title, session_meta,
            slug_display)


def reprice_from_run_cost(con, emitted, factors=None):
    """Spend the CLI's own per-session total where it provably covers
    every run, and return how many rows were repriced.

    `emitted` maps session_id to the rows that actually ran something.
    Those rows are mutated in place: cost and composition scale by the
    same factor, and `est` stays set, because what the CLI measured is
    the session and not the prompt. Per-model costs scale with the row, or the
    detail table and the by-family totals would stop adding up to it. When
    `factors` is a dict it receives session_id -> scale for every session
    spent, so the billing blocks can follow the same repricing.
    """
    repriced = 0
    for sid, auth_cost, runs in con.execute(
            "SELECT session_id, cost_usd, runs FROM run_cost"):
        group = emitted.get(sid) or []
        est_total = sum(g["cost"] for g in group)
        if not group or not auth_cost or runs != len(group) or est_total <= 0:
            continue
        # An unpriced model costs $0.00, so a prompt that ran on one carries no
        # weight in `est_total` and would take none of the session total away
        # from its neighbours: the whole session's spend would be shared out
        # over the priced prompts while that one stayed at a confident $0.00 -
        # a model we know we cannot price, displayed as free. The estimate is
        # incomplete for such a session, so the authoritative total is left
        # unspent and the notice bar names the model instead.
        if any(g["unpriced"] for g in group):
            continue
        # The total holds Claude Code's fallback figure for another vendor's
        # model, so scaling to it would put that figure back.
        # A charge the gateway reported outranks a session total as well.
        if any(g.get("gateway") for g in group):
            continue
        factor = auth_cost / est_total
        for g in group:
            g["cost"] *= factor
            g["comp"] = [c * factor for c in g["comp"]]
            for m in g["models"].values():
                m["cost"] *= factor
            for k in g.get("attr") or ():
                g["attr"][k] *= factor
            # The session total is authoritative; this row's share of it is
            # not. Each prompt gets the total scaled by its own estimate, so
            # the figure on the row is still an estimate - a better one - and
            # clearing `est` here would claim a per-prompt measurement the CLI
            # never made. Only the session sum is exact.
            g["est"] = True
        if factors is not None:
            factors[sid] = factor
        repriced += len(group)
    return repriced


def load_cli_costs(con):
    """session_id -> Claude Code's own measured total for that session.

    From the transcript's cost-state record (db.cli_cost): `cost` is the
    session's total, `usage` the per-model breakdown it was computed from,
    `partial` true when the CLI itself said a model's cost was unknown to it.
    """
    out = {}
    for sid, cost, usage, has_unknown, api_ms, tool_ms, wall_ms in con.execute(
            "SELECT session_id, cost_usd, model_usage, has_unknown, api_ms, "
            "tool_ms, wall_ms FROM cli_cost"):
        try:
            parsed = json.loads(usage) if usage else {}
        except ValueError:
            parsed = {}
        out[sid] = {"cost": cost, "usage": parsed if isinstance(parsed, dict)
                    else {}, "partial": bool(has_unknown), "api_ms": api_ms,
                    "tool_ms": tool_ms, "wall_ms": wall_ms}
    return out


def _usage_tokens(u):
    """Billed tokens in one modelUsage entry (thinking is inside output)."""
    return sum(int(u.get(k) or 0) for k in (
        "inputTokens", "outputTokens", "cacheReadInputTokens",
        "cacheCreationInputTokens"))


def _usage_entry(usage, model):
    """The modelUsage entry for `model`, matched exactly, then ignoring a
    "[1m]" context suffix on either side."""
    if model in usage:
        return usage[model]
    want = (model or "").split("[")[0]
    for key, u in usage.items():
        if str(key).split("[")[0] == want:
            return u
    return None


def fill_from_cli_cost(cli, emitted):
    """Cost the unpriced models' $0.00 rows from Claude Code's own figure.

    A model this project has no rate for (a Claude model newer than the
    table) is counted as $0.00 on every row costed here, which is an
    absence, not a measurement. The CLI's cost-state record carries the
    session's spend per model, priced by the CLI itself, so for those models
    it can stand in - but only where it provably covers the same requests:
    its token count for the model has to match the one summed over this
    session's rows to within CLI_FILL_TOLERANCE. A resumed session whose
    record covers one process, or a session only partly ingested, fails that
    and keeps its $0.00 (and the notice bar keeps naming the model).

    Another vendor's model is never filled: the CLI's figure is then an Opus
    rate on a model that may cost a hundredth of it, and $0.00 with the model
    named is honest.

    What the CLI measured is the session, not the prompt, so the figure (less
    whatever OTel rows already reported for that model) is shared out over
    the uncosted rows by their tokens, and those rows stay estimated - the
    same bargain reprice_from_run_cost() makes. Returns {(session, model):
    USD per token} so the billing blocks can follow.
    """
    CLI_FILLED.clear()
    rates = {}
    for sid, group in emitted.items():
        rec = cli.get(sid)
        if not rec or not rec["usage"]:
            continue
        models = set()
        for g in group:
            models.update(m for m, t in g["unpriced_tok"].items() if t > 0)
        for model in models:
            if pricing.is_gateway_model(model):
                continue
            u = _usage_entry(rec["usage"], model)
            if not u:
                continue
            cli_usd = float(u.get("costUSD") or 0.0)
            ours = sum(g["models"][model]["in"] + g["models"][model]["out"]
                       + g["models"][model]["cr"] + g["models"][model]["cw"]
                       for g in group if model in g["models"])
            theirs = _usage_tokens(u)
            if (cli_usd <= 0 or ours <= 0 or abs(theirs - ours)
                    > CLI_FILL_TOLERANCE * max(theirs, ours)):
                continue
            known = sum(g["models"][model]["cost"] for g in group
                        if model in g["models"])
            uncosted = sum(g["unpriced_tok"].get(model, 0) for g in group)
            left = cli_usd - known
            if left <= 0 or uncosted <= 0:
                continue
            per_tok = left / uncosted
            rates[(sid, model)] = per_tok
            f = CLI_FILLED.setdefault(model, {"rows": 0, "calls": 0,
                                              "usd": 0.0, "sessions": 0,
                                              "fallback": False})
            f["sessions"] += 1
            # hasUnknownModelCost: the CLI had no rate of its own for some
            # model and billed it at a fallback. Its figure is then its own
            # estimate, and the notice says so.
            f["fallback"] = f["fallback"] or rec["partial"]
            f["usd"] += left
            for g in group:
                tok = g["unpriced_tok"].get(model, 0)
                if not tok:
                    continue
                add = per_tok * tok
                g["cost"] += add
                g["models"][model]["cost"] += add
                g["est"] = True
                for (m, dim, name), t in g["unpriced_attr"].items():
                    if m == model:
                        g["attr"][(dim, name)] += per_tok * t
                calls = g["unpriced_calls"].get(model, 0)
                f["rows"] += 1
                f["calls"] += calls
                e = UNPRICED.get(model)
                if e is not None:
                    e["uncosted_rows"] = max(e["uncosted_rows"] - calls, 0)
                    e["filled_rows"] = e.get("filled_rows", 0) + calls
    return rates


def pricing_check(con, cli, now=None, days=RECONCILE_DAYS):
    """This project's rate table against Claude Code's own per-model figures.

    For every recent session with a cost-state record, the record's token
    counts are billed here (pricing.cost_at plus the web search fee) and set
    beside the costUSD the CLI computed from the same counts. Summed per model
    across sessions, a gap past RECONCILE_TOLERANCE means the two disagree on
    a rate - usually a card that changed after pricing.py was last updated -
    and the notice bar names it. That is how a stale rate gets noticed.

    The counts are a session's sum, so a model with a long-prompt card
    (Haiku 5.5) cannot be billed exactly from them: it is bounded instead,
    every request short at one end and every request long at the other, and
    only a CLI figure outside that range counts as a disagreement. Sessions
    that ran fast mode or a pinned region are left out, because a session's
    sum cannot say which requests carried the surcharge either.

    Returns [{model, cli, est, pct, sessions}], worst first, for the models
    that disagree; `est` is the bound nearest the CLI's figure.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).isoformat()
    meta = {sid: (first, last) for sid, first, last in con.execute(
        "SELECT session_id, first_ts, last_ts FROM sessions")}
    surcharged = {sid for (sid,) in con.execute(
        "SELECT DISTINCT session_id FROM api_requests "
        "WHERE speed = 'fast' OR inference_geo = 'us'")}
    acc = {}
    for sid, rec in cli.items():
        first, last = meta.get(sid, (None, None))
        if not last or last < cutoff or sid in surcharged:
            continue
        for model, u in rec["usage"].items():
            if not isinstance(u, dict) or u.get("costUSD") is None:
                continue
            # The CLI has no rate of its own to agree or disagree with.
            if pricing.is_gateway_model(model):
                continue
            rate = pricing.resolve(model, first)
            if rate is None:
                continue
            provider = pricing.canonical_model(model)[1]
            inp = int(u.get("inputTokens") or 0)
            out = int(u.get("outputTokens") or 0)
            cr = int(u.get("cacheReadInputTokens") or 0)
            cc = int(u.get("cacheCreationInputTokens") or 0)
            c5 = int(u.get("cacheCreationEphemeral5mInputTokens") or 0)
            c1 = int(u.get("cacheCreationEphemeral1hInputTokens") or 0)
            fee = pricing.web_search_cost(int(u.get("webSearchRequests") or 0))
            args = (rate, inp, out, cr, c5, c1, max(cc - c5 - c1, 0),
                    provider)
            lo = pricing.cost_at(*args) + fee
            hi = (pricing.cost_at(*args, long_prompt=True) + fee
                  if rate.long_mult else lo)
            a = acc.setdefault(model.split("[")[0],
                               {"cli": 0.0, "lo": 0.0, "hi": 0.0,
                                "sessions": 0})
            a["cli"] += float(u["costUSD"])
            a["lo"] += lo
            a["hi"] += hi
            a["sessions"] += 1
    out = []
    for model, a in acc.items():
        if a["cli"] < RECONCILE_MIN_USD:
            continue
        if a["cli"] < a["lo"]:
            est = a["lo"]
        elif a["cli"] > a["hi"]:
            est = a["hi"]
        else:
            continue
        if est <= 0:
            continue
        pct = (a["cli"] - est) / est
        if abs(pct) > RECONCILE_TOLERANCE:
            out.append({"model": model, "cli": round(a["cli"], 4),
                        "est": round(est, 4), "pct": round(100 * pct, 1),
                        "sessions": a["sessions"]})
    out.sort(key=lambda d: -abs(d["pct"]))
    return out


def side_requests(con, since=None):
    """What the requests that are not the conversation cost, by kind.

    Every prompt row already includes these - they carry the prompt's id - so
    this is a breakdown of money already counted, not more of it: the CLI's
    own helpers (titles, summaries, suggestions, the web helpers) and plugin
    model calls, grouped through qs_group() rather than a WHERE on any one
    spelling. Priced the way collect() prices a row.
    """
    sql, args = _since_clause(
        """SELECT query_source, model, provider, speed, inference_geo,
                  cost_usd IS NULL, COUNT(*),
                  SUM(COALESCE(input_tokens, 0)),
                  SUM(COALESCE(output_tokens, 0)),
                  SUM(COALESCE(cache_read_tokens, 0)),
                  SUM(COALESCE(cache_5m_tokens, 0)),
                  SUM(COALESCE(cache_1h_tokens, 0)),
                  SUM(MAX(COALESCE(cache_create_tokens, 0)
                          - COALESCE(cache_5m_tokens, 0)
                          - COALESCE(cache_1h_tokens, 0), 0)),
                  SUM(cost_usd), MIN(ts),
                  SUM(COALESCE(web_search_requests, 0)), long_prompt
             FROM billed_requests WHERE 1=1""", since)
    by = {}
    for (qs, model, provider, speed, geo, nocost, n, inp, out, cr, c5, c1,
         unsplit, cost, ts, searches, long_prompt) in con.execute(
            sql + """ GROUP BY query_source, model, provider, speed,
                               inference_geo, cost_usd IS NULL,
                               substr(ts, 1, 10), long_prompt""", args):
        group = qs_group(qs)
        if group in ("main", "subagent"):
            continue
        if nocost:
            rate = pricing.resolve(model, ts, provider, speed, geo)
            cost = (0.0 if rate is None else pricing.cost_at(
                rate, inp, out, cr, c5, c1, unsplit, provider,
                long_prompt=bool(long_prompt))) + pricing.web_search_cost(
                    searches, model)
        e = by.setdefault(qs, [qs, group, 0, 0.0])
        e[2] += n
        e[3] += cost or 0.0
    rows = sorted(([q, g, n, round(c, 4)] for q, g, n, c in by.values()),
                  key=lambda x: -x[3])
    return {"by_source": rows[:12],
            "plugin": round(sum(x[3] for x in rows if x[1] == "plugin"), 4),
            "side": round(sum(x[3] for x in rows if x[1] == "side"), 4),
            "calls": sum(x[2] for x in rows)}


def gateway_spend(con, since=None):
    """What went through a gateway, per model and upstream host, or None.

    This is money billed per token, where most of a subscriber's other
    figures are list-price equivalents, so it is worth seeing on its own.
    Already inside every cost on the page. `charged` counts requests carrying
    the gateway's own charge; `cli` is what Claude Code recorded for them.
    """
    sql, args = _since_clause(
        """SELECT model, provider, upstream, COUNT(*),
                  SUM(COALESCE(input_tokens, 0)
                      + COALESCE(cache_read_tokens, 0)
                      + COALESCE(cache_create_tokens, 0)),
                  SUM(COALESCE(output_tokens, 0)), SUM(cost_usd),
                  SUM(cost_usd IS NULL), SUM(charged),
                  SUM(CASE WHEN charged THEN cost_usd END), SUM(cli_usd)
             FROM billed_requests
            WHERE (error IS NULL OR input_tokens + output_tokens > 0)
              AND """ + db.GATEWAY_SQL, since)
    rows = [{"model": m, "provider": p, "upstream": up, "calls": n,
             "inp": inp, "out": out, "cost": round(usd or 0.0, 6),
             "unpriced": nocost, "charged": charged,
             "charged_usd": round(charged_usd or 0.0, 6),
             "cli": round(cli or 0.0, 6)}
            for m, p, up, n, inp, out, usd, nocost, charged, charged_usd, cli
            in con.execute(sql + " GROUP BY model, provider, upstream", args)]
    if not rows:
        return None
    rows.sort(key=lambda g: (-g["cost"], g["model"] or "", g["upstream"] or ""))
    total = {k: sum(g[k] for g in rows)
             for k in ("calls", "unpriced", "charged")}
    total.update((k, round(sum(g[k] for g in rows), 4))
                 for k in ("cost", "charged_usd", "cli"))
    return dict(total, rows=rows)


def turn_events(con, canon, since=None):
    """Per canonical prompt: turn wall time (ms) and how many turns failed.

    Both come from session_events, which carries the prompt id. The CLI's
    own turn timer measures the whole turn including the user's own waits
    inside it (permission prompts), which is why it is shown beside the
    dashboard's request-span figure rather than replacing it.
    """
    turn_ms = defaultdict(int)
    fails = defaultdict(lambda: defaultdict(int))
    kinds = (TURN_KIND,) + TURN_FAILURE_KINDS
    sql, args = _since_clause(
        "SELECT prompt_id, kind, COUNT(*), SUM(COALESCE(value, 0)) "
        "FROM session_events WHERE prompt_id IS NOT NULL AND kind IN ("
        + ",".join("?" * len(kinds)) + ")", since, kinds)
    for pid, kind, n, total in con.execute(
            sql + " GROUP BY prompt_id, kind", args):
        cpid = canon.get(pid, pid)
        if kind == TURN_KIND:
            turn_ms[cpid] += total or 0
        else:
            fails[cpid][kind] += n
    return turn_ms, fails


def session_hooks(con, since=None):
    """session_id -> [Stop hooks run, hook failures].

    'stop_hooks' is the transcript's stop_hook_summary: `value` is how many
    hooks ran, `detail` is NULL when they all succeeded or "N error(s): ..."
    when some failed. 'hook_error' is telemetry's: one row per failed hook of
    any kind (PreToolUse as much as Stop). The two overlap on Stop hooks and
    nothing says which telemetry row a summary already counted, so failures
    are the larger of the two tallies - never double-counted, and a lower
    bound when both sources saw different failures.
    """
    hooks = {}
    loose = defaultdict(int)
    sql, args = _since_clause(
        "SELECT session_id, kind, value, detail FROM session_events "
        "WHERE session_id IS NOT NULL AND kind IN ("
        + ",".join("?" * len(HOOK_KINDS)) + ")", since, HOOK_KINDS)
    for sid, kind, value, detail in con.execute(sql, args):
        if kind == "stop_hooks":
            h = hooks.setdefault(sid, [0, 0])
            h[0] += value or 0
            if detail:
                m = _LEADING_INT.match(str(detail))
                h[1] += int(m.group(1)) if m else 1
        else:
            loose[sid] += 1
    for sid, n in loose.items():
        h = hooks.setdefault(sid, [0, 0])
        h[1] = max(h[1], n)
    return hooks


_LEADING_INT = re.compile(r"\s*(\d+)")


_GATEWAY_PREFIX = re.compile(r"^[a-z0-9_.-]+/(?=claude-)")


def _model_key(model):
    """A model id with the decorations that do not change the model taken
    off: a "[1m]" context suffix, case, and a gateway's spelling of a Claude
    model ("anthropic/claude-sonnet-5.5" is claude-sonnet-5-5)."""
    m = model.split("[")[0].strip().lower()
    if _GATEWAY_PREFIX.match(m):
        m = _GATEWAY_PREFIX.sub("", m).replace(".", "-")
    return m


def _same_model(requested, served):
    """Did the request get the model it asked for?

    The CLI records what was asked for in whatever form it was asked - an
    alias ("opus", "sonnet[1m]") as often as a full id - so an alias counts
    as satisfied by any model of that family, and two full ids are the same
    model when they resolve to the same rate-table entry (a dated snapshot
    and its undated name, say). Two ids neither table knows must match
    exactly.
    """
    if not requested or not served:
        return True
    req, srv = _model_key(requested), _model_key(served)
    if req == srv:
        return True
    if "-" not in req and "/" not in req:   # an alias: "opus", "haiku"
        return req in srv
    a = pricing.base_model(req)
    b = pricing.base_model(srv)
    return bool(a and b and a == b)


def request_details(con, canon, since=None):
    """Per canonical prompt: what its requests did besides spend tokens.

    {pid: {"think_ms", "iter_n", "iter_max", "sub": [[asked, got, n]],
    "adv": [model, ...]}} - thinking time, requests that ran more than one
    server-side iteration, requests served by a model other than the one
    asked for, and the configured advisor model where it is not the model
    doing the work. Only prompts with something to say are present.
    """
    out = {}
    sql, args = _since_clause(
        """SELECT prompt_id, requested_model, model, advisor_model,
                  SUM(COALESCE(thinking_ms, 0)),
                  SUM(CASE WHEN iterations > 1 THEN 1 ELSE 0 END),
                  MAX(COALESCE(iterations, 0)), COUNT(*)
             FROM api_requests
            WHERE prompt_id IS NOT NULL
              AND (requested_model IS NOT NULL OR advisor_model IS NOT NULL
                   OR thinking_ms IS NOT NULL OR iterations > 1)""", since)
    for (pid, asked, got, adv, think, iter_n, iter_max, n) in con.execute(
            sql + " GROUP BY prompt_id, requested_model, model, advisor_model",
            args):
        cpid = canon.get(pid, pid)
        d = out.setdefault(cpid, {"think_ms": 0, "iter_n": 0, "iter_max": 0,
                                  "sub": [], "adv": []})
        d["think_ms"] += think or 0
        d["iter_n"] += iter_n or 0
        d["iter_max"] = max(d["iter_max"], iter_max or 0)
        if asked and got and not _same_model(asked, got):
            d["sub"].append([asked, got, n])
        # advisorModel is the configured advisor, recorded on every request
        # whether or not it was consulted - on real transcripts mostly the
        # serving model itself. Only an advisor other than the model doing
        # the work says anything.
        if adv and got and not _same_model(adv, got) and adv not in d["adv"]:
            d["adv"].append(adv)
    return {p: d for p, d in out.items()
            if d["think_ms"] or d["iter_n"] or d["sub"] or d["adv"]}


def model_status(models, today=None):
    """{model: [status, date]} for the models that are retired or have a
    retirement announced - an id with nothing to say is left out.

    `status` is pricing.status(): "retired" once the date has passed (or for
    a model retired before dates were recorded, whose date is None), "active"
    for an announced date still ahead. The page says "retired" or "retiring
    <date>" beside the model, so a line that stops is explained rather than
    left a mystery.
    """
    out = {}
    for m in sorted(models):
        st = pricing.status(m, today)
        when = pricing.retired_on(m)
        if st == "retired" or when:
            out[m] = [st, when]
    return out


def agent_identity(con):
    """agent_id -> (subagent type, the model it actually ran on).

    `agents.agent_id` is what api_requests.agent_name and
    tool_calls.agent_name carry, so the opaque id a row collected can be
    traded for the type that was launched and the model it resolved to.
    """
    agent_meta = {}
    for aid, kind, resolved, requested in con.execute(
            "SELECT agent_id, subagent_type, resolved_model, requested_model "
            "FROM agents"):
        agent_meta[aid] = (kind, resolved or requested)
    return agent_meta


def subagent_cache_ttl(con):
    """session_id -> "5m"/"1h", whichever tier this session's subagents
    wrote more cache into. Both query_source spellings count - see
    db.SUBAGENT_QS_SQL, which is why this is not a bare literal.
    """
    subagent_ttl = {}
    for sid, c5, c1 in con.execute(
            "SELECT session_id, SUM(COALESCE(cache_5m_tokens, 0)), "
            "SUM(COALESCE(cache_1h_tokens, 0)) FROM api_requests "
            "WHERE " + SUBAGENT_QS_SQL + " GROUP BY session_id"):
        if (c5 or 0) or (c1 or 0):
            subagent_ttl[sid] = "5m" if (c5 or 0) >= (c1 or 0) else "1h"
    return subagent_ttl


def collect(con, since=None):
    """Aggregate the DB into per-prompt rows + current-window stats.

    `since` is an ISO timestamp lower bound applied to every table this reads,
    so a caller that only wants a fortnight (digest.py) does not pay for a
    year. It is a *prefilter*, not a window: a prompt whose own timestamp
    falls before `since` loses the requests that came after it, so callers
    pass a margin and do their own windowing on the rows that come back.

    Everything that is not a per-prompt row - the context series, cache-miss
    classification, billing blocks, error rates, overhead - lands in EXTRAS.
    """
    UNPRICED.clear()
    EXTRAS.clear()
    # Display name for a project: the basename of the session's working
    # directory (portable), falling back to the transcript-folder slug.
    #
    # Sessions from anywhere but the primary ~/.claude carry a source_label
    # (a remote host name, or a second .claude* directory). That label is
    # prepended here because cwd basenames collide freely across machines -
    # every box has a `src` or a `web` - and because the origin is worth
    # seeing. Stored project slugs are already qualified by the ingester, so
    # slug_display keys stay unique per source.
    (session_project, session_kind, session_title, session_meta,
     slug_display) = session_lookups(con)
    canon = resolve_map(con)

    rows = {}

    def new_row(pid):
        return {
            "id": pid, "ts": "", "project": "?", "session": None,
            "text": "", "injected": 0,
            "models": defaultdict(lambda: {"in": 0, "out": 0, "cr": 0, "cw": 0,
                                           "cost": 0.0, "calls": 0}),
            "tools": defaultdict(int), "agents": set(),
            # Skill invocations, by the skill's own name. A Skill call is also
            # a tool call and stays in "tools" as `Skill:<name>` with its cost
            # share; this is the same fact keyed so the page can ask "which
            # skills ran here" without parsing a display label back apart.
            "skills": defaultdict(int),
            "api_calls": 0, "cost": 0.0, "est": False, "last_ts": "",
            "files": defaultdict(lambda: [0, 0]), "chars": 0, "agent_out": 0,
            "comp": [0.0, 0.0, 0.0, 0.0],  # $: cache_read, cache_write, output, uncached_in
            "alt": 0.0,                    # counterfactual: same traffic, no caching
            # v2 payload fields
            "effort_calls": defaultdict(int), "thinking": 0, "fast_calls": 0,
            "errors": 0, "max_tokens_stops": 0, "web_searches": 0,
            "peak_ctx": 0, "tool_bytes": defaultdict(int),
            # Internal to collect(): true once any of this prompt's requests
            # ran on a model the rate table does not know, so its $0.00 is an
            # absence rather than a measurement. Never reaches the payload -
            # the notice bar names the models from UNPRICED instead - but the
            # run_cost repricing below has to see it.
            "unpriced": False,
            # Internal: true once a request of this prompt used a gateway.
            "gateway": False,
            # Cost by what drove the request - a skill, a plugin, an MCP
            # server - keyed (dimension, name). Summed by the same pricing
            # path as `cost`, so it scales with it when the row is repriced.
            "attr": defaultdict(float),
            # Internal: tokens and requests on an unpriced model that carry no
            # cost at all, per model, and the same tokens by attribution, so
            # fill_from_cli_cost() can hand them a share of what Claude Code
            # measured for that model.
            "unpriced_tok": defaultdict(int),
            "unpriced_calls": defaultdict(int),
            "unpriced_attr": defaultdict(int),
        }

    # prompts.kind says who spoke: a person ("human", or NULL on files older
    # than the marker), or the harness on someone's behalf - a slash command,
    # a scheduled or /loop run, a teammate, a background agent reporting back.
    # Those last are folded onto the human prompt before them (see
    # resolve_map), so a row carries its own kind only when it stood alone,
    # and a count of what was folded into it otherwise.
    folded_kinds = defaultdict(lambda: defaultdict(int))
    prompt_sql, prompt_args = _since_clause(
        "SELECT prompt_id, session_id, project, ts, text, injected, kind "
        "FROM prompts WHERE 1=1", since)
    for pid, sid, project, ts, text, injected, pkind in con.execute(
            prompt_sql, prompt_args):
        target = canon.get(pid, pid)
        if target != pid:
            # injected + folded; its usage lands on the canonical row
            if pkind and pkind != HUMAN_KIND:
                folded_kinds[target][pkind] += 1
            continue
        r = new_row(pid)
        r.update(ts=ts or "", last_ts=ts or "", session=sid,
                 project=project or session_project.get(sid) or "?",
                 text=(text or "")[:MAX_TEXT], injected=injected,
                 pkind=pkind if pkind != HUMAN_KIND else None)
        rows[pid] = r

    def bucket(pid):
        target = canon.get(pid, pid)
        if target not in rows:
            r = new_row(target)
            r["text"] = "(prompt text unavailable)"
            rows[target] = r
        return rows[target]

    resolve = pricing.resolve
    cost_at = pricing.cost_at

    # API usage is aggregated in SQLite, not in Python. Everything a prompt row
    # needs from api_requests is a sum over (prompt, session, model, provider,
    # agent, priced-or-not, day), and there are two orders of magnitude fewer of
    # those than there are requests - 1.1k groups for 38k requests on the
    # benchmark tree. The day is in the key so promotional pricing, which turns
    # over at a date boundary, still applies exactly.
    orphan_ts = {}
    providers = defaultdict(int)
    req_sql, req_args = _since_clause(
        """SELECT prompt_id, session_id, model, provider, agent_name,
                  cost_usd IS NULL, MAX(cost_est), effort, speed,
                  inference_geo, COUNT(*),
                  SUM(COALESCE(input_tokens, 0)),
                  SUM(COALESCE(output_tokens, 0)),
                  SUM(COALESCE(cache_read_tokens, 0)),
                  SUM(COALESCE(cache_create_tokens, 0)),
                  SUM(COALESCE(cache_5m_tokens, 0)),
                  SUM(COALESCE(cache_1h_tokens, 0)),
                  SUM(MAX(COALESCE(cache_create_tokens, 0)
                          - COALESCE(cache_5m_tokens, 0)
                          - COALESCE(cache_1h_tokens, 0), 0)),
                  SUM(cost_usd), MIN(ts), MAX(ts),
                  SUM(COALESCE(thinking_tokens, 0)),
                  SUM(COALESCE(web_search_requests, server_tool_requests, 0)),
                  SUM(COALESCE(web_search_requests, 0)),
                  SUM(CASE WHEN stop_reason = 'max_tokens' THEN 1 ELSE 0 END),
                  MAX(CASE WHEN """ + MAIN_QS_SQL + """
                           THEN COALESCE(context_tokens, 0) ELSE 0 END),
                  long_prompt, skill, plugin, mcp_server,
                  MAX(COALESCE(context_tokens, 0))
           FROM billed_requests WHERE prompt_id IS NOT NULL""", since)
    # Web searches: the real count where the request recorded one (v11's
    # web_search_requests), else server_tool_requests, which is what was
    # shown before and over-counts by every web fetch. Only the real count
    # is billed - $0.01 a search - and only on rows costed here: an OTel
    # row's cost_usd is the CLI's own figure, which already includes it.
    #
    # skill / plugin / mcp_server join the key so a prompt's cost can be
    # broken down by what drove each request. They are NULL on almost every
    # request, so the group count barely moves.
    # Peak context is the main conversation's window, not a subagent's: a
    # subagent runs against its own, so its context_tokens is not a reading of
    # the window this prompt was filling. cache_scan() filters the session's
    # figure the same way and the session row takes the max of the two, so
    # without this a session's "Peak context" could report a subagent's window
    # as the main thread's. It is a CASE rather than a WHERE because every
    # other column here does want the subagent's requests - they are this
    # prompt's tokens and this prompt's cost.
    # effort/speed/inference_geo join the key because they move the price:
    # fast mode is billed at 2x and a pinned US region at 1.1x, so a group
    # that mixed them would be costed at whichever one the row happened to
    # carry. They are near-constant within a session, so the group count
    # barely moves. Whether each request was a long prompt joins it too: a
    # model with a long-prompt card bills by each request's own size, which a
    # sum over the group cannot say (db.billed_requests). cost_est does so
    # that a gateway's own charge is not marked estimated by its neighbours.
    for (pid, sid, model, provider, agent, nocost, est, effort, speed, geo,
         calls, inp, out, cr, cw, c5, c1, unsplit, cost, ts_min, ts_max, thinking,
         searches_shown, searches, max_stops, peak_ctx, long_prompt, skill,
         plugin, mcp, prompt_size) in con.execute(
            req_sql + """
               GROUP BY prompt_id, session_id, model, provider, agent_name,
                        cost_usd IS NULL, cost_est, effort, speed,
                        inference_geo, substr(ts, 1, 10), long_prompt, skill,
                        plugin, mcp_server""",
            req_args):
        long_prompt = bool(long_prompt)
        if provider:
            providers[provider] += calls
        r = bucket(pid)
        via_gateway = (provider in pricing.GATEWAY_PROVIDERS
                       or pricing.is_gateway_model(model))
        r["gateway"] = r["gateway"] or via_gateway
        if r["project"] == "?" and sid in session_project:
            r["project"] = session_project[sid] or "?"
        m = r["models"][model]
        m["in"] += inp
        m["out"] += out
        m["cr"] += cr
        m["cw"] += cw
        m["calls"] += calls
        r["api_calls"] += calls
        if effort:
            r["effort_calls"][effort] += calls
        if speed == "fast":
            r["fast_calls"] += calls
        r["thinking"] += thinking or 0
        r["web_searches"] += searches_shown or 0
        r["max_tokens_stops"] += max_stops or 0
        if (peak_ctx or 0) > r["peak_ctx"]:
            r["peak_ctx"] = peak_ctx or 0
        # prompt_size is the group's largest, and every request in the group
        # is in the same tier, so it picks the right gateway card for all.
        rate = resolve(model, ts_min, provider, speed, geo, prompt_size)
        drivers = [d for d in (("skill", skill), ("plugin", plugin),
                               ("mcp", mcp)) if d[1]]
        if rate is None:
            note_unpriced(model, inp + out + cr + cw,
                          uncosted=bool(nocost), provider=provider,
                          calls=calls)
            r["unpriced"] = True
            if nocost:
                r["unpriced_tok"][model] += inp + out + cr + cw
                r["unpriced_calls"][model] += calls
                for d in drivers:
                    r["unpriced_attr"][(model,) + d] += inp + out + cr + cw
        if nocost:
            cost = (0.0 if rate is None else cost_at(
                rate, inp, out, cr, c5, c1, unsplit, provider,
                long_prompt=long_prompt)) + pricing.web_search_cost(
                    searches, model)
        if est:
            r["est"] = True
        m["cost"] += cost
        r["cost"] += cost
        for d in drivers:
            r["attr"][d] += cost or 0.0
        # Cost components from the pricing table; when the CLI reported an
        # authoritative total, scale the split so components sum to it.
        if rate is not None:
            pi, po = pricing.prices(rate, long_prompt=long_prompt)
            c_read = cr * pi * rate.cache_read_mult / 1e6
            # The same per-provider multiplier for unsplit writes that cost_at
            # used for the total, or the split would not sum to it.
            c_write = cache_write_cost(rate, c5, c1, unsplit, provider,
                                       long_prompt)
            c_out = out * po / 1e6
            c_in = inp * pi / 1e6
            est_total = sum((c_read, c_write, c_out, c_in))
            alt = ((cr + cw + inp) * pi + out * po) / 1e6
            if est_total > 0 and (cost > 0 or via_gateway):
                f = cost / est_total
                if via_gateway:
                    # A discount or a free request is not a caching saving,
                    # so the no-caching figure is put on the same basis.
                    alt *= f
                c_read *= f
                c_write *= f
                c_out *= f
                c_in *= f
            rc = r["comp"]
            rc[0] += c_read
            rc[1] += c_write
            rc[2] += c_out
            rc[3] += c_in
            r["alt"] += alt
        if agent:
            r["agents"].add(agent)
            r["agent_out"] += out
        if ts_max and ts_max > r["last_ts"]:
            r["last_ts"] = ts_max
        if ts_min:
            prev = orphan_ts.get(r["id"])
            if prev is None or ts_min < prev:
                orphan_ts[r["id"]] = ts_min

    # A prompt whose own row never reached the DB takes its start time from its
    # earliest request.
    for rid, t in orphan_ts.items():
        r = rows[rid]
        if not r["ts"]:
            r["ts"] = t

    tool_sql, tool_args = _since_clause(
        "SELECT prompt_id, tool_name, detail, agent_name, COUNT(*), "
        "SUM(COALESCE(result_bytes, 0)), SUM(COALESCE(is_error, 0)) "
        "FROM tool_calls WHERE prompt_id IS NOT NULL", since)
    for pid, name, detail, agent, n, rbytes, errs in con.execute(
            tool_sql + " GROUP BY prompt_id, tool_name, detail, agent_name",
            tool_args):
        r = bucket(pid)
        display = f"Skill:{detail}" if (name == "Skill" and detail) else (name or "?")
        if name == "Skill":
            # An OTel tool_result knows the tool is Skill but not which skill;
            # the transcript carries the name and fills the NULL on the next
            # ingest. Until it does, the invocation is counted under "?" -
            # a skill ran and we cannot yet say which, which is a different
            # statement from no skill having run.
            r["skills"][detail or "?"] += n
        r["tools"][display] += n
        r["tool_bytes"][display] += rbytes or 0
        r["errors"] += errs or 0
        if agent:
            r["agents"].add(agent)

    edit_sql, edit_args = _since_clause(
        """SELECT prompt_id, file_path, SUM(COALESCE(lines_added, 0)),
                  SUM(COALESCE(lines_removed, 0)),
                  SUM(COALESCE(chars_added, 0)), agent_name
           FROM edits WHERE prompt_id IS NOT NULL""", since)
    for pid, path, add, rem, chars, agent in con.execute(
            edit_sql + " GROUP BY prompt_id, file_path, agent_name",
            edit_args):
        r = bucket(pid)
        f = r["files"][path or "?"]
        f[0] += add
        f[1] += rem
        r["chars"] += chars
        if agent:
            r["agents"].add(agent)

    # A CLI-reported session cost is exact, but only for runs that finished
    # and reported one. Spending it when it covers fewer runs than the session
    # actually has would silently under-report, so it is applied only where
    # the run count matches the prompts we found - otherwise the estimate,
    # which at least covers everything, stands.
    emitted = defaultdict(list)
    for r in rows.values():
        if (r["api_calls"] or r["tools"]) and r["session"]:
            emitted[r["session"]].append(r)
    factors = {}
    repriced = reprice_from_run_cost(con, emitted, factors)
    REPRICED["rows"] = repriced
    # After the run_cost repricing, which leaves any session with an unpriced
    # prompt alone - so the two never both scale the same row.
    cli = load_cli_costs(con)
    fill_rates = fill_from_cli_cost(cli, emitted)

    agent_meta = agent_identity(con)
    turn_ms, turn_fails = turn_events(con, canon, since)
    details = request_details(con, canon, since)

    per_prompt_cache, per_session_cache, ctx_series = cache_scan(con, since,
                                                                 canon)

    out_rows = []
    for r in rows.values():
        if not r["api_calls"] and not r["tools"]:
            continue
        wall = None
        t0, t1 = parse_ts(r["ts"]), parse_ts(r["last_ts"])
        if t0 and t1 and t1 >= t0:
            wall = round((t1 - t0).total_seconds())
        models = [
            dict(v, model=k, cost=round(v["cost"], 6)) for k, v in
            sorted(r["models"].items(), key=lambda kv: (-kv[1]["out"], kv[0]))
        ]
        file_list = heapq.nlargest(
            40, ([p, a, d] for p, (a, d) in r["files"].items()),
            key=lambda x: (x[1] + x[2], x[0]))
        project = slug_display.get(r["project"],
                                   session_project.get(r["session"],
                                                       r["project"] or "?"))
        kind = session_kind.get(r["session"])
        if kind is None:      # prompt whose session never made it into the DB
            kind = (COWORK_KIND
                    if project.startswith(sources.COWORK_LABEL + "/")
                    else CODE_KIND)
        tools = sorted(r["tools"].items(), key=lambda kv: (-kv[1], kv[0]))
        skills = sorted(r["skills"].items(), key=lambda kv: (-kv[1], kv[0]))
        # What a tool cost, as far as anything can say. A tool's result enters
        # the context once and is then re-read on every later request of the
        # turn, so the turn's whole input-side bill (cache read + cache write +
        # uncached input) is shared out in proportion to result bytes. It is a
        # share-out, not a measurement: the totals are exact, the split is an
        # attribution, and a tool whose result was never recorded falls back to
        # its share of the call count.
        input_cost = r["comp"][0] + r["comp"][1] + r["comp"][3]
        total_bytes = sum(r["tool_bytes"].values())
        total_calls = sum(n for _, n in tools)
        tool_attrib = []
        for name, n in tools:
            rb = r["tool_bytes"].get(name, 0)
            if total_bytes:
                share = rb / total_bytes
            else:
                share = (n / total_calls) if total_calls else 0.0
            tool_attrib.append([name, n, rb, round(input_cost * share, 6)])
        misses, miss_cost = per_prompt_cache.get(r["id"], (0, 0.0))
        agent_ids = sorted(r["agents"])
        efforts = r["effort_calls"]
        row = {
            "id": r["id"],
            "ts": r["ts"],
            "project": project,
            "kind": kind,
            "text": r["text"],
            "models": models,
            "tools": tools,
            "skills": skills,
            "agents": agent_ids,
            "agent_info": [[a, agent_meta.get(a, (None, None))[0],
                            agent_meta.get(a, (None, None))[1]]
                           for a in agent_ids],
            "session": r["session"],
            "conv": None,
            "effort": (max(efforts.items(), key=lambda kv: (kv[1], kv[0]))[0]
                       if efforts else None),
            "thinking": r["thinking"],
            "fast_calls": r["fast_calls"],
            "errors": r["errors"],
            "max_tokens_stops": r["max_tokens_stops"],
            "web_searches": r["web_searches"],
            "peak_ctx": r["peak_ctx"],
            "misses": misses,
            "cache_miss_cost": round(miss_cost, 6),
            "tool_attrib": tool_attrib,
            "api_calls": r["api_calls"],
            "cost": round(r["cost"], 4),
            "est": r["est"],
            "wall_s": wall,
            "out": sum(m["out"] for m in models),
            "inp": sum(m["in"] + m["cr"] + m["cw"] for m in models),
            "cr": sum(m["cr"] for m in models),
            "agent_out": r["agent_out"],
            "files": len(r["files"]),
            "ladd": sum(a for a, _ in r["files"].values()),
            "lrem": sum(d for _, d in r["files"].values()),
            "chars": r["chars"],
            "file_list": file_list,
            "comp": [round(c, 4) for c in r["comp"]],
            "alt": round(r["alt"], 4),
            # [dimension, name, USD], dearest first: "skill", "plugin" or
            # "mcp". A request can carry all three (a plugin's skill calling
            # its MCP server), so the dimensions overlap and are never summed.
            "attr": sorted(([d, n, round(c, 6)] for (d, n), c
                            in r["attr"].items() if c > 0),
                           key=lambda a: (-a[2], a[0], a[1])),
            "turn_ms": turn_ms.get(r["id"]) or None,
            "fails": sorted(([k, n] for k, n in
                             (turn_fails.get(r["id"]) or {}).items()),
                            key=lambda kv: (-kv[1], kv[0])),
            # A prompt in a background session (sessions.session_kind 'bg')
            # was not typed into a conversation anyone was watching; it is
            # labelled so even when the turn itself carries no other kind.
            "pkind": r.get("pkind") or (
                BACKGROUND_KIND if session_meta.get(r["session"], {}).get(
                    "skind") in BACKGROUND_SESSION_KINDS else None),
            "folded": sorted(([k, n] for k, n in
                              (folded_kinds.get(r["id"]) or {}).items()),
                             key=lambda kv: (-kv[1], kv[0])),
            "rq": details.get(r["id"]),
        }
        title = session_title.get(r["session"])
        if title and title != project:
            row["title"] = title
        out_rows.append(row)
    out_rows.sort(key=lambda r: r["ts"], reverse=True)
    warn_unpriced()
    PROVIDERS.clear()
    PROVIDERS.update(providers)

    blocks, burn = compute_blocks(con, factors=factors, fill_rates=fill_rates)
    subagent_ttl = subagent_cache_ttl(con)
    models_seen = {m["model"] for r in out_rows for m in r["models"]
                   if m["model"]}
    EXTRAS.update({
        "cli_cost": cli,
        "cli_filled": {m: dict(v) for m, v in CLI_FILLED.items()},
        "pricing_check": pricing_check(con, cli),
        "side": side_requests(con, since),
        "hooks": session_hooks(con, since),
        "pr_links": pr_links(con),
        "web_search_sessions": web_search_sessions(con, since),
        "model_status": model_status(models_seen),
        "ctx": ctx_series,
        "agent_spans": agent_spans(con, since),
        "session_cache": per_session_cache,
        "session_meta": session_meta,
        "session_title": session_title,
        "subagent_ttl": subagent_ttl,
        "blocks": blocks,
        "burn": burn,
        "errors": tool_errors(con, since),
        "overhead": tool_overhead(con, since),
        "cost_basis": cost_basis(con, since),
        "gateway": gateway_spend(con, since),
    })
    return out_rows, current_window(blocks)


def web_search_sessions(con, since=None):
    """session_id -> WebSearch tool calls, for the sessions that made any."""
    sql, args = _since_clause(
        "SELECT session_id, COUNT(*) FROM tool_calls "
        "WHERE session_id IS NOT NULL AND tool_name = ?", since,
        (WEB_SEARCH_TOOL,))
    return dict(con.execute(sql + " GROUP BY session_id", args))


def pr_links(con):
    """session_id -> [[url, "repo#number"], ...] for the PRs a session
    opened or worked on. Only http(s) URLs: the page turns these into links,
    and a `javascript:` one would be a script the transcript planted."""
    out = defaultdict(list)
    for sid, url, number, repo, _ in con.execute(
            "SELECT session_id, url, number, repo, ts FROM pr_links "
            "ORDER BY session_id, ts, url"):
        if not url or not str(url).lower().startswith(("https://", "http://")):
            continue
        label = (f"{repo}#{number}" if repo and number is not None
                 else f"#{number}" if number is not None else url)
        out[sid].append([url, label])
    return dict(out)


def session_rows(out_rows, redact=False):
    """One row per session, aggregated from the prompt rows being embedded.

    Built from the rows rather than from SQL so a session's cost is exactly
    the sum of the costs the page shows for it, repricing and all - a session
    total that disagreed with its own prompts would be worse than none.
    """
    cache = EXTRAS.get("session_cache") or {}
    meta = EXTRAS.get("session_meta") or {}
    titles = EXTRAS.get("session_title") or {}
    ttl = EXTRAS.get("subagent_ttl") or {}
    cli = EXTRAS.get("cli_cost") or {}
    hooks = EXTRAS.get("hooks") or {}
    prs = EXTRAS.get("pr_links") or {}
    searched = EXTRAS.get("web_search_sessions") or {}
    acc = {}
    for r in out_rows:
        sid = r.get("session")
        if not sid:
            continue
        s = acc.get(sid)
        if s is None:
            s = acc[sid] = {
                "id": sid, "title": titles.get(sid), "project": r["project"],
                "kind": r["kind"], "start": r["ts"], "end": r["ts"],
                "prompts": 0, "calls": 0, "cost": 0.0, "est": False,
                "out": 0, "inp": 0, "cr": 0, "cw": 0, "uncached": 0,
                "models": set(), "effort": defaultdict(int), "peak_ctx": 0,
                "first_ts": r["ts"], "first_text": r["text"],
            }
        s["prompts"] += 1
        s["calls"] += r["api_calls"]
        s["cost"] += r["cost"]
        s["est"] = s["est"] or r["est"]
        s["out"] += r["out"]
        s["inp"] += r["inp"]
        s["cr"] += r["cr"]
        for m in r["models"]:
            s["cw"] += m["cw"]
            s["uncached"] += m["in"]
            if m["model"]:
                s["models"].add(m["model"])
        if r["effort"]:
            s["effort"][r["effort"]] += r["api_calls"] or 1
        if r["peak_ctx"] > s["peak_ctx"]:
            s["peak_ctx"] = r["peak_ctx"]
        if r["ts"] and r["ts"] < s["first_ts"]:
            s["first_ts"], s["first_text"] = r["ts"], r["text"]
        if r["ts"]:
            s["start"] = min(s["start"] or r["ts"], r["ts"])
            s["end"] = max(s["end"] or r["ts"], r["ts"])
    out = []
    for sid, s in acc.items():
        c = cache.get(sid) or {}
        m = meta.get(sid) or {}
        denom = s["cr"] + s["cw"] + s["uncached"]
        out.append({
            "id": sid,
            # A title is the CLI's summary of the conversation - as revealing
            # as the prompt it was written from - so it goes with the text.
            "title": None if redact else s["title"],
            "project": s["project"],
            "kind": s["kind"],
            "start": m.get("first_ts") or s["start"],
            "end": m.get("last_ts") or s["end"],
            "prompts": s["prompts"],
            "calls": s["calls"],
            "cost": round(s["cost"], 4),
            "est": s["est"],
            "out": s["out"],
            "inp": s["inp"],
            "cr": s["cr"],
            "cw": s["cw"],
            "hit": round(s["cr"] / denom, 4) if denom else 0.0,
            "models": sorted(s["models"]),
            "switches": c.get("switches", 0),
            "effort": (max(s["effort"].items(), key=lambda kv: (kv[1], kv[0]))[0]
                       if s["effort"] else None),
            "compactions": c.get("compactions", 0),
            "peak_ctx": max(s["peak_ctx"], c.get("peak_ctx", 0)),
            "misses": c.get("misses", 0),
            "miss_cost": round(c.get("miss_cost", 0.0), 6),
            "subagent_ttl": ttl.get(sid),
            "first_prompt_text": "" if redact else (s["first_text"] or "")[:400],
            # Claude Code's own running total for the whole session (its
            # cost-state record), beside the estimate above, which covers
            # only the prompts on the page. It is a lower bound - a run that
            # exited without writing a record is missing from every later
            # total - and `cli_part` (hasUnknownModelCost) means part of it
            # is the CLI's fallback-rate guess for a model it cannot price.
            "cli_cost": (round(cli[sid]["cost"], 4)
                         if sid in cli and cli[sid]["cost"] is not None
                         else None),
            "cli_part": 1 if cli.get(sid, {}).get("partial") else 0,
            "entry": m.get("entry"),
            "skind": m.get("skind"),
            "account": m.get("account"),
            "parent": m.get("parent"),
            "via": m.get("via"),
            "hooks": (hooks.get(sid) or [0, 0])[0],
            "hook_err": (hooks.get(sid) or [0, 0])[1],
            "prs": prs.get(sid) or [],
            # 1 when Claude Code's figure is above this page's estimate and
            # the session used WebSearch, whose own model requests only the
            # CLI and telemetry ever see: the page says that is the likely
            # reason, in words, rather than putting a number on it.
            # A session with a fallback-priced model has a better one.
            "ws_gap": 1 if (sid in cli and cli[sid]["cost"] is not None
                            and not cli[sid]["partial"]
                            and searched.get(sid)
                            and cli[sid]["cost"] > s["cost"]
                            * (1 + CLI_GAP_TOLERANCE)) else 0,
        })
    out.sort(key=lambda s: (s["start"] or ""), reverse=True)
    return out


def ctx_points(keep_sessions):
    """The context series for `keep_sessions`, capped at CTX_CAP points.

    Past the cap whole sessions go, oldest first: half a session's context
    curve is a misleading picture, where a missing session is an honest one
    as long as the page says how many went. The kept sessions are the newest
    contiguous run - the first one that does not fit ends it, rather than a
    smaller, older session slipping in behind it, so "the oldest were left
    out" is literally true. Returns (points, dropped).
    """
    series = EXTRAS.get("ctx") or {}
    order = []
    for sid in keep_sessions:
        pts = series.get(sid)
        if pts:
            order.append((pts[0][0] or 0, sid, pts))
    # Newest session first. The key is explicit because a tie on the start
    # time would otherwise fall through to comparing the point lists, which
    # can hold a None and would raise rather than sort.
    order.sort(key=lambda o: (o[0], o[1]), reverse=True)
    kept, total, dropped = [], 0, 0
    for i, (_, sid, pts) in enumerate(order):
        if total + len(pts) > CTX_CAP:
            dropped = len(order) - i
            break
        total += len(pts)
        for p in pts:
            kept.append([sid] + p)
    kept.sort(key=lambda p: (p[0], p[1] or 0))
    return kept, dropped


# ---------------------------------------------------------------------------
# Payload compaction.
#
# The browser re-parses this payload on every load and every auto-refresh, and
# the receiver rewrites the file about once a minute, so its size is a running
# cost rather than a one-off. Three things dominate it and none of them carry
# information: the key names, repeated once per row; the strings (project,
# model id, tool, agent, file path) that repeat across thousands of rows; and
# four fields that are exact sums of the per-model breakdown sitting next to
# them. So rows go out column-oriented, against a shared string table, with the
# derived fields dropped - and template.html puts the rows back together in one
# pass before any other code sees them.
# ---------------------------------------------------------------------------
COLUMNS = ("ts", "project", "kind", "text", "models", "tools", "agents",
           "cost", "est", "wall_s", "agent_out", "files", "ladd", "lrem",
           "chars", "file_list", "comp", "alt", "title",
           # v2
           "session", "conv", "effort", "thinking", "fast_calls", "errors",
           "max_tokens_stops", "web_searches", "peak_ctx", "misses",
           "cache_miss_cost", "tool_attrib",
           # v3
           "skills",
           # v4 (schema v11): cost by skill/plugin/MCP server, the CLI's turn
           # timer, turns that ended badly, who spoke, and request detail.
           # All sparse - empty on most rows - and sent as 0 when empty on
           # every row (the "nothing to carry" sentinel title/conv use).
           "attr", "turn_ms", "fails", "pkind", "folded", "rq")

# compact()'s optional columns: sent as 0 when no row has anything in them.
SPARSE_COLUMNS = ("title", "conv")
# The v4 columns are empty on almost every row, so a dense array of them would
# be mostly nulls; they go out as [row index, value] pairs instead (or 0 when
# there are none), and rehydrate() spreads them back over the rows.
PAIR_COLUMNS = ("attr", "turn_ms", "fails", "pkind", "folded", "rq")


def _absent(v):
    """None or an empty list. Not falsiness: a string-table index can be 0."""
    return v is None or (isinstance(v, list) and not v)

# Column order of the `sessions` and `ctx` tables, which go out in the same
# column-oriented form as the rows and against the same string table. The
# template's rehydrate() turns each back into an array of objects using
# exactly these names, so adding one here is enough to make it visible.
SESSION_COLUMNS = ("id", "title", "project", "kind", "start", "end",
                   "prompts", "calls", "cost", "est", "out", "inp", "cr",
                   "cw", "hit", "models", "switches", "effort", "compactions",
                   "peak_ctx", "misses", "miss_cost", "subagent_ttl",
                   "first_prompt_text",
                   # v11
                   "cli_cost", "cli_part", "entry", "skind", "account",
                   "parent", "via", "hooks", "hook_err", "prs", "ws_gap")
# The v11 session columns are blank on any install whose CLI predates them,
# so a column with nothing in it costs one 0 rather than a row of nulls.
SESSION_SPARSE_COLS = ("cli_cost", "cli_part", "entry", "skind", "account",
                       "parent", "via", "hooks", "hook_err", "prs", "ws_gap")
SESSION_STR_COLS = ("id", "title", "project", "kind", "effort",
                    "subagent_ttl", "entry", "skind", "account", "parent",
                    "via")

# What one point of the context series means once rehydrated. The wire form
# is smaller than this (see compact_ctx); the template puts it back.
CTX_COLUMNS = ("session", "t", "ctx", "cr", "cw", "model", "miss", "cause",
               "event", "turn", "tools", "terr", "tl")

# One subagent run: when it started, when its last request landed, and what it
# was. See agent_spans().
AGENT_SPAN_COLUMNS = ("session", "t0", "t1", "type", "desc", "model", "calls",
                      "out", "cost", "est")

BLOCK_COLUMNS = ("start", "end", "calls", "cost", "out", "inp", "cr", "cw",
                 "models", "active", "est", "unpriced")


class Strings:
    """A shared string table: every table in the payload indexes into it."""

    def __init__(self):
        self.out = []
        self._seen = {}

    def __call__(self, v):
        if v is None:
            return None
        i = self._seen.get(v)
        if i is None:
            i = self._seen[v] = len(self.out)
            self.out.append(v)
        return i


def compact(out_rows, strings=None):
    """(columns, string table) for a list of collect() rows."""
    sid = strings if strings is not None else Strings()

    cols = {k: [] for k in COLUMNS}
    for r in out_rows:
        cols["session"].append(sid(r.get("session")))
        cols["conv"].append(r.get("conv"))
        cols["effort"].append(sid(r.get("effort")))
        cols["thinking"].append(r.get("thinking", 0))
        cols["fast_calls"].append(r.get("fast_calls", 0))
        cols["errors"].append(r.get("errors", 0))
        cols["max_tokens_stops"].append(r.get("max_tokens_stops", 0))
        cols["web_searches"].append(r.get("web_searches", 0))
        cols["peak_ctx"].append(r.get("peak_ctx", 0))
        cols["misses"].append(r.get("misses", 0))
        cols["cache_miss_cost"].append(r.get("cache_miss_cost", 0))
        cols["tool_attrib"].append([[sid(t[0]), t[1], t[2], t[3]]
                                    for t in r.get("tool_attrib", ())])
        cols["ts"].append(r["ts"])
        cols["project"].append(sid(r["project"]))
        cols["kind"].append(sid(r["kind"]))
        cols["text"].append(r["text"])
        cols["models"].append([[sid(m["model"]), m["in"], m["out"], m["cr"],
                                m["cw"], m["cost"], m["calls"]]
                               for m in r["models"]])
        cols["tools"].append([[sid(t), n] for t, n in r["tools"]])
        cols["skills"].append([[sid(s), n] for s, n in r.get("skills", ())])
        # [agent id, subagent_type, resolved model] - the id on its own is
        # opaque, and the detail view has no other way to reach the type.
        cols["agents"].append([[sid(a[0]), sid(a[1]), sid(a[2])]
                               for a in r.get("agent_info")
                               or [[a, None, None] for a in r["agents"]]])
        cols["cost"].append(r["cost"])
        cols["est"].append(1 if r["est"] else 0)
        cols["wall_s"].append(r["wall_s"])
        cols["agent_out"].append(r["agent_out"])
        cols["files"].append(r["files"])
        cols["ladd"].append(r["ladd"])
        cols["lrem"].append(r["lrem"])
        cols["chars"].append(r["chars"])
        cols["file_list"].append([[sid(f[0]), f[1], f[2]] for f in r["file_list"]])
        cols["comp"].append(r["comp"])
        cols["alt"].append(r["alt"])
        cols["title"].append(r.get("title"))
        cols["attr"].append([[sid(d), sid(n), c]
                             for d, n, c in r.get("attr") or ()])
        cols["turn_ms"].append(r.get("turn_ms"))
        cols["fails"].append([[sid(k), n] for k, n in r.get("fails") or ()])
        cols["pkind"].append(sid(r.get("pkind")))
        cols["folded"].append([[sid(k), n] for k, n in r.get("folded") or ()])
        rq = r.get("rq")
        cols["rq"].append(None if not rq else [
            rq["think_ms"], rq["iter_n"], rq["iter_max"],
            [[sid(a), sid(b), n] for a, b, n in rq["sub"]],
            [sid(a) for a in rq["adv"]]])
    for k in SPARSE_COLUMNS:
        if not any(cols[k]):
            cols[k] = 0    # nothing to carry; the reader treats it as absent
    for k in PAIR_COLUMNS:
        cols[k] = [[i, v] for i, v in enumerate(cols[k]) if not _absent(v)] or 0
    return cols, sid.out


def compact_table(records, columns, strings, str_cols=(), list_str_cols=(),
                  sparse_cols=()):
    """A list of dicts as {n, cols} against the shared string table.

    Same trick the prompt rows use: the key names go out once instead of once
    per record, and anything repeated (a project, a model id) goes out as an
    index. `str_cols` are interned scalars; `list_str_cols` are lists of them.
    A column in `sparse_cols` with nothing in it on any record (None, an
    empty list or 0 throughout) goes out as 0, which the reader takes as
    null on every record.
    """
    cols = {k: [] for k in columns}
    for rec in records:
        for k in columns:
            v = rec.get(k)
            if k in str_cols:
                v = strings(v)
            elif k in list_str_cols:
                v = [strings(x) for x in (v or ())]
            elif isinstance(v, bool):
                v = 1 if v else 0
            cols[k].append(v)
    for k in sparse_cols:
        if all(_absent(v) or v == 0 for v in cols[k]):
            cols[k] = 0
    return {"n": len(records), "cols": cols}


def _trim_nulls(a):
    """`a` without its trailing Nones; the reader treats a missing tail as
    null. Most tool calls report no duration, so this is most of `tl`."""
    while a and a[-1] is None:
        a.pop()
    return a


def compact_ctx(points, strings):
    """The context series, encoded for size. See CTX_COLUMNS for what it means.

    One point per API request is by far the largest thing in the payload - at
    thirty times a heavy year's history it was two thirds of the file - and
    almost all of it was repetition. Three encodings, all undone by the
    template's rehydrateCtx() before anything else sees the series:

    - `t` is delta-encoded against `t0`. Consecutive requests are seconds
      apart, so a four-digit delta replaces a ten-digit epoch.
    - `session` and `model` are run-length encoded as [first index, string]
      pairs: the series is ordered by session and a session rarely changes
      model, so a few hundred pairs replace a value on every point.
    - `miss`, `cause`, `event`, `turn` and `terr` are sparse: a list of
      indices, and of [index, string] pairs. They are empty on well over 90%
      of points - `turn` marks one request per prompt out of the dozens a
      prompt makes, and a failed tool call is rarer still. `terr` carries its
      count, so it goes out as [index, n] pairs rather than bare indices.

    `tools` is the one new dense column: most requests carry one or two tool
    results and the run lengths are short, so a plain array of small integers
    beats every encoding worth the code.

    `tl`, the per-tool breakdown, is sparse too - [index, [[name, calls,
    failed, ms, bytes], ...]] only where `tools` is non-zero - with the name
    interned, since a session calls the same handful of tools thousands of
    times. Rehydrated, a point with no tool calls has an empty list.

    The result is a fifth of the size and rehydrates to exactly the same
    array of objects it would have without any of this.
    """
    n = len(points)
    t0 = next((p[1] for p in points if p[1] is not None), 0)
    cols = {"t": [], "ctx": [], "cr": [], "cw": [], "tools": []}
    runs = {"session": [], "model": []}
    sparse = {"miss": [], "cause": [], "event": [], "turn": [], "terr": [],
              "tl": []}
    prev_t = t0
    last = object()
    last_session, last_model = last, last
    for i, (sid_, t, ctx, cr, cw, model, miss, cause, event, turn, n_tools,
            n_terr, tool_list) in enumerate(points):
        # A request whose timestamp would not parse keeps the previous point's
        # time rather than inventing one; the series is a curve, not a clock.
        t = prev_t if t is None else t
        cols["t"].append(t - prev_t)
        prev_t = t
        cols["ctx"].append(ctx)
        cols["cr"].append(cr)
        cols["cw"].append(cw)
        cols["tools"].append(n_tools)
        if sid_ != last_session:
            runs["session"].append([i, strings(sid_)])
            last_session = sid_
        if model != last_model:
            runs["model"].append([i, strings(model)])
            last_model = model
        if miss:
            sparse["miss"].append(i)
        if cause:
            sparse["cause"].append([i, strings(cause)])
        if event:
            sparse["event"].append([i, strings(event)])
        if turn:
            sparse["turn"].append(i)
        if n_terr:
            sparse["terr"].append([i, n_terr])
        if tool_list:
            sparse["tl"].append([i, [_trim_nulls([strings(a[0])] + list(a[1:]))
                                     for a in tool_list]])
    return {"n": n, "t0": t0, "cols": cols, "runs": runs, "sparse": sparse}


RECEIVER_ADDR = ("127.0.0.1", 4318)


def receiver_running(addr=RECEIVER_ADDR, timeout=0.2, port=None):
    """Is a live receiver holding the OTel port?

    receiver.py takes --port, but nothing records the choice anywhere a build
    could read (no environment variable, no sources.json key), so a receiver
    started on another port is only found when the caller passes `port`.

    Worth knowing at build time: a receiver started before this code was
    edited will not pick the change up, and says so in its own log where
    nobody looks. Mentioning it here puts the note in front of whoever just
    ran the build.
    """
    import socket
    if port:
        addr = (addr[0], port)
    try:
        with socket.create_connection(addr, timeout):
            return True
    except OSError:
        return False


def plan_usage(cfg=None):
    """Account-wide rate-limit gauges, bucketed by UTC day for the chart.

    Claude Desktop samples the plan's 5-hour and 7-day limits every five
    minutes. Per day we keep the peak of each - a limit you touched at noon
    still shaped your day even if you were idle by evening. Returns None when
    the desktop app is not installed.

    `hours` holds the same peaks per hour, keyed by the hour's epoch second:
    the page can show its days in the viewer's local zone, which this side
    cannot know, and an hour folds into any whole-hour zone's day exactly.
    `days` stays as the UTC view, and the page falls back to it when a
    payload has no `hours`.
    """
    cfg = cfg or sources.SourceConfig.load()
    samples = sources.plan_usage_samples(cfg.plan_usage_paths)
    if not samples:
        return None
    days, hours = {}, {}
    for epoch, fh, sd in samples:
        day = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")
        for cur in (days.setdefault(day, [0, 0]),
                    hours.setdefault(str(int(epoch) // 3600 * 3600), [0, 0])):
            cur[0] = max(cur[0], fh)
            cur[1] = max(cur[1], sd)
    last = samples[-1]
    return {
        "days": days,
        "hours": hours,
        "latest": {
            "ts": datetime.fromtimestamp(last[0], timezone.utc)
                          .isoformat(timespec="seconds"),
            "fh": last[1], "sd": last[2],
        },
        "samples": len(samples),
    }


def unpriced_models():
    """Unpriced models that actually billed tokens (placeholders excluded)."""
    return {m: e for m, e in UNPRICED.items() if e["tokens"] > 0}


def insights_report():
    """file: URL for Claude Code's own /insights report, if the CLI wrote one.

    It answers a different question than this dashboard does - the CLI's view
    of the account - and it is easy to forget it exists, so the page links it.
    A raw filesystem path is not a usable href (and breaks outright on
    Windows' drive-letter form), so this is encoded with pathname2url the
    same way report_index.py's _file_url does it.
    """
    path = os.path.join(sources.primary_dir(), "usage-data", "report.html")
    if not os.path.exists(path):
        return None
    return "file:" + pathname2url(os.path.abspath(path))


def cleanup_period(paths=None):
    """(cleanupPeriodDays, the file that set it) - (None, None) when unset.

    Read from the user's settings.json and then the managed settings files,
    later files winning, which is the order Claude Code applies them in.
    """
    if paths is None:
        paths = ([os.path.join(sources.primary_dir(), "settings.json")]
                 + pricing.managed_settings_paths())
    days = src = None
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        v = data.get("cleanupPeriodDays") if isinstance(data, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            days, src = v, path
    return days, src


def retention_status(con, paths=None):
    """How many of this machine's sessions have lost their transcript.

    Claude Code deletes transcripts older than cleanupPeriodDays (30 by
    default). The rows already ingested stay, but a session whose file is
    gone can never be re-parsed - and a re-parse is how every repair in this
    project reaches old data. Only sessions read from the primary ~/.claude
    count: a remote host's cache and an extra directory have their own
    lifetimes, which this machine's setting says nothing about.
    """
    days, src = cleanup_period(paths)
    local = missing = 0
    for (path,) in con.execute(
            "SELECT transcript_path FROM sessions "
            "WHERE COALESCE(source_label, '') = '' "
            "AND transcript_path IS NOT NULL AND transcript_path != ''"):
        local += 1
        if not os.path.exists(path):
            missing += 1
    sweeps, swept = con.execute(
        "SELECT COUNT(*), SUM(COALESCE(value, 0)) FROM session_events "
        "WHERE kind = ?", (RETENTION_SWEEP_KIND,)).fetchone()
    return {"days": DEFAULT_CLEANUP_DAYS if days is None else days,
            "set_in": os.path.basename(src) if src else None,
            "local": local, "missing": missing,
            "sweeps": sweeps or 0, "swept": swept or 0}


def retention_notice(rt):
    """The notice-bar sentence for retention_status(), or None."""
    if not rt or not (rt["missing"] or rt["swept"]):
        return None
    days = rt["days"]
    at_default = days == DEFAULT_CLEANUP_DAYS
    bits = []
    if rt["missing"]:
        bits.append(
            f"{rt['missing']:,} of this machine's {rt['local']:,} session(s) "
            "no longer have a transcript on disk - Claude Code deletes "
            f"transcripts older than cleanupPeriodDays ({days:g} days"
            + (", the default" if at_default and not rt["set_in"] else "")
            + "). Their rows stay here, but they can no longer be re-parsed "
            "or repaired.")
    if rt["swept"]:
        bits.append(f"Claude Code's cleanup has deleted {rt['swept']:,} "
                    "transcript(s) since it was first seen doing so.")
    if at_default:
        bits.append('To keep transcripts longer, set "cleanupPeriodDays" '
                    "(for example 365) in ~/.claude/settings.json.")
    return " ".join(bits)


def cli_filled_notice(filled):
    if not filled:
        return None
    usd = sum(f["usd"] for f in filled.values())
    rows = sum(f["rows"] for f in filled.values())
    text = (f"{rows:,} prompt(s) on model(s) this project cannot price "
            f"({', '.join(sorted(filled))}) carry ${usd:,.2f} from Claude "
            "Code's own per-session figure instead of $0.00, shared out "
            "across each session's prompts by tokens, so the per-prompt "
            "split is an estimate.")
    if any(f.get("fallback") for f in filled.values()):
        text += (" Claude Code had no rate of its own for some of these "
                 "either and priced them at a fallback rate, so that part "
                 "is its estimate, not a bill.")
    return text


def gateway_notice(gw):
    """Why a third-party model's cost is not the one Claude Code shows."""
    if not gw:
        return None
    est = [g for g in gw["rows"] if g["calls"] > g["charged"] + g["unpriced"]
           and pricing.is_gateway_model(g["model"])]
    if not est:
        return None
    n = sum(g["calls"] - g["charged"] - g["unpriced"] for g in est)
    return (f"{n:,} request(s) on third-party models are estimated from "
            "gateway list prices. Claude Code has no rate for these models "
            "and reports an Opus rate instead, so its own totals differ. "
            "To use OpenRouter's actual charges, run "
            "\"python openrouter.py charges\".")


def pricing_check_notice(check):
    if not check:
        return None
    parts = [f"pricing for {c['model']} disagrees with Claude Code's own "
             f"figure by {abs(c['pct']):g}% across {c['sessions']} recent "
             f"session(s) (estimate ${c['est']:,.2f}, Claude Code "
             f"${c['cli']:,.2f})" for c in check]
    return ("The rate table may be stale: " + "; ".join(parts)
            + ". Check pricing.py against the published rates.")


def embed_json(payload):
    """Serialise `payload` for pasting inside an HTML <script> element.

    The HTML tokenizer looks for the literal `</script` before any JavaScript
    parsing happens, so a prompt that merely mentions one closes the real
    script element early: the rest of the payload lands on the page as text,
    `DATA` is never assigned, the table renders nothing, and anything after
    the sequence is parsed as markup and runs. Escaping `<` is enough to stop
    it; `>` and `&` go too so no other tokenizer state (`<!--`, an entity)
    can be entered either.

    A bare `<`, `>` or `&` can only ever occur inside a JSON string literal -
    JSON's own grammar has no use for them - so replacing every one with its
    \\uXXXX form is safe wholesale and parses back to exactly the same value.
    U+2028 and U+2029 are already handled by ensure_ascii.
    """
    text = json.dumps(payload, separators=(",", ":"))
    return (text.replace("<", "\\u003c")
                .replace(">", "\\u003e")
                .replace("&", "\\u0026"))


def build(con=None, max_rows=DEFAULT_MAX_ROWS, redact=False, cfg=None,
          conversations_n=DEFAULT_CONVERSATIONS, check_receiver=True,
          db_path=None, out_dir=None, settings_paths=None):
    """Render dashboard.html (and refresh index.html).

    max_rows caps how many prompts are embedded, newest first - the payload is
    re-parsed by the browser on every auto-refresh, so it cannot grow without
    limit. redact blanks prompt text, which makes the file safe to hand to
    someone who should see the numbers but not the conversations.

    conversations_n writes a per-prompt conversation page for that many of the
    newest prompts (0 disables; forced off by redact, since a page is nothing
    but prompt text). check_receiver=False skips the self-probe - the receiver
    passes it, because the receiver is the process holding the port.

    out_dir writes dashboard.html, index.html and conversations/ there
    instead of beside this file (--out), which also keeps the build clear of
    the receiver's once-a-minute rewrite. settings_paths overrides where
    cleanupPeriodDays is read from (tests).
    """
    output = (os.path.join(os.path.abspath(out_dir), "dashboard.html")
              if out_dir else OUTPUT)
    own = con is None
    if own:
        resolved = db.resolve_path(db_path)
        con = db.connect() if resolved == db.DB_PATH else db.connect(resolved)
    # Only a connection opened here is ours to close, and only in `finally` -
    # collect() and everything after it can raise (a malformed row, a full
    # disk while writing dashboard.html), and leaking `own`'s connection past
    # that holds a WAL read mark that blocks checkpointing indefinitely. A
    # connection the caller handed us is theirs for the whole of its life;
    # closing it out from under them here would be a different bug.
    try:
        out_rows, window = collect(con)
        total = len(out_rows)
        truncated = 0
        notices = []
        if max_rows and total > max_rows:
            out_rows = out_rows[:max_rows]      # already newest-first
            truncated = total - max_rows
        if redact:
            # Text and title both: a session title summarises the conversation
            # as faithfully as the prompt does. (Everything else a prompt said
            # is dropped further down - sessions, agent descriptions.)
            for r in out_rows:
                r["text"] = ""
                r.pop("title", None)
        # A subscription concept (plan gauges, the 5h rate-limit block) only
        # means something if some traffic actually went through the Anthropic
        # API. Rows predating provider tracking carry no provider and are
        # treated as first-party, so nothing changes for an existing install.
        third_party = {p for p in PROVIDERS if p != pricing.ANTHROPIC}
        subscription = (bool(PROVIDERS.get(pricing.ANTHROPIC))
                        or not third_party)

        conv = conversations.write_pages(
            con, os.path.dirname(output), out_rows,
            limit=0 if redact else (conversations_n or 0), redact=redact)
        if conv.get("skipped_missing"):
            notices.append(
                f"{conv['skipped_missing']} conversation page(s) were not "
                "written: their transcript is no longer on disk.")
        if conv.get("capped"):
            notices.append(
                f"Conversation pages cover the newest {conversations_n:,} "
                f"prompt(s); the other {conv['capped']:,} have no page. "
                "Rebuild with --conversations to change that.")

        # Live telemetry carries the literal "<REDACTED>" unless the CLI was
        # told to log prompts, and only a transcript can replace it. A prompt
        # the transcript never covered keeps it, which reads like something
        # this page withheld on purpose - so the build says where it came
        # from rather than leaving it to look like --no-prompt-text.
        otel_redacted = 0 if redact else sum(
            1 for r in out_rows if r["text"] == db.REDACTED_PROMPT)
        if otel_redacted:
            notices.append(
                f"{otel_redacted:,} prompt(s) show \"{db.REDACTED_PROMPT}\": "
                "only telemetry recorded them, and it withholds prompt text "
                "unless OTEL_LOG_USER_PROMPTS=1 is set.")

        for note in (cli_filled_notice(EXTRAS.get("cli_filled")),
                     gateway_notice(EXTRAS.get("gateway")),
                     pricing_check_notice(EXTRAS.get("pricing_check")),
                     retention_notice(retention_status(con, settings_paths))):
            if note:
                notices.append(note)

        sessions = session_rows(out_rows, redact)
        points, ctx_dropped = ctx_points([s["id"] for s in sessions])
        # Subagent spans ride along with the sessions the page actually
        # lists; spans for a session that is not in the payload have nothing
        # to draw on. Descriptions are prompt text the user typed, so
        # --no-prompt-text drops them for the same reason it drops
        # everything else a prompt said.
        by_session = EXTRAS.get("agent_spans") or {}
        spans = [dict(sp, desc=None) if redact else sp
                 for s in sessions for sp in by_session.get(s["id"], ())]
        if ctx_dropped:
            notices.append(
                f"The context series is capped at {CTX_CAP:,} points; the "
                f"{ctx_dropped} oldest session(s) were left out of it.")

        strings = Strings()
        cols, string_table = compact(out_rows, strings)
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "window": window,
            "n_rows": len(out_rows),
            "total_rows": total,
            "truncated": truncated,
            "redacted": bool(redact),
            "plan": plan_usage(cfg) if subscription else None,
            "providers": dict(PROVIDERS),
            "subscription": subscription,
            "cols": cols,
            "sessions": compact_table(
                sessions, SESSION_COLUMNS, strings,
                str_cols=SESSION_STR_COLS, list_str_cols=("models",),
                sparse_cols=SESSION_SPARSE_COLS),
            "ctx": compact_ctx(points, strings),
            "ctx_truncated": bool(ctx_dropped),
            "agent_spans": compact_table(
                spans, AGENT_SPAN_COLUMNS, strings,
                str_cols=("session", "type", "desc", "model")),
            "blocks": compact_table(
                [dict(b, start=b["start"].isoformat(timespec="seconds"),
                      end=b["end"].isoformat(timespec="seconds"),
                      models=sorted(b["models"]))
                 for b in (EXTRAS.get("blocks") or [])],
                BLOCK_COLUMNS, strings, list_str_cols=("models",)),
            "burn": EXTRAS.get("burn"),
            "errors": EXTRAS.get("errors") or {"tools": [], "api": 0,
                                               "api_kinds": []},
            "baseline": dict(BASELINE),
            "overhead": EXTRAS.get("overhead") or {"by_model": [], "tokens": 0,
                                                   "usd": 0.0},
            # A file: URL under the home directory, so it carries the account
            # name. --no-prompt-text exists to make the page safe to hand to
            # someone else, and a username is exactly the kind of thing that
            # build is supposed to withhold. The template hides the link when
            # this is null.
            "insights_report": None if redact else insights_report(),
            "cost_basis": EXTRAS.get("cost_basis"),
            # Managed modelPricing: the organisation's contracted rates, which
            # Claude Code bills at and the estimates here then use too. The
            # file names only - they are system paths, not the user's.
            "managed_pricing": ([os.path.basename(p) for p in
                                 pricing.MANAGED_STATE["paths"]] or True)
                               if pricing.managed_pricing_active() else None,
            "model_status": EXTRAS.get("model_status") or {},
            "side": EXTRAS.get("side"),
            "gateway": EXTRAS.get("gateway"),
            "cli_filled": EXTRAS.get("cli_filled") or {},
            "pricing_check": EXTRAS.get("pricing_check") or [],
            "conversations": conv.get("count", 0),
            # How many prompts hold a share of a CLI-reported session total
            # instead of a figure worked out from the rate table. It used to
            # live only in the CLI result, which the receiver - running with
            # no console - throws away, so under normal operation nobody ever
            # learned which half of the page's money came from where. The
            # notice bar says it for the same reason it names unpriced models.
            "repriced": REPRICED["rows"],
            "notices": notices,
            "strings": string_table,
            # Every unpriced model, not a slice of them: the notice bar
            # derives both its count and its list from this array, so
            # dropping the tail made the page understate how many models it
            # was costing at $0.00 and leave the rest unnamed anywhere.
            # Dearest first.
            "unpriced": [
                {"model": m, "rows": e["rows"], "tokens": e["tokens"],
                 "provider": e.get("provider"),
                 # Requests counted at $0.00, and those given a share of
                 # Claude Code's own figure instead (fill_from_cli_cost).
                 "uncosted": e["uncosted_rows"],
                 "filled": e.get("filled_rows", 0)}
                for m, e in sorted(unpriced_models().items(),
                                   key=lambda kv: -kv[1]["tokens"])
            ],
        }
        with open(TEMPLATE, encoding="utf-8") as f:
            html = f.read()
        html = html.replace("/*__DATA__*/null", embed_json(payload))
        # dashboard.html is the file with the worst version of this race: the
        # receiver rewrites it about once a minute, and the documented setup
        # has the user running a build by hand at the same time. A fixed
        # "<path>.tmp" is a name both processes open.
        conversations.atomic_write(output, html)
    finally:
        if own:
            con.close()
    # The landing page is rebuilt alongside the dashboard so a single
    # bookmark always reaches every report, however many digests pile up.
    index = report_index.build(redact=redact,
                               base=os.path.dirname(output) if out_dir
                               else None)
    result = {"rows": len(out_rows), "output": output, "index": index}
    if truncated:
        result["truncated"] = truncated
        print(f"NOTE: embedded the newest {len(out_rows):,} of {total:,} "
              f"prompts (--max-rows to change).", file=sys.stderr)
    if redact:
        result["redacted"] = True
    if REPRICED["rows"]:
        result["repriced_rows"] = REPRICED["rows"]
    if conv.get("count"):
        result["conversations"] = conv["count"]
        result["conversations_dir"] = conv["dir"]
    if check_receiver and not out_dir and receiver_running():
        result["receiver_running"] = True
        print("NOTE: a receiver is running on 127.0.0.1:4318. It rebuilds "
              "dashboard.html on its own; restart it to pick up code changes.",
              file=sys.stderr)
    unpriced = unpriced_models()
    if unpriced:
        result["unpriced_models"] = unpriced
    if PROVIDERS:
        result["providers"] = dict(PROVIDERS)
    return result


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="Render metrics.db into a self-contained dashboard.html.")
    ap.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS,
                    metavar="N",
                    help=f"most prompts to embed, newest first "
                         f"(default {DEFAULT_MAX_ROWS}; 0 = no limit)")
    ap.add_argument("--no-prompt-text", action="store_true",
                    help="blank prompt text, so the file can be shared "
                         "without disclosing what was typed; also turns off "
                         "conversation pages, which are prompt text")
    ap.add_argument("--conversations", type=int,
                    default=DEFAULT_CONVERSATIONS, metavar="N",
                    help=f"write a conversation page for the newest N prompts "
                         f"(default {DEFAULT_CONVERSATIONS}; 0 = none)")
    ap.add_argument("--db", metavar="PATH", default=None,
                    help="metrics database to read (default: $CLAUDE_LENS_DB, "
                         "the \"db\" key in sources.json, then metrics.db)")
    ap.add_argument("--out", metavar="DIR", default=None,
                    help="write dashboard.html, index.html and "
                         "conversations/ into DIR instead of beside this "
                         "script (created if missing)")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _args = parse_args()
    if _args.out:
        os.makedirs(_args.out, exist_ok=True)
    print(json.dumps(build(max_rows=_args.max_rows,
                           redact=_args.no_prompt_text,
                           conversations_n=_args.conversations,
                           db_path=_args.db, out_dir=_args.out), indent=2))
