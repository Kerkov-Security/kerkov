"""Per-engagement knowledge base: SQLite + FTS5 over everything the agent gathered.

One database per *root* engagement, not per engagement id. A spawned agent gets
its own engagement id (`EngagementStore.start_engagement(kind="agent", ...)`),
so keying the file on that id would give every agent a private database the
master could never read — its enumeration would be indexed into the wrong file.
Instead `engagement_id` is a column, the file is named for the root, and recall
searches the whole tree by default with an optional per-engagement filter. That
is what lets the master drill into the raw output behind an agent's summarized
FINDINGS, using the engagement id already printed alongside them.

Keyword search is FTS5 from the stdlib `sqlite3` — no new dependency, fully
offline. Semantic recall is opt-in behind `EmbeddingBackend` and blends with
the keyword hits when enabled.
"""

import asyncio
import json
import sqlite3
import threading
import unicodedata
from dataclasses import astuple, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import ValidationError

from kerkov.core.knowledge_base.connections import (
    Connection,
    ConnectionWriteResult,
    validate_connection_resources,
)
from kerkov.core.knowledge_base.embeddings import (
    EmbeddingBackend,
    chunk_text,
    cosine_similarity,
    pack_vector,
    unpack_vector,
)
from kerkov.core.knowledge_base.file_reads import FileRead
from kerkov.core.knowledge_base.ledger_identity import (
    HOST_KEYED_SECTIONS,
    HostClaims,
    addressed_names,
    addresses,
    dropped_names,
    finding_checks,
    host_keyed_identity,
    keep_machine_names,
    ledger_identity,
    same_fact_groups,
)
from kerkov.core.knowledge_base.models import (
    RESOURCE_SECTIONS,
    Artifact,
    ArtifactHit,
    ArtifactKind,
    LedgerEntry,
    LedgerSection,
    Resource,
)
from kerkov.core.knowledge_base.resources import resource_dedup_key
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.private_files import prepare_private_data_dir
from kerkov.core.vulnhub import PROGRESS

logger = get_logger("EngagementKB")

SCHEMA_VERSION = 9
_LAB_PROVIDERS = {"vulhub": "docker", "vulnhub": "virtualbox"}

# Keeps IPs, ports, paths, hashes and CVE ids intact as phrase queries; other
# ASCII punctuation separates terms, dropping what FTS5 would otherwise read as
# operator syntax.
_TERM_JOINERS = frozenset("_.:/@-")

# A spawn chain is bounded by AGENT_MAX_DEPTH, but the walk is defensive: a
# hand-edited or corrupted metadata header must not hang the CLI.
MAX_PARENT_HOPS = 16

MAX_SEMANTIC_CANDIDATES = 500

# AUTOINCREMENT because both ids are model-facing handles (`artifact#N`, ledger
# entry ids) quoted in transcripts: without it, deleting the highest rows lets
# SQLite hand those ids to unrelated new rows.
_ARTIFACTS_TABLE = """
    CREATE TABLE IF NOT EXISTS {table} (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        engagement_id TEXT NOT NULL,
        kind          TEXT NOT NULL,
        source        TEXT NOT NULL DEFAULT '',
        title         TEXT NOT NULL DEFAULT '',
        body          TEXT NOT NULL DEFAULT '',
        metadata      TEXT NOT NULL DEFAULT '{{}}',
        agent_type    TEXT,
        size_bytes    INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL
    )
"""

_LEDGER_TABLE = """
    CREATE TABLE IF NOT EXISTS {table} (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        engagement_id TEXT NOT NULL,
        section       TEXT NOT NULL,
        entry         TEXT NOT NULL DEFAULT '{{}}',
        dedup_key     TEXT NOT NULL,
        artifact_ref  INTEGER,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    )
"""

_ID_TABLES = (("artifacts", _ARTIFACTS_TABLE), ("ledger_entries", _LEDGER_TABLE))

# Every statement is `IF NOT EXISTS`, so an older database re-runs the whole
# list and picks up what it lacks, including the indexes and triggers that
# `_rebuild_with_autoincrement` drops with the table it replaces.
_SCHEMA = (
    _ARTIFACTS_TABLE.format(table="artifacts"),
    "CREATE INDEX IF NOT EXISTS idx_artifacts_engagement ON artifacts(engagement_id)",
    "CREATE INDEX IF NOT EXISTS idx_artifacts_kind ON artifacts(kind)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS artifacts_fts USING fts5(
        title, source, body,
        content='artifacts',
        content_rowid='id'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS artifacts_ai AFTER INSERT ON artifacts
    BEGIN
        INSERT INTO artifacts_fts(rowid, title, source, body)
        VALUES (new.id, new.title, new.source, new.body);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS artifacts_ad AFTER DELETE ON artifacts
    BEGIN
        INSERT INTO artifacts_fts(artifacts_fts, rowid, title, source, body)
        VALUES ('delete', old.id, old.title, old.source, old.body);
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS artifact_embeddings (
        artifact_id INTEGER NOT NULL,
        chunk_index INTEGER NOT NULL,
        chunk_text  TEXT NOT NULL,
        vector      BLOB NOT NULL,
        PRIMARY KEY (artifact_id, chunk_index),
        FOREIGN KEY (artifact_id) REFERENCES artifacts(id) ON DELETE CASCADE
    )
    """,
    _LEDGER_TABLE.format(table="ledger_entries"),
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_dedup "
    "ON ledger_entries(section, dedup_key)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_engagement ON ledger_entries(engagement_id)",
    """
    CREATE TABLE IF NOT EXISTS file_reads (
        id            INTEGER PRIMARY KEY,
        engagement_id TEXT NOT NULL,
        path          TEXT NOT NULL,
        start_char    INTEGER NOT NULL,
        end_char      INTEGER NOT NULL,
        total_chars   INTEGER NOT NULL,
        first_line    INTEGER NOT NULL,
        last_line     INTEGER NOT NULL,
        total_lines   INTEGER NOT NULL,
        size_bytes    INTEGER NOT NULL,
        mtime_ns      INTEGER NOT NULL,
        UNIQUE (engagement_id, path, start_char, end_char, size_bytes, mtime_ns)
    )
    """,
    # Operator-selected machine IDs must stay out of model-visible ledger entries.
    """
    CREATE TABLE IF NOT EXISTS lab_bindings (
        entry_id    INTEGER PRIMARY KEY,
        provider    TEXT NOT NULL,
        machine_ids TEXT NOT NULL
    )
    """,
    # Ownership never comes from resource tags, a model, or browser input.
    """
    CREATE TABLE IF NOT EXISTS lab_installations (
        entry_id    INTEGER PRIMARY KEY,
        catalog_tag TEXT NOT NULL UNIQUE,
        token       TEXT NOT NULL UNIQUE,
        vm_removal  TEXT
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS lab_installations_bd BEFORE DELETE ON lab_bindings
    WHEN EXISTS (SELECT 1 FROM lab_installations WHERE entry_id = old.entry_id)
    BEGIN
        SELECT RAISE(ABORT, 'Remove the managed lab in Proving Ground first.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS lab_bindings_ad AFTER DELETE ON ledger_entries
    WHEN old.section IN ('assets', 'targets')
    BEGIN
        DELETE FROM lab_bindings WHERE entry_id = old.id;
    END
    """,
)


def kb_path_for(store_dir: Path, root_engagement_id: str) -> Path:
    """Path of the knowledge base file for a root engagement."""
    return store_dir / f"{root_engagement_id}.kb.sqlite"


def resolve_root_engagement_id(
    engagement_id: str,
    parent_of: Callable[[str], Optional[str]],
    max_hops: int = MAX_PARENT_HOPS,
) -> str:
    """Walk `parent_engagement_id` up to the root of the engagement tree.

    Today's spawn wiring records the master as the parent of *every* agent
    regardless of depth (`SpawnAgentTool` hands nested spawn tools the master's
    store), so this resolves in one hop. It is written as a bounded loop so a
    later fix to that parentage — making the tree genuinely multi-level — does
    not silently start keying depth-2 agents to their depth-1 parent's file.
    """
    seen: Set[str] = {engagement_id}
    current = engagement_id
    for _ in range(max_hops):
        parent = parent_of(current)
        if not parent or parent in seen:
            return current
        seen.add(parent)
        current = parent
    logger.warning(
        f"Parent chain for engagement {engagement_id} exceeded {max_hops} hops; "
        f"treating {current} as root"
    )
    return current


def _decode_entry(stored_json: str) -> Dict[str, Any]:
    """Load a stored ledger entry, tolerating a corrupted row."""
    try:
        loaded = json.loads(stored_json) if stored_json else {}
    except json.JSONDecodeError:
        loaded = {}
    return loaded if isinstance(loaded, dict) else {}


def _lab_tags(entry: Dict[str, Any]) -> Set[str]:
    tags = entry.get("tags")
    if not isinstance(tags, list):
        return set()
    return {
        tag
        for tag in tags
        if isinstance(tag, str) and tag.partition(":")[0] in _LAB_PROVIDERS
    }


@dataclass(frozen=True)
class LabInstallation:
    """Private ownership and any interrupted removal, never part of the ledger."""

    catalog_tag: str
    token: str
    vm_removal: Optional[str]
    provider: str
    ident: str
    updated_at: str
    name: str
    address: str


def lab_provider(entry: Dict[str, Any]) -> Optional[str]:
    """Identify a saved lab only when its catalog tags are unambiguous."""
    sources = _LAB_PROVIDERS.keys() & _lab_tags(entry)
    return _LAB_PROVIDERS[sources.pop()] if len(sources) == 1 else None


def _reconcile_lab_binding(
    conn: sqlite3.Connection, row: sqlite3.Row, entry: Dict[str, Any], dedup_key: str
) -> None:
    """Preserve installed labs during enrichment and retire changed manual links."""
    stored = _decode_entry(row["entry"])
    previous, incoming = _lab_tags(stored), _lab_tags(entry)
    if row["dedup_key"] == dedup_key and previous == incoming:
        return
    if not conn.execute(
        "SELECT 1 FROM lab_installations WHERE entry_id = ?", (row["id"],)
    ).fetchone():
        conn.execute("DELETE FROM lab_bindings WHERE entry_id = ?", (row["id"],))
        return
    if row["dedup_key"] != dedup_key or incoming - previous:
        raise ValueError(
            "Remove the managed lab in Proving Ground before changing its address or source."
        )
    tags = entry.get("tags") or []
    keep = previous if PROGRESS.keys() & set(tags) else previous | PROGRESS.keys()
    entry["tags"] = [tag for tag in stored["tags"] if tag in keep] + [
        tag for tag in tags if tag not in previous
    ]
    try:
        Resource.from_stored(entry)
    except ValidationError:
        raise ValueError(
            "Use fewer tags to leave room for the managed lab tags."
        ) from None


def _merge_dicts(stored: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Enrich `stored` with `incoming` — new detail wins, absent keys survive."""
    merged = dict(stored)
    for key, value in incoming.items():
        if value in (None, "", [], {}):
            continue
        merged[key] = value
    return merged


def _fold_entries(
    section: LedgerSection,
    rows: Sequence[sqlite3.Row],
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge stored entries oldest first, then `payload`; newer non-empty values win.

    A fold across a machine's names keeps both its hostname and its address.
    """
    entries = [_decode_entry(row["entry"]) for row in rows]
    if payload is not None:
        entries.append(payload)
    merged: Dict[str, Any] = {}
    for entry in entries:
        merged = _merge_dicts(merged, entry)
    return keep_machine_names(section, entries, merged)


def _row_addresses(section: LedgerSection, row: sqlite3.Row) -> Set[str]:
    return addresses(addressed_names(section, _decode_entry(row["entry"])))


def _row_checks(row: sqlite3.Row) -> Set[str]:
    return finding_checks(_decode_entry(row["entry"]))


def _consistent_rows(
    matched: Sequence[sqlite3.Row],
    exact_rows: Sequence[sqlite3.Row],
    written: Set[str],
    values: Callable[[sqlite3.Row], Set[str]],
) -> List[sqlite3.Row]:
    """The indirect matches that add no second value of a distinguishing field.

    Values the write and its exact matches already hold are authoritative; with
    none, the indirect matches must agree among themselves or none fold.
    """
    known = written.union(*(values(row) for row in exact_rows))
    if known:
        return [row for row in matched if values(row) <= known]
    found = set().union(*(values(row) for row in matched))
    return list(matched) if len(found) <= 1 else []


def _merge_entry(stored_json: str, incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Merge a new ledger entry into a stored one — new detail enriches, never erases.

    Non-empty incoming values overwrite; keys absent from the incoming entry
    keep their stored value, so re-recording a host with one extra field does
    not drop the fields discovered earlier.
    """
    return _merge_dicts(_decode_entry(stored_json), incoming)


def _apply_artifact_filters(
    sql: List[str],
    params: List[Any],
    engagement_id: Optional[str],
    kind: Optional[ArtifactKind],
    source: Optional[str],
) -> None:
    """Apply the same scope to keyword, semantic and direct lookups."""
    if engagement_id:
        sql.append("AND a.engagement_id = ?")
        params.append(engagement_id)
    if kind:
        sql.append("AND a.kind = ?")
        params.append(kind.value)
    if source:
        clause, source_params = _source_filter(source)
        sql.append(clause)
        params.extend(source_params)


def _source_filter(source: str) -> Tuple[str, List[Any]]:
    """SQL clause matching `source` literally inside the tool name or title."""
    escaped = source.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    return (
        "AND (a.source LIKE ? ESCAPE '\\' OR a.title LIKE ? ESCAPE '\\')",
        [pattern, pattern],
    )


def _query_terms(raw: str) -> List[str]:
    """Split free text at whitespace and ASCII punctuation other than joiners.

    Non-ASCII characters stay in their term, so FTS5 tokenizes each quoted
    term exactly as it tokenized the stored text. unicode61 classifies emoji,
    combining marks and newer punctuation differently from `unicodedata`, so
    splitting them here would make an exact copy of the stored text miss.
    A term without a letter or digit is dropped, since it may tokenize to an
    empty phrase, which no row matches.
    """
    kept = "".join(_term_char_or_space(ch) for ch in raw)
    return [t for t in kept.split() if any(_is_letter_or_digit(ch) for ch in t)]


def _term_char_or_space(ch: str) -> str:
    if ch.isascii() and not ch.isalnum() and ch not in _TERM_JOINERS:
        return " "
    return ch


def _is_letter_or_digit(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LN"


def build_match_query(raw: str, operator: str = "AND") -> Optional[str]:
    """Turn a free-text query into a safe FTS5 MATCH expression.

    The query comes from the model, so it arrives as natural language with
    apostrophes, question marks and slashes that FTS5 would either reject as
    malformed syntax or silently interpret as operators. Each token is quoted
    as a phrase instead, which both neutralizes the syntax and keeps dotted
    forms like `10.0.0.5` matching as a unit under the default tokenizer.
    """
    tokens = _query_terms(raw)
    if not tokens:
        return None
    quoted = ['"' + t.replace('"', '""') + '"' for t in tokens]
    return f" {operator} ".join(quoted)


class EngagementKnowledgeBase:
    """SQLite/FTS5 store of artifacts for one engagement tree.

    The connection is opened lazily on first use and guarded by a lock: a
    delegated batch runs its agents through `asyncio.gather`, so several
    sibling agents write to this one file concurrently.
    """

    def __init__(
        self,
        root_engagement_id: str,
        store_dir: Path,
        embedding_backend: Optional[EmbeddingBackend] = None,
    ) -> None:
        self.root_engagement_id = root_engagement_id
        self.store_dir = Path(store_dir)
        self.path = kb_path_for(self.store_dir, root_engagement_id)
        self._embedding_backend = embedding_backend
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        prepare_private_data_dir(self.store_dir)
        # check_same_thread=False because the web console runs the loop under
        # Channels' thread pool; every access is serialized by self._lock.
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # WAL lets a reader (one agent's recall) proceed while a sibling
        # writes; busy_timeout absorbs the remaining write contention.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate(conn)
        self._conn = conn
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            # Idempotent, so a peer that migrated after our version read is harmless.
            for table, create_sql in _ID_TABLES:
                self._rebuild_with_autoincrement(conn, table, create_sql)
            for statement in _SCHEMA:
                conn.execute(statement)
            columns = conn.execute("PRAGMA table_info(lab_installations)")
            if "vm_removal" not in {row[1] for row in columns}:
                conn.execute("ALTER TABLE lab_installations ADD COLUMN vm_removal TEXT")
            if version < 4:
                self._canonicalize_url_resources(conn)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @staticmethod
    def _rebuild_with_autoincrement(
        conn: sqlite3.Connection, table: str, create_sql: str
    ) -> None:
        """Copy a table created without AUTOINCREMENT into one that has it.

        SQLite cannot alter a primary key in place. Rows keep their ids, so
        the FTS index over `artifacts` stays valid; ids deleted before the
        upgrade cannot be recovered and only the surviving maximum is reserved.
        """
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if row is None or "AUTOINCREMENT" in str(row[0]).upper():
            return
        rebuilt = f"{table}_rebuild"
        conn.execute(f"DROP TABLE IF EXISTS {rebuilt}")
        conn.execute(create_sql.format(table=rebuilt))
        wanted = {info[1] for info in conn.execute(f"PRAGMA table_info({rebuilt})")}
        columns = ", ".join(
            info[1]
            for info in conn.execute(f"PRAGMA table_info({table})")
            if info[1] in wanted
        )
        conn.execute(f"INSERT INTO {rebuilt} ({columns}) SELECT {columns} FROM {table}")
        # Dropping takes the table's indexes and triggers with it; `_SCHEMA`
        # recreates them in this same transaction.
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {rebuilt} RENAME TO {table}")

    def _canonicalize_url_resources(self, conn: sqlite3.Connection) -> None:
        """Re-key URL resources saved before scheme-default ports were dropped.

        Rows that now share an identity fold into the oldest, as alias folding
        does in `add_ledger_entry`, and their connections follow the survivor.
        """
        rekeyed: Set[str] = set()
        for row in conn.execute(
            "SELECT * FROM ledger_entries WHERE section IN ('assets', 'targets') "
            "ORDER BY id"
        ).fetchall():
            current = conn.execute(
                "SELECT * FROM ledger_entries WHERE id = ?", (row["id"],)
            ).fetchone()
            if current is None:
                continue
            entry = _decode_entry(current["entry"])
            if entry.get("kind") != "url":
                continue
            try:
                value = Resource.from_stored(entry).value
            except (ValidationError, ValueError):
                continue
            dedup_key = resource_dedup_key("url", value)
            if dedup_key == current["dedup_key"] and value == entry["value"]:
                continue
            holder = conn.execute(
                "SELECT * FROM ledger_entries WHERE section = ? AND dedup_key = ? "
                "AND id != ?",
                (current["section"], dedup_key, current["id"]),
            ).fetchone()
            folded = sorted(
                (r for r in (current, holder) if r is not None),
                key=lambda r: int(r["id"]),
            )
            survivor, stale = folded[0], folded[1:]
            merged: Dict[str, Any] = {}
            for folded_row in folded:
                merged = _merge_dicts(merged, _decode_entry(folded_row["entry"]))
            merged["value"] = value
            artifact_ref = next(
                (r["artifact_ref"] for r in folded if r["artifact_ref"] is not None),
                None,
            )
            for stale_row in stale:
                conn.execute(
                    "DELETE FROM ledger_entries WHERE id = ?", (stale_row["id"],)
                )
            conn.execute(
                "UPDATE ledger_entries SET entry = ?, dedup_key = ?, artifact_ref = ?, "
                "updated_at = ? WHERE id = ?",
                (
                    json.dumps(merged, default=str),
                    dedup_key,
                    artifact_ref,
                    datetime.now(timezone.utc).isoformat(),
                    survivor["id"],
                ),
            )
            for stale_row in stale:
                self._retire_resource_connections(conn, stale_row["id"], survivor["id"])
            rekeyed.add(dedup_key)
        # Connections attach to the oldest role of an identity, as on save.
        for dedup_key in rekeyed:
            twins = conn.execute(
                "SELECT id FROM ledger_entries WHERE section IN ('assets', 'targets') "
                "AND dedup_key = ? ORDER BY id",
                (dedup_key,),
            ).fetchall()
            for twin in twins[1:]:
                self._retire_resource_connections(conn, twin["id"], twins[0]["id"])

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    async def add_artifact(
        self,
        *,
        engagement_id: str,
        body: str,
        kind: ArtifactKind = ArtifactKind.TOOL_OUTPUT,
        source: str = "",
        title: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        agent_type: Optional[str] = None,
    ) -> int:
        """Store one artifact, returning its id.

        Returns the artifact id so the caller can put `artifact#N` into the
        conversation as the handle for a later `recall` expansion.
        """
        artifact = Artifact(
            engagement_id=engagement_id,
            kind=kind,
            source=source,
            title=title,
            body=body,
            metadata=metadata or {},
            agent_type=agent_type,
        )
        created_at = datetime.now(timezone.utc).isoformat()
        size_bytes = len(body.encode("utf-8"))

        def _insert() -> int:
            with self._lock:
                conn = self._connect()
                with conn:
                    cursor = conn.execute(
                        """
                        INSERT INTO artifacts
                            (engagement_id, kind, source, title, body,
                             metadata, agent_type, size_bytes, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            artifact.engagement_id,
                            artifact.kind.value,
                            artifact.source,
                            artifact.title,
                            artifact.body,
                            json.dumps(artifact.metadata, default=str),
                            artifact.agent_type,
                            size_bytes,
                            created_at,
                        ),
                    )
                return int(cursor.lastrowid or 0)

        artifact_id = await asyncio.to_thread(_insert)
        if self._embedding_backend is not None:
            await self._embed_artifact(artifact_id, body)
        return artifact_id

    async def _embed_artifact(self, artifact_id: int, body: str) -> None:
        """Chunk, embed and store vectors for one artifact."""
        backend = self._embedding_backend
        if backend is None:
            return
        chunks = chunk_text(body)
        if not chunks:
            return
        try:
            vectors = await backend.embed(chunks)
        except Exception as e:  # a backend outage must not lose the artifact
            logger.warning(f"Embedding failed for artifact#{artifact_id}: {e}")
            return

        rows = [
            (artifact_id, i, chunk, pack_vector(vector))
            for i, (chunk, vector) in enumerate(zip(chunks, vectors))
        ]

        def _insert() -> None:
            with self._lock:
                conn = self._connect()
                with conn:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO artifact_embeddings
                            (artifact_id, chunk_index, chunk_text, vector)
                        VALUES (?, ?, ?, ?)
                        """,
                        rows,
                    )

        await asyncio.to_thread(_insert)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        engagement_id: Optional[str] = None,
        kind: Optional[ArtifactKind] = None,
        source: Optional[str] = None,
        limit: int = 5,
        full: bool = False,
    ) -> List[ArtifactHit]:
        """Ranked artifacts matching `query`.

        Searches the whole engagement tree unless `engagement_id` narrows it to
        one run — the filter the master uses to drill into a named agent.

        `source` is a substring matched against the producing tool name *and*
        the artifact title, which is where the target lives (`http: <url>`,
        `read: <path>`), so 'http' and '10.10.10.5' are both usable filters.
        """
        hits = await asyncio.to_thread(
            self._search_keyword, query, engagement_id, kind, source, limit, full
        )
        if self._embedding_backend is None:
            return hits
        return await self._blend_semantic(
            query, hits, engagement_id, kind, source, limit, full
        )

    def _search_keyword(
        self,
        query: str,
        engagement_id: Optional[str],
        kind: Optional[ArtifactKind],
        source: Optional[str],
        limit: int,
        full: bool,
    ) -> List[ArtifactHit]:
        match = build_match_query(query, "AND")
        if match is None:
            return []
        rows = self._run_match(match, engagement_id, kind, source, limit)
        if rows:
            return [self._row_to_hit(row, full=full) for row in rows]
        # Every term ANDed is precise but brittle for a natural-language
        # question; fall back to any-term before reporting nothing.
        or_match = build_match_query(query, "OR")
        if not or_match or or_match == match:
            return []
        rows = self._run_match(or_match, engagement_id, kind, source, limit)
        hits = [self._row_to_hit(row, full=full) for row in rows]
        for hit in hits:
            hit.any_term_match = True
        return hits

    def _run_match(
        self,
        match: str,
        engagement_id: Optional[str],
        kind: Optional[ArtifactKind],
        source: Optional[str],
        limit: int,
    ) -> List[sqlite3.Row]:
        sql = [
            "SELECT a.*, snippet(artifacts_fts, 2, '', '', ' … ', 24) AS snip",
            "FROM artifacts_fts",
            "JOIN artifacts a ON a.id = artifacts_fts.rowid",
            "WHERE artifacts_fts MATCH ?",
        ]
        params: List[Any] = [match]
        _apply_artifact_filters(sql, params, engagement_id, kind, source)
        sql.append("ORDER BY rank LIMIT ?")
        params.append(limit)

        with self._lock:
            conn = self._connect()
            try:
                return list(conn.execute(" ".join(sql), params).fetchall())
            except sqlite3.OperationalError as e:
                logger.warning(f"FTS query failed ({match!r}): {e}")
                return []

    async def _blend_semantic(
        self,
        query: str,
        keyword_hits: List[ArtifactHit],
        engagement_id: Optional[str],
        kind: Optional[ArtifactKind],
        source: Optional[str],
        limit: int,
        full: bool,
    ) -> List[ArtifactHit]:
        """Append semantic matches the keyword pass missed, keyword-first."""
        backend = self._embedding_backend
        if backend is None:
            return keyword_hits
        try:
            query_vectors = await backend.embed([query])
        except Exception as e:
            logger.warning(f"Embedding the recall query failed: {e}")
            return keyword_hits
        if not query_vectors:
            return keyword_hits
        query_vector = query_vectors[0]

        def _scan() -> List[tuple]:
            with self._lock:
                conn = self._connect()
                sql = [
                    "SELECT e.artifact_id, e.chunk_text, e.vector",
                    "FROM artifact_embeddings e",
                    "JOIN artifacts a ON a.id = e.artifact_id",
                    "WHERE 1=1",
                ]
                params: List[Any] = []
                _apply_artifact_filters(sql, params, engagement_id, kind, source)
                # The cap must cut the oldest chunks; unordered, SQLite walks
                # the primary key and never reaches newer artifacts.
                sql.append("ORDER BY e.artifact_id DESC, e.chunk_index LIMIT ?")
                params.append(MAX_SEMANTIC_CANDIDATES)
                rows = conn.execute(" ".join(sql), params).fetchall()
            scored = [
                (
                    cosine_similarity(query_vector, unpack_vector(row["vector"])),
                    row["artifact_id"],
                    row["chunk_text"],
                )
                for row in rows
            ]
            scored.sort(key=lambda s: s[0], reverse=True)
            return scored

        scored = await asyncio.to_thread(_scan)

        seen = {hit.artifact_id for hit in keyword_hits}
        blended = list(keyword_hits)
        for score, artifact_id, chunk in scored:
            if len(blended) >= limit:
                break
            if artifact_id in seen or score <= 0.0:
                continue
            hit = await self.get_artifact(artifact_id, full=full)
            if hit is None:
                continue
            hit.snippet = chunk.strip()
            hit.metadata = {**hit.metadata, "semantic_score": round(score, 4)}
            blended.append(hit)
            seen.add(artifact_id)
        return blended

    async def get_artifact(
        self,
        artifact_id: int,
        *,
        full: bool = True,
        engagement_id: Optional[str] = None,
        kind: Optional[ArtifactKind] = None,
        source: Optional[str] = None,
    ) -> Optional[ArtifactHit]:
        """Fetch one artifact by id — the `artifact#N` expansion path."""

        def _fetch() -> Optional[sqlite3.Row]:
            sql = ["SELECT a.* FROM artifacts a WHERE a.id = ?"]
            params: List[Any] = [artifact_id]
            _apply_artifact_filters(sql, params, engagement_id, kind, source)
            with self._lock:
                conn = self._connect()
                row: Optional[sqlite3.Row] = conn.execute(
                    " ".join(sql), params
                ).fetchone()
            return row

        row = await asyncio.to_thread(_fetch)
        if row is None:
            return None
        return self._row_to_hit(row, full=full)

    async def count(self, engagement_id: Optional[str] = None) -> int:
        """How many artifacts are stored, optionally for one engagement.

        Recall uses this to tell "that engagement recorded nothing" apart from
        "it recorded plenty, none of it matching your query".
        """

        def _count() -> int:
            with self._lock:
                conn = self._connect()
                if engagement_id:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM artifacts WHERE engagement_id = ?",
                        (engagement_id,),
                    ).fetchone()
                else:
                    row = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()
            return int(row[0])

        return await asyncio.to_thread(_count)

    async def engagement_ids(self) -> List[str]:
        """Engagement ids that have contributed artifacts, most recent first."""

        def _ids() -> List[str]:
            with self._lock:
                conn = self._connect()
                rows = conn.execute("""
                    SELECT engagement_id, MAX(created_at) AS last_at
                    FROM artifacts GROUP BY engagement_id
                    ORDER BY last_at DESC
                    """).fetchall()
            return [row["engagement_id"] for row in rows]

        return await asyncio.to_thread(_ids)

    def delete_engagement_rows(self, engagement_id: str) -> int:
        """Drop one engagement's artifacts, leaving the rest of the tree intact.

        Deleting an agent sub-run must not take the shared database with it.
        """
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                artifact_ids = {
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM artifacts WHERE engagement_id = ?",
                        (engagement_id,),
                    )
                }
                self._retire_artifact_evidence(conn, artifact_ids)
                conn.execute(
                    """
                    DELETE FROM artifact_embeddings WHERE artifact_id IN
                        (SELECT id FROM artifacts WHERE engagement_id = ?)
                    """,
                    (engagement_id,),
                )
                conn.execute(
                    "DELETE FROM file_reads WHERE engagement_id = ?", (engagement_id,)
                )
                cursor = conn.execute(
                    "DELETE FROM artifacts WHERE engagement_id = ?", (engagement_id,)
                )
            return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # File reads — what a source review has covered
    # ------------------------------------------------------------------

    async def add_file_reads(
        self, engagement_id: str, reads: Sequence[FileRead]
    ) -> None:
        """Remember spans `read` returned; repeating one adds nothing."""

        def _insert() -> None:
            with self._lock:
                conn = self._connect()
                with conn:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO file_reads
                            (engagement_id, path, start_char, end_char, total_chars,
                             first_line, last_line, total_lines, size_bytes, mtime_ns)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [(engagement_id, *astuple(entry)) for entry in reads],
                    )

        await asyncio.to_thread(_insert)

    async def list_file_reads(self) -> List[FileRead]:
        """Every span read anywhere in this engagement's tree, oldest first."""

        def _list() -> List[FileRead]:
            with self._lock:
                rows = self._connect().execute("""
                    SELECT path, start_char, end_char, total_chars, first_line,
                           last_line, total_lines, size_bytes, mtime_ns
                    FROM file_reads ORDER BY id
                    """).fetchall()
            return [FileRead(*row) for row in rows]

        return await asyncio.to_thread(_list)

    # ------------------------------------------------------------------
    # Findings ledger — structured working memory sharing this file
    # ------------------------------------------------------------------

    @staticmethod
    def _connection_key(entry: Dict[str, Any]) -> str:
        if entry["relation"] == "reaches":
            source = (
                ["resource", entry["source_id"]]
                if "source_id" in entry
                else ["vantage", entry["source_vantage"]]
            )
            return json.dumps(
                [
                    source,
                    entry["relation"],
                    entry["target_id"],
                    entry["protocol"],
                    entry["port"],
                ]
            )
        return json.dumps([entry["source_id"], entry["relation"], entry["target_id"]])

    @staticmethod
    def _retained_observation(
        existing: Dict[str, Any], incoming: Dict[str, Any]
    ) -> Optional[Literal["observation_retained", "stale_observation_retained"]]:
        """Protect observed provenance and the actual time of route evidence."""
        if existing.get("provenance") != "observed":
            return None
        if incoming.get("provenance") == "declared":
            return "observation_retained"
        if incoming.get("relation") == "reaches":
            try:
                if datetime.fromisoformat(
                    existing["observed_at"]
                ) > datetime.fromisoformat(incoming["observed_at"]):
                    return "stale_observation_retained"
            except (KeyError, TypeError, ValueError):
                # A valid new observation may repair corrupt historical data.
                pass
        return None

    @staticmethod
    def _resource_twin(
        conn: sqlite3.Connection, row: sqlite3.Row, excluded: Set[int]
    ) -> Optional[int]:
        """Find a remaining role for the same resource identity."""
        candidates = conn.execute(
            "SELECT id FROM ledger_entries WHERE section IN ('assets', 'targets') "
            "AND dedup_key = ? ORDER BY id",
            (row["dedup_key"],),
        )
        return next((r["id"] for r in candidates if r["id"] not in excluded), None)

    def _retire_resource_connections(
        self, conn: sqlite3.Connection, entry_id: int, replacement_id: Optional[int]
    ) -> None:
        """Retract incident facts or redirect them to a surviving identical resource.

        Called inside the endpoint mutation transaction. Connections follow
        resource identity, never an edited address that happens to reuse its id.
        """
        rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE section = 'connections' ORDER BY id"
        ).fetchall()
        now = datetime.now(timezone.utc).isoformat()
        for row in rows:
            entry = _decode_entry(row["entry"])
            if entry_id not in (entry.get("source_id"), entry.get("target_id")):
                continue
            if replacement_id is None:
                conn.execute("DELETE FROM ledger_entries WHERE id = ?", (row["id"],))
                continue
            for key in ("source_id", "target_id"):
                if entry.get(key) == entry_id:
                    entry[key] = replacement_id
            try:
                entry = Connection.model_validate(entry).model_dump(exclude_none=True)
            except ValidationError:
                conn.execute("DELETE FROM ledger_entries WHERE id = ?", (row["id"],))
                continue
            dedup_key = self._connection_key(entry)
            duplicate = conn.execute(
                "SELECT * FROM ledger_entries WHERE section = 'connections' "
                "AND dedup_key = ? AND id != ?",
                (dedup_key, row["id"]),
            ).fetchone()
            if duplicate is not None:
                # Retain the destination id, preferring observed evidence over
                # declarations, then the actual observation time for reaches,
                # using write time only when those priorities are equal.
                duplicate_entry = _decode_entry(duplicate["entry"])
                retained = self._retained_observation(duplicate_entry, entry)
                incoming_preferred = self._retained_observation(entry, duplicate_entry)
                if retained is None and (
                    incoming_preferred is not None
                    or row["updated_at"] > duplicate["updated_at"]
                ):
                    conn.execute(
                        "UPDATE ledger_entries SET entry = ?, artifact_ref = ?, "
                        "updated_at = ? WHERE id = ?",
                        (json.dumps(entry), row["artifact_ref"], now, duplicate["id"]),
                    )
                conn.execute("DELETE FROM ledger_entries WHERE id = ?", (row["id"],))
            else:
                conn.execute(
                    "UPDATE ledger_entries SET entry = ?, dedup_key = ?, updated_at = ? "
                    "WHERE id = ?",
                    (json.dumps(entry), dedup_key, now, row["id"]),
                )

    def _absorb_vantage_routes(
        self, conn: sqlite3.Connection, resource_id: int
    ) -> None:
        """Attach vantage-backed routes to a host added or edited to match them.

        `add_connection_entry` rejects a `source_vantage` that already names a
        host resource, but a route recorded before that host existed keeps a
        separate virtual vantage node. When the matching host later appears
        through either resource-write path, migrate those routes onto it so the
        graph holds one identity and the routes follow the host's edit/removal
        lifecycle. Collisions resolve exactly as `_retire_resource_connections`.
        """
        row = conn.execute(
            "SELECT entry FROM ledger_entries WHERE id = ? "
            "AND section IN ('assets', 'targets')",
            (resource_id,),
        ).fetchone()
        if row is None:
            return
        try:
            resource = Resource.from_stored(_decode_entry(row["entry"]))
        except (ValidationError, ValueError):
            return
        if resource.kind != "domain":
            return
        now = datetime.now(timezone.utc).isoformat()
        for route in conn.execute(
            "SELECT * FROM ledger_entries WHERE section = 'connections' ORDER BY id"
        ).fetchall():
            entry = _decode_entry(route["entry"])
            vantage = entry.get("source_vantage")
            if not vantage:
                continue
            try:
                if Resource(kind="domain", value=vantage).value != resource.value:
                    continue
            except ValueError:
                continue
            entry.pop("source_vantage", None)
            entry["source_id"] = resource_id
            try:
                entry = Connection.model_validate(entry).model_dump(exclude_none=True)
            except ValidationError:
                conn.execute("DELETE FROM ledger_entries WHERE id = ?", (route["id"],))
                continue
            dedup_key = self._connection_key(entry)
            duplicate = conn.execute(
                "SELECT * FROM ledger_entries WHERE section = 'connections' "
                "AND dedup_key = ? AND id != ?",
                (dedup_key, route["id"]),
            ).fetchone()
            if duplicate is not None:
                duplicate_entry = _decode_entry(duplicate["entry"])
                retained = self._retained_observation(duplicate_entry, entry)
                incoming_preferred = self._retained_observation(entry, duplicate_entry)
                if retained is None and (
                    incoming_preferred is not None
                    or route["updated_at"] > duplicate["updated_at"]
                ):
                    conn.execute(
                        "UPDATE ledger_entries SET entry = ?, artifact_ref = ?, "
                        "updated_at = ? WHERE id = ?",
                        (
                            json.dumps(entry),
                            route["artifact_ref"],
                            now,
                            duplicate["id"],
                        ),
                    )
                conn.execute("DELETE FROM ledger_entries WHERE id = ?", (route["id"],))
            else:
                conn.execute(
                    "UPDATE ledger_entries SET entry = ?, dedup_key = ?, "
                    "updated_at = ? WHERE id = ?",
                    (json.dumps(entry), dedup_key, now, route["id"]),
                )

    @staticmethod
    def _retire_artifact_evidence(
        conn: sqlite3.Connection, artifact_ids: Set[int]
    ) -> None:
        """Unlink ledger rows from deleted artifacts, retracting observed connections.

        An observed connection needs its evidence; every other fact survives
        with its evidence link cleared.
        """
        if not artifact_ids:
            return
        rows = conn.execute(
            "SELECT id, section, entry, artifact_ref FROM ledger_entries "
            "WHERE artifact_ref IS NOT NULL"
        ).fetchall()
        now = datetime.now(timezone.utc).isoformat()
        for row in rows:
            if row["artifact_ref"] not in artifact_ids:
                continue
            if (
                row["section"] == LedgerSection.CONNECTIONS.value
                and _decode_entry(row["entry"]).get("provenance") == "observed"
            ):
                conn.execute("DELETE FROM ledger_entries WHERE id = ?", (row["id"],))
            else:
                conn.execute(
                    "UPDATE ledger_entries SET artifact_ref = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (now, row["id"]),
                )

    async def add_connection_entry(
        self, entry: Dict[str, Any], *, artifact_ref: Optional[int] = None
    ) -> ConnectionWriteResult:
        """Validate references and upsert a root-owned assertion atomically.

        Identity includes canonical endpoints, relation and, for reaches, the
        transport and port. Fresh observations replace metadata and evidence;
        declarations and older route observations cannot downgrade an observation.
        """
        try:
            connection = Connection.model_validate(entry)
        except ValidationError as exc:
            error = exc.errors()[0]
            field = ".".join(str(part) for part in error["loc"])
            detail = f"{field}: " if field else ""
            raise ValueError(
                f"Invalid connections entry: {detail}{error['msg']}."
            ) from exc
        if artifact_ref is not None and (
            type(artifact_ref) is not int or not 0 < artifact_ref < 2**63
        ):
            raise ValueError("Connection artifact_ref must be a positive integer.")
        if connection.provenance == "observed" and artifact_ref is None:
            raise ValueError("Observed connections require an evidence artifact_ref.")

        def _upsert() -> ConnectionWriteResult:
            with self._lock:
                conn = self._connect()
                with conn:
                    # Independent KB instances share this SQLite database. Validate
                    # only after acquiring the write transaction, preventing an
                    # endpoint/evidence deletion between validation and insertion.
                    conn.execute("BEGIN IMMEDIATE")
                    endpoints = {}
                    for key in ("source_id", "target_id"):
                        resource_id = getattr(connection, key)
                        if resource_id is None:
                            continue
                        row = conn.execute(
                            "SELECT * FROM ledger_entries WHERE id = ? "
                            "AND section IN ('assets', 'targets')",
                            (resource_id,),
                        ).fetchone()
                        if row is None:
                            raise ValueError(
                                "Connection endpoints must be existing asset or target IDs."
                            )
                        endpoints[key] = row
                    try:
                        source = (
                            Resource.from_stored(
                                _decode_entry(endpoints["source_id"]["entry"])
                            )
                            if "source_id" in endpoints
                            else None
                        )
                        target = Resource.from_stored(
                            _decode_entry(endpoints["target_id"]["entry"])
                        )
                    except ValidationError as exc:
                        raise ValueError(
                            "Connection endpoint resource is invalid."
                        ) from exc
                    validate_connection_resources(connection, source, target)
                    if connection.source_vantage is not None:
                        try:
                            vantage_resource = Resource(
                                kind="domain", value=connection.source_vantage
                            )
                        except ValueError:
                            vantage_resource = None
                        if vantage_resource is not None:
                            for row in conn.execute(
                                "SELECT entry FROM ledger_entries WHERE section IN ('assets', 'targets')"
                            ):
                                data = _decode_entry(row["entry"])
                                if (
                                    data.get("kind") == "domain"
                                    and data.get("value") == vantage_resource.value
                                ):
                                    raise ValueError(
                                        "source_vantage matches an existing host resource; use source_id."
                                    )
                    evidence = None
                    if artifact_ref is not None:
                        evidence = conn.execute(
                            "SELECT created_at FROM artifacts WHERE id = ?",
                            (artifact_ref,),
                        ).fetchone()
                        if evidence is None:
                            raise ValueError(
                                "Connection evidence artifact does not exist."
                            )
                    payload = connection.model_dump(exclude_none=True)
                    if (
                        connection.relation == "reaches"
                        and connection.provenance == "observed"
                    ):
                        assert evidence is not None
                        evidence_time = datetime.fromisoformat(evidence["created_at"])
                        observed_time = (
                            datetime.fromisoformat(connection.observed_at)
                            if connection.observed_at is not None
                            else evidence_time
                        )
                        if observed_time > evidence_time:
                            raise ValueError(
                                "observed_at cannot be later than the evidence artifact's created_at."
                            )
                        payload["observed_at"] = observed_time.isoformat()
                    for key, row in endpoints.items():
                        payload[key] = self._resource_twin(conn, row, set())
                    dedup_key = self._connection_key(payload)
                    now = datetime.now(timezone.utc).isoformat()
                    existing = conn.execute(
                        "SELECT id, entry FROM ledger_entries "
                        "WHERE section = 'connections' "
                        "AND dedup_key = ?",
                        (dedup_key,),
                    ).fetchone()
                    if existing is not None:
                        retained = self._retained_observation(
                            _decode_entry(existing["entry"]), payload
                        )
                        if retained is not None:
                            return ConnectionWriteResult(int(existing["id"]), retained)
                        # Replace metadata and evidence together so a fresh
                        # observation never inherits an earlier assertion's note.
                        conn.execute(
                            "UPDATE ledger_entries SET entry = ?, artifact_ref = ?, "
                            "updated_at = ? WHERE id = ?",
                            (json.dumps(payload), artifact_ref, now, existing["id"]),
                        )
                        return ConnectionWriteResult(int(existing["id"]), "recorded")
                    cursor = conn.execute(
                        "INSERT INTO ledger_entries (engagement_id, section, entry, "
                        "dedup_key, artifact_ref, created_at, updated_at) "
                        "VALUES (?, 'connections', ?, ?, ?, ?, ?)",
                        (
                            self.root_engagement_id,
                            json.dumps(payload),
                            dedup_key,
                            artifact_ref,
                            now,
                            now,
                        ),
                    )
                    return ConnectionWriteResult(int(cursor.lastrowid or 0), "recorded")

        return await asyncio.to_thread(_upsert)

    async def add_ledger_entry(
        self,
        *,
        engagement_id: str,
        section: LedgerSection,
        entry: Dict[str, Any],
        dedup_key: str,
        alias_keys: Sequence[str] = (),
        artifact_ref: Optional[int] = None,
    ) -> int:
        """Insert or merge a ledger entry, returning its row id.

        Connections use the typed ``add_connection_entry`` contract instead:
        ``engagement_id``, ``dedup_key`` and ``alias_keys`` are intentionally
        ignored. Their owner is always the root engagement and their identity
        comes from validated, canonical endpoints and relation. Call that API
        directly when writing connections; this route preserves compatibility
        without allowing generic writes to bypass reference validation.

        For all other sections:
        Merge is by `(section, dedup_key)`: an existing row's stored `entry`
        dict is augmented with the new one (non-empty new values win, absent
        keys are preserved) so re-adding a fact with more detail enriches it
        rather than duplicating it.

        `alias_keys` are earlier identities for the same fact — a host first
        recorded by hostname and later by IP arrives under a new `dedup_key`,
        so the rows are folded into one and promoted to the canonical key.

        Hosts, services and findings also match rows naming the same machine by
        another recorded name (`_host_folded_rows`) and are keyed on the merged
        entry; a hosts write that links two names refolds rows split across them.

        `engagement_id` is set on insert only and records the first
        contributor; deleting that engagement leaves the row. An explicit `artifact_ref` replaces prior evidence; a detail-only add
        preserves an existing link.
        """
        if section is LedgerSection.CONNECTIONS:
            result = await self.add_connection_entry(entry, artifact_ref=artifact_ref)
            return result.entry_id
        now = datetime.now(timezone.utc).isoformat()
        payload = dict(entry)
        keys = [dedup_key] + [k for k in alias_keys if k and k != dedup_key]

        def _upsert() -> int:
            with self._lock:
                conn = self._connect()
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    placeholders = ", ".join("?" for _ in keys)
                    rows = conn.execute(
                        f"SELECT * FROM ledger_entries "
                        f"WHERE section = ? AND dedup_key IN ({placeholders}) "
                        f"ORDER BY id ASC",
                        (section.value, *keys),
                    ).fetchall()
                    if section in HOST_KEYED_SECTIONS:
                        rows = self._host_folded_rows(
                            conn, section, payload, keys, rows
                        )
                    if rows:
                        # A Docker observation replaces its complete snapshot,
                        # including cleared ports, health, and endpoint links.
                        merged = (
                            payload
                            if section is LedgerSection.CONTAINERS
                            else _fold_entries(section, rows, payload)
                        )
                        key = dedup_key
                        if section in HOST_KEYED_SECTIONS:
                            # Key on what the merged row says, not on this write's
                            # form: a hostname-only write must not re-key a host
                            # its IP identifies.
                            key = self._free_dedup_key(
                                conn,
                                section,
                                ledger_identity(section, merged)[0],
                                dedup_key,
                                rows,
                            )
                        if section in RESOURCE_SECTIONS:
                            _reconcile_lab_binding(conn, rows[0], merged, key)
                        result_id = self._fold_ledger_rows(
                            conn, rows, merged, key, artifact_ref, now
                        )
                    else:
                        cursor = conn.execute(
                            """
                            INSERT INTO ledger_entries
                                (engagement_id, section, entry, dedup_key,
                                 artifact_ref, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                engagement_id,
                                section.value,
                                json.dumps(payload, default=str),
                                dedup_key,
                                artifact_ref,
                                now,
                                now,
                            ),
                        )
                        result_id = int(cursor.lastrowid or 0)
                    if section in RESOURCE_SECTIONS:
                        self._absorb_vantage_routes(conn, result_id)
                    elif section is LedgerSection.HOSTS:
                        self._refold_host_dependents(conn, result_id, now)
                return result_id

        return await asyncio.to_thread(_upsert)

    @staticmethod
    def _fold_ledger_rows(
        conn: sqlite3.Connection,
        rows: Sequence[sqlite3.Row],
        merged: Dict[str, Any],
        dedup_key: str,
        artifact_ref: Optional[int],
        now: str,
    ) -> int:
        """Fold `rows` (oldest first) into the oldest, returning its id.

        The oldest row keeps the original contributor's `engagement_id`. Without
        an explicit `artifact_ref` the oldest existing evidence link survives.
        """
        target = rows[0]
        if artifact_ref is None:
            artifact_ref = next(
                (
                    row["artifact_ref"]
                    for row in rows
                    if row["artifact_ref"] is not None
                ),
                None,
            )
        for row in rows[1:]:
            conn.execute("DELETE FROM ledger_entries WHERE id = ?", (row["id"],))
        conn.execute(
            "UPDATE ledger_entries "
            "SET entry = ?, dedup_key = ?, artifact_ref = ?, "
            "updated_at = ? WHERE id = ?",
            (
                json.dumps(merged, default=str),
                dedup_key,
                artifact_ref,
                now,
                target["id"],
            ),
        )
        return int(target["id"])

    @staticmethod
    def _free_dedup_key(
        conn: sqlite3.Connection,
        section: LedgerSection,
        preferred: str,
        fallback: str,
        rows: Sequence[sqlite3.Row],
    ) -> str:
        """`preferred` unless a row outside the fold already holds it."""
        holder = conn.execute(
            "SELECT id FROM ledger_entries WHERE section = ? AND dedup_key = ?",
            (section.value, preferred),
        ).fetchone()
        if holder is None or holder["id"] in {row["id"] for row in rows}:
            return preferred
        return fallback

    @staticmethod
    def _host_claims(
        conn: sqlite3.Connection,
        write: Optional[Tuple[LedgerSection, Dict[str, Any]]] = None,
    ) -> HostClaims:
        hosts = conn.execute(
            "SELECT entry FROM ledger_entries WHERE section = ?",
            (LedgerSection.HOSTS.value,),
        ).fetchall()
        return HostClaims.from_entries(
            (_decode_entry(row["entry"]) for row in hosts), write
        )

    def _host_folded_rows(
        self,
        conn: sqlite3.Connection,
        section: LedgerSection,
        payload: Dict[str, Any],
        keys: Sequence[str],
        exact_rows: Sequence[sqlite3.Row],
    ) -> List[sqlite3.Row]:
        """The rows a write folds: key matches plus the same fact by another name.

        A stored row answers to every form its merged fields link and to the
        names hosts entries pin to one address, not only to its `dedup_key`.
        Exact key matches fold, since the key is unique; matches through
        another name are dropped when they would join two different IP addresses
        or two findings with different `check_id`s, or leave a name they
        recorded, which profiles select on, unstated. A finding without a
        `check_id` stays out of a checked write, even by exact title key, while
        its title also names another check on the machine, as the retroactive
        fold leaves it.
        """
        claims = self._host_claims(conn, write=(section, payload))
        wanted = set(keys) | host_keyed_identity(section, payload, claims)
        exact_ids = {row["id"] for row in exact_rows}
        matched = [
            row
            for row in conn.execute(
                "SELECT * FROM ledger_entries WHERE section = ? ORDER BY id",
                (section.value,),
            ).fetchall()
            if row["id"] not in exact_ids
            and host_keyed_identity(section, _decode_entry(row["entry"]), claims)
            & wanted
        ]
        if section is LedgerSection.FINDINGS:
            # Only a title key matches a different check, so several checks mean
            # the title names more than one; a title-only note could be either.
            claimed = finding_checks(payload).union(
                *(_row_checks(row) for row in [*exact_rows, *matched])
            )
            if finding_checks(payload) and len(claimed) > 1:
                exact_rows = [row for row in exact_rows if _row_checks(row)]
                matched = [row for row in matched if _row_checks(row)]
        matched = _consistent_rows(
            matched,
            exact_rows,
            addresses(addressed_names(section, payload)),
            lambda row: _row_addresses(section, row),
        )
        if section is LedgerSection.FINDINGS:
            # A title alias must not join two findings with different checks.
            matched = _consistent_rows(
                matched, exact_rows, finding_checks(payload), _row_checks
            )
        if not matched:
            return list(exact_rows)
        folded = sorted([*exact_rows, *matched], key=lambda row: int(row["id"]))
        if dropped_names(
            section,
            (_decode_entry(row["entry"]) for row in matched),
            _fold_entries(section, folded, payload),
        ):
            return list(exact_rows)
        return folded

    def _refold_host_dependents(
        self, conn: sqlite3.Connection, host_id: int, now: str
    ) -> None:
        """Fold services and findings split across a host's names once it links them.

        Rows recorded by hostname and by IP before any write tied the two would
        otherwise stay apart until the same fact happened to be recorded again.
        """
        row = conn.execute(
            "SELECT entry FROM ledger_entries WHERE id = ?", (host_id,)
        ).fetchone()
        host = _decode_entry(row["entry"]) if row is not None else {}
        names = addressed_names(LedgerSection.HOSTS, host)
        ips = addresses(names)
        if len(names) < 2 or len(ips) != 1:
            return
        names = self._host_claims(conn).equivalents(next(iter(ips)))
        if len(names) < 2:
            return
        for section in (LedgerSection.SERVICES, LedgerSection.FINDINGS):
            candidates: List[sqlite3.Row] = []
            entries: List[Dict[str, Any]] = []
            for candidate in conn.execute(
                "SELECT * FROM ledger_entries WHERE section = ? ORDER BY id",
                (section.value,),
            ).fetchall():
                entry = _decode_entry(candidate["entry"])
                named = addressed_names(section, entry)
                if named & names and addresses(named) <= ips:
                    candidates.append(candidate)
                    entries.append(entry)
            for group in same_fact_groups(section, entries):
                rows = [candidates[index] for index in group]
                if len(rows) < 2:
                    continue
                merged = _fold_entries(section, rows)
                if dropped_names(
                    section, (_decode_entry(row["entry"]) for row in rows), merged
                ):
                    continue
                key = self._free_dedup_key(
                    conn,
                    section,
                    ledger_identity(section, merged)[0],
                    rows[0]["dedup_key"],
                    rows,
                )
                self._fold_ledger_rows(conn, rows, merged, key, None, now)

    async def save_resource_entry(
        self,
        *,
        section: LedgerSection,
        entry: Dict[str, Any],
        dedup_key: str,
        entry_id: Optional[int] = None,
        expected_updated_at: Optional[str] = None,
        create_only: bool = False,
        managed_lab: Optional[Tuple[str, str, str]] = None,
    ) -> int:
        """Atomically save an inventory resource, replacing an edited row.

        Editing into another row's identity merges into the destination; editing
        the same row replaces its fields so an omitted name can be cleared.
        Evidence follows resource identity, even when its asset/target role changes.
        A timestamp check prevents browser drafts overwriting newer agent updates.
        """
        if section not in RESOURCE_SECTIONS:
            raise ValueError("Only assets and targets can be saved as resources.")
        if create_only and entry_id is not None:
            raise ValueError("Cannot edit an entry in create-only mode.")
        payload = dict(entry)
        if managed_lab and (
            not create_only
            or not lab_provider(payload)
            or managed_lab[0] not in _lab_tags(payload)
        ):
            raise ValueError("Invalid lab setup.")

        def _save() -> int:
            with self._lock:
                conn = self._connect()
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    old = None
                    if entry_id is not None:
                        placeholders = ", ".join("?" for _ in RESOURCE_SECTIONS)
                        old = conn.execute(
                            "SELECT * FROM ledger_entries WHERE id = ? "
                            f"AND engagement_id = ? AND section IN ({placeholders})",
                            (
                                entry_id,
                                self.root_engagement_id,
                                *(section.value for section in RESOURCE_SECTIONS),
                            ),
                        ).fetchone()
                        if old is None:
                            raise ValueError(
                                "Resource no longer exists. Refresh and retry."
                            )
                        if (
                            expected_updated_at is not None
                            and old["updated_at"] != expected_updated_at
                        ):
                            raise ValueError(
                                "Resource changed. Refresh before editing again."
                            )
                    destination = conn.execute(
                        "SELECT * FROM ledger_entries WHERE section = ? "
                        "AND dedup_key = ?",
                        (section.value, dedup_key),
                    ).fetchone()
                    if create_only and destination is not None:
                        role = section.value[:-1]
                        raise ValueError(
                            f"This {role} already exists. Edit the existing entry instead."
                        )
                    if (
                        managed_lab
                        and conn.execute(
                            "SELECT 1 FROM ledger_entries WHERE section IN ('assets', 'targets') "
                            "AND dedup_key = ?",
                            (dedup_key,),
                        ).fetchone()
                    ):
                        raise ValueError("The reserved lab address is already in use.")
                    if (
                        old is not None
                        and (
                            old["dedup_key"] != dedup_key
                            or (destination and old["id"] != destination["id"])
                            or _lab_tags(_decode_entry(old["entry"]))
                            != _lab_tags(payload)
                        )
                        and conn.execute(
                            "SELECT 1 FROM lab_installations WHERE entry_id = ?",
                            (old["id"],),
                        ).fetchone()
                    ):
                        raise ValueError(
                            "Remove the managed lab in Proving Ground before changing its address or source."
                        )
                    target = destination if destination is not None else old
                    now = datetime.now(timezone.utc).isoformat()
                    kept_ref = None
                    if destination is not None:
                        kept_ref = destination["artifact_ref"]
                    if (
                        kept_ref is None
                        and old is not None
                        and old["dedup_key"] == dedup_key
                    ):
                        kept_ref = old["artifact_ref"]
                    saved = payload
                    if destination is not None and (
                        old is None or destination["id"] != old["id"]
                    ):
                        saved = _merge_dicts(
                            _decode_entry(destination["entry"]), payload
                        )
                    if target is not None:
                        _reconcile_lab_binding(conn, target, saved, dedup_key)
                        if old is not None and (
                            old["dedup_key"] != dedup_key or old["id"] != target["id"]
                        ):
                            replacement_id = (
                                int(target["id"])
                                if old["dedup_key"] == dedup_key
                                else self._resource_twin(conn, old, {old["id"]})
                            )
                            self._retire_resource_connections(
                                conn, old["id"], replacement_id
                            )
                        if old is not None and old["id"] != target["id"]:
                            conn.execute(
                                "DELETE FROM ledger_entries WHERE id = ?", (old["id"],)
                            )
                        conn.execute(
                            "UPDATE ledger_entries SET section = ?, entry = ?, "
                            "dedup_key = ?, artifact_ref = ?, updated_at = ? WHERE id = ?",
                            (
                                section.value,
                                json.dumps(saved),
                                dedup_key,
                                kept_ref,
                                now,
                                target["id"],
                            ),
                        )
                        # An older row can acquire an identity already held by
                        # a newer row in the other role. Re-canonicalize existing
                        # edges so the next add still updates the same assertion.
                        twins = conn.execute(
                            "SELECT id FROM ledger_entries "
                            "WHERE section IN ('assets', 'targets') "
                            "AND dedup_key = ? ORDER BY id",
                            (dedup_key,),
                        ).fetchall()
                        for twin in twins[1:]:
                            self._retire_resource_connections(
                                conn, twin["id"], twins[0]["id"]
                            )
                        self._absorb_vantage_routes(conn, int(target["id"]))
                        return int(target["id"])
                    cursor = conn.execute(
                        "INSERT INTO ledger_entries "
                        "(engagement_id, section, entry, dedup_key, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            self.root_engagement_id,
                            section.value,
                            json.dumps(saved),
                            dedup_key,
                            now,
                            now,
                        ),
                    )
                    result_id = int(cursor.lastrowid or 0)
                    if managed_lab:
                        tag, token, ident = managed_lab
                        conn.execute(
                            "INSERT INTO lab_bindings (entry_id, provider, machine_ids) "
                            "VALUES (?, ?, ?)",
                            (result_id, lab_provider(payload), json.dumps([ident])),
                        )
                        conn.execute(
                            "INSERT INTO lab_installations (entry_id, catalog_tag, token) "
                            "VALUES (?, ?, ?)",
                            (result_id, tag, token),
                        )
                    self._absorb_vantage_routes(conn, result_id)
                    return result_id

        return await asyncio.to_thread(_save)

    async def lab_installations(self) -> Dict[int, LabInstallation]:
        """Return only owned single-machine labs in the current engagement."""

        def _read() -> Dict[int, LabInstallation]:
            with self._lock:
                rows = (
                    self._connect()
                    .execute(
                        "SELECT i.*, b.provider, b.machine_ids, l.entry, l.updated_at "
                        "FROM lab_installations i JOIN lab_bindings b USING (entry_id) "
                        "JOIN ledger_entries l ON l.id = i.entry_id "
                        "WHERE l.engagement_id = ? AND l.section IN ('assets', 'targets')",
                        (self.root_engagement_id,),
                    )
                    .fetchall()
                )
            labs = {}
            for row in rows:
                resource = _decode_entry(row["entry"])
                try:
                    ids = json.loads(row["machine_ids"])
                except (ValueError, TypeError):
                    continue
                if (
                    not isinstance(ids, list)
                    or len(ids) != 1
                    or not isinstance(ids[0], str)
                    or lab_provider(resource) != row["provider"]
                    or row["catalog_tag"] not in _lab_tags(resource)
                    or resource.get("kind") != "ip"
                ):
                    continue
                labs[row["entry_id"]] = LabInstallation(
                    row["catalog_tag"],
                    row["token"],
                    row["vm_removal"],
                    row["provider"],
                    ids[0],
                    row["updated_at"],
                    resource.get("name") or "",
                    resource["value"],
                )
            return labs

        return await asyncio.to_thread(_read)

    async def begin_vm_removal(
        self,
        entry_id: int,
        token: str,
        expected_updated_at: str,
        record: str,
        *,
        previous: Optional[str] = None,
    ) -> bool:
        """Commit verified file identities before VirtualBox drops its ownership marker."""

        def _save() -> bool:
            with self._lock:
                conn = self._connect()
                with conn:
                    result = conn.execute(
                        "UPDATE lab_installations SET vm_removal = ? "
                        "WHERE entry_id = ? AND token = ? AND vm_removal IS ? "
                        "AND entry_id IN (SELECT l.id FROM ledger_entries l "
                        "JOIN lab_bindings b ON b.entry_id = l.id "
                        "WHERE l.engagement_id = ? AND l.updated_at = ? "
                        "AND b.provider = 'virtualbox' AND b.machine_ids = ?)",
                        (
                            record,
                            entry_id,
                            token,
                            previous,
                            self.root_engagement_id,
                            expected_updated_at,
                            json.dumps([token]),
                        ),
                    )
                    return result.rowcount == 1

        return await asyncio.to_thread(_save)

    async def list_ledger_entries(
        self,
        *,
        section: Optional[LedgerSection] = None,
        sections: Optional[Sequence[LedgerSection]] = None,
    ) -> List[LedgerEntry]:
        """Read a coherent snapshot, optionally restricted to selected sections."""
        if section is not None and sections is not None:
            raise ValueError("Choose either section or sections, not both.")
        if sections is not None and not sections:
            return []
        selected = (section,) if section is not None else sections

        def _list() -> List[sqlite3.Row]:
            with self._lock:
                conn = self._connect()
                sql = ["SELECT * FROM ledger_entries"]
                params: List[Any] = []
                if selected is not None:
                    placeholders = ", ".join("?" for _ in selected)
                    sql.append(f"WHERE section IN ({placeholders})")
                    params.extend(item.value for item in selected)
                sql.append("ORDER BY section ASC, updated_at ASC, id ASC")
                return list(conn.execute(" ".join(sql), params).fetchall())

        rows = await asyncio.to_thread(_list)
        return [self._row_to_ledger_entry(row) for row in rows]

    async def remove_ledger_entry(
        self,
        entry_id: int,
        *,
        section: Optional[LedgerSection] = None,
        installation_token: Optional[str] = None,
    ) -> bool:
        """Delete one ledger entry by id, returning whether a row was removed."""

        def _remove() -> int:
            with self._lock:
                conn = self._connect()
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT * FROM ledger_entries WHERE id = ?", (entry_id,)
                    ).fetchone()
                    if row is None or (
                        section is not None and row["section"] != section.value
                    ):
                        return 0
                    if row["section"] in ("assets", "targets"):
                        if installation_token is not None:
                            if (
                                row["engagement_id"] != self.root_engagement_id
                                or not conn.execute(
                                    "DELETE FROM lab_installations WHERE entry_id = ? AND token = ?",
                                    (entry_id, installation_token),
                                ).rowcount
                            ):
                                return 0
                        elif conn.execute(
                            "SELECT 1 FROM lab_installations WHERE entry_id = ?",
                            (entry_id,),
                        ).fetchone():
                            raise ValueError(
                                "Remove the managed lab in Proving Ground first."
                            )
                        replacement_id = self._resource_twin(conn, row, {entry_id})
                        self._retire_resource_connections(
                            conn, entry_id, replacement_id
                        )
                    sql = "DELETE FROM ledger_entries WHERE id = ?"
                    params: List[Any] = [entry_id]
                    if section is not None:
                        sql += " AND section = ?"
                        params.append(section.value)
                    cursor = conn.execute(sql, params)
                return int(cursor.rowcount or 0)

        return await asyncio.to_thread(_remove) > 0

    async def ledger_revision(self) -> str:
        """A token that changes whenever the ledger does — backs render caching."""

        def _revision() -> str:
            with self._lock:
                conn = self._connect()
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(updated_at), '') "
                    "FROM ledger_entries"
                ).fetchone()
            return f"{int(row[0])}:{row[1]}"

        return await asyncio.to_thread(_revision)

    @staticmethod
    def _row_to_ledger_entry(row: sqlite3.Row) -> LedgerEntry:
        try:
            entry = json.loads(row["entry"]) if row["entry"] else {}
        except json.JSONDecodeError:
            entry = {}
        return LedgerEntry(
            id=int(row["id"]),
            engagement_id=row["engagement_id"],
            section=LedgerSection(row["section"]),
            entry=entry if isinstance(entry, dict) else {},
            artifact_ref=row["artifact_ref"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_hit(row: sqlite3.Row, *, full: bool) -> ArtifactHit:
        keys = row.keys()
        try:
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        except json.JSONDecodeError:
            metadata = {}
        snippet = row["snip"] if "snip" in keys else ""
        if not snippet:
            snippet = row["body"][:240]
        return ArtifactHit(
            artifact_id=int(row["id"]),
            engagement_id=row["engagement_id"],
            kind=row["kind"],
            source=row["source"],
            title=row["title"],
            metadata=metadata if isinstance(metadata, dict) else {},
            agent_type=row["agent_type"],
            created_at=row["created_at"],
            size_bytes=int(row["size_bytes"]),
            snippet=snippet.strip(),
            body=row["body"] if full else None,
        )


def delete_kb_for_root(store_dir: Path, root_engagement_id: str) -> bool:
    """Delete the knowledge base file for a root engagement, if present."""
    path = kb_path_for(Path(store_dir), root_engagement_id)
    deleted = False
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            candidate.unlink()
            deleted = deleted or candidate == path
    return deleted


def open_knowledge_base(
    root_engagement_id: str,
    store_dir: Path,
    *,
    embedding_backend: Optional[EmbeddingBackend] = None,
) -> EngagementKnowledgeBase:
    """Construct a knowledge base for an already-resolved root engagement."""
    return EngagementKnowledgeBase(
        root_engagement_id=root_engagement_id,
        store_dir=store_dir,
        embedding_backend=embedding_backend,
    )


__all__: Sequence[str] = (
    "EngagementKnowledgeBase",
    "build_match_query",
    "delete_kb_for_root",
    "kb_path_for",
    "open_knowledge_base",
    "resolve_root_engagement_id",
)
