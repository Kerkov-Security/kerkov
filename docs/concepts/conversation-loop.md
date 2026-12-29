# The conversation loop

!!! note "Contributor-facing"
    How `ConversationEngine` drives one turn, and the two abstractions that let
    the same loop run the interactive master and an isolated agent.

At the centre of Kerkov is one loop, in `ConversationEngine.run_loop`
(`src/kerkov/core/conversation_engine.py`). It asks the provider for a completion,
runs any tools the model asked for, and repeats until the model answers with prose
or a limit is reached. The CLI master and every delegated agent run *this same
loop* — the differences between them are pushed into a small parameter object and
two abstract strategies.

## `LoopSession`: everything one turn needs

`run_loop` takes a `LoopSession` — a dataclass holding the provider, the mutable
`history` list, the tools, the two strategies below, the caps, and the optional
machinery (engagement store, knowledge base, compactor, token tracker, interrupt
handle, inbox, message queue, findings ledger). `history` is mutated in place, so the caller's
reference stays valid across appends and compaction.

The master and an agent differ only in what they put in the session. A few fields
capture the whole difference:

| Field | Master | Agent |
|---|---|---|
| `output` | `ConsoleSink` (renders to the terminal) | `QuietSink` (logs + buffers) |
| `approval` | `InteractiveApproval` (prompts) | `SupervisedAgentApproval` (auto-approves in whitelist) |
| `interrupt_ends_turn` | Classic CLI: `False` (Escape stops a tool, keeps the turn). TUI and web: `True` | `True` (a stop ends the run) |
| `inbox` | `None` | a queue of operator messages, drained each iteration |
| `message_queue` | a front end's [message queue](#queued-messages), if it has one | `None` |
| `terminate_after_tool` | `None` | stops the loop the moment `report` is called |

## The two strategies

Because the loop is shared, the two things that genuinely differ between contexts
are abstracted:

- **`OutputSink`** — where narration goes. `ConsoleSink` renders to a Rich console
  (the current master behaviour, including streaming assistant text). `QuietSink`
  logs and buffers instead, so an agent running in the background does not fight
  the master for the terminal; the buffer is what an [attach](agent-subsystem.md)
  later replays.
- **`ApprovalStrategy`** — how a tool call is approved. `InteractiveApproval` asks
  the operator. `WhitelistAutoApproval` approves anything inside the profile's
  whitelist, and `SupervisedAgentApproval` wraps it so an attached operator can opt
  into reviewing a specific agent's calls (see the [agent subsystem](agent-subsystem.md)).

Neither the engine nor a tool knows which concrete strategy it has. That is what
lets one loop serve both a human at a prompt and a detached agent with nobody
watching.

## One iteration, step by step

Each pass of the loop:

1. **Stop check.** A cancel that landed between `await`s cannot raise anywhere
   else, so the top of the loop is where it is noticed and the turn breaks.
2. **Take waiting messages.** Operator messages queued for an agent (`inbox`) or
   for the main conversation ([`message_queue`](#queued-messages)) are appended here —
   the only history-valid insertion point, because every earlier `tool_use` already
   has its `tool_result`. Inserting a message between a call and its result would
   make the provider reject the whole turn.
3. **Refresh the ledger block.** The [findings ledger](findings-ledger.md) is
   re-serialized (cheap — memoized on its revision) so a fact recorded earlier this
   turn shows up in the next iteration's injected copy.
4. **Complete.** `_complete` makes one provider call, threading a delta callback in
   when the sink streams so assistant text renders as it arrives — and accumulating
   the chunks so an interrupt mid-generation can preserve what was already shown as
   partial text rather than losing it.
5. **Branch on the response:**
    - **Tool calls** → `_handle_tool_calls` (below), then record usage, then a
      [compaction](context-and-compaction.md) check, then loop again.
    - **Prose** → decide whether the [turn has ended](#when-a-turn-ends). If it
      has, append the reply, update the engagement summary, render it, check
      compaction, and stop.
6. **Iteration cap.** At `max_iterations` the loop stops with a warning rather than
   looping forever. The warning is only for a loop the cap actually cut short; an
   answer or terminating `report` on the last allowed iteration ends it normally.

## When a turn ends

Providers finish a response the same way whether the task is done or the model
only stopped to describe its next step. Prose alone therefore does not prove the
work is finished.

With `/continuation auto`, the main assistant is offered `end_turn`, with a
status of `done`, `blocked` or `needs_operator`, and a system-prompt policy says
to use it alongside the final reply. `split_end_turn` (`core/turn_completion.py`)
removes the call before anything is persisted or shown, including from the raw
provider blocks, so transcripts never hold a call without a result. The status is
saved as `turn_end` in the usage sidecar. Beside other calls `end_turn` is
ignored, because their results are still unread. A call with malformed arguments
or an unknown status is removed too, but records nothing: the reply counts as
unmarked.

If a reply arrives unmarked after the turn used tools, or announces work it did
not do, the reply is saved and `_check_completion` sends one follow-up question:

- The model calls `end_turn`: the original reply is the final one and nothing
  about the check is stored.
- The model carries on: the question is appended as `context_only`, and the new
  response is handled as the next iteration.
- The check fails, is interrupted or is cancelled by a disconnect: the reply
  stands and the turn ends.

The check never runs with `/continuation step`, in a Compliance turn, after a
denied or interrupted call, or while background agents are running, since their
reports start the next turn. Nor does it run when a queued message is waiting,
because that message starts the next turn. It runs once between tool calls and at most
`MAX_COMPLETION_CHECKS` times per turn, even when a queued message arrives partway
through. It counts toward `max_iterations` and the turn's reported token usage. A
checked reply took more than one request, so it offers no feedback controls.

Agents end with `report` instead. An agent that stops in prose gets one reminder
unless a call was denied or interrupted, the output limit was reached or the agent
has no iterations left.
If it still does not report, or the reminder request fails, its text is returned
as `partial`.

## Queued messages

`MessageQueue` (`core/session/message_queue.py`) holds what the operator sends to
the main conversation while a turn runs. Unlike an agent's `inbox`, its entries
can be reordered and taken back until they are delivered. A front end passes it
as `message_queue`; `SessionKernel` leaves it out of a Compliance turn, whose plan
decides what happens next.

- **During the turn**, step 2 above takes messages from the front of the queue
  until it reaches a command. They are stored as plain `user` messages, so they
  read the same live and after a resume. If a completion check has just returned
  more work, that response is handled first because it was written without the
  message.
- **When the turn ends**, the front end takes the next entry, message or command,
  and starts a turn with it. This also covers a message that arrived during the
  final reply. A waiting agent report must not start a turn of its own at the
  same moment; the queued entry's turn delivers it.
- **Send now** moves an entry to the front and sets `send_now_requested`. Every
  await in the loop watches that event beside the interrupt handle: model
  requests, approvals, tools and compaction. It ends the turn even when
  `interrupt_ends_turn` is `False`, and every remaining call gets a skip result.
  The front end then starts the next turn on the entry.
- **Holding** the queue keeps entries where they are until the operator sends
  again or uses **Resume messages** in the idle web console. Resume checks that
  the first entry still matches and continues in order without an interrupt.
  Front ends hold the queue after Stop and after a failed turn. The engine holds
  it when the provider's reply is empty or cut off by the output limit, or when the
  iteration cap ends the turn early, unless an entry is being sent now. A Compliance turn has no queue for the engine to hold,
  so the front end holds it when that turn's `outcome` is `stuck` or the run
  finishes as failed, blocked or incomplete.

Send now has its own event so that it cannot leave the interrupt handle set.
Taking an entry clears the event, so it never cancels the request that answers the
message. When an ordinary interrupt loses its race with a tool that was finishing
and a message is delivered, the engine clears the handle for the same reason.

## Executing a batch of tool calls

`_handle_tool_calls` runs every call in one model turn, in order, appending a
`tool` message per call so history stays well-formed. For each call:

- If a stop or a prior denial/interrupt means this call should be skipped, a skip
  result is appended in its place — the `call_id` is still answered, because a
  `tool_use` with no matching `tool_result` is rejected by the provider.
- A call whose arguments were not a JSON object (`ToolCall.argument_error`, set by
  `providers/tool_arguments.py`) is answered with that error, without approval or
  execution. Parsing it as `{}` would let a tool with no required fields run on
  defaults the model never chose.
- The tool is looked up, the approval strategy is consulted, and on approval the
  tool runs **interruptibly** (`_await_interruptible`), so Escape can cancel an
  in-flight tool.
- The result is [ingested and clipped](knowledge-base.md) — stored in the knowledge
  base, and replaced in history with a compact reference if it is large — then
  appended with its artifact reference.
- If `terminate_after_tool` fires (an agent's `report`), the loop stops after this
  turn. Any later calls in the same batch are not run; each is answered with a
  skip result, so the persisted transcript records them as skipped rather than
  leaving them for load to repair as unknown.

A stop landing *between* the calls of one batch is caught before the next call
starts, because the async runtime schedules a coroutine regardless of a pending
cancel, and a tool that finishes without yielding would beat the interrupt watcher
and land its side effect anyway. `report` is exempt from stopping — it writes
nothing outside the run and carries the findings a graceful stop exists to preserve.

## Building the provider request

`_messages_for_provider` assembles what actually goes to the provider: the history,
plus the transient prompts (a one-shot nudge, workflow overlays), plus
the ledger block. Neither the ledger nor the transient prompts are written into
`history` — they are rebuilt each turn.

Where the ledger block lands depends on `provider.caches_prompt_prefix`:

- **Providers that cache a stable prefix** (Anthropic, Codex, DeepSeek, NVIDIA,
  OpenRouter) get the ledger at
  the **tail**, after the history, so a ledger update never invalidates the cached
  system + tools + history prefix. Only the small ledger tail is re-sent uncached.
- **Ollama, Gemini and, by default, custom endpoints** get it **high**, just under
  the base system prompt,
  where it is most salient.

This is the one place the loop adapts to a provider capability, and it is a
deliberate trade of head-position salience for cache stability. Codex puts only
the leading system messages in `instructions`; the system messages that follow
the history (transient prompts such as a workflow overlay, then the ledger) go
into `input` as `developer` messages, so they still outrank the operator's
`user` turns.

## Usage, engagement summary, interrupts

- **Token usage** is recorded from the provider's authoritative `response.usage`,
  which replaces the tracker's total. There is no local token estimator; the
  numbers that drive [compaction](context-and-compaction.md) are the provider's.
- The **engagement summary** is set once, to the first visible user message,
  so a saved conversation is recognisable in `/engagements`. Hidden
  (`context_only`) workflow prompts never title it, and compaction dropping
  that message does not retitle it.
- **Interrupts** are handled differently via `interrupt_ends_turn`: in the
  classic CLI the master absorbs an interrupt and continues the turn (Escape
  means "stop this tool"). In the TUI and the web console an interrupt ends the
  turn. An agent also treats it as terminal and reports what it had.

## Reuse

Everything above runs identically for CLI sessions, web sessions, and agents. Output
normalization, knowledge-base ingestion, and ledger injection all live in this one
engine, so a behaviour added here is a behaviour every caller gets — which is why
new work generally belongs in the engine rather than in a front end.

## Related

- [Context and compaction](context-and-compaction.md) — the `_check_compaction`
  step in detail.
- [Knowledge base](knowledge-base.md) — the ingest-and-clip step.
- [Findings ledger](findings-ledger.md) — the block injected each iteration.
- [Agent subsystem](agent-subsystem.md) — how the same loop runs detached.
