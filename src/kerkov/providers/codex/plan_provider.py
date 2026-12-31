"""Codex models paid for by a ChatGPT plan through OpenAI's public API.

https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference
"""

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

from kerkov.core.config_manager import ConfigManager
from kerkov.providers.codex.daybreak import DaybreakChoice
from kerkov.providers.codex.plan_auth import (
    PLAN_API_URL,
    PLAN_USAGE_URL,
    ChatGPTPlanTokenManager,
    plan_state_path,
)
from kerkov.providers.codex.provider import (
    TOOL_NAMESPACE,
    CodexModelNotAvailableError,
    CodexProvider,
    CodexResponseError,
)

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool

_NAMESPACE_DESCRIPTION = "Kerkov's local tools."
_TRY_LATER = (
    "ChatGPT plan usage is unavailable at the moment. Your sign-in is kept; try "
    "again in a few minutes."
)
_SIGN_IN_AGAIN = (
    "Sign in again, with Manage providers in the web console or with "
    "/logout codex plan and then /provider codex plan elsewhere."
)
_NOT_AUTHORIZED = (
    f"Kerkov's registration may not use this ChatGPT plan. {_SIGN_IN_AGAIN}"
)
_PLAN_ERROR_STEPS = {
    "subscription_sharing_usage_limit_exceeded": (
        "Usage limit reached for your ChatGPT plan or for Kerkov. Manage usage: "
        f"{PLAN_USAGE_URL}"
    ),
    "subscription_sharing_user_not_eligible": (
        "ChatGPT plan use is not available for this account, workspace or its "
        "policy. Choose another provider with /provider."
    ),
    "subscription_sharing_usage_unavailable": _TRY_LATER,
    "subscription_sharing_user_unavailable": _TRY_LATER,
    "subscription_sharing_unsupported_capability": (
        "ChatGPT plan use does not support part of this request. Choose another "
        "model with /model, or another provider with /provider."
    ),
    "subscription_sharing_route_not_supported": (
        "ChatGPT plan use does not allow this request. Update Kerkov, or choose "
        "another provider with /provider."
    ),
    "subscription_sharing_invalid_user": (
        f"OpenAI could not validate your ChatGPT account. {_SIGN_IN_AGAIN}"
    ),
    "chatpass_v2_scope_not_authorized": _NOT_AUTHORIZED,
    "chatpass_v2_invalid_authorization_context": _NOT_AUTHORIZED,
}


class ChatGPTPlanError(CodexResponseError):
    """OpenAI refused to pay for a request from the ChatGPT plan."""

    def __init__(self, message: str, *, next_step: str, **kwargs: Any) -> None:
        super().__init__(f"{message} {next_step}", **kwargs)
        self.next_step = next_step

    @property
    def summary(self) -> str:
        return self.next_step

    @property
    def hint(self) -> Optional[str]:
        # The next step replaces the generic advice for the status.
        return None


class ChatGPTPlanProvider(CodexProvider):
    """Send Codex requests to the public API, under the ChatGPT plan sign-in only."""

    plan_label = "ChatGPT plan"

    def __init__(self, config: ConfigManager) -> None:
        super().__init__(
            model=config.default_codex_model,
            base_url=PLAN_API_URL,
            access_token=None,
            timeout_seconds=config.max_timeout_seconds,
            extra_models=config.codex_extra_models,
            daybreak=DaybreakChoice(config.codex_daybreak),
        )
        self.token_manager = ChatGPTPlanTokenManager(
            plan_state_path(config), config.max_timeout_seconds
        )

    def _resolve_responses_url(self) -> str:
        return f"{PLAN_API_URL}/responses"

    def _resolve_models_url(self) -> str:
        return f"{PLAN_API_URL}/models"

    def _models_params(self) -> Dict[str, str]:
        return {}

    def _build_headers(self, cache_key: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "User-Agent": self._user_agent(),
            "accept": "text/event-stream",
            "content-type": "application/json",
        }
        if cache_key:
            # Without it the API rarely finds this conversation's cached prefix,
            # even with the same `prompt_cache_key` (measured 2026-12-30).
            headers["session_id"] = cache_key
        return headers

    def _request_tools(self, tools: Sequence["BaseTool"]) -> List[Dict[str, Any]]:
        return [
            {
                "type": "namespace",
                "name": TOOL_NAMESPACE,
                "description": _NAMESPACE_DESCRIPTION,
                "tools": super()._request_tools(tools),
            }
        ]

    def _replayed_items(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Match past calls to the namespace, whichever provider made them."""
        replayed = []
        for item in items:
            if item.get("type") == "reasoning" and not item.get("encrypted_content"):
                # Responses are not stored, so OpenAI could not look it up.
                continue
            if item.get("type") == "function_call":
                item = {**item, "namespace": item.get("namespace") or TOOL_NAMESPACE}
            replayed.append(item)
        return replayed

    def _raise_access_error(
        self,
        code: Any,
        message: str,
        *,
        status_code: Optional[int] = None,
        secrets: Sequence[str] = (),
        param: Any = None,
    ) -> None:
        unsupported = code == "subscription_sharing_unsupported_capability"
        if unsupported and param == "model":
            raise CodexModelNotAvailableError(self.model, self._available_models)
        next_step = _PLAN_ERROR_STEPS.get(code) if isinstance(code, str) else None
        if next_step is not None:
            if unsupported and isinstance(param, str):
                message = f"{message} (parameter: {param[:100]})"
            raise ChatGPTPlanError(
                message, next_step=next_step, status_code=status_code, secrets=secrets
            )
        super()._raise_access_error(
            code, message, status_code=status_code, secrets=secrets, param=param
        )
