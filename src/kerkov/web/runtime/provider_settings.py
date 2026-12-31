"""Provider setup outside chat, with detached checks and guarded persistence."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, TypeVar
from urllib.parse import urlsplit

from kerkov.core.config_manager import (
    ConfigManager,
    _load_user_settings,
    save_user_settings,
)
from kerkov.core.credentials import (
    CredentialManager,
    CredentialSaveResult,
    MemorySecretStore,
    credential_storage_description,
)
from kerkov.core.custom_endpoint import (
    CUSTOM_PROVIDER,
    custom_endpoint_key,
    normalize_custom_base_url,
)
from kerkov.providers import create_provider_from_name
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.providers.codex.sign_in import (
    SIGN_IN_LABELS,
    CodexSignIn,
    startup_sign_in,
)
from kerkov.providers.labels import (
    PROVIDER_LABELS,
    configured_provider_id,
    provider_label,
)
from kerkov.providers.model_catalog import ModelCatalogError
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.providers.workers import run_provider_worker
from kerkov.web.runtime import providers as selection
from kerkov.web.runtime.providers import (
    API_KEY_FIELDS,
    ProviderSelectionError,
    WebProviders,
    accepts_any_model,
    catalog_exposes_credential,
    credential_spec,
)

MAX_API_KEY_CHARS = 4096
MAX_ENDPOINT_CHARS = 2048
MAX_CONTEXT_WINDOW = 100_000_000
MODEL_FIELDS = {name: f"default_{name}_model" for name in PROVIDER_LABELS}
_T = TypeVar("_T")


@dataclass(frozen=True)
class _ConnectionCheck:
    public: dict[str, Any]
    credential: Optional[str] = field(default=None, repr=False)
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _SetupInput:
    """Submitted setup: a secret, and non-secret values by config field name."""

    api_key: Optional[str] = field(default=None, repr=False)
    settings: dict[str, Any] = field(default_factory=dict)


def normalize_ollama_url(value: Any) -> str:
    """Accept an HTTP(S) endpoint with an optional reverse-proxy path prefix."""

    if not isinstance(value, str) or len(value) > MAX_ENDPOINT_CHARS:
        raise ProviderSelectionError("Enter a valid Ollama server URL.")
    value = value.strip()
    if any(ord(character) <= 32 or ord(character) == 127 for character in value):
        raise ProviderSelectionError("Enter a valid Ollama server URL.")
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError as exc:
        raise ProviderSelectionError("Enter a valid Ollama server URL.") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ProviderSelectionError("Ollama server URL must use http:// or https://.")
    if parsed.username is not None or parsed.password is not None:
        raise ProviderSelectionError("Ollama server URL must not contain credentials.")
    if parsed.query or parsed.fragment:
        raise ProviderSelectionError(
            "Ollama server URL must not contain a query or fragment."
        )
    return str(
        parsed._replace(
            scheme=parsed.scheme.lower(), path=parsed.path.rstrip("/")
        ).geturl()
    )


def _custom_settings(content: dict[str, Any]) -> dict[str, Any]:
    """Validate the custom endpoint form; the context window may be left out."""

    base_url = content.get("base_url")
    if not isinstance(base_url, str) or len(base_url) > MAX_ENDPOINT_CHARS:
        raise ProviderSelectionError("Enter a valid endpoint URL.")
    try:
        base_url = normalize_custom_base_url(base_url)
    except ValueError as exc:
        raise ProviderSelectionError(str(exc)) from exc
    model = content.get("model")
    if not WebProviders._valid_model_id(model):
        raise ProviderSelectionError("Enter a valid model ID.")
    context_tokens = content.get("context_tokens")
    if context_tokens is not None and (
        type(context_tokens) is not int or not 0 < context_tokens <= MAX_CONTEXT_WINDOW
    ):
        raise ProviderSelectionError(
            "Enter the context window as a whole number of tokens."
        )
    caches_prompt_prefix = content.get("caches_prompt_prefix", False)
    if type(caches_prompt_prefix) is not bool:
        raise ProviderSelectionError("Invalid prompt caching choice.")
    return {
        "custom_base_url": base_url,
        "default_custom_model": model,
        "custom_context_tokens": context_tokens,
        "custom_caches_prompt_prefix": caches_prompt_prefix,
    }


def _ollama_endpoint(value: Any) -> tuple[str, str, int, str]:
    """Compare equivalent endpoints, including their reverse-proxy path prefixes."""
    parsed = urlsplit(normalize_ollama_url(value))
    hostname = parsed.hostname
    assert hostname is not None  # The URL normalizer requires a hostname.
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    # urlsplit lowercases DNS/IPv6 hostnames while preserving IPv6 zone case.
    return parsed.scheme, hostname, port, parsed.path


def _with_sign_in(config: ConfigManager, sign_in: CodexSignIn) -> ConfigManager:
    return config.model_copy(update={"codex_sign_in": sign_in.value})


def _default_selection(
    provider_id: str, model: str, config: ConfigManager
) -> dict[str, str]:
    """The default to show; for Codex, labelled with the sign-in a restart uses."""
    default = {"provider": provider_id, "model": model}
    if provider_id == "codex":
        startup = config.model_copy(update={"codex_sign_in": startup_sign_in()})
        default["label"] = selection.catalog_label(provider_id, startup)
    return default


def _environment_warning(values: dict[str, str]) -> Optional[str]:
    for name, value in values.items():
        override = os.environ.get(name)
        if override is None:
            continue
        if name == "LLM_PROVIDER":
            override = configured_provider_id(override)
        if override != value:
            return (
                "Saved preferences are overridden by environment settings when Kerkov "
                "starts again. Update those settings to use this saved preference."
            )
    return None


def _add_warning(payload: dict[str, Any], warning: str) -> None:
    """Append a warning unless the payload already carries it."""
    existing = payload.get("warning", "")
    if warning not in existing:
        payload["warning"] = f"{existing} {warning}".strip()


class WebProviderSettings:
    def __init__(self, providers: WebProviders) -> None:
        self.providers = providers
        self.session = providers.session

    async def handle(
        self,
        operation: str,
        request_id: str,
        content: dict[str, Any],
        *,
        message_pending: bool,
    ) -> None:
        if operation == "settings":
            self._check_fields(content, {"type", "request_id"})
            payload = await self._worker(self._settings)
            self.providers._emit(
                "provider.settings", {"request_id": request_id, **payload}
            )
            return
        provider_id = content.get("provider")
        if not isinstance(provider_id, str) or provider_id not in PROVIDER_LABELS:
            raise ProviderSelectionError("Unsupported provider selection.")
        if operation == "default":
            self._check_fields(content, {"type", "request_id", "provider", "model"})
            model = content.get("model")
            if not self.providers._valid_model_id(model):
                raise ProviderSelectionError("Invalid model selection.")
            await self._mutate(
                operation,
                request_id,
                provider_id,
                _SetupInput(),
                True,
                model,
                message_pending,
            )
            return
        allowed = {"type", "request_id", "provider", "api_key", "base_url"}
        if provider_id == CUSTOM_PROVIDER:
            allowed |= {"model", "context_tokens", "caches_prompt_prefix"}
        if operation == "configure":
            allowed.add("persist")
            if provider_id == "codex" and "sign_in" in content:
                self._check_fields(
                    content, {"type", "request_id", "provider", "sign_in"}
                )
                await self._use_sign_in(request_id, content["sign_in"], message_pending)
                return
        self._check_fields(content, allowed)
        if provider_id == "codex" and operation == "configure":
            raise ProviderSelectionError(
                "Use Sign in with ChatGPT in Manage providers to connect Codex."
            )
        submitted = self._inputs(provider_id, content)
        persist = content.get("persist", True)
        if type(persist) is not bool:
            raise ProviderSelectionError("Invalid credential storage preference.")
        if operation == "test":
            result = await self._worker(
                self._check_connection, provider_id, submitted, None
            )
            self.providers._emit(
                "provider.tested",
                {"request_id": request_id, "provider": provider_id, **result.public},
            )
            return
        await self._mutate(
            operation,
            request_id,
            provider_id,
            submitted,
            persist,
            None,
            message_pending,
        )

    @staticmethod
    def _check_fields(content: dict[str, Any], allowed: set[str]) -> None:
        if set(content) - allowed:
            raise ProviderSelectionError("Unsupported provider settings field.")

    @staticmethod
    def _inputs(provider_id: str, content: dict[str, Any]) -> _SetupInput:
        api_key = content.get("api_key")
        if "api_key" in content:
            if provider_id not in API_KEY_FIELDS:
                raise ProviderSelectionError(
                    "This provider does not accept an API key."
                )
            if not isinstance(api_key, str) or len(api_key) > MAX_API_KEY_CHARS:
                raise ProviderSelectionError("Enter a valid API key.")
            api_key = api_key.strip() or None
            if api_key and any(
                ord(character) < 32 or ord(character) == 127 for character in api_key
            ):
                raise ProviderSelectionError("Enter a valid API key.")
        if provider_id == CUSTOM_PROVIDER:
            return _SetupInput(api_key, _custom_settings(content))
        if "base_url" not in content:
            return _SetupInput(api_key)
        if provider_id != "ollama":
            raise ProviderSelectionError(
                "Only Ollama and custom endpoints support editing the server URL."
            )
        return _SetupInput(
            api_key, {"ollama_base": normalize_ollama_url(content["base_url"])}
        )

    async def _use_sign_in(
        self, request_id: str, choice: Any, message_pending: bool
    ) -> None:
        """Return to a Codex sign-in that is still signed in."""
        if choice not in list(CodexSignIn):
            raise ProviderSelectionError("Unsupported Codex sign-in.")
        sign_in = CodexSignIn(choice)
        if self.providers.switching or self.session._lock.locked():
            raise ProviderSelectionError("Wait for the current request to finish.")
        self.guard_mutation(message_pending)
        self.providers.switching = True
        try:
            async with self.session._lock:
                if not await self._worker(self._signed_in_to_codex, sign_in):
                    raise ProviderSelectionError("Sign in first to use this sign-in.")
                payload = await self.providers.choose_sign_in(self, sign_in)
                self.providers._emit(
                    "provider.configured", {"request_id": request_id, **payload}
                )
        finally:
            self.providers.switching = False

    def _signed_in_to_codex(self, sign_in: CodexSignIn) -> bool:
        config = _with_sign_in(self.session.config, sign_in)
        return self.providers._configured(
            "codex", self.providers._candidate_config("codex", config)
        )

    async def _worker(self, function: Callable[..., _T], *args: Any) -> _T:
        return await asyncio.wait_for(
            run_provider_worker(function, *args),
            timeout=selection.PROVIDER_REQUEST_TIMEOUT_SECONDS,
        )

    def _settings(self) -> dict[str, Any]:
        config = self.session.config
        rows = []
        warning = None
        for provider_id in PROVIDER_LABELS:
            row: dict[str, Any] = {
                "id": provider_id,
                "label": selection.catalog_label(provider_id, config),
                "configured": self.providers._configured(
                    provider_id, self.providers._candidate_config(provider_id, config)
                ),
                "auth_kind": (
                    "local"
                    if provider_id == "ollama"
                    else (
                        "oauth"
                        if provider_id == "codex"
                        else (
                            "endpoint" if provider_id == CUSTOM_PROVIDER else "api_key"
                        )
                    )
                ),
            }
            if provider_id == "codex":
                row["sign_in"] = config.codex_sign_in
                row["signed_in"] = [
                    sign_in.value
                    for sign_in in CodexSignIn
                    if self._signed_in_to_codex(sign_in)
                ]
                row["sign_in_labels"] = {
                    sign_in.value: selection.catalog_label(
                        provider_id, _with_sign_in(config, sign_in)
                    )
                    for sign_in in CodexSignIn
                }
            if provider_id == CUSTOM_PROVIDER and config.custom_base_url:
                try:
                    row["base_url"] = normalize_custom_base_url(config.custom_base_url)
                except ValueError:
                    warning = "The configured custom endpoint URL is not usable. Enter a new URL to replace it."
                else:
                    row["model"] = config.default_custom_model
                    row["context_tokens"] = config.custom_context_tokens
                    row["caches_prompt_prefix"] = config.custom_caches_prompt_prefix
                    row["has_key"] = bool(self._credential(provider_id, config))
            if provider_id == "ollama" and config.ollama_base:
                try:
                    row["base_url"] = normalize_ollama_url(config.ollama_base)
                except ProviderSelectionError:
                    warning = "The configured Ollama URL cannot be displayed safely. Enter a new server URL to replace it."
            rows.append(row)
        # Report what a future startup will use, not this socket's old snapshot.
        saved = _load_user_settings()
        provider_id = configured_provider_id(
            os.environ.get(
                "LLM_PROVIDER",
                saved.get(
                    "LLM_PROVIDER", ConfigManager.model_fields["llm_provider"].default
                ),
            )
        )
        field = MODEL_FIELDS.get(provider_id)
        model = (
            os.environ.get(
                field.upper(),
                saved.get(field.upper(), ConfigManager.model_fields[field].default),
            )
            if field
            else ""
        )
        payload = {
            "providers": rows,
            "default": _default_selection(
                provider_id if provider_id in PROVIDER_LABELS else "",
                model if self.providers._valid_model_id(model) else "",
                config,
            ),
        }
        if warning:
            payload["warning"] = warning
        return payload

    def _credential(self, provider_id: str, config: ConfigManager) -> Optional[str]:
        if provider_id == CUSTOM_PROVIDER:
            return _custom_key(config, self.session.credentials)
        spec = credential_spec(provider_id, config)
        if spec is None:
            return None
        stored: Optional[str] = self.session.credentials.get(spec)
        return stored or getattr(config, API_KEY_FIELDS[provider_id])

    def _candidate(
        self, provider_id: str, submitted: _SetupInput
    ) -> tuple[BaseLLMProvider, Optional[str]]:
        value = None
        if provider_id == "codex":
            candidate = self.providers._build_candidate(provider_id)
        else:
            config = self.session.config.model_copy(update=submitted.settings)
            credentials = CredentialManager(
                environment={}, persistent_store=MemorySecretStore()
            )
            spec = credential_spec(provider_id, config)
            if spec is not None:
                value = submitted.api_key or self._credential(provider_id, config)
                if value:
                    credentials.set_session(spec, value)
                elif provider_id != CUSTOM_PROVIDER:
                    raise ProviderSelectionError(
                        "Enter an API key to configure this provider."
                    )
            if provider_id == "ollama":
                # Validate saved endpoints too; never pass a credential-bearing URL to an SDK.
                config = config.model_copy(
                    update={"ollama_base": normalize_ollama_url(config.ollama_base)}
                )
            created = create_provider_from_name(config, provider_id, credentials)
            if created is None:
                raise ProviderSelectionError("Unsupported provider selection.")
            candidate = created
        # SDK error bodies can echo credentials. This detached check has its own
        # logger so it cannot log those bodies or mute the active provider.
        candidate.logger = logging.Logger(
            "ProviderSettingsCheck", level=logging.CRITICAL + 1
        )
        return candidate, value

    def _check_connection(
        self,
        provider_id: str,
        submitted: _SetupInput,
        model: Optional[str],
    ) -> _ConnectionCheck:
        candidate, credential = self._candidate(provider_id, submitted)
        if model is not None and accepts_any_model(candidate):
            candidate.set_model(model)
        models, _ = self.providers._list_models(candidate)
        if model is not None and model not in models:
            raise ProviderSelectionError(
                "That model is unavailable. Refresh the model list and choose again."
            )
        selected = model or (
            candidate.model if candidate.model in models else models[0]
        )
        candidate.set_model(selected)
        if isinstance(candidate, OpenAICompatibleProvider) and accepts_any_model(
            candidate
        ):
            return self._check_custom_endpoint(candidate, models, credential, submitted)
        if not candidate.validate_model() or candidate.model != selected:
            raise ProviderSelectionError(
                "Provider connection validation failed. Check its configuration and retry."
            )
        # Never reflect an API error accidentally returned as a model identifier.
        if catalog_exposes_credential(models, credential):
            raise ProviderSelectionError("The provider returned an invalid model list.")
        return _ConnectionCheck(
            {"models": models, "selected_model": selected},
            credential,
            submitted.settings,
        )

    @staticmethod
    def _check_custom_endpoint(
        candidate: OpenAICompatibleProvider,
        models: list[str],
        credential: Optional[str],
        submitted: _SetupInput,
    ) -> _ConnectionCheck:
        """Prove the model answers and settle its context window."""
        try:
            candidate.check_model()
        except ModelCatalogError as exc:
            raise ProviderSelectionError(str(exc)) from None
        context_tokens = candidate.context_tokens or candidate.reported_context_tokens()
        if context_tokens is None:
            raise ProviderSelectionError(
                "The endpoint works but does not report the model's context window. "
                "Enter it in tokens."
            )
        candidate.context_tokens = context_tokens
        public: dict[str, Any] = {
            "models": models,
            "selected_model": candidate.model,
            "context_tokens": context_tokens,
        }
        if candidate.model_selection_notice:
            public["warning"] = candidate.model_selection_notice
        settings = dict(submitted.settings)
        if settings:
            settings["custom_context_tokens"] = context_tokens
        return _ConnectionCheck(public, credential, settings)

    def _check_default_connection(
        self,
        provider_id: str,
        submitted: _SetupInput,
        model: Optional[str],
    ) -> _ConnectionCheck:
        result = self._check_connection(provider_id, submitted, model)
        # Default preferences outlive this browser connection. Read the same
        # sources a new session will use, without trusting session/source labels
        # or implicitly persisting a temporary key or endpoint.
        spec = credential_spec(provider_id, self.session.config)
        if spec is not None:
            durable_credentials = self.session.credentials.new_session()
            durable = (
                _custom_key(self.session.config, durable_credentials)
                if provider_id == CUSTOM_PROVIDER
                else durable_credentials.get(spec)
            )
            matches = durable == result.credential
            if provider_id == CUSTOM_PROVIDER:
                matches = matches and self._custom_url_is_durable()
            else:
                matches = matches and bool(result.credential)
        elif provider_id == "ollama":
            durable_url = os.environ.get("OLLAMA_BASE")
            if durable_url is None:
                durable_url = _load_user_settings().get(
                    "OLLAMA_BASE", ConfigManager.model_fields["ollama_base"].default
                )
            try:
                matches = _ollama_endpoint(durable_url) == _ollama_endpoint(
                    self.session.config.ollama_base
                )
            except ProviderSelectionError:
                matches = False
        else:
            # Both Codex sign-ins save their tokens, but a new session may use
            # the other one.
            used = CodexSignIn(self.session.config.codex_sign_in)
            startup = startup_sign_in()
            if startup != used:
                raise ProviderSelectionError(
                    f"New sessions use Codex's {SIGN_IN_LABELS.get(startup, startup)}, "
                    f"not the {SIGN_IN_LABELS[used]} tested here. Choose the sign-in "
                    "again in Manage providers before saving a default. If "
                    "CODEX_SIGN_IN is set in the environment, update it first."
                )
            matches = True
        if not matches:
            raise ProviderSelectionError(
                "Use Save setup with Save for future sessions before saving a "
                "default. If an environment setting overrides the saved setup, "
                "update it first."
            )
        return result

    def _custom_url_is_durable(self) -> bool:
        durable = os.environ.get(
            "CUSTOM_BASE_URL", _load_user_settings().get("CUSTOM_BASE_URL", "")
        )
        try:
            return normalize_custom_base_url(durable) == normalize_custom_base_url(
                self.session.config.custom_base_url or ""
            )
        except ValueError:
            return False

    def guard_mutation(self, message_pending: bool = False) -> None:
        if message_pending or self.session.agent_supervisor.active():
            raise ProviderSelectionError(
                "Wait for the current request and running agents to finish."
            )

    async def _mutate(
        self,
        operation: str,
        request_id: str,
        provider_id: str,
        submitted: _SetupInput,
        persist: bool,
        model: Optional[str],
        message_pending: bool,
    ) -> None:
        if self.providers.switching or self.session._lock.locked():
            raise ProviderSelectionError("Wait for the current request to finish.")
        self.guard_mutation(message_pending)
        self.providers.switching = True
        try:
            async with self.session._lock:
                check = (
                    self._check_default_connection
                    if operation == "default"
                    else self._check_connection
                )
                result = await self._worker(check, provider_id, submitted, model)
                if self.session._closed:
                    return
                self.guard_mutation()
                # Validation workers never save anything. Settings and credential commits
                # drain before releasing this lock, even on disconnect.
                if operation == "default":
                    await self._save_default(request_id, provider_id, model)
                else:
                    await self._configure(
                        request_id, provider_id, submitted.api_key, persist, result
                    )
        finally:
            self.providers.switching = False

    async def commit_worker(self, function: Callable[[], _T]) -> _T:
        """Drain an admitted save without blocking other sockets.

        Cancellation cannot roll back an OS store write already in progress.
        Keep the session lock and worker capacity until it finishes, then
        propagate cancellation without publishing a success response.
        """
        task = asyncio.create_task(run_provider_worker(function))
        cancelled = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
            if cancelled:
                if not task.cancelled():
                    task.exception()  # Consume a failed commit before cancellation.
                raise asyncio.CancelledError
            return task.result()
        finally:
            # close() may have cleared the session while save() was in flight.
            if self.session._closed:
                self.session.credentials.clear_session()

    async def _configure(
        self,
        request_id: str,
        provider_id: str,
        api_key: Optional[str],
        persist: bool,
        result: _ConnectionCheck,
    ) -> None:
        payload = {"request_id": request_id, "provider": provider_id, **result.public}
        spec = credential_spec(
            provider_id, self.session.config.model_copy(update=result.settings)
        )
        credential = result.credential
        saved = None
        if spec is not None and credential:

            def commit_credential() -> Optional[CredentialSaveResult]:
                should_save = api_key is not None or (
                    persist and self.session.credentials.source(spec) == "session"
                )
                if not should_save or self.session._closed:
                    return None
                return self.session.credentials.save(spec, credential, persist=persist)

            saved = await self.commit_worker(commit_credential)
        if self.session._closed:
            return
        if saved is not None:
            payload["persisted"] = saved.persisted
            if saved.storage:
                payload["storage"] = credential_storage_description(saved.storage)
            warning = saved.warning
            if not warning and saved.persisted and spec is not None and credential:
                warning = _environment_warning({spec.env_var: credential})
            if warning:
                _add_warning(payload, warning)
        settings = result.settings
        if provider_id == "ollama" and not settings:
            settings = {
                "ollama_base": normalize_ollama_url(self.session.config.ollama_base)
            }
        if settings:
            await self._save_endpoint(payload, settings, persist)
        if provider_id == CUSTOM_PROVIDER:
            # Keys are per origin, so only the server knows whether this one has one.
            payload["has_key"] = bool(result.credential)
            payload["label"] = provider_label(provider_id, payload["base_url"])
        self.providers._emit("provider.configured", payload)

    async def _save_endpoint(
        self, payload: dict[str, Any], settings: dict[str, Any], persist: bool
    ) -> None:
        """Apply a checked server setup here, and save it if asked to."""
        payload["base_url"] = settings.get("ollama_base") or settings["custom_base_url"]
        key_is_temporary = payload.get("persisted") is False
        payload["persisted"] = False
        if persist:
            values = {
                name.upper(): str(value).lower() if type(value) is bool else str(value)
                for name, value in settings.items()
            }
            try:
                await self.commit_worker(lambda: save_user_settings(values))
            except Exception:
                _add_warning(
                    payload,
                    "The server URL could not be saved. It is available for this session only.",
                )
            else:
                payload["persisted"] = not key_is_temporary
                payload.setdefault("storage", "user settings")
                warning = _environment_warning(values)
                if warning:
                    _add_warning(payload, warning)
        if not self.session._closed:
            self.session.config = self.session.config.model_copy(update=settings)

    async def _save_default(
        self, request_id: str, provider_id: str, model: Optional[str]
    ) -> None:
        assert model is not None
        field = MODEL_FIELDS[provider_id]
        values = {"LLM_PROVIDER": provider_id, field.upper(): model}
        try:
            await self.commit_worker(lambda: save_user_settings(values))
        except Exception as exc:
            raise ProviderSelectionError(
                "The default could not be saved. Check the user settings file and retry."
            ) from exc
        if self.session._closed:
            return
        self.session.config = self.session.config.model_copy(
            update={"llm_provider": provider_id, field: model}
        )
        payload = {
            "request_id": request_id,
            "default": _default_selection(provider_id, model, self.session.config),
        }
        warning = _environment_warning(values)
        if warning:
            payload["warning"] = warning
        self.providers._emit("provider.default_saved", payload)


def _custom_key(config: ConfigManager, credentials: CredentialManager) -> Optional[str]:
    """The key `config`'s custom endpoint receives; never another origin's."""
    if not config.custom_base_url:
        return None
    try:
        return custom_endpoint_key(config.custom_base_url, config, credentials)
    except ValueError:
        return None
