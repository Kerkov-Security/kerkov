from typing import TYPE_CHECKING, Any, Mapping, Optional

from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.credentials import CredentialManager, get_credential_manager
from kerkov.core.logging.logger_factory import get_logger
from kerkov.providers import create_initial_provider, create_provider_from_name
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.routing import RoutingPolicy

if TYPE_CHECKING:
    from kerkov.providers.codex.daybreak import DaybreakChoice

logger = get_logger("ProviderManager")


class ProviderManager:

    def __init__(
        self,
        config: ConfigManager,
        credentials: Optional[CredentialManager] = None,
    ):
        self._config = config
        self._credentials = credentials or get_credential_manager()
        self._provider: Optional[BaseLLMProvider] = None
        self.agent_routing_enabled = config.agent_routing_enabled
        self._agent_routing_policy: Optional[RoutingPolicy] = None
        self._daybreak: Optional["DaybreakChoice"] = None

    def initialize_provider(self) -> None:
        logger.info(
            f"Initializing provider from config (provider={self._config.llm_provider})"
        )
        # Always refresh config so runtime auth state updates are picked up.
        self._config = get_config(reload=True)
        provider = create_initial_provider(self._config, self._credentials)
        if provider is None:
            self.clear_provider()
            return
        self.set_provider(provider)
        self.get_agent_routing_policy()
        logger.info(f"Provider initialized: {self._provider.__class__.__name__}")

    @property
    def provider(self) -> Optional[BaseLLMProvider]:
        return self._provider

    def set_provider(self, provider: BaseLLMProvider) -> None:
        """Install a provider supplied by an embedding runtime or test harness."""
        if self._provider is not None and self._provider is not provider:
            # Configured tiers belong to the provider selected when enabled.
            self.disable_agent_routing()
        self._provider = provider
        if self._daybreak is not None:
            self._apply_daybreak(self._daybreak)

    def set_daybreak(self, choice: "DaybreakChoice") -> None:
        """Set Daybreak for this session, including Codex providers selected later."""
        self._daybreak = choice
        self._apply_daybreak(choice)

    def _apply_daybreak(self, choice: "DaybreakChoice") -> None:
        from kerkov.providers.codex import CodexProvider

        if isinstance(self._provider, CodexProvider):
            self._provider.set_daybreak(choice)

    def clear_provider(self) -> None:
        """Return to provider-free setup mode."""

        self._provider = None
        self.disable_agent_routing()

    def switch_provider(self, provider_name: str) -> None:
        self.set_provider(self.build_provider(provider_name))

    def enable_agent_routing(self) -> RoutingPolicy:
        """Validate the configured tiers locally and enable future delegate routing.

        Remote model availability is handled by the provider at execution time.
        No request is made and the main conversation keeps its current model.
        """
        if self._provider is None:
            raise ValueError("Select a provider before enabling agent model routing.")
        policy = RoutingPolicy(
            small_model=self._config.agent_routing_small_model,
            medium_model=self._config.agent_routing_medium_model,
            large_model=self._config.agent_routing_large_model,
        )
        self._provider.fork(policy.small_model)
        self._provider.fork(policy.medium_model)
        self._provider.fork(policy.large_model)
        self._agent_routing_policy = policy
        self.agent_routing_enabled = True
        return policy

    def disable_agent_routing(self) -> None:
        """Restore manual selection for future agents; running forks are unchanged."""
        self.agent_routing_enabled = False
        self._agent_routing_policy = None

    def get_agent_routing_policy(self) -> Optional[RoutingPolicy]:
        """Return a validated policy, falling back to manual selection if invalid."""
        if not self.agent_routing_enabled:
            return None
        if self._agent_routing_policy is None:
            try:
                return self.enable_agent_routing()
            except ValueError as exc:
                self.disable_agent_routing()
                logger.warning(
                    "Agent model routing disabled: %s Using the selected "
                    "conversation model for future delegates.",
                    exc,
                )
                return None
        return self._agent_routing_policy

    def build_provider(
        self,
        provider_name: str,
        *,
        config_overrides: Optional[Mapping[str, Any]] = None,
    ) -> BaseLLMProvider:
        """Construct a provider without changing the currently active provider."""

        # Reload configuration before switching to pick up recent runtime state edits.
        self._config = get_config(reload=True)
        if config_overrides:
            self._config = self._config.model_copy(update=dict(config_overrides))
        provider = create_provider_from_name(
            self._config,
            provider_name,
            self._credentials,
        )
        if provider is None:
            logger.error(f"Unsupported provider: {provider_name}")
            raise ValueError(f"Unsupported provider: {provider_name}")
        return provider
