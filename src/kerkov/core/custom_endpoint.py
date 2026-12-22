"""URL and credential rules for an operator-supplied OpenAI-compatible endpoint."""

import ipaddress
from typing import TYPE_CHECKING, Optional
from urllib.parse import SplitResult, urlsplit

from kerkov.core.credentials import CredentialManager, CredentialSpec

if TYPE_CHECKING:
    from kerkov.core.config_manager import ConfigManager

CUSTOM_PROVIDER = "custom"
CUSTOM_PROVIDER_ALIAS = "openai-compatible"
CUSTOM_API_KEY_ENV_VAR = "CUSTOM_API_KEY"


def is_custom_provider(name: str) -> bool:
    return name.strip().lower() in (CUSTOM_PROVIDER, CUSTOM_PROVIDER_ALIAS)


def normalize_custom_base_url(value: str) -> str:
    """Validate an API base URL; engagement data may cross plain HTTP only locally."""
    entered = value.strip()
    if not entered.isprintable() or any(character.isspace() for character in entered):
        raise ValueError("Enter a valid endpoint URL.")
    try:
        parsed = urlsplit(entered)
        parsed.port
    except ValueError as exc:
        raise ValueError("Enter a valid endpoint URL.") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("The endpoint URL must start with https:// or http://.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            "The endpoint URL must not contain credentials. Enter the API key separately."
        )
    if parsed.query or parsed.fragment:
        raise ValueError("The endpoint URL must not contain a query or fragment.")
    if scheme == "http" and not _is_loopback(parsed.hostname):
        raise ValueError(
            "The endpoint URL must use https:// unless the server is on this "
            "computer. Requests carry engagement data, including credentials."
        )
    return parsed._replace(scheme=scheme, path=parsed.path.rstrip("/")).geturl()


def endpoint_host(base_url: str) -> Optional[str]:
    """Return `host[:port]` for display, or None if the URL has no host."""
    try:
        parsed = urlsplit(base_url)
        return _host_with_port(parsed, parsed.port) if parsed.hostname else None
    except ValueError:
        return None


def endpoint_origin(base_url: str) -> str:
    """Return `scheme://host:port` with the default port made explicit."""
    parsed = urlsplit(normalize_custom_base_url(base_url))
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{_host_with_port(parsed, port)}"


def custom_credential_spec(base_url: str) -> CredentialSpec:
    """Key the stored secret by origin, so a new URL never receives an old key."""
    return CredentialSpec(
        key=f"provider.custom.{endpoint_origin(base_url)}",
        env_var=CUSTOM_API_KEY_ENV_VAR,
        label=f"API key for {endpoint_host(base_url)}",
    )


def custom_endpoint_key(
    base_url: str,
    config: "ConfigManager",
    credentials: Optional[CredentialManager],
) -> Optional[str]:
    """The key to send to `base_url`, or None if it has none.

    `CUSTOM_API_KEY` goes only to the origin of `config.custom_api_key_url`; any
    other origin receives a key entered or stored for it, or no key at all.
    """
    bound = environment_key_applies(base_url, config)
    if credentials is not None:
        key = credentials.get(custom_credential_spec(base_url), environment=bound)
        if key:
            return key
    return config.custom_api_key if bound else None


def environment_key_applies(base_url: str, config: "ConfigManager") -> bool:
    """Whether `CUSTOM_API_KEY` was configured for the origin of `base_url`."""
    return _same_origin(base_url, config.custom_api_key_url)


def _same_origin(base_url: str, other: Optional[str]) -> bool:
    if not other:
        return False
    try:
        return endpoint_origin(base_url) == endpoint_origin(other)
    except ValueError:
        return False


def _host_with_port(parsed: SplitResult, port: Optional[int]) -> str:
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
