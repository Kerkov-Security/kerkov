"""Connect the configured MCP servers and expose their tools to a front end.

Tools are discovered once per connection and frozen: the advertised tool list sits
inside the provider's cached prompt prefix, so it changes only on an explicit,
visible connect or disconnect.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
)

from kerkov.core.config_manager import environment_key
from kerkov.core.credentials import CredentialManager, credential_spec_for_env_var
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.mcp.config import (
    McpConfig,
    McpConfigError,
    McpServerConfig,
    MissingKeyError,
    ResolvedServer,
    is_plain_remote_http,
    load_mcp_config,
    resolve_server,
)
from kerkov.core.mcp.connection import (
    CONNECT_TIMEOUT_SECONDS,
    ClientFactory,
    HttpClientFactory,
    McpCallError,
    McpConnection,
    McpToolInfo,
    McpUnavailableError,
    list_all_tools,
    preload_sdk,
    require_sdk,
)
from kerkov.core.mcp.naming import map_tool_names
from kerkov.core.mcp.oauth import (
    LOGIN_TIMEOUT_SECONDS,
    CredentialTokenStorage,
    LoginCancelled,
    LoopbackAuthorization,
    build_machine_provider,
    build_oauth_provider,
    forget_login,
)
from kerkov.tools.mcp.mcp_tool import (
    McpServerTool,
    McpTool,
    SchemaNotRepresentableError,
    TrustedMcpTool,
)
from kerkov.tools.mcp.resource_tool import (
    RESOURCE_TOOL_SUFFIX,
    McpResourceTool,
    TrustedMcpResourceTool,
)

logger = get_logger("McpManager")

PLAINTEXT_OAUTH = (
    "OAuth would send a bearer token in the clear to a non-loopback host; "
    "use an https url"
)
MACHINE_AUTH = "oauth: client credentials"

_CREDENTIAL_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_MAX_PROMPT_PAGES = 20

ClientFactoryProvider = Callable[[ResolvedServer], Optional[ClientFactory]]


@dataclass
class ServerStatus:
    """One `/mcp` row: what is configured and what happened when connecting."""

    key: str
    transport: str
    enabled: bool
    state: str
    auth: str
    trusted: bool = False
    resources: Optional[str] = None
    watch: Optional[str] = None
    pid: Optional[int] = None
    advertised: Optional[int] = None
    exposed: Optional[int] = None
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    tools: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PromptArgument:
    name: str
    description: str = ""
    required: bool = False


@dataclass(frozen=True)
class PromptInfo:
    """One prompt template a server offers, for `/mcp prompts`."""

    server: str
    name: str
    description: str = ""
    arguments: Tuple[PromptArgument, ...] = ()

    @property
    def required(self) -> Tuple[str, ...]:
        return tuple(arg.name for arg in self.arguments if arg.required)


@dataclass(frozen=True)
class PromptListing:
    prompts: Tuple[PromptInfo, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ReconnectResult:
    """What `/mcp connect` did: servers dropped from the file, and each attempt."""

    removed: Tuple[str, ...] = ()
    attempted: Dict[str, Optional[str]] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.removed or self.attempted)


@dataclass(frozen=True)
class LogoutResult:
    """What `/mcp logout` did, and anything it could not confirm as removed."""

    applies: bool
    warnings: Tuple[str, ...] = ()


@dataclass
class _Server:
    config: McpServerConfig
    connection: Optional[McpConnection] = None
    tools: List[McpTool] = field(default_factory=list)
    resource_tool: Optional[McpResourceTool] = None
    discovered: List[McpToolInfo] = field(default_factory=list)
    stale: bool = False
    advertised: Optional[int] = None
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    error: Optional[str] = None
    auth: str = "none"
    disconnected: bool = False
    login_marker: Any = None


class McpManager:
    """Owns every MCP connection for one front-end process."""

    def __init__(
        self,
        config_path: Path,
        *,
        credentials: CredentialManager,
        client_factory_provider: Optional[ClientFactoryProvider] = None,
        http_client_factory: Optional[HttpClientFactory] = None,
        environment: Optional[Mapping[str, str]] = None,
        untrusted_names: AbstractSet[str] = frozenset(),
        on_warning: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config_path = config_path
        self._credentials = credentials
        self._client_factory_provider = client_factory_provider
        self._http_client_factory = http_client_factory
        self._on_warning = on_warning
        source = environment if environment is not None else os.environ
        # Values an untrusted `.env` (one in a target's checkout) supplied must
        # never fill a placeholder in a server's command, arguments or env.
        self._environment: Mapping[str, str] = (
            _Hiding(source, untrusted_names) if untrusted_names else source
        )
        self._lookup_credentials = (
            credentials.with_environment(self._environment)
            if untrusted_names
            else credentials
        )
        self._servers: Dict[str, _Server] = {}
        self._removed: List[Tuple[str, McpConnection]] = []
        self._reserved: frozenset[str] = frozenset()
        self.config: Optional[McpConfig] = None
        self.load_error: Optional[str] = None

    @property
    def configured(self) -> bool:
        return bool(self._servers) or bool(self.config and self.config.errors)

    def warnings(self) -> Tuple[str, ...]:
        return self.config.warnings if self.config else ()

    def load(self) -> None:
        """(Re)read `mcp.json`, keeping live connections for unchanged servers.

        A removed server's live connection is closed by `reload()` or `close()`.
        """
        try:
            self.config = load_mcp_config(self.config_path)
            self.load_error = None
        except McpConfigError as exc:
            self.config = None
            self.load_error = str(exc)
            return
        current = {server.key: server for server in self.config.servers}
        for key in list(self._servers):
            if key not in current:
                removed = self._servers.pop(key)
                if removed.connection is not None:
                    self._removed.append((key, removed.connection))
        for key, server in current.items():
            existing = self._servers.get(key)
            if existing is None or existing.connection is None:
                self._servers[key] = _Server(
                    config=server, auth=self._idle_auth_label(server)
                )
            else:
                existing.config = server

    async def reload(self) -> List[str]:
        """`load()`, then close servers removed from the file; returns their keys."""
        self.load()
        return await self._close_removed()

    async def _close_removed(self) -> List[str]:
        removed, self._removed = self._removed, []
        await asyncio.gather(
            *(connection.close() for _, connection in removed),
            return_exceptions=True,
        )
        return [key for key, _ in removed]

    async def reconnect(self, key: Optional[str] = None) -> ReconnectResult:
        """Re-read the file, then connect `key` or every enabled unconnected server.

        `attempted` maps each server tried to its error, or None when it connected.
        """
        removed = tuple(await self.reload())
        if self.load_error:
            return ReconnectResult(removed=removed)
        keys = (
            [key]
            if key is not None
            else [
                row.key
                for row in self.status()
                if row.enabled and row.state != "connected"
            ]
        )
        errors = await asyncio.gather(*(self.connect(k) for k in keys))
        return ReconnectResult(removed=removed, attempted=dict(zip(keys, errors)))

    async def start(self, reserved_names: AbstractSet[str]) -> None:
        """Load the file and connect every enabled server concurrently."""
        self._reserved = frozenset(reserved_names)
        self.load()
        if self._client_factory_provider is None and any(
            s.config.enabled for s in self._servers.values()
        ):
            # The SDK takes a second or more to import; `connect` then finds it
            # loaded instead of freezing the interface.
            await asyncio.to_thread(preload_sdk)
        keys = [key for key, s in self._servers.items() if s.config.enabled]
        if keys:
            await asyncio.gather(*(self.connect(key) for key in keys))

    async def connect(
        self, key: str, *, login: Optional[LoopbackAuthorization] = None
    ) -> Optional[str]:
        """Connect one server; returns an error message, or None when connected.

        Only a `login` (from `/mcp login`) may run an interactive OAuth flow.
        """
        server = self._servers.get(key)
        if server is None:
            return f"no server named {key!r} in {self.config_path}"
        if server.connection is not None:
            await self.disconnect(key)
        server.error = None
        server.disconnected = False
        server.skipped = []
        server.advertised = None
        try:
            if self._client_factory_provider is None:
                require_sdk()
            resolved = resolve_server(server.config, self._lookup)
        except MissingKeyError as exc:
            server.auth = "missing key"
            server.error = (
                f"{exc}; store it with `/mcp key {key} {exc.names[0]}` or set it in "
                "the environment"
            )
            return server.error
        except (McpUnavailableError, McpConfigError) as exc:
            server.error = str(exc)
            return server.error
        machine = server.config.oauth.machine
        server.auth = MACHINE_AUTH if machine else _auth_label(resolved)
        # Emitted here rather than carried on the status row: by the time a
        # caller could read a row, the header has already gone over the wire.
        for warning in resolved.warnings:
            self._warn(warning)
        storage = None if machine else self._oauth_storage(server.config, resolved)
        auth, marker = None, None
        if machine or (storage is not None and (login or storage.stored().logged_in)):
            # Checked on the resolved URL: a `${KEY}` placeholder hides the scheme
            # from the parse-time warning, and the provider's `Authorization`
            # header is not one of the configured ones that warning sees.
            if is_plain_remote_http(resolved.url or ""):
                server.auth = "oauth: refused"
                server.error = PLAINTEXT_OAUTH
                return server.error
            try:
                if storage is not None:
                    auth, marker = build_oauth_provider(
                        server.config, resolved.url or "", storage, login
                    )
                else:
                    auth, marker = build_machine_provider(server.config, resolved)
            except McpConfigError as exc:
                server.error = str(exc)
                return server.error

        factory = (
            self._client_factory_provider(resolved)
            if self._client_factory_provider is not None
            else None
        )
        connection = McpConnection(
            resolved,
            client_factory=factory,
            http_client_factory=self._http_client_factory,
            auth=auth,
            on_tools_changed=(
                (lambda: self._mark_stale(key))
                if server.config.tools_list_changed
                else None
            ),
        )
        server.connection = connection
        server.stale = False
        try:
            # A login waits on the operator's browser, not just the server.
            timeout = LOGIN_TIMEOUT_SECONDS if login else CONNECT_TIMEOUT_SECONDS
            discovered = await connection.start(timeout)
        except (McpCallError, LoginCancelled) as exc:
            server.error = (
                (marker.failure if marker is not None else None)
                or str(exc)
                or connection.describe_state()
            )
            server.connection = None
            server.auth = self._failed_auth_label(server, resolved, connection, marker)
            # Only for an ordinary connect: telling the operator to run the
            # command they are running would hide why the login itself failed.
            if server.auth == "oauth: needs login" and login is None:
                server.error = f"login required; run `/mcp login {key}`"
            return server.error
        if auth is not None:
            server.auth = MACHINE_AUTH if machine else "oauth: logged in"
        server.login_marker = marker
        server.discovered = discovered
        server.advertised = len(discovered)
        server.tools = self._build_tools(server, discovered)
        if server.config.resources and await _offers_resources(connection):
            resource_class = (
                TrustedMcpResourceTool if server.config.trusted else McpResourceTool
            )
            server.resource_tool = resource_class(
                name=resource_tool_name(key),
                server_key=key,
                request=self._resource_request,
                timeout_seconds=server.config.timeout_seconds,
            )
        logger.info(
            "MCP server %s connected: %d tools advertised, %d exposed",
            key,
            len(discovered),
            len(server.tools),
        )
        return None

    async def logout(self, key: str) -> LogoutResult:
        """Forget a server's OAuth tokens and registration, and disconnect it."""
        server = self._servers.get(key)
        if server is None or not server.config.remote:
            return LogoutResult(applies=False)
        await self.disconnect(key)
        # By server name, not by resolved URL: a missing `${KEY}` placeholder must
        # not be the reason a usable token stays in the credential store.
        warnings = forget_login(self._credentials, server.config.key)
        server.auth = self._idle_auth_label(server.config)
        return LogoutResult(applies=True, warnings=tuple(warnings))

    def missing_keys(self, key: str) -> Tuple[str, ...]:
        """Required placeholders that kept an enabled, unconnected server out."""
        server = self._servers.get(key)
        if server is None or not server.config.enabled or server.connection:
            return ()
        try:
            resolve_server(server.config, self._lookup)
        except MissingKeyError as exc:
            return tuple(exc.names)
        except McpConfigError:
            pass
        return ()

    def login_port(self, key: str) -> Optional[int]:
        """The callback port a login must use, when a registration fixed one."""
        server = self._servers.get(key)
        if server is None:
            return None
        try:
            resolved = resolve_server(server.config, self._lookup)
        except (MissingKeyError, McpConfigError):
            return None
        storage = self._oauth_storage(server.config, resolved)
        return storage.redirect_port() if storage else None

    def oauth_problem(self, key: str) -> Optional[str]:
        """Why `/mcp login` cannot apply to this server, or None."""
        server = self._servers.get(key)
        if server is None:
            return f"no server named {key!r} in {self.config_path}"
        if not server.config.remote:
            return "OAuth applies only to http and sse servers"
        if _sends_authorization(server.config):
            return "this server already sends an Authorization header"
        if server.config.oauth.machine:
            return (
                f"this server uses the {server.config.oauth.grant} grant, which "
                f"needs no login; `/mcp connect {key}` fetches a token"
            )
        return None

    def login_problem(self, key: str) -> Optional[str]:
        """Why `/mcp login` cannot run for this server, or None."""
        problem = self.oauth_problem(key)
        if problem:
            return problem
        config = self._servers[key].config
        try:
            resolved = resolve_server(config, self._lookup)
        except (MissingKeyError, McpConfigError):
            return None  # The connect below reports it.
        return PLAINTEXT_OAUTH if is_plain_remote_http(resolved.url or "") else None

    async def disconnect(self, key: str) -> bool:
        server = self._servers.get(key)
        if server is None or server.connection is None:
            return False
        connection, server.connection = server.connection, None
        server.tools = []
        server.resource_tool = None
        server.disconnected = True
        await connection.close()
        return True

    async def close(self) -> None:
        """Close every connection; quit paths call this so no server outlives Kerkov."""
        await asyncio.gather(
            self._close_removed(),
            *(self.disconnect(key) for key in list(self._servers)),
            return_exceptions=True,
        )

    async def apply_tool_changes(self) -> List[str]:
        """Refetch the tools of servers that announced a change; returns those that did.

        Front ends call this at a turn boundary, never mid-turn, and re-register
        when the answer is not empty: the advertised list is the cached prefix.
        """
        changed: List[str] = []
        for key in sorted(self._servers):
            server = self._servers[key]
            if not server.stale or server.connection is None:
                continue
            server.stale = False
            try:
                discovered = await server.connection.request(
                    list_all_tools, CONNECT_TIMEOUT_SECONDS
                )
            except McpCallError as exc:
                server.stale = True
                logger.warning("MCP server %s: tools not refetched: %s", key, exc)
                continue
            if discovered == server.discovered:
                continue
            server.discovered = discovered
            server.advertised = len(discovered)
            server.skipped = []
            server.tools = self._build_tools(server, discovered)
            changed.append(key)
            logger.info(
                "MCP server %s changed its tools: %d advertised, %d exposed",
                key,
                len(discovered),
                len(server.tools),
            )
        return changed

    def _mark_stale(self, key: str) -> None:
        server = self._servers.get(key)
        if server is not None:
            server.stale = True

    def cancel_inflight(self) -> int:
        """Cancel running calls but keep connections (engagement switches)."""
        return sum(
            server.connection.cancel_calls()
            for server in self._servers.values()
            if server.connection is not None
        )

    def tools(self) -> List[McpServerTool]:
        """Every exposed tool, in a stable order for the cached prompt prefix."""
        tools: List[McpServerTool] = []
        for server in self._servers.values():
            tools.extend(server.tools)
            if server.resource_tool is not None:
                tools.append(server.resource_tool)
        return sorted(tools, key=lambda tool: tool.name)

    def status(self) -> List[ServerStatus]:
        rows: List[ServerStatus] = []
        for key in sorted(self._servers):
            server = self._servers[key]
            if server.connection is not None:
                state = server.connection.describe_state()
            elif server.error:
                state = f"failed: {server.error}"
            elif server.disconnected:
                state = "disconnected"
            else:
                state = "not started" if server.config.enabled else "disabled"
            rows.append(
                ServerStatus(
                    key=key,
                    transport=server.config.transport,
                    enabled=server.config.enabled,
                    state=state,
                    auth=server.auth,
                    trusted=server.config.trusted,
                    resources=(
                        server.resource_tool.name if server.resource_tool else None
                    ),
                    watch=(
                        server.connection.watch
                        if server.connection is not None
                        else None
                    ),
                    pid=(
                        server.connection.pid if server.connection is not None else None
                    ),
                    advertised=server.advertised,
                    exposed=(
                        len(server.tools) if server.advertised is not None else None
                    ),
                    skipped=list(server.skipped),
                    tools={tool.name: tool.original_name for tool in server.tools},
                )
            )
        if self.config:
            for key, error in sorted(self.config.errors.items()):
                rows.append(
                    ServerStatus(
                        key=key,
                        transport="?",
                        enabled=False,
                        state=f"invalid config: {error}",
                        auth="-",
                    )
                )
        return rows

    def server_config(self, key: str) -> Optional[McpServerConfig]:
        server = self._servers.get(key)
        return server.config if server else None

    async def list_prompts(self, key: Optional[str] = None) -> PromptListing:
        """Every connected server's prompts, listed live: they never reach the prefix.

        A server that does not offer prompts is left out, unless it was named.
        """
        keys = [key] if key is not None else sorted(self._servers)
        prompts: List[PromptInfo] = []
        errors: Dict[str, str] = {}
        for server_key in keys:
            server = self._servers.get(server_key)
            if server is None or server.connection is None:
                if key is not None:
                    errors[server_key] = "not connected"
                continue
            if "prompts" not in server.connection.capabilities:
                if key is not None:
                    errors[server_key] = "offers no prompts"
                continue
            try:
                prompts.extend(await self._server_prompts(server))
            except McpCallError as exc:
                errors[server_key] = str(exc)
        return PromptListing(prompts=tuple(prompts), errors=errors)

    async def get_prompt(
        self, key: str, name: str, arguments: Mapping[str, str]
    ) -> Any:
        """The SDK's `GetPromptResult` for one prompt."""
        server = self._servers.get(key)
        timeout = server.config.timeout_seconds if server else CONNECT_TIMEOUT_SECONDS
        return await self._request(
            key, lambda client: client.get_prompt(name, dict(arguments)), timeout
        )

    async def _server_prompts(self, server: _Server) -> List[PromptInfo]:
        assert server.connection is not None
        found: List[PromptInfo] = []
        cursor: Optional[str] = None
        for _ in range(_MAX_PROMPT_PAGES):
            page = await server.connection.request(
                lambda client: client.list_prompts(cursor=cursor),
                CONNECT_TIMEOUT_SECONDS,
            )
            found.extend(
                PromptInfo(
                    server=server.config.key,
                    name=prompt.name,
                    description=" ".join((prompt.description or "").split()),
                    arguments=tuple(
                        PromptArgument(
                            name=arg.name,
                            description=" ".join((arg.description or "").split()),
                            required=bool(arg.required),
                        )
                        for arg in prompt.arguments or []
                    ),
                )
                for prompt in page.prompts
            )
            cursor = page.next_cursor
            if not cursor:
                break
        return sorted(found, key=lambda prompt: prompt.name)

    async def _call(
        self, key: str, tool_name: str, arguments: Dict[str, Any], timeout: float
    ) -> Any:
        return await self._request(
            key, lambda client: client.call_tool(tool_name, arguments), timeout
        )

    async def _resource_request(
        self, key: str, action: str, argument: Optional[str], timeout: float
    ) -> Any:
        """`list` and `templates` take a cursor; `read` takes the URI."""
        if action == "read":
            return await self._request(
                key, lambda client: client.read_resource(argument or ""), timeout
            )
        if action == "templates":
            return await self._request(
                key,
                lambda client: client.list_resource_templates(cursor=argument),
                timeout,
            )
        return await self._request(
            key, lambda client: client.list_resources(cursor=argument), timeout
        )

    async def _request(self, key: str, send: Any, timeout: float) -> Any:
        server = self._servers.get(key)
        if server is None or server.connection is None:
            raise McpCallError(
                f"MCP server {key} is not connected; reconnect with `/mcp connect {key}`"
            )
        try:
            return await server.connection.request(send, timeout)
        except McpCallError:
            if server.login_marker is not None and server.login_marker.login_required:
                server.auth = "oauth: needs login"
                raise McpCallError(
                    f"MCP server {key} rejected the stored login and could not "
                    f"refresh it; the operator must run `/mcp login {key}`"
                ) from None
            raise

    def _build_tools(self, server: _Server, discovered: List[Any]) -> List[McpTool]:
        permitted = [
            info for info in discovered if server.config.tools.permits(info.name)
        ]
        taken = set(self._reserved) | {
            tool.name
            for other in self._servers.values()
            if other is not server
            for tool in other.tools
        }
        # Held back whether or not the server offers resources, so a tool's
        # mapped name never depends on a capability.
        taken.add(resource_tool_name(server.config.key))
        by_original = {info.name: info for info in permitted}
        mapped = map_tool_names(server.config.key, by_original, taken)
        tools: List[McpTool] = []
        # Fixed at connect, with the tool list: trust changes on reconnect.
        tool_class = TrustedMcpTool if server.config.trusted else McpTool
        for name, original in sorted(mapped.items()):
            info = by_original[original]
            try:
                tools.append(
                    tool_class(
                        name=name,
                        server_key=server.config.key,
                        original_name=original,
                        description=info.description,
                        input_schema=info.input_schema,
                        caller=self._call,
                        timeout_seconds=server.config.timeout_seconds,
                    )
                )
            except SchemaNotRepresentableError as exc:
                server.skipped.append((original, str(exc)))
                logger.warning(
                    "MCP server %s: tool %s skipped, schema not representable: %s",
                    server.config.key,
                    original,
                    exc,
                )
        return tools

    def _warn(self, text: str) -> None:
        logger.warning("%s", text)
        if self._on_warning is not None:
            self._on_warning(text)

    def _oauth_storage(
        self, config: McpServerConfig, resolved: ResolvedServer
    ) -> Optional[CredentialTokenStorage]:
        if not config.remote or _sends_authorization(config):
            return None
        return CredentialTokenStorage(self._credentials, config, resolved.url or "")

    def _failed_auth_label(
        self,
        server: _Server,
        resolved: ResolvedServer,
        connection: McpConnection,
        marker: Any,
    ) -> str:
        if marker is not None and marker.refused:
            return "oauth: refused"
        if marker is not None and marker.login_required:
            return "oauth: needs login"
        if connection.auth_failure is None:
            return server.auth
        if server.config.oauth.machine:
            # The token endpoint or the server refused the client's credentials.
            return "oauth: rejected"
        if resolved.sends_credentials:
            return "rejected"
        challenge = (connection.auth_challenge or "").lower()
        if self._oauth_storage(server.config, resolved) is not None and (
            "resource_metadata" in challenge or challenge.startswith("bearer")
        ):
            return "oauth: needs login"
        return "credentials required"

    def _idle_auth_label(self, config: McpServerConfig) -> str:
        """Auth state before any connection, from what is stored."""
        if not config.remote or _sends_authorization(config):
            return "none"
        try:
            resolved = resolve_server(config, self._lookup)
        except MissingKeyError:
            return "missing key"
        except McpConfigError:
            return "none"  # Connecting reports the malformed URL.
        if config.oauth.machine:
            return MACHINE_AUTH
        storage = self._oauth_storage(config, resolved)
        stored = storage.stored() if storage else None
        if stored and stored.logged_in:
            if stored.expired and not stored.refreshable:
                return "oauth: expired"
            return "oauth: logged in"
        if config.oauth.client_id or config.oauth.scope or config.oauth.callback_port:
            return "oauth: not logged in"
        return "none"

    def _lookup(self, name: str) -> Tuple[Optional[str], str]:
        if _CREDENTIAL_NAME.fullmatch(name):
            spec = credential_spec_for_env_var(name)
            value = self._lookup_credentials.get(spec)
            if value:
                return value, self._lookup_credentials.source(spec) or "environment"
            return None, ""
        value = self._environment.get(name)
        return (value, "environment") if value else (None, "")


async def _offers_resources(connection: McpConnection) -> bool:
    """Whether the server lists any resource or template, checked once at connect.

    SDK servers advertise the capability even with nothing to read, and every
    advertised tool enlarges the cached prompt prefix on every request.
    """
    if "resources" not in connection.capabilities:
        return False
    try:
        listed = await connection.request(
            lambda client: client.list_resources(), CONNECT_TIMEOUT_SECONDS
        )
        if listed.resources:
            return True
        templates = await connection.request(
            lambda client: client.list_resource_templates(), CONNECT_TIMEOUT_SECONDS
        )
        return bool(templates.resource_templates)
    except McpCallError as exc:
        logger.warning(
            "MCP server %s: resources not listed, so not exposed: %s",
            connection.key,
            exc,
        )
        return False


def resource_tool_name(server_key: str) -> str:
    return f"mcp__{server_key}__{RESOURCE_TOOL_SUFFIX}"


class _Hiding(Mapping[str, str]):
    """A live view of an environment without some names."""

    def __init__(self, source: Mapping[str, str], hidden: AbstractSet[str]) -> None:
        self._source = source
        self._hidden = frozenset(map(environment_key, hidden))

    def __getitem__(self, name: str) -> str:
        if environment_key(name) in self._hidden:
            raise KeyError(name)
        return self._source[name]

    def __iter__(self) -> Iterator[str]:
        return (
            name for name in self._source if environment_key(name) not in self._hidden
        )

    def __len__(self) -> int:
        return sum(1 for _ in self)


def _sends_authorization(config: McpServerConfig) -> bool:
    return any(name.lower() == "authorization" for name in config.headers)


def _auth_label(resolved: ResolvedServer) -> str:
    if resolved.key_sources:
        sources = sorted(set(resolved.key_sources.values()))
        label = "key (" + ", ".join(sources) + ")"
    elif resolved.sends_credentials:
        label = "key (config)"
    elif resolved.absent_optional:
        return "no key (optional)"
    else:
        return "none"
    if resolved.absent_optional:
        label += "; optional absent: " + ", ".join(resolved.absent_optional)
    return label
