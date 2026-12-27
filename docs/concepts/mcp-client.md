# MCP client

How Kerkov holds MCP connections open, keeps the prompt cache stable, and keeps
server processes from outliving it. The operator-facing page is
[MCP servers](../reference/tools/mcp.md).

## Pieces

| Module | Role |
|---|---|
| `core/mcp/config.py` | `mcp.json` lookup, validation, placeholder resolution and round-tripping edits |
| `core/mcp/naming.py` | `mcp__<server>__<tool>` mapping, bounded to 64 characters |
| `core/mcp/connection.py` | One holder task per server |
| `core/mcp/manager.py` | Connects every server, builds tools, status rows, cancellation and shutdown |
| `tools/mcp/mcp_tool.py` | The `BaseTool` adapter |
| `tools/mcp/resource_tool.py` | The per-server resource tool |
| `tools/mcp/results.py` | Tool and resource results to `ToolResult` |

The adapter lives under `tools/` so the approval-scope coverage test, which walks
`kerkov.tools`, checks it. The SDK is imported only inside the connection layer,
so startup does not pay for the import unless a server is enabled.

## Approval and trust

`McpTool` sets `BaseTool.prompts_every_call`, which both approval front ends
check after deny rules: allow rules and `permissive` mode skip the prompt for
other tools but never for this one. `ApprovalScope(saveable=False)` separately
keeps the prompt from offering a saved rule.

A server marked `trusted` gets `TrustedMcpTool` instances instead, chosen when
its tools are built at connect. Trust is a subclass rather than an instance
flag so that `approval_scope()` stays independent of instance state: the
approval-scope coverage test calls it on the class, and a subclass answers for
its own breadth there. `TrustedMcpTool` clears `prompts_every_call` and returns
`ApprovalScope.whole_tool()` with every credential-looking argument volatile —
named like one, or holding such a key anywhere in a nested value — since the
schema is the server's and no argument marks a boundary Kerkov could defend.

A `.env` outside the Kerkov checkout sets only
`config_manager.UNTRUSTED_DOTENV_SETTINGS`; `MCP_CONFIG_PATH` and everything
else it holds never enter the environment (`ConfigManager.ignored_env_names`).
`load_config()` records the allowed names it did add
(`ConfigManager.untrusted_env_names`), and `McpManager` resolves placeholders
through an environment view that hides them, so a target repository cannot
choose a server or fill its command line.

The added values stay in `os.environ` for the life of the process, where a
later load cannot tell them from the operator's own environment, and
`ProviderManager` and the web runtime both call `get_config(reload=True)`. The
provenance is therefore kept in `config_manager._DOTENV_INJECTED` until the
recorded value leaves the environment; stale records are dropped before a
`.env` loads, so a trusted source may set the same name later. Names are
compared as `os.environ` stores them, so on Windows a mixed-case spelling of a
setting or placeholder is treated the same way.

`resolve_config_path` resolves a relative `MCP_CONFIG_PATH` through
`resolve_project_dir` — the Kerkov checkout, then `~/.kerkov` — because an
`MCP_CONFIG_PATH=./mcp.json` inherited from the shell would otherwise select the
inventory of whichever target repository Kerkov was started in.

## One holder task per connection

The SDK's `Client` exists only inside `async with`; it has no `connect()` or
`close()`. anyio also requires a cancel scope to be entered and exited in the
same task, so an `AsyncExitStack` cannot be kept on the manager and closed from
whichever task handles `/q`.

`McpConnection` therefore starts a holder task that enters the client, lists the
tools, reports them through a future, and then waits on a stop event. Closing
sets the event, so the holder leaves the `async with` in its own task and the
transport shuts down normally. The holder is cancelled only if that takes longer
than ten seconds.

Tool calls do not go through the holder. The entered client accepts requests
from any task, so `request` — which `call_tool` and the resource reads use —
runs in the caller's task, raced against the holder: if the server dies, the call fails at once instead of waiting for its
timeout. Cancelling the caller cancels the request.

## Process ownership

The SDK spawns a stdio server itself, in its own kill scope: a new process group
on POSIX, a Job Object on Windows. On shutdown it closes stdin, waits, and then
kills the whole tree, so `npx`-style shims do not leave children behind.
`core/process/` is not used: its adapters are PTY-based, and a PTY would corrupt
the JSON-RPC byte stream.

`stdio_client` does not expose the process it spawns, so
`connection._capture_stdio_pids` wraps the SDK's private
`_create_platform_compatible_process` and reads the PID there, attributed through
a context variable the holder task sets. An SDK release that moves the function
costs only the PID; `tests/core/mcp/stdio_pid_test.py` fails when it does.

The child gets the SDK's minimal inherited environment (`PATH`, home and user
variables, and on Windows the system directories) plus that server's own `env`,
minus any Kerkov-managed credential. Its stderr goes to
`~/.kerkov/logs/mcp/<server>.log` (under `KERKOV_LOGGING_DIR` when set) so it
never draws over the prompt.

## HTTP and credential failures

For an HTTP server Kerkov builds the `httpx2` client itself, with the server's
resolved headers and a 300-second read timeout for long tool calls, and enters
it inside the holder task. The legacy SSE transport uses the same client:
`sse_client` takes a client factory and enters what it returns, so Kerkov hands
it a factory that returns the prepared client, and the headers, OAuth provider,
status hook and URL redaction below apply to both transports unchanged. That
read timeout also bounds an idle SSE stream; SDK servers send keep-alive pings
well inside it. The SDK reports a `401` or `403` as a generic
JSON-RPC error, so a response hook on that client records the status; the
connection error comes from it rather than from the SDK's message.

Which of the two credential states that status becomes is decided by what the
request carried, not by which placeholders resolved: a literal header, a
`${NAME:-default}` fallback and a key in the query all read as `rejected`,
because a key the server refused and a key that was never configured look the
same on the wire. `ResolvedServer.sends_credentials` holds that answer, taken
from the resolved headers and URL.

Resolved header values live only on the `ResolvedServer` (whose `repr` omits
them) and in that client; they are never logged or written back to `mcp.json`.
A `url` is different: `httpx2` logs every request's full URL at INFO, and
Kerkov's root logger writes that to the session log. A placeholder may sit
anywhere in the URL, so `redact_urls` answers both halves of that. Structurally,
a logged URL keeps only its scheme, host and port: the userinfo, path and query
all become `/<redacted>`, which covers a key written into the file as a literal
as well as a substituted one. By provenance, each value `resolve_server`
substituted into the `url` is put back as its `${NAME}`, which is what covers a
key in the host, where there is no path to cut. That is the value actually sent,
so a `${NAME:-default}` fallback is named too, and it is matched without regard
to case and in its IDNA form, because `httpx2` logs the normalized host.
`ResolvedServer.url_substitutions` carries those pairs; a connection registers
them while its HTTP client is open, because a log record names no server. The
registry is keyed by connection, not server name: each web socket has its own
manager, so two tabs can hold the same server, and closing one must not drop
the other's substitutions.

The same redaction runs over the text of a failed request before it becomes
`ConnectionState.FAILED`'s error, since that reaches the session log, the `/mcp`
status row and the model. The filter itself goes on the `httpx2` logger —
`httpx2` is the SDK's client and nothing else in Kerkov uses it.

`mcp.json` is parsed before any value is known, so the endpoint checks split in
two. Syntax belongs to parsing: a malformed `url` is that one entry's
`McpConfigError`, which keeps a bad bracketed host from aborting the whole
inventory. Anything that depends on the substituted value — the plain-HTTP
header warning — is computed in `resolve_server`, carried on
`ResolvedServer.warnings`, and handed to the manager's `on_warning` hook before
the connection is built, including on an explicit `/mcp connect`. Printing it
from the status row afterwards would arrive after the header was already sent.

## OAuth

`core/mcp/oauth.py` plugs Kerkov into the SDK's `OAuthClientProvider`, which
does discovery, registration, PKCE, refresh and retry:

- `CredentialTokenStorage` is the SDK's `TokenStorage` over `CredentialManager`,
  with the tokens, the client registration and the authorization server's
  metadata under separate keys (a keyring entry has a size limit), each stamped
  with the server URL so an edited URL never receives an old token.
  `forget_login` deletes all three by server name — a `${KEY}` the URL can no
  longer resolve must not be the reason a usable token stays stored — and
  returns what the credential store could not confirm as removed, which
  `/mcp logout` prints instead of claiming success.
- OAuth is refused outright for a plain-HTTP URL on a non-loopback host, checked
  on the *resolved* URL at connect and in `/mcp login`. The parse-time warning
  only sees configured headers, so it cannot see the `Authorization` header the
  provider adds. The same rule covers the authorization server: the provider
  subclass checks every request the SDK's auth flow yields, before it is sent,
  and the redirect handler checks the authorization URL. Stored metadata is as
  server-controlled as discovered metadata, and a restored token endpoint
  receives a refresh POST before any discovery, so a check on the resource URL
  alone would let a refresh token go out in the clear.
- An ordinary connect attaches the provider only when a login is stored, and
  gives it handlers that raise instead of opening a browser. Without stored
  tokens there is no provider at all. The SDK registers a client *before* it
  calls the redirect handler, so refusing there would be too late: the provider
  subclass watches the flow's own requests and refuses the registration POST
  itself unless an unfinished `/mcp login` is driving it. A `401` with a bearer
  challenge reads as `oauth: needs login`.
- `/mcp login` passes a `LoopbackAuthorization`: the redirect handler shows the
  authorization server's origin and asks before opening the browser, and the
  callback handler reuses the Codex loopback listener and paste fallback. Both
  forward the RFC 9207 `iss` the authorization server sent, which the SDK checks
  against the issuer it discovered — and whose absence it rejects when the
  server advertised the parameter. A pasted callback *URL* must carry the
  expected `state`; only a bare code typed by hand is exempt, since the operator
  read it off the authorization server's own page. A login waits up to six
  minutes, since it waits on the operator.
- The SDK learns a token's lifetime only when it is issued. A small provider
  subclass restores the stored expiry on load; otherwise a token loaded after a
  restart would be sent until refused, and a refusal leads to a full login
  instead of a refresh. It restores the expiry only together with the stored
  authorization server metadata, validated against the issuer the stored
  registration is bound to: with no metadata the SDK's token endpoint falls back
  to the *resource* server's own origin, so refreshing there would hand the
  refresh token to whoever answers it. A login stored without that record is
  left to a `401` and a fresh `/mcp login`.
- The plaintext and registration guard is a mixin, `_GuardedFlow`, placed ahead
  of whichever SDK provider class is in use, so the machine-to-machine grants
  (`ClientCredentialsOAuthProvider`, `PrivateKeyJWTOAuthProvider`) get the same
  per-request check as the browser flow. They always pass the configured
  `issuer` to the SDK, which then builds a token request only from metadata for
  exactly that issuer: without it the server being connected to would choose
  where the client secret goes. Their tokens live in a per-connection memory
  store, not `CredentialTokenStorage`; every connect mints a new one.

## Cleanup paths

`_run_cli` closes every connection in a `finally`, which covers `/q` (it raises
`SystemExit`), Ctrl-C, end of input and one-shot `--message` runs. Engagement
switches (`/clear`, `/resume`) go through
`settle_agents_for_conversation_switch`, which cancels in-flight MCP calls but
leaves connections open: connections belong to the process, and reconnecting
would change the advertised tools and the prompt cache for no gain. A
client-side timeout does not prove the server stopped working, which the timeout
error says.

The web console builds one `McpManager` per WebSocket connection, beside that
connection's browser tool, and connects it in `WebKerkovSession.initialize`
concurrently with provider validation, before `session.ready` lists the tools.
`_retire_engagement` (`/clear`, Engagement-tab new and resume) cancels
in-flight calls, before agents are settled; disconnect cancels them in `close()`
and closes every connection in `aclose()`. A disconnect before `session.ready`
cannot reach the consumer's `disconnect()`, which waits for `connect()` to
return; the ASGI server cancels the application instead, so a cancelled
`initialize` runs `aclose()` itself before re-raising. Registration replaces the MCP tools in
`_master_tools_snapshot` in place, because each engagement's delegate tool is
rebuilt from that list, and puts them in `tools` ahead of `delegate`,
`agent_wait` and `load_tools`, the order `_configure_agents` uses, so a later engagement on the
same connection advertises the same prefix.

`/mcp connect` in both front ends goes through `McpManager.reconnect`, which
re-reads the file, closes removed servers and connects the rest concurrently.
The console runs `/mcp` inside the message lock, so the tool list never changes
under a running turn, and answers with one `mcp.result` event that also
carries the new status for the Settings panel.

## Prompt-cache stability

Tool schemas sit inside Anthropic's cached prelude, which must stay
byte-identical across turns. So:

- tools are listed once per connection and frozen, unless the server opts in
  to `toolsListChanged` (below);
- `McpManager.tools()` sorts by mapped name rather than trusting server order;
- each adapter normalizes its schema once, at construction;
- only `/mcp connect`, `disconnect`, `add` and `remove` change the list, and
  they say so.

`tests/tools/mcp/mcp_tool_test.py` checks that two builds of an Anthropic request
with MCP tools are byte-identical.

A server over `MCP_DEFER_SCHEMA_BYTES` is registered in full but hidden from the main
model until [`load_tools`](../reference/tools/load-tools.md) names its tools.
`visible_tools` (`src/kerkov/tools/tool_groups.py`) derives the split from the frozen
schemas, so the same connections and selection always give the same list, and appends
loaded tools after every other definition. Loading therefore leaves the definitions
before it byte-identical and rebuilds the cache behind them once. The `load_tools`
description lists the deferred names, so connecting or removing a large server changes
it, at the point where the tool list changes anyway.

With `toolsListChanged` the holder task, rather than parking on the stop event,
holds a `subscriptions/listen` stream: anyio needs the stream entered and left
in the task that owns the client, so the listen lives there and a child task
drains its events. An event does nothing but set `_Server.stale`. Each front end
calls `McpManager.apply_tool_changes()` at its turn boundary — the CLI in
`get_response`, the web console at the top of `handle_user_message` inside the
message lock — which refetches flagged servers through the ordinary request
path, compares the result with what was discovered, and rebuilds only on a
real difference. That refetch asks the SDK for `cache_mode="refresh"`, because
the client otherwise serves a listing cached under the server's `ttlMs`. A
dropped stream marks the server stale and is reopened after a pause; once the
new stream is acknowledged it marks the server stale again, because a
subscription has no replay and a boundary may have refetched during the gap.
Running agents keep the tool objects they were built with.

### Comparing eager and deferred catalogs

A short catalog costs little to send again, and a known tool can be used on the
first request. Selecting one tool at a time can save input on large catalogs,
especially when the same tool is used repeatedly. It also adds a model round
trip before the first useful result. Kerkov therefore sends small servers whole
and defers only those over `MCP_DEFER_SCHEMA_BYTES`.

This experiment simulated discovery before `load_tools` existed, with every
built-in tool visible, so its totals are higher than today's. It counts tools,
while the setting counts bytes.
[Prompt cost](../contributing/prompt-cost.md#decision-mcp-servers) measures
`load_tools` itself, offline and with a live model, and explains the default.

To reproduce [#592](https://github.com/Kerkov-Security/kerkov/issues/592),
[prepare the tokenizer](../contributing/testing.md#measuring-fixed-prompt-size)
once. Then run from the checkout root.

```bash
uv run --offline --with tiktoken==0.12.0 python -m scripts.benchmark_mcp > mcp-benchmark.json
```

The script gives `McpManager` in-memory stationery catalogs, freezes its sorted
adapters and disconnects. It never runs a tool or contacts a model. Every
replay starts with a fresh selection. Eager exposes all eligible tools. The
other strategies start with one schema listing server names. A unique match
activates its whole server or that tool alone for the rest of the replay.
A lookup checks exact qualified names or searches the first 128 characters of
each description. Missing and ambiguous queries activate nothing.

These are cumulative **offline input tokens** at `26629197` across the scripted
Codex requests, using the 23-tool Purple fixture from
[`scripts/benchmark_prompt.py`](../contributing/testing.md#measuring-fixed-prompt-size)
and `o200k_base`.
The count covers compact JSON for tools, instructions and input, including
discovery calls, results and the request for the final answer. Only MCP
visibility varies across strategies. The built-in tools stay eager and all
strategies use the same result format. The no-MCP control includes a user
message and JSON framing in addition to the 13,088 fixed tokens.

| Eligible MCP tools | Workload | Eager | Whole server | One tool |
|---:|---|---:|---:|---:|
| 0 | No MCP use | 13,207 | 13,207 | 13,207 |
| 2 | One known tool | 27,087 | 40,611 | 40,353 |
| 2 | Same tool eight times | 125,647 | 140,130 | 138,969 |
| 64 | No MCP use | 21,525 | 13,264 | 13,264 |
| 64 | One known tool | 43,207 | 56,731 | 40,353 |
| 64 | Same tool eight times | 198,187 | 212,670 | 138,969 |
| 64 | Two tools alternating eight times | 198,187 | 212,670 | 154,250 |
| 64 | Missing tool | 21,523 | 26,588 | 26,588 |
| 16 | Switch servers twice in the web console | 61,998 | 89,526 | 82,212 |

For these descriptions and schemas, one-tool selection overtook eager
loading between **53 and 54 tools** for a single use and **13 and 14** for
eight uses. Activating an entire single-server catalog kept all subsequent
schemas and added the discovery exchange. Changing schema sizes, model
behavior or cache reuse can move both thresholds.

The JSON separates CLI/TUI, web and synthetic agent cases. The agent cases
start with the analysis fixture and apply profile and trust restrictions to
the MCP pool. Codex and Anthropic conversions use the same tokenizer for
comparison. `prelude_changes` records the request, added names and first
changed UTF-8 byte in compact `[tools, system]` JSON. For eight uses of one
tool, selection changed that prefix on request 2. The next eight requests
kept it and extended the history. The script checks converted history before
rolling cache markers, a transient instruction and the changing stock tally.

Two runs produced identical measurements. They cannot establish warm or cold
cache behavior. With no provider telemetry, cache hits and writes, billed
usage, latency and model task completion remain unknown in this experiment.

## Requests for input

`core/mcp/elicitation.py` gives each client an `elicitation_callback` unless the
server sets `"elicitation": false` (registering one is what advertises the
capability). The callback looks up an `Elicitor` in a context variable: the CLI
sets its `CliElicitor` around every interactive turn in `_run_turn`, the web
console sets its socket's `WebElicitor` around the engine loop, and a `--message`
run sets none. That works because a 2026-07-28 server embeds its
input request in the call's result, and the SDK drives it inside `call_tool` —
in the request task `McpConnection.request` creates from the caller's context.
`AgentRunner` clears the variable at the start of its run, since the supervisor
starts agents from inside the master's turn and they would otherwise inherit
the operator's elicitor. With no elicitor the callback returns an error that
`McpConnection` turns into a message for the model. The answer itself goes only
to the server.

`WebElicitor` (`web/runtime/elicitation.py`) emits `elicitation.request` and
waits on a future that `elicitation.response` resolves. Like approval replies it
bypasses the message lock, which the waiting run holds. Answers are checked
server-side with the CLI's `answer_field`; a rejected one leaves the request
open, and no event carries an answer back. Stop and engagement retirement cancel
open requests, disconnect also refuses later ones, and a call cancelled by its
timeout withdraws its own. The browser and the server both refuse to open a
page URL that is not `http` or `https`, since the MCP server chooses it.

## Resources

The front ends swap MCP tools as a set by `isinstance(tool, McpServerTool)`, the
common base of the per-tool adapter and the per-server resource tool. Resource
tools come from the same connect: the holder records the server's capabilities
from the initialize result, and the manager then lists resources and templates
once. Only a non-empty answer adds `mcp__<server>__resources`, because SDK
servers advertise the capability unconditionally and the tool would otherwise
sit in every cached prefix. That name is added to the taken set before the
server's own tools are mapped, whether or not resources are offered, so a tool
named `resources` always maps to the same hashed name. Like tools, the resource
tool is a plain or a trusted class chosen at connect, so an agent profile's
`mcp__<server>__*` grant covers it only for a trusted server.

## The local browser

The operator-facing page is [Local browser](../reference/tools/local-browser.md).
`core/browser/local_browser.py` connects the operator's own Chrome or Edge by
running a pinned Playwright MCP server over the same `McpConnection`. It is not
an `mcp.json` entry and does not appear in `/mcp`, so a config reload cannot
drop or change it.

- **Connecting.** The server starts without a browser and opens the extension's
  approval page on its first tool call. `connect()` therefore lists the tabs and
  reports success only once that call returns. It calls `on_approval_needed` just
  before, so the operator is asked to approve only when the page is about to open. A refusal, a timeout or a
  cancelled wait stops the server. Only one attempt runs at a time, and
  `disconnect()` ends one that is still waiting.
- **Process.** `npx` obeys an `.npmrc` and a `node_modules` in its working
  directory, so the server runs in `~/.kerkov/local-browser` through
  `ResolvedServer.cwd`, and `npx` itself is never taken from the working
  directory. The SDK's minimal environment is extended only with the variables
  needed to find a browser and open a page in it. The extension's
  approval-bypass token is not passed on.
- **Tools.** `tools/browser/local_browser_tool.py` offers eight of the server's
  tools and withholds arguments that would let a saved approval do more than its
  name says: `filename` writes files, `submit` and `slowly` can press Enter, and
  a new tab's `url` would skip the per-site navigation approval. Element
  references change on every page, so a saved click or typing rule covers the
  whole tool. Navigation refuses loopback addresses: Kerkov's own web console may
  be open in the same browser, where the assistant could approve its own calls.
  Percent-encoded and Unicode spellings of those addresses are refused too, and so
  is any URL with a backslash in its host.
  Saved navigation rules ignore the case of the host. They never cover a URL that
  carries a sign-in in the authority. Kerkov also withholds saved approval
  choices when it recognizes credential fields in the query or fragment,
  including OAuth codes and access tokens. Review URLs before saving rules
  because a site can put secrets in an arbitrary path or field.
- **Page content.** `--no-webmcp` stops a page registering tools of its own, and
  `--snapshot-mode none` stops the server writing a snapshot file after each
  action. It always writes page console logs, so Kerkov deletes them after the
  server stops and before the next one starts, and removes the notice naming the
  file from tool results. Downloads share that folder, so only files with the
  server's exact console log name are deleted.
- **Scope.** The tools join the main assistant's list only, never the pool
  agents draw from. While connected, a short guidance prompt is sent as a
  transient message, so it stays out of the transcript and the cached prefix.

## Schemas

An MCP tool's `inputSchema` is arbitrary JSON Schema, not a Pydantic model. The
adapter backs `execute()` with a permissive params class
(`extra="allow"`), advertises `normalize_schema(inputSchema)` from
`tools/schema.py`, and validates arguments against the **original** schema with
`jsonschema` before the call is sent. A schema that normalization cannot inline,
or that is not a valid schema, makes that one tool unavailable.
