"""Find existing Kerkov-managed VirtualBox labs without opening other engagements."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

from kerkov.core.knowledge_base.engagement_kb import VULNHUB_TAG, vm_release_tag
from kerkov.core.knowledge_base.resources import resource_dedup_key
from kerkov.core.lab_power import LabPowerError
from kerkov.core.lab_setup import Instance, LabRuntime

_ROOT_DB = re.compile(r"([A-Za-z0-9][A-Za-z0-9_-]{0,127})\.kb\.sqlite")


def _read_store(path: Path, root_id: str, tag: str) -> Instance | None:
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    for file in (path, wal, shm, Path(f"{path}-journal")):
        try:
            info = file.lstat()
        except FileNotFoundError:
            if file == path:
                return None
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (sys.platform != "win32" and info.st_uid != os.geteuid())
        ):
            return None
    # Closed stores must not acquire WAL sidecars. Active stores need the WAL
    # to see recent installations and interrupted removals.
    uri = path.as_uri() + "?mode=ro"
    if not wal.exists():
        uri += "&immutable=1"
    elif not shm.exists():
        return None
    with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        count = db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND rootpage>0 "
            "AND name IN ('lab_installations', 'lab_bindings', 'ledger_entries')"
        ).fetchone()[0]
        if count != 3:
            return None
        # Version 6 predates removal tracking. Never migrate an unrelated store.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 6:
            return None
        conditions = " AND i.vm_removal IS NULL"
        if version == 6 and not any(
            row[1] == "vm_removal"
            for row in db.execute("PRAGMA table_info(lab_installations)")
        ):
            conditions = ""
        if version >= 8:
            conditions += " AND b.linked_vm IS NULL"
        rows = db.execute(
            "SELECT i.token, l.dedup_key, json_extract(l.entry, '$.value'), "
            "json_extract(l.entry, '$.tags') FROM lab_installations i "
            "JOIN lab_bindings b ON b.entry_id = i.entry_id "
            "JOIN ledger_entries l ON l.id = i.entry_id "
            "WHERE i.catalog_tag = ? AND l.engagement_id = ? "
            "AND b.provider = 'virtualbox' AND b.machine_ids = json_array(i.token) "
            "AND l.section IN ('assets', 'targets') "
            "AND json_extract(l.entry, '$.kind') = 'ip'" + conditions,
            (tag, root_id),
        ).fetchmany(2)
    if len(rows) != 1:
        return None
    token, key, address, tags = rows[0]
    if not isinstance(token, str) or not isinstance(tags, str):
        return None
    lab = Instance(token)
    if (
        key != resource_dedup_key("ip", lab.address)
        or address != lab.address
        or vm_release_tag({"tags": json.loads(tags)}) != tag
    ):
        return None
    return lab


def _candidate(path: Path, tag: str) -> Instance | None:
    match = _ROOT_DB.fullmatch(path.name)
    if not match:
        return None
    try:
        lab = _read_store(path, match[1], tag)
        if lab and {"lab.vdi", lab.name + ".vbox"} <= lab.vm_files().keys():
            return lab
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        pass
    return None


def _candidates(store_dir: Path, tag: str) -> dict[Instance, Path]:
    return {
        lab: path
        for path in store_dir.resolve().glob("*.kb.sqlite")
        if (lab := _candidate(path, tag))
    }


async def reusable_vms(power: LabRuntime, store_dir: Path, tag: str) -> list[Instance]:
    """Verify local ownership again on every selection and before linking."""
    if not isinstance(tag, str) or not VULNHUB_TAG.fullmatch(tag):
        return []
    candidates = await asyncio.to_thread(_candidates, store_dir, tag)
    verified = []
    for lab in sorted(candidates, key=lambda lab: lab.token):
        try:
            if await power._check_vm(lab, lab.token):
                verified.append(lab)
        except LabPowerError:
            continue
    # An owner can begin removal while VirtualBox is answering the probes.
    return [
        lab
        for lab in verified
        if await asyncio.to_thread(_candidate, candidates[lab], tag) == lab
    ]
