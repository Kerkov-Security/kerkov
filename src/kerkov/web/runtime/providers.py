"""Session-scoped provider selection using credentials already on the server."""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, TypeGuard

from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import CredentialSpec, provider_credential_spec
from kerkov.core.custom_endpoint import CUSTOM_PROVIDER, custom_credential_spec
from kerkov.models.basic_models import Message
from kerkov.providers import create_provider_from_name, list_providers
from kerkov.providers.base_provider import BaseLLMProvider, provider_name
from kerkov.providers.codex.auth import (
    CodexTokenManager,
    load_codex_state,
)
from kerkov.providers.codex.oauth import CodexLoginFlow, OAuthLoginFlow
from kerkov.providers.codex.plan_auth import PLAN_API_URL, ChatGPTPlanTokenManager
from kerkov.providers.codex.plan_oauth import ChatGPTPlanLoginFlow
from kerkov.providers.codex.plan_provider import ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.codex.sign_in import (
    CodexSignIn,
    codex_is_signed_in,
    remember_sign_in,
)
from kerkov.providers.labels import (
    PROVIDER_LABELS,
    active_provider_label,
    provider_label,
)
from kerkov.providers.model_catalog import ModelCatalogError
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.providers.workers import ProviderWorkersBusy, run_provider_worker
from kerkov.web.runtime.provider_history import prepare_history

if TYPE_CHECKING:
    from kerkov.web.runtime.provider_settings import WebProviderSettings
    from kerkov.web.runtime.session import WebKerkovSession

PROVIDER_REQUEST_TIMEOUT_SECONDS = 20.0
PROVIDER_HISTORY_TIMEOUT_SECONDS = 180.0
MAX_MODEL_COUNT = 2048
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
MODEL_ID_PATTERN = re.compile(r"[A-Za-z0-9@][A-Za-z0-9._:/@+\-]{0,255}\Z")
API_KEY_FIELDS = {
    "anthropic": "anthropic_api_key",
    "gemini": "google_api_key",
    "nvidia": "nvidia_api_key",
    "openrouter": "openrouter_api_key",
    "deepseek": "deepseek_api_key",
    CUSTOM_PROVIDER: "custom_api_key",
}


class ProviderSelectionError(ValueError):
    """A literal, safe-to-display failure, never an SDK exception."""


def catalog_exposes_credential(models: list[Any], credential: Optional[str]) -> bool:
    """Guard against long secret echoes without rejecting placeholder keys.

    Local compatible servers often accept keys such as "a" or "test". A
    substring match for these is not evidence that a model ID leaked a key.
    """
    if not credential or len(credential) < 16:
        return False
    return any(isinstance(model, str) and credential in model for model in models)


def credential_spec(
    provider_id: str, config: ConfigManager
) -> Optional[CredentialSpec]:
    """The stored key for a provider; a custom endpoint's depends on its URL."""
    if provider_id != CUSTOM_PROVIDER:
        return provider_credential_spec(provider_id)
    if not config.custom_base_url:
        return None
    try:
        return custom_credential_spec(config.custom_base_url)
    except ValueError:
        return None


def endpoint_url(provider_id: str, base_url: Optional[str]) -> Optional[str]:
    """The URL that tells two custom endpoints apart; None for other providers."""
    if provider_id != CUSTOM_PROVIDER or not base_url:
        return None
    return base_url.rstrip("/")


def saved_browser_state(config: ConfigManager) -> dict[str, str]:
    """The saved browser sign-in; a damaged file must not hide the plan's."""
    try:
        return load_codex_state(Path(config.codex_state_path))
    except UnicodeDecodeError:
        return {}


def catalog_endpoint(provider_id: str, config: ConfigManager) -> Optional[str]:
    """What `provider_endpoint` would return once `provider_id` is running."""
    if provider_id == "codex" and config.codex_sign_in == CodexSignIn.PLAN:
        return PLAN_API_URL
    return endpoint_url(provider_id, config.custom_base_url)


def catalog_label(provider_id: str, config: ConfigManager) -> str:
    label = provider_label(provider_id, config.custom_base_url)
    if provider_id == "codex" and config.codex_sign_in == CodexSignIn.PLAN:
        return f"{label} ({ChatGPTPlanProvider.plan_label})"
    return label


def active_details(provider: BaseLLMProvider) -> dict[str, Any]:
    """How the console names a running provider and tells it from its catalog entry."""
    details: dict[str, Any] = {
        "label": active_provider_label(provider),
        "endpoint": provider_endpoint(provider),
    }
    if isinstance(provider, ChatGPTPlanProvider):
        details["chatgpt_plan"] = True
    return details


def provider_endpoint(provider: BaseLLMProvider) -> Optional[str]:
    """The URL a running provider talks to, if its ID alone does not decide it."""
    if isinstance(provider, ChatGPTPlanProvider):
        return PLAN_API_URL
    return endpoint_url(provider_name(provider), getattr(provider, "base_url", None))


def accepts_any_model(candidate: BaseLLMProvider) -> bool:
    """Whether a model may be missing from the list and still be selected."""
    return (
        isinstance(candidate, OpenAICompatibleProvider)
        and candidate.unverified_endpoint
    )


class WebProviders:
    """Project provider metadata and atomically install validated candidates."""

    def __init__(self, session: WebKerkovSession) -> None:
        from kerkov.web.runtime.codex_login import WebCodexLogin

        self.session = session
        self.switching = False
        self._candidate_lock = threading.Lock()
        self._custom_catalog_request: Optional[str] = None
        self._failed_custom_catalog: Optional[str] = None
        self._codex_token_manager: Optional[CodexTokenManager] = None
        self._plan_token_manager: Optional[ChatGPTPlanTokenManager] = None
        self.codex_login = WebCodexLogin(self)

    @property
    def closed(self) -> bool:
        return self.session._closed

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        self._emit(event_type, payload)

    async def commit_codex_login(
        self, flow: OAuthLoginFlow, updates: dict[str, str], request_id: str
    ) -> None:
        from kerkov.web.runtime.provider_settings import WebProviderSettings

        settings = WebProviderSettings(self)
        waiting = False
        while True:
            if not waiting and (
                self.session._lock.locked() or self.session.agent_supervisor.active()
            ):
                self.emit(
                    "provider.login_waiting",
                    {"request_id": request_id, "provider": "codex"},
                )
                waiting = True
            await self.session._lock.acquire()
            if self.closed or self.codex_login.cancelled.is_set():
                self.session._lock.release()
                raise ProviderSelectionError("Codex sign-in cancelled.")
            if not self.session.agent_supervisor.active():
                break
            self.session._lock.release()
            await asyncio.sleep(0.1)
        started = False
        try:
            if self.closed or self.codex_login.cancelled.is_set():
                raise ProviderSelectionError("Codex sign-in cancelled.")
            if self.switching:
                raise ProviderSelectionError("Wait for the current request to finish.")
            if flow.state_path != flow.configured_state_path(self.session.config):
                raise ProviderSelectionError(
                    "Codex configuration changed during sign-in. Try again."
                )
            settings.guard_mutation()
            self.switching = True
            self.codex_login.committing = True
            started = True
            self.emit(
                "provider.login_committing",
                {"request_id": request_id, "provider": "codex"},
            )

            plan_flow = flow if isinstance(flow, ChatGPTPlanLoginFlow) else None
            sign_in = CodexSignIn.PLAN if plan_flow else CodexSignIn.BROWSER

            def commit() -> None:
                with self._candidate_lock:
                    self._keep_manager(
                        flow.install(
                            updates, self._session_manager(sign_in, self.session.config)
                        )
                    )

            await settings.commit_worker(commit)
            payload = await self.choose_sign_in(settings, sign_in)
            if plan_flow and plan_flow.first_sign_in:
                payload["first_sign_in"] = True
            self.emit("provider.configured", {"request_id": request_id, **payload})
        finally:
            if started:
                self.codex_login.committing = False
                self.switching = False
            self.session._lock.release()

    async def choose_sign_in(
        self, settings: WebProviderSettings, sign_in: CodexSignIn
    ) -> dict[str, Any]:
        """Use a sign-in for Codex from now on; the active provider is unchanged."""
        warning = await settings.commit_worker(lambda: remember_sign_in(sign_in))
        if not self.closed:
            self.session.config = self.session.config.model_copy(
                update={"codex_sign_in": sign_in.value}
            )
        payload: dict[str, Any] = {"provider": "codex", "persisted": not warning}
        if warning:
            payload["warning"] = warning
        return payload

    def _session_manager(
        self, sign_in: CodexSignIn, config: ConfigManager
    ) -> Optional[CodexTokenManager]:
        """This session's token manager for a sign-in, never the other one's."""
        plan = sign_in is CodexSignIn.PLAN
        flow = ChatGPTPlanLoginFlow if plan else CodexLoginFlow
        path = flow.configured_state_path(config)
        kept = self._plan_token_manager if plan else self._codex_token_manager
        for manager in (kept, getattr(self.session.provider, "token_manager", None)):
            if (
                isinstance(manager, CodexTokenManager)
                and isinstance(manager, ChatGPTPlanTokenManager) == plan
                and manager.state_path == path
            ):
                return manager
        return None

    def _keep_manager(self, manager: CodexTokenManager) -> None:
        if isinstance(manager, ChatGPTPlanTokenManager):
            self._plan_token_manager = manager
        else:
            self._codex_token_manager = manager

    def active(self) -> Optional[dict[str, Any]]:
        provider = self.session.provider
        if provider is None:
            return None
        name = str(provider.get_model_info().get("provider", ""))
        canonical = name.removesuffix("Provider").lower()
        if canonical not in PROVIDER_LABELS:
            return None
        return {
            "provider": canonical,
            "model": provider.model,
            **active_details(provider),
        }

    async def handle(
        self, content: dict[str, Any], *, message_pending: bool = False
    ) -> None:
        if self.session._closed:
            return
        event_type = content.get("type")
        operation = (
            event_type.removeprefix("provider.")
            if isinstance(event_type, str)
            else "catalog"
        )
        if operation not in {
            "catalog",
            "models",
            "switch",
            "settings",
            "test",
            "configure",
            "default",
            "login",
            "login_cancel",
        }:
            self._error("", "catalog", "Unsupported provider operation.")
            return
        request_id = content.get("request_id")
        if not self._valid_request_id(request_id):
            self._error("", operation, "Invalid provider request ID.")
            return
        try:
            if operation in {"login", "login_cancel"}:
                await self.codex_login.handle(content, message_pending=message_pending)
                return
            if operation in {"settings", "test", "configure", "default"}:
                # Imported here to keep shared selection helpers in one module.
                from kerkov.web.runtime.provider_settings import WebProviderSettings

                await WebProviderSettings(self).handle(
                    operation, request_id, content, message_pending=message_pending
                )
                return
            if operation == "catalog":
                providers = await asyncio.wait_for(
                    run_provider_worker(self._catalog),
                    timeout=PROVIDER_REQUEST_TIMEOUT_SECONDS,
                )
                self._emit(
                    "provider.catalog",
                    {
                        "request_id": request_id,
                        "providers": providers,
                        "active": self.active(),
                    },
                )
                return
            provider_id = content.get("provider")
            if not isinstance(provider_id, str) or provider_id not in PROVIDER_LABELS:
                raise ProviderSelectionError("Unsupported provider selection.")
            if operation == "models":
                await self._models(request_id, provider_id)
                return
            model = content.get("model")
            if not self._valid_model_id(model):
                raise ProviderSelectionError("Invalid model selection.")
            await self._switch(
                request_id, provider_id, model, message_pending=message_pending
            )
        except (ProviderSelectionError, ProviderWorkersBusy) as exc:
            self._error(request_id, operation, str(exc))
        except asyncio.TimeoutError:
            self._error(
                request_id,
                operation,
                "The provider request timed out. Try again.",
            )
        except Exception:
            # SDK errors may include keys, endpoint URLs, and response bodies.
            self._error(
                request_id,
                operation,
                "The provider could not be accessed. Check its configuration and retry.",
            )

    @staticmethod
    def _valid_request_id(value: Any) -> TypeGuard[str]:
        return (
            isinstance(value, str) and REQUEST_ID_PATTERN.fullmatch(value) is not None
        )

    @staticmethod
    def _valid_model_id(value: Any) -> TypeGuard[str]:
        return isinstance(value, str) and MODEL_ID_PATTERN.fullmatch(value) is not None

    def _configured(self, provider_id: str, config: ConfigManager) -> bool:
        if provider_id == "ollama":
            return bool(config.ollama_base)
        if provider_id == CUSTOM_PROVIDER:
            return bool(config.custom_base_url and config.default_custom_model)
        if provider_id == "codex":
            if config.codex_sign_in == CodexSignIn.PLAN:
                return codex_is_signed_in(config, CodexSignIn.PLAN)
            manager = self._codex_token_manager
            return bool(
                config.codex_access_token
                or config.codex_oauth_refresh_token
                or (manager and (manager.access_token or manager.refresh_token))
            )
        spec = provider_credential_spec(provider_id)
        return bool(
            spec is not None
            and (
                self.session.credentials.get(spec)
                or getattr(config, API_KEY_FIELDS[provider_id])
            )
        )

    def _catalog(self) -> list[dict[str, Any]]:
        config = self.session.config.model_copy()
        return [
            {
                "id": provider_id,
                "label": catalog_label(provider_id, config),
                "endpoint": catalog_endpoint(provider_id, config),
                "configured": self._configured(
                    provider_id, self._candidate_config(provider_id, config)
                ),
                "any_model": provider_id == CUSTOM_PROVIDER,
            }
            for provider_id in list_providers()
        ]

    def _candidate_config(
        self, provider_id: str, config: ConfigManager
    ) -> ConfigManager:
        """`config` with this session's current browser sign-in filled in."""
        config = config.model_copy()
        if provider_id == "codex" and config.codex_sign_in != CodexSignIn.PLAN:
            manager = self._codex_token_manager
            # Reuse live auth after a picker/turn refresh. Only bootstrap from
            # disk when this session has not acquired a Codex manager yet.
            state = (
                {
                    "CODEX_ACCESS_TOKEN": manager.access_token,
                    "CODEX_OAUTH_REFRESH_TOKEN": manager.refresh_token,
                    "CODEX_ACCOUNT_ID": manager.account_id,
                    "CODEX_TOKEN_EXPIRES_AT": (
                        str(manager.expires_at)
                        if manager.expires_at is not None
                        else None
                    ),
                }
                if manager is not None
                else saved_browser_state(config)
            )
            fields = {
                "CODEX_ACCESS_TOKEN": "codex_access_token",
                "CODEX_OAUTH_REFRESH_TOKEN": "codex_oauth_refresh_token",
                "CODEX_ACCOUNT_ID": "codex_account_id",
                "CODEX_TOKEN_EXPIRES_AT": "codex_token_expires_at",
            }
            config = config.model_copy(
                update={
                    field: state[key] for key, field in fields.items() if state.get(key)
                }
            )
        return config

    def _build_candidate(self, provider_id: str) -> BaseLLMProvider:
        # Candidate construction can run concurrently in executor threads. A
        # single session must adopt exactly one Codex auth manager: independent
        # managers would reuse stale refresh tokens after another request rotates.
        with self._candidate_lock:
            # Another sign-in can be chosen meanwhile, which replaces the session's
            # config. One read keeps the manager and the provider on the same one.
            config = self.session.config
            manager = None
            if provider_id == "codex":
                manager = self._session_manager(
                    CodexSignIn(config.codex_sign_in), config
                )
                if manager is not None:
                    self._keep_manager(manager)
            candidate = self._new_candidate(provider_id, config)
            if isinstance(candidate, CodexProvider):
                if manager is not None:
                    candidate.token_manager = manager
                elif candidate.token_manager is not None:
                    self._keep_manager(candidate.token_manager)
            return candidate

    def _new_candidate(
        self, provider_id: str, config: ConfigManager
    ) -> BaseLLMProvider:
        # Do not reload global config or mutate ProviderManager from a worker.
        # A timed-out worker may finish later, but only owns this candidate.
        config = self._candidate_config(provider_id, config)
        if not self._configured(provider_id, config):
            raise ProviderSelectionError(
                "This provider is not configured. Configure it on the server first."
            )
        candidate = create_provider_from_name(
            config, provider_id, self.session.credentials
        )
        if candidate is None:
            raise ProviderSelectionError("Unsupported provider selection.")
        return candidate

    def _list_models(
        self, candidate: BaseLLMProvider, *, allow_manual_entry: bool = False
    ) -> tuple[list[str], Optional[str]]:
        warning = None
        try:
            models = candidate.list_models()
        except ModelCatalogError as exc:
            if not allow_manual_entry or not accepts_any_model(candidate):
                raise ProviderSelectionError(str(exc)) from None
            models = [candidate.model]
            warning = str(exc)
        return self._checked_models(candidate, models), warning

    def _checked_models(
        self, candidate: BaseLLMProvider, models: list[str]
    ) -> list[str]:
        if not isinstance(models, list) or len(models) > MAX_MODEL_COUNT:
            raise ProviderSelectionError("The provider returned an invalid model list.")
        if catalog_exposes_credential(models, candidate.api_key):
            raise ProviderSelectionError("The provider returned an invalid model list.")
        result = list(
            dict.fromkeys(model for model in models if self._valid_model_id(model))
        )
        if not result:
            raise ProviderSelectionError(
                "No selectable models were returned. Check the provider and retry."
            )
        return result

    def _load_models(
        self, provider_id: str
    ) -> tuple[list[str], BaseLLMProvider, Optional[str]]:
        candidate = self._build_candidate(provider_id)
        models, warning = self._list_models(candidate, allow_manual_entry=True)
        return models, candidate, warning

    async def _models(self, request_id: str, provider_id: str) -> None:
        if provider_id == CUSTOM_PROVIDER:
            self._custom_catalog_request = request_id
            self._failed_custom_catalog = None
        models, candidate, warning = await asyncio.wait_for(
            run_provider_worker(self._load_models, provider_id),
            timeout=PROVIDER_REQUEST_TIMEOUT_SECONDS,
        )
        endpoint = provider_endpoint(candidate)
        if warning and request_id == self._custom_catalog_request:
            self._failed_custom_catalog = endpoint
        active = self.active()
        selected = candidate.model
        if (
            active is not None
            and active["provider"] == provider_id
            and active["endpoint"] == endpoint
            and self._valid_model_id(active["model"])
        ):
            selected = active["model"]
            if accepts_any_model(candidate) and selected not in models:
                models = self._checked_models(
                    candidate, [selected, *models[: MAX_MODEL_COUNT - 1]]
                )
        self._emit(
            "provider.models",
            {
                "request_id": request_id,
                "provider": provider_id,
                "models": models,
                "selected_model": selected if selected in models else models[0],
                **({"warning": warning} if warning else {}),
            },
        )

    def _validated_candidate(
        self, provider_id: str, model: str, failed_catalog: Optional[str]
    ) -> BaseLLMProvider:
        candidate = self._build_candidate(provider_id)
        if accepts_any_model(candidate):
            candidate.set_model(model)
        # Leave the full switch timeout for the model check after a catalog failure.
        if (
            failed_catalog is not None
            and accepts_any_model(candidate)
            and provider_endpoint(candidate) == failed_catalog
        ):
            models = self._checked_models(candidate, [model])
        else:
            models, _ = self._list_models(candidate, allow_manual_entry=True)
        if model not in models:
            raise ProviderSelectionError(
                "That model is unavailable. Refresh the model list and choose again."
            )
        candidate.set_model(model)
        if not candidate.validate_model():
            raise ProviderSelectionError(
                "Provider connection validation failed. Check its configuration and retry."
            )
        # Codex validation may choose a fallback after its catalog changes.
        # A picker must never silently activate a model the user did not select.
        if candidate.model != model:
            raise ProviderSelectionError(
                "That model is unavailable. Refresh the model list and choose again."
            )
        return candidate

    async def _prepare_switch(
        self, provider_id: str, model: str
    ) -> tuple[BaseLLMProvider, int, list[Message] | None]:
        candidate = await asyncio.wait_for(
            run_provider_worker(
                self._validated_candidate,
                provider_id,
                model,
                self._failed_custom_catalog,
            ),
            timeout=PROVIDER_REQUEST_TIMEOUT_SECONDS,
        )
        max_context, max_output = await asyncio.wait_for(
            self._candidate_limits(candidate), timeout=PROVIDER_REQUEST_TIMEOUT_SECONDS
        )
        try:
            history = await asyncio.wait_for(
                prepare_history(self.session, max_context, max_output),
                timeout=PROVIDER_HISTORY_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise ProviderSelectionError(
                "Conversation history preparation timed out. Your current provider "
                "is unchanged. Try a larger-context model or a new conversation."
            ) from exc
        except ProviderSelectionError:
            raise
        except Exception as exc:
            raise ProviderSelectionError(
                "Conversation history preparation failed. Your current provider "
                "is unchanged. Try a larger-context model or a new conversation."
            ) from exc
        return candidate, max_context, history

    async def _candidate_limits(
        self, candidate: BaseLLMProvider
    ) -> tuple[int, int | None]:
        max_context = (
            await candidate.get_max_context_tokens()
            or self.session.config.max_context_tokens
        )
        if type(max_context) is not int or max_context <= 0:
            raise ProviderSelectionError(
                "The provider returned an invalid context limit."
            )
        max_output = self.session.config.max_response_tokens
        if max_output is None:
            max_output = await candidate.get_max_output_tokens()
        if max_output is not None and (type(max_output) is not int or max_output <= 0):
            raise ProviderSelectionError(
                "The provider returned an invalid output limit."
            )
        return max_context, max_output

    async def _switch(
        self,
        request_id: str,
        provider_id: str,
        model: str,
        *,
        message_pending: bool,
    ) -> None:
        session = self.session
        if self.switching or message_pending or session._lock.locked():
            raise ProviderSelectionError("Wait for the current request to finish.")
        if session.agent_supervisor.active():
            raise ProviderSelectionError(
                "Wait for running agents to finish before switching."
            )
        prior_usage = session.token_tracker.snapshot()
        self.switching = True
        try:
            async with session._lock:
                candidate, max_context, history = await self._prepare_switch(
                    provider_id, model
                )
                if session._closed:
                    return
                if session.agent_supervisor.active():
                    raise ProviderSelectionError(
                        "Wait for running agents to finish before switching."
                    )
                provider_info = candidate.get_model_info()
                # No await after this point: a turn cannot observe half a switch.
                if history is not None:
                    try:
                        session.engagement_store.override_engagement_messages(history)
                    except (OSError, TypeError, ValueError):
                        raise ProviderSelectionError(
                            "Could not save the conversation history. "
                            "Your current provider is unchanged."
                        ) from None
                    session.conversation_history[:] = history
                    session.token_tracker.invalidate_context()
                session._configure_compactor(max_context)
                session.provider_manager.set_provider(candidate)
                if provider_id == CUSTOM_PROVIDER:
                    self._failed_custom_catalog = None
                self._emit(
                    "provider.changed",
                    {
                        "request_id": request_id,
                        "active": {
                            "provider": provider_id,
                            "model": model,
                            **active_details(candidate),
                        },
                        "provider": provider_info,
                        "provider_ready": True,
                    },
                )
        finally:
            self.switching = False
            # Summarization can incur usage even when the switch fails.
            usage = session.token_tracker.snapshot()
            if not session._closed and usage != prior_usage:
                session.output.token_usage(None, usage)

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if not self.session._closed:
            self.session.bus.emit(event_type, payload)

    def _error(self, request_id: str, operation: str, detail: str) -> None:
        self._emit(
            "provider.selection_error",
            {"request_id": request_id, "operation": operation, "detail": detail},
        )
