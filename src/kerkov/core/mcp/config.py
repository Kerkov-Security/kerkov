"""The operator's MCP server inventory: `mcp.json` loading, placeholders and edits.

The file uses Claude Code's `mcpServers` shape so an entry can be copied between
the two unchanged. It is never discovered in the working directory: operators run
Kerkov inside cloned target repositories, and a planted `.mcp.json` would start an
attacker's command.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import SplitResult, parse_qsl, urlsplit, urlunsplit

from kerkov.core.credentials import SENSITIVE_CHILD_ENV_VARS
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.private_files import prepare_private_parent
from kerkov.core.project_paths import bundled_asset_path, resolve_project_dir

logger = get_logger("McpConfig")

CHECKOUT_CONFIG_NAME = "config/mcp.json"
USER_CONFIG_PATH = Path.home() / ".kerkov" / "mcp.json"
DEFAULT_TOOL_TIMEOUT_SECONDS = 300.0
MAX_SERVER_KEY_LENGTH = 32

STDIO = "stdio"
HTTP = "http"
SSE = "sse"
REMOTE_TRANSPORTS = (HTTP, SSE)
_TRANSPORTS = (STDIO, *REMOTE_TRANSPORTS)

AUTHORIZATION_CODE = "authorization_code"
CLIENT_CREDENTIALS = "client_credentials"
PRIVATE_KEY_JWT = "private_key_jwt"
_GRANTS = (AUTHORIZATION_CODE, CLIENT_CREDENTIALS, PRIVATE_KEY_JWT)
_SECRET_AUTH_METHODS = ("client_secret_basic", "client_secret_post")
_JWT_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "ES512")

_SERVER_KEY_RE = re.compile(
    rf"[A-Za-z0-9][A-Za-z0-9_-]{{0,{MAX_SERVER_KEY_LENGTH - 1}}}"
)
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_SECRET_NAME_RE = re.compile(
    r"(?i)authorization|api[-_]?key|token|secret|password|passwd|cookie|bearer"
)
_URL_IN_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")
_KNOWN_KEYS = frozenset(
    {
        "type",
        "command",
        "args",
        "env",
        "url",
        "headers",
        "enabled",
        "optional",
        "tools",
        "timeout",
        "oauth",
        "trusted",
        "resources",
        "toolsListChanged",
        "elicitation",
    }
)


class McpConfigError(ValueError):
    """`mcp.json` or one of its entries cannot be used as written."""


class MissingKeyError(McpConfigError):
    """A required `${NAME}` placeholder has no value anywhere."""

    def __init__(self, names: List[str]) -> None:
        self.names = sorted(set(names))
        super().__init__("missing key: " + ", ".join(self.names))


@dataclass(frozen=True)
class ToolFilter:
    """Per-server `tools.allow`/`tools.deny` globs applied before advertising."""

    allow: Optional[Tuple[str, ...]] = None
    deny: Tuple[str, ...] = ()

    def permits(self, tool_name: str) -> bool:
        if any(fnmatchcase(tool_name, pattern) for pattern in self.deny):
            return False
        if self.allow is None:
            return True
        return any(fnmatchcase(tool_name, pattern) for pattern in self.allow)


@dataclass(frozen=True)
class OAuthSettings:
    """Optional `oauth` block for remote servers; logins also work without it.

    `grant` selects an interactive `/mcp login` (`authorization_code`) or a
    machine-to-machine token fetched at connect (`client_credentials` with a
    secret, `private_key_jwt` with a signing key).
    """

    grant: str = AUTHORIZATION_CODE
    scope: Optional[str] = None
    client_id: Optional[str] = None
    callback_port: Optional[int] = None
    issuer: Optional[str] = None
    client_secret: Optional[str] = None
    token_endpoint_auth: str = "client_secret_basic"
    private_key: Optional[str] = None
    private_key_file: Optional[str] = None
    algorithm: str = "RS256"

    @property
    def machine(self) -> bool:
        """A grant that needs no operator: the token is minted at connect."""
        return self.grant != AUTHORIZATION_CODE

    def templates(self) -> Tuple[str, ...]:
        """The values that may hold `${NAME}` placeholders."""
        values = (self.client_secret, self.private_key, self.private_key_file)
        return tuple(value for value in values if value)


@dataclass(frozen=True)
class McpServerConfig:
    """One `mcpServers` entry as written, placeholders unresolved."""

    key: str
    transport: str
    command: Optional[str] = None
    args: Tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    url: Optional[str] = None
    headers: Mapping[str, str] = field(default_factory=dict)
    enabled: bool = True
    optional: frozenset[str] = frozenset()
    tools: ToolFilter = ToolFilter()
    timeout_seconds: float = DEFAULT_TOOL_TIMEOUT_SECONDS
    oauth: OAuthSettings = OAuthSettings()
    trusted: bool = False
    resources: bool = True
    tools_list_changed: bool = False
    elicitation: bool = True

    @property
    def remote(self) -> bool:
        """Reached over HTTP (`http` or legacy `sse`), so headers and OAuth apply."""
        return self.transport in REMOTE_TRANSPORTS

    def placeholders(self) -> List[str]:
        """Every `${NAME}` the entry references, in first-seen order."""
        values = [self.command or "", self.url or "", *self.args]
        values += [*self.env.values(), *self.headers.values()]
        values += self.oauth.templates()
        names: List[str] = []
        for value in values:
            for match in _PLACEHOLDER_RE.finditer(value):
                if match.group(1) not in names:
                    names.append(match.group(1))
        return names


@dataclass(frozen=True)
class ResolvedServer:
    """A server entry with placeholders substituted; holds secrets, never log it."""

    config: McpServerConfig
    command: Optional[str]
    args: Tuple[str, ...]
    env: Dict[str, str]
    url: Optional[str]
    headers: Dict[str, str]
    key_sources: Dict[str, str]
    absent_optional: Tuple[str, ...]
    client_secret: Optional[str] = None
    private_key: Optional[str] = None
    private_key_file: Optional[str] = None
    sends_credentials: bool = False
    warnings: Tuple[str, ...] = ()
    url_substitutions: Tuple[Tuple[str, str], ...] = ()
    # Set only by servers Kerkov starts for itself, never from `mcp.json`.
    cwd: Optional[Path] = None
    client_name: Optional[str] = None

    def __repr__(self) -> str:
        return f"ResolvedServer(key={self.config.key!r}, transport={self.config.transport!r})"


@dataclass(frozen=True)
class McpConfig:
    """The parsed file: usable servers, per-server errors and file-level warnings."""

    path: Path
    servers: Tuple[McpServerConfig, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict)
    warnings: Tuple[str, ...] = ()

    def server(self, key: str) -> Optional[McpServerConfig]:
        return next((s for s in self.servers if s.key == key), None)


def resolve_config_path(configured: Optional[str] = None) -> Path:
    """`MCP_CONFIG_PATH`, else a source checkout's `config/mcp.json`, else `~/.kerkov/mcp.json`.

    A relative setting resolves against the Kerkov checkout and `~/.kerkov`, never
    the working directory: an `MCP_CONFIG_PATH=./mcp.json` inherited from the shell
    would otherwise pick up a target repository's inventory.
    """
    if configured:
        path = Path(configured).expanduser()
        if path.anchor:
            return path
        try:
            return resolve_project_dir(str(path))
        except ValueError:
            logger.warning(
                "Ignoring MCP_CONFIG_PATH %r: a relative path must stay inside "
                "the Kerkov data directory",
                configured,
            )
    checkout = bundled_asset_path(CHECKOUT_CONFIG_NAME)
    if checkout.is_file():
        return checkout
    return USER_CONFIG_PATH


def load_mcp_config(path: Path) -> McpConfig:
    """Parse `mcp.json`; a missing file is an empty inventory, a broken one raises."""
    raw = _read_document(path)
    servers: List[McpServerConfig] = []
    errors: Dict[str, str] = {}
    warnings: List[str] = []
    for key, entry in raw.get("mcpServers", {}).items():
        try:
            server, entry_warnings = parse_server(key, entry)
        except McpConfigError as exc:
            errors[str(key)] = str(exc)
            continue
        servers.append(server)
        warnings.extend(entry_warnings)
    return McpConfig(
        path=path, servers=tuple(servers), errors=errors, warnings=tuple(warnings)
    )


def parse_server(key: Any, entry: Any) -> Tuple[McpServerConfig, List[str]]:
    """Validate one `mcpServers` entry and return it with any warnings."""
    validate_server_key(key)
    if not isinstance(entry, Mapping):
        raise McpConfigError("entry must be a JSON object")
    warnings = [
        f"{key}: unknown key {name!r} ignored"
        for name in entry
        if name not in _KNOWN_KEYS
    ]

    transport = entry.get("type") or (
        STDIO if "command" in entry else HTTP if "url" in entry else None
    )
    if transport not in _TRANSPORTS:
        raise McpConfigError(
            f"unknown transport {transport!r}; use 'stdio', 'http' or 'sse'"
            if transport
            else "needs a 'command' (stdio) or a 'url' (http)"
        )

    command = _optional_str(entry, "command")
    url = _optional_str(entry, "url")
    if transport == STDIO and not command:
        raise McpConfigError("stdio servers need a 'command'")
    if transport != STDIO and not url:
        raise McpConfigError(f"{transport} servers need a 'url'")
    if url:
        split_url(url)  # a malformed URL stays this one entry's error

    env = _str_map(entry, "env")
    headers = _str_map(entry, "headers")
    warnings += _literal_secret_warnings(key, "env", env)
    warnings += _literal_secret_warnings(key, "headers", headers)
    oauth = _oauth(entry.get("oauth"), transport)
    warnings += [
        f"{key}: oauth.{name} is written into mcp.json; use a placeholder such as "
        f"${{{_env_name(key)}_{suffix}}}"
        for name, suffix, value in (
            ("clientSecret", "CLIENT_SECRET", oauth.client_secret),
            ("privateKey", "PRIVATE_KEY", oauth.private_key),
        )
        if value and not _PLACEHOLDER_RE.search(value)
    ]

    server = McpServerConfig(
        key=key,
        transport=transport,
        command=command,
        args=tuple(_str_list(entry, "args")),
        env=env,
        url=url,
        headers=headers,
        enabled=_bool(entry, "enabled", True),
        optional=frozenset(_str_list(entry, "optional")),
        tools=_tool_filter(entry.get("tools")),
        timeout_seconds=_timeout(entry.get("timeout")),
        oauth=oauth,
        trusted=_bool(entry, "trusted", False),
        resources=_bool(entry, "resources", True),
        tools_list_changed=_bool(entry, "toolsListChanged", False),
        elicitation=_bool(entry, "elicitation", True),
    )
    return server, warnings


def validate_server_key(key: Any) -> None:
    """Server keys become part of tool names, so they stay short and unambiguous."""
    if not isinstance(key, str) or not _SERVER_KEY_RE.fullmatch(key):
        raise McpConfigError(
            f"server name {key!r} must be 1-{MAX_SERVER_KEY_LENGTH} letters, digits, "
            "'_' or '-', starting with a letter or digit"
        )
    if "__" in key:
        raise McpConfigError(
            f"server name {key!r} must not contain '__', the tool-name separator"
        )


def resolve_server(
    server: McpServerConfig, lookup: Callable[[str], Tuple[Optional[str], str]]
) -> ResolvedServer:
    """Substitute `${NAME}` / `${NAME:-default}`; `lookup` returns (value, source).

    An absent optional key drops the env entry, header or argument that uses it
    rather than sending an empty value. `command` and `url` cannot be dropped, so
    there every placeholder is required.
    """
    resolved: Dict[str, Optional[str]] = {}
    sources: Dict[str, str] = {}
    missing: List[str] = []

    def value_of(name: str) -> Optional[str]:
        if name not in resolved:
            value, source = lookup(name)
            resolved[name] = value
            if value is not None:
                sources[name] = source
        return resolved[name]

    def substitute(
        text: str, *, droppable: bool, sent: Optional[Dict[str, str]] = None
    ) -> Optional[str]:
        dropped = False

        def replace(match: "re.Match[str]") -> str:
            nonlocal dropped
            name, default = match.group(1), match.group(2)
            value = value_of(name)
            if value is None:
                value = default
            if value is not None:
                if sent is not None and value:
                    sent[value] = f"${{{name}}}"
                return value
            if droppable and name in server.optional:
                dropped = True
                return ""
            missing.append(name)
            return ""

        result = _PLACEHOLDER_RE.sub(replace, text)
        return None if dropped else result

    command = substitute(server.command, droppable=False) if server.command else None
    url_sent: Dict[str, str] = {}
    url = substitute(server.url, droppable=False, sent=url_sent) if server.url else None
    args = [substitute(arg, droppable=True) for arg in server.args]
    env = {k: substitute(v, droppable=True) for k, v in server.env.items()}
    headers = {k: substitute(v, droppable=True) for k, v in server.headers.items()}
    oauth = server.oauth
    client_secret, private_key, private_key_file = (
        substitute(value, droppable=False) if value else None
        for value in (oauth.client_secret, oauth.private_key, oauth.private_key_file)
    )
    if missing:
        raise MissingKeyError(missing)

    stripped = sorted(name for name in env if name in SENSITIVE_CHILD_ENV_VARS)
    if stripped:
        logger.warning(
            "MCP server %s: not passing Kerkov-managed credentials %s",
            server.key,
            ", ".join(stripped),
        )
    absent = tuple(
        name
        for name in server.placeholders()
        if name in server.optional and resolved.get(name) is None
    )
    sent_headers = {k: v for k, v in headers.items() if v is not None}
    return ResolvedServer(
        config=server,
        command=command,
        args=tuple(a for a in args if a is not None),
        env={
            k: v
            for k, v in env.items()
            if v is not None and k not in SENSITIVE_CHILD_ENV_VARS
        },
        url=url,
        headers=sent_headers,
        key_sources=sources,
        absent_optional=absent,
        client_secret=client_secret,
        private_key=private_key,
        private_key_file=private_key_file,
        sends_credentials=_sends_credentials(server, url, sent_headers),
        warnings=_resolved_warnings(server.key, url, sent_headers),
        # Longest first, so a value that contains another is named before it.
        url_substitutions=tuple(sorted(url_sent.items(), key=lambda p: -len(p[0]))),
    )


def add_server(path: Path, key: str, entry: Mapping[str, Any]) -> None:
    """Add a server entry, keeping every other key in the file as written."""
    parse_server(key, entry)
    document = _read_document(path)
    servers = document.setdefault("mcpServers", {})
    if key in servers:
        raise McpConfigError(f"server {key!r} already exists in {path}")
    servers[key] = dict(entry)
    _write_document(path, document)


def remove_server(path: Path, key: str) -> None:
    """Remove a server entry, keeping every other key in the file as written."""
    document = _read_document(path)
    servers = document.get("mcpServers", {})
    if key not in servers:
        raise McpConfigError(f"no server named {key!r} in {path}")
    del servers[key]
    _write_document(path, document)


def _read_document(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"mcpServers": {}}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(
        document.get("mcpServers", {}), dict
    ):
        raise McpConfigError(f"{path}: expected an object with an 'mcpServers' object")
    return document


def _write_document(path: Path, document: Mapping[str, Any]) -> None:
    prepare_private_parent(path.parent, managed_parent=USER_CONFIG_PATH.parent)
    descriptor, name = tempfile.mkstemp(prefix=".mcp-", dir=str(path.parent))
    temporary = Path(name)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            json.dump(document, stream, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def split_url(url: str) -> SplitResult:
    """`urlsplit`, with a malformed URL raised as a per-entry config error."""
    try:
        return urlsplit(url)
    except ValueError as exc:
        raise McpConfigError(f"'url' is not a valid URL: {exc}") from exc


def redacted_url(url: str) -> str:
    """A URL cut back to its endpoint: no userinfo, path or query to hold a key."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparsable url>"
    host = parts.netloc.rpartition("@")[2]
    tail = "/<redacted>" if parts.path.strip("/") or parts.query else parts.path
    return urlunsplit((parts.scheme, host, tail, "", ""))


def redact_urls(text: str, substitutions: Iterable[Tuple[str, str]] = ()) -> str:
    """Name every substituted key in `text`, then cut back every URL it holds.

    Request and failure text reaches the log file and the model, and a resolved
    `url` can carry a key in its host, path or query. Putting each substituted
    value back as its `${NAME}` covers the host; cutting the path and query
    covers a key written into the file as a literal.
    """
    for value, placeholder in substitutions:
        # HTTPX logs the normalized host: lowercased, and IDNA-encoded if non-ASCII.
        for form in _host_forms(value):
            pattern = re.compile(re.escape(form), re.IGNORECASE)
            text = pattern.sub(lambda _: placeholder, text)
    return _URL_IN_TEXT_RE.sub(lambda match: redacted_url(match.group()), text)


def _host_forms(value: str) -> Tuple[str, ...]:
    """`value` as written and, when it differs, as an IDNA-encoded hostname."""
    try:
        encoded = value.encode("idna").decode("ascii")
    except UnicodeError:
        return (value,)
    return (value,) if encoded.lower() == value.lower() else (value, encoded)


def _resolved_warnings(
    key: str, url: Optional[str], headers: Mapping[str, str]
) -> Tuple[str, ...]:
    """Warnings that only the substituted endpoint can answer, not the template."""
    if headers and url and is_plain_remote_http(url):
        return (
            f"{key}: headers are sent over plain HTTP to a non-loopback host; "
            "use https",
        )
    return ()


def _sends_credentials(
    server: McpServerConfig, url: Optional[str], headers: Mapping[str, str]
) -> bool:
    """Whether the resolved request carries a credential, however it was written.

    A rejected key and a missing one read the same on the wire, so classifying a
    401 needs what was actually sent, not which placeholders resolved: a literal
    header, a `${NAME:-default}` fallback and a key in the query all count.
    """
    if any(
        value and _names_a_credential(name, server.headers.get(name, ""))
        for name, value in headers.items()
    ):
        return True
    if not url:
        return False
    parts = split_url(url)
    if "@" in parts.netloc:
        return True
    template_query = split_url(server.url or "").query
    return any(
        value and _names_a_credential(name, template_query)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    )


def _names_a_credential(name: str, template: str) -> bool:
    return bool(_SECRET_NAME_RE.search(name) or _PLACEHOLDER_RE.search(template))


def is_plain_remote_http(url: str) -> bool:
    """Whether a URL would send credentials in the clear to another host."""
    parts = split_url(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1")


def _literal_secret_warnings(
    key: str, section: str, values: Mapping[str, str]
) -> List[str]:
    return [
        f"{key}: {section}.{name} looks like a literal secret; "
        f"use a placeholder such as ${{{name.upper().replace('-', '_')}}}"
        for name, value in values.items()
        if _SECRET_NAME_RE.search(name) and value and not _PLACEHOLDER_RE.search(value)
    ]


def _env_name(key: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", key.upper())


def _optional_str(entry: Mapping[str, Any], name: str) -> Optional[str]:
    value = entry.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise McpConfigError(f"'{name}' must be a string")
    return value


def _str_list(entry: Mapping[str, Any], name: str) -> List[str]:
    value = entry.get(name, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise McpConfigError(f"'{name}' must be a list of strings")
    return list(value)


def _str_map(entry: Mapping[str, Any], name: str) -> Dict[str, str]:
    value = entry.get(name, {})
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise McpConfigError(f"'{name}' must map strings to strings")
    return dict(value)


def _bool(entry: Mapping[str, Any], name: str, default: bool) -> bool:
    value = entry.get(name, default)
    if not isinstance(value, bool):
        raise McpConfigError(f"'{name}' must be true or false")
    return value


def _tool_filter(value: Any) -> ToolFilter:
    if value is None:
        return ToolFilter()
    if not isinstance(value, Mapping):
        raise McpConfigError("'tools' must be an object with 'allow' and/or 'deny'")
    allow = _str_list(value, "allow") if "allow" in value else None
    return ToolFilter(
        allow=tuple(allow) if allow is not None else None,
        deny=tuple(_str_list(value, "deny")),
    )


def _oauth(value: Any, transport: str) -> OAuthSettings:
    if value is None:
        return OAuthSettings()
    if transport not in REMOTE_TRANSPORTS:
        raise McpConfigError("'oauth' applies only to http and sse servers")
    if not isinstance(value, Mapping):
        raise McpConfigError("'oauth' must be an object")
    grant = value.get("grant", AUTHORIZATION_CODE)
    if grant not in _GRANTS:
        raise McpConfigError(
            "'oauth.grant' must be one of " + ", ".join(repr(g) for g in _GRANTS)
        )
    settings = OAuthSettings(
        grant=grant,
        scope=_optional_str(value, "scope"),
        client_id=_optional_str(value, "clientId"),
        callback_port=_callback_port(value.get("callbackPort")),
        issuer=_optional_str(value, "issuer"),
        client_secret=_optional_str(value, "clientSecret"),
        token_endpoint_auth=_optional_str(value, "tokenEndpointAuth")
        or "client_secret_basic",
        private_key=_optional_str(value, "privateKey"),
        private_key_file=_optional_str(value, "privateKeyFile"),
        algorithm=_optional_str(value, "algorithm") or "RS256",
    )
    if settings.machine:
        _check_machine_grant(settings)
    else:
        _check_authorization_code(settings)
    return settings


def _callback_port(port: Any) -> Optional[int]:
    if port is not None and (
        isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536
    ):
        raise McpConfigError("'oauth.callbackPort' must be a port number")
    return port


def _check_authorization_code(settings: OAuthSettings) -> None:
    if settings.client_id and settings.callback_port is None:
        raise McpConfigError(
            "'oauth.clientId' needs 'oauth.callbackPort': a pre-registered client "
            "has a fixed redirect URI"
        )
    machine_only = {
        "issuer": settings.issuer,
        "clientSecret": settings.client_secret,
        "privateKey": settings.private_key,
        "privateKeyFile": settings.private_key_file,
    }
    extra = [name for name, given in machine_only.items() if given]
    if extra:
        raise McpConfigError(
            f"'oauth.{extra[0]}' applies only to the client_credentials and "
            "private_key_jwt grants"
        )


def _check_machine_grant(settings: OAuthSettings) -> None:
    grant = settings.grant
    if not settings.client_id:
        raise McpConfigError(f"the {grant} grant needs 'oauth.clientId'")
    if settings.callback_port is not None:
        raise McpConfigError(f"the {grant} grant has no callback; drop 'callbackPort'")
    # The issuer pins where the client's credentials may go: without it, the
    # server being connected to would choose the authorization server.
    if not settings.issuer:
        raise McpConfigError(f"the {grant} grant needs 'oauth.issuer'")
    issuer = split_url(settings.issuer)
    if issuer.scheme not in ("http", "https") or not issuer.hostname:
        raise McpConfigError("'oauth.issuer' must be an http(s) URL")
    if is_plain_remote_http(settings.issuer):
        raise McpConfigError("'oauth.issuer' must use https unless it is on loopback")
    keys = [key for key in (settings.private_key, settings.private_key_file) if key]
    if grant == CLIENT_CREDENTIALS:
        if not settings.client_secret:
            raise McpConfigError("the client_credentials grant needs 'clientSecret'")
        if keys:
            raise McpConfigError("a signing key applies only to private_key_jwt")
        if settings.token_endpoint_auth not in _SECRET_AUTH_METHODS:
            raise McpConfigError(
                "'oauth.tokenEndpointAuth' must be 'client_secret_basic' or "
                "'client_secret_post'"
            )
        return
    if settings.client_secret:
        raise McpConfigError("'clientSecret' applies only to client_credentials")
    if len(keys) != 1:
        raise McpConfigError(
            "the private_key_jwt grant needs exactly one of 'privateKey' or "
            "'privateKeyFile'"
        )
    if settings.algorithm not in _JWT_ALGORITHMS:
        raise McpConfigError(
            "'oauth.algorithm' must be one of " + ", ".join(_JWT_ALGORITHMS)
        )


def _timeout(value: Any) -> float:
    if value is None:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise McpConfigError("'timeout' must be a positive number of seconds")
    return float(value)
