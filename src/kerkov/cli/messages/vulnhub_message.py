"""Browse the public catalog and maintain local lab inventory."""

from __future__ import annotations

import re
import shlex
from typing import TYPE_CHECKING

import httpx
from pydantic import ValidationError
from rich.text import Text

from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.knowledge_base.models import RESOURCE_SECTIONS, LedgerSection, Resource
from kerkov.core.vulnhub import PROGRESS, catalog

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

USAGE = "Use /help vulnhub for commands and examples."
RELEASE_ID = re.compile(r"[1-9][0-9]{0,8}")


def _number(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise ValueError(USAGE) from None


def _unquote(text: str) -> str:
    if len(text) >= 2 and text[0] in "\"'" and text[-1] == text[0]:
        return text[1:-1]
    return text


def _path(key: str) -> str:
    # Only the numeric ID survives in the ledger. VulnHub ignores the slug.
    if RELEASE_ID.fullmatch(key):
        return f"/entry/x,{key}/"
    path = key.removeprefix(catalog.ORIGIN)
    if not path.startswith("/entry/"):
        path = f"/entry/{path}/"
    if not catalog.ENTRY.fullmatch(path):
        raise ValueError("Use the entry key shown by /vulnhub search.")
    return path


def _new_target(args: list[str]) -> Resource:
    tags = ["vulnhub", "ctf:planned"]
    if len(args) >= 3 and args[-2] == "--entry":
        path = _path(args[-1])
        tags.append("vulnhub:" + path.rsplit(",", 1)[1].rstrip("/"))
        args = args[:-2]
    if len(args) not in (1, 2) or "--entry" in args:
        raise ValueError(USAGE)
    if len(args) == 2 and len(args[1]) > 256:
        raise ValueError("Use a machine name of at most 256 characters.")
    return Resource(
        kind="ip",
        value=args[0],
        name=args[1] if len(args) == 2 else None,
        environment="Lab",
        tags=tags,
    )


async def _browse(action: str, raw: str) -> str:
    if action == "show" and raw:
        machine = await catalog.details(_path(_unquote(raw)))
        lines = [
            machine.name,
            catalog.ORIGIN + machine.path,
            f"OS: {machine.os or 'Unknown'} · Format: {machine.format or 'Unknown'}"
            f" · DHCP: {machine.dhcp or 'Unknown'}",
        ]
        for file in machine.files:
            lines.extend(f"{key}: {value}" for key, value in file.items())
        lines.append("Keep VMs isolated. Published checksums do not establish safety.")
        return "\n".join(lines)
    query, page = "", 1
    if action == "browse":
        if raw:
            page = _number(raw)
    elif action == "search":
        parts = raw.rsplit(None, 2)
        if len(parts) == 3 and parts[1] == "--page" and _unquote(raw) == raw:
            raw = parts[0]
            page = _number(parts[2])
        query = _unquote(raw)
        if not query.strip() or (query == raw and "--page" in raw.split()):
            raise ValueError(USAGE)
    else:
        raise ValueError(USAGE)
    results = await catalog.search(query, page)
    if not results.entries:
        return "No VulnHub machines found."
    # Out-of-range requests return the last page, regardless of the requested number.
    lines = [f"VulnHub · page {page}" if results.has_next else "VulnHub"]
    for entry in results.entries:
        key = entry.path.removeprefix("/entry/").rstrip("/")
        byline = " · ".join(filter(None, [entry.name, entry.author, entry.released]))
        lines.append(f"{byline}\n  {key}")
    lines.append("Use /vulnhub show <entry> for release details.")
    if results.has_next:
        lines.append(f"Next page: {page + 1}")
    return "\n".join(lines)


async def _register(cli: KerkovCLI, resource: Resource) -> str:
    ledger = cli.get_resource_ledger(create=True)
    if ledger is None:
        raise ValueError("The engagement ledger is unavailable.")
    entry = resource.model_dump(exclude_none=True)
    for row in await ledger.list(LedgerSection.TARGETS):
        if row.entry["kind"] != resource.kind or row.entry["value"] != resource.value:
            continue
        tags = row.entry.get("tags") or []
        if "vulnhub" in tags or "vulhub" in tags:
            raise ValueError(
                f"A lab already exists at this address (target #{row.id})."
            )
        if any(tag in PROGRESS for tag in tags):
            entry["tags"].remove("ctf:planned")
        ident = await ledger.save_resource(
            row.section,
            {**entry, **row.entry, "tags": [*tags, *entry["tags"]]},
            entry_id=row.id,
            expected_updated_at=row.updated_at,
        )
        return f"Tracking existing target #{ident} as a VulnHub machine."
    ident = await ledger.save_resource(LedgerSection.TARGETS, entry, create_only=True)
    return f"Saved VulnHub target #{ident}."


async def _inventory(cli: KerkovCLI, action: str, raw: str) -> str:
    if action == "add":
        return await _register(cli, _new_target(shlex.split(raw)))
    ledger = cli.get_resource_ledger()
    entries = await ledger.list(sections=RESOURCE_SECTIONS) if ledger else []
    labs = [row for row in entries if "vulnhub" in (row.entry.get("tags") or [])]
    if action == "list" and not raw:
        lines = []
        for row in labs:
            data = row.entry
            status = next(
                (PROGRESS[t] for t in data["tags"] if t in PROGRESS), "Untracked"
            )
            lines.append(
                f"#{row.id} · {data['value']} · {data.get('name', '')} · {status}"
            )
            for tag in data["tags"]:
                source, _, release = tag.partition(":")
                if source == "vulnhub" and RELEASE_ID.fullmatch(release):
                    lines.append(f"  /vulnhub show {release}")
            if data.get("notes"):
                lines.append(data["notes"])
        return "\n".join(lines) or "No VulnHub machines in this engagement."
    args = raw.split(None, 1)
    if action not in ("progress", "notes") or len(args) < 2:
        raise ValueError(USAGE)
    ident = _number(args[0])
    item = next((row for row in labs if row.id == ident), None)
    if item is None or ledger is None:
        raise ValueError("Choose a saved machine ID from /vulnhub list.")
    updated = dict(item.entry)
    if action == "notes":
        updated["notes"] = _unquote(args[1])
    else:
        tag = "ctf:" + args[1]
        if tag not in PROGRESS and args[1] != "untracked":
            raise ValueError(USAGE)
        updated["tags"] = [t for t in updated["tags"] if t not in PROGRESS]
        if tag in PROGRESS:
            updated["tags"].append(tag)
    await ledger.save_resource(
        item.section, updated, entry_id=ident, expected_updated_at=item.updated_at
    )
    return f"Updated VulnHub machine #{ident}."


class VulnHubMessage(UserMessage):
    def __init__(self, raw_input: str) -> None:
        self.raw_input = raw_input

    async def execute(self, cli: KerkovCLI) -> None:
        try:
            parts = self.raw_input.split(None, 2)
            action = parts[1].lower() if len(parts) > 1 else "list"
            raw = parts[2] if len(parts) > 2 else ""
            if action in ("browse", "search", "show"):
                result = await _browse(action, raw)
            else:
                result = await _inventory(cli, action, raw)
        except (httpx.HTTPError, TimeoutError):
            result = "Could not load VulnHub. Try again later."
        except ValidationError as exc:
            result = exc.errors(include_url=False)[0]["msg"]
        except ValueError as exc:
            result = str(exc)
        safe = "".join(c for c in result if c.isprintable() or c == "\n")
        cli.console.print(Text(safe))
