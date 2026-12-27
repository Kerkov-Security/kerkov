"""`/browser` parsing and wording shared by the CLI and the web console."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from kerkov.core.browser.local_browser import (
    APPROVAL_TIMEOUT_SECONDS,
    SERVER_PACKAGE,
    START_TIMEOUT_SECONDS,
    LocalBrowserStatus,
)
from kerkov.core.browser.local_browser_profiles import CHROME, EDGE

BROWSER_USAGE = (
    "Use `/browser local [chrome|edge] [profile]`, `/browser status` or `/browser off`."
)
BROWSER_NEEDS_MCP = "The local browser needs MCP. Set MCP_ENABLED=true and restart."
BROWSER_STARTING = (
    "Starting the Playwright server. This usually takes a few seconds, but can take up "
    f"to {START_TIMEOUT_SECONDS / 60:g} minutes. The first run also downloads it. "
    "Nothing to approve yet."
)
BROWSER_APPROVE = (
    "Opening the Playwright page in your browser. Choose the tabs to share and click "
    f"Allow within {APPROVAL_TIMEOUT_SECONDS / 60:g} minutes. Kerkov acts only in those "
    "tabs and ones it opens, but a connected client can read cookies for every site in "
    "the profile."
)
BROWSER_LOST = (
    "The local browser's server stopped, so its tools were withdrawn. "
    "Run `/browser local` to connect again."
)
BROWSER_DISCONNECTED = "Local browser disconnected. Your tabs stay open."
BROWSER_NOT_CONNECTED = "The local browser is not connected."
BROWSER_CACHE_NOTE = (
    "The tool list changed; the next request rebuilds the provider's prompt cache."
)

_CHANNELS = {"chrome": CHROME, "edge": EDGE, "msedge": EDGE}


@dataclass(frozen=True)
class BrowserCommand:
    """One parsed `/browser` line; `browser` is a Playwright channel."""

    action: str
    browser: Optional[str] = None
    profile: Optional[str] = None


def parse_browser_command(text: str) -> BrowserCommand:
    """`local`, `status`, `off` or `invalid`; a profile name may contain spaces."""
    words = text.split()[1:] or ["status"]
    action, rest = words[0].lower(), words[1:]
    if action in ("status", "off") and not rest:
        return BrowserCommand(action)
    if action != "local":
        return BrowserCommand("invalid")
    browser = _CHANNELS.get(rest[0].lower()) if rest else None
    profile = " ".join(rest[1:] if browser else rest).strip("\"'")
    return BrowserCommand("local", browser, profile or None)


def browser_status_lines(status: LocalBrowserStatus) -> List[str]:
    """What `/browser status` prints, connected or not."""
    if not status.connected:
        lines = [f"{BROWSER_NOT_CONNECTED} Connect it with `/browser local`."]
        if status.detail != "off":
            lines.append(f"Server: {SERVER_PACKAGE} ({status.detail})")
        return lines
    process = f", pid {status.pid}" if status.pid else ""
    lines = [
        f"Browser: {status.browser}",
        f"Server: {SERVER_PACKAGE} ({status.detail}{process})",
        f"Tools: {len(status.tools)}, for the main assistant only",
        "Tabs when last listed:",
    ]
    return lines + [f"  {tab}" for tab in status.tabs or ("none",)]
