# Configuration

Kerkov remembers your interface and provider separately. The
[configuration reference](../reference/configuration.md) lists all settings.

## Choose a provider

In the CLI and TUI, the provider picker opens if Kerkov needs a provider.
You can choose **Continue without a provider** and open `/provider` later.
In the [web console](../guides/web-console.md#providers-and-models), open
**Manage providers** in the model selector.

| Provider | What to enter |
|---|---|
| Anthropic, Gemini, NVIDIA, OpenRouter, DeepSeek | Enter the API key at the masked prompt. |
| Codex | Sign in through the browser when prompted, or [use your ChatGPT plan](../guides/providers.md#sign-in-with-a-chatgpt-plan). |
| Ollama | Enter the server URL or accept the local default. |
| [Custom](../guides/providers.md#custom-endpoints) | Supply the endpoint URL, model and context window. Enter a key only if the service needs one. |

Use [`/auth`](../reference/slash-commands.md#auth) to manage keys outside
chat. Saved keys use the OS keyring or a user-only fallback file. Environment
variables are also available for non-interactive runs.

Selecting a provider successfully in the terminal saves its name in
`~/.kerkov/settings.json` for next time. In the web console, switching the
active model and saving the startup default are separate actions. Credentials
and Codex sign-in tokens are stored separately from this preference.

## Where settings come from

Settings are read in this order of precedence:

1. **The process environment** — anything already exported in your shell.
2. **A `.env` file** — searched for in the working directory and up to three
   parent directories. Unless it is the Kerkov checkout's own `.env`, it may set
   only limits, model choices and display settings; Kerkov ignores the rest
   (keys, endpoints, approval settings, paths) with a warning, because the file
   may belong to the target. See the
   [configuration reference](../reference/configuration.md#env-files-outside-the-kerkov-checkout).
3. **Per-user settings** — supported interactive preferences saved in
   `~/.kerkov/settings.json` (`KERKOV_SETTINGS_FILE` overrides its location).
4. **Built-in defaults.**

A variable set in the environment wins over the same variable in `.env`. Both
override saved user preferences: remove an explicit `LLM_PROVIDER` override if
you want startup to follow your remembered provider choice. For overrides, copy
the template and edit only what you need:

```bash
cp .env.example .env
```

No `.env` file is required for interactive use; it exists for overrides and for
environments where the interactive credential prompt is not available.

## The `config/` directory

Two files under `config/` carry structured configuration that does not fit an
environment variable:

- **`config/http_profiles.yaml`** — named credential profiles for the `http`
  tool, so requests can authenticate without secrets in the prompt. Point
  elsewhere with `HTTP_PROFILES_PATH`.
- **`config/codex.json`** — static OAuth client configuration for the Codex
  provider (untracked; copy from `config/codex.example.json`). An installed
  Kerkov reads `~/.kerkov/config/codex.json` instead. Runtime tokens
  are written separately, to the path in `CODEX_STATE_PATH`.

## Approval rules

Which tool calls run without asking is governed by approval rules, not a single
setting. Packaged defaults load automatically; your overrides live at
`~/.kerkov/approvals.yaml` (`USER_APPROVALS_PATH`). See the
[approvals guide](../guides/approvals.md) for the rule syntax and how modes
change evaluation.

## Where your data lives

| Data | Location |
|---|---|
| Engagement transcripts | `~/.kerkov/engagements/<id>.jsonl` |
| Knowledge base (per engagement tree) | `~/.kerkov/engagements/<root-id>.kb.sqlite` |
| Working directories | `~/.kerkov/workspaces/` (`WORKSPACE_DIR`) |
| Stored credentials (file backend) | `~/.kerkov/credentials.json` |
| Saved interactive preferences | `~/.kerkov/settings.json` |
| User approval overrides | `~/.kerkov/approvals.yaml` |

Everything Kerkov stores is local and unencrypted, harvested credentials
included. Nothing is sent anywhere but your chosen model provider and the tools
you invoke.

## Common first settings

| Want to… | Set |
|---|---|
| Override the saved startup provider | `LLM_PROVIDER` |
| Use a different default model | `DEFAULT_<PROVIDER>_MODEL` |
| Allow longer conversations | `MAX_CONTEXT_TOKENS` (default 50000) |
| Skip tool approval prompts | `APPROVAL_MODE=yolo` |

The [configuration reference](../reference/configuration.md) lists the settings
with their defaults.
