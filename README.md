# Claude Lens

A local usage dashboard for Claude Code: one row per prompt, with per-model
input/output/cache tokens, tool-call counts, file/line changes, cost (with a
cache-savings counterfactual) and duration — subagent work and
harness-injected turns folded into the prompt that caused them.

It reads every Claude Code transcript it can find: the signed-in user's
`~/.claude`, other `.claude*` directories, backup or archive locations,
**other machines over SSH**, and **Claude Cowork** sessions from the desktop
app — all in one database, each row labelled with where it came from. Traffic
routed through **Amazon Bedrock** or **Vertex AI** is recognised and costed
too. Only Claude Code and Cowork are tracked; no other AI tools.

Works on Windows and Linux/macOS. No dependencies beyond Python 3.9+ (stdlib
only); the dashboard itself is a single self-contained HTML file.

## Quick start — generate the dashboard with one file

```
Windows:      .\generate-dashboard.ps1
Linux/macOS:  ./generate-dashboard.sh      (chmod +x once if needed)
```

That parses every Claude Code transcript under `~/.claude/projects`
(`CLAUDE_CONFIG_DIR` is honored if set) **plus any sibling `.claude*`
directory**, builds `metrics.db`, `dashboard.html` and `index.html` next to
the script, and opens the dashboard. Re-running is incremental — only
new/changed transcripts are parsed. Flags: `-Force` / `--force` re-parses
everything; `-NoOpen` / `--no-open` skips the browser; `-Index` / `--index`
opens the report index instead of the dashboard.

The wrapper also passes the build's own options straight through, so the
one-shot script covers the same ground as running the two Python steps by
hand: `-Db` / `--db PATH` (use a database somewhere other than next to the
script — both the ingest and the build are told), `-MaxRows` / `--max-rows N`,
`-NoPromptText` / `--no-prompt-text`, and `-Conversations` / `--conversations
N`. See [Sharing and size](#sharing-and-size).

`index.html` is the one page to bookmark: it links the live dashboard, the
per-prompt conversation pages when a build wrote them, Claude Code's own
`/insights` report when the CLI has written one (under `~/.claude/usage-data`,
or `$CLAUDE_CONFIG_DIR`), and every archived report, newest first. It is
rewritten on every build and every digest run.

To pull in other machines or other directories, see
[Aggregating multiple sources](#aggregating-multiple-sources).

In this one-shot mode all costs are estimated from the pricing table in
`pricing.py` (shown with a `~` prefix). That's the whole setup — everything
below is optional.

## Aggregating multiple sources

One Claude account is often used from more than one directory and more than
one machine. Every source is ingested into the same database and every row
keeps its origin: **project names from anywhere but the primary `~/.claude`
are prefixed with a label** — `build-server/gem-trip`, `.claude-work/api` —
so grouping, filtering and per-project costs stay honest even when two
machines both have a project called `src`.

The places looked at:

| Source | Found how | Label |
|---|---|---|
| Primary `~/.claude` | `CLAUDE_CONFIG_DIR`, else `~/.claude` | none (names unchanged) |
| Sibling directories | any `.claude*` folder next to the primary one, searched to the same depth as an extra location | the folder name |
| Extra locations | each configured path searched a few levels deep | the folder name, or its parent when the folder is just `.claude` |
| Remote machines | SSH, from `~/.ssh/config` or an explicit list | the host name, plus the directory name when a machine has more than one |
| **Cowork** | Claude Desktop's session store, auto-detected | `cowork` |

A directory counts as a Claude directory when it has a `projects/`
subdirectory **and** either a `.claude*` name, a known settings/state file, or
actual transcripts inside `projects/`. That last rule is what lets an extra
location point *above* the real directory — at a backup drive holding
`backups/<machine>/.claude`, say — and still be found. Searching stops at each
match and skips the usual heavy directories (`node_modules`, `.git`, …).

Siblings get the same depth search, so `~/.claude-archive/oldbox/.claude`
works as well as a plain `~/.claude-work`. Only the top-level name is filtered
to `.claude*`, so this never walks the whole home directory.

### Cowork (Claude Desktop)

Cowork runs Claude Code inside a per-session sandbox, and each sandbox keeps a
complete Claude directory of its own — ordinary transcripts, in the ordinary
format. They are picked up automatically when Claude Desktop is installed, at:

| Platform | Path |
|---|---|
| Windows | `%APPDATA%\Claude\local-agent-mode-sessions` |
| macOS | `~/Library/Application Support/Claude/local-agent-mode-sessions` |
| Linux | `~/.config/Claude/local-agent-mode-sessions` |

All sandboxes share the single label `cowork`, and each session is named by
the **title the desktop app shows** — `cowork/Refactor the billing module`.
Without that, every session would appear as `local_9f3c1a20-…/outputs`, since
each sandbox is its own directory and their working directory is always the
same `outputs` path. That sandbox cwd is deliberately not recorded, so the
title is what the dashboard groups on.

Turn it off with `--no-cowork` (or `"cowork": false`); point it somewhere else
with `--cowork-dir PATH`. Nothing happens on a machine without the desktop app.

**Cost is estimated from `pricing.py`, the same as every other source**, even
though each sandbox also has an `audit.jsonl` carrying a CLI-reported
`total_cost_usd`. That looks like the better source and isn't: those records
only exist for runs that finished and reported, and a run that never reported
leaves no trace in them. On the machine this was built against, `audit.jsonl`
accounted for $7.47 while the transcripts showed $21.85 — the difference was a
single session, the most expensive one, that audit never recorded at all.
Across the sessions audit *does* cover, the estimate lands within 3% in
aggregate ($7.23 vs $7.47). Complete coverage with a small estimation error
beats exact figures with a two-thirds hole in them.

### One-off, from the command line

```
.\generate-dashboard.ps1 -ExtraDir D:\backups -Remote box1,box2
./generate-dashboard.sh  --extra-dir ~/backups --remote box1 --remote box2
```

| Flag (ps1 / sh) | Effect |
|---|---|
| `-ExtraDir` / `--extra-dir` | also search this path for Claude directories (repeatable) |
| `-Depth` / `--depth` | how many levels below an extra dir to search (default 4) |
| `-NoSiblings` / `--no-siblings` | ignore sibling `.claude*` directories |
| `-NoCowork` / `--no-cowork` | ignore Claude Desktop's Cowork sessions |
| `-CoworkDir` / `--cowork-dir` | read a Cowork session store from this path instead |
| `-Remote` / `--remote` | collect from this SSH host (repeatable) |
| `-SshConfig` / `--ssh-config` | collect from every host named in `~/.ssh/config` |
| `-RemoteFull` / `--remote-full` | re-fetch all remote transcripts, not just new ones |
| `-SshTimeout` / `--ssh-timeout` | per-host time limit (default 300s) |

`python jsonl_ingest.py --list-ssh-hosts` prints exactly which hosts
`--ssh-config` would use, before any connection is made;
`--remote-status` prints what each host last did and why it may be paused.

### Standing configuration

Copy `sources.example.json` to `sources.json` (gitignored) to make it
permanent — this is also the only way the live receiver picks up extra
sources, since it reconciles on its own schedule:

```json
{
  "extra_locations": ["D:/backups/claude-machines"],
  "scan_sibling_claude_dirs": true,
  "depth": 4,
  "remotes": ["build-server", "mac-mini"],
  "use_ssh_config": false,
  "ssh_options": ["-i", "~/.ssh/id_claude"],
  "ssh_connect_timeout": 8,
  "ssh_timeout": 300,
  "remote_budget": 600,
  "cowork": true,
  "cowork_paths": [],
  "db": "C:/claude-lens/metrics.db"
}
```

CLI flags add to this file rather than replacing it. The three timing keys
bound how long a bad host may make anything wait — see
[A broken remote must never cost you anything](#a-broken-remote-must-never-cost-you-anything).

### Where the database lives

`metrics.db` sits next to the scripts by default. Every entry point
(`jsonl_ingest.py`, `build_dashboard.py`, `digest.py`, `receiver.py`,
`check_live.py`, `report_index.py`) takes `--db PATH` to put it somewhere
else, and resolves the location the same way:

| Order | Source |
|---|---|
| 1 | `--db PATH` on the command line |
| 2 | the `CLAUDE_LENS_DB` environment variable |
| 3 | the `"db"` key in `sources.json` |
| 4 | `metrics.db` beside the scripts |

The reason to move it: SQLite's write-ahead log is not reliable on a network
share, and a checkout that lives on one will eventually meet a transient
`disk I/O error`. Point `"db"` at local disk and leave the reports on the
share. The setting is read by every entry point, so setting it once in
`sources.json` moves the database for the background receiver too.

### How remote collection works

For each host, one `ssh` call runs a small POSIX shell script (`sh`, `find`,
`tar` — no agent, nothing installed) that finds every `.claude*` directory
with a `projects/` subtree under `$HOME` and streams the transcripts back as a
gzipped tar. They land in `remote-cache/<host>/` and are then ingested exactly
like a local directory.

- **Incremental.** Only transcripts modified since the last successful fetch
  are sent (with an hour of slack for clock skew). The first fetch from a busy
  machine is the slow one.
- **Container mounts.** `projects/` is also looked for one level below the
  match, which is where a Docker host-mount puts it: a container's `~/.claude`
  bound to `~/.claude-<project>/data` on the host. Each such mount is labeled
  after its `.claude-<project>` folder, so several on one machine stay
  distinct instead of all being called `data`.
- **Read-only and quiet.** Nothing is written on the remote, and no `sudo` is
  used. Only `*.jsonl` transcripts are transferred — no settings, no
  credentials.
- **Requirements.** Key-based SSH auth and a POSIX remote. Windows remotes are
  not supported — copy their `.claude` to a shared folder and use
  `--extra-dir`.
- **Trust.** Extraction refuses any archive member that would land outside the
  host's own cache directory.

### A broken remote must never cost you anything

Missing or wrong SSH credentials are the most common problem here, and a
background collector that stalls on them is worse than no collector. Four
mechanisms make a bad host cheap:

| Mechanism | Effect |
|---|---|
| `BatchMode=yes` + `NumberOfPasswordPrompts=0` | a missing key fails in well under a second instead of waiting on a password prompt |
| `ConnectTimeout` (default 8s) | bounds a machine that is powered off or firewalled |
| `ServerAliveInterval=15` × 3 | a connection that dies mid-transfer is torn down in ~45s, not at the overall timeout; a slow-but-progressing transfer is untouched |
| Failure backoff | a failed host is *parked* rather than retried every pass |

Backoff is by failure kind, because a missing key is a state and not a blip:
auth failures park the host for **6h**, a machine with no Claude directory for
**12h**, and anything transient backs off **15m → 30m → 1h …** capped at 12h.
One success clears all of it. On top of that, `remote_budget` (default 600s)
caps what *all* hosts together may take in a single background pass.

Measured on this setup:

```
pass 1:  9.83s   10.255.255.1       FAIL   8.0s  retry in 15m [unreachable]
                 raspberrypi.local  ok     1.8s  21 files
pass 2:  0.32s   10.255.255.1       SKIPPED (backing off, retry in 14m)
                 raspberrypi.local  ok     0.3s  0 files
```

A wrong key against a reachable host fails in **0.24s**. Throughout, a host
that cannot be reached is still *reported* from its existing cache — its
history does not vanish from the dashboard because the machine is asleep — and
the local reconcile always runs regardless.

`python jsonl_ingest.py --remote-status` shows why a host is quiet:

```
HOST                         LAST OK              FAILS  STATUS
raspberrypi.local            2026-08-22 15:22         0  ok
build-server                 never                    3  backing off 6h - Permission denied (publickey).
```

An explicit `--remote HOST` run always ignores the backoff — if you just fixed
the key, you do not have to wait for it.

A host name that starts with `-` or contains whitespace is refused wherever it
comes from (`--remote`, `sources.json`, `~/.ssh/config`), and the host is
passed to ssh after `--`: otherwise `-oProxyCommand=...` in a config file would
be an option, and ssh would run it. A fetch where some files could not be
written to the cache (a Windows path over 260 characters, say) counts as a
failure, so those files are fetched again rather than skipped for good; tar's
"file changed as we read it", which an active session on the remote causes,
does not.

## Older transcript formats

Claude Code's transcript format has changed over time, and Claude Lens reads
the older shapes as well as the current one — worth knowing about if you have
history going back a while, or you collect from a machine running an older
CLI.

The consequential difference is how a typed prompt is marked. Current builds
tag it `origin.kind == "human"`. Builds before that wrote no `origin` at all,
which makes a typed prompt and a tool result structurally alike — both are
`type: "user"` carrying a `promptId`. Because every API request is attributed
to the prompt above it, an unrecognised prompt did not merely go missing
itself: **the whole session's token usage went with it.**

Each transcript is therefore classified on its own, by whether any user entry
in it actually uses the marker — not by version number, since the marker
appeared mid-way through the 2.1.x series. Files that use it keep the strict
rule. Files that don't fall back to recognising a prompt by shape: a user turn
that is not a tool result, not harness-injected, not a subagent's own turn,
and that has text.

The loose rule is applied *only* where the marker is genuinely absent. Modern
transcripts are full of user entries with plain text and no origin — `/clear`
wrappers, compaction summaries, `[Request interrupted by user]` — and reading
those as prompts would invent rows and misattribute usage.

Also handled: subagent work interleaved into the main transcript (older
layouts flagged it `isSidechain`; current ones use
`<session>/subagents/agent-*.jsonl`), and session ids taken from the
transcript body rather than assumed from the filename.

Upgrading re-parses every transcript once (schema v5) to backfill what earlier
versions dropped. On the machine this was developed against, one older remote
went from 209 recorded API requests to 1,201, and from 25K output tokens to
917K.

## What newer transcripts add (CLI up to 2.1.334, schema v11)

Recent CLIs write far more into a transcript than prompts and responses.
Read against 414 real transcripts from CLI 2.1.209 to 2.1.334:

- **Prompts typed into a plugin's window are yours.** A plugin that submits
  what a person typed writes `origin: {"kind": "plugin", "asUser": true}`.
  Those were read as harness turns and folded into the prompt before them -
  560 typed prompts on the machine this was developed against. A plugin turn
  without `asUser` is still a harness turn.
- **Worktrees belong to their repository.** A session in
  `<repo>/.claude/worktrees/<name>` is filed under the repository's project,
  not one project per worktree. A project folder name Claude Code truncated
  (over 200 characters, with a hash appended) or pinned with
  `CLAUDE_CODE_PROJECT_DIR_NAME` is replaced by one derived from the session's
  recorded working directory, encoded the way the CLI encodes it.
- **Claude Code's own session total.** The `cost-state` record is the CLI's
  running total for the session, by model, subagents included and carried
  across resumes. It is kept in `cli_cost` exactly as written and shown beside
  the estimate. It is a *lower bound*: a run that exits without writing one is
  missing from every later total. For a model the CLI cannot price (a gateway
  model) its figure is the CLI's own fallback estimate, and it says so
  (`hasUnknownModelCost`).
- **Titles, owners, pull requests, lineage.** `/rename` titles and the CLI's
  generated ones; the account and organization a session ran under; pull
  requests a session linked; and the session it was cleared, compacted, forked
  or spawned from. A fork's copies of its parent's requests (they carry
  `requestSessionId`) stay with the parent.
- **Per request:** the model asked for beside the one that answered, the
  advisor model, thinking time, the number of server-side iterations, real
  web searches (apart from fetches, which are free), the skill, plugin or MCP
  server and tool it ran under, a nested subagent's parent, and the CLI's hash
  of the request's cacheable shape. Only the hash is kept from the request
  records, never their contents. On real data a change of shape preceded 24
  of the 25 cache misses that idle time does not explain.
- **Per tool call:** the request that asked for it.
- **Per turn:** wall-clock duration and the stop hooks' outcome. Turns fired by
  a timer are kind `scheduled` or `loop`; a background session is marked as
  one.
- **Layouts the CLI documents but this machine had none of:** an
  `<id>.orphaned-<ts>-<suffix>.jsonl` file takes its session from its entries
  and never becomes the session's transcript, and a subagent file anywhere
  under `subagents/` (including `subagents/workflows/<run>/`) gets its session
  and agent id. Tested on synthetic files only.

One thing a transcript cannot tell you: the WebSearch tool runs its own
request (Haiku, `query_source` `web_search_tool`) and the transcript never
records it - its tokens, its cost and its searches exist only in live
telemetry and in the `cost-state` total. A session read only from its
transcript under-counts WebSearch accordingly.

## What a prompt row actually says

### The text

A prompt is not always one block of text. Working through the IDE extension,
what reaches the transcript is *several* text blocks: one or more envelopes
describing the editor's state, then the sentence the person typed.

```
<ide_opened_file>The user opened the file /very/long/path/to/module.py in
the IDE. This may or may not be related to the current task.</ide_opened_file>
rename the widget factory
```

Claude Lens drops the envelopes -- `<ide_opened_file>`, `<ide_selection>`,
`<ide_diagnostics>`, any other `<ide_...>` wrapper, and `<system-reminder>` --
and stores what is left. Before it did, every IDE-driven prompt was stored
envelope-first, so the dashboard showed rows of identical "The user opened the
file..." text and searching for a phrase someone had typed found nothing.

If a turn is *nothing but* an envelope, the envelope's contents are stored
rather than an empty string: a row that says something is more use than a
blank one. A turn is treated as harness-injected only when every one of its
text blocks is an envelope or a known harness opener.

### The kind

Not every prompt was typed. `prompts.kind` says which is which:

| kind | What it is |
|---|---|
| `human` | someone typed it (`origin.kind == "human"`); `injected = 0` |
| `task-notification` | a background agent reporting back |
| `coordinator` | a coordinating agent driving the session |
| `loop` | a turn dispatched by `/loop` |
| `scheduled` | a turn dispatched by a schedule or cron routine |
| `team` | a message from another Claude session |
| `command` | a slash command dispatched by the harness (the receiver reads it from OTel's `command_name` / `command_source`) |
| `other` | marked as non-human by a marker this version does not know |

An origin marker this version has never seen is stored as `other` rather than
dropped, so a kind a later CLI invents still shows up as "not typed by a
person" instead of quietly counting as one.

Everything but `human` is stored with `injected = 1` and a `canonical_id`
pointing at the most recent human prompt at or before it, so its cost is
folded into the turn that caused it. This matters most for background agents:
their transcripts are attributed to the `<task-notification>` prompt, not to
the prompt you typed, and without the fold their spend appears as rows nobody
recognises.

### What else a row carries

Beyond tokens, cost and file changes, each prompt row records what the turn
actually did:

| Field | What it means |
|---|---|
| `effort` | The reasoning effort most of the turn's requests ran at. |
| `thinking` | Thinking tokens, which are output tokens and are billed as such. |
| `fast_calls` | Requests served in fast mode, billed at twice the list rate. |
| `errors` | Tool calls that came back as errors. |
| `max_tokens_stops` | Responses that hit the output ceiling and had to be continued -- each one is a request paid for twice. |
| `web_searches` | Server-side tool requests (web search, web fetch). |
| `peak_ctx` | The largest context any one request of the turn carried. |
| `misses` / `cache_miss_cost` | Cache misses and what re-writing the cache cost. See below. |
| `tool_attrib` | The turn's input-side cost shared out across its tools. |
| `skills` | Skills invoked on the turn, by name, with a count each. |
| `session` / `conv` | The session it belongs to, and its conversation page. |

`tool_attrib` is **an attribution, not a measurement**. A tool result enters
the context once and is then re-read on every later request of the turn, so
the turn's whole input-side bill (cache read + cache write + uncached input)
is divided among its tools in proportion to result bytes. The totals are
exact; the split is a model of where they came from. A tool whose result size
was never recorded falls back to its share of the call count.

### Cache misses, and what they cost

Claude Code caches the conversation so far and re-reads it at a tenth of the
input rate. When that cache is cold the whole context is *written* again, at
1.25x or 2x the input rate -- the single most expensive thing that can happen
to a long session, and until now it happened invisibly.

A request is counted as a miss when more than half its input was cache writes
*and* the request before it was reading from a cache -- there was a warm cache
and this request did not use it. The cause is the first that fits:

| Cause | What happened |
|---|---|
| `model_switch` | The model changed under the session. Each model caches separately. |
| `effort_switch` / `speed_switch` | Reasoning effort or fast mode changed. |
| `compact` | The conversation was compacted between the two requests. |
| `idle_gap` | The session sat idle past the cache's TTL -- 60 minutes for the main conversation on the Anthropic API, 5 minutes elsewhere. |
| `unknown` | None of the above fits. Left as itself rather than guessed at. |

`miss_cost` is that request's cache-write tokens at its own rate, so "an hour
away from the keyboard cost $0.57" is a sentence the data can now support.

### Sessions, context and billing blocks

Three more tables ride along with the rows:

- **`sessions`** -- one row per session: span, prompts, calls, cost, tokens,
  cache hit fraction, models used, model switches, dominant effort,
  compactions, peak context, misses and their cost, the cache TTL its
  subagents ran at, and the first prompt's text.
- **`ctx`** -- the context series: one point per main-conversation request
  carrying the measured `context_tokens`, cache reads and writes, the model,
  whether it missed the cache and why, any compaction or switch that landed
  since the previous request, a `turn` flag on the first request of each
  prompt, and the tool calls (`tools`) and failed tool calls (`terr`) that
  landed between the previous request and this one -- which is exactly the set
  whose results this request is carrying, so the density lane and the context
  curve measure the same thing at the same x. A subagent's own tool calls are
  its own work and stay out, for the same reason its requests do.
  Subagent requests are left out; they run against their own context,
  so mixing them in would draw a sawtooth that never happened. Capped at
  200,000 points -- past that, whole sessions are dropped oldest-first and the
  notice bar says how many.

  "Main conversation" means `query_source` in (`main`, `repl_main_thread`).
  Those are the same requests under two names: a transcript writes the first,
  the CLI's own telemetry writes the second, and an OTel row wins every
  conflict -- so on a machine running the receiver almost every main request
  ends up carrying the telemetry name. Matching only `main` kept the handful
  of requests OTel never saw, and the curve drawn from them jumped days at a
  time and invented `idle_gap` misses across the holes.
- **`agent_spans`** -- one row per subagent run: the session it belongs to,
  when it was launched, when its last request landed, its type, description,
  model, calls, output tokens and cost. The launch time comes from the
  `agents` table (the moment the Agent tool was called) and the end from the
  agent's own requests, because nothing anywhere records that a subagent
  *finished*. Cost is priced here rather than summed off `cost_usd`, which is
  NULL on every transcript-sourced subagent request. `--no-prompt-text` blanks
  the descriptions, which are the user's own words.
- **`blocks`** -- ccusage-style 5-hour billing blocks over the last 30 days,
  and for the open one a burn rate (tokens and dollars per minute over the
  last half hour) with a projected cost at the block's end.

Alongside them the payload carries the tool-use system prompt `overhead`
(re-sent on every request; an upper bound, since it is usually cached),
per-tool error rates, whether costs are `list` or `contracted`, and
Anthropic's published `baseline` of about $13 per active developer per day
(p90 $30), so "expensive" can be told from "ordinary" without guessing.

## Sessions view

A **Prompts / Sessions** switch sits at the left of the filter bar
(persisted, like the chart choice) and swaps the table below the chart for
one row per session, sharing every filter the prompts table uses: date
range, product, project, model and search. Columns: session (title, or the
first prompt's text, or the id), project, start, duration, prompts, API
calls, cost (`~` when estimated), cache hit %, misses, miss cost, one pill
per model used, model switches, compactions, peak context, and a
subagent-cache-TTL badge. Click a row (or focus it and press Enter/Space) to
open its detail panel:

- the **session timeline** for that session (see below);
- its cache misses, each with the time, cause, context size, tokens
  re-written and a cost (the session's exact `miss_cost` shared out across
  its misses in proportion to what each one re-wrote);
- its model-switch / effort-switch / speed-switch / compaction events;
- a **Show prompts** button that sets the session as a filter, switches back
  to the Prompts view and shows a removable chip ("Session: ...") in the
  filter bar so the narrowed view is never a mystery. Clearing the chip
  clears the filter without changing the view.

The session filter persists across the 5-minute auto-refresh like every
other filter, and is checked against the freshly loaded session table the
moment that table exists — a session id that no longer names anything (a
genuinely stale payload, not the ordinary case of the same page reloading
itself) is dropped rather than left filtering every prompt away with no
visible reason why.

### Session timeline

One drawing, four lanes over a single time axis, so the shape of a session
can be read in one pass:

1. **The turn ruler.** A tick and a number at each prompt, with *every* turn
   given a band in one of two tones so the boundaries are visible without a
   line per prompt. (Both tones are drawn deliberately: filling only the even
   turns left the odd ones as bare page, which read as the gaps between bands
   rather than as bands, and so gave no hint that they could be hovered like
   their neighbours.) The whole column -- ruler plus the cost bar under it --
   is one hit area: a turn's tooltip gives its time, the prompt text, its
   cost, output tokens, wall time, API calls and tool calls. Numbers are
   printed only where the last one left room, so a two-hundred-prompt session
   rules itself rather than drawing a grey smear.
2. **Cost per turn.** One bar per prompt, standing on the context plot's own
   ceiling line, so "which turns were expensive?" is answerable without
   opening anything. Deliberately one flat neutral colour: height already
   carries the magnitude, and every colour in this drawing means a category,
   so a bar in one of them would read as membership. On many sessions the
   turns cost about the same and the lane is near flat -- which is the answer,
   not a failure to draw one.
3. **The context stack.** Cache-read, uncached-input and cache-write stacked
   bottom-up so their sum traces the context curve itself (no separate line
   needed beyond the stack's own outline). Cache misses are dots coloured by
   cause, from the same categorical palette and cause table as the backend
   classification above; compaction and model/effort/speed switches are
   dashed vertical marks with a tooltip.
4. **Tool-call density.** One bar per request, as tall as the tool results
   that request was carrying, with whatever failed drawn over its share in the
   error colour. It sits directly under the curve because the two are the same
   measurement seen twice: a turn that reads twenty files is a turn whose
   context climbs, and this is where reading is told from writing. The lane is
   scaled to twice the 95th percentile rather than to the maximum -- for the
   reason the calendar heatmap gives, one request that unpacked forty results
   would otherwise push every ordinary one (one or two) below a pixel. A bar
   over the ceiling is drawn full height and capped, so it reads as off the
   scale rather than merely tall.
5. **The subagent lane.** One bar per subagent run, from launch to its last
   request, packed into as few rows as will hold them so concurrent runs are
   visibly concurrent. Wide enough bars carry the agent's description; every
   bar's tooltip carries its type, model, span, calls, output and cost. All
   one colour on purpose -- the categorical palette is already spoken for by
   cache-miss cause in the same drawing.
6. **The time axis**, in one of two modes, toggled beside the heading and
   persisted like any other filter:
   - **activity** (the default) keeps time linear *inside* a working stretch
     and collapses any idle run over 20 minutes into a fixed hatched gutter
     labelled with what it swallowed ("16h idle"). A session that ran 137
     hours and worked for nine of them draws its nine hours across the chart
     instead of as slivers between nights.
   - **elapsed** is the plain linear axis, for the times the question is
     "was this an evening or a fortnight?".

   Either way the areas are **split at every idle run**, in both modes. An
   area drawn straight across a gap ramps from the last request before a
   night to the first after it -- a climb of context that never happened.

   **Past twelve hours the timeline scrolls.** Up to twelve hours of drawn
   time the whole session fits the visible width, as before. Longer than
   that, the drawing keeps the scale at which twelve hours fill the view and
   grows wider, with a horizontal scrollbar under it; the y axis and lane
   captions stay pinned at the left edge, and the readout and legend stay
   put. "Drawn time" follows the axis: wall-clock time on **elapsed**, the
   working time alone on **activity** (idle gutters are added at their fixed
   width). So a session that worked nine hours across six days fits in
   activity mode and scrolls in elapsed. The scroll position survives a
   resize, an axis switch and the auto-refresh. The drawing is capped at
   120,000 px; a session long enough to pass that (several weeks on the
   elapsed axis) is drawn at a smaller scale rather than at twelve hours a
   view.

The lanes are separated by a gap and a hairline rather than butted together.
It is a small distance on purpose: the cost bars used to stand on the context
plot's own ceiling line, which saved a line and cost the reader the boundary,
and nine pixels with a rule in them is the difference between four lanes and
one block with stripes through it.

**The gaps have to stay empty to be gaps.** Everything that belongs to every
lane -- a turn's wash, a compressed-idle hatch, a turn tick, the hover
highlight -- is drawn once per lane rather than as one shape down the whole
chart, because one shape paints the clear space back in with the same colour
as the lanes. Adding a mark that spans the drawing means adding it to
`perLane()`; and the bottom of the drawing is the bottom of the last lane
that has something in it, not the bottom of the space reserved for one, or
every such mark hangs below the last lane and into the axis.

### Reading the timeline

The chart has two halves, and the strip under it reports whichever one the
pointer is in:

- **The top half** -- the turn ruler and the cost bars -- is about a *whole
  prompt*. Point at it and that turn's column lights through every lane, and
  the strip gives the prompt's text, cost, output, wall time, API calls, tool
  calls, cache misses, subagents launched, and the context it left behind.
- **The bottom half** -- the context stack, the tool lane, the subagent lane
  -- is about what happened *inside* a prompt. Point at it and a crosshair
  snaps to the nearest request, and the strip gives that request's context,
  the three parts that make it up, its tool results, its model, and any cache
  miss, event or subagent running at that moment. Point at a subagent's own
  bar and the strip reports that run instead. Point at a bar in the tool
  lane and it reports the tool calls behind it: how many, how many failed,
  their run time and result size, and the count per tool (`Bash 5`,
  `Edit 2`, skills as `Skill:<name>`), with the window they were made in.
  On a long session several requests' bars share a pixel column, and the
  ones under the pointer are reported together. A stretch of the tool lane
  with no bar under the pointer reports the nearest request, as the rest of
  the bottom half does.
- Point at neither and the strip gives the session: requests, turns,
  subagents, and which axis is in use.

**Nothing floats.** An earlier version put this in a panel that followed the
pointer, which is the obvious design and the wrong one: on a drawing this
dense the panel covered the marks it was describing, the crosshair included,
so reading a value meant losing sight of where the value was. A strip under
the chart cannot occlude anything, and it has room for a line of prompt text
that a tooltip did not. Its height is reserved, so crossing between the two
halves does not shuffle the page.

Keyboard reaches both states: every turn column and subagent run is focusable
and reports itself into the same strip. The marks keep short `<title>`
tooltips as their accessible names -- short deliberately, because a four-line
native tooltip over the ruler would occlude exactly what moving the readout
out of the way was meant to stop covering.

A session with no context series (dropped by the payload's 200,000-point
cap) says so instead of drawing an empty chart. Two matching day charts live
in the chart selector: **"Context: peak / day"** (the largest single
request's context per day) and **"Cache misses: cost / day"** (the day's
total miss cost).

### Cache-health tile

A **Cache health** tile beside the cost tile shows the cache hit rate for
the current filter, and, once there is at least one miss, the miss count,
total miss cost and the most common cause — "no cached input in this slice"
or "no cache misses" when there is nothing to report, rather than a blank
tile.

### 5-hour blocks and the burn-rate tile

The **5h blocks** chart view draws one bar per ccusage-style billing block
(cost on the y axis, the open block outlined), honouring the date range and
nothing else - it is account-wide, and its title says so; it is not offered on a
Bedrock/Vertex install. A block's cost reads `~$` when any request in it was
costed from the rate table rather than reported by the CLI, and requests on
unpriced models are counted in its tooltip rather than silently added as $0. A
**Current 5h block** tile shows the open block's burn rate — tokens/min,
$/min, projected cost at close, minutes left — from the payload's `burn`
figure; it is hidden entirely between blocks (nothing to project) and on a
Bedrock/Vertex install, where the 5-hour concept does not apply. The rate is
averaged over the last 30 minutes, or however long the block has actually
been open if that is less — a block two minutes old is not diluted by
dividing over 30 minutes of mostly-nothing, and a request from the block
before it is never counted into a young block's rate.

### Heatmap

The **Heatmap** chart view is a GitHub-style calendar of daily cost, weeks
as columns and weekdays as rows, coloured on the same ironbow ramp as the
stacked charts — but scaled by quartile of the days that had any spend, not
by a fraction of the maximum, so one unusually expensive day cannot flatten
every ordinary day onto the same rung. A day with no activity is the grid
colour, not the bottom of the ramp: quiet is not the same as cheap. Hovering
or focusing a day shows its cost, prompt count and output tokens; below the
calendar, a current-streak / longest-streak readout. Under a date range the
calendar covers exactly that range; under "All" it covers the last 26 weeks.

## Pricing and cost estimates

Rows that came from a transcript carry no cost — Claude Code only reports one
over OTel — so their cost is estimated from the table in `pricing.py` and
shown with a `~` prefix. Live rows use the CLI's own figure and are never
re-estimated, with one exception: a third-party model behind a gateway, which
the CLI cannot price (see [Third-party models](#third-party-models)). A model with no entry is **named on the page and counted as
$0.00 deliberately**; an unknown cost is not a zero cost.

Ids match a table key by prefix, but only at a boundary: a date or a `[1m]`
may follow the key, a longer version number may not. `claude-opus-5-5` is not
`claude-opus-5` with a suffix, and before this rule it was billed as one - 83%
over on Opus 5.5's real $4/$20 - while the page called it priced. A model the
table has never heard of now comes out unpriced and named, never as its
nearest neighbour.

Five things can move a request off the base rate. `pricing.resolve()`
applies the first four in this order; the long-prompt card depends on the
request rather than the model, so `cost_at(long_prompt=True)` applies it:

| | What it does | Applies to |
|---|---|---|
| Promotion (`INTRO_PRICES`) | A rate that expires on a date, applied only when the request's timestamp is before it | First-party only — a promotion on the Anthropic API says nothing about a marketplace's rate card. Empty today: Claude Sonnet 5's $2/$10 lived here until the September 2026 rise was cancelled and the rate became permanent |
| Fast mode (`FAST_PRICES`) | 2x list for requests the transcript recorded as `usage.speed = "fast"` | Claude Fable 5.2 and Mythos 5.2 ($16/$80), Opus 5.6 and 5.5 ($8/$40) and Opus 5, Anthropic provider only — fast mode is not offered on Bedrock, Vertex or Foundry. Opus 4.8 keeps its entry for requests made before it lost fast mode on 2026-11-30 |
| Data residency (`GEO_PREMIUM_MULT`) | 1.1x input and output when a request pinned inference to a geography (`usage.inference_geo = "us"`) | Models that support pinning — Opus 4.6 / Sonnet 4.6 and later, first-party only |
| Long prompt (`LONG_PROMPT_MULT`) | 5x input and output when one request's whole prompt — uncached input plus cache reads plus cache writes — is over 100K tokens | Claude Haiku 5.5: $0.10/$0.50 up to 100K, $0.50/$2.50 beyond. Decided per request, so every query that sums requests before pricing them also groups by `LONG_PROMPT_SQL`; a hundred short prompts never add up to a long one |
| Cache read (`CACHE_READ_MULT_BY_MODEL`) | A per-model multiple of the input rate, default 0.1 | Claude Fable 5.1 / 5.2 and Claude Mythos 5.1 / 5.2 read cache at **0.025x** — $0.25/MTok against a $10 input rate, $0.20 against $8. On a cache-heavy agent, using 0.1x there overstates the bill fourfold. Claude Opus 5.6 / 5.5 and Sonnet 5.6 / 5.5 read at **0.05x** ($0.20 against $4, $0.10 against $2) |

The cache multipliers apply to whichever input rate came out of the others,
so a fast-mode cache read costs a tenth of the *fast* input rate, not of
list, and a long Haiku 5.5 prompt's cache read a tenth of $0.50.

**Web search is billed per search** on top of tokens: $10 per 1,000
(`pricing.WEB_SEARCH_USD`). A transcript counts searches in
`usage.server_tool_use.web_search_requests`, stored separately from web
fetches (which carry no fee) since schema v11. Live rows already include the
fee in the CLI's own `cost_usd`, so it is added to estimates only.

**The table is checked against Claude Code's own arithmetic.** Transcripts
written by recent CLIs end with a `cost-state` record: the CLI's measured
session total, broken down by model with the token counts it was computed
from. `test_pricing.CliCostAgreement` holds a few of those lines and requires
this table to reproduce them to the cent. That is how two errors came to
light: Sonnet 5.5's cache reads were billed at 0.1x instead of 0.05x, twice
the real rate on most of what a session spends, and web searches were not
billed at all. When a rate card changes, add a case there.

**Managed `modelPricing` is read too.** When an organization sets its
contracted rates in Claude Code's managed settings (see "List price or your
price" below), the CLI bills at those rates, and estimates here use the same
rows so a transcript-only row and a live row for the same work agree. A row is
used exactly as written - no fast-mode, residency or long-prompt adjustment,
which is the CLI's documented behaviour - and `multiplier` scales every model
without a row. A row may name a model this table does not know, such as a
gateway model, which is then priced instead of reported as unpriced. The
`cacheWrite5m` / `cacheWrite1h` keys added in CLI 2.1.334 are honoured; its
Haiku 5.5 `longPrompt` key is undocumented and ignored. Put
`"ignore_managed_pricing": true` in `pricing.local.json` to estimate at list
price regardless.

Retired models keep their rates — old transcripts still need costing — and
gain a retirement date in `pricing.RETIRED`, so a model whose line simply
stops can be annotated rather than leaving a reader to wonder.
`pricing.status(model)` answers `"active"` / `"retired"` / `"unknown"`, where
`"unknown"` is the same set of ids that are reported as unpriced. A date in
the future is an announced deprecation: the model stays `"active"` until that
day (Claude Opus 4.5, retiring 2027-01-22), and `retired_on()` already returns
the date. Claude Sonnet 4.5 retired from the Anthropic API on 2026-11-30 and
is still served on Bedrock; the table holds one date per model, the
first-party one.

`pricing.tool_prompt_tokens(model)` holds Anthropic's published per-model size
of the tool-use system prompt (286 tokens on Opus 5, 675 on Opus 4.7, 400 for
a model with no published figure). Claude Code sends tool definitions on every
request whether or not a tool is called, so this is a floor on every turn's
input and the basis of the dashboard's harness-overhead estimate.

Everything above is overridable in `pricing.local.json` without editing the
table — per-provider rates, `cache_read_mult`, `fast_prices`,
`unsplit_cache_multiplier` and deployment-ARN `model_aliases`.
`pricing.example.json` documents the shape and is the file to copy.

## Third-party models

Claude Code can run other vendors' models through an LLM gateway such as
OpenRouter, named `vendor/model` (`openai/gpt-6.3-astra`). It has no rate for
them, so the cost it reports is an Opus rate applied to somebody else's
tokens. On one real machine that was 100 times too high for a DeepSeek model
and a third too low for a GPT one. The dashboard keeps that figure in
`cost_usd` but does not use it. Each request's cost is, in order:

1. **OpenRouter's actual charge**, if you have fetched it.
2. **An estimate** (`~`) from the gateway's prices: by exact model id
   (`:free` and `:batch` are separate products), at the price in force that
   day, with prompt-size and time-of-day tiers.
3. **$0.00, with the model named** in the notice bar, if there is no price.

Two commands get the data. Neither runs on its own:

```
python openrouter.py prices             # public price list; no key needed
python openrouter.py charges --dry-run  # how many requests have no charge yet
python openrouter.py charges            # look them up
```

`prices` writes `openrouter-prices.json` (gitignored). It records the date a
price was first seen and adds an entry only when one changes, so run it now
and then: a request older than the first entry uses that entry. Keep the
file - past prices cannot be downloaded again. A running receiver picks the
new prices up by itself.

`charges` sends your OpenRouter request ids to OpenRouter under your API key.
The key is read from the `OPENROUTER_API_KEY` environment variable and never
stored. Each request is looked up once; one OpenRouter has no record of is
tried three times. `--limit N` does the newest N.

To set a price yourself, use `pricing.local.json`, which wins over the
downloaded list. The provider is `openrouter`, or `gateway` for any other
gateway (whose prices are never guessed from OpenRouter's):

```json
{"prices": {"openrouter": {"acme/model-1":
    {"input": 1.0, "output": 4.0, "cache_read": 0.1}}}}
```

The **Gateway spend** tile totals these requests; hover it for each model and
the host that served it. Gateway requests are left out of the 5-hour blocks,
since they do not count toward a Claude subscription's limits. Claude models
reached through OpenRouter are routed the same way but keep Claude Code's
figure, which is right for them.

## Bedrock and Vertex

Claude Code can reach the same models through the Anthropic API, through
Amazon Bedrock (`CLAUDE_CODE_USE_BEDROCK=1`) or through Vertex AI
(`CLAUDE_CODE_USE_VERTEX=1`). **Collection is identical** — transcripts land in
the same place in the same format — but each route decorates the model id
differently, and that used to matter a great deal:

| Route | Model id as recorded |
|---|---|
| Anthropic API | `claude-opus-4-5-20251101` |
| Bedrock | `us.anthropic.claude-opus-4-5-20251101-v1:0` |
| Bedrock (ARN) | `arn:aws:bedrock:…:inference-profile/us.anthropic.claude-…` |
| Vertex AI | `claude-opus-4-5@20251101` |

Pricing is keyed on the plain Anthropic form, so **every Bedrock id used to
miss the table and be costed at $0.00** — silently, because the warning went
to stderr and the receiver runs without a console. Ids are now canonicalised
on the way in: the decoration is stripped, the original is kept in
`api_requests.model_raw`, and the detected provider in `api_requests.provider`.
Upgrading rewrites the ids already stored (schema v7), since transcript rows
are insert-or-ignore and a re-parse would never touch them.

What follows from the provider:

- **Rates are per provider.** The Bedrock and Vertex tables start as copies of
  the Anthropic list price, which is where they have historically sat. Treat
  that as an assumption, not a measurement — Bedrock rates vary by region,
  batch inference is discounted, and Provisioned Throughput bills per
  model-unit-hour, where a per-token estimate means nothing at all. Paste your
  own rate card into `pricing.local.json` (see `pricing.example.json`).
- **Promotional pricing is first-party only.** A promotion on the Anthropic
  API says nothing about a marketplace's rate card.
- **Deployment ARNs are reported, not guessed.** An application inference
  profile or provisioned-model ARN names a *deployment*, not a model — nothing
  in the id says which model it serves. Those stay unpriced and are named in
  the dashboard until you map them under `model_aliases`. An alias sets the
  model; the provider still comes from the original id, so an aliased Bedrock
  deployment is billed at Bedrock rates.
- **Subscription-only tiles disappear.** The plan gauges and the 5-hour
  rate-limit block describe a Claude subscription. Traffic billed to a cloud
  account is governed by that account's throughput quotas instead, so those
  tiles are hidden rather than shown as zero.
- **Unpriced models are named on the page**, not just on stderr — the failure
  that started all this was a confident, wrong $0.00 with nothing to explain
  it. This applies to any unpriced model, not only Bedrock ones, and to every
  one of them: the notice bar lists the whole set, dearest first. Its count is
  that list's length, so a slice made the page understate how many models it
  was costing at $0.00 and left the rest unnamed anywhere.

Rows recorded before provider tracking carry no provider and are treated as
first-party, so nothing changes for an existing install.

## Optional: live mode (OTel receiver)

For minute-fresh data and exact CLI-reported costs, run the receiver
(`python receiver.py`). It listens on `127.0.0.1:4318`, ingests Claude Code's
OpenTelemetry events live, re-runs the transcript reconciler hourly (heals any
gaps — transcripts on disk are the safety net), and rebuilds `dashboard.html`
within a minute of new data.

1. Enable telemetry for all sessions: `python install.py otel install` merges
   the block below into `~/.claude/settings.json` (add `--log-prompts` for
   prompt text, `--port N` to move the endpoint, `--dry-run` to see the change
   first). It never overwrites a key you set to another value unless you pass
   `--force`, and it is safe to run twice. Or add it by hand:

```json
"env": {
  "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
  "OTEL_LOGS_EXPORTER": "otlp",
  "OTEL_METRICS_EXPORTER": "none",
  "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
  "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
  "OTEL_LOG_TOOL_DETAILS": "1",
  "OTEL_LOG_USER_PROMPTS": "1"
}
```

   Telemetry variables are read from user settings only: Claude Code ignores
   them in a project's or a local settings file.

   (Prompt text never leaves the machine — the receiver binds localhost only.
   Sessions started before enablement are still captured via transcripts.)

   **Protocols.** The receiver accepts OTLP/HTTP in both encodings,
   `http/protobuf` and `http/json`, on the same endpoint. That matters because
   Claude Code's default changed to `http/protobuf` in CLI 2.1.323: a settings
   block without the `OTEL_EXPORTER_OTLP_PROTOCOL` line used to be refused
   with a 415 that nothing reported. Any other content type is still refused;
   the first refusal per content type is logged as an ERROR, and
   `python check_live.py` lists recent 415s and 400s from `receiver.log`.

   **`OTEL_LOG_TOOL_DETAILS=1`** is worth adding. Without it Claude Code
   redacts skill, plugin and MCP server names on every event (CLI 2.1.273+),
   so the cost-by-skill breakdown can only be filled from transcripts.

2. Keep the receiver running at login: `python install.py service install`.
   - **Windows** — registers a Task Scheduler task (no administrator rights
     needed) that starts at logon and has a one-minute heartbeat trigger, so a
     receiver that died is back within a minute. It runs under
     `conhost.exe --headless` rather than `pythonw`: no console window, and
     output still goes somewhere.
   - **Linux** — writes a systemd user unit
     (`~/.config/systemd/user/claude-lens-receiver.service`, `Restart=always`)
     and enables it.
   - macOS is not automated; run `python receiver.py --exit-on-code-change`
     under launchd yourself.

   Both pass `--exit-on-code-change`, so editing the code restarts the
   receiver instead of leaving the old version running (see "Keeping the
   receiver current"). `--name`, `--port` and `--db` are passed through, and
   `python install.py service uninstall` removes it.

   Only one receiver can run (port 4318 is the lock). `--port N` moves it and
   `--db PATH` chooses the database; `python receiver.py --help` lists both.

### What live rows carry that transcripts do not

Every attribute below is read straight from Claude Code's documented
[OpenTelemetry events](https://code.claude.com/docs/en/monitoring-usage):

| Event | Stored as |
|---|---|
| `claude_code.api_request` | `effort`, `speed` (`fast`/`normal`), `cost_usd` (or `cost_usd_micros`), `duration_ms`, and `context_tokens` = `input_tokens` + `cache_read_tokens` + `cache_creation_tokens` |
| `claude_code.api_error` | an `api_requests` row with `error` set (`"<status_code>: <error>"`) and every token count zero, so failures are visible without inflating usage |
| `claude_code.tool_result` | `input_bytes` (`tool_input_size_bytes`), `result_bytes` (`tool_result_size_bytes`), `duration_ms`, `is_error` (from `success`) and `error_type` |
| `claude_code.user_prompt` | `prompts.kind` from `command_name` / `command_source`, so `/loop`, `/schedule` and other command dispatches are separable from typed prompts |
| `claude_code.api_request` (CLI 2.1.300+) | `cache_5m_tokens` / `cache_1h_tokens` from `cache_creation_5m_tokens` / `cache_creation_1h_tokens`, so a live row is billed on its real cache TTLs without waiting for the transcript |
| `claude_code.api_request` (2.1.273+, `OTEL_LOG_TOOL_DETAILS=1`) | `skill`, `plugin`, `mcp_server`, `mcp_tool` - the cost attribution `/usage` shows. A redacted name is stored as unknown, never as the placeholder |
| any subagent event (2.1.310+) | `agent_name` from `agent_id` - the same id that names `subagents/agent-<id>.jsonl`, so live subagent rows join the `agents` table straight away - and `parent_agent_id` |
| `claude_code.tool_result` (2.1.310+) | `tool_calls.request_id`, the request whose response asked for the call |
| `claude_code.subagent_completed` | the `agents` row's type, resolved model, duration, tool uses and tokens |
| `claude_code.api_refusal`, `api_retries_exhausted`, `compaction`, `skill_activated`, `retention_sweep` | `session_events` kinds `refusal`, `retries_exhausted`, `compaction` (pre/post tokens; the transcript's own `compact` events are kept separate so the two never double count), `skill` (name and how it was triggered) and `retention_sweep` (transcripts Claude Code deleted) |
| `claude_code.hook_execution_complete` | failures only, as `hook_error`; one row per successful hook run would be one per tool call |
| Cowork (`service.name=cowork`, unprefixed event names) | the same handlers, filed under the Cowork product. Written from the documented shape; not yet checked against a real Cowork export, which needs a Team or Enterprise plan |

Two details worth knowing:

- **Rows are keyed on `request_id`, falling back to `client_request_id`.** The
  Anthropic request id exists only when the API answered; a timeout or a
  connection failure has none. Without the client-side id those rows would all
  be written with a NULL primary key — which SQLite accepts as often as it is
  asked — and a flaky network would fill the table with rows nothing can join
  or deduplicate.
- **An error never overwrites a success.** A retried attempt can carry the id
  of an attempt that later succeeded, so an existing row only gains the error
  text; its token counts are left alone.

### List price or your price

If your organization has contracted rates, an administrator sets
[`modelPricing`](https://code.claude.com/docs/en/settings-reference#modelpricing)
in managed settings and Claude Code reports *those* rates in `cost_usd`. Since
the numbers on the page then mean something different, every live row is
stamped with the basis in force when it arrived — `cost_basis` is `contracted`
when a managed `modelPricing` is found, `list` otherwise. The files checked,
in order:

```
/Library/Application Support/ClaudeCode/managed-settings.json   macOS
/etc/claude-code/managed-settings.json                          Linux and WSL
C:\Program Files\ClaudeCode\managed-settings.json               Windows
   ...plus managed-settings.d/*.json next to each
```

`modelPricing` is a managed-scope key — Claude Code ignores it in user,
project and local settings and in `--settings` — so only the managed files
are read. (Earlier versions read the user file too and labelled rows
`contracted` for a setting the CLI was ignoring.) The result is cached for
five minutes. The same rows feed the estimates for transcript-only rows; see
"Pricing and cost estimates".

`python check_live.py` reports the fill rate of each of these columns over the
newest rows, which is the quick way to confirm live capture is working (and to
tell "my CLI is too old for this attribute" from "the receiver is not running").

## Sharing and size

`build_dashboard.py` takes two options that matter once a dashboard leaves
your machine or your history gets long:

| Flag | Effect |
|---|---|
| `--no-prompt-text` | Blanks prompt text and session titles (a title summarises the conversation). Every number survives; nothing you typed is embedded. The page says it was redacted, no conversation pages are written (earlier ones are removed), and the `/insights` link is withheld from the page and from `index.html`: it is a `file:` URL under your home directory, so it carries your account name. |
| `--max-rows N` | Embeds only the newest N prompts (default 8000; `0` for no limit). |
| `--conversations N` | Writes a conversation page for the newest N prompts (default 300; `0` for none). |
| `--out DIR` | Writes `dashboard.html`, `index.html` and `conversations/` into DIR instead of the repository - a build for sharing, or a test build that the receiver's page should not be mixed up with. |
| `--db PATH` | Reads a database somewhere other than beside the script. |

The payload is re-parsed by the browser on every load and every 5-minute
auto-refresh, and each prompt costs roughly a kilobyte — so an unbounded
history eventually makes the page slow to open. When rows are dropped the
dashboard says so, so a shrinking "All" view is never a mystery.

Prompt text is otherwise embedded verbatim (first 400 characters), which is
worth remembering before sending `dashboard.html` to anyone.

Verbatim in value, not in bytes: the payload is JSON inside a `<script>`
element, and the HTML tokenizer looks for `</script` before any JavaScript
runs, so a prompt that merely mentions one would have closed the page's only
script element — no `DATA`, no table, and anything after the sequence parsed
as markup and run. `<`, `>` and `&` are therefore written as `\uXXXX`
escapes, which parse back to exactly the same characters.

Both flags — and `--conversations N` and `--db PATH` — are accepted by
`generate-dashboard.sh` / `.ps1` too, so a redacted build is one command:
`./generate-dashboard.sh --no-prompt-text --no-open`.

## Conversation pages

The dashboard says a prompt cost $4.80 and made 61 API calls. The obvious next
question -- *what did it actually do* -- used to mean opening a 40 MB JSONL
file and reading it with your eyes.

Every build writes `conversations/<prompt id>.html` for the newest 300 prompts
(`--conversations N`, `0` to turn it off). Prompts older than that have no
page, and the notice bar says how many, so an unlinked row reads as the cap it
is rather than as a transcript that went missing. Each page is self-contained,
in the dashboard's own theme, rendering that turn as it happened:

- what you typed, and what came back (assistant text and thinking, cut at 4000
  characters per block);
- every tool call, with its name, a 200-character summary of its input, the
  size of its result, and whether it failed;
- each subagent's own transcript, inlined under a boundary naming the
  subagent type and the model it actually ran on;
- the cost of each API request, from `metrics.db` rather than recomputed, and
  the turn's total in the header.

Clicking a row in the dashboard opens its page; `conversations/index.html`
lists them all and is linked from the landing page.

Three things are worth knowing:

- **They are prompt text.** `--no-prompt-text` writes none, for the same
  reason it blanks the rows - and removes any an earlier build left behind,
  which would otherwise still be on disk and linked from `index.html`.
- **They follow the figures, not just the transcript.** Each page carries a
  fingerprint of its costs, so a pricing fix or a late telemetry row rewrites
  it even though its transcript never changed.
- **They are escaped, not sanitised.** Everything from a transcript goes
  through `html.escape`, and the pages carry no JavaScript at all -- a prompt
  containing `<script>` renders as those nine characters.
- **They need the transcript.** A prompt whose JSONL has been deleted or
  compacted away is skipped, and the dashboard's notice bar says how many.
- **The filename is never the raw prompt id.** An id matching
  `^[A-Za-z0-9._-]{1,120}$` is used as-is; anything else — including one
  crafted to escape the directory — is replaced by a short hash of it, so a
  page can never be written outside `conversations/`.

A page is only rewritten when its transcript has moved, so the receiver's
once-a-minute rebuild costs one `stat()` per session rather than three hundred
file writes. After writing the current window, any page that fell out of it —
because the window slid forward, or its prompt no longer resolves — is
deleted, so the directory tracks `--conversations N` rather than growing
without bound; `index.html` and anything not matching the pattern above are
never touched.

## Keeping the receiver current

The receiver owns `dashboard.html` — it rebuilds it about once a minute using
the code it started with. Edit the builder or the template while it is
running and it would otherwise overwrite your rebuild with output from the old
code, which is a baffling way to lose work.

So it fingerprints its own files at startup, and once any of them changes it
**stops writing `dashboard.html`** and logs:

```
ERROR code changed on disk (template.html); no longer rebuilding
dashboard.html - restart this receiver to pick up the new version
```

Ingestion carries on, and a rebuild you run by hand is left alone. Restart the
receiver to resume live rebuilds. `build_dashboard.py` also prints a note when
it sees a receiver listening on 127.0.0.1:4318, so the reminder appears where
you are standing.

**Under a supervisor it restarts itself.** Started with
`--exit-on-code-change` - which `python install.py service install` always
passes - the receiver finishes what it is doing, closes the database and
exits with status 0 as soon as its code changes, and the supervisor starts the
new version: the Task Scheduler task's one-minute heartbeat trigger on
Windows (measured: back 59 seconds after the exit), `Restart=always` under
systemd. Without a supervisor leave the flag off, or nothing will be left
running. That is why it is opt-in: exiting and re-execing on their own were
both tried before - an at-logon task with only "restart on failure" did not
restart on a non-zero exit, and a re-exec left nothing listening at all,
which is worse than a stale page. The heartbeat trigger is what makes exiting
safe.

## Optional: SessionEnd hook (fresh data without a daemon)

A background receiver is the most complete option, but it is a service to
install and keep alive. If you would rather have nothing running, let Claude
Code tell this project when a session finishes: `hooks/session_end_hook.py`
reads the [hook payload](https://code.claude.com/docs/en/hooks) from stdin,
ingests the one transcript it names, and rebuilds `dashboard.html`.

`python install.py hook install` adds it to `~/.claude/settings.json`,
together with three smaller hooks (`--events` picks a subset, `--settings
PATH` another file, `--dry-run` shows the change, `hook uninstall` removes
only what it added). It refuses a settings file that is not a JSON object
rather than overwriting it, backs the file up first
(`settings.json.claude-lens-YYYYMMDD-HHMMSS.bak`, newest five kept), writes
atomically, leaves other tools' hooks in the same events alone, and changes
nothing when run twice.

| Event | What it records |
|---|---|
| SessionEnd | ingests the session's transcript and rebuilds the page (the rebuild is skipped while a receiver is listening) |
| SubagentStop | ingests that subagent's own transcript (`agent_transcript_path`), no rebuild; async |
| StopFailure | a `stop_failure` session event whose detail is the CLI's error kind (`rate_limit`, `billing_error`, `server_error`, ...); async |
| SessionStart (`resume` / `fork` only) | a `resume` session event: the context size and whether the prompt cache had likely expired, with the CLI's own cache-write *estimate* in the detail; async |

By hand, the entry looks like this:

```json
"hooks": {
  "SessionEnd": [
    {
      "hooks": [
        {
          "type": "command",
          "command": "/path/to/python",
          "args": ["/path/to/claude-lens/hooks/session_end_hook.py"],
          "timeout": 60
        }
      ]
    }
  ]
}
```

**Use the `command` + `args` form.** On Windows Claude Code runs a hook's
command string through Git Bash, where `python3` usually does not exist
("python3: command not found") and a path with a space needs quoting. With
`args` there is no shell at all, and `install.py` writes the absolute path of
the Python that ran it. The `hooks\session_end_hook.ps1` and
`hooks/session_end_hook.sh` wrappers still work for an entry written by hand
the old way.

**Set the `timeout`, and do not make SessionEnd `async`.** SessionEnd hooks
share a 1.5-second budget unless a per-hook `timeout` raises it (up to 60
seconds), and a dashboard rebuild does not fit in 1.5 seconds. `async` looks
like the way round that, but Claude Code kills an async SessionEnd hook when
the CLI exits: a 5-second probe never finished (CLI 2.1.336, `claude -p`). If
you would rather keep the hook instant, add `--no-build` and let the next
`generate-dashboard` run render the page; the ingest alone is milliseconds.

What the hook guarantees:

| Guarantee | Why |
|---|---|
| Always exits 0 | A usage dashboard is never worth failing the end of someone's work. Anything that goes wrong is logged and swallowed. |
| Writes nothing to stdout | Claude Code interprets hook stdout, so everything the ingester or builder prints is captured into the log instead. |
| Skips the rebuild when a receiver is listening | The receiver owns `dashboard.html`; two writers would fight. |
| Logs to `hooks/hook.log` | Rotated at 1 MB, one backup kept. One line per session: what was ingested, whether the page was rebuilt, and how long it took. |
| Reads stdin as UTF-8 | Python on Windows would otherwise decode the payload as cp1252 and garble any non-ASCII path or prompt. |

`--db PATH` picks a database, and `--transcript PATH` ingests a named file
instead of the one on stdin (useful when testing the hook by hand).

Why a hook rather than watching the files: Anthropic documents the transcript
JSONL layout as internal and subject to change, and points at hooks as the
supported way to react to a session's lifecycle. Parsing the transcripts is
still this project's own business — but the *timing* no longer depends on
polling something undocumented. `PreCompact` and `Stop` receive the same
`transcript_path` and would work with the identical script if you want the
page refreshed mid-session; `Stop` fires after every assistant turn, so expect
it to be noisy.

## Optional: weekly digest

`python digest.py` writes a self-contained report for the last complete ISO
week, Monday to Monday (UTC), to `reports/digest-<YYYY>-W<week>.html` - run on
any day, it reports the same week its filename names. `--db PATH` reads a database
elsewhere.

Every headline figure carries **the week before it** — cost, prompts, output
tokens and cache hit rate — because a number on its own ("$91") says nothing
a person can act on and the same number with "+38% on last week" says
everything. A week with no predecessor says "new" rather than inventing a
percentage.

The report has: totals with those deltas, per-project, per-product (when more
than one is present), **per-session** (top 10, with each session's cache hit
rate), per-model-family, a **caching** section giving reads, writes, uncached
input and what the week's cache misses cost, the 10 most expensive prompts —
each linked to its conversation page where a build wrote one — and a daily
breakdown. A line under the tiles says whether the costs are list-price
estimates or the CLI's own contracted figures, and counts the week's failed
tool calls, API errors, and responses that hit the output ceiling.

Existing digests are **never overwritten** (same-week re-runs get a `-HHMMSS`
suffix); `reports/index.html` links them all, and the top-level `index.html`
is refreshed too so a new digest appears next to the live dashboard. Schedule
it weekly (Task Scheduler / cron) if wanted.

## Architecture

```
sources.py discovers, jsonl_ingest.py parses:

    ~/.claude/projects/**/*.jsonl        the signed-in user
    other .claude*/ and extra locations  siblings, backups, archives
    Cowork sandboxes                     Claude Desktop
    remote hosts ──ssh──► remote-cache/  other machines
    plan history, session names          Claude Desktop, optional
                     │
                     ▼
Claude Code ──OTLP/HTTP──────────►  receiver.py  ──►  metrics.db
  (protobuf or json)
              (optional, live)          │                │
        reconciles hourly, rebuilds ────┘                ├──► build_dashboard.py ──► dashboard.html
        the dashboard within a minute                    └──► digest.py ──────────► reports/*.html
                                                              both refresh ───────► index.html
```

Both sources write the same SQLite DB; dedupe on Anthropic request ids and
tool-use ids makes their overlap harmless (live OTel rows win, since they
carry the CLI's authoritative `cost_usd`).

Winning a conflict is not the same as filling a hole. A few columns are
recorded only in the transcript — `effort`, `speed`, `thinking_tokens`, the
cache TTL split, `stop_reason`, `service_tier`, `inference_geo` — and an OTel
event that arrives without them leaves them NULL. Because the receiver
usually writes first, the ingest later fills exactly those columns where they
are still empty, leaving every value already present alone. A re-parse
(`jsonl_ingest.py --force`) therefore repairs rows that live mode claimed
before their transcript was read.

| File | Role |
|---|---|
| `generate-dashboard.ps1` / `.sh` | One-shot: ingest + build + open |
| `sources.py` | Finds Claude data: local, sibling, nested, remote, Cowork, plan history |
| `sources.example.json` | Template for `sources.json` (extra dirs, remotes, Cowork) |
| `jsonl_ingest.py` | Transcript ingest/reconcile (`--force` = full re-parse) |
| `build_dashboard.py` | Aggregates metrics.db → dashboard.html |
| `report_index.py` | Writes index.html linking every report |
| `receiver.py` | Optional live OTLP listener + scheduler (`--db`, `--port`, `--exit-on-code-change`) |
| `otlp_proto.py` | Standard-library decoder for OTLP/HTTP protobuf log exports |
| `install.py` | Installs/removes the hooks, the OTel settings block and the receiver service (`--dry-run`, `--settings`) |
| `hooks/session_end_hook.py` | Optional hooks: SessionEnd ingest + rebuild, SubagentStop ingest, StopFailure and resume events (`.sh` / `.ps1` wrappers alongside) |
| `conversations.py` | Per-prompt conversation pages rendered from the transcripts |
| `digest.py` | Weekly digest with collision-proof filenames (`--db`) |
| `template.html` | Dashboard UI (no external deps) |
| `openrouter.py` | OpenRouter price list and per-request charges (`prices`, `charges`) |
| `db.py` / `pricing.py` | Storage / pricing, model-id canonicalisation |
| `pricing.example.json` | Template for `pricing.local.json` rate + alias overrides |
| `check_live.py` | Diagnostic: recent live rows + fill rates for the live-only columns (`--db`) |
| `test_sources.py` | Test suite (discovery, ingest, pricing, payload, template wiring) |
| `test_pricing.py` | Test suite (rates, cache multipliers, fast mode, retirement, overrides) |
| `test_openrouter.py` | Test suite (price history, charge lookup; no network) |
| `test_receiver.py` | Test suite (OTel attribute mapping, dirty fingerprint, SessionEnd hook) |
| `test_build.py` | Test suite (payload contract, cache misses, blocks, conversation pages, digest) |
| `test_ingest.py` | Test suite (transcript parsing, schema migrations, merge rules) |
| `test_install.py` | Test suite (settings merge, backups, hook dispatch, service definitions) |
| `.github/workflows/test.yml` | CI: every test file on Windows and Ubuntu, Python 3.9 and 3.13 |

## Chart metrics

The chart card offers eighteen views (dropdown, persisted): output tokens/day,
tokens & lines per **active minute** (day total ÷ summed wall-clock span of
each prompt; days under a minute of activity are skipped), cost/day, **cost
composition** (stacked $: cache read / cache write / output / uncached input —
cache reads typically dominate despite the 0.1x discount because input volume
dwarfs output), cache hit rate, **context: peak/day** (the largest single
request's measured context per day), **cache misses: cost/day** (what the
day's cold-cache re-writes cost), **tool errors/day**, **5h blocks** (bar per
billing block, the open one outlined), **heatmap** (a daily-cost calendar),
**tool cost (top 12)** (attributed cost per tool name, dearest first),
**skill invocations (top 12)** (how many times each skill ran, most-used
first), cost per 1K lines written (≥50 lines/day), model mix (stacked by
family), subagent share, and — when Claude Desktop is installed — the daily
peak of the account's 5-hour and 7-day **plan limits**. The plan views are
account-wide, so only the date range applies to them; the 5h-blocks, heatmap,
tool-cost and skill views draw their own x axis (a block index, a calendar, a
tool name, a skill name) instead of the shared day-bucket bar chart the others
share, so they own their own scale and legend. Tool cost comes from the same
`tool_attrib` attribution the per-prompt detail panel's Tools table shows,
summed across the filtered rows.

**Stacked charts are coloured by cost, on an ironbow ramp** — darkest is
cheapest, brightest is dearest. Model families run haiku → sonnet → opus →
fable (roughly $5 → $50 per Mtok of output), and cost components run cache
read → uncached input → cache write → output (0.1x → ~5x the input rate).
Stacking follows the same order, so a bar reads bottom-to-top as a cost
gradient. A model whose price is unknown gets a neutral grey rather than a
place on the ramp — unknown is not the same as expensive. The ramp's extreme
ends are trimmed per theme, because near-black vanishes on the dark page and
pale yellow vanishes on the light one; every stop clears 3:1 against its
background, and adjacent stops are at least 37 ΔE apart.

Segments in a stacked bar sit flush against each other. They used to be
separated by a 2px gap, which looked tidy on large segments and erased small
ones outright — a series one pixel tall minus a two-pixel gap is not there at
all. Colour does the separating now, and every segment keeps a 1px floor.

The per-prompt cost donut follows the same three rules: no separating stroke,
slices ordered cheapest to dearest around the ring, and a minimum arc so a
small component is still visible. The floor is paid for proportionally by the
larger slices, so the ring closes exactly; with at most four components the
distortion stays under about a degree per lifted slice, and the tooltip and
the table beside the donut carry the exact figures either way.

Cost components are derived from the pricing table and scaled to sum to the
CLI-reported cost where available; cost views show the "without caching"
counterfactual.

## Other dashboard features

What schema v11's data shows on the page:

- **Claude Code's own session figure.** The sessions view carries a
  "Claude Code $" column beside this page's estimate: the CLI's `cost-state`
  total, shown as "at least $X" because a run that exited without recording
  one is missing from it. Where part of it is the CLI's fallback guess for a
  model it cannot price, it also carries `~` and says so. A session whose
  figure is higher and that used WebSearch says in words that WebSearch's own
  requests never reach the transcript.
- **Rates are checked against it.** For every model, the CLI's per-model
  cost over recent sessions is compared with what this page's tables give for
  the same token counts; a model that disagrees by more than 2% is named in
  the notice bar. That is how a stale rate card shows itself next time.
- **Retention.** The notice bar says how many of this machine's sessions have
  lost their transcript to Claude Code's `cleanupPeriodDays` sweep (30 days
  by default), and how to keep them longer. Their rows stay, but they can no
  longer be re-parsed or repaired.
- **Cost by skill, plugin and MCP server**, as a chart view and in the prompt
  detail, with the share of cost that ran under none of them stated rather
  than hidden. A request counts toward every skill or MCP tool it ran under,
  so to count how often a skill was *invoked* use the tool-call figures.
- **Who and where.** Session titles come from `/rename` first, then a
  Desktop title, then the CLI's generated title. Sessions show their surface
  (CLI, VS Code, Desktop, Agent SDK, remote), their pull requests
  (`example/app#42`), and where they came from (forked, cleared, compacted,
  spawned). With more than one account in the data, an account filter appears
  (a short hash, never an email).
- **Turns nobody typed** - scheduled, `/loop`, teammate, background - carry a
  label, and the prompt detail shows the CLI's turn time, thinking time,
  multi-iteration requests and any model substitution (asked for one model,
  served by another).
- **Cache misses by request shape.** A miss whose request has a different
  shape hash from the previous main-thread request is attributed to "request
  shape changed" - a tool list or system prompt that moved under the cache.
  On real data that explained 21 of the 22 otherwise unexplained misses that
  had a hash, against 0.6% of cache hits.
- **Retired models** are marked wherever models are listed, including ones
  with an announced retirement date.
- **Errors** count stop failures, refusals and exhausted retries alongside
  API errors, and sessions show their stop-hook runs and failures.

- **Compact tiles, with the detail on hover** — the summary tiles are about
  50px tall, half what they were: label and value only, no explanatory line
  under the number. Hovering a tile (or tabbing to it — they are focusable)
  pops up the whole thing: the label, the value, the explanation that used to
  sit under it, and the precise figure behind an abbreviated one ("26,023
  added, 958 removed" under `26.0K`). One popup serves every tile and reads
  its text back out of the tile at hover time, so a tile added later needs
  nothing extra. Escape or a scroll dismisses it.
- **Current 5h window tile** — ccusage-style rate-limit block (starts at the
  floored hour of the first request after the previous block ends): output
  tokens, cost, reset time. Global, not filter-scoped. It is the open block
  itself, so the tile and the block chart always count the same requests,
  and it marks an estimate with `~$` the same way.
- **Errors tile** — tool-call errors and their share of tool calls, for the
  filtered rows; the hint adds the account-wide count of API-level errors
  (OTel `claude_code.api_error`), which has no per-prompt home so it rides
  along rather than pretending to be scoped to the filters.
- **Per-day vs baseline tile** — cost per day the filtered range was actually
  touched (a day with no activity does not count against it), next to
  Anthropic's published "typical" and "p90" per-active-day figures.
- **Fixed overhead tile** — the tool-use system prompt Claude Code re-sends on
  every request, estimated per model and summed to tokens and cost. Global,
  not filter-scoped, and hidden outright when there is nothing to show.
- **Gateway spend tile** — requests served through a gateway, whose cost is
  already inside the Cost tile. Global, not filter-scoped, and hidden when
  there are none. See [Third-party models](#third-party-models).
- **Cost-basis badge** — next to the Cost tile, "list prices" / "contracted
  rates" / "mixed" when the OTel rows say which (see
  [List price or your price](#list-price-or-your-price)).
- **Claude Code's own insights link** — a small link in the header to
  `~/.claude/usage-data/report.html`, the CLI's own account-wide report, when
  it exists on this machine. It answers a different question than this
  dashboard does and is easy to forget exists.
- **Per-prompt detail** (click a row) — cost-composition donut + table,
  per-model breakdown, files changed with lines +/−, a **Tools** table
  (`tool_attrib`: calls, result size, attributed cost, dearest first), a
  **Skills** table naming the skills the turn invoked and how many times,
  **Subagents** by name and model ("Explore on claude-sonnet-5" rather than
  the opaque agent id), an **Effort & signals** line (effort, thinking share
  of output, fast calls, errors, max-token stops, web searches, peak
  context), and an **Open conversation** link to the prompt's page when one
  was written.
- **Configurable columns** — the ⚙ button opens a panel to add, remove, and
  reorder table columns (persisted). Beyond the defaults, opt-in columns
  include per-prompt derived metrics: tokens/min and lines/min (over the
  prompt's own duration), cache hit %, cost per 1K lines, subagent share,
  cost without caching, API calls, cache-read tokens, chars written, effort,
  thinking tokens, fast calls, max-token stops, web searches, peak context,
  cache misses and their cost, and the session id (click it to filter the
  table to that session). Errors is the one opt-in column shown by default;
  a row with any errors gets a red-tinted count. All of these export to CSV;
  a text cell starting with `=`, `+`, `-` or `@` is written with a leading `'`
  so a spreadsheet shows it rather than running it as a formula.
- **Date range** — Today, 7d, **MTD** (calendar month to date), 30d, 90d,
  All. MTD is a calendar period rather than a rolling window, so early in the
  month it covers less than 7d.
- **UTC or local time** — the button beside Theme switches every time on the
  page between UTC (the default) and this computer's own zone, and the choice
  is remembered. It moves the day boundaries too, not only the printed
  times: the daily chart's buckets, the calendar, the plan-limit days and
  where Today, 7d and MTD begin all follow it, so a prompt at 23:30 sits on
  the day its row says. CSV export keeps the raw UTC instants either way, and
  the conversation pages and the weekly digest are UTC.
- **Product selector** — when a database holds more than one Claude product,
  a selector appears between the date range and the project list, offering
  **All products**, **Claude Code** and **Claude Cowork**. It scopes
  everything: tiles, chart, table and CSV. The project list narrows to the
  selection, and the `cowork/` label prefix is dropped from names once it is
  redundant — under *All products* it stays, because there it is what keeps
  two products' projects apart. Claude Code is the default. On a Code-only
  install the selector stays hidden. Rows are tagged by the ingester rather
  than matched on their name, so a local project that happens to be called
  `cowork` is still Claude Code; and the option list is built from the data,
  so a product added later shows up rather than becoming unreachable.
- **Plan-limit gauges** — when Claude Desktop is installed, a tile shows the
  account's current 5-hour and 7-day rate-limit usage, and two chart views
  show the daily peak of each. These come from the desktop app's own
  sampling, are **account-wide**, and are not affected by the project,
  product or model filters — only by the date range. The *Current 5h window*
  tile is likewise account-wide (rate limits apply to the account, so
  scoping it to a project would misrepresent it).
- **Session names** — sessions started from Claude Desktop carry the title
  the app shows. Add the optional **Session** column to see it.
- **Project runs when sorted by project** — sort by the Project column and
  the first row of each project gets a rule above it, in that project's colour,
  and its name un-muted, so a run of one project is separable from the next at a
  glance. Only under that sort: under any other, the rows are not grouped by
  project and such a rule would divide nothing.
- **Group by project** — subtotal header rows, ordered by cost, click to
  collapse; subtotals follow the configured columns (rates aggregate at the
  group level). Each header wears its own colour — a tinted row and a bar down
  its left edge — so where one project's block ends is obvious. The colours are
  eight hues taken in turn and cycled, chosen to stay distinguishable to
  colour-blind readers in both themes; they mark a boundary rather than name a
  project, so with more than eight projects on screen two distant blocks share
  one. Neighbours never do.
- **Export CSV** — the current filtered/sorted view, incl. cost components
  and the `skills` column (names joined with `; `).
- **Notices** — if a build embedded only the newest N prompts, withheld
  prompt text, dropped old sessions from the context series to stay under its
  200,000-point cap, took a prompt's cost from the CLI's own per-session total
  rather than the rate table, or could not write a conversation page because
  the transcript is gone, the page says so rather than quietly showing less.
  Anything else the build itself wants to say about the payload (via
  `DATA.notices`) is appended to the same notice bar.
- **More filters** — a collapsible row under the filter bar with min/max
  ranges for cost, duration, output tokens and tool calls, plus **misses >
  0** / **errors > 0** checkboxes. The toggle button shows how many are
  active (e.g. "More filters (2)"). They narrow the prompts table and chart;
  on the sessions table only cost, calls and misses apply, since duration,
  output tokens and errors have no per-session field to filter on. Persisted
  like every other filter.
- **Remove all filters** — next to *More filters*: one click back to the
  default view — 30 days, all products/projects/models, no search text, no
  range filters, no session filter. Sort order, chart choice and column
  layout are not filters and are left alone, and neither is the
  Prompts/Sessions view: only the session *filter* is cleared, so reading
  sessions does not throw you back to prompts. The button is disabled (not
  hidden, which would shift everything beside it) whenever nothing is
  filtered.
- **Auto-refresh** — the page reloads every 5 minutes, waiting until you have
  left it alone for a minute so it never lands mid-scroll or mid-search (a
  background tab reloads on time). Every filter (date
  range, product, project, model, search text, the range filters above),
  both tables' sort column and direction, the Prompts/Sessions view, column
  layout, chart choice, grouping and the session filter all persist
  (localStorage) and are restored before the first render, so the reload is
  invisible. Scroll position, the prompt and session rows you have opened,
  collapsed project groups and the More filters panel survive it too
  (sessionStorage, saved every few seconds and on unload). A session filter
  is validated against the freshly loaded session table on restore, so a
  session that no longer exists is dropped instead of hiding every row with
  no explanation. Light/dark theme with toggle.
- **Keyboard access** — every clickable row (prompt, session, group header,
  day bar) and every chart mark with its own tooltip (block bars, heatmap
  days, context events and misses) is a focusable, tabbable element that
  answers Enter and Space the way a click does; a prompt or session row's
  `aria-expanded` and a group header's follow the open/collapsed state. Both
  tables' column headers are keyboard-sortable and carry `aria-sort`
  (ascending/descending/none), updated on every sort. Focus is shown with a
  visible outline (`:focus-visible`, so it does not appear on a mouse click)
  using the same colour token as everywhere else on the page.
- **Large tables** — both tables use a fixed column layout (a `<colgroup>`
  gives every column but the prompt text / session name a set width, which
  is what makes a stable layout possible without measuring content) and
  `content-visibility` on data rows, which skips layout and paint for rows
  the viewport has not reached — the same table with 8,000 rows costs far
  less to render than it looks. The prompts table shows up to 5,000 rows
  ungrouped or 1,000 per group; the sessions table up to 2,000. Past that, a
  one-line notice under the table says how many are hidden rather than
  truncating silently — narrow the filters or use Export CSV to get
  everything.

## File-change tracking

Files / Lines ± / chars per prompt come from the `structuredPatch` diffs that
Edit/Write tool results leave in transcripts. Changes made via Bash (git
operations, scripts, generators) leave no diff in transcripts and aren't
counted. These columns update on ingest/reconcile, not via OTel (its tool
events carry no diffs).

**Subagent edits and the undo history.** A subagent's transcript records its
Edit and Write *calls* but not their results — there is no `toolUseResult` on
those turns, so there is no `structuredPatch` to measure. What Claude Code
does keep is its own undo history:

```
~/.claude/file-history/<session-id>/<hash>@v<N>
```

a complete copy of a file at each checkpoint, where `<hash>` is the first 16
hex digits of the SHA-256 of the file's absolute path. Where two consecutive
versions of a file survive, Claude Lens diffs them and records the change with
`edits.source = 'file-history'`. It only does so for sessions that actually
have unmeasured subagent edits, and only for files that session has no `edits`
row for at all, so nothing is counted twice.

Which backup belongs to which file is read from the transcript's own
`backupFileName` wherever it gives one, rather than re-derived by hashing:
that is the name on disk, and it needs nothing guessed about the exact string
the CLI hashed. The hash is the fallback for older transcripts that record no
name. The tracked paths in a snapshot are relative to the session's `cwd` and
keep their subdirectories, and they are stored in whichever path flavour the
recording machine used, so they are joined without going through the local
`os.path` — splicing a Windows separator into a POSIX path changes the string,
and the hash is over the string.

Recovery is best-effort by nature: only the newest version or two of a file is
kept, so the earliest change to a file usually has no earlier version to diff
against, and a run of edits between two checkpoints is recovered as one net
change attributed to the prompt open at the later checkpoint. See ROADMAP.md.

## How big a tool call was

`tool_calls.input_bytes` is the length of the call's input serialised as
compact JSON; `result_bytes` is the length of what came back — the characters
in the `tool_result` block, or `toolUseResult.stdout` + `stderr` where that is
larger, since a Bash result's visible block is only a summary of its output.
Both are **exact, decoded sizes**, not the size of the line in the transcript:
a transcript line carries the result twice over for Bash calls and inflates
everything else with JSON escaping, so line length runs a median of 2.7x and a
mean of 9.3x the real figure. Measuring the result properly costs about 0.4s
on a 450 MB tree, which is the price of the column being usable.

`is_error` is set from the `tool_result` block's own flag or from an `error` /
`isError` on `toolUseResult`. OTel fills `duration_ms` and `error_type` for
the same call; neither source overwrites the other, each only fills what is
still NULL.

## Which skills ran

A skill invocation reaches the CLI as a call to the built-in `Skill` tool, so
it lands in `tool_calls` like any other, with the skill's own name in
`detail`. The dashboard names those skills in four places:

- a **Skills** column in the prompt table, carrying the names as pills rather
  than a count, and `–` for a prompt that ran none;
- a **Skills** table in the per-prompt detail panel, above Tools;
- a **Skill invocations (top 12)** chart view, most-used first;
- the `skills` column of the CSV export, names joined with `; `.

The column shows names because the question is usually the negative one. A
count tells you something ran; only a name lets you check a prompt against the
skill it was supposed to use, and a workflow that quietly stopped triggering a
skill is visible as a column of dashes next to the prompts that should have
invoked it. Sorting on the column groups prompts by skill and collects the
ones that ran none into a single block. Grouping the table by project gives
each group row a count of the distinct skills that project used, with the
names on hover — the whole list runs past the column's width, and a group row
is a row of subtotals.

A skill also stays in the Tools table as `Skill:<name>`, which is where its
share of the turn's input-side cost is reported; the Skills table answers
*which ran*, the Tools table answers *what it cost*.

**An unnamed invocation is shown, not hidden.** An OTel `tool_result` knows
the tool was `Skill` but not which skill; the transcript carries the name and
fills it on the next ingest. In the gap the prompt shows a `?` pill reading
"name not recorded yet". A skill ran and we cannot yet say which is a
different statement from no skill having run, and a blank cell would tell the
second story. The chart leaves `?` out rather than ranking an ingest lag
alongside real skills.

## Database versioning

The schema version lives in SQLite's `PRAGMA user_version`. Databases created
before version tracking (user_version 0) are treated as **v1**. Every entry
point opens the DB through `db.connect()`, which runs any pending migrations
automatically — updating an older instance "just works" on the next run; a
database *newer* than the code refuses to open with a clear error.

**Contributors:** any schema change must ship as a `_migrate_to_N()` function
registered in `MIGRATIONS` in `db.py`, bump `SCHEMA_VERSION`, update the
`CREATE TABLE` statements to match (fresh databases are created current), and
add a changelog line in `db.py` and below.

| Version | Change |
|---|---|
| 1 | Initial schema |
| 2 | `tool_calls.detail` (skill names); transcript-derived tool names upgrade generic live-telemetry rows (`mcp_tool` → `mcp__server__tool`); one-time transcript re-parse to backfill |
| 3 | `sessions.source_label` (which Claude directory or remote machine a session came from) and `remote_state` (last successful SSH fetch per host, keeping transfers incremental). Existing rows keep an empty label, which is exactly what they were: the primary `~/.claude` |
| 4 | `remote_state.fail_count` / `next_attempt`: an unreachable or unauthenticated host is backed off instead of retried every pass, so a misconfigured remote costs the background receiver nothing |
| 5 | No column change — clears `ingest_state` to force one re-parse of every transcript, backfilling usage that older formats had dropped (see [Older transcript formats](#older-transcript-formats)) |
| 6 | `sessions.title` (the name Claude Desktop gives a session), `run_cost` (a CLI-reported cost per session, spent only where it provably covers every run), and an index on `api_requests.session_id` |
| 7 | `api_requests.provider` and `.model_raw` — model ids are stored canonically with the original kept alongside, so Bedrock and Vertex ids resolve against the pricing table. Existing rows are normalised in place |
| 8 | Per-request detail: `api_requests` gains `effort`, `speed`, `thinking_tokens`, `stop_reason`, `server_tool_requests`, `service_tier`, `inference_geo`, `context_tokens`, `cost_basis` and `error`; `tool_calls` gains `input_bytes`, `result_bytes`, `is_error`, `duration_ms` and `error_type`; `sessions` gains `git_branch`, `cli_version`, `entrypoint`, `permission_mode`, `transcript_path`, `first_ts` and `last_ts`; `prompts` gains `kind`. New tables `agents` (one row per subagent launch, with the requested and resolved model) and `session_events` (context readings, compactions, model/effort/speed switches). Transcript rows stop being insert-or-ignore: a re-parse may raise an existing transcript row but never lower it, and never touches an OTel row. Clears `ingest_state` to force that re-parse, and strips the `agent-` filename prefix from `agent_name` so subagent rows join `agents` |
| 9 | Repairs two columns live telemetry had been overwriting, and indexes two hot lookups. OTel wrote the subagent *type* into `agent_name`, where a transcript writes the CLI's agentId — the only value that joins the `agents` table — so a live machine lost every subagent span, resolved model and description. `agent_name` now fills rather than replaces, the receiver stops sending the type (`query_source` already carries it as `agent:builtin:<type>`), and OTel rows holding a type are cleared so a re-parse restores the id. OTel rows written before the cache-TTL fix stored `0`/`0` for the 5m/1h split; zero is a value `COALESCE` keeps, so no re-parse could correct them and the writes were billed at the unsplit 1h multiplier — those are reset to NULL and refilled. Adds `idx_tool_session` and `idx_prompts_session`. Clears `ingest_state` |
| 10 | No column change. Usage in sessions started by another agent ("peer" turns, no human prompt) is attributed to the latest prompt instead of dropped - 1,031 requests on one real machine, with every human-started session unchanged; tool calls fill `prompt_id`/`session_id`/`ts`/`agent_name` on conflict, so a live subagent call gets the transcript's agent id (and file-history recovery can run for live sessions); OTel's `<REDACTED>` prompt text is replaced by the transcript's; prompts adopt their session's project, so one session reached through two spellings of its cwd is no longer split; migrations run one locked transaction per step. Clears `ingest_state` to backfill |
| 11 | What CLIs up to 2.1.334 record. `api_requests` gains `web_search_requests`, `requested_model`, `advisor_model`, `thinking_ms`, `iterations`, `shape_hash`, `parent_agent_id`, `skill`, `plugin`, `mcp_server` and `mcp_tool` (all fill-only against an OTel row); `sessions` gains `custom_title`, `ai_title`, `account_uuid`, `org_uuid`, `parent_session_id`, `derived_via`, `session_kind` and `ccr_session_id`; `agents` gains `duration_ms`, `tool_uses` and `total_tokens`; `tool_calls` gains `request_id`. New tables `cli_cost` (the transcript's `cost-state`: Claude Code's own session total) and `pr_links`. Worktree sessions are folded into their repository's project in place. Clears `ingest_state` to backfill |
| 12 | Third-party models behind a gateway. `api_requests` gains `upstream` (the host that served the request, transcript only), and `provider` is corrected in place to `openrouter` or `gateway`. New table `request_charges` (what OpenRouter charged per request). `cost_usd` is untouched. Clears `ingest_state` to backfill |

## Known limitations

- Headless `claude -p` prompts that predate OTel enablement show
  "(prompt text unavailable)"; live sessions carry text via OTel.
- Format handling is derived from transcripts written by CLI 2.1.168 through
  2.1.334. Much older layouts may still parse — nothing assumes a version — but
  they have not been tested against real data. Anthropic documents the
  transcript format as internal and liable to change in any release, so a CLI
  update can still move a field; the fill rates `check_live.py` reports are
  the first place that shows.
- A brand-new session may show project `?` until the next ingest maps its
  session to a working directory.
- Claude Code on the web, cloud scheduled tasks and Claude in Slack run on
  Anthropic's machines and leave no local transcript. They appear here only if
  that environment's own OTel settings point at a receiver you run. The Claude
  Code Analytics API reports API-key (Console) usage, not claude.ai
  subscriptions, so it cannot fill the gap either.
- Claude Code's built-in `/usage` (and `/insights`) read the same local
  history this does, for one machine; what this adds is history past
  `/clear`, other machines and directories, per-prompt cost, and the
  breakdowns above. Neither sees the other machine's sessions.
- Claude Chat conversations are not collectable: they live server-side, and
  the desktop app keeps no local per-conversation or token record. Its
  `plan-usage-history.json` *is* read, but only as an account-wide rate-limit
  gauge — it carries no per-product or per-conversation breakdown, so it can
  never say what Chat itself cost.
- Remote collection needs a POSIX remote reachable with key-based SSH;
  Windows remotes have to go through a shared folder and `--extra-dir`.
- Remote rows are only as fresh as the last fetch — the live OTel receiver
  covers this machine, not the others.
- A remote parked by backoff stays stale until its retry window opens; run
  `--remote HOST` explicitly (or check `--remote-status`) if that is a
  surprise.
- Estimates for third-party models use one list price per model, while
  OpenRouter bills whichever host served the request. They also miss
  web-search fees on requests only telemetry saw. `openrouter.py charges`
  has neither problem.
- Costs for backfilled rows are estimates (`~` prefix); live rows use the
  CLI's own figure, except for third-party models. Keep `pricing.py` current as models change, and put local
  corrections — a region's Bedrock rate card, a deployment-ARN mapping — in
  `pricing.local.json` rather than editing the table. Any model with no rate
  is named on the page and counted as $0.00 rather than guessed at.
- Bedrock rates here default to Anthropic list prices and are unverified
  against a live account; Provisioned Throughput and batch billing cannot be
  estimated per token at all. Claude Sonnet 5 is the one entry where the
  partner card is stated separately (`pricing.PARTNER_PRICES`), because its
  $2/$10 is a first-party rate.
- The data-residency premium is a single 1.1x, applied to input and output
  alike, for every model that supports pinning. No per-model figure is
  published; the number is stated in `pricing.py` rather than buried in a
  formula so it is one line to correct.
