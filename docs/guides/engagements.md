# Engagements

An **engagement** is one saved conversation — its full history, the findings
ledger, and the captured tool output behind it. Engagements persist
automatically, so you can close Kerkov and pick up exactly where you left off.

## How they're stored

Each engagement is a JSONL transcript under `~/.kerkov/engagements/`, written as
you work. Kerkov selects a new transcript once it saves the metadata header.
If the chosen filename already exists, it tries a fresh ID once and leaves
the existing conversation intact.

Kerkov appends each message on its own line. A `metadata_update` line
records changes to the title, verbosity, approval mode or workflow.
Kerkov saves approval mode changes before applying them. The legacy
`/autonomy` command saves verbosity and approval mode in one record.
If either write fails, Kerkov reports the error and keeps the prior settings.
If Kerkov saves a reply but cannot write the first title, it still shows the
reply. It can retry the title on a later turn.

If a write is interrupted, Kerkov skips the damaged message and logs a warning
when it reads the transcript. If the optional provider blocks are malformed,
Kerkov keeps the message text and any valid blocks.

The conversation list counts only readable saved messages. When a conversation
has no title or its title is blank, the list and search use your first visible,
nonblank message. Automatic titles combine lines and repeated spaces before
keeping the first 80 characters. Existing nonblank titles stay unchanged.
`--continue` and the list use the most recent valid timestamp. A damaged
timestamp does not hide the message or move the conversation to the top.
The CLI and TUI show update times in UTC. The web console shows the same
instant in your browser's time zone. Kerkov treats older timestamps without
a time zone as UTC.

As long as the header is intact, the conversation
stays available to `/engagements`, `--continue` and `/usage`. A file with an
unreadable header is skipped during discovery and cannot be resumed. Only
[context compaction](../concepts/context-and-compaction.md) rewrites a
transcript, and it replaces the file in one atomic step. The pickers keep a small
listing cache (title, settings, message count) under `index/`. Kerkov rebuilds
missing, outdated or incomplete entries from the corresponding transcripts.
If the cache is locked, the list and `--continue` still use the transcript.
Keep the original filename when restoring a backup. Replacing the transcript
refreshes the listing on the next search, even if the backup preserves the
size and modification time. The pickers skip files whose name no longer
matches the engagement ID in the header.
Alongside the transcripts, each engagement *tree* (a conversation plus any agents
it spawned) shares one SQLite knowledge base at
`~/.kerkov/engagements/<root-id>.kb.sqlite`. Everything is local; nothing is
uploaded.

## Review local training examples

Use a direct answer you have permission to train on. The terminal and web
console save feedback on this machine. A rating alone never approves an
example. Exporting creates a local file and leaves the active model unchanged.

1. In the CLI or TUI, type `/feedback good` after a helpful answer. To replace
   a wrong answer, use `/feedback correct Five boxes arrived.` with your own
   text. Only the correction becomes the proposed answer. Use `/feedback bad`
   to record an incorrect rating without proposing an example, or
   `/feedback skip` to clear feedback for the latest turn.
2. Run `/training status` for counts and `/training review` for the exact
   question and proposed answer. Review shows five pairs per page. Use
   `/training review 2` for the next page. Check that each question makes
   sense on its own, the answer is correct and both are safe to share.
3. Use `/training approve <code>` with the code shown beside that pair.
   `/training revoke <code>` discards a pending or approved example.
   Changing a rating or correction requires a fresh review.
4. Run `/training export`. Kerkov writes one JSON object per distinct
   approved pair from the active conversation and prints the local path.

In the web console, use the thumbs or **Write correction** under a reply, then
**Review examples**. Select **Approve for export** for each suitable pair,
then **Export approved JSONL**. The file is on the machine running Kerkov.
You can also open the active conversation's review from **Engagements**.

For example, if the original answer was wrong, the exported line can look like this.

```json
{"messages":[{"role":"user","content":"Three boxes arrived before noon and two after. How many arrived?"},{"role":"assistant","content":"Five boxes arrived."}]}
```

The export contains only the two visible text fields and their roles.
Kerkov excludes tool runs, agent transcripts, interrupted turns, hidden
context and summaries. Feedback requires a saved outcome confirming that a
single model call completed the turn. If the provider reaches its output
token limit, the reply stays marked as partial when you resume. The reported tokens still
count toward usage, and the reply is ineligible for feedback. Kerkov skips
all tool calls in a reply cut short by the output limit because their
arguments may be incomplete. If a background agent hits that limit without
returning any text, its parent receives a `stuck` report explaining the cutoff.

If an Anthropic or Gemini stream ends before the provider signals completion,
Kerkov saves any text already shown as a partial reply. It skips all tool calls
from the interrupted response. If Gemini returns `CONTINUATION` without
resuming generation, Kerkov treats the reply as a token limit cutoff and
keeps the reported usage.

New turns carry a local `turn_id` in the saved messages
and the corresponding model calls and outcomes under `usage/`. Older turns
without this ID or a completed outcome cannot be rated. The ID, usage,
provider data and private reasoning stay out of the export.

### Privacy and removal

Kerkov checks for common credentials, addresses, local paths and hidden
markup before saving a candidate and again before exporting it. A match in
either message excludes the whole pair. Examples include private key blocks,
JSON Web Tokens and assignments to access keys or passphrases.
Each message can contain up to 8,192 characters.
These checks can miss sensitive details. Always review both messages yourself.

Under `~/.kerkov/engagements/training/`, `<id>.json` stores local ratings
and snapshots of proposed pairs. This keeps them available for review after
conversation compaction. `exports/<id>.jsonl` holds the latest manual export.
Both files are plaintext. Keep them private. Deleting the engagement removes
both. Revoking or changing an approved example removes the previous export,
so run export again for the remaining approvals. The web review dialog
keeps the removal notice visible when it refreshes the examples. Copies,
imported batches and models trained elsewhere require separate removal.

For the [Kerkov training lab](https://github.com/Kerkov-Security/kerkov-model/blob/main/docs/training-lab.md#add-reviewed-data),
inspect the file and use `kerkov-lab approve "<export-path>"` in the lab's
environment. The lab checks the examples against its own evaluation prompts.

## Resuming

From the shell:

```bash
# Resume the most recent engagement
kerkov --continue

# Resume a specific one by id
kerkov --resume <engagement-id>
```

In the CLI, [`/resume`](../reference/slash-commands.md#engagements) lists the
ten most recent conversations. Enter a row number or a full conversation ID.
Press Enter on an empty line to cancel. An invalid row number leaves your
current conversation open. You can also pass an ID directly to `/resume`.

```text
kerkov › /resume
kerkov › /resume abc123
```

When you exit with `/q`, the CLI and TUI print the resume command on one
line. If you opened the conversation by path, keep any quotes when you
copy the command. On Windows, use PowerShell when the hint names it so
characters such as `$` stay part of the path.

## Listing

[`/engagements`](../reference/slash-commands.md#engagements) lists your saved
conversations. Add `agents` to see the agent sub-runs behind them instead, with
their parent linkage and task:

```text
kerkov › /engagements
kerkov › /engagements agents
```

## Agent sub-runs are read-only

A delegated agent gets its own engagement ID under its parent. Resuming a
conversation by its local path keeps its agents in the same workspace and
includes their calls in `/usage`. Deleting the conversation also removes its
agent transcripts and usage records.

Open a run from `/engagements agents` to inspect it **read-only**. Continuing
an agent run would detach it from the report its parent is waiting on. For
live agents, see the [agent subsystem](../concepts/agent-subsystem.md).

## What resuming restores

Restoring an engagement brings back its conversation history and, with the
knowledge base enabled, its findings ledger and recallable tool output. Its
saved mode, verbosity and approval mode are restored. The provider and model
stay the session's current ones.

In the CLI and TUI, an explicit `--approval` or `--yolo` overrides the saved
approval mode for the initial `--resume` or `--continue` only. For example,
`kerkov --continue --approval strict` asks before each permitted tool call
in the interactive session. The saved preference stays unchanged until you
switch it with a command such as `/approval strict`. A later `/resume` uses
that conversation's saved mode.

If the saved transcript changes while Kerkov checks it, the current
conversation stays open. Retry `/resume` to load the latest copy. In the web
console, refresh the list of engagements and select the conversation again.

Before switching, Kerkov checks that the saved history, tool schemas and
findings fit the current model's context window with room for its reply. If
they do not, or the transcript cannot be read, resume prints "Could not resume"
and your current conversation stays open and unchanged; pick a larger-context
model with `/model` or `/provider` and retry. Switching `/model` or `/provider`
mid-conversation to a model whose window the history overflows prints a
warning, since requests to it would fail before compaction could run.
