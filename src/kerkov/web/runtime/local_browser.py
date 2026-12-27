"""`/browser` in the web console: the operator's own Chrome or Edge."""

from __future__ import annotations

from typing import Any, Sequence

from kerkov.core.browser.local_browser import LocalBrowserError, LocalBrowserStatus
from kerkov.core.browser.local_browser_command import (
    BROWSER_APPROVE,
    BROWSER_CACHE_NOTE,
    BROWSER_DISCONNECTED,
    BROWSER_NEEDS_MCP,
    BROWSER_NOT_CONNECTED,
    BROWSER_STARTING,
    BROWSER_USAGE,
    BrowserCommand,
    browser_status_lines,
    parse_browser_command,
)
from kerkov.core.cancellable_task import (
    EventInterrupt,
    InterruptedByUser,
    run_cancellable,
)
from kerkov.web.runtime.events import WebEventBus

LOCAL_BROWSER_CLOSE_WARNING = (
    "The local browser was disconnected, but its server did not shut down cleanly. "
    "Check the server logs."
)


async def run_browser_command(
    session: Any, message: str, bus: WebEventBus, interrupt: EventInterrupt
) -> None:
    """Answer one `/browser` command with a reply card."""
    command = parse_browser_command(message)
    if command.action == "invalid":
        _reply(bus, "Invalid /browser command", [BROWSER_USAGE], failed=True)
    elif command.action == "status":
        lines = browser_status_lines(session.local_browser.status())
        _reply(bus, "Local browser", lines)
    elif command.action == "off":
        if await session.disconnect_local_browser():
            lines = [BROWSER_DISCONNECTED, BROWSER_CACHE_NOTE]
            _reply(bus, "Local browser disconnected", lines)
        else:
            _reply(bus, BROWSER_NOT_CONNECTED, [], failed=True)
    else:
        await _connect(session, command, bus, interrupt)


async def _connect(
    session: Any, command: BrowserCommand, bus: WebEventBus, interrupt: EventInterrupt
) -> None:
    if interrupt.interrupt_requested.is_set():
        _reply(
            bus,
            "Connection request stopped",
            ["Stopped before connecting."],
            failed=True,
        )
        return
    title = "Local browser not connected"
    if not session.config.mcp_enabled:
        _reply(bus, title, [BROWSER_NEEDS_MCP], failed=True)
        return
    _reply(bus, "Connecting your browser", [BROWSER_STARTING])
    try:
        status = await _attempt_connection(session, command, bus, interrupt)
    except InterruptedByUser:
        _reply(bus, title, ["Stopped before the connection was ready."], failed=True)
        return
    except LocalBrowserError as exc:
        # Neutral: a repeated request fails while the first connection stays up.
        _reply(bus, "Connection request failed", [str(exc)], failed=True)
        return
    lines = [*browser_status_lines(status), BROWSER_CACHE_NOTE]
    _reply(bus, "Local browser connected", lines)


async def _attempt_connection(
    session: Any, command: BrowserCommand, bus: WebEventBus, interrupt: EventInterrupt
) -> LocalBrowserStatus:
    """Connect unless Stop wins; the offered tools match the outcome either way."""
    try:
        status = await run_cancellable(
            session.local_browser.connect(
                command.browser,
                command.profile,
                on_approval_needed=lambda: _reply(
                    bus, "Approve in your browser", [BROWSER_APPROVE]
                ),
            ),
            interrupt.interrupt_requested,
        )
        if interrupt.interrupt_requested.is_set():
            # The approval landed before Stop was noticed; Stop still wins.
            await session.local_browser.disconnect()
            raise InterruptedByUser()
        return status
    finally:
        # A failed attempt may have replaced a lost connection and its tools.
        session.register_mcp_tools()


def _reply(
    bus: WebEventBus, title: str, lines: Sequence[str], *, failed: bool = False
) -> None:
    bus.emit(
        "local_browser.result",
        {"title": title, "detail": "\n".join(lines), "failed": failed},
    )
