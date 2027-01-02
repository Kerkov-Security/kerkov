# Kerkov

Security-focused conversational AI CLI and local web console for authorized
penetration testing, security auditing and CTF workflows. Providers share a
tool-execution loop with operator approval.

## Working in this repository

- The implementation, `pyproject.toml` and CI workflows define current behavior.
  Fix stale instructions, plans or docs when they disagree with the code.
- Follow the requested scope. Extend the existing execution, approval,
  persistence, and proxy abstractions before adding parallel implementations.
- Preserve unrelated local changes and keep formatting limited to files you edit.
  Update relevant tests and user-facing docs when behavior changes.
- No agent/AI attribution in commits, PRs, issues or review comments: no agent
  `Co-Authored-By`, "Generated with …" footers or signatures, including tool defaults.
- Title PRs `type(scope): Summary` (CI-enforced): `feat`, `fix`, `improve`,
  `refactor`, `docs`, `test` or `chore`. Definitions and optional scopes:
  `docs/contributing/development.md`.
- Codex truncates this file at `project_doc_max_bytes` (32 KiB on disk by default;
  allow for CRLF). Keep rules and invariants here; mechanism and history in `docs/`.

## Code Review Rules

Review the full diff. For each new bug, cite the changed line, explain the trigger
and impact, and suggest a regression test. Recheck prior findings without
repeating comments. Flag a PR title type that misdescribes the diff.

### Shared behavior

- Trace changes through affected CLI, TUI, web and agent callers. Check provider
  defaults, unsupported options and compatibility with saved settings.
- Check that saved approvals match what the user granted. Flag credentials
  written to logs, transcripts or saved rules.

### Failure and recovery

- Trace failed saves and restores of older transcripts. Flag lost history,
  repeated tool calls and false confirmations that a change was saved.
- Check cancellation and concurrent requests for blocked event loops, orphaned
  tasks and two sessions writing the same engagement.

## Repository map

`tests/` mirrors `src/kerkov/`. Paths below are relative to `src/kerkov/`.

- `cli/`, `tui/` and `web/` share `core/conversation_engine.py`, `core/commands/`
  and `core/session/`. See `providers/__init__.py` and `tools/tool_suite.py`
  for registration.
- `agents/` handles delegation, `routing/` model policy and costs, `context/`
  compaction and `models/` messages.
- In `core/`, see `engagement/` for transcripts, `knowledge_base/` for the ledger,
  `process/` for PTYs, `compliance/` for Cinc, `automation/` for Ansible and
  `lab*.py` for Proving Ground.

At the root, `config/` complements `src/kerkov/config/`. `skills/` and `agents/`
hold skills and profiles. `image/` and `compose.yaml` define the local stack.
MkDocs (`mkdocs.yml`) publishes `docs/` except `docs/background/`.

## Implementation conventions

- Support Python `>=3.11.5,<3.15`; development/CI use 3.13 (`.python-version`).
  Add type hints; follow nearby style, including `Optional[T]` versus `T | None`.
  Mypy uses explicit `pyproject.toml` flags, not `strict = true`.
- Async everywhere: provider `complete()` and tool `run()`/`execute()` are
  async. Keep blocking SDK, network and process work off the shared event loop.
- Abstract interfaces use `abc.ABC` + `@abstractmethod`, not `typing.Protocol`.
  Providers extend `BaseLLMProvider`; tools extend `BaseTool`.
- Tools define Pydantic 2 `{ToolName}Params` with `Field` metadata and implement
  `get_params_class()`, `validate_params()`, `approval_scope()` and async
  `run()`, returning `ToolResult(success, output, error, metadata)`. The
  inherited `execute()` validates inputs and manages the execution call ID;
  preserve that wrapper.
- `approval_scope(params) -> ApprovalScope` (`core/approval_scope.py`) says how
  far one approval may be generalized when the operator saves it as a rule:
  `exact_only()`, `whole_tool()`, or a pattern from a boundary the tool's own
  arguments define (`matching`, `keeping`, `parent_directory`).
  `ApprovalScope(saveable=False)` disables saved interactive grants entirely,
  e.g. for mutable executable input such as Ansible playbooks. `volatile` names
  params that must never reach a saved rule — values the model varies per call
  (`timeout`) and payloads that would leak into the rules file
  (`write.content`, `http.headers`). It is abstract, not defaulted, so a new
  tool cannot inherit someone else's idea of "broad enough";
  `tests/tools/approval_scope_coverage_test.py` enforces that.
- Keep shared conversation behavior in `ConversationEngine`; route presentation
  and approval interactions through the sink/strategy interfaces. Check the CLI,
  web and agent callers when changing their shared contracts.
- Prefer clear names and small functions to explanatory comments. Use `#` only
  for non-obvious workarounds, non-local constraints, ordering or rationale;
  never restate the next line.
- Docstrings are one line unless correct use requires more. Never repeat type
  hints in Args/Returns.
- Keep the misspelled filename `src/kerkov/providers/anthrophic_provider.py`.

## Tool and provider wiring

- `ToolSuite.get_tools()` lists the built-ins; settings omit gated ones, which
  prompts must not mention. `BrowserTool` is optional; the web runtime
  injects a connection-owned instance through `WebBrowser`, shared with that
  connection's agents. Keep its registry isolated and close it on engagement
  retirement and WebSocket disconnect. Agent mutations are rejected while the
  operator controls a page; direct operator actions bypass approval through
  `BrowserTool.run`.
- `WebSearchTool` registration is provider-aware: Tavily needs a configured key
  or an interactive credential manager/prompt; SearXNG needs `SEARCH_BASE_URL`.
  Agents never prompt for search, HTTP profile or skill credentials. Keep
  `recall` and `ledger` out of built-in `research` and inject the plaintext
  ledger only for agents whose effective tools include `ledger`.
  Search returns discovery snippets only — stage 2 is `ReadUrlTool` (`read_url`)
  for readable page text, or `HTTPTool` for raw responses and API requests.
  `/searxng setup` (`core/websearch/searxng_runtime.py`) must write
  `search.formats: json`, or every request gets 403. Search setup and
  `/skill reload` update the session and future agents; running agents keep theirs.
  A reload that finds no catalog change must leave the system prompt unchanged.
- `context/skills/skill_installer.py` writes only `~/.kerkov/installed-skills`, for
  the operator only: review a pinned commit, then publish by rename.
- CLI and web add `SkillTool`, `SpawnAgentTool` (`delegate`), `AgentWaitTool`
  (`agent_wait`) and, last, `LoadToolsTool` (`load_tools`). With `KB_ENABLED`, both
  add `RecallTool` and `LedgerTool`, bound to the live engagement by late getters.
- Registered is not visible. `tools/tool_groups.py` hides specialist groups and MCP
  servers over `MCP_DEFER_SCHEMA_BYTES` from the main model until `load_tools` or a
  workflow's `tool_groups` loads them. The selection lives in `EngagementStore`
  metadata; only registered tools can become visible, and loading approves nothing.
  Append loaded tools after all others. Keep `load_tools` out of the agents' pool.
  Measure prompt and schema changes (`docs/contributing/prompt-cost.md`).
- Use `ExecTool` and `ProcessTool` for commands and sessions, and
  `ContainerLifecycleTool` for Compose lifecycle and readiness. Keep the
  legacy `shell_tool.py` and `core/shell/` deleted.
- Proving Ground controls are operator-only in `/lab` and
  `web/runtime/lab_controls.py`.
  Both use `ManagedLabs` and require `KB_ENABLED` and `EXECUTION_ENABLED`.
  Save the target and private ownership records atomically. Verify runtime IDs
  and owner markers before acting. Tags, model writes and browser fields grant
  no ownership. Keep runtime IDs, tokens and removal checkpoints private.
  Preserve catalog tags on enrichment. Close session forwards on switch or exit.
- The supply-chain and SAST tools — `sbom_generate` (Syft/CycloneDX/SPDX),
  `vulnerability_scan` (Grype) and `sast_scan` (OpenGrep) — all require
  separately installed binaries on `PATH` and respect `EXECUTION_ENABLED`, and
  **never install or update software** (`kerkov setup opengrep` is the explicit
  path). `sast_scan` accepts absolute host-local paths; relative paths stay
  workspace-confined. Full reports/logs stay in the engagement workspace and
  bounded, redacted summaries go to the model. Built-in agent profiles do not
  receive `sast_scan`, because their whitelisted calls bypass approval.
- `ansible` runs trusted playbooks and snapshots engagement automation profiles
  under the shared root workspace. Profiles reference existing ledger resources;
  they are intended configuration, not permission boundaries. No built-in agent
  whitelists it. Check mode can mutate; keep approvals and execution gating.
  `bootstrap_python=true` installs missing Python 3 over raw SSH before the playbook;
  it must not install packages in check mode.
  `builtin:openscap_assess` requires check=false and verifies the controller
  datastream digest before upload. `builtin:openscap_install` installs packages only
  when check=false.
- `compliance_scan` snapshots local profiles with locked, vendored dependencies.
  Its owned Cinc container uses explicit SSH files and host-key verification
  and is removed on completion, timeout or cancellation. Scans and project
  preparation require `EXECUTION_ENABLED`, disable saved grants
  (`saveable=False`), and are absent from built-in agent whitelists.
- OpenSCAP uses the shared Ansible executor and explicit SSH files, scans a
  staged and hashed datastream, and provisions through a separate `ansible`
  call. Both tool and runtime enforce execution gating. Final controller
  manifests record completion, failure or cancellation; interrupted Ansible
  may leave remote work or temporary files behind.
- `compliance_profile` validates GitHub-only sources and pinned dependencies.
  Preparation requires the reviewed commit, downloads through GitHub, and runs
  Cinc offline. The global `COMPLIANCE_PROJECTS_DIR` cache lives outside the root
  workspace. Refresh publishes atomically and prunes old generations under lock.
- `COMPLIANCE_PROJECTS_DIR/scap/` caches verified releases and distribution
  builds. Resolve upstream updates only for fresh scans or imports. Preserve
  saved release and file digests through fixes, verification and recovery.
  Preserve operator-authored checks in `custom/` when clearing downloads.
- `compliance_report` imports Cinc/InSpec JSON or OpenSCAP XML offline. Keep
  execution status separate from control outcomes. Skipped, errored, empty and
  waived checks do not pass. Preserve raw evidence and bounded summaries.
  Imports never attest host identity or change the ledger.
- MCP tools (`mcp__<server>__<tool>`, `core/mcp/` + `tools/mcp/`): freeze and
  sort them per connection, never trust cwd `mcp.json`/`.env`, keep
  `prompts_every_call` (never given to agents) unless `trusted`. One
  `McpManager` per CLI/web socket: switches cancel calls, quit/disconnect
  closes it. See `docs/concepts/mcp-client.md`.
- `/browser` tools: main assistant only, never one-shot runs.
- Keep tool adapters thin: CVE intelligence belongs in `core/intel/`, search in
  `core/websearch/`, and ZAP integration behind the vendor-neutral
  `core/proxy/adapter.py`. Preserve process ownership and cancellation cleanup.
- Provider names are `anthropic` (alias `claude`), `gemini`, `nvidia`, `openrouter`,
  `deepseek`, `ollama`, `codex` and `custom`. Read other aliases in
  `providers/__init__.py` and default models in `ConfigManager`.
- `custom` uses `OpenAICompatibleProvider` directly; subclass only for API quirks.
  Store its keys per URL origin. Labels live in `providers/labels.py`.
- CLI setup and web Manage providers share Codex OAuth. Missing sign-in enters
  CLI setup quietly; other providers resolve keys from config or `CredentialManager`.
- Interactive provider selection saves the canonical name as `LLM_PROVIDER` in
  `~/.kerkov/settings.json`. Environment and `.env` win, then saved settings,
  then defaults; credentials stay separate. A `.env` outside the Kerkov
  checkout may set only `UNTRUSTED_DOTENV_SETTINGS` (limits, cosmetics); add
  nothing affecting approval, credentials, endpoints or paths there. Use canonical names (`anthropic`,
  `gemini`) in model info and agent metadata.
- `reasoning_effort` is a per-call `complete()` argument (`models/reasoning_effort.py`),
  rounded by `resolve_reasoning_effort` and translated in each provider. Keep it out
  of the system prompt and tool schemas.
- Anthropic caching requires byte-identical tools, system and prior history.
  Keep timestamps, engagement IDs, targets and per-turn interpolation out of the
  system prompt and tool schemas; serialize tools deterministically. Preserve
  both ephemeral breakpoints (stable prelude and last block of the recent turn).
  Run `tests/providers/anthropic_caching_test.py` after prompt/schema changes.
- Mutable ledger state follows stable history for
  `caches_prompt_prefix` providers (not Ollama, Gemini or, by default, `custom`),
  after Anthropic's last breakpoint; others keep it at the front. Preserve this
  ordering in `ConversationEngine._messages_for_provider`.
- Anthropic prompt totals include uncached input plus cache reads and creations;
  DeepSeek prompt totals already include cache hits. Do not double-count or
  substitute local token estimates for authoritative `response.usage`.
- `provider.complete(on_delta=...)` must return the same final `LLMResponse` as
  non-streaming completion. Only sinks with `supports_streaming` receive deltas;
  agents remain non-streaming. Preserve SSE reassembly in `openai_stream.py`.
- Persist incomplete assistant replies with `partial=True` and exclude them
  from feedback. This covers interrupted or failed streams and direct replies
  that reach the provider's output limit. A provider can signal completion
  with `finish_reason="length"` or `max_tokens` and report usage for a partial
  reply. Preserve that usage. A stream that ends without its completion signal
  (`[DONE]`/`finish_reason`, Ollama `done`) still raises `IncompleteStreamError`.

## Agents and delegation

- At the master level, `delegate` returns agent IDs immediately — agents run
  detached as supervised `asyncio.Task`s so the master keeps its prompt. Reports
  arrive through `agent_wait` or through supervisor delivery at the next turn
  boundary, **exactly once** (`AgentSession.report_delivered`). Both paths render
  through `agents/report_format.py` so the model sees one shape. Preserve that
  exactly-once property and the batch/iteration caps.
- Detachment is master-only. The **nested** `delegate` an agent receives is built
  with `detached=False` and blocks on its own children, because a detached child
  would bypass its parent: the parent would report without those findings while
  they landed in the master's. `agent_wait` is registered by the front end and
  never reaches the master-tools snapshot agents inherit.
- Agents carry an internal `id` (`a1`, monotonic, never reused within its
  supervisor — what `agent_wait` and logs key on) and a user-facing `name`
  (slugified and deduped per session). CLI output prints the name only;
  model-facing text carries `name (id, profile)`. Focus is keyed on the **id**,
  never the name, so a rename cannot move it.
- A task's `allowed_tools` may only **narrow** the selected profile's whitelist.
  Naming `report` there is tolerated (the runner appends `ReportTool` after
  validation, so no profile lists it), but `report` alone fails: it leaves no
  usable tools.
- Nested delegation is an exception to the whitelist: `_build_runner()` adds
  `delegate` when depth permits regardless of the profile's allowlist. Its pool
  is the **parent agent's own tools**, never the master's, so a child gets its
  profile intersected with what its parent holds and a profile allowlist caps
  the whole subtree. Agents use `SupervisedAgentApproval`, so a wider pool
  reaching a child would bypass approval; nested validation rejects requests
  naming tools the parent lacks or profiles sharing none of its tools.
- Agents honour the operator's **deny rules** (`AgentDenyRules`: the front
  end's live rules engine and approval mode, skipped only in `yolo`) before
  whitelist auto-approval; allow rules and unmatched calls do not affect them.
  Both front ends must pass `deny_rules=` to the master `SpawnAgentTool`.
- Agents get their own `TokenTracker` + `ContextCompactor` targeting their own
  window; otherwise a long run hits a provider context-limit error, which the
  master sees as `stuck` rather than partial findings. Agent spend is **not**
  folded into the master's `total_tokens` (its context size, which drives its
  compaction); billed spend goes to `cumulative_tokens`, and compaction bills
  through `TokenTracker.record_side_spend`. A terminating `report` breaks the
  loop *before* the post-turn compaction check, so a summarizer failure cannot
  replace a produced report with the `stuck` stub.
- Every delegate forks its provider, including in manual mode, so a running
  agent keeps its model after a master `/model` or `/provider` switch. `/model
  auto` and `AGENT_ROUTING_ENABLED` enable routing over three distinct
  configured model IDs; invalid startup settings warn and fall back to manual.
  `task_kind` is an eligibility hint — lower tiers additionally require bounded,
  benign work on the built-in `analysis` profile with effective tools limited to
  `read`/`recall`, and SMALL/MEDIUM agents cannot delegate further.
- `AgentRegistry` is the budget *policy* (depth/total, lifetime);
  `AgentSupervisor` owns live sessions, `AGENT_MAX_CONCURRENT`, cancellation and
  report delivery. It raises `ConcurrencyExceeded` (a `BudgetExceeded` subclass)
  so `delegate` keeps one error path while still distinguishing a full pool
  (clears itself) from a spent lifetime budget (never does).
- **Quit and switch paths must clean up.** `/q`, `Ctrl-C` and EOF must
  `await cancel_all()` or agents are orphaned; a `--message` one-shot instead
  waits, records the reports in the transcript and prints them, since there is no
  next turn. CLI `/clear` and `/resume` go through
  `settle_agents_for_conversation_switch()` (cancel, then
  `discard_pending_reports()`) because turn-boundary delivery fires against
  whatever conversation is live at the next turn — otherwise an in-flight
  agent's report is filed under a different engagement. Web `/clear`
  uses `_reset_agents()` and retains the lifetime spawn budget.
- `/agents` lists active and finished sessions and attaches to one agent's
  read-only output view; `/back` returns to the master. Focus changes must not
  restart agent work. `/agents review <name|id>` opts one agent out of
  auto-approval, and only while the operator is attached to it — a detached agent
  has nobody to answer and would hang.
- **Master and all agents in a tree share one run workspace**, keyed on the root
  engagement id (same rule as the knowledge base) and injected by the supervisor;
  a per-agent directory would be invisible to the master and to siblings.
  Concurrent agents can therefore clobber files by name — the mitigation is a
  prompt convention to namespace outputs, not enforced isolation.
- `/engagements agents` lists sub-runs with parent linkage; `/resume` offers
  conversations only, and `/resume <agent-engagement-id>` opens that run
  **read-only** — an agent engagement's `mode="agent"` is not a `ModeType`, and
  continuing one would detach it from the `report` its parent awaits.
- See `docs/concepts/agent-subsystem.md`.

## Modes, commands and approvals

- `/mode` keeps the engagement and agent reports. Call `AgentSupervisor.stop_all()`
  first and refuse to switch if an agent remains. Clear session grants on a
  saved switch. Modes shape the prompt only. Never gate tools or approvals on them.
- `ModeType` (`core/session/modes.py`) has `RED`, `PURPLE` (default) and `BLUE`.
  `--mode` selects the CLI unless `--interface tui` is explicit. Web uses `/mode`.
  Both reject `recon`, `audit`, `offensive` and `ctf`. Restoring those names must
  raise `EngagementRestoreError`.
- Verbosity, approval mode and continuation are independent (`core/session/`).
  `autonomy_presets.py` maps retired autonomy levels onto the first two.
- `continuation=auto` questions an unmarked stop (`core/turn_completion.py`), never
  after a denial or interrupt, in compliance or while agents run. Strip `end_turn`
  before persistence. See `docs/concepts/conversation-loop.md`.
- Approval is rules-based — there is **no** per-tool `NONE/OPTIONAL/REQUIRED`
  enum. Rules match first-wins in tier order: workspace (per-engagement),
  session (approved interactively this run), then file rules (user-level before
  project defaults). `strict` prompts unless the matching rule denies; `normal`
  honors rules and prompts on unmatched calls; `permissive` auto-approves
  unmatched calls; `yolo` bypasses rules and prompts. The CLI also has an
  explicit noninteractive auto-approval path in `ToolApprovalCliHelper`.
- When changing default rules, keep `config/approvals.yaml` and its packaged
  twin `src/kerkov/config/approvals.yaml` aligned — `default_approvals_source`
  falls back to the packaged copy outside a source checkout. Check both the CLI
  helper and `web/runtime/approval.py`.
- `core/commands/registry.py:COMMAND_SPECS` is the single command registry
  shared by the CLI and the web console; `cli/input_parser.py` pairs each spec
  with its CLI builder and handlers live in `cli/messages/`. Change
  commands there; keep one list.
- Web main runs have a per-turn `EventInterrupt` and support
  `user.message.stop`. A racing completion is discarded with its usage recorded
  as side spend, except one carrying a stop-exempt `report`, whose findings still
  win. `/clear`, `clear` and `/mode` are not stoppable.
- `core/workflows/`: both front ends read `WORKFLOW_DEFINITIONS` (supported roles, static
  overlay sent as a transient prompt); CTF's active state is
  `EngagementStore.workflow`, never front-end state. `ComplianceRun` gates plan
  calls before shared approvals via a `WorkflowContext` of live getters; never
  snapshot them. Compliance supports Blue and Purple.
  Denial, changed files or storage failure block runs; records live in
  `automation/compliance-runs/`. Web `compliance.run` shares admission, turn lock
  and Stop; CLI `/workflow` refuses `--message`. Keep one approval path.
- Web `compliance.project.prepare` shares admission, turn lock, Stop and tool
  approval. It executes one `compliance_profile` call with the reviewed commit
  and routes output through `compliance.event` outside the transcript and KB.
- Community fix imports share those checks and the execution setting. They cache
  pinned source for review, never run playbooks and disable saved grants.
- Recommendation uses the same checks for a read-only SSH release probe, reports
  through `compliance.event` and saves no assessment.

## Persistence, knowledge base and ledger

- `EngagementStore` (`core/engagement/`) persists transcripts as JSONL under
  `~/.kerkov/engagements/`. Preserve metadata compatibility and
  provider-specific raw message blocks on save/resume. Transcripts are
  append-only: settings changes append `metadata_update` lines that readers fold
  over the line-1 header; only compaction rewrites, atomically. Loading skips a
  torn line with a warning. `--continue` resumes the
  latest conversation; `--resume <id>` selects one. Resume preserves the active
  provider/model, validates saved settings and history against the model context
  window minus output reserve *before* retiring the current session, and guards
  ownership so two browser sessions cannot write the same engagement.
- Loading repairs dangling tool calls with synthetic results whose execution
  status is UNKNOWN. Never rerun a call or infer failure from missing output;
  execution may have changed the target. Preserve real results, provider replay
  blocks and `context_only`; loading does not rewrite the original transcript.
- `/usage [engagement-id]` summarizes an engagement tree from append-only
  `usage/<engagement-id>.jsonl` sidecars. `override_engagement_messages` and
  compaction must leave them intact; `delete_engagement` removes them. Missing
  starts, unreadable events or recorded gaps mean incomplete history, and
  unavailable usage or cost stays **unknown** — never zero. Optional
  `MODEL_PRICING_FILE` rates use canonical
  provider/model keys. Cache tokens are already in prompt totals and Gemini
  thinking counts as output, so do not double-count.
- `RunWorkspaceManager` manages `~/.kerkov/workspaces/<root-engagement-id>/`
  (`WORKSPACE_DIR` overrides the root). Use its context-local helpers and path
  validation when touching artifacts from concurrent runs.
- Share one `EngagementKnowledgeBase` per tree in `<root-engagement-id>.kb.sqlite`
  beside transcripts. Pass it to agents and store `engagement_id` per row.
  `recall` searches the tree unless filtered by `engagement`. `source` matches
  substrings of tool names and titles. Keep `ArtifactKind` limited to produced
  kinds. Credentials and notes belong in the ledger.
- `ConversationEngine` indexes original tool output before normalization in
  every runtime. Sinks always receive originals. JSONL stores normalized
  results even with the KB off or ingestion failures, losing omitted data.
  When output plus metadata exceeds `KB_CLIP_THRESHOLD_BYTES`, include an
  `artifact#N` reference and elide oversized metadata. Exempt `recall`,
  `KB_CLIP_EXEMPT_TOOLS`, loaded skill pages and ledger graph/profile answers.
  `deduplicate_history_metadata` drops only metadata an intact output repeats.
- Both front ends pass `ledger=` to `LoopSession` under `KB_ENABLED`.
  `FindingsLedger` shares the KB and survives compaction. Reinject it every
  turn outside `history`. `serialize()` trims to `max_injected_bytes` by
  section priority then oldest first, retaining credentials, flags and findings
  over hosts and services. Report omissions. `ledger op=list` reads everything.
- Require `identity_error()` validation on add. `ledger_identity()` returns
  aliases so `add_ledger_entry` folds duplicates into the oldest row, retaining
  the first contributor's `engagement_id`. Deleting a sub-run preserves ledger
  rows. Never infer DNS or deployments. Follow `docs/concepts/findings-ledger.md`
  for typed connections.
- The KB and ledger are local plaintext working memory, including returned
  credentials. Storage and reinjection do not mask them. Keep files local.
- `WebInventory` exposes the ledger. Resource rows belong to the root even
  for agent writes. Roles provide context and grant no tool permissions.
- **Engagement retirement ordering** for web `/clear` and new/resume
  starts by detaching KB, ledger and workspace. Reset inventory, scripts and
  browser contexts. Cancel MCP calls, await `lab_controls.close()`, then settle
  agents and drain inventory/scripts reads. Release the claim, rotate context
  and call `engagement_store.detach()`. In `finally` drain the browser action
  and preview lock and close browsers even on cancellation. Close the detached
  KB in a nested `finally`. See `docs/concepts/web-architecture.md`.
- `core/config_manager.py` and `.env.example` document every setting, and
  `docs/reference/configuration.md` is the user-facing reference. `CredentialManager` handles API
  secrets through masked prompts, session storage, OS keyring or a protected
  fallback file — reuse the credential, private-file and subprocess-environment
  helpers, and keep provider/tool keys out of chat, logs and ordinary settings.
- Copy `config/codex.example.json` to `config/codex.json` for static Codex settings.
  OAuth state defaults to `data/providers/codex/auth.json`; the plan sign-in
  (`plan_auth.py`) shares no state, endpoint or token. Keep generated state and
  secrets out of commits.
- The web console has no user accounts: preserve loopback, host/origin/token
  checks and cleanup. OAuth tokens stay on the server; the browser receives only
  the authorize URL. See `docs/concepts/web-architecture.md` for coordination.

## Context and compaction

- `ContextCompactor` runs when `TokenTracker.total_tokens` crosses
  `COMPACTION_THRESHOLD_PCT` of `MAX_CONTEXT_TOKENS` — reactive to authoritative
  `response.usage` only. There is deliberately **no local byte/char token
  estimator**; do not add one. One compaction runs in a fixed order: evict large
  tool results, summarize the remaining narrative, then roll summaries up.
- Provenance is persisted: `Message.summary_level`, `Message.artifact_ref` and
  `Message.context_only` are threaded through `EngagementEntry` and both
  `EngagementStore` write paths, because `_check_compaction` rewrites the JSONL
  with the compacted history — an in-memory mark would be lost on `/resume`, and
  the next compaction would re-summarize summaries.
- `context_only` keeps workflow messages available to the model and hides them
  from the restored web transcript. Conversation workflows can show replies and
  tool activity live.
  Summarization and both rollup levels keep visible and hidden messages in
  separate groups (at most two outputs per pass), with separate artifact indexes.
  A workflow must neither hide visible chat nor leak into its visible summary.
- Selection fails **loudly**: a `None` return logs and warns once rather than
  passing for a no-op success. The recent window is bounded by both
  `PRESERVE_RECENT_TURNS` and `recent_bytes`, so one oversized recent
  result cannot pin it beyond eviction's reach. A `tool_use`/`tool_result` group
  is never split.
- Eviction replaces **only the output body**, cutting at `TOOL_OUTPUT_MARKER`
  (which is why `format_tool_result` renders output last): the header carries the
  tool name, status, error and metadata, which exist *only* in the conversation
  message, while the artifact holds `ToolResult.output` alone. Agent reports are
  never evicted. Artifact handles
  are carried **deterministically**, not by prompt: the summary is model text and
  the messages holding each `artifact#N` are dropped, so `build_artifact_index()`
  appends every id in the range verbatim, and rollup does the same.
- Rollup asks for a *merge*, not a further compression, and its second bounded
  pass (level-2s among themselves) is not optional: summaries are excluded from
  every compactable range, so without it level-2s accumulate until the threshold
  is crossed with nothing left to compact.
- See `docs/concepts/context-and-compaction.md` and `knowledge-base.md` there.

## Development and verification

```bash
uv sync --locked --extra dev --extra test --extra web
uv run python -m pytest tests/tools/tool_suite_test.py
uv run python -m flake8 --select=E301,E302,E303,E305,E306 src tests
uv run python -m pytest tests -n auto
```

- Full tests need the `web` extra. Update `uv.lock` only for intentional
  dependency changes.
- Name test files `*_test.py` (never `test_*.py`), functions `test_*` and classes
  `*Test`. Unittest and pytest styles both run; follow nearby style.
- Wrap async tests in `asyncio.run()`, except in `tests/web/`, where pytest manages
  the loop (`@pytest.mark.asyncio`). `asyncio.get_event_loop()` may not create one.
- Use `unittest.mock`/`AsyncMock` or pytest fixtures for external services, and
  define `_create_mock_*()` factories at module level. Use temporary paths and
  in-memory credential stores, never the real `~/.kerkov` or keyring.
- Format edited Python with `uv run black <paths>` and `uv run isort <paths>`.
  Flake8 and full pytest are CI gates; `uv run mypy src/` and
  `uv run bandit -r src/` are optional.
- No CI builds `image/Dockerfile` or runs `.github/scripts/compose-smoke-test.sh`.
  Preserve the default stack's internal ZAP API, persistent state and workspace mounts.
- Run focused tests while iterating, then the blank-line check and the full suite
  for code changes. For docs-only edits, verify referenced paths, commands and
  behavior, run `git diff --check` and skip application tests.
