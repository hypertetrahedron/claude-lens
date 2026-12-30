# CLAUDE.md — Claude Lens

A local usage dashboard for Claude Code: transcripts and OTel telemetry in,
`metrics.db`, then a self-contained `dashboard.html`.

## Hard constraints

- **Python 3.9+, standard library only.** No third-party packages, ever — not
  for the app, not for the tests. A user should be able to clone and run.
- **`dashboard.html` is self-contained.** No CDN, no external fonts, no build
  step. `template.html` holds the CSS and JS; `build_dashboard.py` substitutes
  the JSON payload into `/*__DATA__*/null`.
- **Windows and Linux/macOS both matter.** Console output stays ASCII (a
  Windows console is often cp1252, and `print` under `pythonw` goes nowhere at
  all — never rely on stderr reaching a user).

## Running things

```
python test_sources.py          # the whole suite
python test_pricing.py          # rates, cache multipliers, fast mode, retirement
python test_openrouter.py       # OpenRouter price history, charge lookup
python test_receiver.py         # OTel attributes, dirty fingerprint, SessionEnd hook
python test_ingest.py           # transcript parsing, schema v8, --db
python test_build.py            # payload contract, cache misses, blocks, pages
python test_install.py          # settings.json merge, hook dispatch, service XML
python jsonl_ingest.py          # ingest every configured source
python jsonl_ingest.py --db PATH          # ... into a database elsewhere
python build_dashboard.py       # rebuild dashboard.html + index.html
python build_dashboard.py --conversations 0   # ... without the per-prompt pages
python openrouter.py prices     # refresh third-party model prices (network)
python digest.py                # weekly report into reports/
python jsonl_ingest.py --remote-status    # why a remote host is quiet
python install.py hook install --dry-run  # hooks / otel / service installers
```

## The receiver will overwrite your work

`receiver.py` runs as a background service and rebuilds `dashboard.html` about
once a minute. **After editing `build_dashboard.py` or `template.html`,
restart it** — otherwise your rebuild is replaced by output from the code it
started with, which looks like your change did nothing.

It now detects this and stops rebuilding (logging that it needs a restart),
and `build_dashboard.py` prints a note when it sees the receiver listening.
Neither is a substitute for restarting it. On this machine that is the
`ClaudeLensReceiver` scheduled task, installed by `install.py service
install`: it runs with `--exit-on-code-change` under a one-minute heartbeat
trigger, so it restarts itself within about a minute of an edit. Wait for
that (or `schtasks /Run /TN ClaudeLensReceiver`) before trusting a rebuild.

Testing the receiver end to end: a scratch receiver started with `--db` still
writes the repo's `receiver.log` and rebuilds the repo's `dashboard.html`
(only the database moves), and `~/.claude/settings.json`'s `env` overrides a
process environment, so point a test `claude -p` at it with
`--settings '{"env": {...}}'`.

## Storage rules

- `api_requests` is keyed by Anthropic `request_id`, `tool_calls`/`edits` by
  `tool_use_id`. OTel rows win on conflict (they carry the CLI's own cost).
- **A re-parse can raise a transcript row, never lower it** (schema v8). One
  API request is written to the transcript once per content block and the last
  one carries the complete usage, so `REQUEST_SQL_JSONL` updates on conflict
  only when `api_requests.source='jsonl'` and `excluded.output_tokens >=
  api_requests.output_tokens`. That is what makes clearing `ingest_state` a
  real repair: a row captured mid-stream is corrected by re-reading the file.
  A row whose transcript has been deleted can only be corrected by an
  in-place `UPDATE` in a migration.
- **A transcript may fill a hole in an OTel row, and nothing more.** An OTel
  row wins every conflict, but a NULL is not a conflict: the columns in
  `OTEL_FILLS_ONLY` are ones only a transcript records, so
  `REQUEST_SQL_JSONL_FILL` COALESCEs them onto rows marked `otel` and touches
  nothing else. Without it, live mode lost them for good - the receiver writes
  a request seconds after it happens and the ingest reads the transcript
  later, so the row is already `otel` by the time the only source for
  `effort`/`speed`/`thinking_tokens` arrives. Adding a transcript-only column
  means adding it to that frozenset too, or live sessions will simply not
  have it.
- **Read cost from `billed_requests`, never `api_requests.cost_usd`.** The
  CLI reports a fallback Opus cost for a third-party model; that column keeps
  it as received, and the temp view (`db._add_billing`) replaces it with the
  gateway's charge or an estimate. `cost_est` says which rows are estimates -
  a non-NULL `cost_usd` no longer means measured.
- `tool_calls`, `agents` and `sessions` merge rather than replace: each write
  fills what is NULL and leaves what is known alone, because the transcript
  and OTel each know a different half (sizes vs durations, requested vs
  resolved model). `session_events` has no natural key, so a unique index over
  the whole tuple is what keeps a re-ingest from multiplying it.
- Schema changes are a ritual: add `_migrate_to_N()`, register it in
  `MIGRATIONS`, bump `SCHEMA_VERSION`, update the `CREATE TABLE` text so fresh
  databases are born current, and add a changelog line **both** in `db.py` and
  in the README version table.
- Test any migration against a copy of a real `metrics.db` before letting it
  touch the live one.

## Correctness habits that this project cares about

- **Verify transcript facts against real transcripts.** The JSONL schema has
  changed across CLI versions and assumptions rot. Two examples that cost real
  data: prompts in older files carry no `origin` marker (so a whole session's
  usage was dropped), and `audit.jsonl` only records runs that finished (so
  trusting it hid two thirds of Cowork spend).
- **The same fact has two spellings, one per source.** A column filled by
  both the transcript and OTel can hold either vocabulary, and since an OTel
  row wins every conflict, the *telemetry* spelling is what a live machine
  ends up with. `query_source` is the one that has bitten: the transcript
  says `main`, the CLI's telemetry says `repl_main_thread`, and filtering on
  `main` alone quietly kept only the requests OTel never saw — 30 of 344 on
  one real session. `MAIN_QUERY_SOURCES` in `build_dashboard.py` is the list;
  check both spellings before writing `WHERE <column> = '<literal>'` against
  a merged column, and prefer a named constant to a literal.
- **Never present a guess as a measurement.** Unknown cost is not zero cost —
  an unpriced model is named on the page and counted as $0.00 deliberately,
  and authoritative figures are only spent where they provably cover
  everything (see the `run_cost` coverage guard in `collect()`). That guard
  has two halves: the CLI's session total is spent only when its run count
  matches the prompts found *and* every model in the session is priced — a
  $0.00 unpriced prompt carries no weight in the estimate the total is shared
  out by, so it would hand its share to its neighbours and then display as a
  measured zero. The rows it produces stay flagged estimated either way: the
  CLI measured the session, not the prompt, and each prompt holds that total
  scaled by its own estimate. The notice bar says so in words.
- **Say when data is partial.** Truncated row sets, redacted prompt text and
  unpriced models all surface in the dashboard's notice bar rather than
  silently changing the numbers.
- **A line between two samples claims the time between them.** The session
  timeline splits its areas at every idle run and hatches the gap, because an
  area drawn straight across a night reads as context climbing steadily
  through it. Any new series over session time owes the same split.

## The payload is a contract

`build_dashboard.collect()` produces rows; `compact()` and its siblings encode
them; `rehydrate()` in `template.html` decodes them. **The encoding is private
between those two and the rest of the script must never see it.** The context
series is delta-encoded, run-length encoded and sparse all at once because it
is one point per API request and was two thirds of the payload; none of that
is visible past `rehydrateCtx()`, which is what makes it changeable.

Adding a field means: a key on the row in `collect()`, a name in `COLUMNS`, a
line in `compact()`, a line in `rehydrate()`. Removing one means checking
`template.html` first -- `collect()` also feeds `digest.py`, so a field is
never only the dashboard's.

`EXTRAS` holds everything `collect()` works out that is not a per-prompt row
(the context series, cache-miss figures, blocks, error rates, overhead). It is
a module global rather than a return value so that `collect()`'s two-value
signature, which `digest.py` and the tests depend on, did not have to change.

## Testing the browser code

The repo is Python-only, so `template.html` has no JS test runner. The pattern
that works: extract the `<script>` from a built `dashboard.html` and run it in
a small DOM stub under `node` in the scratch directory, driving the real
functions against the real payload. **Do not commit that harness** — it would
make Node a prerequisite.

What *is* committed is `TemplateWiring` in `test_sources.py`: static assertions
that the markup and script still contain the wiring the behaviour depends on.

**The stub has no CSS and cannot catch cascade bugs.** A legend once stayed
visible because `#chart-legend { display: flex }` outranked the `hidden`
attribute, while the stub happily reported `hidden === true`. For anything
visual, reason about the cascade explicitly or check it in a browser.

## Docs

`README.md` (how to use it) and `ROADMAP.md` (what is done, what is deferred,
and why) are updated **in the same change as the code**, not afterwards.

`ROADMAP.md` is a single Markdown table — a blank line between rows silently
splits it into several tables and only the first keeps its headers. Deferred
entries need the reason and what would unblock them; when something deferred
gets built, delete the entry rather than leaving it contradicting the table.

## Privacy

Prompt text is embedded verbatim in `dashboard.html` (first 400 chars) and
`conversations/*.html` holds whole exchanges, so **`--no-prompt-text` writes
no conversation pages at all** -- withholding the rows' 400 characters while
leaving the full transcript next to them would be worse than useless.
Everything those pages render is `html.escape`d and they carry no JavaScript,
so a prompt containing `<script>` is nine characters of text.
`--no-prompt-text` blanks it for sharing. `metrics.db`, the generated HTML,
`remote-cache/`, `sources.json` and `pricing.local.json` are all gitignored —
the last two hold machine names and account-specific rates. This is a public
repository: keep real hostnames, session titles and UUIDs out of the docs and
use generic examples.
