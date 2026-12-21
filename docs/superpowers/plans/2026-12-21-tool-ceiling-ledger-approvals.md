# Tool Ceilings, Movement Ledger and Discord Approvals Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every call through `fleet_call_tool` is checked against the caller's ceiling, recorded in an append-only ledger, and (in `enforce` mode) turned into a Discord approval request when an unattended caller exceeds its ceiling.

**Architecture:** A new package `src/fleet_agent/ceiling/` holds caller context (ContextVars), the JSONL ledger, the YAML policy, world-effect classification, the approval store and Discord loop, and one `check_call` guard. `fleet_call_tool` calls the guard before dispatching and ledgers the result. Callers (flows, task tick, scripts, voice, webapp, MCP clients via middleware) set the actor. Approvals are polled on the existing maintenance tick. Ships in `observe` mode.

**Tech Stack:** Python 3.12, FastMCP 3.4.4 (middleware), Starlette, SQLite (stdlib), PyYAML, httpx, pytest + pytest-asyncio (`asyncio_mode = "auto"`).

**Spec:** `docs/superpowers/specs/2026-12-21-tool-ceiling-ledger-approvals-design.md` (approved by Sandra 2026-12-21). Executors read both.

## Global Constraints

- `ceiling_mode` default `"observe"`; values `observe|enforce`. In observe nothing blocks and nothing is posted to Discord.
- Default approval TTL 12 h (`defaults.approval_ttl_hours: 12`); approvals post budget <= 20 per hour (bucket `approvals`).
- Reply regex, exact: `^\s*(approve|allow|deny)\s+(A\d+)\s*$`, case-insensitive. Only messages whose `author_id` equals `settings.discord_operator_user_id` count; empty operator id means nothing counts.
- Arguments are never written to the ledger or posted whole to Discord. Discord gets the sanitized summary (values truncated to 60 chars).
- Ledger path `settings.data_dir / "ledger" / "movements.jsonl"`, one JSON object per line, `fsync` per line, `seq` recovered at start.
- Ledger kinds (exact set): `call_admitted`, `call_result`, `call_refused`, `approval_requested`, `approval_granted`, `approval_denied`, `approval_expired`, `ceiling_extended`, `ceiling_error`, `would_ask`, `would_refuse`.
- Interactive actors (ledgered, never gated): `voice`, `webapp`. Everything else, including `mcp-client:<name>` and `unknown`, is unattended.
- Dispatch tools always world-effect: `fleet-agent.{script_run, coworker_execute, workflow_start, fleet_call_tool}`.
- Missing or invalid `config/ceilings.yaml`: server still starts, every unattended call is `ask` (reason `ceiling_invalid`).
- Fleet rules: ASCII-only generated text, LF line endings, max 10 files per commit, `.bak` copy before any single operation that edits 3+ files, no hardcoded new ports, Python via `uv run`, no inline-Python or heredoc file patching (use Edit/Write), commit before stopping.

## Review Focus

1. **Sandra replies before expiry but Fritz polls after it** (Fritz was down, or the 10-minute maintenance tick). Expect the reply to count: decisions use the message `timestamp` against `expires_at`, and replies are processed before the expiry sweep. Test in Task 8.
2. **Ledger file ends in a half-written line** (crash or power loss mid-append). Expect startup to skip the bad line, recover `seq` from the last good line, and keep appending. Test in Task 2.
3. **A recurring flow hits the same held call again before Sandra answers** (hourly flow, 12 h TTL). Expect no second Discord post: an identical pending request (same actor, server, tool, `args_sha256`) is reused. Test in Task 5.
4. **`config/ceilings.yaml` is edited into invalid YAML while Fritz runs.** Expect the reload to fail closed (all unattended calls `ask`), one `ceiling_error` per file change (not per call), and no crash. Test in Task 3.
5. **stig.ps1 missing or failing** (other machine, pwsh not found). Expect Fritz to skip the own-repo contribution with reason `claim_error` rather than push unclaimed. Test in Task 10.

---

### Task 0: Pre-flight (no code)

- [ ] **Step 1:** Read `mcp-central-docs/standards/AGENT_READING_ORDER.md` and the 13-file Primary Read List it names (CLAUDE.md hard rule). Note anything that contradicts this plan and stop to ask if so.
- [ ] **Step 2:** `$env:STIG_AGENT = "claude"`; run `& "D:\Dev\repos\mcp-central-docs\scripts\stig.ps1" sense -Repo D:\Dev\repos\fleet-agent-mcp` and then `claim -Repo D:\Dev\repos\fleet-agent-mcp -Scope src/fleet_agent -Summary "tool ceilings + ledger + approvals"`. Exit 2 means another agent holds it: stop.
- [ ] **Step 3:** Confirm branch `feat/tool-ceiling-approvals` is checked out and clean; baseline `uv run pytest -q` and `uv run ruff check src tests` and record the counts. Fix pre-existing gate failures first (CLAUDE.md rule 5).

### Task 1: discord-mcp exposes the author id (other repo)

**Files:**
- Modify: `D:\Dev\repos\discord-mcp\src\discord_mcp\portmanteau.py` (`_serialize_message`, line ~815)
- Modify: `D:\Dev\repos\discord-mcp\mcpb\src\discord_mcp\portmanteau.py` only if it has the same serializer (keep them in sync)
- Test: `D:\Dev\repos\discord-mcp\tests\test_serialize_message.py`

**Interfaces:**
- Produces: every message dict from `GET /api/v1/channels/{id}/messages` carries `"author_id": str | None` (Discord snowflake as string).

- [ ] **Step 1:** Claim discord-mcp with stig (as in Task 0). Write `test_serialize_message_includes_author_id`: `_serialize_message({"id": "1", "author": {"id": "42", "username": "sandra"}, "content": "x"})["author_id"] == "42"`; and `["author_id"] is None` when `author` is missing.
- [ ] **Step 2:** Run `uv run pytest tests/test_serialize_message.py -v` in discord-mcp. Expected: FAIL (KeyError).
- [ ] **Step 3:** Add `"author_id": str(author["id"]) if author.get("id") else None` to the returned dict.
- [ ] **Step 4:** Run the test and the full discord-mcp suite. Expected: PASS, no regressions.
- [ ] **Step 5:** Commit in discord-mcp (`feat(messages): expose author_id for operator checks`), release the stig claim, restart its NSSM service with `sc.exe stop/start` if it runs as one and verify a new PID owns port 10756.

### Task 2: Caller context and ledger

**Files:**
- Create: `src/fleet_agent/ceiling/__init__.py` (empty docstring only)
- Create: `src/fleet_agent/ceiling/context.py`
- Create: `src/fleet_agent/ceiling/ledger.py`
- Test: `tests/test_ceiling_context.py`, `tests/test_ceiling_ledger.py`

**Interfaces:**
- Produces (`context.py`):
  - `call_actor: ContextVar[str | None]`, `call_task_id: ContextVar[str | None]`, `run_state: ContextVar[RunState | None]`, `approval_token: ContextVar[ApprovalToken | None]` (all default `None`)
  - `@dataclass class RunState: held_approval_id: str | None = None`
  - `@dataclass class ApprovalToken: approval_id: str; args_sha256: str; used: bool = False`
  - `INTERACTIVE_ACTORS = frozenset({"voice", "webapp"})`
  - `def current_actor() -> str` (`"unknown"` when unset)
  - `def is_interactive(actor: str) -> bool`
  - `@contextmanager def start_run(actor: str, task_id: str | None = None) -> Iterator[RunState]` sets actor, task id and a fresh `RunState`; resets all three on exit
  - `@contextmanager def acting_as(actor: str) -> Iterator[None]` changes the actor only
- Produces (`ledger.py`):
  - `LEDGER_KINDS: frozenset[str]` (Global Constraints set)
  - `def args_sha256(args: dict[str, Any]) -> str` (sha256 hex of `json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)`)
  - `class Ledger(path: Path)`: `append(kind: str, **fields) -> int` (returns seq; adds `seq`, `recorded_at` UTC ISO; drops `None` values; raises `ValueError` on unknown kind or on a field named `args`/`arguments`); `read_since(since_seq: int | None, limit: int = 200) -> tuple[list[dict], int]` (lines with seq > since_seq, oldest first, at most `limit`; `None` means the last `limit` lines; second value is the current last seq); `last_seq: int`
  - `def get_ledger() -> Ledger` (module singleton at `settings.data_dir / "ledger" / "movements.jsonl"`); `def reset_ledger_for_tests(path: Path) -> None`

- [ ] **Step 1: Write the failing tests.**
  - `test_start_run_sets_and_resets`: inside `start_run("flow:x", "t1")`, `current_actor() == "flow:x"`, `call_task_id.get() == "t1"`, `run_state.get()` is the yielded object; after exit `current_actor() == "unknown"`.
  - `test_acting_as_keeps_run_state`: nested `acting_as("script:s1")` inside `start_run` changes the actor, keeps the same `RunState`.
  - `test_is_interactive`: `voice`, `webapp` True; `mcp-client:opencode`, `router`, `unknown` False.
  - `test_append_assigns_increasing_seq` (1, 2, 3) and `recorded_at` ends with `+00:00`.
  - `test_append_rejects_unknown_kind` and `test_append_rejects_args_field` (`pytest.raises(ValueError)`).
  - `test_seq_recovered_after_restart`: append 2, new `Ledger(same path)`, append returns 3.
  - `test_truncated_last_line_is_skipped` (Review Focus 2): write two good lines then `'{"seq": 3, "ki'` with no newline; new `Ledger` appends with seq 3 and `read_since(0)` returns 3 parseable entries.
  - `test_read_since_and_last_seq`: 5 lines, `read_since(3)` returns seqs [4, 5] and last_seq 5; `read_since(None, limit=2)` returns [4, 5].
  - `test_args_sha256_stable_and_tolerant`: key order does not change the hash; a `datetime` value does not raise.
  - Add an autouse fixture in `tests/conftest.py` that points the ledger at `tmp_path` via `reset_ledger_for_tests` (so no test writes to `~/.fleet-agent`).
- [ ] **Step 2:** `uv run pytest tests/test_ceiling_context.py tests/test_ceiling_ledger.py -v`. Expected: FAIL (ModuleNotFoundError).
- [ ] **Step 3:** Implement `context.py` and `ledger.py`. Ledger writes under a `threading.Lock`: open in append mode, write line + `"\n"`, `flush`, `os.fsync`. Seq recovery reads the file once and keeps the max seq of lines that parse.
- [ ] **Step 4:** Run the tests. Expected: PASS. Run `uv run ruff check src/fleet_agent/ceiling tests`.
- [ ] **Step 5:** Commit (`feat(ceiling): caller context and movement ledger`).

### Task 3: Settings, policy and ceilings file

**Files:**
- Modify: `src/fleet_agent/config.py`
- Create: `src/fleet_agent/ceiling/policy.py`
- Create: `config/ceilings.yaml`
- Test: `tests/test_ceiling_policy.py`

**Interfaces:**
- Produces (`config.py` `Settings`): `ceiling_mode: str = "observe"`, `ceilings_path: Path = project_root / "config" / "ceilings.yaml"`, `discord_operator_user_id: str = ""`, `approval_poll_enabled: bool = True`, and `sfb_channels` gains key `"approvals": ""` (empty until Sandra creates `#sfb-approvals`; empty disables posting, so asks refuse with reason `no_approvals_channel`).
- Produces (`policy.py`):
  - `@dataclass(frozen=True) class Verdict: action: Literal["admit", "ask", "refuse"]; reason: str`
  - `def match_pattern(pattern: str, server: str, tool: str, args: dict) -> bool` (fnmatch on `server.tool`; optional `[operation=<glob>]` suffix matched against `args.get("operation", "")`)
  - `class CeilingPolicy`: `load(path: Path) -> CeilingPolicy` (classmethod, never raises); attributes `valid: bool`, `error: str | None`, `ttl_hours: float`; `override(server, tool, args) -> Literal["readonly", "world_effect"] | None` (world_effect list wins over readonly); `evaluate(actor, server, tool, args, *, world_effect: bool, known_server: bool, raw_url: bool) -> Verdict`; `extend(path: Path, actor: str, pattern: str, *, world_effect: bool) -> None`
  - `def get_policy() -> CeilingPolicy` (cached; reloads when the file's mtime changes; on a reload that yields `valid=False`, appends one `ceiling_error` ledger line with `reason="ceiling_invalid"` per change)
- Evaluate order (exact): `not known_server` -> refuse `unknown_server`; `raw_url` -> refuse `raw_url`; `not valid` -> ask `ceiling_invalid`; actor entry = exact key, else `"flow:*"` when actor starts with `flow:`, else none -> ask `not_in_allow`; pattern in neither `allow` nor `allow_world_effect` -> ask `not_in_allow`; `world_effect` and not in `allow_world_effect` -> ask `world_effect`; otherwise admit `in_ceiling`. Builder call: a pattern in `allow_world_effect` also counts as allowed, so `allow A17` on a world-effect call needs one list entry.

- [ ] **Step 1: Write the failing tests** (spec section 6 matrix plus Review Focus 4), using a YAML string written to `tmp_path`:
  - `test_unknown_server_refused`, `test_raw_url_refused`, `test_not_in_allow_asks`, `test_world_effect_not_allowed_asks`, `test_world_effect_allowed_admits`, `test_readonly_tool_in_allow_admits`, `test_flow_fallback_entry_used` (`flow:new_flow` uses `"flow:*"`), `test_unlisted_non_flow_actor_asks` (`mcp-client:x` -> ask `not_in_allow`).
  - `test_operation_suffix_matches_only_that_operation`: `discord.discord_tool[operation=list_*]` matches `{"operation": "list_guilds"}`, not `{"operation": "send_message"}`; no suffix matches both.
  - `test_override_world_effect_beats_readonly`.
  - `test_missing_file_asks_everything` and `test_invalid_yaml_asks_everything` (`valid is False`, verdict ask `ceiling_invalid`).
  - `test_reload_on_mtime_change_logs_one_ceiling_error`: valid file, `get_policy()`, rewrite as `"actors: [unclosed"` with a newer mtime, call `get_policy()` three times -> exactly one `ceiling_error` line in the ledger.
  - `test_extend_appends_pattern_and_reloads`: `extend(path, "flow:x", "email.send_email", world_effect=True)` -> file reloads valid, `allow_world_effect` of `flow:x` contains it, existing entries kept.
- [ ] **Step 2:** `uv run pytest tests/test_ceiling_policy.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `policy.py` with `yaml.safe_load`; `extend` rewrites the file with `yaml.safe_dump(sort_keys=False)` preceded by a fixed header comment `# Tool ceilings for Fritz. Edited by hand and by "allow A<n>" replies. Spec: docs/superpowers/specs/2026-12-21-tool-ceiling-ledger-approvals-design.md`, written atomically (temp file + `os.replace`). Add the settings fields.
- [ ] **Step 4:** Write `config/ceilings.yaml`: the header comment, `version: 1`, `defaults.approval_ttl_hours: 12`, `actors` with only `"flow:*"` (empty lists), empty `overrides`. Other actors need no entry yet (no entry means ask). Per-flow entries come in Task 11. Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit (`feat(ceiling): YAML policy with fail-closed reload`).

### Task 4: World-effect classification

**Files:**
- Create: `src/fleet_agent/ceiling/classify.py`
- Modify: `src/fleet_agent/mcp/tools/fleet_bridge.py` (`fleet_refresh_from_hub` calls `clear_annotation_cache()`)
- Test: `tests/test_ceiling_classify.py`

**Interfaces:**
- Consumes: `CeilingPolicy.override` (Task 3).
- Produces: `DISPATCH_TOOLS = frozenset({"script_run", "coworker_execute", "workflow_start", "fleet_call_tool"})`; `async def is_world_effect(server: str, tool: str, args: dict, policy: CeilingPolicy) -> bool`; `def clear_annotation_cache() -> None`; internal `async def _tool_annotations(server: str) -> dict[str, tuple[bool, bool]]` mapping tool name to `(readonly, portmanteau)`.
- Order (spec 5.2): `server == "fleet-agent" and tool in DISPATCH_TOOLS` -> True; `policy.override` -> its answer; annotations: readonly when `readOnlyHint is True` or the extra field `readOnly is True`, and the tool is not portmanteau (input schema has an `operation` property); otherwise True. `fleet-agent` annotations come in-process from `mcp.list_tools()`; other servers via the existing `_get_client(url)`. A failed fetch returns world-effect and is not cached.

- [ ] **Step 1: Write the failing tests** with `_tool_annotations` monkeypatched: `test_dispatch_tool_always_world_effect` (even with a readonly override), `test_override_readonly_wins_over_missing_annotation`, `test_readonly_hint_is_readonly`, `test_nonstandard_readonly_annotation_is_readonly`, `test_portmanteau_never_readonly_by_annotation`, `test_unknown_tool_is_world_effect`, `test_fetch_failure_is_world_effect_and_not_cached` (second call refetches).
- [ ] **Step 2:** Run `uv run pytest tests/test_ceiling_classify.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement; add the cache clear to `fleet_refresh_from_hub`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit (`feat(ceiling): world-effect classification`).

### Task 5: Approval store and request posting

**Files:**
- Create: `src/fleet_agent/ceiling/approvals.py`
- Modify: `src/fleet_agent/coworker/crosspost.py` (`_budget_check` gains bucket `approvals`, cap 20/h; default dict gets `"approvals": {}`; `data.setdefault(target, {})`)
- Test: `tests/test_ceiling_approvals_store.py`

**Interfaces:**
- Consumes: `get_ledger`, `args_sha256` (Task 2); `crosspost._sanitize`, `crosspost._budget_check`.
- Produces:
  - `class ApprovalStore(db_path: Path)`: creates `pending_approvals` (spec 5.5 DDL plus column `args_summary TEXT NOT NULL DEFAULT ''`) and `approval_meta(key TEXT PRIMARY KEY, value TEXT)`; methods `create(*, actor, task_id, server, tool, args, reason, ttl_hours) -> dict`, `get(approval_id) -> dict | None`, `find_pending(actor, server, tool, sha) -> dict | None`, `set_status(approval_id, status, **fields) -> None`, `list(status: str | None = "pending", limit: int = 50) -> list[dict]` (newest first, never includes `args_json`), `expired_pending(now: datetime) -> list[dict]`, `get_meta(key) -> str | None`, `set_meta(key, value) -> None`. Ids are `"A" + str(max_numeric + 1)`, starting at `A1`.
  - `def get_approval_store() -> ApprovalStore` (singleton on `settings.db_path`; the conftest fixture resets it).
  - `def summarize_args(args: dict) -> str`: `k=v` pairs joined by `", "`, each value `str()`-ed, passed through `_sanitize`, truncated to 60 chars with `"..."`, whole summary capped at 400 chars.
  - `async def request_approval(*, actor, task_id, server, tool, args, reason) -> dict` returning `{"approval_id": str | None, "posted": bool, "refused": str | None}`. Reuses an identical pending row (Review Focus 3) without posting. Refuses with `no_approvals_channel` when `sfb_channels["approvals"]` is empty and `approval_budget` when `_budget_check("approvals", "fritz", None)` fails; on refusal no row is kept.
- Discord text (exact, from spec 5.5 step 3): `[Fritz] Approval {id}: {actor_label} wants {server}.{tool} ({why}). Args: {summary}. Reply "approve {id}" or "deny {id}" within {ttl}h.` where `actor_label` is `flow morning_brief` for `flow:morning_brief` and the raw actor otherwise, and `why` is `world effect, not in ceiling` for reason `world_effect`, `not in ceiling` for `not_in_allow`, `ceiling file invalid` for `ceiling_invalid`. Posted via `POST {discord_mcp_url}/api/v1/channels/{channel}/messages`; the returned message id goes into `discord_message_id`. A failed post keeps the row (Sandra can still reply if the message arrived) and sets `posted: False`.

- [ ] **Step 1: Write the failing tests** (discord-mcp faked with `httpx.MockTransport` or by monkeypatching the post helper):
  - `test_create_assigns_sequential_ids` (A1, A2), `test_list_omits_args_json`, `test_summarize_args_truncates_and_redacts` (a 100-char value ends in `...` at 60 chars; a `ghp_` token becomes `[redacted]`).
  - `test_request_posts_exact_text` for a `flow:morning_brief` / `email.send_email` / `world_effect` call.
  - `test_identical_pending_request_is_reused` (Review Focus 3): two requests, one row, one post.
  - `test_budget_exceeded_refuses_without_row` (21st request in an hour) and `test_empty_channel_refuses`.
- [ ] **Step 2:** Run `uv run pytest tests/test_ceiling_approvals_store.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Point `crosspost._budget_file` at `tmp_path` in the test via monkeypatch.
- [ ] **Step 4:** Run the tests plus `tests/` crosspost-related suites. Expected: PASS.
- [ ] **Step 5:** Commit (`feat(ceiling): approval store and Discord request`).

### Task 6: Guard inside fleet_call_tool, loopback in-process, MCP-client actor

**Files:**
- Create: `src/fleet_agent/ceiling/guard.py`
- Create: `src/fleet_agent/mcp/local_call.py` (moved from `voice_router._call_local_tool`)
- Modify: `src/fleet_agent/mcp/tools/fleet_bridge.py` (`fleet_call_tool`)
- Modify: `src/fleet_agent/mcp/registry.py` (actor middleware)
- Modify: `src/fleet_agent/voice_router.py` (import `call_local_tool` from the new module)
- Test: `tests/test_ceiling_guard.py`

**Interfaces:**
- Consumes: Tasks 2-5.
- Produces:
  - `async def call_local_tool(tool: str, args: dict) -> dict` in `mcp/local_call.py` (same body as today's `_call_local_tool`).
  - `async def check_call(server: str, tool: str, args: dict, *, known_server: bool, raw_url: bool) -> dict | None` in `guard.py`: `None` means proceed; a dict is the response `fleet_call_tool` returns unchanged.
  - `def record_result(server: str, tool: str, args: dict, ok: bool) -> None` (ledger `call_result`).
  - Responses: refused `{"success": False, "status": "refused", "reason": r, "message": "...", "data": {}}`; asked `{"success": False, "status": "awaiting_approval", "approval_id": id, "message": "...", "data": {}}`; run already held `{"success": False, "status": "held", "approval_id": id, "message": "...", "data": {}}`.
  - `class ActorMiddleware(Middleware)` in `registry.py`, registered with `mcp.add_middleware`: in `on_call_tool`, when `call_actor.get()` is None, set `mcp-client:<clientInfo.name>` (fallback `mcp-client:unknown`) for the call and reset after.
- `check_call` order (exact): (1) a current unused `approval_token` whose `args_sha256` matches -> mark used, ledger `call_admitted` with `approval_id`, proceed; (2) `run_state` has `held_approval_id` -> ledger `call_refused` reason `run_held`, return held; (3) interactive actor -> ledger `call_admitted` reason `interactive`, proceed; (4) classify (only when `known_server`), evaluate; (5) admit -> `call_admitted`; (6) `observe`: ask -> `would_ask`, refuse -> `would_refuse`, proceed (unknown server then fails as today); (7) `enforce` refuse -> `call_refused`, return refused; (8) `enforce` ask -> `request_approval`; refused -> `call_refused` with that reason; else ledger `approval_requested`, set `run_state.held_approval_id` when a run is active, return awaiting. Every ledger line carries `actor`, `task_id`, `server`, `tool`, `args_sha256`.
- `fleet_call_tool` changes: compute canonical server and `known_server`/`raw_url` first, call `check_call` before the unknown-alias return, route canonical `fleet-agent` through `call_local_tool` in-process, call `record_result` after every dispatched call.

- [ ] **Step 1: Write the failing tests** (`_get_client` and `_tool_annotations` monkeypatched; ceilings file in `tmp_path` via `settings.ceilings_path`):
  - `test_observe_mode_records_would_ask_and_still_calls`.
  - `test_enforce_admit_calls_and_ledgers_admitted_and_result`.
  - `test_enforce_ask_returns_awaiting_and_does_not_call` (approval request monkeypatched to return `A1`; the target client is never opened).
  - `test_enforce_unknown_server_refused_and_ledgered`.
  - `test_interactive_actor_not_gated_but_ledgered` (`acting_as("voice")`, tool outside every ceiling, enforce).
  - `test_held_run_refuses_later_calls` (inside `start_run`, first call asks, second call returns `status == "held"` with the same id and no new request).
  - `test_approval_token_admits_once_matching_hash_only` (matching token admits once; second identical call asks again; a token with another hash does not admit).
  - `test_ledger_never_contains_argument_values` (call with `{"to": "secret@x.y"}`; the ledger file text does not contain `secret@x.y`).
  - `test_loopback_runs_in_process_with_actor` (`server="fleet-agent"`: `call_local_tool` is called, `_get_client` is not, ledger actor is the run's actor).
  - `test_mcp_client_actor_from_client_info`: `async with fastmcp.Client(mcp, client_info=Implementation(name="opencode", version="1"))` call `fleet_call_tool` with an unknown alias; the ledger line's actor is `mcp-client:opencode`. If the in-memory client cannot set client info in 3.4.4, assert `mcp-client:unknown` and note it in the commit message.
- [ ] **Step 2:** Run `uv run pytest tests/test_ceiling_guard.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `guard.py`, `local_call.py`, middleware, and the `fleet_call_tool` changes. Check the middleware hook name and the client-info path against the installed FastMCP (`uv run python -c "import fastmcp.server.middleware as m; help(m.Middleware.on_call_tool)"`) before writing it.
- [ ] **Step 4:** Run the new tests plus `tests/test_fleet_bridge.py tests/test_voice_router.py`. Expected: PASS (existing unknown-alias and direct-URL tests unchanged; default mode is observe).
- [ ] **Step 5:** Commit (`feat(ceiling): guard every fleet_call_tool call`).

### Task 7: Actors at every call site, awaiting_approval tasks

**Files:**
- Modify: `src/fleet_agent/coworker/tasks.py` (`execute_recurring_task`; `_call` becomes in-process)
- Modify: `src/fleet_agent/engine/agentic_loop.py` (`_handle_task_tick`, `_execute_nonrecurring_task`)
- Modify: `src/fleet_agent/mcp/tools/scripts.py` (`script_run`)
- Modify: `src/fleet_agent/voice_router.py` (route call)
- Modify: `src/fleet_agent/server.py` (`_call_tool`)
- Test: `tests/test_ceiling_actors.py`

Five source files edited in one task: make `.bak` copies first (Batch Mutation Safety).

**Interfaces:**
- Consumes: `start_run`, `acting_as`, `is_interactive`, `current_actor`, `run_state` (Task 2); guard responses (Task 6).
- Produces:
  - `execute_recurring_task` runs coworker runners inside `start_run(f"flow:{flow}", task.get("id"))`, and the keyword-dispatch branch inside `start_run("router", task.get("id"))`; when the run's `held_approval_id` is set afterwards it returns `{"handler": flow or "router", "success": False, "status": "held", "approval_id": id, "message": f"held for approval {id}"}`.
  - `_call(server, tool, args)` in `tasks.py` becomes `async` and awaits `fleet_call_tool` directly (no HTTP to `127.0.0.1:10996`); the four `asyncio.to_thread(_call, ...)` calls become `await _call(...)`.
  - `_handle_task_tick` wraps each task in `start_run("router", task["id"])`; the script branch of `_execute_nonrecurring_task` runs inside `acting_as(f"script:{script_id}")`. When the run is held or the result has `status in ("held", "awaiting_approval")`, the task is upserted with `status="awaiting_approval"` and `metadata["approval_id"]`, the attempt counter is not incremented, and nothing is retried.
  - `script_run` wraps its body in `acting_as(f"script:{script_id}")` unless `is_interactive(current_actor())`.
  - `voice_router` wraps the dispatch in `acting_as("voice")`; `server._call_tool` wraps `mcp.call_tool` in `acting_as("webapp")`.
  - `_handle_workflow_tick` runs inside `start_run(f"workflow:{workflow_name}")` (spec 5.1 FlowForge actor; today no workflow node calls `fleet_call_tool`, so this only labels future calls).

- [ ] **Step 1: Write the failing tests:**
  - `test_flow_run_sets_flow_actor` (a fake runner registered in `_COWORKER_RUNNERS` records `current_actor()` -> `flow:fake`).
  - `test_flow_held_returns_held_status` (fake runner calls a monkeypatched guard that asks; result `status == "held"`).
  - `test_task_tick_marks_awaiting_approval_without_attempt` (pending one-off task whose router call asks; after one tick the row has `status == "awaiting_approval"`, `metadata["approval_id"] == "A1"`, no `attempt` increment; a second tick does not execute it).
  - `test_script_run_actor_is_script_unless_webapp` (direct call -> `script:<id>`; inside `acting_as("webapp")` -> `webapp`).
  - `test_keyword_dispatch_calls_in_process` (`httpx.post` must not be called; `fleet_call_tool` monkeypatch receives `arxiv.search_papers`).
- [ ] **Step 2:** Run `uv run pytest tests/test_ceiling_actors.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the five changes.
- [ ] **Step 4:** Run the full suite `uv run pytest -q`. Expected: PASS, same count as baseline plus new tests.
- [ ] **Step 5:** Commit (`feat(ceiling): set caller actor at every dispatch path`); delete the `.bak` files once green.

### Task 8: Reply polling, decisions, execution, expiry

**Files:**
- Modify: `src/fleet_agent/ceiling/approvals.py`
- Modify: `src/fleet_agent/engine/agentic_loop.py` (`_maintenance_tick` calls `poll_approvals()` when `settings.approval_poll_enabled`; exceptions are logged, never raised)
- Test: `tests/test_ceiling_approvals_flow.py`

**Interfaces:**
- Consumes: `ApprovalStore` (Task 5), `fleet_call_tool` + `approval_token` (Task 6), `CeilingPolicy.extend` (Task 3), `get_store().todo_get/todo_upsert`.
- Produces:
  - `REPLY_RE` (Global Constraints regex, `re.IGNORECASE`).
  - `def parse_reply(message: dict, operator_id: str) -> tuple[str, str] | None` returning `(verb_lower, approval_id_upper)`; `None` when operator id is empty, `author_id` is missing or different, or the text does not match.
  - `async def poll_approvals(now: datetime | None = None) -> dict` returning `{"decided": int, "expired": int}`. Order: fetch `GET {discord_mcp_url}/api/v1/channels/{approvals}/messages?limit=50`; process messages oldest first with id > `approval_meta.last_message_id` (numeric compare); a reply counts when the row is `pending` and the message `timestamp` <= `expires_at` (Review Focus 1); then expire the remaining pending rows past `expires_at`; persist the max seen id.
  - Decision effects (spec 5.5 steps 5-7): `approve`/`allow` -> status `approved`, `decided_at`, `decided_by` (author id), ledger `approval_granted`; `allow` also calls `policy.extend(actor, pattern, world_effect=row.reason == "world_effect")` with `pattern = f"{server}.{tool}"` plus `[operation=<op>]` when args has `operation`, ledger `ceiling_extended`; then execute: inside `start_run(row.actor, row.task_id)` with `approval_token` set to the row's id and sha, `await fleet_call_tool(server, tool, json.loads(args_json))`; status `executed`; a one-off task in `awaiting_approval` becomes `done` (success) or `failed`; reply `"{id} approved - executed (ok)."` or `"(failed)."`. `deny` -> status `denied`, ledger `approval_denied` reason `denied`, task `failed`, reply `"{id} denied."`. Expiry -> status `expired`, ledger `approval_expired` reason `expired`, task `failed`, reply `"{id} expired."`.

- [ ] **Step 1: Write the failing tests** (fake discord-mcp via `httpx.MockTransport`; fleet call monkeypatched and recording its arguments):
  - `parse_reply` table: right author approve -> `("approve", "A17")`; `ALLOW a17` mixed case -> `("allow", "A17")`; wrong author -> None; missing `author_id` -> None; empty operator id -> None; `approve A17 please` -> None; `aprove A17` -> None.
  - `test_approve_executes_stored_call_verbatim` (the recorded call has exactly the stored server, tool and args; row `executed`; ledger has `approval_granted`, `call_admitted` with `approval_id`, `call_result`).
  - `test_approve_marks_awaiting_task_done`.
  - `test_deny_fails_task_and_does_not_call`.
  - `test_double_decision_ignored` (`approve A1` then `deny A1`: one execution, status stays `executed`).
  - `test_reply_for_unknown_id_ignored_and_not_ledgered`.
  - `test_expired_without_reply` (row past `expires_at`, no messages -> `expired`, task failed, one confirmation post).
  - `test_reply_before_expiry_counts_when_polled_late` (Review Focus 1).
  - `test_allow_extends_ceiling_then_next_call_admits` (enforce; same call from the same actor after `allow A1` returns admitted, no new request).
  - `test_last_message_id_persisted` (second poll with the same messages decides nothing).
- [ ] **Step 2:** Run `uv run pytest tests/test_ceiling_approvals_flow.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement and hook the maintenance tick.
- [ ] **Step 4:** Run the tests and the full suite. Expected: PASS.
- [ ] **Step 5:** Commit (`feat(ceiling): Discord reply polling, execution and expiry`).

### Task 9: Read endpoints for devcraft

**Files:**
- Modify: `src/fleet_agent/server.py` (two handlers + routes next to `/api/tasks`)
- Test: `tests/test_api_ceiling.py`

**Interfaces:**
- Consumes: `ApprovalStore.list`, `Ledger.read_since`.
- Produces: `GET /api/approvals?status=pending|all&limit=N` -> `{"success": True, "approvals": [...]}` (rows without `args_json`; `status=all` maps to `list(None, ...)`; default `pending`, limit default 50, clamped 1..500). `GET /api/ledger?since_seq=N&limit=N` -> `{"success": True, "entries": [...], "last_seq": int}` (no `since_seq` returns the last 200; limit clamped 1..1000). Bad integers return 400 with `{"success": False, "message": ...}`.

- [ ] **Step 1: Write the failing tests** with `starlette.testclient.TestClient` against the app factory in `server.py`: `test_approvals_endpoint_omits_args_json`, `test_approvals_status_all`, `test_ledger_since_seq_and_last_seq`, `test_ledger_bad_since_seq_is_400`.
- [ ] **Step 2:** Run them. Expected: FAIL (404).
- [ ] **Step 3:** Implement the handlers and routes.
- [ ] **Step 4:** Run them. Expected: PASS.
- [ ] **Step 5:** Commit (`feat(api): read-only approvals and ledger endpoints`).

### Task 10: Repo claims before contributing

**Files:**
- Create: `src/fleet_agent/mcp/tools/repo_claims.py`
- Modify: `src/fleet_agent/mcp/tools/contribute.py` (`fritz_contribute`, `gogetajob_start`, `gogetajob_submit`)
- Test: `tests/test_repo_claims.py`

**Interfaces:**
- Produces:
  - `STIG_SCRIPT = Path("D:/Dev/repos/mcp-central-docs/scripts/stig.ps1")`, `PWSH = Path("C:/Program Files/PowerShell/7/pwsh.exe")`
  - `@dataclass class ClaimOutcome: status: Literal["claimed", "busy", "no_checkout", "error"]; detail: str`
  - `def claim_repo(repo_name: str, summary: str, *, ttl_hours: float = 2.0) -> ClaimOutcome`: checkout `REPOS_ROOT / repo_name` missing -> `no_checkout`; runs `[PWSH, "-NoProfile", "-File", STIG_SCRIPT, "claim", "-Agent", "fritz", "-Repo", checkout, "-Scope", "*", "-Summary", summary, "-TtlHours", "2"]` (timeout 30 s); exit 0 -> `claimed`; exit 2 with `overlaps a live claim` in stderr -> `busy`; anything else, a missing script or pwsh -> `error`. Builder call: `claim` already refuses on a live overlapping claim, so it replaces a separate `sense` call (same check, no race between the two).
  - `def release_repo(repo_name: str, summary: str) -> None` (best effort; logs failures).
- Contribute changes: `fritz_contribute` derives `repo_name` and claims before the clone when the owner is Sandra's GitHub user (`_own_gh_user()`) or a checkout exists; `busy` -> return `{"success": False, "message": "repo claimed by another agent", "reason": "repo_claimed"}` and ledger `call_refused` reason `repo_claimed` (server `github`, tool `fritz_contribute`); `error` -> same with reason `claim_error` (Review Focus 5); release in a `finally`. `gogetajob_start` claims for the repo in `owner/repo#n`; `gogetajob_submit` releases after the submit.

- [ ] **Step 1: Write the failing tests** (`subprocess.run` monkeypatched; `REPOS_ROOT` pointed at `tmp_path`): `test_no_checkout_skips_claim`, `test_claimed_on_exit_0`, `test_busy_on_live_claim`, `test_missing_script_is_error`, `test_contribute_skips_busy_repo_and_ledgers` (clone never runs), `test_contribute_releases_after_failure`.
- [ ] **Step 2:** Run `uv run pytest tests/test_repo_claims.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit (`feat(contribute): claim own repos on the stig board`).

### Task 11: Initial ceilings, docs, live verification

**Files:**
- Modify: `config/ceilings.yaml`
- Modify: `README.md` (feature matrix rows: Tool ceilings, Movement ledger, Discord approvals = Implemented; enforce mode = Partial until Sandra switches; raw-httpx call sites = Planned)
- Modify: `CHANGELOG.md` if present (date from `Get-Date`)

- [ ] **Step 1:** Draft one `actors` entry per flow in `_COWORKER_RUNNERS` plus `router`, from what each flow calls today: `rg -n "fleet_call\(|fleet_call_tool\(" src/fleet_agent/coworker` and read each call's server and tool. Read-only tools go in `allow`; anything that sends, posts, writes or runs goes in `allow_world_effect` only where the flow exists to do exactly that (e.g. a report flow sending its own email). Add a comment line above each entry naming the call sites it came from.
- [ ] **Step 2:** Start Fritz in observe mode the fleet's usual way (NSSM service: `sc.exe stop` / `sc.exe start`, verify a new PID owns port 10996). Let one maintenance tick and at least one flow run; `GET /api/ledger` must show `call_admitted`/`would_ask` lines with real actors and no argument values. Paste the `would_ask` lines into the session log: they are the list Sandra reviews before enforce.
- [ ] **Step 3:** Update README and CHANGELOG; run `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run pytest -q`. Expected: all green.
- [ ] **Step 4:** Commit (`docs: ceilings draft and feature matrix`), release the stig claim, write the session-log entry in mcp-central-docs.
- [ ] **Step 5 (needs Sandra):** She creates `#sfb-approvals`, sets `FLEET_AGENT_SFB_CHANNELS` with the `approvals` id and `FLEET_AGENT_DISCORD_OPERATOR_USER_ID`. Then one synthetic task (`pulse_add`-style one-off asking for a tool outside every ceiling) in `enforce` proves request, reply, execution and ledger end to end. Switching the service to `enforce` permanently is her decision after reviewing the `would_ask` list.
