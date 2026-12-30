"""OpenRouter prices and charges, for third-party models Claude Code ran.

    python openrouter.py prices             save today's public price list
    python openrouter.py charges            look up what each request cost
    python openrouter.py charges --dry-run  ... only say how many there are

Claude Code cannot price another vendor's model, so the dashboard has to. The
two commands are the two ways to know:

prices   OpenRouter's public model list (no key, nothing about you is sent).
         Kept in openrouter-prices.json with the date each price was first
         seen, and added to only when one changes, so an old request keeps the
         price it ran at. Still an estimate: OpenRouter lists one price per
         model and bills whichever host served the request.

charges  What OpenRouter says it charged, request by request. This sends the
         request ids to OpenRouter under your API key, read from the
         OPENROUTER_API_KEY environment variable and never stored. Only ids
         not looked up before are sent. A charge replaces the estimate.

Neither runs on its own: the receiver and the dashboard never call OpenRouter.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import conversations
import db
import pricing

API = "https://openrouter.ai/api/v1"
KEY_VAR = "OPENROUTER_API_KEY"
USER_AGENT = "claude-lens"
TIMEOUT = 30
RETRIES = 4
# A request OpenRouter has no record of is asked about this many times in all.
MAX_MISSING = 3

# OpenRouter's name for a rate -> ours. Token prices arrive as USD per token.
RATE_KEYS = (("prompt", "input"), ("completion", "output"),
             ("input_cache_read", "cache_read"),
             ("input_cache_write", "cache_write"),
             ("input_cache_write_1h", "cache_write_1h"))


class ApiError(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def fetch(path, key=None, sleep=time.sleep, opener=urllib.request.urlopen):
    """GET one JSON document, waiting out rate limits and server errors."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if key:
        key = key.strip()
        # Checked here because urllib would quote the key in its error.
        if not key.isascii() or not key.isprintable() or " " in key:
            raise ApiError(None, "%s is not a valid key" % KEY_VAR)
    for attempt in range(RETRIES):
        last = attempt == RETRIES - 1
        try:
            req = urllib.request.Request(API + path, headers=headers)
            if key:
                # Unredirected: never follows a redirect to another host.
                req.add_unredirected_header("Authorization", "Bearer " + key)
            with opener(req, timeout=TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if last or not (e.code == 429 or e.code >= 500):
                raise ApiError(e.code, "HTTP %d" % e.code) from None
            after = (e.headers or {}).get("Retry-After") or ""
            wait = int(after) if after.isdigit() else 2 ** attempt
        except (OSError, ValueError) as e:
            if last:
                raise ApiError(None, "no usable answer (%s)"
                               % type(e).__name__) from None
            wait = 2 ** attempt
        sleep(min(wait, 60))


def _rates(raw):
    """Our rates from one OpenRouter pricing object. A negative price means
    "depends on the model it routes to", which is no price."""
    out = {}
    for theirs, ours in RATE_KEYS + (("web_search", "web_search"),):
        try:
            value = float(raw[theirs])
        except (KeyError, TypeError, ValueError):
            continue
        if value >= 0:
            out[ours] = (value if ours == "web_search"
                         else round(value * 1e6, 9))
    return out


def card(raw):
    """A pricing.py gateway card from an OpenRouter pricing object, or None."""
    out = _rates(raw or {})
    if "input" not in out or "output" not in out:
        return None
    tiers = []
    for o in raw.get("overrides") or ():
        tier = _rates(o)
        if o.get("min_prompt_tokens") is not None:
            tier["min_prompt"] = o["min_prompt_tokens"]
        if o.get("utc_start") is not None and o.get("utc_end") is not None:
            tier["utc"] = [o["utc_start"], o["utc_end"]]
        if "min_prompt" in tier or "utc" in tier:
            tiers.append(tier)
    if tiers:
        out["tiers"] = tiers
    return out


def merge_prices(models, listing, day):
    """Fold one listing into the dated history. Returns (new, changed)."""
    new = changed = 0
    for m in listing:
        c = card(m.get("pricing"))
        if not m.get("id") or c is None:
            continue
        history = models.setdefault(m["id"], [])
        if not history:
            new += 1
        elif history[-1][1] == c:
            continue
        else:
            changed += 1
        if history and history[-1][0] == day:
            history[-1][1] = c                  # two runs in one day
        else:
            history.append([day, c])
    return new, changed


def update_prices(path=None, get=fetch, today=None):
    path = path or pricing.GATEWAY_PRICES_PATH
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    models = {}
    if os.path.exists(path):
        # Unreadable is an error, not an empty start: overwriting it would
        # throw away the price history, which cannot be downloaded again.
        with open(path, encoding="utf-8") as f:
            models = json.load(f)["models"]
    listing = get("/models").get("data") or []
    new, changed = merge_prices(models, listing, today)
    if not models:
        raise ApiError(None, "the price list came back empty")
    conversations.atomic_write(path, json.dumps(
        {"source": API + "/models", "updated": today, "models": models},
        separators=(",", ":"), sort_keys=True))
    return {"models": len(models), "new": new, "changed": changed,
            "path": path}


def pending(con, limit=None):
    """OpenRouter request ids with no charge yet, newest first."""
    sql = """SELECT r.request_id FROM api_requests r
             LEFT JOIN request_charges c USING (request_id)
             WHERE substr(r.request_id, 1, 4) = 'gen-'
               AND c.cost_usd IS NULL AND COALESCE(c.missing, 0) < ?
             ORDER BY r.ts DESC"""
    ids = [r[0] for r in con.execute(sql, (MAX_MISSING,))]
    return ids[:limit] if limit else ids


def charge_of(data):
    """USD the request cost its owner. With your own provider key (BYOK),
    OpenRouter's total is only its fee and the host bills you the rest."""
    total = data.get("total_cost")
    if total is None:
        return None
    if data.get("is_byok"):
        if data.get("upstream_inference_cost") is None:
            return None                 # only the fee is known: not a total
        total += data["upstream_inference_cost"]
    return float(total)


def fetch_charges(con, key, ids, get=fetch):
    """Look up `ids` and store what came back. Stops on an auth failure."""
    stats = {"asked": 0, "found": 0, "missing": 0, "failed": 0, "usd": 0.0}
    for rid in ids:
        stats["asked"] += 1
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            data = get("/generation?id=" + urllib.parse.quote(rid, safe=""),
                       key).get("data") or {}
            usd = charge_of(data)
        except ApiError as e:
            if e.status in (401, 402, 403):
                raise
            if e.status != 404:
                stats["failed"] += 1            # asked again next time
                continue
            data, usd = {}, None
        if usd is None:
            stats["missing"] += 1
        else:
            stats["found"] += 1
            stats["usd"] += usd
        con.execute(
            """INSERT INTO request_charges
                 (request_id, cost_usd, upstream, fetched_at, missing)
               VALUES (?,?,?,?,?)
               ON CONFLICT(request_id) DO UPDATE SET
                 cost_usd = COALESCE(excluded.cost_usd,
                                     request_charges.cost_usd),
                 upstream = COALESCE(excluded.upstream,
                                     request_charges.upstream),
                 fetched_at = excluded.fetched_at,
                 missing = request_charges.missing + excluded.missing""",
            (rid, usd, data.get("provider_name"), now, 1 if usd is None else 0))
        con.commit()        # never hold the write lock across a lookup
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="OpenRouter prices and per-request charges.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prices", help="save the public price list, dated")
    c = sub.add_parser(
        "charges", help="look up what each request cost (needs %s)" % KEY_VAR)
    c.add_argument("--limit", type=int, metavar="N",
                   help="look up at most N requests, newest first")
    c.add_argument("--dry-run", action="store_true",
                   help="count the requests; send nothing")
    c.add_argument("--db", metavar="PATH", help="metrics database")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "prices":
            s = update_prices()
            print("%(models)d models (%(new)d new, %(changed)d changed) in "
                  "%(path)s" % s)
            return 0
        con = db.connect(db.resolve_path(args.db))
        try:
            ids = pending(con, args.limit)
            if args.dry_run or not ids:
                print("%d request(s) to look up" % len(ids))
                return 0
            key = os.environ.get(KEY_VAR)
            if not key:
                print("Set %s first; it is read from the environment and "
                      "never stored." % KEY_VAR, file=sys.stderr)
                return 2
            print("Looking up %d request(s)..." % len(ids))
            s = fetch_charges(con, key, ids)
            print("%d found ($%.4f), %d unknown to OpenRouter, %d failed"
                  % (s["found"], s["usd"], s["missing"], s["failed"]))
            return 1 if s["failed"] else 0
        finally:
            con.close()
    except (ApiError, OSError, ValueError, KeyError, sqlite3.Error) as e:
        print("openrouter: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
