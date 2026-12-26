# Findings ledger

!!! note "Contributor-facing"
    How the ledger stores confirmed facts, merges them by identity, and stays in
    front of the model across compaction. The tool is documented in
    [`ledger`](../reference/tools/ledger.md); the operator's view is the
    [memory guide](../guides/memory.md).

The findings ledger is the model's structured working memory: a small store of
confirmed facts (`assets`, `targets`, `connections`, `containers`, `hosts`, `services`,
`credentials`, `findings`, `flags`, `next_steps`) that is **re-injected at the
top of context every turn**. It is the fix for "the model forgot the credential
it found forty messages ago" — because it lives *outside* the summarized history,
[compaction](context-and-compaction.md)
never touches it, and a fact recorded now is still verbatim in front of the model
after the conversation has been summarized three times.

Two layers implement it: `EngagementKnowledgeBase` owns the SQL, and `FindingsLedger`
(`src/kerkov/core/knowledge_base/findings_ledger.py`) owns the domain logic —
identity, merge, and serialization.

## It shares the knowledge base's file

The ledger lives in the **same `.kb.sqlite`** as [`recall`](knowledge-base.md), in a
`ledger_entries` table added in schema v2. An existing v1 database migrates in place,
keeping its artifacts. So the ledger inherits the knowledge base's root-keying, its
WAL/`busy_timeout` concurrency, and its lifecycle — a root delete takes the ledger
with it; an agent sub-run delete drops that agent's artifacts but keeps every
ledger fact, because the master may have enriched or acted on what the agent
recorded. Entry ids are never reused after `op='remove'`, so an id quoted earlier
in the conversation cannot come to name a different fact.

It is gated on the same `KB_ENABLED` switch — there is no separate flag.

## Identity is required, not inferred

Every section has identity fields that an `add` must supply (`identity_error`
rejects a call that cannot be identified). This looks strict; it prevents a silent
failure in both directions:

- A host recorded with neither IP nor hostname gets a content-hash key that never
  merges with its own later enrichment — so one machine becomes three rows, each
  holding a fraction of what is known.
- Services recorded without a host would all collapse onto the same port, merging
  `80` on four different machines into one row.

The required fields per section are in the [`ledger` reference](../reference/tools/ledger.md#sections-and-their-identity-fields).
Asset and target values are additionally validated and normalized per `kind`
(IP canonicalization, IDNA domains, absolute repository paths, case-preserving URLs)
by the shared `Resource` model. A URL's scheme-default port (`:80` for `http`,
`:443` for `https`) is dropped, so `https://example.test:443/` and
`https://example.test/` are one resource; other ports stay in the identity.
Opening a knowledge base saved before this rule re-keys its URL rows once and folds
any that now coincide into the oldest, carrying their connections across.

## Merge, and how identity firms up

`add` merges by identity: re-adding a host with more detail enriches the existing
row instead of forking it. This is the normal growth path — IP first, OS later, a
note later still.

Identity itself firms up over time, so `ledger_identity`
(`src/kerkov/core/knowledge_base/ledger_identity.py`) returns not just a canonical
`dedup_key` but *alias* keys: the hostname a host was first known by before its IP,
the `source` a credential was recorded against before a `host`, the credential
recorded before its `kind`. `add_ledger_entry` looks a row up under key *or* alias,
folds duplicates into the oldest matching row, and promotes it to the canonical key.
So learning more about a fact never creates a second copy of it.

### One machine, several names

Hosts, services and findings name a machine, and the same machine is often
recorded once by IP and once by hostname. Those three sections therefore match on
more than the write's own keys:

- **A stored row answers to every form its merged fields link.** Once a host row
  holds both `ip` and `hostname`, a later write naming either one finds it. Only one
  `dedup_key` is stored, so this is computed from the stored entry at write time.
- **Hosts rows pin hostnames to addresses.** When a hosts entry records a hostname
  with exactly one IP, services and findings written under either name match each
  other (`HostClaims`). A services write that states both `host` and `ip` contributes
  its own pair while it is matched.
- **A linking hosts write is retroactive.** When a hosts write leaves a row with
  both names, services on the same port and findings recording the same fact
  (see below) that were already split across those names fold into the oldest.
- **A fold keeps every name.** [Resource profiles](#resource-profiles) select
  services and findings by `host` or `ip`, so a merged service or finding
  keeps the hostname in `host` and the address in `ip` instead of letting the newest
  write's form replace the other; both profiles still show it. A finding that gains
  an `ip` this way also answers to that address. A fold through another name that
  would still drop one — two hostnames recorded on one address — is skipped, and
  the rows stay apart.

The rule that relationships are never guessed still holds. A pair comes only from
an entry that states both forms itself — no DNS lookup, no name similarity, and
not from `resolves_to` connections, which belong to the resource sections. A
hostname recorded against two addresses (round-robin DNS, a moved virtual host)
pins to neither and stands alone, and a match through another name is dropped
when it would join two different IP addresses. Rows that matched the write's
exact key still fold, as before. Merged rows are keyed on what the merged entry
says, so a hostname-only write cannot re-key a host its IP identifies.

Hostnames compare case-insensitively, and IP addresses compare in canonical form,
so `2001:db8::1` and `2001:0db8:0:0:0:0:0:1` are one machine. An IPv6 scope
(`fe80::1%eth0`) keeps its case, and a URL or repository path recorded in a
finding's `host` compares as its resource does, preserving path case. Entries keep the
spelling they were written with; only keys and comparisons use the canonical form.
A row stored under another spelling's key is still found, and re-keyed when it is
next written.

Folding is one-way: removing the hosts entry that linked two names does not split
rows already merged.

### Findings: a stable check ahead of the title

A finding's free-text title is the weakest identity in the ledger:
`SMB signing disabled` and `SMB signing not required` are one weakness. A finding
may therefore carry a `check_id` — a CVE or scanner check/template id the model
supplies — and is then keyed on `check_id@host` instead of `title@host`, with
`ip` standing in for a missing `host` in either form. Check
keys live in their own namespace (an uppercase `CHECK:` prefix that the lowercase
title keys can never produce), so a title that happens to spell a check key, such
as `Check:backup`, stays its own finding. A check key stores the check and the
selector as a pair rather than joining them, because either may contain `@`
(`rule@/srv` on `/Db` is not `rule` on `/srv@/Db`). The title form stays an alias, so a
finding recorded before its check was known folds into the checked row, and a
later title-only write still enriches it. A title alias never joins two findings
with different `check_id`s; a title-only write that matches several checked
findings joins none of them, and while its title names more than one check on
the machine, writing either check again leaves it separate. The retroactive fold
after a linking hosts write follows the same rules. Without a `check_id`, a
reworded title is still a second row.

SSH credentials with an explicit `port` keep that port in their identity. Two
containers published on different ports of the same host therefore retain
separate access records. An old credential without a port is not assumed to be
the same endpoint. SSH records can also carry `private_key_file`,
`known_hosts_file` and `sudo`: these references survive compaction and let the
Compliance GUI retrieve known access. The GUI projects file references for an
exact host match, never the credential's raw `secret` or `password`. Container
names and deployment/DNS relationships do not establish a credential binding.

`engagement_id` is **insert-only** on merge: the oldest matching row wins, and it
records the first contributor. It is provenance, not ownership — deleting that
contributor's engagement leaves the row in place.

`artifact_ref` is *not* insert-only, and the difference matters if you are relying on
it. A merge keeps the existing evidence link only when the incoming `add` omits one;
an `add` that supplies its own `artifact_ref` replaces whatever was there. So a
detail-only enrichment never clears an evidence link — but the last `add` to name an
artifact owns the reference, and a row's evidence attribution does not necessarily
point at the artifact that first established the fact.

Resource sections are a special case: an asset or target belongs to the engagement
even when an agent adds it, so `add` forces its `engagement_id` to the root.

## Container observations

The `containers` section holds last-known Docker Compose observations written by
[`container_lifecycle`](../reference/tools/container.md). Identity combines the
Compose directory, project name and container name, independently of shared IP
endpoints. Observations belong to the root engagement and replace their whole
snapshot, so cleared port mappings or health fields do not survive a refresh.

A successful shutdown marks the project's observations stopped. Missing
containers are marked removed only after a complete snapshot was actually read;
a failed inspection preserves the previous state. Published ports and HTTP probe
targets provide endpoint context without asserting network reachability.

The injected summary includes name, service, state, health, readiness and compact
port mappings. Full timestamps, readiness diagnostics, paths and endpoint IDs
remain available through `ledger op=list`.

## Connections, and the graph projection

The `connections` section records a relationship between two resources, and it
records it by their ledger ids (`source_id`, `target_id`), never by restating the
resource. There are three relations with fixed endpoint kinds: `resolves_to`
(a `domain` to an `ip`) and `deploys_to` (a `repository` to a `url`, `domain`, or
`ip`), plus `reaches` (a `domain`/`ip` or explicit execution environment to a
`domain`/`ip`). A reachability source uses exactly one existing `source_id` or
bounded `source_vantage` label. `reaches` requires transport `protocol` (`tcp` or
`udp`) and destination `port` (1–65535), with an optional `service` label.
The write validates resource endpoints' existence and their kinds in the same
transaction as the assertion, so a connection cannot name a resource that is not
there or a pairing the relation does not allow.

A connection's `provenance` is what makes it trustworthy. An `observed` connection
**requires an `artifact_ref`** — the evidence that establishes it — and a
`declared` connection requires a `note` describing the explicit declaration. The
rule the design enforces is that relationships are never guessed from naming
similarity: a URL whose hostname matches a domain is not, on that basis, a DNS
record. Observed outranks declared — a later declaration cannot downgrade an
observed connection, and the tool reports `observation_retained` rather than
silently discarding the attempt.

Observed reachability additionally requires the actual `observed_at` timestamp,
normalized to UTC from timezone-aware ISO8601. Declarations cannot carry an
observation timestamp, and writes never manufacture one. Reachability identity
includes the source identity, target identity, protocol, and port; a late write
of an older observation cannot replace newer evidence. This rule also applies
when resource roles merge and historical duplicate connections collide. Equal
observation times permit metadata replacement. The tool reports
`stale_observation_retained` when it keeps a newer observation.

The relation asserts only direct transport reachability from that specific
source. It does not establish authentication, authorization, forwarding, or an
end-to-end multi-hop route. URL ownership, DNS results, and deployment links do
not establish reachability. A source environment must be named explicitly and
consistently; there is no inferred runner identity or automatic probing.

`op=graph` is a **read-only projection** of resources and container observations, not a stored
structure. It folds an identity recorded as both an asset and a target into one
node, emits the recorded connections as edges, and additionally *derives*
`uses_host` edges where a URL's host exactly matches a `domain` or `ip` resource —
derived edges perform no DNS lookup, create no rows, and cannot be added or removed
through the tool. Containers appear as distinct `kind: container` nodes with
saved endpoint references. Their `entry_ids` identify observations and cannot be
used as connection endpoints; publishing a port never creates a reachability edge.
An observed connection whose evidence reference is missing or
invalid is left out of the projection entirely. Because the graph can outgrow a
single tool result, it paginates as compact JSON under a 5,000-character page
budget: follow `next_offset` until it is null. Each call reads a fresh snapshot, so
**a stale offset is meaningless after any edit** — restart at `0`. The full
hash-addressed graph, with evidence records, is available to application code
through `FindingsLedger.graph()`; the tool returns actionable ledger ids and
explicit vantage labels. A vantage-backed route creates a deterministic virtual
`kind: vantage` node with empty `roles`, `entry_ids`, and `records`; compact tool
edges use `source_vantage` instead of `source_id`. The virtual node disappears
when its last route is removed. Reachability edges and evidence preserve the
service label and actual observation time, keeping metadata from the freshest
observation when projecting historical duplicates. Removing evidence retracts
its observed routes, and endpoint deletion or editing follows the same resource
identity lifecycle as legacy relations. This is an additive JSON contract and
does not require a database schema migration.
The field-level contract is in the [`ledger` reference](../reference/tools/ledger.md#resource-graph).

## Resource profiles

`FindingsLedger.profile(entry_id)` is another read-only projection of the shared
ledger. It reads resource, host, service, finding, connection, and container
sections in one snapshot, then assembles the selected asset or target's context,
address-linked observations, incident graph connections, evidence references, and
current-record activity. It does not create a profile table or change stored data.
The GUI and the `ledger` tool's `op=profile` use this same projection.

Asset and target entries with the same normalized kind/value share an
identity-based resource ID and profile. Each role keeps its own editable name,
environment, tags, and notes. Host records match their explicit `ip` or `hostname`;
service and finding records match `host` or `ip`. Domain and IP normalization is
preserved. An origin-only URL profile includes findings whose `host` has the same
scheme, host, and port. URL profiles with paths and repository paths still match
exactly, preserving path case.
A related resource is a navigation link, not a reason to inherit its findings:
DNS, deployment, and URL-host edges do not propagate observations into a profile.

Credential and flag sections, raw conversation data, and artifact bodies are
excluded. The projection returns evidence references; the web adapter separately
checks that a requested artifact is linked to a displayed record or connection
before and after reading its bounded preview. Section limits retain full counts
and identify clipping. `last_recorded_at` describes ledger updates, while
`last_observed_at` comes only from explicitly timestamped connection observations.
Activity describes the current records and their creation/update times, rather
than earlier versions or a complete scan history.

See the [profile contract](../reference/tools/ledger.md#resource-profiles) for
fields and limits, or the [web console guide](../guides/web-console.md#resource-profiles)
for opening profiles and preparing an investigation draft.

## No `update` in v1

The tool's write operations are `add` and `remove`, alongside the read-only `list`,
`graph`, and `profile`. There is deliberately no `update` — correcting a fact is
`remove` then `add`, and enrichment is what `add`'s merge already does, so `update` had no
remaining job. (This is a knowing deviation from the original issue's acceptance
criteria.)

## Injection: transient, and provider-aware

The ledger is never written into `history`. Instead the [conversation loop](conversation-loop.md)
re-serializes it at the top of each iteration into `LoopSession.ledger_block`, and
`_messages_for_provider` inserts it as a `system` message. Because it is transient,
`ContextCompactor` never sees it — no exclusion code is needed.

*Where* it is inserted depends on `provider.caches_prompt_prefix`:

- **Anthropic, Codex, DeepSeek, NVIDIA and OpenRouter** cache a stable prefix,
  so the ledger goes at the
  **tail** — after the history and any cache breakpoint — so a ledger update never
  invalidates the cached system + tools + history prefix. This trades head-position
  salience for recency salience, to keep the cache warm.
- **Ollama, Gemini and, by default, custom endpoints** get it **high**, right after
  the base prompt, where it
  is most salient.

Serialization is memoized on `ledger_revision()` and byte-stable across calls with
no intervening write, so re-injecting each turn is cheap.

## Trimming: bounded, but nothing is deleted

Because the block sits outside compaction, it cannot be reclaimed once it grows — so
`serialize()` trims the *injected copy* to `DEFAULT_MAX_INJECTED_BYTES` (16000
UTF-8 bytes, ≈4k tokens). The budget counts encoded bytes, not characters, so
non-ASCII hostnames, banners or notes cannot overshoot it. Trimming works on **individual entries**, not whole sections. Entries
are sorted by `_SECTION_PRIORITY`, then most-recently-touched first within a
section, so the oldest rows of the lowest-priority section are the first to go:

```
credentials · flags · findings · next_steps · assets · targets · connections · hosts · services
```

That order is then walked greedily, keeping each entry that still fits the budget
(its own rendered line, plus its section header the first time that section is kept).
Two consequences follow from it being greedy and per-entry:

- A section can be **partially** retained. Five credentials against a budget with
  room for three leaves three credentials and a count of the rest, not all or none.
- An entry that does not fit is *skipped*, not a stopping point. One oversized
  high-priority entry can be dropped while smaller lower-priority entries after it
  are still kept.

So the guarantee is directional, not absolute: enumeration (hosts, services) gives
way before conclusions (credentials, flags, findings), but a high-priority fact is
not unconditionally safe. The block includes an omission count even when no
entries fit. If the budget cannot hold both the header and the omission
notice, Kerkov skips the block. Use `ledger op=list` to read all saved
entries. Trimming only affects the copy sent to the model.

## Softening compaction while the ledger is live

When a ledger is actually open, the [compaction](context-and-compaction.md) prompt is
softened (a `ledger_active` flag): the summarizer is told the creds, IPs, and flags
are separately preserved and it can lean on narrative and attack-chain reasoning
instead of re-listing them exhaustively — while still keeping anything not obviously
a ledger fact.

Critically, that flag tracks the live `FindingsLedger`, **not** `KB_ENABLED`. A
store that failed to open would otherwise license the summarizer to drop the only
copy of a fact.

## Tree-shared, and unmasked

Like the knowledge base, the ledger is shared down the agent tree: delegated agents
both write to it and receive the injected copy. Because tools pass by reference, an
agent's writes are recorded under the master's `engagement_id` — cosmetic, since the
row is tree-shared regardless.

Both front ends (`KerkovCLI`, `WebKerkovSession`) build the `FindingsLedger` beside
the knowledge base, register `LedgerTool` under `KB_ENABLED`, and pass it into their
`LoopSession` — a front end with the mode prompt telling the model to record facts,
but no tool to record them with, would be advertising something it does not have.

Secrets are stored and re-injected **unmasked** — a masked credential is not usable.
Storage is cleartext on local disk with no telemetry, the same posture as the
[knowledge base](knowledge-base.md). Injection is not local, though: the serialized
block is part of every `provider.complete()` request, so against a hosted provider
every turn sends the ledger's credentials and flags in cleartext. That is the
unavoidable cost of the always-in-context guarantee — the control is which provider
Kerkov is pointed at, not the ledger. The `ledger` allow rule is auto-approved in
`config/approvals.yaml` and in its packaged twin `src/kerkov/config/approvals.yaml`;
the two must be kept in step, because `default_approvals_source` falls back to the
packaged copy outside a source checkout.

## Redacting a disclosure draft

The internal `redact_draft(text, ledger)` helper in
`src/kerkov/core/disclosure/redaction.py` takes a complete draft in memory.
Call it **before** taking excerpts or writing files. It reads every credential
in the tree, even entries omitted from the model's ledger block. A failed
read or a malformed credential stops the operation.

The returned `text` replaces entire lines containing ledger secrets or
passwords, common token formats, authorization headers, cookies, URL and
command-line credentials, and private key blocks. The `masked` tuple lists
categories for review. A plain HTTP(S) URL after `-u` and a leading
`mkdir -p` or numeric port after `ssh -p` or `http-server -p` can remain visible.
Ambiguous `-p` arguments may be passwords, even when numeric. The helper
still checks those lines for other sensitive fields and known ledger values.

The helper also checks ledger values against URL and form encoding and JSON
string escapes, including mixed-case hex digits. An encoded line break stays
part of the original line for masking. Unmatched text keeps its original
encoding.

Check the result by hand for unfamiliar encodings and identifying details.
The helper leaves stored evidence unchanged. It has no submission path and
does not automatically filter conversation history or other exports.

## Related

- [`ledger`](../reference/tools/ledger.md) — the tool, its operations, and the
  per-section fields.
- [Knowledge base](knowledge-base.md) — the other half of the same `.kb.sqlite`.
- [Context and compaction](context-and-compaction.md) — what the ledger sits
  outside of.
- [Memory guide](../guides/memory.md) — the operator's view.
