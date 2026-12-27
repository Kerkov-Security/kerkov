"""
HTTP request tool with optional credential profiles.

Replaces FetchTool. Supports the full GET/POST/PUT/PATCH/DELETE method set,
JSON body and JSON response parsing, and named credential profiles loaded
from ``config/http_profiles.yaml``. Profile callers reference profiles by
name; the resolved Authorization/api-key headers never appear in tool
parameter logs.
"""

import asyncio
import json as json_lib
import re
import warnings
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import Field

from kerkov.core.approval_scope import (
    ApprovalScope,
    escape_glob_literal,
    split_approval_url,
)
from kerkov.core.approval_types import followup_permitted
from kerkov.core.config_manager import get_config
from kerkov.core.credentials import (
    CredentialInput,
    CredentialManager,
    CredentialPrompt,
    CredentialSpec,
    credential_prompts_refused,
    credential_spec_for_env_var,
)
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.tls import shared_tls_context
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.http_profile_loader import ResolvedProfile

logger = get_logger("HTTPTool")

_SESSION_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SEPARATE_CALL = "make a separate call to its location if you need it"


def _new_cookie_jar() -> CookieJar:
    """Return a jar that sends a cookie set without `Domain` to its own host only."""
    return CookieJar(
        policy=DefaultCookiePolicy(
            strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain
        )
    )


def _redact_set_cookie(header: str) -> str:
    """Replace a cookie's value, keeping its name and attributes."""
    pair, separator, attributes = header.partition(";")
    name, equals, _ = pair.partition("=")
    return f"{name + equals if equals else ''}[redacted]{separator}{attributes}"


@dataclass
class _CookieSession:
    """One named jar, shared live by every call using the name."""

    jar: CookieJar = field(default_factory=_new_cookie_jar)
    active_calls: int = 0


# `json` is part of the LLM-facing tool schema; it shadows BaseModel.json (deprecated in Pydantic v2).
with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r'Field name "json" .*shadows an attribute',
        category=UserWarning,
    )

    class HTTPToolParams(ToolParams):
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = Field(
            description="HTTP method: GET, POST, PUT, PATCH, or DELETE"
        )
        profile: Optional[str] = Field(
            default=None,
            description=(
                "Named credential profile (e.g. 'htb'). Pair with `path`. The "
                "profile supplies base URL, default headers, and timeout."
            ),
        )
        url: Optional[str] = Field(
            default=None,
            description=(
                "Full URL for ad-hoc requests. Mutually exclusive with `profile`."
            ),
        )
        path: Optional[str] = Field(
            default=None,
            description="Path to join with the profile's base_url. Required with `profile`.",
        )
        headers: Optional[Dict[str, str]] = Field(
            default=None,
            description="Additional headers (merged on top of profile headers).",
        )
        params: Optional[Dict[str, Any]] = Field(
            default=None,
            description="Query string parameters as key/value pairs.",
        )
        json: Optional[Any] = Field(
            default=None,
            description=(
                "JSON body. Sets Content-Type: application/json automatically. "
                "Mutually exclusive with `data`."
            ),
        )
        data: Optional[str] = Field(
            default=None,
            description="Raw text body. Mutually exclusive with `json`.",
        )
        timeout: Optional[float] = Field(
            default=None,
            description="Per-request timeout in seconds. Falls back to profile or config default.",
        )
        session: Optional[str] = Field(
            default=None,
            description=(
                "Name of a cookie session (letters, digits, '_', '.', '-'). Requests "
                "sharing a name share one cookie jar, so a login persists across "
                "calls. Omit for stateless requests."
            ),
        )
        follow_redirects: bool = Field(
            default=False,
            description=(
                "Follow same-origin redirects (up to 10), carrying session cookies. "
                "A redirect to another origin, or one that needs its own approval, "
                "is not followed; the redirect response is returned so its Location "
                "can be requested in a separate call."
            ),
        )


class HTTPTool(BaseTool):
    """Send HTTP requests, optionally via a named credential profile."""

    MAX_RESPONSE_SIZE = 10 * 1024 * 1024
    MAX_REDIRECTS = 10
    MAX_SESSIONS = 32

    def __init__(
        self,
        profiles: Optional[Dict[str, ResolvedProfile]] = None,
        *,
        credentials: Optional[CredentialManager] = None,
        credential_prompt: Optional[CredentialPrompt] = None,
    ) -> None:
        super().__init__(
            name="http",
            description=(
                "Send HTTP/HTTPS requests. Supports GET, POST, PUT, PATCH, DELETE. "
                "Use `profile` + `path` for authenticated APIs (the profile supplies "
                "base URL, headers, and timeout); use `url` for ad-hoc requests. "
                "Set `json` for a JSON body (Content-Type set automatically) or `data` "
                "for a raw text body. Maximum response size is 10MB. "
                "Use `read_url` for readable HTML pages because `http` returns raw markup. "
                "Set `session` to a name to keep cookies across calls (form logins, "
                "CSRF tokens) and `follow_redirects` to follow same-origin redirects."
            ),
        )
        self.profiles: Dict[str, ResolvedProfile] = profiles or {}
        self.config = get_config()
        self._credentials = credentials
        self._credential_prompt = credential_prompt
        self._credential_prompt_lock = asyncio.Lock()
        self._sessions: Dict[str, _CookieSession] = {}

    def get_params_class(self) -> type:
        return HTTPToolParams

    def reset_engagement_state(self) -> None:
        """Forget every login; a call still in flight keeps only its own jar."""
        self._sessions.clear()

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the origin — or the credential profile — and the method.

        Trusting a site is trusting its pages, but not its other verbs, so the
        method stays pinned. The pattern is `origin + "/*"` and never
        `origin + "*"`: the latter would also match https://host.attacker.example.
        A request for the bare origin therefore falls outside the rule and
        prompts again, which is the safe direction to fail.
        """
        # `json` and `data` are request bodies: they vary per call and a rule
        # pinned to one would never match again, and a login body would be
        # written to the rules file in cleartext.
        volatile = ("timeout", "headers", "json", "data", "session", "follow_redirects")
        scoped: Dict[str, str] = {}
        overrides: Dict[str, str] = {}

        url = params.get("url")
        if url:
            try:
                parts = split_approval_url(str(url))
            except ValueError:
                return ApprovalScope(saveable=False)
            overrides["url"] = escape_glob_literal(parts.geturl())
            scoped["url"] = (
                escape_glob_literal(f"{parts.scheme}://{parts.netloc}") + "/*"
            )
        else:
            profile = params.get("profile")
            if not profile:
                return ApprovalScope.exact_only(volatile=volatile)
            scoped["profile"] = escape_glob_literal(profile)

        method = params.get("method")
        if method:
            scoped["method"] = escape_glob_literal(method)
        return ApprovalScope.matching(
            scoped, volatile=volatile, exact_overrides=overrides
        )

    def validate_params(self, toolParams: HTTPToolParams) -> Optional[str]:
        has_profile = toolParams.profile is not None
        has_url = toolParams.url is not None
        has_path = toolParams.path is not None

        if has_profile == has_url:
            return "Specify exactly one of `profile` (with `path`) or `url`"
        if has_profile and not has_path:
            return "When using `profile`, also provide `path`"
        if has_url and has_path:
            return "Do not provide `path` when using a raw `url`"
        if has_profile and toolParams.profile not in self.profiles:
            known = ", ".join(sorted(self.profiles)) or "<none>"
            return f"Unknown profile '{toolParams.profile}'. Known profiles: {known}"

        if toolParams.json is not None and toolParams.data is not None:
            return "Specify either `json` or `data`, not both"

        if toolParams.timeout is not None and toolParams.timeout <= 0:
            return "Timeout must be greater than 0 seconds"

        if toolParams.session is not None and not _SESSION_NAME.match(
            toolParams.session
        ):
            return "`session` must be 1-64 letters, digits, '_', '.' or '-' characters"

        if has_url:
            url = (toolParams.url or "").strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                return "URL must start with http:// or https://"
            try:
                split_approval_url(url)
            except ValueError:
                return "Invalid HTTP URL: check the host, brackets, and port"

        if has_path:
            path = (toolParams.path or "").strip()
            if path.startswith("http://") or path.startswith("https://"):
                return (
                    "`path` must be relative to the profile's base_url. "
                    "Use `url` for absolute URLs."
                )

        return None

    async def run(self, toolParams: HTTPToolParams) -> ToolResult:
        name = toolParams.session
        if name is None:
            return await self._request(toolParams, _new_cookie_jar())

        # Registered before the first await, so concurrent calls cannot exceed the cap.
        session = self._sessions.get(name)
        if session is None:
            if len(self._sessions) >= self.MAX_SESSIONS:
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Too many cookie sessions (max {self.MAX_SESSIONS}); reuse one"
                    ),
                )
            session = self._sessions[name] = _CookieSession()
        session.active_calls += 1
        try:
            return await self._request(toolParams, session.jar)
        finally:
            session.active_calls -= 1
            if (
                not session.active_calls
                and not len(session.jar)
                and self._sessions.get(name) is session
            ):
                del self._sessions[name]

    async def _request(self, toolParams: HTTPToolParams, jar: CookieJar) -> ToolResult:
        method = toolParams.method
        prompted_credentials: list[tuple[CredentialSpec, CredentialInput]] = []

        if toolParams.profile is not None:
            profile = self.profiles[toolParams.profile]
            profile, prompted_credentials, resolution_error = (
                await self._resolve_profile_credentials(profile)
            )
            if resolution_error is not None:
                return ToolResult(success=False, output="", error=resolution_error)
            assert profile is not None
            url = self._join_url(profile.base_url, toolParams.path or "")
            merged_headers: Dict[str, str] = dict(profile.headers)
            request_timeout: float = toolParams.timeout or profile.timeout_seconds
        else:
            url = (toolParams.url or "").strip()
            merged_headers = {}
            request_timeout = toolParams.timeout or float(
                self.config.max_timeout_seconds
            )

        if toolParams.headers:
            merged_headers.update(toolParams.headers)

        body_kwargs: Dict[str, Any] = {}
        if toolParams.json is not None:
            body_kwargs["content"] = json_lib.dumps(
                toolParams.json, ensure_ascii=False
            ).encode("utf-8")
            merged_headers.setdefault("Content-Type", "application/json")
        elif toolParams.data is not None:
            body_kwargs["content"] = toolParams.data

        self._log_request(method, url, merged_headers, toolParams.params)

        try:
            async with httpx.AsyncClient(
                timeout=request_timeout,
                verify=await shared_tls_context(),
                # httpx copies a client's cookies into jars with the default
                # policy, so the client stores none and `_send` applies `jar`.
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            ) as client:
                response, redirects = await self._send(
                    client, toolParams, method, url, merged_headers, body_kwargs, jar
                )
                result = self._process_response(response, url)
                self._annotate(result, toolParams.session, jar, redirects, response)
                if response.status_code in {401, 403}:
                    self._discard_prompted_credentials(prompted_credentials)
                else:
                    self._persist_prompted_credentials(prompted_credentials, result)
                return result
        except httpx.TimeoutException:
            self._discard_prompted_credentials(prompted_credentials)
            return ToolResult(
                success=False,
                output="",
                error=f"Request timed out after {request_timeout} seconds",
                metadata={"url": url, "timeout": request_timeout},
            )
        except httpx.HTTPError as e:
            self._discard_prompted_credentials(prompted_credentials)
            return ToolResult(
                success=False,
                output="",
                error=f"HTTP error: {e}",
                metadata={"url": url},
            )
        except Exception as e:
            self._discard_prompted_credentials(prompted_credentials)
            return ToolResult(
                success=False,
                output="",
                error=f"HTTP request error: {e}",
                metadata={"url": url},
            )

    async def _send(
        self,
        client: httpx.AsyncClient,
        call: HTTPToolParams,
        method: str,
        url: str,
        headers: Dict[str, str],
        body_kwargs: Dict[str, Any],
        jar: CookieJar,
    ) -> tuple[httpx.Response, Dict[str, Any]]:
        """Send a request and the redirects it may follow, with redirect metadata.

        Redirects are walked here rather than by httpx because the approval
        covered one method and URL: each hop must pass the live policy as if it
        had been called directly, or the redirect is returned unfollowed.
        """
        cookies = httpx.Cookies(jar)
        hops: List[Dict[str, Any]] = []
        metadata: Dict[str, Any] = {}
        headers = dict(headers)
        query = call.params
        for _ in range(self.MAX_REDIRECTS + 1):
            request = client.build_request(
                method, url, headers=headers, params=query, **body_kwargs
            )
            cookies.set_cookie_header(request)
            response = await client.send(request)
            cookies.extract_cookies(response)
            if hops:
                metadata = {"redirects": hops, "final_url": str(response.url)}

            location = response.headers.get("location")
            if (
                not call.follow_redirects
                or response.status_code not in _REDIRECT_STATUSES
                or not location
            ):
                return response, metadata

            target = self._redirect_target(response, location)
            if target is None or self._origin(target) != self._origin(
                str(response.url)
            ):
                metadata["redirect_not_followed"] = (
                    f"The redirect leaves this origin; {_SEPARATE_CALL}."
                )
                return response, metadata

            if response.status_code == 303 or (
                response.status_code in {301, 302} and method == "POST"
            ):
                method = "GET"
                body_kwargs = {}
                headers = {
                    k: v
                    for k, v in headers.items()
                    if k.lower() not in {"content-type", "content-length"}
                }

            hop = self._hop_params(call, method, target, keeps_body=bool(body_kwargs))
            if hop is None or not followup_permitted(hop):
                metadata["redirect_not_followed"] = (
                    f"The redirect to {method} {target} is not covered by the "
                    f"current approval; {_SEPARATE_CALL}."
                )
                return response, metadata

            hops.append({"status": response.status_code, "location": target})
            url, query = target, None
        raise httpx.TooManyRedirects(
            f"Exceeded {self.MAX_REDIRECTS} redirects", request=response.request
        )

    @staticmethod
    def _redirect_target(response: httpx.Response, location: str) -> Optional[str]:
        """Return the URL httpx would send, so policy checks what is requested.

        `httpx.URL` resolves dot segments that `urljoin` leaves in an absolute
        Location, and a fragment is never sent.
        """
        try:
            joined = httpx.URL(urljoin(str(response.url), location))
            return str(joined.copy_with(fragment=None))
        except (httpx.InvalidURL, ValueError):
            return None

    def _hop_params(
        self, call: HTTPToolParams, method: str, target: str, *, keeps_body: bool
    ) -> Optional[Dict[str, Any]]:
        """Describe a hop as the direct call it equals, or None if none does."""
        dropped = {"params"} if keeps_body else {"params", "json", "data"}
        hop = call.model_dump(exclude_unset=True, exclude=dropped)
        hop["method"] = method
        if call.profile is None:
            hop["url"] = target
            return hop

        base_url = self.profiles[call.profile].base_url
        base = str(httpx.URL(base_url)).rstrip("/")
        hop["path"] = target[len(base) :]
        if str(httpx.URL(self._join_url(base_url, hop["path"]))) != target:
            return None
        return hop

    @staticmethod
    def _origin(url: str) -> tuple[str, str, Optional[int]]:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        return (
            scheme,
            (parts.hostname or "").lower(),
            parts.port or _DEFAULT_PORTS.get(scheme),
        )

    @staticmethod
    def _annotate(
        result: ToolResult,
        session: Optional[str],
        jar: CookieJar,
        redirects: Dict[str, Any],
        response: httpx.Response,
    ) -> None:
        """Add redirect and session metadata, keeping a session's values out of it."""
        metadata = {**(result.metadata or {}), **redirects}
        if session:
            metadata["session"] = session
            # A cookie sent without `=` is parsed with its value as the name.
            metadata["session_cookies"] = sorted(
                {c.name if c.value is not None else "[unnamed]" for c in jar}
            )
            set_cookies = response.headers.get_list("set-cookie")
            if set_cookies and "headers" in metadata:
                metadata["headers"] = {
                    **metadata["headers"],
                    "set-cookie": ", ".join(map(_redact_set_cookie, set_cookies)),
                }
        result.metadata = metadata

    async def _resolve_profile_credentials(
        self,
        profile: ResolvedProfile,
    ) -> tuple[
        Optional[ResolvedProfile],
        list[tuple[CredentialSpec, CredentialInput]],
        Optional[str],
    ]:
        """Resolve missing profile placeholders, prompting securely when possible."""

        required = sorted(profile.required_env_vars)
        if not required:
            return profile, [], None

        values: dict[str, str] = {}
        prompted: list[tuple[CredentialSpec, CredentialInput]] = []
        async with self._credential_prompt_lock:
            for env_var in required:
                spec = credential_spec_for_env_var(
                    env_var,
                    label=f"{env_var} for HTTP profile '{profile.name}'",
                )
                value = (
                    self._credentials.get(spec)
                    if self._credentials is not None
                    else None
                )
                if (
                    not value
                    and self._credentials is not None
                    and self._credential_prompt is not None
                    and not credential_prompts_refused()
                ):
                    credential_input = await self._credential_prompt(spec, True)
                    if credential_input is not None:
                        self._credentials.set_session(spec, credential_input.value)
                        value = credential_input.value
                        prompted.append((spec, credential_input))

                if not value:
                    self._discard_prompted_credentials(prompted)
                    return (
                        None,
                        [],
                        (
                            f"HTTP profile '{profile.name}' requires {env_var}. "
                            f"Run `/auth set {env_var}` or enter it when prompted."
                        ),
                    )
                values[env_var] = value

        try:
            return profile.resolve(values), prompted, None
        except ValueError as exc:
            self._discard_prompted_credentials(prompted)
            return None, [], str(exc)

    def _discard_prompted_credentials(
        self,
        prompted: list[tuple[CredentialSpec, CredentialInput]],
    ) -> None:
        if self._credentials is None:
            return
        for spec, _ in prompted:
            self._credentials.forget_session(spec)

    def _persist_prompted_credentials(
        self,
        prompted: list[tuple[CredentialSpec, CredentialInput]],
        result: ToolResult,
    ) -> None:
        if self._credentials is None or not prompted:
            return

        storage: dict[str, str] = {}
        warnings: list[str] = []
        for spec, credential_input in prompted:
            save_result = self._credentials.save(
                spec,
                credential_input.value,
                persist=credential_input.persist,
            )
            storage[spec.env_var] = save_result.storage or "session"
            if save_result.warning:
                warnings.append(save_result.warning)
                logger.warning(save_result.warning)

        metadata = dict(result.metadata or {})
        metadata["credential_storage"] = storage
        if warnings:
            metadata["credential_warning"] = " ".join(warnings)
        result.metadata = metadata

    @staticmethod
    def _join_url(base_url: str, path: str) -> str:
        base = base_url.rstrip("/")
        if not path:
            return base
        if not path.startswith("/"):
            path = "/" + path
        return base + path

    def _log_request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        query: Optional[Dict[str, Any]],
    ) -> None:
        """Log the origin and field names: a path, query or value can hold a key."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"
        logger.info(
            f"{method} {origin} headers={sorted(headers)} "
            f"params={sorted(query or {})}"
        )

    def _process_response(self, response: httpx.Response, url: str) -> ToolResult:
        try:
            content = response.text

            if len(content) > self.MAX_RESPONSE_SIZE:
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Response too large: {len(content)} bytes "
                        f"(max: {self.MAX_RESPONSE_SIZE} bytes)"
                    ),
                    metadata={
                        "url": url,
                        "status": response.status_code,
                        "content_length": len(content),
                    },
                )

            success = 200 <= response.status_code < 300
            metadata: Dict[str, Any] = {
                "url": url,
                "status": response.status_code,
                "content_type": response.headers.get("content-type"),
                "content_length": len(content),
                "headers": dict(response.headers),
            }

            content_type = (response.headers.get("content-type") or "").lower()
            if "application/json" in content_type and content:
                try:
                    metadata["parsed"] = json_lib.loads(content)
                except json_lib.JSONDecodeError as e:
                    logger.debug(
                        "Failed to parse JSON response body; returning raw content only for url=%s: %s",
                        url,
                        e,
                    )

            return ToolResult(
                success=success,
                output=content,
                error=(
                    None
                    if success
                    else f"HTTP {response.status_code}: {response.reason_phrase}"
                ),
                metadata=metadata,
            )
        except Exception as e:
            return ToolResult(
                success=False,
                output="",
                error=f"Error processing response: {e}",
                metadata={"url": url, "status": response.status_code},
            )
