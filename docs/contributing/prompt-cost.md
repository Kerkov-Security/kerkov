# Prompt cost

Every request carries Kerkov's system prompt and the definition of every visible tool,
so their size is paid on each step of each turn. This page explains how to measure it,
what the measurements showed and which decisions rest on them.

## Measure it

| Script | Reports |
|---|---|
| [`scripts/benchmark_prompt.py`](testing.md#measuring-fixed-prompt-size) | The first request, by tool and by section of system text. `scripts/compare_prompt.py` turns two runs into a table |
| [`scripts/benchmark_history.py`](../concepts/knowledge-base.md#measuring-replay-cost) | What stored tool results add to later requests |
| `scripts/prompt_cost mcp` | Synthetic MCP servers of several sizes, sending every definition against loading on demand |
| `scripts/prompt_cost live` | Scripted tasks against your configured provider, with canned tool results. Uses your account's quota |

```bash
uv run --with tiktoken==0.12.0 python scripts/prompt_cost mcp --part catalogs
uv run --with tiktoken==0.12.0 python scripts/prompt_cost mcp --part break-even
```

The two parts are independent, so run them side by side. Everything except `live` works
offline, needs no key and reads none of your settings, transcripts or credentials.

The live benchmark resolves your configured provider and saved credentials before
switching to a temporary home. Missing usage or cache measurements appear as
`unknown` in the table and `null` in JSON. A mean requires data for every run.

Token counts use `o200k_base` over the Codex Responses request shape. Use them to
compare revisions, not to predict a bill: providers add their own framing. The
runtime never uses this code; it relies on
[provider-reported usage](../concepts/context-and-compaction.md#the-trigger-is-authoritative-not-estimated).

`tests/scripts/benchmark_prompt_test.py` fails when the fixed Purple prompt outgrows its
budget. Before you raise the budget, read the per-tool counts.

## Fixed cost of a request

Measured offline with `scripts/benchmark_prompt.py` against `34cdeefc`. No MCP server is
connected. The middle column shows the shorter text with every tool still visible. The
fixture leaves out `end_turn` and the continuation prompt, which are the same before and
after.

| Fixture | Before | Shorter text | Specialist tools deferred |
|---|---:|---:|---:|
| Purple, everything enabled | 13,092 | 10,369 | 5,254 |
| Red, everything enabled | 13,095 | 10,370 | 5,255 |
| Blue, everything enabled | 13,209 | 10,486 | 5,371 |
| Purple, execution and writing off | 7,892 | 5,818 | 4,141 |
| Purple, knowledge base off | 10,767 | 9,042 | 3,927 |
| Purple, search not configured | 12,869 | 10,218 | 5,103 |
| `analysis` agent limited to `read` and `recall` | 971 | 805 | 805 |

In the Purple prompt, tool definitions went from 10,962 to 3,783 tokens and system text
from 2,130 to 1,471.

## Live tasks

These runs used `45d0cc62`, before it was merged with the
[history changes](../concepts/knowledge-base.md#what-gets-saved-once) from #610, and
compare it with `e01ee2ee`. Repeat them before relying on a small difference.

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

The `scoring` group (`cvss_calculate`) came later and was deferred from the start, because
only some conversations score a finding. Measured against `99f3a082`, its line in
`load_tools` adds 17 tokens to each request of the main assistant, and its definition adds
199 once loaded. In four live tasks with the Codex provider that needed a score and did not
name the tool, the model loaded it each time.

`exec`, `process`, `read`, `search_files`, `write`, `http`, `web_search`, `read_url`, `cve_lookup`,
`ledger`, `recall`, `skill_lookup`, `delegate` and `agent_wait` stay visible. Ordinary
tasks use them or the system prompt refers to them, so deferring them would trade a
small saving for an extra call in most conversations.

## Decision: MCP servers

Three ways to expose a server were compared: every definition from the start, the whole
server on demand, and single tools on demand, by name or after a search. Offline at
`911bca49`, for one 80-tool server (61,506 bytes of definitions):

| Strategy | First request | No MCP call | 1 call | 12 calls |
|---|---:|---:|---:|---:|
| Every definition | 19,629 | 19,629 | 39,554 | 278,265 |
| Load the server | 5,504 | 5,504 | 47,090 | 296,977 |
| Load one tool by name | 5,504 | 5,504 | 17,444 | 104,278 |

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
