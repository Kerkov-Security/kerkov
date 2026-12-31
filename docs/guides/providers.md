# Providers and Models

Kerkov works with the model you prefer. Seven named providers are supported, plus
any other OpenAI-compatible endpoint, and you switch between them — and between models within a provider — at runtime without
changing anything else about the workflow.

| Provider | Aliases | Authentication |
|---|---|---|
| `anthropic` | `claude` | API key |
| `gemini` | `google`, `google-gemini` | API key |
| `nvidia` | `nim`, `nvidia-nim` | API key (NVIDIA NIM) |
| `openrouter` | `open-router` | API key |
| `deepseek` | — | API key |
| `ollama` | — | Local server URL; no key by default |
| `codex` | `openai-codex` | Browser-based OAuth sign-in, or [your ChatGPT plan](#sign-in-with-a-chatgpt-plan) |
| `custom` | `openai-compatible` | Your endpoint's URL; API key if it needs one |

## Choosing a provider

Set the startup provider with `LLM_PROVIDER` (default `gemini`), or switch in a
session:

```text
kerkov › /provider
kerkov › /provider claude
```

With no argument, [`/provider`](../reference/slash-commands.md#providers-and-models)
opens a picker and highlights the active provider. If none is active, the
terminal picker highlights the startup provider. Both the picker and the web
console's **Manage providers** panel recognize the aliases in the table.
For example, `LLM_PROVIDER=openai-compatible` selects **Custom** and uses
`DEFAULT_CUSTOM_MODEL` as its default model.

When you save a provider, the terminal and web console warn if `LLM_PROVIDER`
would change your selection on restart. Use the full name or a listed alias.
For example, `openai-compatible` and `custom` are equivalent, and `llama`
is an unknown provider. Model IDs remain case-sensitive.

Selecting **codex** starts browser
sign-in when it's needed; the resulting tokens are stored under
`CODEX_STATE_PATH` and refreshed automatically. The picker's second Codex row
[signs in with your ChatGPT plan](#sign-in-with-a-chatgpt-plan) instead.

## Choosing a model

Each provider has a default model (see the
[configuration reference](../reference/configuration.md#provider-and-model-selection)).
Change it with [`/model`](../reference/slash-commands.md#providers-and-models),
or set a `DEFAULT_<PROVIDER>_MODEL` variable:

```text
kerkov › /model
kerkov › /model claude-sonnet-4-5-20250929
```

The picker lists what the current provider offers; switching provider resets the
model to that provider's default unless you pick another.

## Reasoning effort

`REASONING_EFFORT` sets how much the model reasons before it answers: `low`,
`medium` (the default), `high`, `xhigh` or `max`. Higher levels help with steps
that need judgement, such as choosing the next move from scan output. They also
cost more output tokens and take longer, because reasoning is billed as output.

Kerkov translates the level into each provider's own field and rounds it to the
nearest one the model accepts, for example `xhigh` to `high`. If a model has no
effort control, Kerkov leaves the field out. If the API rejects the setting
before any text arrives, Kerkov retries once without it and leaves it out for
that model for the rest of the session.

| Provider | What Kerkov sends |
|---|---|
| `anthropic` | `output_config.effort`, limited to the levels the Models API lists for the model. |
| `codex` | `reasoning.effort`, limited to the levels in the account's model catalog. |
| `gemini` | `thinking_level` on Gemini 3 and later. Gemini 2.5 takes a cap on thinking tokens instead: 1,024 for `low`, 8,192 for `medium` and 24,576 from `high` up. |
| `openrouter` | `reasoning.effort`, limited to the levels OpenRouter lists for the model. This turns reasoning on for models that leave it off by default. |
| `deepseek` | `reasoning_effort` as `low`, `high` or `max`. Both `medium` and `xhigh` become `high`. With tools enabled, Kerkov disables thinking and omits effort if a prior reply lacks reasoning, as can happen after switching providers. |
| `ollama` | `think`, as a level for models that list them. For models that can only turn thinking on or off, `low` turns it off and every other level turns it on. |
| `nvidia` | `reasoning_effort` for gpt-oss models only. |
| `custom` | `reasoning_effort` if you set `CUSTOM_ACCEPTS_REASONING_EFFORT=true`. |

Use `/effort` in the CLI or terminal UI to pick a level, or `/effort high` to set
one directly. The change applies from the next turn. Press `esc` in the picker to
keep the level and see what the current model is sent. The terminal UI also opens
a picker on `ctrl+x e`. The web console has a selector beside the model, and
`/effort` there shows the level. The choice is saved for future sessions;
`REASONING_EFFORT` in the environment or a `.env` file overrides it at startup,
and `/effort` tells you when it does.

Agents start at the main conversation's level, or at `AGENT_REASONING_EFFORT` if
you set it, and keep that level until they finish. With `/model auto`, small
tasks use `low` and medium tasks use `medium`. Compaction summaries always use
`low`. `/usage` lists calls by the level each one was sent.

Reasoning counts toward `MAX_RESPONSE_TOKENS`, so a low cap can cut off replies
at high levels. On Anthropic, changing the level invalidates cached conversation
history, and the next turn writes the cache again.

## Sign in with a ChatGPT plan

The `codex` provider has two sign-ins. The default one uses the Codex CLI's
client. The other is
[OpenAI's documented flow](https://developers.openai.com/siwc/token-sharing-open-source)
for apps you run yourself, which OpenAI offers as a preview. Requests then use
your ChatGPT plan or credits balance. Kerkov itself charges nothing.

```text
kerkov › /provider codex plan
kerkov › /provider codex browser
```

`/provider codex plan` opens your browser. Allow Kerkov to use your plan, and the
page returns you to Kerkov. The first sign-in registers Kerkov with your ChatGPT
account; later ones reuse that registration. In the web console, choose
**Continue with ChatGPT** under **Manage providers**.

You can be signed in to both. Each keeps its own tokens, and Kerkov never sends
one sign-in's token to the other's service. Your last choice is saved for future
sessions, and [`/auth`](../reference/slash-commands.md#auth) lists both. Kerkov
never moves to another sign-in or API key when a request fails.

Review or limit usage in
[ChatGPT usage settings](https://chatgpt.com/settings/usage). When you reach a
limit, Kerkov shows that link and stops the turn.

`/logout codex plan` revokes the sign-in at OpenAI and removes the tokens. If
OpenAI does not confirm it, Kerkov removes them anyway and tells you.

### Sign in on a remote machine

The browser must reach Kerkov's callback on `127.0.0.1:1455`. If Kerkov runs on a
VM or server, use one of these:

- **Forward the port.** Connect with
  `ssh -L 1455:127.0.0.1:1455 <user>@<host>`, run `/provider codex plan` there,
  and open the printed link in your own browser. For the web console, forward its
  port as well.
- **Paste the callback.** In the terminal CLI, open the printed link in any
  browser and sign in. The last page fails to load. Once Kerkov stops waiting,
  after five minutes, paste the full URL from the address bar. A bare code is not
  enough for a first sign-in, because the URL also carries Kerkov's client ID.
- **Move a sign-in.** Sign in on your own computer, then move `auth-plan.json` to
  the same place on the other machine and keep it readable only by you. Do not
  copy `auth-plan-host.json`, which identifies one machine. Use a sign-in on one
  machine at a time: renewing it on one ends it on the other.

[Configuration](../reference/configuration.md#chatgpt-plan-sign-in) lists the
file locations and settings.

## OpenAI Daybreak

[Daybreak](https://help.openai.com/en/articles/20001258-openai-daybreak-trusted-access)
reduces refusals on authorized security work for accounts OpenAI has approved.
Kerkov requests it only through the **codex** provider, and it is not requested
unless you turn it on:

```text
kerkov › /daybreak
kerkov › /daybreak on
```

`/daybreak` alone shows the setting and what your account offers for the current
model. `on` requests the tier OpenAI lists for that model, so there is no Blue or
Red setting: general models use Blue, and the dedicated cyber models use Red if
your organization is approved for it. If the model has no Daybreak tier on your
account, Kerkov says which models do and leaves the setting unchanged. The
default Codex model may be one that needs Red approval.

`off` requires standard safeguards. You can select it offline. Kerkov sends
your prompt only if the Codex catalog lists standard safeguards for the model.
If the catalog is unavailable or the model lacks that information, the request
stops and `off` stays selected. The default, `auto`, leaves the choice to OpenAI.

The setting applies to new requests and agents. Kerkov saves it in
`~/.kerkov/settings.json` for future terminal and web sessions.
[`CODEX_DAYBREAK`](../reference/configuration.md#codex-oauth) in the environment
or a trusted `.env` overrides the saved choice at startup, and `/daybreak` tells
you when it does.

While it is `on`, a request to a model without a Daybreak tier fails instead of
running without it. This includes models that `/model auto` picks for agents.

Daybreak does not change Kerkov's approvals or widen your scope. You remain
responsible for authorization to test each target and for OpenAI's terms, which
prohibit customer-facing use and sharing access with third parties.

## Custom endpoints

The `custom` provider talks to any server that implements the OpenAI
chat-completions API: a hosted service without its own entry above, a gateway, or
a local server.

```text
kerkov › /provider custom
```

Kerkov asks for five things and checks them before switching:

1. **Endpoint URL**, the address before `/chat/completions`. It usually ends in
   `/v1`. `http://` is accepted only for a server on this computer, because
   requests carry engagement data, including captured credentials.
2. **API key**. Press Enter if the server needs none. Keys are stored per
   endpoint, so changing the URL never sends one service's key to another.
   `CUSTOM_API_KEY` from the environment belongs to the `CUSTOM_BASE_URL` set
   beside it, and no other endpoint receives it.
3. **Model**, chosen from the server's list or entered by hand. Kerkov sends
   a one-word test request to confirm the model answers.
4. **Context window**. Kerkov offers the size the server reports, if any. Enter a
   smaller number to compact sooner and spend less per call.
5. **Prompt caching**. Answer yes if the service caches a repeated prompt
   prefix, usually advertised as cached or discounted input tokens. Kerkov then
   sends the changing findings ledger last, so later turns read the rest from
   the cache. Otherwise the ledger stays near the top, where the model weighs it
   most. If you are not sure, answer no.

The URL, model, context window and caching answer are saved in
`~/.kerkov/settings.json`; the key
goes to your credential store. Run `/provider custom` again to change them.
`/auth` and `/logout` with the `custom` target manage the key of the endpoint in
use, or of the configured one when another provider is active.

To try an unlisted model in the CLI or TUI, open `/model` or `/models` and
choose **Type a model ID…**. This option stays available if the current
endpoint's model list fails to load or times out. Kerkov checks a new ID by
sending only “Hi” to that endpoint. Cancelling or failing the check leaves the
active model and routing unchanged. A successful switch lasts for this session and keeps
your configured context limit. You can even enter a model named `auto` here.
The command `/model auto` still enables automatic routing for future delegates.

| Server | Typical URL |
|---|---|
| vLLM | `http://localhost:8000/v1` |
| LM Studio | `http://localhost:1234/v1` |
| llama.cpp server | `http://localhost:8080/v1` |
| LiteLLM proxy | `http://localhost:4000/v1` |

Kerkov reads reply text from plain strings and lists of text parts, including
when the server streams the reply. The server must support tool calls for the
selected model, or Kerkov can only chat.

Setup warns when the server omits a usable prompt token count. Without
that count, Kerkov cannot measure context size or compact the conversation.
Missing or malformed usage data leaves the reply intact. Any valid total
still counts toward session usage, even if the server omits cache details.

Set `CUSTOM_REPLAYS_REASONING=true` in the environment or Kerkov's own `.env`
if the model rejects follow-up requests that omit its `reasoning_content`, as
DeepSeek's thinking models do. Set `CUSTOM_ACCEPTS_REASONING_EFFORT=true` there
if the model takes `reasoning_effort`; see [Reasoning effort](#reasoning-effort).

A hosted service receives everything the conversation holds, including captured
credentials, so review its data retention terms before client work. Some
services also run their own server-side tools, such as web search; Kerkov does
not request them, and anything a service runs on its own is outside Kerkov's
approvals.

In the web console, choose **Custom** under **Manage providers** and fill in the
same five values.

## Credentials

API keys are entered at a **masked prompt** — with [`/auth`](../reference/slash-commands.md#auth),
or automatically the first time you select a provider that needs one — so they
never enter the conversation or logs. Kerkov validates a key before saving it to
your OS keyring (or a user-only file on headless systems).

Environment variables remain available for CI and non-interactive use: set
`ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`,
`DEEPSEEK_API_KEY`, and the rest as listed in the
[configuration reference](../reference/configuration.md#provider-credentials-and-endpoints).

Remove a stored credential with [`/logout`](../reference/slash-commands.md#auth).

In the [web console](web-console.md#providers-and-models), **Manage providers**
offers API-key entry, connection testing, and Ollama and custom endpoint settings. Use
**Save as default** in the model picker to persist a startup provider/model.
For Codex, choose **Sign in with ChatGPT**, or **Continue with ChatGPT** to
[use your plan](#sign-in-with-a-chatgpt-plan), and follow **Continue to ChatGPT**.
Use a browser on the same computer as Kerkov to receive the local callback.

## Provider notes

- **Ollama** talks to a local server at `OLLAMA_BASE`
  (`http://localhost:11434` by default) and needs no key. Point it at a remote
  Ollama by changing that URL. Kerkov requests a 32,768-token context window, or
  the model's maximum if that is smaller; set `OLLAMA_NUM_CTX` to change it. The
  tool definitions and system prompt alone take roughly 8,000–12,000 tokens, so
  leave room above that. Larger windows use more memory. A prompt that does not
  fit fails with an error instead of silently losing its tool definitions.
- **NVIDIA NIM**, **OpenRouter**, and **DeepSeek** each have a `*_BASE_URL`
  override for self-hosted or proxied endpoints. OpenRouter also accepts
  `OPENROUTER_HTTP_REFERER` and `OPENROUTER_APP_TITLE` for app attribution.
  Claude (`anthropic/…`) and the Qwen models OpenRouter lists for explicit
  caching (`qwen/qwen3-max`, `qwen/qwen-plus`, `qwen/qwen3.6-plus`,
  `qwen/qwen3-coder-plus`, `qwen/qwen3-coder-flash`) cache only behind
  explicit breakpoints, so Kerkov marks the system prompt and the end of the
  conversation; for Claude it sends the findings ledger as user text after
  them, while workflow instructions keep the system role. Other OpenRouter models, including dated Qwen snapshots, are sent
  unchanged, and so is every request to a custom `OPENROUTER_BASE_URL`.
- **Codex** uses OAuth rather than a key; static client configuration lives in
  `config/codex.json` in the Kerkov checkout (copy from
  `config/codex.example.json`), or in `~/.kerkov/` for an installed Kerkov.
- **Anthropic**: Claude Opus 4.7 and later, Sonnet 5 and later, Haiku 5.5 and
  the Fable and Mythos models reject a temperature, so Kerkov omits it for them,
  including on compaction calls. Opus 5.5, Sonnet 5.5, Haiku 5.5 and Fable and
  Mythos 5.1 and later tie each thinking block to the conversation before it.
  Kerkov moves its per-turn ledger and prompts forward each request, so when the
  API rejects the replayed blocks Kerkov retries once with mismatched blocks
  dropped and keeps dropping them for that model for the rest of the session.

## Context budget

Conversation length is bounded by `MAX_CONTEXT_TOKENS` (default 50000) and
per-response output by `MAX_RESPONSE_TOKENS`; compaction runs at
`COMPACTION_THRESHOLD_PCT` (65%) of the budget. Raise these for longer
conversations, within the selected model's limits and your cost budget. What
survives compaction is covered under [Memory](memory.md).

## Reading token usage

**Context** is the size of the latest measured conversation, including the
prompt and reply. It can shrink after compaction. Until the next measured
reply, the new size is unknown. A missing or zero prompt count also leaves
the size unknown. On a cache hit without a prompt size, the session total
includes the provider's reported total or, if absent, the reported output.
`/usage` shows the cache counts separately and leaves the cost of that call
unknown.

Codex, Ollama and OpenAI-compatible endpoints can return a complete reply
with malformed usage counters. Kerkov keeps the reply and any reliable total.
If an input or output count is invalid and the provider gave no total,
usage for that call stays unknown.

The terminal CLI prints one line when a turn ends or is interrupted, for example
`↩ 3m50s · Context: 40,437 · Turn: 1,480,000 in (97% cached), 6,200 out`.
**Turn** adds up the model calls in that turn. Each call re-sends the
conversation, so a turn with many tool calls shows far more input than the
context holds. `(partial)` at the end means a call was interrupted or did not
report its usage. After the input count, it means a call did not report its
input. Compaction summaries count towards the session total, not the turn. Use
`/usage` for the session total.

**Session total (main only)** adds up the tokens processed by every call in
the main conversation, including repeated history, retries and summaries.
For example, two calls of 1,000 and 1,200 tokens show a context of 1,200
and a session total of 2,200. A new conversation starts at zero. Resuming
restores the saved counts. Opening the same file in the engagement store by
ID or full path uses the same usage history. Renamed copies keep separate
counts, and files outside the store have no local usage history.
If a usage record is damaged or its type or version
is unknown, Kerkov still counts valid records before and after it. A second
usage header in a recovered file also marks a gap in the history. A malformed
optional routing tier appears as `unassigned` in `/usage` and the call's token
counts still contribute. If reading a usage file fails, Kerkov keeps the
counts it already read and continues with the other files. Missing usage
leaves a partial subtotal or `unknown` if no count is available. After a
gap or read failure, context stays unknown until a later
completion reports its size.

In the terminal, `/agents` shows each agent's own session total. Use
`/usage` to compare the main conversation with the combined total for the
engagement and its agents.

## Prompt caching

Every call re-sends the whole conversation. Providers that cache prompts read
an unchanged start of the prompt from their cache, which bills those tokens at
a fraction of the input price and returns the first token sooner. It changes
cost and speed, not what the model sees or how large the context is.

The CLI's end-of-turn line shows the cached share of the turn's input when
every call reports both its input size and its cache reads. The web console shows it as **Cached** under
**Session context**. If the provider reports cache reads without a positive
prompt size, the web console shows the count alone.
An update with only session totals leaves the last cache reading in place.
Providers that do not report cache reads (Ollama, and OpenAI-compatible servers that omit
`prompt_tokens_details.cached_tokens`) show the plain line or **Not reported**,
never zero. `/usage` totals cache reads and writes for an engagement.

Codex routes each request to its cache by a key, which Kerkov sets to the
engagement ID the transcript records. A conversation therefore keeps reading its
own cached prefix after `/resume` or a switch away from Codex and back, and each
agent has its own key. The key travels with the request, never in the prompt.

When a call reads markedly fewer tokens from the cache than the previous call
to the same model, Kerkov reports that the **cache read dropped** and by how
many tokens. The report states the observed drop, not its cause or its cost:
a change early in the prompt or an expired cache entry (providers keep cached
prefixes only for a few minutes without use) can produce it. The call after a compaction is not reported, since compaction
rewrites history by design.
