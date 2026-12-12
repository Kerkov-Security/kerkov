"""Browse the public catalog and maintain local lab inventory."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

import httpx
from pydantic import ValidationError

from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.knowledge_base.models import RESOURCE_SECTIONS, LedgerSection, Resource
from kerkov.core.vulnhub import PROGRESS, catalog

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

USAGE = "Use /help vulnhub for commands and examples."


def _path(key: str) -> str:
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


async def _browse(action: str, args: list[str]) -> str:
    if action == "show" and len(args) == 1:
        machine = await catalog.details(_path(args[0]))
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
    if action == "browse" and len(args) <= 1:
        if args:
            page = int(args[0])
    elif action == "search":
        if len(args) >= 2 and args[-2] == "--page":
            page = int(args[-1])
            args = args[:-2]
        query = " ".join(args).strip()
        if not query or "--page" in args:
            raise ValueError(USAGE)
    else:
        raise ValueError(USAGE)
    results = await catalog.search(query, page)
    if not results.entries:
        return "No VulnHub machines found."
    lines = [f"VulnHub · page {page}"]
    for entry in results.entries:
        key = entry.path.removeprefix("/entry/").rstrip("/")
        byline = " · ".join(filter(None, [entry.name, entry.author, entry.released]))
        lines.append(f"{byline}\n  {key}")
    lines.append("Use /vulnhub show <entry> for release details.")
    if results.has_next:
        lines.append(f"Next page: {page + 1}")
    return "\n".join(lines)


async def _inventory(cli: KerkovCLI, action: str, args: list[str]) -> str:
    if action == "add":
        resource = _new_target(args)
        ledger = cli.get_resource_ledger(create=True)
        if ledger is None:
            raise ValueError("The engagement ledger is unavailable.")
        targets = await ledger.list(LedgerSection.TARGETS)
        if any(row.entry.get("value") == resource.value for row in targets):
            raise ValueError(
                "This target already exists. Check /target before adding a VM."
            )
        ident = await ledger.save_resource(
            LedgerSection.TARGETS, resource.model_dump(exclude_none=True)
        )
        return f"Saved VulnHub target #{ident}."
    ledger = cli.get_resource_ledger()
    entries = await ledger.list(sections=RESOURCE_SECTIONS) if ledger else []
    labs = [row for row in entries if "vulnhub" in (row.entry.get("tags") or [])]
    if action == "list" and not args:
        lines = []
        for row in labs:
            data = row.entry
            status = next(
                (PROGRESS[t] for t in data["tags"] if t in PROGRESS), "Untracked"
            )
            lines.append(
                f"#{row.id} · {data['value']} · {data.get('name', '')} · {status}"
            )
            if data.get("notes"):
                lines.append(data["notes"])
        return "\n".join(lines) or "No VulnHub machines in this engagement."
    if action not in ("progress", "notes") or len(args) < 2:
        raise ValueError(USAGE)
    ident = int(args[0])
    item = next((row for row in labs if row.id == ident), None)
    if item is None or ledger is None:
        raise ValueError("Choose a saved machine ID from /vulnhub list.")
    updated = dict(item.entry)
    if action == "notes":
        updated["notes"] = " ".join(args[1:])
    else:
        tag = "ctf:" + args[1]
        if len(args) != 2 or (tag not in PROGRESS and args[1] != "untracked"):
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
            parts = shlex.split(self.raw_input)[1:]
            action = parts[0].lower() if parts else "list"
            if action in ("browse", "search", "show"):
                result = await _browse(action, parts[1:])
            else:
                result = await _inventory(cli, action, parts[1:])
        except (httpx.HTTPError, TimeoutError):
            result = "Could not load VulnHub. Try again later."
        except ValidationError as exc:
            result = exc.errors(include_url=False)[0]["msg"]
        except ValueError as exc:
            result = str(exc)
        safe = "".join(c for c in result if c.isprintable() or c == "\n")
        cli.console.print(safe, markup=False, highlight=False)
