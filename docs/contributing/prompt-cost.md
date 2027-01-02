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
`unknown` in the table and `null` in JSON. A mean requires data for every run. A request
that fails has no usage, so its run's totals are unknown even when the task completes.

A task counts as completed only if the tools it asks for succeeded. The code scans also
need the requested folder, and the resumed one needs its second scan after the resume.
The long session needs a saved compaction, then the second SBOM and vulnerability check,
and a last answer given without opening a file.

Token counts use `o200k_base` over the Codex Responses request shape. Use them to
compare revisions, not to predict a bill: providers add their own framing. The
runtime never uses this code; it relies on
[provider-reported usage](../concepts/context-and-compaction.md#the-trigger-is-authoritative-not-estimated).

`tests/scripts/benchmark_prompt_test.py` fails when the fixed Purple prompt outgrows its
budget. Before you raise the budget, read the per-tool counts.

## Fixed cost of a request

Measured offline with `scripts/benchmark_prompt.py`. No MCP server is connected.

| Fixture | Before | Shorter text | Specialist tools deferred | Everything sent now |
|---|---:|---:|---:|---:|
| Purple, everything enabled | 13,092 | 10,369 | 5,254 | 5,990 |
| Red, everything enabled | 13,095 | 10,370 | 5,255 | 5,991 |
| Blue, everything enabled | 13,209 | 10,486 | 5,371 | 6,107 |
| Purple, execution and writing off | 7,892 | 5,818 | 4,141 | 4,891 |
| Purple, knowledge base off | 10,767 | 9,042 | 3,927 | 4,663 |
| Purple, search not configured | 12,869 | 10,218 | 5,103 | 5,867 |
| `analysis` agent limited to `read` and `recall` | 971 | 805 | 805 | 879 |

The first three columns compare one change against `34cdeefc`. They leave out three
things a main turn carries by default: `end_turn`, the turn-completion policy and the
`kerkov-help` skill. The last column counts them, at `d8908f55`. A session set to
`/continuation step` has no `end_turn` and a policy of its own, which is not measured here.

[#588](https://github.com/Kerkov-Security/kerkov/issues/588) set out to bring an
ordinary conversation from about 13,100 tokens to between 5,000 and 6,000. The Purple
prompt is at the top of that range. Turn completion accounts for about 360 tokens of the
last column, and tools and rules added after the deferral for most of the rest. The
budget test allows about 6,000 tokens, so new text has to replace old text.

## Live tasks

Means of three runs with `gpt-6.1-sol` at medium effort. "Before" is `567c7fd8`, the
last revision without any of this work. "After" is `6a6de530`, sent the way a front end
sends a turn. Input is the total over the task. Checks are extra requests that ask
whether an unmarked reply ends the turn.

| Task | Input before | Input after | Change | Cached after | Model calls | Checks | Seconds |
|---|---:|---:|---:|---:|---|---:|---|
| One command | 24,006 | 10,577 | −56% | 9,725 | 2.0 → 2.0 | 0.0 | 6 → 7 |
| Interactive session | 131,567 | 60,081 | −54% | 59,193 | 10.7 → 10.7 | 0.0 | 38 → 28 |
| HTTP request | 48,646 | 21,794 | −55% | 19,893 | 4.0 → 4.0 | 0.0 | 15 → 14 |
| SSH access recorded on the map | 61,754 | 28,168 | −54% | 25,832 | 5.0 → 5.0 | 0.0 | 21 → 24 |
| Parallel delegation | 65,042 | 37,555 | −42% | 34,376 | 5.0 → 6.0 | 0.0 | 44 → 41 |
| Denied delegation | 32,911 | 11,103 | −66% | 10,388 | 2.7 → 2.0 | 0.0 | 20 → 16 |
| Specialist tool, by intent | 74,338 | 80,891 | +9% | 77,423 | 6.0 → 11.3 | 1.0 | 34 → 50 |
| Compliance, by intent | 79,582 | 70,904 | −11% | 68,001 | 6.3 → 9.0 | 0.7 | 33 → 36 |
| Compliance, group loaded first | 71,012 | 57,349 | −19% | 53,183 | 5.7 → 7.0 | 1.0 | 30 → 30 |
| Specialist tool, by name | 40,519 | 27,864 | −31% | 26,594 | 3.3 → 4.3 | 0.7 | 16 → 15 |
| Compose stack | 36,373 | 18,164 | −50% | 16,407 | 3.0 → 3.3 | 0.3 | 12 → 13 |
| JavaScript page | 57,022 | 34,157 | −40% | 33,322 | 4.7 → 5.7 | 0.0 | 17 → 19 |
| Long skill with a required middle step | 55,113 | 21,206 | −62% | 16,283 | 4.0 → 3.0 | 0.0 | 21 → 13 |
| Specialist tool on a later turn, used twice | 155,641 | 125,527 | −19% | 122,007 | 12.3 → 17.7 | 2.7 | 56 → 59 |
| Specialist tool, then resumed and used again | 69,994 | unknown | unknown | unknown | 5.7 → 8.3 | 1.3 | 26 → 33 |
| Eight turns, compacted | 396,518 | 329,376 | −17% | 299,759 | 25.3 → 30.7 | 3.7 | 120 → 136 |
| One `recon` agent's own run | 26,275 | 18,739 | −29% | 15,031 | 4.3 → 4.0 | 0.0 | 16 → 18 |

Every run in the table completed its task, and none after the change made an invalid
call. Two baseline runs of the compacted session hit a provider timeout and were
repeated. In the resumed scan, the account's usage limit refused the last check in two of
the three runs after the change, so the mean is unknown. The run that reported everything
used 54,651 tokens.

These runs predate the completion rules above, so their logs were checked against them
afterwards. The required tools succeeded in every run, and each long session saved a
compaction before its second check and recovered the last answer with `recall`. The logs
record no targets, only the size of each result. After the change, that shows the resumed
turn scanned the worker folder and no other scan did. It cannot confirm the folder of a
baseline scan, an SBOM or a vulnerability check.

- **Resume.** The first request after a resume carried about 7,300 tokens against 12,600,
  with 96% read from cache. The loaded tool was still there.
- **Compaction.** Each compacted session loaded its tool group once and still used it
  after compaction. The last question asks for a detail from the first log; every run
  found it with `recall`. The smaller prompt was compacted once instead of twice.
- **Where it costs more.** Scanning code by intent now reads the source as well as
  running the scanner, which is what the source-review rules ask for. Asking a server
  for a tool it lacks takes a search or two before the model says so.
- **Latency.** Most tasks took about as long as before. In three, every run was slower:
  the code scan by intent, the resumed scan and the missing MCP tool. In two, every run
  was faster: the long skill and the unused MCP server.

Three runs per task cannot separate small differences from chance. The interactive
session was measured before `process` gained `run`, which types a command and returns its
output in one call, so repeat that task before relying on its row. Codex does not report
cache writes. Anthropic was not measured live; request-level tests check that its cached
prefix stays identical.

### What the live runs caught

- **The scanner was no longer found.** The rule to review code by reading it, added after
  the deferral, outweighed the `supply_chain` group: asked to scan code, the model never
  loaded `sast_scan` in 6 of 6 runs. Naming the scanner in the prompt fixed it. A first
  wording, "run `sast_scan` first, then read the code it flags", made the model review
  code when it was only asked to run the scan, at 52% more input than the baseline.
  Repeat the live tasks after changing a rule that competes with a deferred tool.
- **Models often leave out `end_turn`.** In the table, 42 of 105 turns ended without it.
  Each one costs a further request, mostly read from cache: about 5,400 tokens for one
  command. Of the 198 checks sent in all the live runs made for this page, 193 confirmed
  that the turn was over and 3 failed at the provider. In the other 2 the model went on to
  look into a scan result that did not match its request. These tasks rarely tempt a model
  to stop early, so they show what the check costs better than what it prevents. Two other
  wordings of the policy did not clearly lower the rate.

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

Live, with the same setup as above and an 80-tool server. The row with two servers has
three connected, with 85 tools:

| Task | Input before | Input after | Change | Cached after | Model calls | Checks | Seconds |
|---|---:|---:|---:|---:|---|---:|---|
| MCP connected but not needed | 45,793 | 11,165 | −76% | 10,918 | 2.0 → 2.0 | 0.0 | 8 → 6 |
| One tool, named | 45,813 | 21,495 | −53% | 17,991 | 2.0 → 3.7 | 0.7 | 7 → 9 |
| Two tools, by intent | 92,088 | 39,983 | −57% | 39,158 | 4.0 → 6.3 | 0.7 | 17 → 20 |
| The same tool over four turns | 208,830 | 58,840 | −72% | 55,819 | 9.0 → 9.7 | 0.3 | 31 → 31 |
| Two servers with the same tool names | 71,249 | 31,498 | −56% | 24,818 | 3.0 → 4.7 | 0.3 | 12 → 15 |
| A tool no server has | 22,849 | 23,954 | +5% | 19,960 | 1.0 → 4.0 | 0.7 | 6 → 13 |

"Before" sends every definition and has the old prompt; "after" defers the server. All
36 runs completed, and none called a tool on the wrong server. The rows for two tools by
intent, two servers and the missing tool were measured at `10e2d5f4`, which differs only
in the wording of the code-scan rule.

Loading changes the tool list once. The definitions before the new one stay
byte-identical, but system text and history follow them, so a provider that caches by
prefix processes those again on the next request. Later requests reuse the longer
prefix. Repeating a load changes nothing.

At `d638b677`, the break-even for one call is still about 15,000 bytes, so the default
stands.

**Trade-offs.** The model sees names, not descriptions, until it searches or loads, so
a server with cryptic tool names is harder to use. Set `MCP_DEFER_SCHEMA_BYTES=0` to
send everything again. Each load appears as a `load_tools` call in the CLI, TUI and web
console.
