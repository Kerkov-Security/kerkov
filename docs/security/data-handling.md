# Data handling

Kerkov collects sensitive material — tool output, recovered credentials, flags,
screenshots — and most of it lives in cleartext on local disk. This page is
precise about where it goes and what leaves the machine, because an engagement's
data is often as sensitive as the target.

## Where things are stored

All paths are defaults; the environment variables in parentheses override them.

| Data | Location |
|---|---|
| Conversations | `~/.kerkov/engagements/<engagement-id>.jsonl`, plus a listing cache (titles, settings) in `~/.kerkov/engagements/index/` |
| Knowledge base + findings ledger | `~/.kerkov/engagements/<root-engagement-id>.kb.sqlite` |
| Run workspace (artifacts, reports, screenshots) | `~/.kerkov/workspaces/<root-id>/` (`WORKSPACE_DIR`) |
| Credentials | OS keyring, or `~/.kerkov/credentials.json` mode `0600`, or in-memory (`KERKOV_CREDENTIAL_STORE`, `KERKOV_CREDENTIAL_FILE`) |
| User settings (ZAP URL, search provider) | `~/.kerkov/settings.json` |
| Codex OAuth tokens | `data/providers/codex/auth.json` in the Kerkov checkout, or under `~/.kerkov/` when installed (`CODEX_STATE_PATH`) |
| ChatGPT plan tokens and client ID | `auth-plan.json` beside the Codex tokens (`CODEX_PLAN_STATE_PATH`) |
| Session logs | `~/.kerkov/logs/kerkov_<timestamp>.log`, newest 20 kept (`KERKOV_LOGGING_DIR`) |
| MCP server stderr | `~/.kerkov/logs/mcp/<server>.log` (`KERKOV_LOGGING_DIR`) |
| CVE cache | `~/.kerkov/cache/intel` (`INTEL_CACHE_DIR`) |
| Release check time and latest stable version | `~/.kerkov/cache/update-check.json` |
| Approval overrides | `~/.kerkov/approvals.yaml` (`USER_APPROVALS_PATH`) |
| OpenGrep binary | `~/.kerkov/tools/opengrep/` |
| Managed SearXNG config | `~/.kerkov/searxng/` |

## It is stored in cleartext

The knowledge base and the findings ledger share one SQLite file, and it is
**plaintext**. Harvested credentials are stored there, and the ledger
re-injects them into the model's context **unmasked** on every turn — a masked
credential is not usable, so masking is not done. The credential *store* for
provider and tool API keys is the exception: it prefers the OS keyring, and the
file backend is written `0600` and refuses to load if its permissions are
broader. The engagement data around it is not encrypted. On POSIX, Kerkov
creates `~/.kerkov` and its `engagements/`, `engagements/usage/`, `workspaces/`
and `logs/` directories owner-only (`0700`), and tightens them if they already
exist, so other local users cannot read the files inside whatever your umask
is. A directory you replaced with a symlink is left as it is. When
`WORKSPACE_DIR` or `KERKOV_LOGGING_DIR` points outside `~/.kerkov`, only
directories Kerkov creates there are made owner-only. Use disk encryption as
well, and delete engagements you no longer need.

Session logs record what happened rather than what was said: tool names, call
IDs, argument names, token counts and outcomes. Kerkov does not log tool
argument values, model text, HTTP header or query values, command lines or
provider payloads. Error messages and MCP server stderr can still contain
anything, so treat the log directory as private too.

## The precision trap: "local" is only the storage

It is true that Kerkov *stores* this data locally and adds no telemetry. It is
**not** true that the data stays on your machine. The conversation is sent to
the LLM provider you chose, and the conversation includes:

- the tool output the model reasons over,
- any artifact you pull back with `recall`,
- the injected findings ledger — **credentials and flags included**, and
- the text of pages Kerkov reads in your own browser while
  [`/browser local`](../reference/tools/local-browser.md) is connected, including
  account details shown on them.

So against a hosted provider (Anthropic, Gemini, NVIDIA NIM, OpenRouter,
DeepSeek, Codex, or a remote custom endpoint), every turn transmits the ledger's secrets in cleartext to that
provider, and expanding an artifact that contains harvested credentials
transmits them too. The control is **which provider you point Kerkov at** — a
local Ollama or custom endpoint keeps the conversation on your machine; a hosted API does
not. This is inherent to a model-driven tool, not a Kerkov choice, but it is
easy to forget when a page says "nothing leaves the machine" about storage.

## Other outbound traffic

Installed interactive sessions wait 24 hours after a successful or failed
update check before checking again. If the session closes and cancels the
check, the next session can retry immediately. The CLI, TUI and web console
share the result. The request goes to
`https://api.github.com/repos/Kerkov-Security/kerkov/releases/latest`.
The request respects HTTPS proxy settings. GitHub sees the connecting IP
address. Kerkov sends GitHub no credentials, installed version or engagement
data. The notice shows how to upgrade. Kerkov never downloads or installs an
update automatically; [`kerkov update`](../reference/cli.md#kerkov-update) does
so when you run it, even with `UPDATE_CHECK=false`.

To prevent this request, set `UPDATE_CHECK=false` in the process environment
before starting Kerkov. Source checkouts, `--message` and piped runs skip it.

Kerkov also contacts the network when you use these features.

- **`web_search`** sends your query to Tavily (the commercial API) or to the
  SearXNG instance you configured.
- **`cve_lookup`** calls NVD, CISA-KEV, and EPSS.
- **`read_url` and `http`** contact whatever host you point them at.
- **Lab catalogs** send VulnHub searches, page numbers and release requests
  to `www.vulnhub.com` from the terminal or the web server. For Vulhub
  container labs, the server fetches the public index from
  `raw.githubusercontent.com` and keeps search terms on the Kerkov server.
- **Lab setup** downloads eligible VM archives from `download.vulnhub.com`.
  For container labs, Kerkov fetches the public manifest from
  `raw.githubusercontent.com` and pulls the image from Docker Hub. Setup,
  Start and Connect can also pull a digest-pinned BusyBox image when local
  forwarding is needed.
- **Docker image pulls** happen the first time Kerkov manages OWASP ZAP or
  SearXNG.
- **`/browser local`** downloads the pinned Playwright MCP server from npm the
  first time. Your browser then loads whatever pages Kerkov opens in it.
- **`kerkov setup opengrep`** downloads the OpenGrep release from GitHub (and
  verifies it against the SHA-256 digest in GitHub's release metadata).

## No telemetry

Kerkov sends no telemetry, analytics, or crash reports of its own — there is no
such code in the source. It goes one step further for its bundled scanner: a
`sast_scan` run clears `SEMGREP_APP_TOKEN` from the subprocess environment and
sets `SEMGREP_SEND_METRICS=off` and `SEMGREP_ENABLE_VERSION_CHECK=0`, so
OpenGrep does not phone home either. Outbound traffic is limited to the provider
conversation and the actions listed above.

## Proving Ground

The engagement database stores private machine IDs and ownership records.
The lab name and IP appear in inventory. Current endpoints enter model
context and may appear in tool calls and conversation history. VirtualBox
stores cloned disks under `~/.kerkov/labs/`. Downloads and extraction use
temporary storage. Docker manages its own image cache and volumes.

Host-only guests can reach services listening on the host adapter. Restrict
those services and keep network sharing disabled. For Docker labs without
a direct route, Kerkov binds forwards to `127.0.0.1`. Other local processes
can use them. Each connection uses a temporary read-only helper in the
container's network namespace with no host mounts or Docker logging.
It connects to the container's loopback, so the service must listen there
or on all interfaces. Each lab supports eight concurrent connections of up
to five minutes each. Closing the session closes its forwards and leaves
the lab running. Remove unwanted labs before retiring their engagement.

## The web console

The optional web console is an alpha preview with no authentication; it binds
loopback only and must not be exposed to a LAN, tunnel, or reverse proxy. Its
isolation model — the access token, allowed hosts, and why it refuses non-local
origins — is documented in the
[Security Boundary section of the web architecture page](../concepts/web-architecture.md#security-boundary).

## Related

- [Responsible use](responsible-use.md) — scope, authorization, and the approval
  control surface.
- [Knowledge base](../concepts/knowledge-base.md) and
  [findings ledger](../concepts/findings-ledger.md) — what is stored, and why
  unmasked.
- [Configuration](../reference/configuration.md) — every path variable above.
