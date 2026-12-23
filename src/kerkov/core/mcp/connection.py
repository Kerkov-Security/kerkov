"""One long-lived connection to one MCP server.

The SDK's `Client` is strictly `async with`, and anyio requires a cancel scope to
be entered and exited in the same task, so a holder task owns that block for the
connection's lifetime. Requests do not need to run in that task: callers use the
entered client directly, raced against the holder so a dead server fails the call
instead of hanging it.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from importlib.metadata import version
from itertools import chain
from pathlib import Path
from typing import (
    IO,
    Any,
    AsyncContextManager,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
)

from kerkov.core.logging.logger_factory import (
    get_logger,
    logging_dir,
    prepare_logging_dir,
)
from kerkov.core.mcp.config import SSE, STDIO, ResolvedServer, redact_urls
from kerkov.core.mcp.elicitation import (
    NOBODY_TO_ASK,
    UNSUPPORTED_FORM,
    elicitation_callback,
)

logger = get_logger("McpConnection")

CONNECT_TIMEOUT_SECONDS = 30.0
# A dropped watch is opened again after this long; events missed meanwhile are
# caught by refetching, since a subscription has no replay.
WATCH_RETRY_SECONDS = 5.0
CLOSE_TIMEOUT_SECONDS = 10.0
HTTP_TIMEOUT_SECONDS = 30.0
# A server may hold a response stream open while a long tool call runs.
HTTP_READ_TIMEOUT_SECONDS = 300.0
AUTH_FAILURE_STATUSES = (401, 403)
_MAX_LIST_PAGES = 100
# `httpx2` is the MCP SDK's HTTP client and nothing else in Kerkov uses it.
_HTTP_LIBRARY_LOGGER = "httpx2"
# A log record names no server, so every connected server's `url` keys apply.
# Keyed by connection, not server key: each web socket has its own manager, so
# closing one tab's connection must not unregister another's substitutions.
_URL_KEYS: Dict["McpConnection", Tuple[Tuple[str, str], ...]] = {}
# The SDK's default sampling, elicitation and roots callbacks refuse with these
# messages when a server asks for input mid-call. Kerkov registers only an
# elicitation callback (unless a server opts out): registering one advertises
# the capability and invites requests.
_INVALID_REQUEST = -32600
_DECLINED_INPUT = {
    "Elicitation not supported": "input from the user (elicitation)",
    "Sampling not supported": "a model completion (sampling)",
    "List roots not supported": "the client's filesystem roots",
}
_UNANSWERED_INPUT = {
    NOBODY_TO_ASK: (
        "nobody can answer it here: a delegated agent's call, a run without an "
        "operator, or the web console, which cannot show these requests yet"
    ),
    UNSUPPORTED_FORM: "a form with fields Kerkov cannot show",
}

# Server capabilities Kerkov acts on, read from the initialize result.
_CAPABILITIES = ("tools", "resources", "prompts")

ClientFactory = Callable[[], AsyncContextManager[Any]]
ClientRequest = Callable[[Any], Awaitable[Any]]
HttpClientFactory = Callable[[Dict[str, str]], Any]


class McpUnavailableError(RuntimeError):
    """The `mcp` SDK is missing from this installation."""


class McpCallError(RuntimeError):
    """A tool call could not be completed (protocol error, timeout, lost server)."""


class ConnectionState(str, Enum):
    NOT_STARTED = "not started"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass(frozen=True)
class McpToolInfo:
    """A tool as the server advertised it at discovery."""

    name: str
    description: str
    input_schema: Dict[str, Any]


def require_sdk() -> None:
    """Raise an actionable error when the MCP SDK is missing."""
    try:
        import mcp  # noqa: F401
    except ImportError as exc:
        raise McpUnavailableError(
            "The MCP SDK is missing from this installation. Run `uv sync` in a "
            "checkout, or reinstall Kerkov."
        ) from exc


def preload_sdk() -> None:
    """Import the SDK if it is installed; `require_sdk` reports it if not."""
    try:
        import mcp  # noqa: F401
        import mcp.client.stdio  # noqa: F401
    except ImportError:
        pass


def server_log_path(server_key: str) -> Path:
    """Where a stdio server's stderr goes, so it never draws over the prompt."""
    return logging_dir() / "mcp" / f"{server_key}.log"


# The connection whose holder task is starting a stdio server.
_SPAWNING: ContextVar[Optional["McpConnection"]] = ContextVar(
    "mcp_spawning", default=None
)


def _capture_stdio_pids() -> None:
    """Wrap the SDK's private spawn, the only place a stdio server's PID shows.

    An SDK release that moves it costs the PID and nothing else.
    """
    from mcp.client import stdio

    spawn = getattr(stdio, "_create_platform_compatible_process", None)
    if spawn is None or getattr(spawn, "records_pid", False):
        return

    async def recording_spawn(*args: Any, **kwargs: Any) -> Any:
        process = await spawn(*args, **kwargs)
        connection = _SPAWNING.get()
        if connection is not None:
            connection._record_pid(getattr(process, "pid", None))
        return process

    recording_spawn.records_pid = True  # type: ignore[attr-defined]
    stdio._create_platform_compatible_process = recording_spawn


class McpConnection:
    """Owns one server's client for as long as Kerkov keeps it connected."""

    def __init__(
        self,
        server: ResolvedServer,
        *,
        client_factory: Optional[ClientFactory] = None,
        http_client_factory: Optional[HttpClientFactory] = None,
        auth: Any = None,
        on_tools_changed: Optional[Callable[[], None]] = None,
    ) -> None:
        self.server = server
        self.key = server.config.key
        self.state = ConnectionState.NOT_STARTED
        self.error: Optional[str] = None
        # Set from the HTTP responses themselves: the SDK reports a 401 as a
        # generic JSON-RPC error, which would hide that credentials failed.
        self.auth_failure: Optional[int] = None
        self.auth_challenge: Optional[str] = None
        self.capabilities: frozenset[str] = frozenset()
        # The stdio server's process, while it runs.
        self.pid: Optional[int] = None
        # None when not watching; otherwise "watching" or why the watch stopped.
        self.watch: Optional[str] = None
        self._on_tools_changed = on_tools_changed
        self._auth = auth
        self._client_factory = client_factory
        self._http_client_factory = http_client_factory
        self._client: Any = None
        self._holder: Optional[asyncio.Task[None]] = None
        self._stop = asyncio.Event()
        self._calls: Set[asyncio.Task[Any]] = set()
        self._errlog: Optional[IO[str]] = None

    async def start(
        self, timeout: float = CONNECT_TIMEOUT_SECONDS
    ) -> List[McpToolInfo]:
        """Connect, list every tool once, and keep the connection open."""
        if self._holder is not None:
            raise RuntimeError(f"MCP server {self.key} was already started")
        self.state = ConnectionState.CONNECTING
        ready: asyncio.Future[List[McpToolInfo]] = (
            asyncio.get_running_loop().create_future()
        )
        self._holder = asyncio.create_task(
            self._hold(ready), name=f"mcp-holder-{self.key}"
        )
        try:
            return await asyncio.wait_for(asyncio.shield(ready), timeout)
        except asyncio.TimeoutError:
            await self.close()
            self._fail(f"did not finish connecting within {timeout:g}s")
            raise McpCallError(self.error or "") from None
        except BaseException:
            await self.close()
            raise

    async def call_tool(
        self, name: str, arguments: Dict[str, Any], timeout: float
    ) -> Any:
        """Call one tool; returns the SDK's `CallToolResult`."""
        return await self.request(
            lambda client: client.call_tool(name, arguments), timeout
        )

    async def request(self, send: ClientRequest, timeout: float) -> Any:
        """Send one request through the entered client, raced against the holder."""
        if self.state is not ConnectionState.CONNECTED or self._holder is None:
            raise McpCallError(
                f"MCP server {self.key} is not connected ({self.describe_state()})"
            )
        self.auth_failure = None
        call = asyncio.create_task(send(self._client))
        self._calls.add(call)
        call.add_done_callback(self._calls.discard)
        try:
            done, _ = await asyncio.wait(
                {call, self._holder},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            call.cancel()
            raise
        if call not in done:
            call.cancel()
            if self._holder in done:
                raise McpCallError(
                    f"MCP server {self.key} disconnected during the call"
                    + (f": {self.error}" if self.error else "")
                )
            raise McpCallError(
                f"no result from MCP server {self.key} within {timeout:g}s; "
                "the server may still be working on it"
            )
        try:
            return call.result()
        except asyncio.CancelledError:
            raise McpCallError("the call was cancelled") from None
        except Exception as exc:
            message = (
                self._auth_failure_message()
                or self._declined_input_message(exc)
                or self._redact(describe_exception(exc))
            )
            raise McpCallError(message) from exc

    def cancel_calls(self) -> int:
        """Cancel every in-flight call without closing the connection."""
        pending = [call for call in self._calls if not call.done()]
        for call in pending:
            call.cancel()
        return len(pending)

    async def close(self) -> None:
        """Leave the client context in its own task, so the transport shuts down."""
        self.cancel_calls()
        holder = self._holder
        if holder is not None and not holder.done():
            self._stop.set()
            try:
                await asyncio.wait_for(asyncio.shield(holder), CLOSE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("MCP server %s did not shut down; cancelling", self.key)
                holder.cancel()
                await asyncio.gather(holder, return_exceptions=True)
        if self.state is not ConnectionState.FAILED:
            self.state = ConnectionState.CLOSED
        self._client = None
        self._close_errlog()

    def describe_state(self) -> str:
        if self.state is ConnectionState.FAILED and self.error:
            return f"failed: {self.error}"
        return self.state.value

    def _record_pid(self, pid: Optional[int]) -> None:
        self.pid = pid
        logger.info("MCP server %s started with PID %s", self.key, pid)

    async def _hold(self, ready: "asyncio.Future[List[McpToolInfo]]") -> None:
        _SPAWNING.set(self)
        try:
            async with self._open_client() as client:
                self._client = client
                self.capabilities = _capabilities(client)
                tools = (
                    await list_all_tools(client) if "tools" in self.capabilities else []
                )
                self.state = ConnectionState.CONNECTED
                ready.set_result(tools)
                if self._on_tools_changed is None:
                    await self._stop.wait()
                else:
                    await self._watch_tools(client, self._on_tools_changed)
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            self._fail(
                self._auth_failure_message() or self._redact(describe_exception(exc))
            )
            if not ready.done():
                ready.set_exception(McpCallError(self.error or ""))
            else:
                logger.warning("MCP server %s disconnected: %s", self.key, self.error)
        finally:
            self._client = None
            self.pid = None

    async def _watch_tools(self, client: Any, changed: Callable[[], None]) -> None:
        """Hold a `subscriptions/listen` stream for tool changes until closed.

        Runs in the holder task, which must enter and leave the stream itself. An
        event only flags the change; the front end refetches at a turn boundary.
        """
        from mcp.client.subscriptions import ListenNotSupportedError, SubscriptionLost
        from mcp.shared.exceptions import MCPError

        dropped = False
        while not self._stop.is_set():
            try:
                async with client.listen(tools_list_changed=True) as subscription:
                    if not subscription.honored.tools_list_changed:
                        self.watch = "not offered by the server"
                        break
                    self.watch = "watching"
                    if dropped:
                        # A boundary may have refetched during the gap, and a
                        # change made before this ack is never replayed.
                        changed()
                    await self._until_stopped(subscription, changed)
                    return
            except ListenNotSupportedError:
                self.watch = "not supported by the server's protocol version"
                break
            except SubscriptionLost as exc:
                dropped = True
                self.watch = "reconnecting"
                logger.info("MCP server %s: tool watch dropped: %s", self.key, exc)
                changed()
            except (MCPError, TimeoutError) as exc:
                self.watch = f"failed: {self._redact(describe_exception(exc))}"
                break
            try:
                await asyncio.wait_for(self._stop.wait(), WATCH_RETRY_SECONDS)
            except asyncio.TimeoutError:
                continue
        if not self._stop.is_set():
            logger.warning(
                "MCP server %s: not watching for tool changes (%s)",
                self.key,
                self.watch,
            )
        await self._stop.wait()

    async def _until_stopped(
        self, subscription: Any, changed: Callable[[], None]
    ) -> None:
        async def drain() -> None:
            async for _event in subscription:
                changed()

        events = asyncio.create_task(drain())
        stop = asyncio.create_task(self._stop.wait())
        try:
            done, _ = await asyncio.wait(
                {events, stop}, return_when=asyncio.FIRST_COMPLETED
            )
            if events in done:
                events.result()  # A lost stream raises here; a graceful end does not.
                self.watch = "ended by the server"
                await self._stop.wait()
        finally:
            for task in (events, stop):
                task.cancel()
            await asyncio.gather(events, stop, return_exceptions=True)

    def _open_client(self) -> AsyncContextManager[Any]:
        if self._client_factory is not None:
            return self._client_factory()
        require_sdk()
        transport = self.server.config.transport
        if self.server.config.remote:
            return self._open_http_client()
        if transport != STDIO:
            raise McpCallError(f"the {transport!r} transport is not supported yet")
        from mcp import Client, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=self.server.command or "",
            args=list(self.server.args),
            env=dict(self.server.env),
            cwd=self.server.cwd,
        )
        _capture_stdio_pids()
        log_path = server_log_path(self.key)
        prepare_logging_dir("mcp")
        self._errlog = log_path.open("a", encoding="utf-8")
        return Client(
            stdio_client(params, errlog=self._errlog), **self._client_options()
        )

    def _client_options(self) -> Dict[str, Any]:
        options: Dict[str, Any] = {}
        if self.server.config.elicitation:
            options["elicitation_callback"] = elicitation_callback(self.key)
        if self.server.client_name:
            from mcp.types import Implementation

            options["client_info"] = Implementation(
                name=self.server.client_name, version=version("kerkov")
            )
        return options

    @asynccontextmanager
    async def _open_http_client(self) -> AsyncIterator[Any]:
        from mcp import Client

        _redact_logged_urls()
        _URL_KEYS[self] = self.server.url_substitutions
        try:
            factory = self._http_client_factory or _default_http_client
            http = factory(dict(self.server.headers))
            http.event_hooks = {"response": [self._record_status]}
            if self._auth is not None:
                http.auth = self._auth
            url = self.server.url or ""
            if self.server.config.transport == SSE:
                from mcp.client.sse import sse_client

                # `sse_client` enters the HTTP client it is given; the headers,
                # auth and timeouts it would pass are already set on this one.
                transport = sse_client(url, httpx_client_factory=lambda **_: http)
                async with Client(transport, **self._client_options()) as client:
                    yield client
                return
            from mcp.client.streamable_http import streamable_http_client

            async with http:
                transport = streamable_http_client(url, http_client=http)
                async with Client(transport, **self._client_options()) as client:
                    yield client
        finally:
            _URL_KEYS.pop(self, None)

    async def _record_status(self, response: Any) -> None:
        if response.status_code in AUTH_FAILURE_STATUSES:
            self.auth_failure = response.status_code
            self.auth_challenge = response.headers.get("www-authenticate")

    def _auth_failure_message(self) -> Optional[str]:
        if self.auth_failure is None or self._auth is not None:
            # With OAuth attached a 401 is how the flow starts, so it says nothing
            # about why the flow then failed; the raised exception does.
            return None
        return f"HTTP {self.auth_failure}: the server refused the request's credentials"

    def _declined_input_message(self, exc: BaseException) -> Optional[str]:
        leaf = _leaf_exception(exc)
        message = getattr(leaf, "message", None)
        if not isinstance(message, str):
            return None
        if message in _UNANSWERED_INPUT:
            return (
                f"MCP server {self.key} asked for input from the user during the "
                f"call, but {_UNANSWERED_INPUT[message]}, so the call ended without "
                "a result. Retry from the operator's own turn, or with arguments "
                "that supply what the server needs."
            )
        if getattr(leaf, "code", None) != _INVALID_REQUEST:
            return None
        requested = _DECLINED_INPUT.get(message)
        if requested is None:
            return None
        return (
            f"MCP server {self.key} asked for {requested} during the call. Kerkov "
            "does not support that yet, so the request was declined and the call "
            "ended without a result. Retry with arguments that supply what the "
            "server needs, or complete this step outside Kerkov."
        )

    def _redact(self, text: str) -> str:
        """Failure text reaches the log file and the model; a `url` holds keys."""
        return redact_urls(text, self.server.url_substitutions)

    def _fail(self, message: str) -> None:
        self.state = ConnectionState.FAILED
        self.error = message

    def _close_errlog(self) -> None:
        if self._errlog is not None:
            self._errlog.close()
            self._errlog = None


class _UrlRedactingFilter(logging.Filter):
    """Keeps a logged URL's keys, path and query out of the record."""

    def filter(self, record: logging.LogRecord) -> bool:
        substitutions = tuple(chain.from_iterable(_URL_KEYS.values()))
        if isinstance(record.args, tuple):
            record.args = tuple(
                _redacted_argument(arg, substitutions) for arg in record.args
            )
        record.msg = redact_urls(str(record.msg), substitutions)
        return True


def _redacted_argument(value: Any, substitutions: Tuple[Tuple[str, str], ...]) -> Any:
    if isinstance(value, str):
        return redact_urls(value, substitutions)
    # `httpx2` logs the request URL as its own object, not as a string.
    text = str(value)
    return redact_urls(text, substitutions) if "://" in text else value


def _redact_logged_urls() -> None:
    """`httpx2` logs each request's full URL at INFO, and a `url` may hold a key."""
    library = logging.getLogger(_HTTP_LIBRARY_LOGGER)
    if not any(isinstance(f, _UrlRedactingFilter) for f in library.filters):
        library.addFilter(_UrlRedactingFilter())


def _default_http_client(headers: Dict[str, str]) -> Any:
    import httpx2

    return httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(HTTP_TIMEOUT_SECONDS, read=HTTP_READ_TIMEOUT_SECONDS),
    )


def _capabilities(client: Any) -> frozenset[str]:
    advertised = getattr(client, "server_capabilities", None)
    return frozenset(
        name for name in _CAPABILITIES if getattr(advertised, name, None) is not None
    )


async def list_all_tools(client: Any) -> List[McpToolInfo]:
    tools: List[McpToolInfo] = []
    cursor: Optional[str] = None
    for _ in range(_MAX_LIST_PAGES):
        # The SDK honors a server's ttlMs; a refetch after a change must not be
        # served the listing it replaces.
        page = await client.list_tools(cursor=cursor, cache_mode="refresh")
        tools.extend(
            McpToolInfo(
                name=tool.name,
                description=tool.description or "",
                input_schema=dict(tool.input_schema or {}),
            )
            for tool in page.tools
        )
        cursor = page.next_cursor
        if not cursor:
            return tools
    raise McpCallError(f"tools/list did not finish within {_MAX_LIST_PAGES} pages")


def _leaf_exception(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def describe_exception(exc: BaseException) -> str:
    """The first leaf of an exception group, as `Type: message`."""
    exc = _leaf_exception(exc)
    text = str(exc).strip()
    code = getattr(exc, "code", None)
    label = type(exc).__name__ + (f" {code}" if isinstance(code, int) else "")
    return f"{label}: {text}" if text else label
