"""Tools that act in the operator's own Chrome or Edge through Playwright MCP."""

from __future__ import annotations

import copy
import ipaddress
import re
import socket
import unicodedata
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import parse_qsl, unquote, urlsplit

from kerkov.core.approval_scope import (
    ApprovalScope,
    escape_glob_literal,
    has_plain_authority,
    split_approval_url,
    split_navigation_url,
)
from kerkov.core.process.ansi_strip import strip_ansi
from kerkov.core.secret_arguments import secret_arguments
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.mcp.mcp_tool import McpCaller, McpTool

SERVER_KEY = "local_browser"

# Points at a console log, which Kerkov deletes.
_CONSOLE_NOTICE = re.compile(
    r"^- New console entries: .*\.log#L\d+(?:-L\d+)?(?:\n|\Z)", re.MULTILINE
)
_EMPTY_EVENTS = re.compile(r"^### Events(?:\n(?!- )|\Z)", re.MULTILINE)

# Dropped so that a saved approval cannot do more than its name says: `filename`
# turns a read into a file write, `submit` and `slowly` let typing press Enter,
# and a tab opened with a `url` would skip the per-site navigation approval.
_WITHHELD_ARGUMENTS: Mapping[str, tuple[str, ...]] = {
    "browser_snapshot": ("filename",),
    "browser_find": ("filename",),
    "browser_type": ("submit", "slowly"),
    "browser_tabs": ("url", "isolatedContext"),
}
# The approval prompt shows `element`; `target` alone is a bare reference.
_REQUIRED_ARGUMENTS: Mapping[str, tuple[str, ...]] = {
    "browser_click": ("element",),
    "browser_type": ("element",),
}


class LocalBrowserTool(McpTool):
    """One pinned Playwright MCP tool; only the main assistant may hold it.

    Unlike other MCP tools its approvals may be saved: Kerkov pins the server and
    chooses the tools. Page content is still untrusted.
    """

    prompts_every_call = False

    def __init__(
        self,
        *,
        original_name: str,
        description: str,
        input_schema: Dict[str, Any],
        caller: McpCaller,
        timeout_seconds: float,
    ) -> None:
        super().__init__(
            name=f"local_{original_name}",
            server_key=SERVER_KEY,
            original_name=original_name,
            description=description,
            input_schema=_narrowed_schema(original_name, input_schema),
            caller=caller,
            timeout_seconds=timeout_seconds,
        )
        self.description = f"[Operator's own browser] {description.strip()}"

    @property
    def mcp_server(self) -> Optional[str]:
        """None: connecting is the operator's opt-in, so size never hides it."""
        return None

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        return ApprovalScope.whole_tool()

    def omitted_params(self) -> Dict[str, Any]:
        # Closing the current tab must not also approve closing one by `index`.
        return dict.fromkeys(self._schema.get("properties", {}))

    async def run(self, toolParams: ToolParams) -> ToolResult:
        result = await super().run(toolParams)
        output = _without_console_notice(strip_ansi(result.output))
        if result.success and not output.strip():
            output = "Done. The page may have changed; look before the next action."
        error = result.error and _without_console_notice(strip_ansi(result.error))
        return result.model_copy(update={"output": output, "error": error})


class LocalBrowserElementTool(LocalBrowserTool):
    """Click and type: element references are reassigned on every page."""

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        # A rule pinned to `e12` would match an unrelated element elsewhere, and
        # typed text must not reach the rules file, so only the whole tool is left.
        return ApprovalScope.whole_tool(volatile=params)

    def omitted_params(self) -> Dict[str, Any]:
        return {}


class LocalBrowserNavigateTool(LocalBrowserTool):
    """Navigation, limited to web pages and approved per site."""

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        url = params.get("url")
        if not url:
            return ApprovalScope.exact_only()
        try:
            parts = split_navigation_url(str(url))
        except ValueError:
            return ApprovalScope(saveable=False)
        if not has_plain_authority(str(url)):
            return ApprovalScope(saveable=False)
        # Sign-in callbacks and signed links can put secrets outside the authority.
        for fields in (parts.query, parts.fragment):
            params_in_url = dict(parse_qsl(fields, keep_blank_values=True))
            if secret_arguments(params_in_url) or any(
                name.casefold() in {"code", "sig", "signature", "state"}
                for name in params_in_url
            ):
                return ApprovalScope(saveable=False)
        origin = escape_glob_literal(f"{parts.scheme}://{parts.netloc}")
        return ApprovalScope.matching(
            {"url": f"{origin}/*"},
            exact_overrides={"url": escape_glob_literal(parts.geturl())},
        )

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        error = super().validate_params(toolParams)
        if error:
            return error
        url = str((toolParams.model_extra or {})["url"])
        # Going to `chrome://` moves the operator's tab there and then loses it.
        try:
            parts = split_approval_url(url)
        except ValueError:
            return "url: only http and https pages can be opened"
        # A browser ends the host there, so it would open a host not checked below.
        if "\\" in urlsplit(url.strip()).netloc:
            return "url: the host cannot contain a backslash"
        # Kerkov's own web console may be open in this browser, where a page
        # could steer the assistant into approving its own calls.
        if _is_this_computer(parts.hostname or ""):
            return "url: addresses on this computer need the isolated `browser`"
        return None


class LocalBrowserTabsTool(LocalBrowserTool):
    """List, open, select and close the tabs this session may use."""

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        return ApprovalScope.keeping(params, ["action"])


_TOOL_CLASSES: Dict[str, type[LocalBrowserTool]] = {
    "browser_navigate": LocalBrowserNavigateTool,
    "browser_snapshot": LocalBrowserTool,
    "browser_find": LocalBrowserTool,
    "browser_wait_for": LocalBrowserTool,
    "browser_click": LocalBrowserElementTool,
    "browser_type": LocalBrowserElementTool,
    "browser_press_key": LocalBrowserTool,
    "browser_tabs": LocalBrowserTabsTool,
}


def build_local_browser_tools(
    discovered: List[Any], *, caller: McpCaller, timeout_seconds: float
) -> List[LocalBrowserTool]:
    """The allowed tools among those the server advertised, in a stable order."""
    offered = {info.name: info for info in discovered}
    return [
        tool_class(
            original_name=name,
            description=offered[name].description,
            input_schema=offered[name].input_schema,
            caller=caller,
            timeout_seconds=timeout_seconds,
        )
        for name, tool_class in sorted(_TOOL_CLASSES.items())
        if name in offered
    ]


def without_local_browser_tools(tools: Iterable[BaseTool]) -> List[BaseTool]:
    """What remains once the browser disconnects, as every engagement switch does."""
    return [tool for tool in tools if not isinstance(tool, LocalBrowserTool)]


def _without_console_notice(text: str) -> str:
    kept, removed = _CONSOLE_NOTICE.subn("", text)
    return _EMPTY_EVENTS.sub("", kept).rstrip("\n") if removed else text


def _browser_host(host: str) -> str:
    """The host a browser opens: percent-decoded, with Unicode forms mapped to ASCII."""
    name = unicodedata.normalize("NFKC", unquote(host))
    try:
        name = name.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return name.rstrip(".").lower()


def _is_this_computer(host: str) -> bool:
    name = _browser_host(host)
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        # Browsers also accept short and numeric forms such as `127.1`.
        address = ipaddress.ip_address(
            name if ":" in name else socket.inet_ntoa(socket.inet_aton(name))
        )
    except (OSError, ValueError):
        return False
    mapped = getattr(address, "ipv4_mapped", None) or address
    return mapped.is_loopback or mapped.is_unspecified


def _narrowed_schema(name: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    narrowed = copy.deepcopy(schema)
    properties = narrowed.get("properties", {})
    for argument in _WITHHELD_ARGUMENTS.get(name, ()):
        properties.pop(argument, None)
    required = list(narrowed.get("required", []))
    required += [
        argument
        for argument in _REQUIRED_ARGUMENTS.get(name, ())
        if argument in properties and argument not in required
    ]
    narrowed["required"] = [argument for argument in required if argument in properties]
    # Refuses the withheld arguments instead of forwarding them.
    narrowed["additionalProperties"] = False
    return narrowed
