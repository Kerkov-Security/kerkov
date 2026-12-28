# Architecture diagrams

!!! note "Contributor-facing"
    These diagrams use Python class names so you can find each component in the
    source. To run Kerkov, start with [Get started](../get-started/install.md).

## Component map

Start with `ConversationEngine` in the center. Each caller across the top runs
the same loop with its own `LoopSession`. Solid arrows show calls. Dashed arrows
highlight the responses that drive the next decision.

[![KerkovCLI, TuiHost, WebKerkovSession and AgentRunner call ConversationEngine. The engine coordinates the provider, approval, tools, output and engagement memory.](../assets/component-map.svg)](../assets/component-map.svg)

[Open the full-size component map (SVG)](../assets/component-map.svg)

- **Starting a turn.** The CLI and web console use `SessionKernel.build_loop_session()`
  to assemble the history, provider, tools and other dependencies. `TuiHost`
  inherits the CLI path. [`AgentRunner`](agent-subsystem.md) builds its own
  session with a restricted tool set.
- **Running the loop.** `BaseLLMProvider` can return text or request a tool.
  The engine checks `ApprovalStrategy` before calling a tool such as `ReadTool`.
  `OutputSink` carries progress, tool results and replies to the caller's UI or
  agent buffer.
- **Remembering the work.** `EngagementStore` saves the transcript. With the
  [knowledge base](knowledge-base.md) enabled, Kerkov also archives original
  tool output for search and supplies [ledger facts](findings-ledger.md) to the
  model. The transcript can contain a shorter version of the output.

## One turn over time

Suppose you ask the CLI, **“What does `notes.txt` say?”** Read the diagram from
top to bottom. Each vertical line follows one component. The shaded band shows
what happens between the two model calls in this example.

[![The CLI starts the loop. The provider requests a read, the engine obtains approval and executes ReadTool, then sends the updated history to the provider for the answer.](../assets/read-turn.svg)](../assets/read-turn.svg)

[Open the full-size sequence diagram (SVG)](../assets/read-turn.svg)

The first model call requests `read`. Once approved, `BaseTool.execute()`
validates the arguments and calls `ReadTool.run()`. The engine adds the result
to history so the second model call can answer the question. If the
[approval strategy](../guides/approvals.md) denies the read, the engine skips
execution and records the denial instead.

The diagram omits streaming and storage calls. The CLI displays the answer
through `OutputSink` before `run_loop()` returns the last `LLMResponse`.
See [the conversation loop](conversation-loop.md) for turns with multiple
tool calls, interruptions or iteration limits.

## Agent orchestration

In this example, the main conversation delegates two tasks. It gets the IDs
`a1` and `a2` immediately and can continue while both agents work. Each agent
has its own conversation history. Both can see files in the shared workspace.

[![AgentSupervisor starts two AgentRunner tasks. Each returns a report that the main conversation can collect through agent_wait or at a turn boundary.](../assets/agent-orchestration.svg)](../assets/agent-orchestration.svg)

[Open the full-size agent diagram (SVG)](../assets/agent-orchestration.svg)

Once `agent_wait` collects a report, the next turn skips it. A request for
a specific agent by name or ID can retrieve its report again. Nested agents
work differently. Their parent waits for them and incorporates their findings
into its own report. See [how delegation works](agent-subsystem.md#how-a-delegation-flows).

## Engagement memory

Where does the rest of a long result go when the transcript shows only a
preview? In this example the [knowledge base](knowledge-base.md) archives the
full output as `artifact#42`. The preview in the transcript carries that same
reference, so `RecallTool` can retrieve the original later.

[![The engine archives original output in SQLite and writes a bounded copy to the transcript. The ledger supplies separately recorded facts to later model calls.](../assets/engagement-memory.svg)](../assets/engagement-memory.svg)

[Open the full-size memory diagram (SVG)](../assets/engagement-memory.svg)

[Compaction](context-and-compaction.md) shortens conversation history while
preserving artifact references. The [findings ledger](findings-ledger.md)
shares the archive's SQLite database. The engine adds a fresh snapshot to
model requests without copying it into the transcript.

With `KB_ENABLED=false`, the engine can still shorten tool output. Any text it
omits is unavailable through `recall`.

## Interactive approvals

Follow the arrows for a tool request in the main CLI, terminal UI or web
conversation. For example, in `normal` mode an unmatched call reaches the
last **No** branch and prompts the operator.

[![The main conversation checks YOLO mode, rule denials, mandatory prompts and automatic approvals in order. Remaining calls prompt the operator.](../assets/approval-flow.svg)](../assets/approval-flow.svg)

[Open the full-size approval flow (SVG)](../assets/approval-flow.svg)

An approval lets the engine call `BaseTool.execute()`. Validation can still
reject the arguments. See [how rules are evaluated](../guides/approvals.md#how-a-call-is-evaluated)
for the order of checks. [Delegated agents](agent-subsystem.md) and
[non-interactive CLI runs](../guides/non-interactive.md) have separate approval paths.
