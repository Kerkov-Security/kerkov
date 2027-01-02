# Web Architecture

The Django web UI is a transport and presentation layer over the existing
Kerkov runtime. It should not shell out to `kerkov`, scrape Rich output, or fork
separate tool/provider implementations.

!!! note "Shared runtime, not a parallel product"
    The web console is a thin presentation layer. It reuses the CLI's
    conversation engine, providers, tools, and approval layer rather than
    forking them, so runtime behavior stays consistent across both interfaces.

    The Agents sidebar shows live state, current tools, and completed reports.
    Agents also expose recent output, queued instructions, and individual stop
    controls. Reviewing individual agent tool calls before execution remains a
    CLI feature (see [Agent subsystem](agent-subsystem.md)).

## Browser Presentation

The console adopts the kerkov.me visual style through Django templates, local
CSS, and plain JavaScript. Its logo assets ship with the Python package. There
is no frontend framework, separate frontend service, or Node build step.
Django serves the page and static assets; Channels handles the existing
WebSocket event contract.

The workspace opens with Compliance, followed by Conversation and Assets & targets.
A summary below Operating Mode links to the inventory, where assets and targets
are grouped and selectable for details, evidence previews, and editing. Use in conversation
fills the draft without sending it. Inventory refreshes follow conversation,
tool, and agent activity. Disconnecting leaves the last snapshot readable and
disables editing.

Agents appear below Session Context in the right sidebar. Rows expand for task
summaries and iteration counts; reports open in a wider panel below the
conversation. Status updates preserve the expanded row and keyboard focus.
The panel marks active agents disconnected when the socket closes, while keeping
received reports available for inspection.

## Runtime Boundary

- `kerkov.web.console` owns Django views, templates, static assets, and
  WebSocket transport.
- `kerkov.web.runtime` owns browser-facing runtime adapters:
  - `WebKerkovSession` wires config, provider, tools, skills, agents,
    workspaces, engagement persistence, context compaction, and
    `ConversationEngine`. It also opens the engagement knowledge base, builds
    the `FindingsLedger` over it, registers `recall` and `ledger` under
    `KB_ENABLED`, and drains finished agent reports at the turn boundary so a
    detached agent's findings reach the conversation even when nothing called
    `agent_wait`. Like the CLI it registers `load_tools` last and sends only the
    visible tools. When the conversation is idle, `ConsoleConsumer` starts a turn
    for a queued message (`queue.turn`) or finished reports (`agent.turn`) under
    its own message ID, so **Stop** works.
    Its `McpManager` connects the operator's MCP servers for this
    connection only; see [MCP client](mcp-client.md#cleanup-paths).
  - `WebInventory` reads and edits assets and targets in that same ledger and
    previews linked artifacts from the root engagement's knowledge base.
    Listing is lazy; the first save can start an engagement without a provider
    call. Resource validation is shared with the CLI and ledger tool.
  - `web/runtime/mcp.py` serializes the session's `McpManager.status()` rows
    for the read-only Settings panel, the same rows `/mcp` prints in the CLI.
  - `WebOutputSink` converts `ConversationEngine` callbacks into browser
    events.
  - `WebApprovalStrategy` keeps the same approval-rules model as the CLI, but
    prompts through the browser when a human decision is required.
- `kerkov.core.conversation_engine` remains the shared orchestration loop for
  CLI, agents, and web.

Daphne runs Channels on Twisted's asyncio reactor, which needs a selector event
loop. On Windows that loop has no subprocess transport, so
`asyncio.create_subprocess_exec` raises `NotImplementedError`. When a WebSocket
connects, `ensure_subprocess_support()` (`core/process/subprocess_support.py`)
gives such a loop asyncio's subprocess transport backed by `subprocess.Popen`,
with a thread per pipe and an exit watcher. Playwright, Docker, Compose, OpenGrep,
non-PTY `exec` and other `asyncio.create_subprocess_*` callers then keep their
timeouts, cancellation and process-tree cleanup without changes. Loops that
already support subprocesses, including POSIX loops and the CLI's Proactor loop,
are left untouched.

## Event Contract

Browser events use this envelope:

```json
{
  "type": "assistant.message",
  "payload": {},
  "timestamp": "2026-07-05T19:00:00+00:00"
}
```

The console sends events up to 1 MiB as a single WebSocket message. Larger
events, including assessment histories and report exports, arrive as consecutive
`transport.chunk` envelopes. Each payload has a shared `id`, a zero-based
`index`, a total `count` and a slice of the JSON string in `data`. The browser
joins the slices on that socket before dispatching the original event. An
interrupted sequence is discarded. Incoming requests and their limits are unchanged.

Initial event families:

- `session.ready`, `session.cleared`
- `update.available` carries a plain-text upgrade notice for interactive
  installs with [release checks](../security/data-handling.md#other-outbound-traffic) enabled.
- `workspace.ready`
- `turn.start`, `turn.end`
- `status.start`, `status.end`
- `assistant.message`
- `assistant.stream.start`, `assistant.stream.delta`, `assistant.stream.end`
- `tool.start` carries `display`: the call's `label`, the `kind` a group counts it
  as with `singular` and `plural` wording, a hashed `item` when distinct files are
  counted, and `folds`
- `tool.result` adds `note` (such as `exit 1`), `nonzero_exit`, `error_line` and,
  when measured, `elapsed_seconds`, which excludes the wait for approval
- `agent.updated`, `agents.reset`
- `agent.output`, `agent.message_sent`, `agent.stopped`, `agent.control_error`
- `inventory.snapshot`, `inventory.saved`, `inventory.evidence`, `inventory.profile`, `inventory.profile_evidence`, `inventory.error`
- `mcp.status`, `mcp.error`, `mcp.result` (the outcome of a `/mcp` command;
  `view` is `status` or `list` when the browser should draw the reply from the
  status it carries, otherwise `message`)
- `local_browser.result` (the outcome of a `/browser` command: `title`, `detail`
  and `failed`)
- `approval.request`, `approval.auto`
- `token.usage` includes the main conversation's `context_tokens` (nullable),
  `session_tokens` and `complete` flag. The `token_usage` field of
  `engagement.resumed` carries the same three fields. When a call reports usage,
  `token.usage` also includes per-call counts and cache details. A drop in cache
  reads can trigger `token.cache_miss`.
- `mode.info`, `mode.changed`
- `provider.error` (Kerkov's description of a failed provider call: the HTTP
  status and an operator hint, or the next step for a Codex access refusal,
  never the provider's response text). Compaction warnings and agent failure
  reports use the same local description for provider errors.
- `provider.catalog`, `provider.models`, `provider.changed`, `provider.selection_error`
- `provider.settings`, `provider.tested`, `provider.configured`, `provider.default_saved`
- `provider.login_ready`, `provider.login_waiting`, `provider.login_committing`
- `log.info`, `log.warning`, `log.error`
- `error`

Browser-to-server messages currently include:

- `user.message`
- `user.message.stop`
- `approval.response`
- `settings.approval` (the approval picker; bypasses the message lock so it
  applies mid-run, and is refused while an engagement is opening)
- `agent.inspect`, `agent.message`, `agent.stop`
- `inventory.list`, `inventory.save`, `inventory.evidence`, `inventory.profile`, `inventory.profile_evidence`
- `vulnhub.search` and `vulnhub.details` read public metadata from
  `www.vulnhub.com`. Each connection caches up to 32 release details in memory.
  Replies use `vulnhub.results`, `vulnhub.machine` or `vulnhub.error`.
- `vulhub.search` filters the Vulhub container lab index on the Kerkov server.
  Each search word must appear in the lab's name, application, path, CVE IDs
  or tags. Each connection caches GitHub's `environments.toml` for 15 minutes.
  If a refresh fails, the server uses the last valid index and waits a minute
  before retrying on a new request. Searches keep query text on the server.
  Replies use `vulhub.results` or `vulhub.error`.
  Both catalogs echo valid request IDs, allow one pending lookup per source
  and cancel pending work on disconnect. Reads bypass the turn lock and stay
  outside the engagement transcript.
- `lab.setup` accepts a catalog entry shown on this connection and reports
  `lab.progress` until `lab.done` or `lab.error`. A matching `lab.cancel`
  cancels setup. Inventory, machine ID and ownership are saved atomically.
  Failed registration unwinds only the new setup.
- `lab.start`, `lab.stop`, `lab.remove`, `lab.connect` and `lab.disconnect`
  check the engagement, row revision and runtime ID. Only managed labs
  receive controls. Mutations share the turn lock and use the same
  `ManagedLabs` service as the terminal. Removal verifies ownership and
  records VM files and adapter identity before unregistering the guest.
  A retry can refresh the file records only while VirtualBox still confirms
  the registered VM's ownership. After unregistration the records are fixed.
- `lab.status` returns power and connection details separately. A private
  route or session-owned TCP forward means `configured`. Status never
  probes guest services. Inconclusive refreshes leave existing forwards open.
  Active endpoints and the forwarding limit enter chat as transient context.
- `mcp.status` (read-only server status from memory; bypasses the message lock)
- `provider.catalog`, `provider.models`, `provider.switch`
- `provider.settings`, `provider.test`, `provider.configure`, `provider.default`
- `provider.login`, `provider.login_cancel`

Server acknowledgements include:

- `user.message.accepted` (includes server-classified `stoppable` and
  `typed_command`), `user.message.rejected`, `user.message.complete`.
  Only local commands are unstoppable, except `/browser local`, which waits for the
  operator and can be stopped. Every event a local command emits in
  answer carries `reply_to` with that command's `message_id`. The browser draws
  the `settings.*`, `mode.*`, `mcp.result`, `local_browser.result` and `error` events whose `reply_to`
  matches a command typed in the composer as a reply card. Events without it,
  such as a picker change made while a slow command is still running, stay
  activity.
- `user.message.stopping`, `user.message.stop_rejected`
- `approval.resolved`, `approval.rejected`
- `approval.cancelled`

When `STREAM_OUTPUT` is enabled, each provider completion has a unique
`stream_id`. `assistant.stream.start` opens it, `assistant.stream.delta` carries
incremental `text`, and `assistant.stream.end` closes the delta phase. No empty
message is rendered for a stream without text. A successful `assistant.message`
carries the same ID and replaces the preview with authoritative completed text,
including tool-call narration; it never appends a duplicate. A provider without
deltas still produces one message. Non-streaming messages omit the ID.

An unfinalized preview is marked partial at turn end or disconnect. Stop uses
the shared engine's partial-message persistence. Failed provider requests and
disconnects leave visible previews without promising durable history. The
browser ignores deltas after stream end and responses for retired stream IDs.
Deltas stay plain text. Every `assistant.message` also carries `html`, the
completed text rendered on the server by `markdown-it-py` (CommonMark plus
tables and strikethrough, single newlines kept as line breaks), and the browser
swaps it in when the message completes. Resumed history rows for assistant
messages carry the same field, and its length counts toward the history page
budget; a row whose rendering would not fit even an empty page is sent as
plain text instead, so pagination always advances. Resumed tool rows carry
`status` (`succeeded`, `failed`, `denied`, `denied_by_rule`, `interrupted`,
`skipped`, or `unknown` for resume's missing-result notice), `tool_name` when it is
known, and the `display`, `note`, `nonzero_exit` and `error_line` fields of live
calls. When the calling assistant turn was saved, they also carry `params` as JSON
text, cut at 4,000 characters with `params_truncated` set. These fields count
toward the page budget. Run times are not saved, so resumed rows omit them.

`activity.js` keeps one row per call. It creates the row on `tool.start` and settles it
on the result, a denial, an engine log line for an interrupted or unknown tool,
`turn.end` or a lost connection. Consecutive successful calls fold into one group;
`core/tool_call_display.py` owns the wording and which tools fold, so the browser
only counts. Trimming removes the oldest live calls past 200 and shows how many
are hidden. It skips saved rows, which belong to the restored transcript. Model
text is partly
attacker-influenced through prompt injection, and the page also hosts the
approval tray, so the renderer escapes raw HTML, links only URLs that pass
`markdown-it`'s scheme check (no `javascript:`, `vbscript:`, `file:` or
`data:`), opens links in a new tab with `rel="noopener noreferrer"`, and does
not render images, which the browser would fetch unprompted. The browser uses
`innerHTML` only when a payload carries `html`; client-authored notices, user
messages, tool output and activity stay `textContent`.

`user.message.stop` carries the active `message_id`. The consumer reserves a
fresh interrupt handle before scheduling each message, so an early Stop cannot
miss the turn or cancel a later one. Stale IDs and commands such as `/mode` and
`/clear` are rejected. A matching request emits `user.message.stopping` and
settles pending approvals with `approval.cancelled`. The shared engine ends the
turn, records interrupted and skipped tool results, and awaits cancellation
cleanup before `user.message.complete` includes `stopped: true`. Only then can
the next message run. Each turn has a new handle, leaving the session, detached
agents, and previously started background processes available. Provider metadata
lookups and context compaction also honor Stop; disconnect retains its separate
session-wide teardown behavior.

A `user.message` that arrives during a turn joins the session's `MessageQueue`
and is acknowledged with `user.message.queued`. `queue.updated` carries the
whole list after each change, with previews instead of full text. The console
shows an inline copy immediately, matching the submission ID to the entry ID
on acknowledgement. Only delivery adds a message to saved history.
`queue.action` names an entry and `top`, `resume`, `edit` or `remove`.
`resume` releases a held queue only while idle and if the first ID still
matches. The server still understands `send_now` for older clients.
`edit` returns the full text in `queue.edited`. An action on an entry that
has left the queue gets
`queue.rejected` and changes nothing. The engine reports a message it reads
mid-turn as `user.message.delivered`. See
[Queued messages](conversation-loop.md#queued-messages) for the delivery rules.

`ConsoleConsumer._start_next_turn` is the only place that starts a turn the
browser did not ask for. It takes a queued message before it claims agent
reports, and a turn on a message delivers the reports too, so the two cannot
start a turn each. As soon as the socket disconnects, the consumer discards
the queue and stops starting turns, including for agents that finish during
cleanup. A queued turn waits for the session lock instead of being
refused, because its message has already left the queue. Stop and failed turns
hold the queue. `_retire_engagement()` drops every entry unless the caller names
the ones to drop: a direct `/clear` names those queued before it, and a queued
`/clear` names none.

`compliance.run` uses the same admission, interrupt, approval and engine lifecycle
as a conversation turn. `web/runtime/compliance.py` binds the session to the
front-end-neutral `ComplianceRun` described in [workflows](workflows.md).
For cache-verified community assessments and pinned role operations, the web
runtime submits the selected arguments through `ConversationEngine.execute_tool_call`
with `ComplianceRun` as the approval strategy. Each browser request authorizes
only its selected stage. The scan, check-mode run, apply and verification keep
their individual approvals. An attempted apply can make partial changes, so a
failed playbook still gets one verification attempt unless blocked or stopped.
As with project preparation, these operations use the workflow record and
artifacts directly without generating a model turn, transcript or KB entry.
Other model-driven runs include the objective as a transient prompt. The server wraps
its output in `compliance.event`. Assessment, preview and apply use Conversation
for live output and approvals. Preview and remediation cards use the saved
Ansible recap for task names and counts, with links to evidence in Compliance.
Apply submits the exact saved preview ID and request settings.
`user.message.stop` stops it using the same message ID. Saved `context_only`
messages remain in provider context but are excluded from visible chat, including
after compaction and resume. See [context and compaction](context-and-compaction.md).

`compliance.project.prepare` uses the same engagement admission checks, session
lock, message ID and Stop handling as `compliance.run`. After URL validation
and dependency review, the browser sends the selected commit for download or
refresh. The runtime executes one `compliance_profile` call through the shared
approval strategy and tool executor. It emits activity through
`compliance.event` and bypasses the model turn, transcript and knowledge base.

Local datastream inspection, saved control reviews and report exports share a
single read slot per connection. Inspection computes the digest and reads the
default checklist's profile metadata without SSH or a model turn. Control
reviews and exports verify each evidence file against its saved SHA-256 and reuse
parsed evidence for up to two reports. Approval responses and Stop remain
available while reads are processed. A response from a retired engagement is
discarded.

On load, missing tool results receive synthesized outcomes that explicitly say
execution is unknown. This repairs interrupted tool batches for provider replay
without rerunning tools or changing the original transcript on disk. Existing
results are preserved; a missing result does not establish that execution failed.

Provider selection requests carry a `request_id`. `provider.catalog` returns
supported providers with canonical IDs, display labels, and configured flags,
plus the active provider and model. It never returns credentials.
`provider.models` takes a canonical `provider` ID and returns its model IDs and
the suggested `selected_model`. If a configured custom endpoint's catalog
request fails, the response includes a safe `warning` and the configured model.
The active model stays selected if it uses that same endpoint. The next switch
can check the model directly without repeating the failed catalog request.
Refreshing the list retries the catalog. `provider.switch` takes `provider`
and `model`. Success emits `provider.changed` with the active selection and
provider metadata.
Failures emit `provider.selection_error` with `request_id`, `operation`, and a
safe display message. The browser ignores replies to superseded requests.

`WebProviders` owns this flow in the runtime adapter. It builds a detached
candidate from session configuration and existing credentials, checks model
membership and connectivity, and resolves context limits before committing the
selection. Switching holds the session lock and is refused during parent turns
or active agents. It preserves the engagement, inventory, and usage; oversized
history is summarized with the old provider before a smaller model is installed.
Codex candidates share the session's token manager for that sign-in, with serialized token
refresh, so catalog requests do not leave the active provider with stale auth.
Provider requests run in bounded background tasks so catalogs and validation
cannot block approval responses. Blocking provider work uses a separate pool
with four slots shared across sessions. A timed-out or cancelled request retains
its slot until the worker exits; additional work receives a retryable busy error
when all slots are occupied. The consumer reserves turn admission as soon
as a switch or settings mutation is scheduled and cancels pending provider tasks
on disconnect; late validation results cannot change a closed session.

Manage providers uses the same correlated request/error contract:

- `provider.settings` returns provider configuration flags, authentication kinds,
  safe endpoint metadata, and startup defaults. It never returns secret values.
- `provider.test` validates a detached candidate with an optional submitted
  `api_key` or Ollama `base_url`, returning models without saving or switching.
  A custom endpoint also requires `base_url` and `model` and accepts an optional
  `context_tokens`; its check sends one minimal completion and returns the
  settled context window. Its key is resolved for the submitted URL's origin.
- `provider.configure` validates the same fields, then commits them with the
  requested `persist` preference and emits `provider.configured`. The active
  provider stays installed until a separate switch.
- `provider.default` validates a provider/model pair and writes both startup
  settings atomically, then emits `provider.default_saved`. It requires the
  validated key, Ollama endpoint or custom endpoint URL to match the setup
  available to a future session; temporary or overridden setup is rejected
  before writing defaults.

`provider.login` reserves its request ID before scheduling the shared
`CodexLoginFlow`. Its listener wait and token exchange leave chat, engagement
selection and inventory available. After binding the configured local callback
listener, it emits `provider.login_ready` with the authorization URL. The browser
opens that link in a separate tab. `provider.login_cancel` carries the original
request ID and only cancels that connection's matching login, including before
its task starts. Cancellation, disconnect and the five-minute timeout drain the
callback worker and release its listener. Invalid callback states cannot consume
a login.

Token exchange does not persist credentials. Installation acquires the session
lock, rechecks cancellation, configuration and agent activity, and emits
`provider.login_committing`; only this commit phase blocks other mutations.
Once saving starts, interactive cancellation is refused; disconnect still drains
the admitted write and suppresses success. A successful save emits
`provider.configured`. Neither tokens nor the PKCE verifier reach the browser.
CLI and web share URL validation, PKCE, exchange and installation. Managers for
the same normalized state-file path share a refresh/install lock and reload saved
authentication before use, so another tab cannot restore an old account or reuse
a rotated refresh token. A manager for another path is never reused.

With `sign_in: "plan"`, `provider.login` runs `ChatGPTPlanLoginFlow` instead,
through the same listener, lock and events. The two sign-ins keep separate state
files and token managers, and a session never gives one's manager to the other.
A sign-out in another session holds here too: the removed sign-in cannot be chosen
or renewed, and a login that finished before the sign-out is not saved after it.
A completed login selects its sign-in as `codex_sign_in`, for this session and in
the user settings; `provider.configure` with `sign_in` selects one that is already
signed in. Saving Codex as the default is refused while new sessions would start
with the other sign-in. The `label` of a Codex default names the sign-in new
sessions start with, which can differ from this session's. A plan provider reports its API URL as `endpoint` and sets
`chatgpt_plan`, so the picker can tell the two apart.

Callback binding defaults to loopback. An explicit `0.0.0.0` bind supports the
Compose container's callback port, published on host `127.0.0.1:1455`; arbitrary
non-loopback addresses and hostnames are rejected. Keep that host port local.

Credential commits use the shared credential manager; settings use the private
user settings file. Validation runs in worker tasks without persistence. Custom OpenRouter endpoints
use a catalog-only startup check; explicit model selection and setup use the
one-token completion probe. The
final bounded credential read/write runs in the shared worker pool under the
session lock, so other sockets stay responsive. Once a commit has started,
cancellation drains it before releasing the lock; an OS write already in progress
cannot be rolled back. Disconnect clears session credentials again after the
worker exits and suppresses success responses. Settings metadata reloads saved
defaults on each request without changing the active provider. Environment
settings retain precedence over saved startup defaults. Codex supports stored
authentication and browser sign-in without terminal input.

Inventory requests carry a `request_id`. Saves and evidence requests also carry
the `context_id` from the current snapshot, so a request from a previous
conversation cannot operate on the new engagement. A snapshot contains
`context_id`, `engagement_id`, `available`, `detail`, and `entries`. Each entry
identifies its ledger row and role and contains the validated resource and
record metadata. Disabled or unavailable knowledge bases return an unavailable
snapshot.

`inventory.save` takes `section` (`assets` or `targets`), `resource` (`kind`,
`value`, optional `name`), and `entry_id` (null for an add). Edits can include
`expected_updated_at` to detect a stale record. A successful save emits
`inventory.saved` followed by `inventory.snapshot`. Edits replace the resource
fields, so omitting the name clears it. Changing a resource's identity drops
its previous evidence link; merging into an existing resource retains the
destination's evidence.

`inventory.evidence` takes the selected `entry_id` and previews only its linked
artifact, bounded to 32,000 characters. It does not search for inferred
associations or open arbitrary files. Failures use `inventory.error` with
`operation`, `detail`, `request_id`, and `context_id`.

`inventory.profile` accepts the selected resource `entry_id` with the current
`context_id` and a correlated `request_id`. The shared
`FindingsLedger.profile()` projects only resource, host, service, finding and
connection sections into combined roles, address-linked facts, graph links and
current-record activity. Credential/flag sections and artifact bodies are never
read for this projection. Sections are bounded, with counts and truncation flags.

`inventory.profile_evidence` additionally accepts `artifact_id`. The runtime
checks that the artifact is linked to a displayed record or connection in the
selected profile both before and after reading it. It returns at most 32,000
characters of plain text. Context retirement and disconnect suppress late reads;
the browser also correlates resource IDs and request IDs, discards superseded
replies, and clears profile state when engagements change. These are read-only
operations and remain available during a main conversation turn.

`agent.updated` contains an `agent` snapshot with `id`, `agent_run_id`, `name`,
`task` (the supervisor's task summary), `profile`, `state`, `cancel_requested`,
`current_tool`, `iteration`, `max_iterations`, and an optional `report` (`status`,
`findings`, `next_steps`, `tokens_used`). The web session subscribes to its
supervisor and emits only changed snapshots; raw agent history, tool arguments,
and buffered output are not included. Reading a report in the browser leaves
normal model delivery unchanged.

`WebAgents` handles `agent.inspect`, `agent.message`, and `agent.stop` with a
correlated `request_id`, `agent_id`, and `agent_run_id`. The run ID prevents a
stale control from targeting a reused agent ID after a reset. Inspection returns
bounded plain text from user, assistant, and tool messages, plus recent activity;
system prompts and raw provider blocks are omitted. Only the open output panel
polls. Messages enter the existing bounded inbox path and are consumed at the
next iteration boundary; acknowledgements mean queued, not delivered. Replayed
mutation request IDs are rejected. Stop uses the supervisor's graceful
cancellation and preserves report delivery. Controls remain available during a
master turn; stop tasks run separately so approval responses remain responsive.
Retirement and disconnect invalidate controls and discard late responses.

Clearing a conversation first awaits `lab_controls.close()`
to finish setup cleanup and close session forwards. It then settles the old agents, discards
pending reports, and replaces the supervisor and its delegate/wait tools before
emitting `agents.reset`. The lifetime spawn budget is retained. Retired
supervisors cannot publish updates into the new conversation. Disconnecting
unsubscribes the browser before cancelling its agents.

The reset also detaches the old knowledge base and emits an empty inventory
snapshot with a new `context_id`. Existing records remain persisted in the old
engagement. Asset and target roles are bookkeeping; tool approval rules continue
to govern execution.

## Security Boundary

The current web console is a single-operator, loopback-only development UI. It
has no user authentication and must not be bound to a LAN interface or exposed
through a reverse proxy. The ASGI stack requires the WebSocket `Origin` scheme,
host, and port to match the endpoint exactly, then applies the allowed-hosts
check. The dashboard supplies a random per-process access token in a host-only,
HttpOnly, SameSite cookie before a consumer creates the tool-capable runtime.
Keeping the token out of the WebSocket URL also keeps it out of Daphne access
logs. These controls reduce cross-site localhost attacks; they are not a
substitute for authentication in a hosted deployment.

Web settings are loaded from `.env`. Each WebSocket owns a credential manager
with a private session store, sharing only environment inputs and the persistent
backend. It can reuse credentials saved by the CLI in the OS keyring or headless
local-file fallback. Temporary credentials never cross browser connections and
are discarded on disconnect. Manage providers accepts secrets only in
access-controlled local WebSocket messages, clears password inputs on
close/disconnect or successful saving,
and never includes keys in results or browser storage. Candidate validation
errors are sanitized before reaching logs or browser events.

- `KERKOV_WEB_DEBUG` defaults to `0`; the local runserver still serves bundled
  static assets.
- `KERKOV_WEB_ALLOWED_HOSTS` defaults to loopback hosts and rejects any
  non-loopback value.
- `KERKOV_WEB_SECRET_KEY` and `KERKOV_WEB_ACCESS_TOKEN` default to random
  process-local values. A configured access token must contain only ASCII
  characters.

Each WebSocket owns its own process registry and supervisor. Disconnecting the
socket cancels its in-flight request, pending approvals, and owned subprocesses.
Independent tabs do not share conversation or process state.

The repo-local `data/` tree stores runtime artifacts, not general application
secrets. Provider and search keys belong in the selected credential store.
Environment variables remain a compatibility input for CI and unattended
deployments.

`WebBrowser` injects the existing Playwright-backed `browser` tool with a private
registry per WebSocket. The master and its agents share that tool. An async lock
serializes browser actions and preview capture, preserving the inherited
`execute()` validation wrapper. The main conversation uses `WebApprovalStrategy`;
custom agents whose profiles allow `browser` use `WhitelistAutoApproval`, so
their browser actions do not prompt the operator. No built-in profile includes
`browser`. Web launches are headless with a 1920 × 1080 maximum viewport.

The Browser tab sends `browser.preview` and `browser.action` requests while
visible, correlated by request ID and a rotating context token. The response contains session names,
URL/title, a viewport JPEG capped at 1 MiB, and the latest agent-requested snapshot
capped at 50,000 characters. Preview capture does not execute page JavaScript or
replace the agent's element refs. `browser.changed` invalidates the preview after
tool actions; it is not a continuous video stream. There is at most one browser
request task per connection. Preview requests time out after five seconds; operator
actions after forty seconds, including their refreshed preview. A failure or
expired deadline answers the request with `browser.error`; a failed start carries
the first line of the tool's launch error. The panel keeps action errors in an
alert after its follow-up refresh and reports its own timeout if no reply arrives
within 45 seconds. Approval responses and Stop remain responsive. Target text uses `textContent`; only inline
JPEG data reaches the preview image, and target pages are never embedded as iframes.

`browser.action` requires the current context token and validates a bounded,
explicit action schema. The adapter handles operator control under the same lock
as tool calls. It reuses the existing browser tool for start, navigation, keys,
and close; pointer and keyboard input go through Playwright. Coordinate inputs
are normalized to the displayed viewport and require the latest frame token.
Manual changes clear cached snapshots and agent element refs. Agent changes
invalidate old frame tokens. The UI queues rapid typing and discards queued
input on errors, retirement, or disconnect. Operator actions do not enter the
conversation or tool-approval flow. The connection holds a single controlled
session ID; mutating tool calls against that session (including close-all) fail
until the operator returns control. Read-only inspection remains available.

An operator can start a fresh session or choose a named persistent Chromium
profile. The base browser tool exposes a profile-path hook whose default is
`None`, preserving fresh CLI and agent launches. The web tool uses the hook only
for an explicit persistent start from the panel. Profiles live under
`~/.kerkov/browser/profiles/`, outside engagement transcripts; the private-file
helper protects their directories. An OS file lock leases each profile through
browser cleanup, preventing concurrent opens across connections and processes.
Failed or cancelled starts release the lease after resource cleanup. Fresh
sessions never read or write these profiles.

A busy preview response carries `busy: true`. The client retains the last page
and waits for `browser.changed` before retrying, avoiding a request loop while an
action owns the lock. Other temporary errors and timeouts retain the last preview
with a status message. Session closure and context changes clear it.

Engagement retirement cancels in-flight MCP calls but keeps MCP connections. It
disconnects the local browser, whose tabs were shared for the old engagement. If
its server does not shut down cleanly, the `/clear` or resume still completes and
a `log.warning` follows.
It emits `browser.reset` before settling agents, drains the
preview/action lock, and closes all browser resources before opening the next
engagement. Cleanup runs even if agent reset fails or is cancelled, and the old
knowledge base is closed even if browser cleanup fails. Late previews from the
old context are discarded. Disconnect cancels the preview and main turn, settles
agents, and awaits browser cleanup. Existing sessions survive Stop but are never
restored from engagement persistence. Persistent profile data survives cleanup
and is reused only when the operator explicitly opens that profile again.

## Scaling Notes

Keep new web features attached to runtime adapters rather than the Channels
consumer. A future database-backed Django product can add users, engagements,
reports, and audit logs without changing the core LLM/tool loop. A future
multi-client session can replace the in-memory `WebEventBus` with a channel
group or durable event stream while preserving the event contract.
