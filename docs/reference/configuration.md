# Configuration

Every setting Kerkov reads, with its environment variable, default, and effect.
Settings come from these places, in order of precedence:

1. **The process environment** — any variable already exported in your shell.
2. **A `.env` file** — searched for in the working directory and up to three
   parent directories. Values here do **not** override variables already set in
   the environment. Only the `.env` at the root of the Kerkov checkout is
   trusted; see [`.env` files outside the Kerkov checkout](#env-files-outside-the-kerkov-checkout).
3. **Saved user preferences** in `~/.kerkov/settings.json` (or
   `KERKOV_SETTINGS_FILE`) for supported settings, including the startup
   provider/model and Ollama endpoint. The web console's **Save as default**
   writes these preferences; it does not rewrite `.env`.
4. **Built-in defaults** — listed below.

If the home directory in `KERKOV_SETTINGS_FILE` cannot be resolved, Kerkov
warns and uses environment settings and defaults. Correct the path before
saving changes. Kerkov leaves the default settings file alone.

Kerkov coordinates preference changes through a small lock file beside the
settings file. Background saves wait up to a second for another writer.
If a save fails, retry when the other save finishes. The lock file can
remain on disk between saves. If the TUI cannot save the theme or sidebar
choice, it warns you and keeps the change for the current session.

Successful interactive CLI provider selections also save `LLM_PROVIDER` there;
credentials stay in their separate store. Remove existing `LLM_PROVIDER` and
`DEFAULT_*_MODEL` lines from `.env` to use saved choices instead of explicit
overrides.

Copy [`​.env.example`](https://github.com/Kerkov-Security/kerkov/blob/main/.env.example)
to `.env` and edit it, or export the variables directly. Booleans accept
`true`/`false` (case-insensitive); unset optional values fall back to the
defaults below.

!!! tip "You rarely need most of this"
    A working setup is one provider key and, optionally, `LLM_PROVIDER`.
    Everything else has a default. The tables below are the exhaustive
    reference, not a required checklist.

## `.env` files outside the Kerkov checkout

Operators often start Kerkov inside a checkout of the code under test, and a
`.env` found there or in its parents may belong to the target. Kerkov therefore
applies such a file only partly:

- It may set limits, model choices and display settings: `LLM_PROVIDER`, the
  `DEFAULT_*_MODEL` and `AGENT_ROUTING_*` settings, `OPENROUTER_HTTP_REFERER`,
  `OPENROUTER_APP_TITLE`, `MAX_CONTEXT_TOKENS`, `MAX_RESPONSE_TOKENS`,
  `COMPACTION_THRESHOLD_PCT`, `SUMMARY_RESERVE_TOKENS`, `MAX_TIMEOUT_SECONDS`,
  `SEARCH_PROVIDER`, `SEARCH_MAX_RESULTS`, the `*_TIMEOUT_SECONDS` settings,
  `READ_MAX_CHARS`, `CVE_CACHE_TTL_HOURS`, `KB_ENABLED`,
  `KB_CLIP_THRESHOLD_BYTES`, `MCP_ENABLED`, the `TOOL_OUTPUT_*` settings,
  `REASONING_EFFORT`, `AGENT_REASONING_EFFORT`, `AGENT_TEMPERATURE`, the `AGENT_MAX_*` caps, `EXECUTION_ENABLED`,
  `WRITE_TOOL_ENABLED`, `STREAM_OUTPUT`, `MAX_RATE_LIMIT`, `VERBOSITY`,
  `LOG_LEVEL` and `AUTO_SAVE_INTERVAL`. Values are taken literally, without
  `${VAR}` expansion.
- Everything else in it is ignored and never enters the process environment:
  approval settings (`APPROVAL_MODE`, `AUTONOMY_LEVEL`, `USER_APPROVALS_PATH`),
  API keys, provider, search, ZAP and Codex endpoints, file and directory
  locations, Docker images, `MCP_CONFIG_PATH`, `SKILLS_EXTRA_DIRS`,
  `GLOBAL_SKILLS_ENABLED`, the `KERKOV_*` settings below, and any other variable
  a tool or subprocess could read.

The CLI, TUI and web console warn at startup, naming each ignored setting and
the file. The process environment, `~/.kerkov/settings.json` and the defaults
still apply. To set an ignored value, export it in the shell or put it in the
Kerkov checkout's own `.env`; an installed (non-checkout) Kerkov has no such
file, so use the environment there. Export `PYTHON_DOTENV_DISABLED=1` to skip
every `.env`, the checkout's own included.

## Provider credentials and endpoints

API keys can also be entered at runtime with [`/auth`](slash-commands.md#auth)
or [Manage providers](../guides/web-console.md#providers-and-models) and stored
in your OS keyring or a private local file. A key entered for the current runtime
session overrides environment and stored credentials. In the web console, these
overrides belong to one browser connection and are discarded on disconnect;
only saved keys are shared. New sessions prefer environment keys over stored keys.

| Variable | Default | Effect |
|---|---|---|
| `ANTHROPIC_API_KEY` | _(unset)_ | API key for the `anthropic` provider. |
| `GOOGLE_API_KEY` | _(unset)_ | API key for the `gemini` provider. |
| `NVIDIA_API_KEY` | _(unset)_ | API key for the `nvidia` (NIM) provider. |
| `NVIDIA_BASE_URL` | `https://integrate.api.nvidia.com/v1` | NVIDIA NIM API endpoint. |
| `OPENROUTER_API_KEY` | _(unset)_ | API key for the `openrouter` provider. |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | OpenRouter API endpoint. |
| `OPENROUTER_HTTP_REFERER` | _(unset)_ | Optional `HTTP-Referer` header OpenRouter uses for app attribution. |
| `OPENROUTER_APP_TITLE` | _(unset)_ | Optional `X-Title` header for OpenRouter app attribution. |
| `DEEPSEEK_API_KEY` | _(unset)_ | API key for the `deepseek` provider. |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | DeepSeek API endpoint. |
| `CUSTOM_BASE_URL` | _(unset)_ | API base URL of the `custom` provider, usually ending in `/v1`. Must use `https://` unless the server is on this computer. |
| `CUSTOM_API_KEY` | _(unset)_ | API key for the `custom` provider; leave unset if the server needs none. Sent only to the origin of the `CUSTOM_BASE_URL` set in the same environment, never to a URL saved by setup. Keys entered at a prompt are stored per endpoint. |
| `CUSTOM_CONTEXT_TOKENS` | _(unset)_ | Context window for the `custom` provider. A smaller window reported by the server wins. If neither is known, `MAX_CONTEXT_TOKENS` applies. |
| `CUSTOM_CACHES_PROMPT_PREFIX` | `false` | `true` if the endpoint caches an unchanged prompt prefix, so Kerkov sends the findings ledger last. Custom endpoint setup asks and saves the answer. |
| `CUSTOM_REPLAYS_REASONING` | `false` | Set to `true` if the model requires its `reasoning_content` sent back on later requests. |
| `CUSTOM_ACCEPTS_REASONING_EFFORT` | `false` | Set to `true` if the model takes `reasoning_effort`. Kerkov then sends `low`, `medium` or `high`. |
| `OPENAI_API_KEY` | _(unset)_ | OpenAI key, recognized as a stored credential. |
| `OLLAMA_BASE` | `http://localhost:11434` | Base URL of your local Ollama server. |
| `OLLAMA_NUM_CTX` | `32768` | Context window Kerkov requests from Ollama, capped at the model's maximum. Overrides the server's `OLLAMA_CONTEXT_LENGTH` and a Modelfile's `num_ctx`. |

### Codex OAuth

Codex authenticates over OAuth; sign-in starts automatically when you select the
`codex` provider, and runtime tokens are written to `CODEX_STATE_PATH`. Static
OAuth client configuration normally lives in `config/codex.json` (see
[`config/codex.example.json`](https://github.com/Kerkov-Security/kerkov/blob/main/config/codex.example.json));
these variables override it. Kerkov reads that file from its own checkout, or from
`~/.kerkov/config/codex.json` if the checkout has none or Kerkov is installed. It
never reads one from the working directory, because the file chooses where Codex
tokens are sent. Kerkov ignores unrecognized keys in `config/codex.json`.
If either that file or the file at `CODEX_STATE_PATH` contains invalid UTF-8,
startup warns and skips the affected file. Repair the file before using Codex.

| Variable | Default | Effect |
|---|---|---|
| `CODEX_ACCESS_TOKEN` | _(unset)_ | Pre-supplied access token; skips interactive sign-in. |
| `CODEX_OAUTH_CLIENT_ID` | _(unset)_ | OAuth client ID. |
| `CODEX_OAUTH_CLIENT_SECRET` | _(unset)_ | OAuth client secret. |
| `CODEX_OAUTH_REFRESH_TOKEN` | _(unset)_ | Refresh token for renewing access. |
| `CODEX_OAUTH_TOKEN_URL` | _(unset)_ | Token endpoint. |
| `CODEX_OAUTH_AUTHORIZE_URL` | _(unset)_ | HTTPS authorization endpoint with a host and no embedded credentials. |
| `CODEX_OAUTH_REDIRECT_URI` | `http://localhost:1455/auth/callback` | HTTP callback on `localhost` or `127.0.0.1`, with an explicit port and path, without credentials, query or fragment. |
| `CODEX_OAUTH_CALLBACK_BIND_HOST` | _(unset)_ | `localhost`, an IPv4 loopback address, or `0.0.0.0` for containers; defaults to the redirect URI's host. IPv6 is not supported. |
| `CODEX_OAUTH_SCOPE` | `openid profile email offline_access` | Requested OAuth scopes. |
| `CODEX_BASE_URL` | `https://chatgpt.com/backend-api` | Codex API endpoint. |
| `CODEX_STATE_PATH` | `data/providers/codex/auth.json` | Where runtime OAuth tokens are persisted. A relative path resolves against the Kerkov checkout, or `~/.kerkov` when Kerkov is installed, never the working directory. |
| `CODEX_PLAN_STATE_PATH` | _(unset)_ | Where the [ChatGPT plan sign-in](#chatgpt-plan-sign-in) is saved. When unset, `auth-plan.json` beside `CODEX_STATE_PATH`. Relative paths resolve as for `CODEX_STATE_PATH`. It must be a different file. |
| `CODEX_ACCOUNT_ID` | _(unset)_ | Account ID sent with Codex requests. |
| `CODEX_TOKEN_EXPIRES_AT` | _(unset)_ | Cached token expiry timestamp. |

Interactive Codex sign-in in both the CLI and web console requires a new access
token containing a ChatGPT account ID and a new refresh token from the token
endpoint. Custom OAuth endpoints must return both; sign-in does not fall back
to a previously configured refresh token or `CODEX_ACCOUNT_ID`.

#### ChatGPT plan sign-in

The `codex` provider has two sign-ins. `browser`, the default, uses the settings
above. `plan` uses
[OpenAI's documented flow](https://developers.openai.com/siwc/token-sharing-open-source)
for locally hosted apps, which is in preview. Each keeps its own file, so you can
be signed in to both.

| Variable | Default | Effect |
|---|---|---|
| `CODEX_SIGN_IN` | `browser` | Sign-in to start with: `browser` or `plan`. Kerkov saves your last choice in `~/.kerkov/settings.json`; environment and `.env` values override it. |

The plan sign-in always talks to `auth.openai.com` and `api.openai.com`. It
ignores `CODEX_BASE_URL`, `CODEX_MODELS_CLIENT_VERSION`, `CODEX_ACCESS_TOKEN`,
`CODEX_ACCOUNT_ID` and the `CODEX_OAUTH_*` settings, except two: it takes the
callback port from `CODEX_OAUTH_REDIRECT_URI` and honors
`CODEX_OAUTH_CALLBACK_BIND_HOST`. The callback address is always
`http://127.0.0.1:<port>/auth/callback`.

Beside the sign-in, `auth-plan-host.json` holds a random ID for this Kerkov
install, which OpenAI requires. It is not a credential. Do not copy it to another
machine.

#### Codex models

The Codex model picker shows models the service lists for your account and
the client version Kerkov supports. If models are missing after sign-in,
update Kerkov and reopen `/model` or refresh the web console's model list, or
add them with `CODEX_EXTRA_MODELS`.

| Variable | Default | Effect |
|---|---|---|
| `CODEX_EXTRA_MODELS` | _(empty)_ | Comma-separated model slugs to add when the Codex list omits a model. The service still decides whether your account can use it. If the service refuses access, the request fails when you send a message. Kerkov uses the model's context window from the catalog when available and `MAX_CONTEXT_TOKENS` otherwise. |
| `CODEX_MODELS_CLIENT_VERSION` | _(unset)_ | Override the Codex client version sent when listing models with a dotted version such as `0.177.1`. Leave unset to use Kerkov's pinned version. A newer version can list newer models, but those may need protocol behavior Kerkov does not implement yet. |
| `CODEX_DAYBREAK` | `auto` | Startup setting for [OpenAI Daybreak](../guides/providers.md#openai-daybreak). `on` requests the tier your account has for the model. `off` blocks prompts unless the catalog lists standard safeguards for the model. `auto` leaves the choice to OpenAI. `/daybreak` changes it and saves the choice to `~/.kerkov/settings.json`; environment and `.env` values override the saved choice. |

Set these in the environment or Kerkov's own `.env`; a `.env` in the working
directory cannot set them.

## Provider and model selection

| Variable | Default | Effect |
|---|---|---|
| `LLM_PROVIDER` | `gemini` | Startup provider fallback; environment and `.env` values override the saved choice. One of `anthropic`, `gemini`, `nvidia`, `openrouter`, `deepseek`, `ollama`, `codex`, `custom`. |
| `REASONING_EFFORT` | `medium` | How much the model [reasons before it answers](../guides/providers.md#reasoning-effort): `low`, `medium`, `high`, `xhigh` or `max`. Environment and `.env` values override a value saved in `~/.kerkov/settings.json`. |
| `DEFAULT_ANTHROPIC_MODEL` | `claude-sonnet-4-5-20250929` | Model used when the provider is `anthropic`. |
| `DEFAULT_GEMINI_MODEL` | `gemini-2.5-flash` | Model used when the provider is `gemini`. |
| `DEFAULT_NVIDIA_MODEL` | `z-ai/glm-5.2` | Model used when the provider is `nvidia`. |
| `DEFAULT_OPENROUTER_MODEL` | `openrouter/auto` | Model used when the provider is `openrouter`. |
| `DEFAULT_DEEPSEEK_MODEL` | `deepseek-flash` | Model used when the provider is `deepseek`. |
| `DEFAULT_OLLAMA_MODEL` | `gpt-oss` | Model used when the provider is `ollama`. |
| `DEFAULT_CODEX_MODEL` | `gpt-6.1-sol` | Model used when the provider is `codex`. |
| `DEFAULT_CUSTOM_MODEL` | _(unset)_ | Model used when the provider is `custom`. Required for that provider. |

Switch either at runtime with [`/provider`](slash-commands.md#providers-and-models)
and [`/model`](slash-commands.md#providers-and-models).

## Interface selection

| Setting | Default | Effect |
|---|---|---|
| `INTERFACE` | _(prompt)_ | Saved startup interface, `cli`, `tui` (experimental) or `web`. Lives only in `~/.kerkov/settings.json`, not `.env`. With no saved value and an interactive terminal, `kerkov` asks on first launch and offers to remember the choice. |

The [`--interface`](cli.md#kerkov) flag overrides the saved value for one run.
Choosing `web` launches the console, which requires the `web` extra.

Without an explicit interface, `--mode`, `--continue` and `--resume` select
the CLI even if you saved `tui` or `web`. Pass `--interface tui` alongside
these flags to use the [full-screen terminal](../guides/terminal-ui.md).
One-shot input (`--message` or piped prompts) and non-interactive terminals
fall back to the CLI when you select `tui`.

| Setting | Default | Effect |
|---|---|---|
| `TUI_MOUSE` | `true` | Let the TUI capture the mouse (wheel scrolling, clicks). Set `false` to keep the terminal's own mouse handling and selection. Read from the environment or `.env`. |
| `TUI_SIDEBAR` | `auto` | Saved sidebar choice: `auto` (shown when the terminal is at least 110 columns wide), `show` or `hide`. Written by the sidebar toggle to `~/.kerkov/settings.json`. |
| `TUI_THEME` | `kerkov-dark` | Saved theme: `kerkov-dark`, `kerkov-light`, `textual-dark` or `textual-light`. Written by the theme picker (`ctrl+x t`) to `~/.kerkov/settings.json`. |
| `TUI_KEYBINDINGS` | _(unset)_ | Key overrides in `~/.kerkov/settings.json`: an object of command id to key, such as `{"help.show": "f2", "sidebar.toggle": "<leader> s", "leader": "ctrl+g"}`. A `<leader>` value rebinds the key pressed after the leader chord; other values rebind a command's direct key. `F1` in the TUI lists every command id. |

## Context and compaction

| Variable | Default | Effect |
|---|---|---|
| `MAX_CONTEXT_TOKENS` | `50000` | Fallback context budget when the provider reports no window. A provider-reported supported window takes precedence, including Codex catalog windows. |
| `MAX_RESPONSE_TOKENS` | _(unset)_ | Cap on tokens per model response. Ollama receives this as `num_predict`. Leave it unset to use the provider default. |
| `COMPACTION_THRESHOLD_PCT` | `0.65` | Fraction of the effective context window at which compaction runs. |
| `SUMMARY_RESERVE_TOKENS` | `2000` | Output tokens reserved for each compaction summary. If the provider reports that it reached this limit, Kerkov keeps the original history. Raise `SUMMARY_RESERVE_TOKENS` to give the model more room. |
| `TOOL_OUTPUT_MAX_CHARS` | `6000` | Tool output above this is normalized (collapsed, then head/tail trimmed) for history. |
| `TOOL_OUTPUT_HEAD_CHARS` | `1500` | Characters kept from the start of over-long tool output. |
| `TOOL_OUTPUT_TAIL_CHARS` | `500` | Characters kept from the end of over-long tool output. |

For context compaction, Kerkov asks Ollama to
[disable optional reasoning](https://docs.ollama.com/capabilities/thinking) with
`think: false`. Models that require reasoning can still spend part of the
summary budget on it. Regular chat keeps the model's default thinking behavior.

If the history is too long for a new model in the web console, the current
model summarizes it before the switch. Each summary is also limited to a
quarter of the new model's history budget. If that cap is too small, choose a
model with a larger context window.

## Skills

| Variable | Default | Effect |
|---|---|---|
| `SKILLS_EXTRA_DIRS` | _(computed)_ | Comma-separated extra `SKILL.md` roots, merged after the resolved `skills/` directory in the order given. `~` is expanded. The setting is read at startup only. |
| `GLOBAL_SKILLS_ENABLED` | `true` | Also load skills from `~/.agents/skills/` and `~/.config/agents/skills/`, after every other root. Read at startup only. |

Kerkov always scans the resolved skills directory (a checkout's `skills/`, else
`~/.kerkov/skills`, else the bundled copy) and, when running from a checkout,
that checkout's `.agents/skills/`. After any `SKILLS_EXTRA_DIRS` come
`~/.kerkov/installed-skills/`, where `/skill install` puts skills, and last your
global skill directories, unless `GLOBAL_SKILLS_ENABLED` is `false`.
`$XDG_CONFIG_HOME` replaces `~/.config` when it is an absolute path. Everything else must be named
explicitly: skills are never discovered in a target's directory during an
engagement. On a duplicate name the earlier root wins and the shadowed file is
listed by `/skill`. See [external skills](../guides/skills.md#installing-external-skills).

Because a skill is instructions the model sees at startup, `SKILLS_EXTRA_DIRS` is
read only from operator-controlled configuration: your environment, or the `.env` at
the root of the Kerkov checkout. A `.env` found anywhere else from the directory
you launched `kerkov` or `kerkov-web` in — an engagement target's checkout, say,
or a repository cloned inside the Kerkov checkout or a run workspace — cannot
add skill roots; Kerkov ignores the value and names it in the startup warning.
Relative entries resolve against the Kerkov checkout (or `~/.kerkov` when
running from an installed package), not the working directory. On Windows a
partly anchored entry — `D:skills` (drive, no root) or `\skills` (root, no
drive) — would still depend on the launch drive or that drive's current
directory, so it is logged and skipped; use a full `D:\skills` path. A root that
cannot be expanded or read, such as `~unknown-user/skills` or a directory without
permission, is logged and skipped; the remaining roots still load.

## Tool execution

| Variable | Default | Effect |
|---|---|---|
| `EXECUTION_ENABLED` | `true` | Master switch for local execution. When `false`, `exec`, `process`, `container_lifecycle`, `sbom_generate`, `vulnerability_scan`, `sast_scan`, `ansible` and `compliance_scan` are not offered to the model, and `zap` cannot start its managed container. |
| `WRITE_TOOL_ENABLED` | `true` | Master switch for the `write` tool. When `false`, it is not offered to the model. |
| `REQUIRE_SUDO_APPROVAL` | `true` | Reserved; declared but not read by the runtime. The packaged `sudo` deny rule in `approvals.yaml` restricts matching `exec` calls; it does not constrain Ansible playbooks or `compliance_scan` target-side sudo. Those require their own tool approvals. |
| `MAX_TIMEOUT_SECONDS` | `60` | Request timeout for provider API calls, and the `http` tool's fallback timeout. Not a command timeout: `exec` carries its own `timeout` (default `120`). |
| `MAX_RATE_LIMIT` | `10` | Reserved; not currently read by the runtime. |
| `HTTP_PROFILES_PATH` | _(computed)_ | Named credential profiles for the `http` tool. Kerkov looks for `config/http_profiles.yaml` in its own checkout, then under `~/.kerkov`, then in its bundled files. |

## Continuation, verbosity, and approvals

These settings are independent. See the
[modes and behavior guide](../guides/modes-and-autonomy.md).

| Variable | Default | Effect |
|---|---|---|
| `CONTINUATION` | `auto` | `auto` keeps working until the task is done, blocked or needs your decision. `step` checks in after each step. `/continuation` saves this choice. |
| `VERBOSITY` | _(unset)_ | How much Kerkov explains: `quiet`, `normal` or `detailed`. Unset means `normal`, or the value from `AUTONOMY_LEVEL`. |
| `STREAM_OUTPUT` | `true` | Stream the assistant's reply as raw text in the CLI and web console. Set `false` to wait for the completed reply; the CLI then renders it as Markdown. Delegated agents do not stream. |
| `UPDATE_CHECK` | `true` | Installed interactive sessions check [GitHub Releases](../security/data-handling.md#other-outbound-traffic) in the background every 24 hours. A cancelled check or unreadable cache can trigger a fresh check on the next launch. Export `UPDATE_CHECK=false` before launching to disable checks and notices. Source checkouts, `--message` and piped runs skip the request. |
| `APPROVAL_MODE` | _(unset)_ | Which calls ask first: `strict`, `normal`, `permissive` or `yolo`. Unset means `normal`, or the value from `AUTONOMY_LEVEL`. |
| `AUTONOMY_LEVEL` | `2` | Retired. Fills `VERBOSITY` and `APPROVAL_MODE` when they are unset; see [the levels](../guides/modes-and-autonomy.md#autonomy-levels). |
| `USER_APPROVALS_PATH` | `~/.kerkov/approvals.yaml` | Per-user overrides for the packaged approval rules. |

## Agents

| Variable | Default | Effect |
|---|---|---|
| `AGENT_MAX_DEPTH` | `2` | Deepest a delegation chain may nest. |
| `AGENT_MAX_TOTAL` | `20` | Total agents allowed per session. |
| `AGENT_MAX_BATCH` | `5` | Agents one `delegate` call may spawn at once. |
| `AGENT_MAX_CONCURRENT` | `5` | Live agents allowed at the same time. |
| `AGENT_MAX_ITERATIONS` | `30` | Tool-call iterations an agent may run before stopping. |
| `AGENT_REASONING_EFFORT` | _(unset)_ | [Reasoning effort](../guides/providers.md#reasoning-effort) for agents: `low`, `medium`, `high`, `xhigh` or `max`. Unset, an agent starts at the main conversation's level. |
| `AGENT_TEMPERATURE` | _(unset)_ | Sampling temperature for agents; unset uses the provider default. |
| `AGENT_ROUTING_ENABLED` | `false` | Opt in to model routing for delegated agents using the active provider. Invalid routing settings fall back to manual model selection. |
| `AGENT_ROUTING_SMALL_MODEL` | _(empty)_ | Model ID for eligible bounded extraction and formatting tasks using the built-in analysis profile with only `read` and `recall` tools. |
| `AGENT_ROUTING_MEDIUM_MODEL` | _(empty)_ | Model ID for eligible bounded analysis tasks with the same profile and tool restrictions. |
| `AGENT_ROUTING_LARGE_MODEL` | _(empty)_ | Fallback model ID for other delegated tasks, including security decisions and actions. |

Routing requires three distinct, nonempty model IDs without whitespace. It does
not change the main conversation's model or the agent's tool permissions.

## Usage estimates

| Variable | Default | Effect |
|---|---|---|
| `MODEL_PRICING_FILE` | _(unset)_ | Local JSON pricing file for `/usage` and the terminal sidebar. A path can start with `~/`. If the file cannot be located or read, `/usage` still shows known token counts and reports the cost as unknown. No rates are bundled. |

Use version `1` with rates in USD per million tokens, keyed by `provider/model`.
For example, these illustrative rates are not a provider price quote:

```json
{"version": 1, "models": {"ollama/example-model": {"input": 1, "output": 2, "cache_read": 0.1, "cache_write": 1.25}}}
```

`input` and `output` are required. A missing cache rate leaves a call's cost
unknown when that call uses the corresponding cache operation. `/usage` includes
delegated agents and can inspect a saved engagement by ID.

## Knowledge base and findings ledger

Both `recall` and `ledger` share the same master switch.

| Variable | Default | Effect |
|---|---|---|
| `KB_ENABLED` | `true` | Enables tool-output ingestion and the `recall` and `ledger` tools. |
| `KB_CLIP_THRESHOLD_BYTES` | `8000` | Output-plus-metadata footprint above which a result gets an `artifact#N` reference. |
| `KB_EMBEDDINGS` | `false` | Opt-in semantic recall; default is offline FTS5 search only. |
| `KB_EMBEDDING_PROVIDER` | _(unset)_ | Embedding backend name; inert until a backend ships. |

## Web search (`web_search`)

| Variable | Default | Effect |
|---|---|---|
| `SEARCH_PROVIDER` | `tavily` | Search backend: `tavily` (API key) or `searxng` (self-hosted). |
| `SEARCH_API_KEY` | _(unset)_ | Tavily API key. |
| `SEARCH_BASE_URL` | _(unset)_ | SearXNG instance root, e.g. `http://127.0.0.1:8080`. Required for `searxng`. |
| `SEARCH_MAX_RESULTS` | `10` | Maximum results returned per search. |
| `SEARCH_TIMEOUT_SECONDS` | `15` | Per-search request timeout. |

### Managed SearXNG (`/searxng`)

Used by the [`/searxng`](slash-commands.md#tools) command, which provisions a
local instance and sets `SEARCH_PROVIDER`/`SEARCH_BASE_URL` for you.

| Variable | Default | Effect |
|---|---|---|
| `SEARXNG_DOCKER_IMAGE` | `docker.io/searxng/searxng:latest` | Image the managed instance runs. |
| `SEARXNG_DOCKER_CONTAINER_NAME` | `kerkov-searxng` | Container name for the managed instance. |
| `SEARXNG_CONFIG_DIR` | `~/.kerkov/searxng` | Where the generated `settings.yml` is written. |
| `SEARXNG_STARTUP_TIMEOUT_SECONDS` | `120` | How long to wait for the instance to answer. |

## File and web page reads

| Variable | Default | Effect |
|---|---|---|
| `FILE_READ_MAX_BYTES` | _(unset)_ | Size of one part of a file (`read`). A page of `search_files` results uses it too, up to 20,000 bytes. When unset, it depends on the model's context window: see [`read`](tools/read-write.md#read). A larger value means fewer calls but more context per call. |
| `READ_MAX_CHARS` | `20000` | Output budget for one web page (`read_url`), markers included. |
| `READ_TIMEOUT_SECONDS` | `15` | Per-fetch timeout for `read_url`. |

## CVE intelligence (`cve_lookup`)

All CVE sources are keyless; the NVD key only raises a rate limit.

| Variable | Default | Effect |
|---|---|---|
| `NVD_API_KEY` | _(unset)_ | Optional NVD key; raises NVD's rate limit. |
| `CVE_CACHE_TTL_HOURS` | `24` | How long merged CVE records stay cached. |
| `INTEL_CACHE_DIR` | `~/.kerkov/cache/intel` | Disk cache for CVE intelligence. |
| `CVE_LOOKUP_TIMEOUT_SECONDS` | `15` | Per-source request timeout. |

## OWASP ZAP (`zap`, `/zap`)

| Variable | Default | Effect |
|---|---|---|
| `ZAP_API_URL` | `http://127.0.0.1:8090` | ZAP daemon API endpoint. |
| `ZAP_API_TIMEOUT_SECONDS` | `15` | Per-request timeout for the ZAP API. |
| `ZAP_API_VERIFY_TLS` | `true` | Verify TLS when the ZAP API is HTTPS. |
| `ZAP_API_ALLOW_REMOTE` | `false` | Permit a non-loopback ZAP endpoint. |
| `ZAP_MANAGED` | `false` | Whether a *configured* ZAP endpoint that stops answering may be replaced by a managed container. Not required for the managed runtime itself: the first scan with no stored ZAP key starts one regardless. |
| `ZAP_STARTUP_TIMEOUT_SECONDS` | `180` | How long to wait for a managed ZAP to be ready. |
| `ZAP_DOCKER_IMAGE` | `ghcr.io/zaproxy/zaproxy:stable` | Image the managed ZAP runs. |
| `ZAP_DOCKER_CONTAINER_NAME` | `kerkov-zap` | Container name for the managed ZAP. |

## Compliance assessment (`compliance_scan`)

| Variable | Default | Effect |
|---|---|---|
| `CINC_DOCKER_IMAGE` | `cincproject/auditor:7` | Cinc Auditor Docker image. Missing images are pulled after approval; each run records and executes the resolved immutable image ID. Pin a release or digest for repeatability. |
| `COMPLIANCE_PROJECTS_DIR` | `~/.kerkov/compliance/projects` | Controller-local storage for downloaded GitHub profiles, [verified SCAP releases](tools/compliance.md#scap-content-updates) (`scap/`), and operator-authored profiles and revisions (`custom/`). Relative paths start in `~/.kerkov`. Preserve `custom/` when clearing downloaded content. |

Set either override in the process environment or a trusted Kerkov `.env`.
The process environment takes precedence. Blank overrides keep the defaults.
An unrelated working directory’s `.env` cannot select the scanner image or
the profile cache.

See [Compliance assessment](tools/compliance.md) for profiles, SSH authentication,
container mounts, evidence interpretation, and separate Ansible remediation.

## MCP servers

See [MCP servers](tools/mcp.md) for the file format and lookup order.

| Variable | Default | Effect |
|---|---|---|
| `MCP_ENABLED` | `true` | Connect the servers in `mcp.json` at CLI startup and for each web console connection, and enable `/mcp`. |
| `MCP_CONFIG_PATH` | _(unset)_ | Path to `mcp.json`. Unset: `config/mcp.json` in a source checkout, else `~/.kerkov/mcp.json`. A relative value resolves against the Kerkov checkout and then `~/.kerkov`, never the working directory, and the setting is ignored when it comes from a `.env` outside the Kerkov checkout. |
| `MCP_DEFER_SCHEMA_BYTES` | `16000` | A server whose tool definitions together exceed this many bytes is listed by name, and its tools are [loaded on demand](tools/mcp.md#large-servers). `0` always sends every definition. |

## Storage and logging

| Variable | Default | Effect |
|---|---|---|
| `WORKSPACE_DIR` | `~/.kerkov/workspaces` | Root for per-engagement working directories. On POSIX, each engagement's directory is created owner-only (`0700`). An existing override root outside `~/.kerkov` is not chmodded. |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`). A turn that fails in the CLI shows only the error; its traceback goes to the session log, and `DEBUG` also prints it on screen. |
| `KERKOV_LOGGING_DIR` | `~/.kerkov/logs` | Directory for session logs (`kerkov_<timestamp>.log`) and MCP server stderr (`mcp/<server>.log`). Read from the process environment when the first logger is created, so set it there rather than in `.env`. A new directory is created owner-only on POSIX and log files are `0600`. Each run prunes all but the newest 20 session logs in it. Logs carry tool names, call IDs and argument names, never argument values or model text. |
| `AUDIT_LOG_PATH` | `data/logs/audit.log` | Reserved; not currently read by the runtime. |
| `SESSION_DIR` | `data/sessions` | Reserved; not currently read by the runtime. |
| `AUTO_SAVE_INTERVAL` | `300` | Reserved; not currently read by the runtime. |

!!! note "Engagement transcripts"
    Conversations are stored as JSONL under `~/.kerkov/engagements/`, and each
    engagement tree gets a SQLite knowledge base at
    `~/.kerkov/engagements/<root-id>.kb.sqlite`. These paths are fixed, not
    configured through the variables above. On POSIX the directories are kept
    owner-only (`0700`), so the files inside are private regardless of umask.

## Settings read outside the main loader

These are read directly by their subsystems, not by the central configuration
loader, so they are documented here for completeness.

### Credential storage

| Variable | Default | Effect |
|---|---|---|
| `KERKOV_CREDENTIAL_STORE` | _(auto)_ | Backend for stored secrets: `keyring`, `file`, or `memory`. |
| `KERKOV_CREDENTIAL_FILE` | `~/.kerkov/credentials.json` | Path used by the `file` credential backend. |

### Web console (`kerkov-web`)

| Variable | Default | Effect |
|---|---|---|
| `KERKOV_WEB_SECRET_KEY` | _(generated)_ | Django secret key; a fresh one is generated per run if unset. |
| `KERKOV_WEB_ACCESS_TOKEN` | _(generated)_ | Access token guarding the console; printed at startup if generated. |
| `KERKOV_WEB_ALLOWED_HOSTS` | `127.0.0.1,localhost` | Allowed hosts; only loopback hosts are accepted. |
| `KERKOV_WEB_DEBUG` | `0` | Django debug mode; any value other than `0`/`false`/`no` enables it. |
