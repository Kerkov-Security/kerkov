# Knowledge base

!!! note "Contributor-facing"
    How every tool result is stored, clipped, and made recoverable by `recall`.
    The tool itself is documented in [`recall`](../reference/tools/recall.md); the
    operator's view is the [memory guide](../guides/memory.md).

The knowledge base is the archive behind [`recall`](../reference/tools/recall.md):
the full output of every tool run, indexed so it stays retrievable even after the
conversation has been [compacted](context-and-compaction.md) down to a short
handle. It is a SQLite database with an FTS5 full-text index
(`src/kerkov/core/knowledge_base/engagement_kb.py`), created lazily on the first
write.

## One store per engagement *tree*

The file is `~/.kerkov/engagements/<root-engagement-id>.kb.sqlite`, and the key
detail is **root**. A delegated agent gets its own `engagement_id`, so keying the
file on that id would give each agent a private database its master could never
read. Instead:

- `engagement_id` is a *column*, not part of the filename.
- The file is named for the root of the engagement tree.
- `SpawnAgentTool` passes the master's `EngagementKnowledgeBase` down to each
  `AgentRunner` rather than letting agents open their own.

So `recall` searches the whole tree by default, and a master can drill into the raw
output behind a delegated agent's summarized findings by passing the agent's
engagement id.

`resolve_root_engagement_id` walks `parent_engagement_id` to the root. Today's
spawn wiring hands nested spawn tools the *master's* store, so every agent records
the master as its parent and the walk resolves in one hop — but it is written as a
bounded loop (capped at 16 hops) so a later fix to that parentage keeps working
rather than silently keying a deep agent to the wrong file.

Lifecycle follows the root: `delete_engagement` removes the `.kb.sqlite` only for a
root engagement. Deleting an agent sub-run drops just its artifacts, because the file
belongs to its master; the [findings ledger](findings-ledger.md) keeps the facts the
agent recorded.

Artifact and ledger entry ids are never reused. Both tables use `AUTOINCREMENT`, so
after an agent run holding the highest ids is deleted, a new artifact still gets a
fresh id and an `artifact#N` already quoted in the master's transcript resolves to
nothing rather than to an unrelated body. Databases created before schema version 4
are rebuilt on first open with their ids kept; ids already deleted before that
upgrade cannot be reserved.

Deleting an engagement also deletes every agent sub-run beneath it, so none is left
listed under a parent that no longer exists. Knowledge-base cleanup runs first: if it
fails (on Windows an open `.kb.sqlite` cannot be removed), `delete_engagement` raises
before any transcript is touched. Runs then go deepest first and the engagement itself
last, each one's usage file and listing-cache entry before its transcript. If a file
cannot be removed, the delete raises and can be retried with the same id.
Run workspaces under `~/.kerkov/workspaces/` are not removed.

## Ingestion happens in the shared engine

Follow one large result from the tool to the transcript and archive in the
[engagement memory diagram](architecture-diagrams.md#engagement-memory).

Every tool result is ingested by `_ingest_and_clip` in the
[conversation loop](conversation-loop.md), so CLI sessions, web sessions, and agents
all get it. The sequence for one result:

1. **Store the unmodified body.** `_ingest_tool_output` writes the full
   `ToolResult.output` to the store, classified by `ArtifactKind`, sourced by tool
   name, titled by the call's target. Ingestion failure is logged and swallowed —
   indexing is a bonus and must never fail a tool call.
2. **Normalize the copy that enters history.** The conversation keeps a bounded
   version; the store keeps the whole thing.
3. **Replace with a handle when large.** If the stored artifact exists and the
   result's footprint exceeds the clip threshold, the history copy becomes an
   `artifact#N` reference.

Normalization runs *independently of the knowledge base* — a result is trimmed for
history whether or not ingestion succeeded, so the context window is protected even
with `KB_ENABLED=false`. The consequence is stated plainly: with the KB off, output
trimmed out of history is not recoverable, because there is nothing to recall it
from.

## `ArtifactKind`: only what a tool can produce

Artifacts are classified by `artifact_kind_for_tool`:

| Kind | Producing tool |
|---|---|
| `file` | `read` |
| `http_response` | `http` |
| `tool_output` | everything else |

The enum has exactly these three members, deliberately. An unreachable value would
become a `recall(kind=...)` filter that returns confidently empty results forever.
`credential` and `note` are pointedly *absent* — those facts belong in the
[findings ledger](findings-ledger.md) as its own sections, not as an artifact kind.

## Clipping: the footprint is output *plus* metadata

`KB_CLIP_THRESHOLD_BYTES` (8000) applies to the UTF-8 size of the original output
and its rendered metadata together. Above the threshold, a stored result gets an
`artifact#N` reference and a preview. The character limit also applies when the
store is unavailable. Crossing either limit keeps the existing
`build_clipped_metadata` behavior of replacing oversized values with notices.
A change to the output during normalization still gets a recall handle whenever
the store has the original, even below the byte threshold.

### What gets saved once

For results inside both limits, new transcript messages omit these exact copies
from the metadata header when the body is intact.

- `http` omits `parsed` when decoding the JSON body reproduces the displayed
  value. Status, headers, redirects, session information and errors stay.
- `agent_wait` and blocking `delegate` omit `findings` and `next_steps` when the
  report sections already show them in order. The reports keep their status,
  identity, routing and token counts. Pending and unknown IDs stay too.

A field containing an `artifact#` handle stays in the header because
[compaction](context-and-compaction.md) indexes handles **after** evicting large
bodies. If storage failed or is disabled, messages large enough for eviction keep
their metadata copies. These safeguards apply before saving and provider replay.
Live displays and workflow callbacks receive the original result. Resuming an
older transcript leaves its existing headers intact.

### Measuring replay cost

`scripts/benchmark_history.py` uses temporary storage, synthetic results and the
Codex input converter. Cache the tokenizer once, then run the fixture offline.

```bash
uv run --with tiktoken==0.12.0 python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
uv run --offline --with tiktoken==0.12.0 python scripts/benchmark_history.py
```

The baseline disables only metadata deduplication. Each row measures one stored
tool message and the complete compact JSON `input` array for the next request,
including all earlier results and the same eight-row ledger. Fixed instructions
and tool schemas are excluded. Values are offline `o200k_base` tokens. Provider
usage, cache reads and billing remain unknown.

| Result in order | Stored before | Stored after | Request before | Request after |
| --- | ---: | ---: | ---: | ---: |
| Short text | 14 | 14 | 250 | 250 |
| JSON, 48 records | 1,286 | 562 | 1,668 | 944 |
| Agent report | 491 | 286 | 2,247 | 1,295 |
| MCP list | 37 | 37 | 2,326 | 1,374 |
| Same JSON again | 1,286 | 562 | 3,744 | 2,068 |
| Clipped JSON, 400 records | 904 | 904 | 4,834 | 3,158 |
| **Total** | **4,018** | **2,365** | **15,069** | **9,089** |

The MCP metadata line costs 18 tokens here. Keeping it preserves the original
server and tool names. A separate ledger experiment removed bullet indentation
after fitting the same rows to the 16,000-byte budget. Empty blocks stayed empty.
Eight findings went from 147 to 139 tokens. With 300 findings submitted, the
15,964-byte block including the omission notice went from 4,215 to 3,954.
The small typical saving leaves the current layout, prioritization and budget
unchanged.

## Results with their own size limits

- **`recall`** is in `KB_INGEST_SKIP_TOOLS`: its output is not re-ingested (that
  would archive the archive) and, crucially, it is exempt from clipping. Explicitly
  expanding a stored `artifact#N` returns its body subject to recall's own size
  budget. Add meaningful keywords before or after the handle to request labelled
  matching excerpts, such as `recall(query='artifact#42 SV-270743')`. Filler words,
  tokens shorter than three characters and additional handles are ignored; without
  meaningful keywords recall uses the normal body expansion. The shared tool-output
  normalizer must not clip either form again.
- **`read`**, **`search_files`** and **`read_url`** are in `KB_CLIP_EXEMPT_TOOLS`: their
  pages are indexed and stamped with a handle, but kept inline under their own size
  limits. A second round of clipping would hide text before the position where the page
  says to continue, so the model would skip text nobody ever saw. The pages are still
  evictable later and recoverable through `recall`.
- **`skill_lookup`** pages and the ledger's `graph` and `profile` answers page or bound
  their own output, so a successful one is not clipped either.
- **Agent reports** from `delegate` and `agent_wait` stay whole when they are too large
  for the limits and no artifact exists. Compaction never evicts them.

## Which files were read

The database also has a `file_reads` table with every span `read` returned: the path, the
characters and lines, and the file's size and modification time. `search_files` uses it to
[mark files as read](../reference/tools/read-write.md#which-files-were-read) and ignores rows
for an older version of a file. Nothing in it reaches the model unless it lists files, and
deleting an agent's engagement removes its rows.

## Search

FTS5 gives ranked full-text search across `title`, `source`, and `body`, kept in
sync with the artifacts table by triggers. Search is entirely local and offline by
default — nothing leaves the machine, and there is no embedding service in the
default path.

The schema reserves an `artifact_embeddings` table and `KB_EMBEDDINGS` opts into
semantic recall, but no concrete embedding backend ships yet, so it is currently
inert. Concurrency is handled with WAL journaling and a `busy_timeout`, so one
agent's `recall` can read while a sibling writes.

`recall`'s `source` filter is matched as a literal substring (`_` and `%` are not
wildcards) against both the tool name and the artifact *title* — where the target lands (`http: <url>`, `read: <path>`) — because the
stored `source` column only ever holds the tool name. See
[`recall`](../reference/tools/recall.md) for the query surface.

## Privacy posture

The store is plaintext on local disk and holds whatever the tools returned,
harvested credentials included. Nothing is redacted and nothing is encrypted.
Kerkov adds no telemetry of its own: the database file, the FTS5 index, and every
`recall` query stay on the machine, and nothing is forwarded anywhere on its own.

Retrieval is a different question. A `recall` result is returned into model history
like any other tool result, and the next `provider.complete()` sends that history —
so against a hosted provider, expanding an artifact that contains harvested
credentials transmits them to that provider. Storage is local; what you pull back
into context is not. The [findings ledger](findings-ledger.md) shares the file and
has the stronger version of the same property: it is injected into *every* request,
not only the ones that ask for it.

## Related

- [`recall`](../reference/tools/recall.md) — the query surface over this store.
- [Findings ledger](findings-ledger.md) — the other half of the same `.kb.sqlite`.
- [Context and compaction](context-and-compaction.md) — how handles are created and
  redeemed.
- [The conversation loop](conversation-loop.md) — where ingestion runs.
