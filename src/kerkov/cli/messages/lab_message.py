"""Operator commands for the current engagement's managed Proving Ground labs."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import httpx
from rich.text import Text

from kerkov.cli.messages.user_message import UserMessage
from kerkov.cli.messages.vulnhub_message import _path
from kerkov.core.cancellable_task import InterruptedByUser, run_interruptible
from kerkov.core.lab_catalog import CatalogError
from kerkov.core.lab_power import LabPowerError
from kerkov.core.vulhub import catalog as containers
from kerkov.core.vulnhub import catalog as vms

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

USAGE = "Use /help lab for commands and examples."


async def _entry(kind: str, key: str) -> containers.Lab | vms.Machine:
    if kind == "vm":
        try:
            path = _path(key)
        except ValueError:
            raise LabPowerError(
                "Use the release ID or key from /vulnhub search."
            ) from None
        return await vms.details(path)
    if len(key) > 57 or not containers.LAB_PATH.fullmatch(key):
        raise LabPowerError("Use an exact Vulhub catalog path.")
    catalog = containers.Catalog()
    page = 1
    while True:
        result = await catalog.search(key, page)
        for entry in result.entries:
            if entry.path == key:
                return entry
        if not result.has_next:
            raise LabPowerError("No Vulhub lab matches this exact path.")
        page += 1


def _number(raw: str, maximum: int = 2**63 - 1) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) > maximum:
        raise LabPowerError(USAGE)
    return int(raw)


def _print(cli: KerkovCLI, line: str) -> None:
    cli.console.print(Text("".join(c if c.isprintable() else " " for c in line)))


def _show(cli: KerkovCLI, lab: dict[str, Any]) -> None:
    ident = lab["entry_id"]
    _print(
        cli,
        f"#{ident} · {lab['name']} · {lab['provider']} · {lab['state']} · {lab['address']}",
    )
    if lab["detail"]:
        _print(cli, "  " + lab["detail"])
    if bridge := lab["bridge"]:
        _print(cli, "  " + bridge["detail"])
        for pair in bridge["ports"]:
            _print(
                cli, f"  TCP {pair['target']} via {bridge['address']}:{pair['port']}"
            )
        if bridge["kind"] == "disconnected":
            _print(cli, f"  /lab connect {ident} [<TCP port>]")
        elif bridge["kind"] == "loopback" and cli._non_interactive:
            _print(
                cli,
                f"  These forwards close when Kerkov exits. Use /lab connect {ident} "
                "after resuming the engagement.",
            )
    elif lab["state"] == "running":
        _print(cli, "  Kerkov could not confirm a private route to this lab.")


class LabMessage(UserMessage):
    def __init__(self, args: list[str]) -> None:
        self.args = args

    async def execute(self, cli: KerkovCLI) -> None:
        if not cli.config.kb_enabled or not cli.config.execution_enabled:
            _print(
                cli, "Lab controls require KB_ENABLED=true and EXECUTION_ENABLED=true."
            )
            return
        if cli.agent_supervisor.active():
            _print(cli, "Wait for running agents to finish before using /lab.")
            return
        try:
            await self._run(cli)
        except InterruptedByUser:
            _print(cli, "Interrupted. Check /lab list for the current state.")
        except (LabPowerError, CatalogError) as exc:
            _print(cli, str(exc))
        except httpx.HTTPError:
            _print(cli, "Could not load the lab catalog. Try again later.")
        except (OSError, ValueError):
            _print(cli, "Could not confirm lab state. Check /lab list and retry.")
        finally:
            if not cli._non_interactive:
                cli.input_manager.reset_interrupt()

    async def _run(self, cli: KerkovCLI) -> None:
        entry = ident = port = None
        interrupt = None if cli._non_interactive else cli.input_manager
        action, *args = self.args or ["list"]
        action = action.lower()
        match [action, *args]:
            case ["list"]:
                pass
            case ["start", ("vm" | "container") as kind, key]:
                entry = await run_interruptible(_entry(kind, key), interrupt)
            case ["connect", key, number]:
                ident, port = _number(key), _number(number, 65535)
            case ["start" | "stop" | "connect" | "disconnect", key] | [
                "remove",
                key,
                "--confirm",
            ]:
                ident = _number(key)
            case ["remove", key]:
                raise LabPowerError(
                    f"To permanently delete lab #{_number(key)} and its data, "
                    f"stop it, then run /lab remove {key} --confirm."
                )
            case _:
                raise LabPowerError(USAGE)

        ledger = cli.get_resource_ledger(create=entry is not None)
        kb = cli._knowledge_base
        if ledger is None or kb is None:
            raise LabPowerError("No managed labs in this engagement.")
        if entry is not None:
            ident = await run_interruptible(
                cli.labs.setup(kb, ledger, entry, lambda line: _print(cli, line)),
                interrupt,
            )
            _print(cli, f"Saved lab #{ident}.")
        elif ident is not None:
            await run_interruptible(
                cli.labs.change(kb, action, ident, port=port), interrupt
            )
            if action == "remove":
                _print(cli, f"Removed lab #{ident}.")
                return
        labs = await run_interruptible(cli.labs.status(kb), interrupt)
        if not labs:
            _print(cli, "No managed labs in this engagement.")
        for lab in labs:
            if ident is None or lab["entry_id"] == ident:
                _show(cli, lab)
