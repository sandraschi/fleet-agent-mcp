---
title: Tool ceilings, movement ledger and Discord approvals for Fritz
status: draft (awaiting Sandra's approval)
created: 2026-12-21
author: Claude (Opus 5.5) with Sandra
inspiration: Octopus OS (MIT), https://github.com/miuuyy/Octopus-SI-OS - policy ceilings, is_world_effect, ledger/movements.jsonl
---

# Tool ceilings, movement ledger and Discord approvals for Fritz

## 1. Intent and why

Fritz runs flows unattended (pulses, coworker flows, scripts, the LLM task router).
Every fleet tool call goes through one function, `fleet_call_tool`
(`src/fleet_agent/mcp/tools/fleet_bridge.py`), which today resolves the server and
calls the tool with no allowlist, no approval and no record. The task router
(`engine/agentic_loop.py`, `_execute_nonrecurring_task`) lets a local LLM pick any
server and tool, including `email-mcp send_email`. A badly worded or injected task
can therefore make Fritz act on the outside world with nobody asked.

Octopus OS solves the same problem with three ideas we port (design only, no code
vendored; Octopus is Rust, Fritz is Python):

1. **Ceiling**: each worker declares which tools it may use; tools that change the
   outside world are marked and need explicit permission.
2. **Ledger**: an append-only record of every movement, including refusals.
3. **Fail closed**: when in doubt, do not act.

Sandra's decision (2026-12-21): when an unattended call exceeds its ceiling, Fritz
**asks Sandra on Discord and waits**; she answers with a **text reply** in a
dedicated channel.

## 2. Goals, non-goals, anti-goals

Goals
- Every call through `fleet_call_tool` is checked against the caller's ceiling.
- A call outside the ceiling from an unattended caller becomes an approval request
  in Discord; the task waits without blocking other tasks.
- Sandra approves or denies by replying `approve A17` / `deny A17`.
- An approval covers exactly one call (same server, tool and argument hash), once,
  until it expires (default 12 h). Expiry means refused.
- Every check, request, decision, expiry and result is a line in the ledger.

Non-goals (v1)
- Direct HTTP calls that bypass `fleet_call_tool` (see section 7, known gaps).
- Reactions or Discord buttons (approach 2/3, rejected for now).
- OS-level sandboxing of processes (Fritz calls HTTP tools, not local processes).
- A UI for editing ceilings (YAML in the repo is enough).

Anti-goals (failure even if it "works")
- An approval that can be reused for a different call, or by anyone but Sandra.
- Re-asking the LLM router after approval and executing whatever it says then.
  The stored call is executed, nothing else.
- A pending approval stalling the whole task queue.
- Secrets or full arguments posted to Discord or written to the ledger.
- Silent fail-open: if the ceiling file is missing or invalid, unattended calls
  are refused, not allowed.

## 3. Constraints

- Python, FastMCP 3.2, existing SQLite store (`engine/sqlite_store.py`), settings
  via `FLEET_AGENT_*` env (`config.py`).
- Discord goes through discord-mcp REST (`settings.discord_mcp_url`), as
  `coworker/crosspost.py` already does. Reading uses discord-mcp's
  `GET /api/v1/channels/{channel_id}/messages`.
- Fleet servers listen on localhost only; no inbound internet endpoint.
- ASCII-only generated text, LF line endings, max 10 files per commit.

## 4. Approaches considered

| # | Approach | Trade-off | Verdict |
|---|----------|-----------|---------|
| 1 | Text reply in `#sfb-approvals`, polled via discord-mcp `get_messages` | Uses only existing, reliable capabilities; trivially testable with fake messages; Sandra types a few characters | **Chosen by Sandra** |
| 2 | Reactions on the request message | Nicer on phone; needs "who reacted" lookup or a gateway listener pushed into Fritz; spans two repos | Later, swap only the reader |
| 3 | Discord buttons | Best UX; needs an internet-reachable interactions endpoint | Rejected: localhost-only fleet |

Separately considered and rejected: an Octopus interface pack (Octopus reaching the
fleet). Sandra preferred bringing Octopus ideas into Fritz.

## 5. Design

### 5.1 Caller context

A `contextvars.ContextVar` named `call_actor` carries who is calling:

| Actor | Set by | Mode |
|-------|--------|------|
| `flow:<coworker_type>` | coworker runner (`coworker/common.py` call path, `coworker/tasks.py`) | unattended |
| `router` | `agentic_loop._execute_nonrecurring_task` LLM branch | unattended |
| `script:<script_id>` | `mcp/tools/scripts.py` | unattended |
| `workflow:<name>` | FlowForge ticks | unattended |
| `voice` | `voice_router.py` | interactive |
| `webapp` | REST handlers in `server.py` (e.g. `api_scripts_run`), overriding `script:<id>` | interactive |
| `mcp-client:<name>` | `fleet_call_tool` invoked as an MCP tool by an external client (`clientInfo.name`) | unattended (see section 8, Q2) |

Default when unset: `unknown`, treated as unattended with an empty ceiling
(fail closed).

Interactive actors are **ledgered but not gated** in v1: a human is already in the
loop. Who counts as interactive is open (section 8, question Q2).

**Loopback calls (builder call, closes a hole found in review).** The actor
ContextVar does not survive an HTTP hop. Today `coworker/tasks.py` `_call()` posts
JSON-RPC `tools/call fleet_call_tool` to Fritz's own endpoint, and `fleet_call_tool`
reaches the `fleet-agent` alias over HTTP. Such inner calls would arrive as
`mcp-client` and escape the ceiling. Therefore:
- Calls whose target is Fritz itself (alias `fleet-agent` or Fritz's own URL) run
  in-process, so the actor carries over. `tasks.py _call()` is rewritten to call
  `fleet_call_tool` directly. Both are in scope for v1.
- Fritz's dispatching tools (`script_run`, `coworker_execute`, `workflow_start`,
  `fleet_call_tool` itself) are always world-effect for unattended actors, so
  allowing them is an explicit decision in the YAML.

A second ContextVar `call_task_id` carries the task id into `fleet_call_tool`.

### 5.2 World-effect classification

A tool is **world-effect** unless proven read-only. Order of evaluation:

1. `config/ceilings.yaml` `overrides.readonly` / `overrides.world_effect` lists
   (`server.tool` patterns, fnmatch).
2. The tool's MCP annotations from `list_tools` (`readOnlyHint: true` or the
   fleet's non-standard `readOnly: true` means read-only; cached per server,
   refreshed with `fleet_refresh_from_hub`). Annotations never mark a portmanteau
   tool read-only, because one tool mixes reads and writes; portmanteau reads need
   an operation-level override (5.3).
3. Otherwise world-effect.

### 5.3 Ceilings file

`config/ceilings.yaml`, versioned in the repo:

```yaml
version: 1
defaults:
  approval_ttl_hours: 12
actors:
  flow:morning_brief:
    allow: ["memops.*", "arxiv.*", "email-mcp.list_emails"]
    allow_world_effect: []
  router:
    allow: ["arxiv.*", "fleet-agent.memory_note"]
    allow_world_effect: []
  "flow:*":            # fallback for flows without their own entry
    allow: []
    allow_world_effect: []
overrides:
  readonly: ["arxiv.search_papers", "discord.discord_tool[operation=list_*]"]
  world_effect: ["email.send_email"]
```

Pattern rules (builder calls):
- `server` is the **canonical alias** after `_resolve_alias` (e.g. `email`, not
  `email-mcp`). A raw URL as `server` is refused for unattended actors.
- `server.tool` matches with fnmatch. An optional `[operation=<glob>]` suffix
  matches the `operation` argument of portmanteau tools; without it the pattern
  covers every operation.

Check for an unattended actor, given `server.tool`:
- Unknown server: **refuse** (no approval; nothing to approve).
- Tool not matched by `allow`: **ask**.
- Tool matched, world-effect, not matched by `allow_world_effect`: **ask**.
- Otherwise: **admit**.

Missing or invalid file: log an error, ledger it, and treat every unattended
call as **ask**. The server still starts.

### 5.4 Movement ledger

`~/.fleet-agent/ledger/movements.jsonl` (under `settings.data_dir`), append-only,
one JSON object per line, written under a process lock with `fsync` per line:

| Field | Meaning |
|-------|---------|
| `seq` | monotonically increasing integer (recovered from last line at start) |
| `recorded_at` | UTC ISO-8601 |
| `kind` | `call_admitted`, `call_result`, `call_refused`, `approval_requested`, `approval_granted`, `approval_denied`, `approval_expired`, `ceiling_extended`, `ceiling_error`, `would_ask`, `would_refuse` |
| `actor` | from 5.1 |
| `task_id` | when known |
| `server`, `tool` | target |
| `args_sha256` | SHA-256 of canonical JSON (sorted keys) of the arguments |
| `approval_id` | `A<n>` when relevant |
| `reason` | `not_in_allow`, `world_effect`, `unknown_server`, `ceiling_invalid`, `expired`, `denied` ... |
| `ok` | for `call_result`: tool success flag |

Arguments themselves are never written to the ledger. Rotation is out of scope for
v1 (size is small); a later Intel Hub view reads the file.

### 5.5 Approvals

New table in the existing SQLite DB:

```sql
CREATE TABLE IF NOT EXISTS pending_approvals (
  id TEXT PRIMARY KEY,            -- 'A17'
  actor TEXT NOT NULL,
  task_id TEXT,
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  args_json TEXT NOT NULL,        -- stored locally only, executed verbatim on approval
  args_sha256 TEXT NOT NULL,
  reason TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  status TEXT NOT NULL,           -- pending | approved | denied | expired | executed
  discord_message_id TEXT,
  decided_at TEXT,
  decided_by TEXT                 -- Discord user id
);
```

Flow:
1. `fleet_call_tool` returns `{"success": false, "status": "awaiting_approval",
   "approval_id": "A17"}` for an **ask** verdict after inserting the row and posting
   the request.
2. A one-off task (router, script) is moved to a new status `awaiting_approval`
   carrying `approval_id`; the agentic loop skips it and does not count it as a
   failed attempt. A recurring flow run is recorded as `held` on a per-run record
   and its `todo_items` row stays `pending` (section 8, Q3).
3. The Discord request goes to `settings.sfb_channels["approvals"]` and reads, in
   ASCII:
   `[Fritz] Approval A17: flow morning_brief wants email-mcp.send_email (world effect, not in ceiling). Args: to=bob@..., subject="Weekly ..." (summary). Reply "approve A17" or "deny A17" within 12h.`
   The argument summary is built by the crosspost sanitizer (secrets stripped,
   values truncated to 60 chars).
4. A timer of its own (every 60 s) polls the approvals channel for messages after the last
   seen message id (persisted). A message counts only if:
   - its author id equals `settings.discord_operator_user_id`, and
   - its content matches `^\s*(approve|allow|deny)\s+(A\d+)\s*$` (case-insensitive), and
   - the approval is `pending` and not expired.
   Anything else is ignored (not ledgered, to avoid log spam from chat).
5. On approve: status `approved`, ledger `approval_granted`, the stored
   `(server, tool, args_json)` is executed through the normal path with a one-shot
   token that admits exactly that `args_sha256`; result ledgered; status
   `executed`; a one-off task is marked done/failed from the result; a held flow
   run is closed with that result. `allow` additionally extends the ceiling
   (section 8, Q3).
   On deny: ledger `approval_denied`, task failed with reason `denied`.
6. Expiry check on the same tick: past `expires_at` means `expired`, ledgered,
   task failed with reason `expired`, one short Discord note.
7. Fritz replies in the channel to confirm each decision
   (`A17 approved - sent.` / `A17 denied.` / `A17 expired.`).

Approval request posts get their own budget bucket (`approvals`, <= 20 per hour);
beyond the budget, calls are refused and ledgered with reason `approval_budget`.

### 5.6 Settings added

- `discord_operator_user_id: str = ""` (empty means approvals cannot be granted;
  every ask is effectively refused after expiry - fail closed).
- `sfb_channels["approvals"]`: new channel id (Sandra creates `#sfb-approvals`).
- `approval_poll_enabled: bool = True`.

### 5.7 Read endpoints for devcraft (Sandra, 2026-12-21)

devcraft gets a Fritz page later (separate work in the devcraft repo). Fritz
exposes what it needs, read-only, on its existing REST server (`server.py`):

- `GET /api/approvals?status=pending|all&limit=N` - rows of `pending_approvals`
  without `args_json` (the argument summary only), newest first.
- `GET /api/ledger?since_seq=N&limit=N` - ledger lines after `since_seq`
  (default: last 200), plus `last_seq` for polling.

Approving from devcraft is out of scope for v1; Discord stays the only channel.

### 5.8 Repo claims through the stigmergy board (Sandra, 2026-12-21)

Fritz's contribute pipeline (`mcp/tools/contribute.py` `fritz_contribute`,
`gogetajob_start` / `gogetajob_submit`) pushes to Sandra's own repos without
looking at the board other agents use. From v1:

- Before the clone step, if the target repo has a local checkout under
  `D:\Dev\repos\<name>`, Fritz runs the canonical
  `mcp-central-docs/scripts/stig.ps1 sense -Scope <checkout>`. A live claim by
  another agent means skip the repo (ledger `call_refused`, reason
  `repo_claimed`); the job finder moves on.
- Otherwise Fritz claims the repo with `stig.ps1 claim` as agent `fritz` with a
  short TTL (2 h) and releases it when the run ends, success or failure.
- Repos without a local checkout (third-party contributions) need no claim.
- Fritz shells out to `stig.ps1` rather than reimplementing the board format,
  so devcraft (which reads the same board, `devcraft-core/src/stig.rs`) shows
  Fritz's claims with no devcraft change.

## 6. Testing

- Unit: ceiling evaluation matrix (unknown server, not allowed, world-effect,
  readonly override, invalid YAML, fallback `flow:*`).
- Unit: reply parser (right author, wrong author, wrong id, typo, expired,
  double decision, mixed case).
- Unit: approval token admits only the matching `args_sha256`, only once.
- Integration with a fake discord-mcp (httpx mock): request posted, reply
  polled, stored call executed verbatim, task resumes; expiry path.
- Ledger: every path writes the expected kinds; arguments never appear in it.
- Regression: interactive actors (`voice`, `mcp-client`) unchanged in behavior.

## 7. Known gaps (v1)

Several modules call other servers with raw `httpx` instead of `fleet_call_tool`
and therefore bypass the ceiling: `coworker/crosspost.py` (Discord, Bluesky),
`mcp/tools/contribute.py` (GitHub pushes and PRs), `coworker/devices_watch.py`,
`mcp/tools/board.py`, `mcp/tools/voice.py` and others. Contribute in particular
is a world effect. v1 ledgers nothing for them; a follow-up routes them through a
shared `guarded_call` or adds ceiling checks at those call sites.

## 8. Left to the builder / open for Sandra

Builder calls (marked as such, Sandra may override):
- Interactive actors ledgered but not gated in v1.
- Default TTL 12 h; approvals budget 20/h.
- Ledger as JSONL file rather than a SQLite table (mirrors Octopus, easy to tail).
- Poll on a separate 60 s timer. (Changed 2026-12-22: the maintenance tick runs every 20 loop
  ticks, which is 200 minutes at the configured 600 s interval.)

- Rollout: `settings.ceiling_mode = observe|enforce`, shipping in `observe`
  (ledger records `would_ask` / `would_refuse`, nothing blocks, nothing is posted
  to Discord). The Discord path is proven by one synthetic test flow before
  Sandra switches to `enforce`. Initial ceilings per flow are drafted from what
  each flow calls today and reviewed by Sandra before `enforce`.
- The task tick does not count `awaiting_approval` as a failed attempt and does
  not retry or re-route it.

Asked 2026-12-21, not answered; built on these picks unless Sandra overrides:
- **Q3 Multi-step flows (pick: "a+").** A flow stops at the held call; the run is
  recorded as `held` on a per-run record, and the recurring `todo_items` row stays
  `pending`, so the next scheduled run happens normally. `approve A17` runs that
  one stored call only (later steps of that run do not run). `allow A17` does the
  same and also appends the tool pattern to that actor's `allow` or
  `allow_world_effect` list in `config/ceilings.yaml` (written by Fritz, ledgered
  as `ceiling_extended`), so later runs do not ask again. Rejected: re-running the
  flow after approval (argument hashes rarely match, so it would ask forever) and
  pause/resume of flows (large refactor).
- **Q2 Who is interactive (pick).** `voice` and a new `webapp` actor (REST calls
  from Fritz's own UI, e.g. `api_scripts_run`) are interactive. Every external MCP
  client is gated like an unattended actor (`mcp-client:<clientInfo.name>`,
  falling back to `mcp-client:unknown`), because those include autonomous agents
  (opencode, Cline, agy, cline-mcp sessions Fritz starts). Sandra's own
  interactive clients can be given their own ceiling entry.
