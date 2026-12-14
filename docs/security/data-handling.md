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
| Session logs | `~/.kerkov/logs/kerkov_<timestamp>.log`, newest 20 kept (`KERKOV_LOGGING_DIR`) |
| MCP server stderr | `~/.kerkov/logs/mcp/<server>.log` (`KERKOV_LOGGING_DIR`) |
| CVE cache | `~/.kerkov/cache/intel` (`INTEL_CACHE_DIR`) |
| VulnHub download cache | `~/.kerkov/cache/vulnhub/<release-id>/` (original VM archives and release metadata, shared by engagements) |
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
- any artifact you pull back with `recall`, and
- the injected findings ledger — **credentials and flags included**.

So against a hosted provider (Anthropic, Gemini, NVIDIA NIM, OpenRouter,
DeepSeek, Codex), every turn transmits the ledger's secrets in cleartext to that
provider, and expanding an artifact that contains harvested credentials
transmits them too. The control is **which provider you point Kerkov at** — a
local Ollama endpoint keeps the conversation on your machine; a hosted API does
not. This is inherent to a model-driven tool, not a Kerkov choice, but it is
easy to forget when a page says "nothing leaves the machine" about storage.

## Other outbound traffic

Kerkov also contacts the network when you use these features.

- **`web_search`** sends your query to Tavily (the commercial API) or to the
  SearXNG instance you configured.
- **`cve_lookup`** calls NVD, CISA-KEV, and EPSS.
- **`read_url` and `http`** contact whatever host you point them at.
- **Lab catalogs** send VulnHub searches, page numbers and release requests
  to `www.vulnhub.com` from the terminal or the web server. For Vulhub
  container labs, the server fetches the public index from
  `raw.githubusercontent.com` and keeps search terms on the Kerkov server.
  With execution enabled, opening a new container lab's details sends the
  selected catalog path to the same host for a compatibility check.
- **Set up & Start** contacts VulnHub and its HTTPS download mirror
  `download.vulnhub.com` for eligible VMs. For container labs Kerkov fetches
  the public manifest again from `raw.githubusercontent.com` and asks
  the local Docker daemon to pull the selected Vulhub image from Docker Hub.
  Browsing alone does not download or run these images.
- **Docker image pulls** also happen the first time Kerkov manages OWASP ZAP
  or SearXNG.
- **`kerkov setup opengrep`** downloads the OpenGrep release from GitHub (and
  verifies it against the SHA-256 digest in GitHub's release metadata).

## No telemetry

Kerkov sends no telemetry, analytics, or crash reports of its own — there is no
such code in the source. It goes one step further for its bundled scanner: a
`sast_scan` run clears `SEMGREP_APP_TOKEN` from the subprocess environment and
sets `SEMGREP_SEND_METRICS=off` and `SEMGREP_ENABLE_VERSION_CHECK=0`, so
OpenGrep does not phone home either. Outbound traffic is limited to the provider
conversation and the actions listed above.

## The web console

Proving Ground stores the Docker container IDs or VirtualBox VM UUID selected
in **My Labs** in a separate table in the engagement knowledge base. These
links stay out of the model's ledger and conversation. The local browser sees
machine names, IDs and power states when you open the picker. Status refreshes
inspect local adapter and network settings for individual linked machines.
The browser receives a network classification and a short explanation.
Raw settings stay on the server. The controls use the server user's
permissions and send no machine data to either catalog.

For automatic setup, the engagement database also holds a private ownership
record. The lab's name, address and progress are visible in inventory and
can appear in model context. Docker stores its own images and volumes.
VirtualBox disk files live under `~/.kerkov/labs/` on the server. Extraction
uses a temporary directory. **Clear cache** removes cached downloads across
engagements and leaves installed disks alone.

Opening a VM release can read matching installation and binding records from
other local engagement databases and check VirtualBox ownership. The picker
shows the machine's reserved address and power state. Reuse shares the actual
VM, including changes inside the guest. The new engagement gets a link and
its own inventory entry. The original engagement retains removal rights.
Closing a tab or deleting an engagement does not
uninstall a running lab. Use **Stop** and **Remove** before retiring its
engagement.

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
