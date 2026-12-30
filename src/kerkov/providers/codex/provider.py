import asyncio
import json
import platform
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

from kerkov.core.config_manager import ConfigManager
from kerkov.core.tls import shared_tls_context
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    FailureReason,
    ProviderAPIError,
    credential_values,
    current_conversation_id,
    redact_provider_message,
)
from kerkov.providers.codex.auth import (
    CODEX_ORIGINATOR,
    CodexAuthConfig,
    CodexTokenManager,
    extract_account_id_from_jwt,
)
from kerkov.providers.codex.daybreak import (
    STANDARD_PROGRAM,
    DaybreakChoice,
    daybreak_program,
    program_label,
)
from kerkov.providers.replay import replay_tool_calls
from kerkov.providers.tool_arguments import parse_tool_arguments
from kerkov.providers.usage import parse_token_usage

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool


# The catalog gates models by Codex wire-protocol capability, not Kerkov's
# package version. Keep this pinned to the response/tool contract implemented
# by this provider; advancing it can expose models that need newer semantics.
# CODEX_MODELS_CLIENT_VERSION overrides it per deployment at the operator's risk.
CODEX_MODELS_CLIENT_VERSION = "0.177.1"

# The namespace that groups Kerkov's tools in ChatGPT plan requests.
TOOL_NAMESPACE = "kerkov"


class CodexResponseError(ProviderAPIError):
    """A streamed backend failure or interrupted response that cannot be executed."""


class CodexAccessError(CodexResponseError):
    """OpenAI's cyber safeguards or access programs refused the request.

    A refusal OpenAI reported quotes its text, so `summary` keeps only Kerkov's
    `next_step`.
    """

    def __init__(
        self,
        message: str,
        *,
        next_step: Optional[str] = None,
        reason: FailureReason = FailureReason.ACCESS,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            message if next_step is None else f"{message} {next_step}", **kwargs
        )
        self.next_step = next_step
        self.failure_reason = reason

    @property
    def summary(self) -> str:
        if self.next_step is None:
            return super().summary
        return f"OpenAI refused the request. {self.next_step}"

    @property
    def hint(self) -> Optional[str]:
        # A refusal's 403 is not a credential problem.
        return None


_ACCESS_ERROR_HINTS = {
    "invalid_access_program": (
        "This model needs a different access program. Choose another model with "
        "/model, or run `/daybreak auto`."
    ),
    "unsupported_access_program": (
        "This model does not support the requested access program. Choose another "
        "model with /model, or run `/daybreak auto`."
    ),
    "access_program_not_enabled": (
        "Daybreak is not enabled for this account or workspace. Check its status "
        "with OpenAI, or run `/daybreak auto`."
    ),
}


class CodexModelNotAvailableError(ValueError):
    """Raised when a model cannot be used with the authenticated ChatGPT account."""

    def __init__(
        self,
        model: str,
        available_models: Optional[List[str]] = None,
    ) -> None:
        self.model = model
        # Operator-added slugs stay in the catalog, so the rejected one can be there.
        self.available_models = [
            slug for slug in available_models or [] if slug != model
        ]
        message = (
            f"Codex model '{model}' is not available for this ChatGPT account. "
            "Run /models to see available models, then switch with /model <name>."
        )
        if self.available_models:
            message += f" Available: {', '.join(self.available_models)}."
        super().__init__(message)


def _reasoning_levels(entry: Dict[str, Any]) -> Optional[Tuple[ReasoningEffort, ...]]:
    """Kerkov levels a catalog entry lists, ignoring Codex-only ones like `ultra`."""
    listed = entry.get("supported_reasoning_levels")
    if not isinstance(listed, list):
        return None
    names = {item.get("effort") for item in listed if isinstance(item, dict)}
    return tuple(level for level in ReasoningEffort if level.value in names)


def _leading_system_count(messages: List[Message]) -> int:
    count = 0
    while count < len(messages) and messages[count].role == "system":
        count += 1
    return count


class CodexProvider(BaseLLMProvider):
    """Codex provider using ChatGPT backend responses endpoint."""

    caches_prompt_prefix = True

    def __init__(
        self,
        model: str,
        base_url: str,
        access_token: Optional[str],
        account_id: Optional[str] = None,
        session_id: Optional[str] = None,
        timeout_seconds: int = 60,
        config: Optional[ConfigManager] = None,
        extra_models: Sequence[str] = (),
        models_client_version: Optional[str] = None,
        daybreak: DaybreakChoice = DaybreakChoice.AUTO,
    ):
        super().__init__(api_key=access_token or "", model=model)
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.timeout_seconds = timeout_seconds
        self.extra_models = tuple(dict.fromkeys(extra_models))
        self.models_client_version = (
            models_client_version or CODEX_MODELS_CLIENT_VERSION
        )
        self.session_id = session_id
        self.account_id = account_id or extract_account_id_from_jwt(access_token or "")
        self._temperature_warned = False
        self._available_models: Optional[List[str]] = None
        self._model_context_windows: Dict[str, int] = {}
        self._model_efforts: Dict[str, Tuple[ReasoningEffort, ...]] = {}
        self.daybreak = daybreak
        # The catalog's access programs by model; None until it has loaded.
        self._model_access_programs: Optional[Dict[str, Tuple[str, ...]]] = None
        self._daybreak_enrollment_required = False
        self.reported_access_program: Optional[str] = None
        self.model_selection_notice: Optional[str] = None
        self.token_manager = (
            CodexTokenManager(
                auth_config=CodexAuthConfig(
                    state_path=Path(config.codex_state_path),
                    token_url=config.codex_oauth_token_url or "",
                    client_id=config.codex_oauth_client_id,
                    client_secret=config.codex_oauth_client_secret,
                    timeout_seconds=config.max_timeout_seconds,
                ),
                access_token=access_token,
                refresh_token=config.codex_oauth_refresh_token,
                account_id=self.account_id,
                expires_at=config.codex_token_expires_at,
            )
            if config
            else None
        )

    async def complete(
        self,
        messages: List[Message],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List["BaseTool"]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
    ) -> LLMResponse:
        if temperature is not None and not self._temperature_warned:
            self.logger.info(
                "Codex Responses ignores the temperature parameter "
                "(sampling is fixed server-side); value will not be forwarded."
            )
            self._temperature_warned = True

        # A shared manager may be refreshing in a model-catalog worker. Both
        # waiting for its lock and the refresh HTTP request must stay off-loop
        # so approvals and cancellation remain responsive.
        await asyncio.to_thread(self._ensure_auth)

        instructions = self._extract_instructions(messages)
        input_items = self._convert_messages_to_responses_input(messages)

        payload: Dict[str, Any] = {
            "model": self.model,
            "store": False,
            "stream": True,
            "instructions": instructions,
            "input": input_items,
            "text": {"verbosity": "medium"},
            "include": ["reasoning.encrypted_content"],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
        }

        # Read once, so the key and header cannot disagree across a 401 retry.
        cache_key = current_conversation_id() or self.session_id
        if cache_key:
            payload["prompt_cache_key"] = cache_key

        if tools:
            payload["tools"] = self._request_tools(tools)

        effort = await self.resolve_reasoning_effort(reasoning_effort)
        if effort is not None:
            payload["reasoning"] = {"effort": effort.value}

        access_program = await self._requested_access_program()
        if access_program is not None:
            payload["access_programs"] = {"cyber": access_program}

        url = self._resolve_responses_url()
        content_parts: List[str] = []
        tool_calls: List[ToolCall] = []
        tool_call_index_by_id: Dict[str, int] = {}
        raw_output_items_by_id: Dict[str, Dict[str, Any]] = {}
        # Function-call arguments stream as their own delta events keyed by the
        # item id; a terminal item can echo them empty, so accumulate here.
        argument_buffers: Dict[str, str] = {}
        done_items: List[Dict[str, Any]] = []
        completed_response: Optional[Dict[str, Any]] = None

        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, verify=await shared_tls_context()
        ) as client:
            has_retried_after_refresh = False
            while True:
                headers = self._build_headers(cache_key)
                async with client.stream(
                    "POST", url, headers=headers, json=payload
                ) as response:
                    if (
                        response.status_code == 401
                        and self.token_manager
                        and not has_retried_after_refresh
                    ):
                        await response.aread()
                        await asyncio.to_thread(self._ensure_auth, force_refresh=True)
                        has_retried_after_refresh = True
                        continue
                    if response.status_code >= 400:
                        response_body = await response.aread()
                        detail = self._backend_error_detail(response_body)
                        if (
                            response.status_code == 400
                            and "reasoning" in payload
                            and b"effort" in response_body
                        ):
                            self._remember_effort_rejection()
                            del payload["reasoning"]
                            continue
                        if (
                            response.status_code == 400
                            and "model is not supported when using codex with a chatgpt account"
                            in detail.lower()
                        ):
                            raise CodexModelNotAvailableError(
                                self.model,
                                self._available_models,
                            )
                        message = (
                            f"Codex backend error {response.status_code}: {detail}"
                        )
                        self._raise_access_error(
                            self._backend_error_code(response_body),
                            message,
                            status_code=response.status_code,
                            secrets=credential_values(headers),
                            param=self._backend_error_field(response_body, "param"),
                        )
                        raise ProviderAPIError(
                            message,
                            status_code=response.status_code,
                            secrets=credential_values(headers),
                        )

                    async for line in response.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        event_type = event.get("type")
                        if event_type in {
                            "error",
                            "response.failed",
                            "response.incomplete",
                        }:
                            response_obj = event.get("response")
                            failure = (
                                response_obj
                                if isinstance(response_obj, dict)
                                else event
                            )
                            error = failure.get("error") or failure
                            stream_message = (
                                error.get("message")
                                if isinstance(error, dict)
                                else None
                            )
                            if isinstance(stream_message, str):
                                stream_detail = stream_message
                            else:
                                incomplete = failure.get("incomplete_details")
                                reason = (
                                    incomplete.get("reason")
                                    if isinstance(incomplete, dict)
                                    else None
                                )
                                stream_detail = (
                                    reason
                                    if isinstance(reason, str)
                                    else "Stream did not complete."
                                )
                            detail = redact_provider_message(
                                stream_detail, credential_values(headers)
                            )
                            message = f"Codex response failed: {detail[:1000]}"
                            self._raise_access_error(
                                error.get("code") if isinstance(error, dict) else None,
                                message,
                                param=(
                                    error.get("param")
                                    if isinstance(error, dict)
                                    else None
                                ),
                            )
                            raise CodexResponseError(message)
                        if event_type in (
                            "response.output_text.delta",
                            "response.content_part.added",
                        ):
                            delta = (
                                event.get("delta")
                                or event.get("text")
                                or event.get("content", {}).get("text")
                                or ""
                            )
                            if delta:
                                content_parts.append(str(delta))
                                if on_delta is not None:
                                    on_delta(str(delta))
                        elif event_type == "response.function_call_arguments.delta":
                            item_id = event.get("item_id")
                            delta = event.get("delta")
                            if item_id and isinstance(delta, str):
                                argument_buffers[item_id] = (
                                    argument_buffers.get(item_id, "") + delta
                                )
                        elif event_type == "response.function_call_arguments.done":
                            item_id = event.get("item_id")
                            final_args = event.get("arguments")
                            if item_id and isinstance(final_args, str) and final_args:
                                argument_buffers[item_id] = final_args
                        elif event_type == "response.completed":
                            response_obj = event.get("response")
                            if isinstance(response_obj, dict):
                                completed_response = response_obj
                            self._collect_tool_calls_from_event(
                                event,
                                tool_calls,
                                tool_call_index_by_id,
                                raw_output_items_by_id,
                                argument_buffers,
                            )
                        elif event_type in (
                            "response.output_item.added",
                            "response.output_item.done",
                        ):
                            item = event.get("item")
                            if event_type.endswith(".done") and isinstance(item, dict):
                                done_items.append(item)
                            self._collect_tool_calls_from_event(
                                event,
                                tool_calls,
                                tool_call_index_by_id,
                                raw_output_items_by_id,
                                argument_buffers,
                            )
                    break

        if completed_response is None:
            raise CodexResponseError(
                "Codex response ended before completion. No tool calls from this "
                "response were executed. Retry the request.",
                quotes_provider=False,
            )
        self._record_access_program(completed_response, access_program)
        content = "".join(content_parts).strip()
        usage = self._extract_usage(completed_response)
        raw_response = (
            completed_response.copy() if isinstance(completed_response, dict) else {}
        )
        if raw_output_items_by_id:
            completed_output = raw_response.get("output")
            raw_response["output"] = self._output_with_resolved_calls(
                (
                    completed_output
                    if isinstance(completed_output, list) and completed_output
                    else done_items
                ),
                raw_output_items_by_id,
                argument_buffers,
            )
        return LLMResponse(
            content=content,
            model=self.model,
            usage=usage,
            tool_calls=tool_calls if tool_calls else None,
            raw_response=raw_response or completed_response,
        )

    async def _supported_reasoning_efforts(
        self,
    ) -> Optional[Tuple[ReasoningEffort, ...]]:
        return self._model_efforts.get(self.model)

    async def get_max_context_tokens(self) -> Optional[int]:
        return self._model_context_windows.get(self.model)

    async def get_max_output_tokens(self) -> Optional[int]:
        return None

    def validate_connection(self) -> bool:
        try:
            models = self.list_models()
        except Exception as exc:
            self.logger.warning("Could not validate Codex model access: %s", exc)
            return False

        if not models:
            self.logger.warning(
                "Codex authentication succeeded, but no selectable models were returned."
            )
            return False

        self.model_selection_notice = None
        if self.model not in models:
            requested_model = self.model
            super().set_model(models[0])
            self.model_selection_notice = (
                f"Configured Codex model '{requested_model}' is unavailable for "
                f"this ChatGPT account; using '{self.model}'."
            )
        return True

    def list_models(self) -> List[str]:
        self._ensure_auth()
        url = self._resolve_models_url()
        has_retried_after_refresh = False

        with httpx.Client(timeout=self.timeout_seconds) as client:
            while True:
                headers = self._build_headers()
                headers["accept"] = "application/json"
                response = client.get(
                    url,
                    params=self._models_params(),
                    headers=headers,
                )
                if (
                    response.status_code == 401
                    and self.token_manager
                    and not has_retried_after_refresh
                ):
                    self._ensure_auth(force_refresh=True)
                    has_retried_after_refresh = True
                    continue
                if response.status_code >= 400:
                    raise ValueError(
                        f"Codex backend error {response.status_code}: "
                        f"{self._backend_error_detail(response.content)}"
                    )
                break

        payload = response.json()
        raw_models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(raw_models, list):
            raise ValueError("Codex models response did not contain a model list.")

        models: List[str] = []
        context_windows: Dict[str, int] = {}
        efforts: Dict[str, Tuple[ReasoningEffort, ...]] = {}
        access_programs: Dict[str, Tuple[str, ...]] = {}
        enrollment_required = False
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug") or item.get("id")
            if not isinstance(slug, str) or not slug:
                continue
            if str(item.get("visibility", "list")).lower() == "list":
                if slug in models:
                    continue
                models.append(slug)
            elif slug not in self.extra_models:
                continue
            # Hidden entries still describe an operator-added model.
            access = item.get("available_access_programs")
            if isinstance(access, dict):
                offered = access.get("cyber")
                if isinstance(offered, list):
                    access_programs.setdefault(
                        slug, tuple(name for name in offered if isinstance(name, str))
                    )
                if access.get("daybreak_availability") == "enrollment_required":
                    enrollment_required = True
            levels = _reasoning_levels(item)
            if levels is not None:
                efforts.setdefault(slug, levels)
            window = item.get("context_window")
            if type(window) is int and window > 0:
                context_windows.setdefault(slug, window)
        # Operator-added slugs bypass the catalog; the backend still decides
        # whether the account may use them.
        models.extend(slug for slug in self.extra_models if slug not in models)

        self._available_models = models
        self._model_context_windows = context_windows
        self._model_efforts = efforts
        self._model_access_programs = access_programs
        self._daybreak_enrollment_required = enrollment_required
        return models

    def set_model(self, model: str):
        if self._available_models is not None and model not in self._available_models:
            raise CodexModelNotAvailableError(model, self._available_models)
        super().set_model(model)
        self.reported_access_program = None

    def set_daybreak(self, choice: DaybreakChoice) -> None:
        self.daybreak = choice
        self.reported_access_program = None

    def offered_daybreak_program(self) -> Optional[str]:
        """The Daybreak program the loaded catalog lists for the current model."""
        return daybreak_program(self._offered_programs(self.model))

    def offers_standard_program(self) -> bool:
        return STANDARD_PROGRAM in self._offered_programs(self.model)

    def daybreak_unavailable_detail(self) -> str:
        """Why the current model cannot use Daybreak, and which models can."""
        detail = f"Daybreak is not offered for {self.model} on this account."
        models = [
            f"{model} ({program_label(program)})"
            for model in self._available_models or []
            if (program := daybreak_program(self._offered_programs(model)))
        ]
        if models:
            return f"{detail} Switch with /model to: {', '.join(models)}."
        if self._daybreak_enrollment_required:
            return f"{detail} OpenAI reports that the account is not enrolled."
        return f"{detail} The model list offers it for no other model."

    def _offered_programs(self, model: str) -> Tuple[str, ...]:
        return (self._model_access_programs or {}).get(model, ())

    async def _requested_access_program(self) -> Optional[str]:
        """Resolve the Daybreak setting for this request against the catalog."""
        choice = self.daybreak
        if choice is DaybreakChoice.AUTO:
            return None
        if self._model_access_programs is None:
            try:
                await asyncio.to_thread(self.list_models)
            except Exception as exc:
                if choice is DaybreakChoice.ON:
                    raise CodexAccessError(
                        "Daybreak is on, but the Codex model list could not be "
                        "loaded to confirm access. Retry, or run `/daybreak auto`.",
                        quotes_provider=False,
                    ) from exc
                raise CodexAccessError(
                    "The Codex model list could not be loaded to confirm standard "
                    "safeguards. No prompt was sent. Retry when the list is available.",
                    quotes_provider=False,
                ) from exc
        if choice is DaybreakChoice.OFF:
            if not self.offers_standard_program():
                raise CodexAccessError(
                    f"The Codex catalog does not list standard safeguards for "
                    f"{self.model}. No prompt was sent. Choose a model that lists them.",
                    quotes_provider=False,
                )
            return STANDARD_PROGRAM
        program = self.offered_daybreak_program()
        if program is None:
            # Falling back would leave the operator believing Daybreak is active.
            raise CodexAccessError(
                f"{self.daybreak_unavailable_detail()} Or run `/daybreak auto`.",
                quotes_provider=False,
            )
        return program

    def _record_access_program(
        self, response: Dict[str, Any], requested: Optional[str]
    ) -> None:
        """Keep the program OpenAI says it applied; absence proves nothing."""
        programs = response.get("access_programs")
        applied = programs.get("cyber") if isinstance(programs, dict) else None
        if "access_programs" in response and programs is None:
            self.reported_access_program = STANDARD_PROGRAM
        elif isinstance(applied, str) and applied.strip():
            self.reported_access_program = applied
        else:
            self.reported_access_program = None
            return
        if requested is not None and self.reported_access_program != requested:
            self.logger.warning(
                "Requested Codex access program '%s', but the response reports '%s'.",
                requested,
                self.reported_access_program,
            )

    def _raise_access_error(
        self,
        code: Any,
        message: str,
        *,
        status_code: Optional[int] = None,
        secrets: Sequence[str] = (),
        param: Any = None,
    ) -> None:
        """Raise with a next step when `code` is an access or cyber refusal."""
        reason = FailureReason.ACCESS
        if code == "cyber_policy":
            reason = FailureReason.POLICY_REFUSAL
            hint = (
                "OpenAI blocked this request with Daybreak on."
                if self.daybreak is DaybreakChoice.ON
                else "If this is authorized work and OpenAI has approved your "
                "account for Daybreak, run `/daybreak on` and retry."
            )
        elif isinstance(code, str) and code in _ACCESS_ERROR_HINTS:
            hint = _ACCESS_ERROR_HINTS[code]
        else:
            return
        raise CodexAccessError(
            message,
            next_step=hint,
            reason=reason,
            status_code=status_code,
            secrets=secrets,
        )

    def _resolve_responses_url(self) -> str:
        # Handles base forms:
        # - https://chatgpt.com/backend-api
        # - https://chatgpt.com/backend-api/codex
        # - https://chatgpt.com/backend-api/codex/responses
        base = self.base_url.rstrip("/")
        if base.endswith("/codex/responses"):
            return base
        if base.endswith("/codex"):
            return f"{base}/responses"
        return f"{base}/codex/responses"

    def _resolve_models_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/codex/responses"):
            base = base[: -len("/responses")]
        elif not base.endswith("/codex"):
            base = f"{base}/codex"
        return f"{base}/models"

    def _models_params(self) -> Dict[str, str]:
        return {"client_version": self.models_client_version}

    @staticmethod
    def _user_agent() -> str:
        machine = platform.machine().lower() or "unknown"
        system = platform.system().lower() or "unknown"
        release = platform.release().lower() or "unknown"
        return f"{CODEX_ORIGINATOR} ({system}/{release}/{machine})"

    def _build_headers(self, cache_key: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "chatgpt-account-id": self.account_id or "",
            "OpenAI-Beta": "responses=experimental",
            "originator": CODEX_ORIGINATOR,
            "User-Agent": self._user_agent(),
            "accept": "text/event-stream",
            "content-type": "application/json",
        }
        if cache_key:
            headers["session_id"] = cache_key
        return headers

    def _extract_instructions(self, messages: List[Message]) -> str:
        """Join the leading system messages; later ones stay in `input`.

        `instructions` render ahead of the whole conversation, so the ledger and
        per-turn prompts that follow the history would invalidate the cached
        prefix on every change if they were folded in here.
        """
        leading = messages[: _leading_system_count(messages)]
        return "\n\n".join(m.content for m in leading if m.content).strip()

    def _convert_messages_to_responses_input(
        self, messages: List[Message]
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for message in messages[_leading_system_count(messages) :]:
            if message.role == "system":
                # Application text (workflow overlays, transient prompts, the
                # ledger) keeps the priority it had in `instructions`, above the
                # operator's `user` turns.
                if message.content:
                    items.append(
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {"type": "input_text", "text": message.content}
                            ],
                        }
                    )
                continue
            if message.role == "tool":
                if message.call_id:
                    items.append(
                        {
                            "type": "function_call_output",
                            "call_id": message.call_id,
                            "output": message.content,
                        }
                    )
                else:
                    items.append(
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": f"Tool result:\n{message.content}",
                                }
                            ],
                        }
                    )
                continue
            if message.role in ("user", "assistant"):
                if (
                    isinstance(message.raw_blocks, list)
                    and message.raw_blocks
                    and all(
                        self._is_replayable_output_item(block)
                        for block in message.raw_blocks
                    )
                ):
                    items.extend(self._blocks_with_visible_text(message))
                    continue

                calls = (
                    replay_tool_calls(message.raw_blocks)
                    if message.role == "assistant"
                    else []
                )
                if calls:
                    if message.content:
                        items.append(
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": message.content}
                                ],
                            }
                        )
                    items.extend(
                        {
                            "type": "function_call",
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments_json(),
                        }
                        for call in calls
                    )
                    continue

                items.append(
                    {
                        "type": "message",
                        "role": message.role,
                        "content": [
                            {
                                "type": (
                                    "input_text"
                                    if message.role == "user"
                                    else "output_text"
                                ),
                                "text": message.content,
                            }
                        ],
                    }
                )
        return self._replayed_items(items)

    def _replayed_items(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Drop the namespace of calls made through a ChatGPT plan; tools here are flat."""
        return [
            (
                {key: value for key, value in item.items() if key != "namespace"}
                if item.get("type") == "function_call"
                and item.get("namespace") == TOOL_NAMESPACE
                else item
            )
            for item in items
        ]

    @staticmethod
    def _blocks_with_visible_text(message: Message) -> List[Dict[str, Any]]:
        """Replay raw blocks, restoring text older transcripts dropped from them."""
        blocks = list(message.raw_blocks or [])
        if (
            message.role != "assistant"
            or not message.content
            or any(block.get("type") == "message" for block in blocks)
        ):
            return blocks
        text_item = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": message.content}],
        }
        first_call = next(
            (i for i, b in enumerate(blocks) if b.get("type") == "function_call"),
            len(blocks),
        )
        return blocks[:first_call] + [text_item] + blocks[first_call:]

    @staticmethod
    def _is_replayable_output_item(block: Any) -> bool:
        """Recognize this provider's output before replaying shared raw history."""
        if not isinstance(block, dict):
            return False
        item_type = block.get("type")
        if item_type == "reasoning":
            return True
        if item_type == "message":
            return block.get("role") == "assistant" and isinstance(
                block.get("content"), list
            )
        if item_type == "function_call":
            # Gemini also uses this type name, but stores args rather than
            # the Responses API's serialized arguments.
            return isinstance(block.get("name"), str) and isinstance(
                block.get("arguments"), str
            )
        return False

    def _request_tools(self, tools: Sequence["BaseTool"]) -> List[Dict[str, Any]]:
        return [self._convert_tool(tool) for tool in tools]

    def _convert_tool(self, tool: "BaseTool") -> Dict[str, Any]:
        schema = tool.get_generic_schema()
        return {
            "type": "function",
            "name": schema.name,
            "description": schema.description,
            "parameters": schema.parameters,
            # Responses otherwise makes optional fields required during normalization.
            "strict": False,
        }

    def _collect_tool_calls_from_event(
        self,
        event: Dict[str, Any],
        tool_calls: List[ToolCall],
        tool_call_index_by_id: Dict[str, int],
        raw_output_items_by_id: Dict[str, Dict[str, Any]],
        argument_buffers: Optional[Dict[str, str]] = None,
    ) -> None:
        buffers = argument_buffers or {}
        for item in self._iter_function_call_items(event):
            # Parse from the resolved item so execution and next-turn replay
            # can never disagree about which arguments the model sent.
            item = self._item_with_resolved_arguments(item, buffers)
            tool_call = self._tool_call_from_item(item)
            if tool_call is None:
                continue

            dedupe_key = self._tool_call_key(tool_call)
            existing_index = tool_call_index_by_id.get(dedupe_key)
            if existing_index is None:
                tool_call_index_by_id[dedupe_key] = len(tool_calls)
                tool_calls.append(tool_call)
            elif self._supersedes(tool_call, tool_calls[existing_index]):
                tool_calls[existing_index] = tool_call
            else:
                continue
            # Replay must send the same arguments the call was executed or
            # rejected with, so the raw item moves with the call.
            raw_output_items_by_id[dedupe_key] = item

    def _output_with_resolved_calls(
        self,
        output: List[Any],
        resolved_calls: Dict[str, Dict[str, Any]],
        argument_buffers: Dict[str, str],
    ) -> List[Any]:
        """Swap each function call in `output` for its resolved item, once, in place.

        Text and reasoning items keep their positions so replay sends the model
        what it produced; calls never seen in `output` are appended.
        """
        merged: List[Any] = []
        emitted: set[str] = set()
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "function_call":
                merged.append(item)
                continue
            tool_call = self._tool_call_from_item(
                self._item_with_resolved_arguments(item, argument_buffers)
            )
            key = self._tool_call_key(tool_call) if tool_call else None
            if key is not None and key in resolved_calls and key not in emitted:
                emitted.add(key)
                merged.append(resolved_calls[key])
        merged.extend(
            item for key, item in resolved_calls.items() if key not in emitted
        )
        return merged

    @staticmethod
    def _tool_call_key(tool_call: ToolCall) -> str:
        return (
            tool_call.call_id
            or f"{tool_call.tool_name}:{json.dumps(tool_call.parameters, sort_keys=True)}"
        )

    @staticmethod
    def _supersedes(new: ToolCall, existing: ToolCall) -> bool:
        """Whether a later event's call should replace the stored placeholder."""
        if existing.parameters:
            return False
        if new.parameters:
            return True
        # An empty-argument placeholder must not mask a later malformed
        # payload, or the call would run on defaults the model never chose.
        return new.argument_error is not None and existing.argument_error is None

    def _iter_function_call_items(self, event: Dict[str, Any]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []

        event_item = event.get("item")
        if isinstance(event_item, dict):
            items.append(event_item)

        response_obj = event.get("response")
        if isinstance(response_obj, dict):
            output = response_obj.get("output")
            if isinstance(output, list):
                items.extend(item for item in output if isinstance(item, dict))

        return items

    def _tool_call_from_item(self, item: Dict[str, Any]) -> Optional[ToolCall]:
        if item.get("type") != "function_call":
            return None

        name = item.get("name")
        if not name:
            return None

        arguments = parse_tool_arguments(item.get("arguments"))
        return ToolCall(
            tool_name=name,
            parameters=arguments.parameters,
            argument_error=arguments.error,
            call_id=item.get("call_id") or item.get("id"),
        )

    @staticmethod
    def _has_object_arguments(raw_args: Any) -> bool:
        arguments = parse_tool_arguments(raw_args)
        return arguments.error is None and bool(arguments.parameters)

    def _item_with_resolved_arguments(
        self, item: Dict[str, Any], argument_buffers: Dict[str, str]
    ) -> Dict[str, Any]:
        """Copy an item, filling empty or unparseable arguments from the delta buffer."""
        stored = dict(item)
        if self._item_has_arguments(stored):
            return stored
        buffered = argument_buffers.get(stored.get("id", ""))
        if not isinstance(buffered, str) or not buffered.strip():
            return stored
        item_arguments = stored.get("arguments")
        item_is_empty = item_arguments is None or (
            isinstance(item_arguments, str) and not item_arguments.strip()
        )
        # An empty item defers to whatever was streamed, malformed included,
        # so a bad payload is reported rather than read as "no arguments".
        if item_is_empty or self._has_object_arguments(buffered):
            stored["arguments"] = buffered
        return stored

    def _item_has_arguments(self, item: Dict[str, Any]) -> bool:
        return self._has_object_arguments(item.get("arguments"))

    def _extract_usage(
        self, response_obj: Optional[Dict[str, Any]]
    ) -> Optional[TokenUsage]:
        if not isinstance(response_obj, dict):
            return None

        usage = response_obj.get("usage")
        if not isinstance(usage, dict):
            return None
        details = usage.get("input_tokens_details")
        return parse_token_usage(
            prompt=usage.get("input_tokens"),
            completion=usage.get("output_tokens"),
            total=usage.get("total_tokens"),
            cache_read=(
                details.get("cached_tokens") if isinstance(details, dict) else None
            ),
        )

    @classmethod
    def _backend_error_code(cls, body: bytes) -> Optional[str]:
        return cls._backend_error_field(body, "code")

    @staticmethod
    def _backend_error_field(body: bytes, name: str) -> Optional[str]:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        for error in (payload.get("error"), payload.get("detail"), payload):
            value = error.get(name) if isinstance(error, dict) else None
            if isinstance(value, str):
                return value
        return None

    @staticmethod
    def _backend_error_detail(body: bytes) -> str:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
            return body.decode("utf-8", errors="replace")

        if isinstance(payload, dict):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
            error = payload.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                return error["message"]
        return str(payload)

    def _ensure_auth(self, force_refresh: bool = False) -> None:
        if self.token_manager:
            self.access_token = self.token_manager.ensure_valid_token(
                force_refresh=force_refresh
            )
            self.account_id = self.token_manager.account_id
            self.api_key = self.access_token
            return
        if not self.access_token:
            raise ValueError(
                "Missing Codex access token. Select Codex with /provider to sign in."
            )
        if not self.account_id:
            self.account_id = extract_account_id_from_jwt(self.access_token)
        if not self.account_id:
            raise ValueError(
                "Missing ChatGPT account id in token. Select Codex with /provider "
                "to sign in again."
            )
        self.api_key = self.access_token
