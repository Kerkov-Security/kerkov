# Prompt cost

Every request carries Kerkov's system prompt and the definition of every visible tool,
so their size is paid on each step of each turn. This page explains how to measure it,
what the measurements showed and which decisions rest on them.

## Measure it

```bash
uv run --with tiktoken==0.14.0 python scripts/prompt_cost fixed
uv run --with tiktoken==0.14.0 python scripts/prompt_cost replay
uv run --with tiktoken==0.14.0 python scripts/prompt_cost mcp
```

| Command | Reports |
|---|---|
| `fixed` | The first request, by tool and by section of system text, for each mode, for settings that remove tools, and for an agent |
| `replay` | The stored size of fixed tool results, a 12-request conversation and the injected ledger. `--no-kb` turns the knowledge base off |
| `mcp` | Synthetic MCP servers of several sizes, sending every definition against loading on demand |
| `live` | Scripted tasks against a real Codex model, with canned tool results. Uses your account's quota |

The offline commands need no key and read none of your settings, transcripts or
credentials. To compare revisions, save one run and pass it to the next:

```bash
PYTHONPATH=../kerkov-main/src python scripts/prompt_cost fixed --save before.json
python scripts/prompt_cost fixed --before before.json
```

Token counts use `o200k_base` over the Codex Responses request shape. Use them to
compare revisions, not to predict a bill: providers add their own framing, and the live
runs below report slightly fewer tokens. `--tokenizer bytes` needs no download. The
runtime never uses this code; it relies on
[provider-reported usage](../concepts/context-and-compaction.md#the-trigger-is-authoritative-not-estimated).

`tests/cli/prompt_cost_test.py` fails when the fixed Purple prompt outgrows its byte
budget. Before you raise the budget, read the per-tool table.

## Fixed cost of a request

Measured offline against revision `e01ee2ee`. No MCP server is connected.

| Fixture | Before | Shorter text | Specialist tools deferred | Now |
|---|---:|---:|---:|---:|
| Purple, everything enabled | 13,036 | 10,273 | 5,154 | 5,185 |
| Red, everything enabled | 13,039 | 10,274 | 5,155 | 5,186 |
| Blue, everything enabled | 13,153 | 10,390 | 5,271 | 5,302 |
| Purple, execution and writing off | 7,871 | 5,757 | 4,076 | 4,107 |
| Purple, knowledge base off | 10,711 | 8,946 | 3,840 | 3,858 |
| Purple, search not configured | 12,813 | 10,122 | 5,003 | 5,034 |
| `recon` agent | 6,327 | 4,342 | 4,369 | 4,369 |
| Purple, compliance group loaded | — | — | 7,551 | 7,582 |
| Purple, every group loaded | — | — | 10,509 | 10,540 |

In the Purple prompt, tool definitions went from 10,927 to 3,748 tokens and system text
from 2,109 to 1,437. The last column also includes the ledger rule described below and
MCP support in `load_tools`.

## Live tasks

Means of three runs with `gpt-6.1-sol` at medium effort. Input is the total over the
task. Every run listed completed its task.

| Task | Input before | Input after | Cached after | Model calls | Seconds |
|---|---:|---:|---:|---|---|
| One command | 23,964 | 9,263 | 4,585 | 2.0 → 2.0 | 6 → 5 |
| Interactive session | 131,335 | 46,038 | 40,796 | 10.7 → 9.3 | 20 → 21 |
| HTTP request | 48,523 | 19,134 | 15,052 | 4.0 → 4.0 | 9 → 11 |
| SSH access recorded on the map | 57,458 | 24,980 | 20,883 | 4.7 → 5.0 | 16 → 16 |
| Parallel delegation | 58,977 | 31,216 | 26,007 | 4.7 → 5.7 | 25 → 34 |
| Denied delegation | 24,536 | 9,782 | 8,576 | 2.0 → 2.0 | 15 → 15 |
| Specialist tool, by intent | 74,493 | 50,891 | 46,614 | 6.0 → 8.3 | 30 → 27 |
| Compliance, by intent | 74,232 | 51,729 | 49,346 | 6.0 → 7.3 | 28 → 28 |
| Specialist tool, by name | 40,451 | 29,230 | 28,506 | 3.3 → 5.0 | 11 → 13 |
| Compose stack | 53,081 | 17,745 | 17,145 | 4.3 → 3.7 | 16 → 10 |
| JavaScript page | 61,057 | 26,501 | 24,331 | 5.0 → 5.0 | 15 → 13 |
| Long skill with a required middle step | 60,390 | 19,237 | 13,741 | 4.3 → 3.0 | 15 → 9 |
| Specialist tool on a later turn, used twice | 164,438 | 95,677 | 91,496 | 13.0 → 15.0 | 52 → 45 |
| Specialist tool, then resumed and used again | 57,006 | 44,809 | 41,981 | 4.7 → 7.3 | 17 → 22 |
| One `recon` agent's own run | 24,243 | 15,054 | 10,629 | 4.0 → 3.7 | 12 → 12 |

After a resume, the first request carried about 6,600 tokens against 12,300 before, with
about 96% read from cache. The loaded tool was still there, so no run loaded it again.

Three runs per task cannot separate small differences from chance. What the runs show:

- No run on the current code made an invalid call or used a wrong tool name.
- The first shortened prompt led the model to spend extra calls on `ledger` writes.
  Rewording the ledger rule to say what to record brought denied delegation back from
  3.0 calls to 2.0. Parallel delegation still writes more entries than before (about 11
  tool calls against 5), and its input is still 47% lower.
- Loading adds about one model call. Entering compliance through its workflow, which
  loads the group first, took 5.7 calls and 41,709 tokens, against 7.3 and 51,729 for
  finding it by intent.
- Cache writes are not reported by Codex. Anthropic was not measured live; request-level
  tests check that its cached prefix stays identical.

## Decision: which tools are deferred

| Group | Tokens per request before | Decision |
|---|---:|---|
| Compliance and Ansible | 2,401 | Deferred. Rare outside its workflow, which loads it first |
| Supply chain and SAST | 1,420 | Deferred. Needs separately installed scanners |
| Browser | 683 | Deferred. Live runs loaded it when a page needed JavaScript |
| Proxy (`zap`) | 485 | Deferred. Checked with a scripted model, not a live one |
| Containers | 376 | Deferred. Live runs delegated Compose work to `container-operator`, which always has the tool |

`exec`, `process`, `read`, `write`, `http`, `web_search`, `read_url`, `cve_lookup`,
`ledger`, `recall`, `skill_lookup`, `delegate` and `agent_wait` stay visible. Ordinary
tasks use them or the system prompt refers to them, so deferring them would trade a
small saving for an extra call in most conversations.

## Decision: tool results in history

`replay` stores the same results before and after:

| Stored result | Before | After |
|---|---:|---:|
| HTTP JSON, short | 160 | 122 |
| HTTP JSON, medium | 1,844 | 965 |
| HTTP JSON, just under the clip limit | 2,608 | 2,540 |
| One agent report | 398 | 284 |
| Three agent reports | 1,680 | 1,050 |
| MCP text, short | 42 | 23 |
| MCP text, medium | 1,037 | 1,018 |
| Controls: HTML page, command output, repeated lines | 96, 51, 108 | 96, 51, 108 |

Over the 12-request conversation, history alone fell from 74,481 to 59,623 tokens. With
the knowledge base off nothing changes, because the dropped copy could not be
recovered. The [knowledge base page](../concepts/knowledge-base.md#what-metadata-the-history-copy-keeps)
lists what is kept.

### The ledger

The [findings ledger](../concepts/findings-ledger.md) is sent on every turn, so its
format was tested as well. Shorter bullets and one pointer for omitted fields take a
typical 34-entry ledger from 649 to 593 tokens. A ledger over the 16,000-byte limit now
fits 319 entries instead of 221; that costs more tokens (6,068 against 5,302) because
the limit is in bytes. Field labels and entry ids were kept, since the model edits
entries by id.

## Decision: MCP servers

Three ways to expose a server were compared: every definition from the start, the whole
server on demand, and single tools on demand, by name or after a search. Offline, for
one 80-tool server (61,506 bytes of definitions):

| Strategy | First request | No MCP call | 1 call | 12 calls |
|---|---:|---:|---:|---:|
| Every definition | 19,629 | 19,629 | 39,533 | 276,627 |
| Load the server | 5,504 | 5,504 | 47,069 | 295,339 |
| Load one tool by name | 5,504 | 5,504 | 17,423 | 102,640 |

Loading a whole server costs more than sending it from the start as soon as one tool is
used, which is why `load_tools` asks for single tools. The break-even for one tool
depends on the server's size. Figures are the change in total input:

| Tools | Definition bytes | No call | 1 call | 4 calls | 12 calls |
|---:|---:|---:|---:|---:|---:|
| 5 | 4,019 | −893 | +4,117 | +2,392 | −2,208 |
| 12 | 9,232 | −2,099 | +1,732 | −3,611 | −17,859 |
| 20 | 15,184 | −3,445 | −936 | −10,317 | −35,333 |
| 40 | 30,968 | −7,089 | −8,160 | −28,473 | −82,641 |

From about 15,000 bytes, deferring wins even when a session makes a single call. The
default of `MCP_DEFER_SCHEMA_BYTES` is therefore 16,000: larger servers are deferred,
smaller ones are sent whole. If cache reads are priced at a tenth of new input, which is
an assumption, the break-even drops to about 9,000 bytes. The higher figure was chosen
because loading also costs a round trip.

Live, with the same model, an 80-tool server and, in the last row but one, three
servers with 85 tools:

| Task | Every definition | Deferred | Model calls | Seconds |
|---|---:|---:|---|---|
| MCP connected but not needed | 31,050 | 9,857 | 2.0 → 2.0 | 6 → 5 |
| One tool, named | 31,049 | 15,253 | 2.0 → 3.0 | 6 → 6 |
| Two tools, by intent | 62,598 | 27,747 | 4.0 → 5.0 | 19 → 14 |
| The same tool over four turns | 158,587 | 48,112 | 10.0 → 9.0 | 27 → 21 |
| Two servers with the same tool names | 49,135 | 24,107 | 3.0 → 4.0 | 10 → 9 |
| A tool no server has | 25,879 | 15,487 | 1.7 → 3.0 | 7 → 10 |

All 36 runs completed, and none called a tool on the wrong server.

Loading changes the tool list once. The definitions before the new one stay
byte-identical, but system text and history follow them, so a provider that caches by
prefix processes those again on the next request. Later requests reuse the longer
prefix. Repeating a load changes nothing.

These figures already include the other changes on this page. For the whole effect with
an 80-tool server connected, the first request goes from a projected 27,456 tokens (the
old prompt plus the server's definitions) to a measured 5,504.

**Trade-offs.** The model sees names, not descriptions, until it searches or loads, so
a server with cryptic tool names is harder to use. Set `MCP_DEFER_SCHEMA_BYTES=0` to
send everything again. Each load appears as a `load_tools` call in the CLI, TUI and web
console.
