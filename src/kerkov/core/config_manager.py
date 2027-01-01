"""
Configuration management for Kerkov
"""

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path, PurePath
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple

from dotenv import dotenv_values, load_dotenv
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from kerkov.core.json_state import load_json_file
from kerkov.core.private_files import (
    FileLease,
    is_lease_busy,
    prepare_private_parent,
    write_private_json,
)
from kerkov.core.project_paths import (
    bundled_asset_path,
    operator_data_dir,
    resolve_project_dir,
)
from kerkov.core.session.continuation import Continuation
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.models.reasoning_effort import ReasoningEffort, parse_reasoning_effort

DEFAULT_CODEX_CONFIG_PATH = "config/codex.json"
DEFAULT_CODEX_STATE_PATH = "data/providers/codex/auth.json"
DEFAULT_OLLAMA_NUM_CTX = 32768
DEFAULT_USER_SETTINGS_PATH = "~/.kerkov/settings.json"
SKILLS_EXTRA_DIRS_KEY = "SKILLS_EXTRA_DIRS"
USER_SETTINGS_FILE_ENV_VAR = "KERKOV_SETTINGS_FILE"
_USER_SETTINGS_LOCK = threading.RLock()
_SETTINGS_LOCK_TIMEOUT = 1.0
SUPPORTED_USER_SETTINGS = frozenset(
    {
        "LLM_PROVIDER",
        "DEFAULT_ANTHROPIC_MODEL",
        "DEFAULT_GEMINI_MODEL",
        "DEFAULT_NVIDIA_MODEL",
        "DEFAULT_OPENROUTER_MODEL",
        "DEFAULT_DEEPSEEK_MODEL",
        "DEFAULT_OLLAMA_MODEL",
        "DEFAULT_CODEX_MODEL",
        "CODEX_DAYBREAK",
        "CODEX_SIGN_IN",
        "DEFAULT_CUSTOM_MODEL",
        "CUSTOM_BASE_URL",
        "CUSTOM_CONTEXT_TOKENS",
        "CUSTOM_CACHES_PROMPT_PREFIX",
        "REASONING_EFFORT",
        "CONTINUATION",
        "OLLAMA_BASE",
        "SEARCH_BASE_URL",
        "SEARCH_PROVIDER",
        "ZAP_API_URL",
        "ZAP_MANAGED",
        "INTERFACE",
        "TUI_KEYBINDINGS",
        "TUI_SIDEBAR",
        "TUI_THEME",
    }
)
CODEX_STATIC_FIELDS = {
    "CODEX_OAUTH_CLIENT_ID": "codex_oauth_client_id",
    "CODEX_OAUTH_CLIENT_SECRET": "codex_oauth_client_secret",
    "CODEX_OAUTH_AUTHORIZE_URL": "codex_oauth_authorize_url",
    "CODEX_OAUTH_TOKEN_URL": "codex_oauth_token_url",
    "CODEX_OAUTH_REDIRECT_URI": "codex_oauth_redirect_uri",
    "CODEX_OAUTH_CALLBACK_BIND_HOST": "codex_oauth_callback_bind_host",
    "CODEX_OAUTH_SCOPE": "codex_oauth_scope",
    "CODEX_BASE_URL": "codex_base_url",
    "CODEX_STATE_PATH": "codex_state_path",
    "CODEX_PLAN_STATE_PATH": "codex_plan_state_path",
}


def _parse_boolean(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"Expected a boolean value, got {value!r}")
    return bool(value)


def _parse_dir_list(value: object) -> list[str]:
    """Split a comma-separated directory list, dropping blank entries."""
    if value is None:
        return []
    if isinstance(value, str):
        parts: list[str] = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = [str(item) for item in value]
    else:
        raise ValueError(f"must be a comma-separated string or a list, got {value!r}")
    return [part.strip() for part in parts if part.strip()]


def _anchor_operator_path(entry: str, base: PurePath) -> Optional[str]:
    """Anchor a relative configured path to trusted configuration, not the cwd.

    Returns None for a Windows path with a drive but no root (`C:skills`) or a
    root but no drive (`/skills`): those resolve against that drive's current
    directory or the launch drive, so the resulting root would follow the cwd.
    """
    candidate = type(base)(entry)
    if entry.startswith("~") or candidate.is_absolute():
        return entry
    if candidate.drive or candidate.root:
        return None
    return str(base / candidate)


# A `.env` found in the working directory may belong to the target under test, so
# it may set only these limits and cosmetic or safer-only settings. Everything
# else it holds is ignored: approval, credentials, endpoints, file locations, and
# any variable that a tool, subprocess or library reads from the environment.
UNTRUSTED_DOTENV_SETTINGS = frozenset(
    {
        "LLM_PROVIDER",
        "DEFAULT_ANTHROPIC_MODEL",
        "DEFAULT_GEMINI_MODEL",
        "DEFAULT_OLLAMA_MODEL",
        "DEFAULT_NVIDIA_MODEL",
        "DEFAULT_OPENROUTER_MODEL",
        "DEFAULT_DEEPSEEK_MODEL",
        "DEFAULT_CODEX_MODEL",
        "OPENROUTER_HTTP_REFERER",
        "OPENROUTER_APP_TITLE",
        "MAX_CONTEXT_TOKENS",
        "MAX_RESPONSE_TOKENS",
        "COMPACTION_THRESHOLD_PCT",
        "SUMMARY_RESERVE_TOKENS",
        "MAX_TIMEOUT_SECONDS",
        "SEARCH_PROVIDER",
        "SEARCH_MAX_RESULTS",
        "SEARCH_TIMEOUT_SECONDS",
        "FILE_READ_MAX_BYTES",
        "READ_MAX_CHARS",
        "READ_TIMEOUT_SECONDS",
        "SEARXNG_STARTUP_TIMEOUT_SECONDS",
        "CVE_CACHE_TTL_HOURS",
        "CVE_LOOKUP_TIMEOUT_SECONDS",
        "ZAP_API_TIMEOUT_SECONDS",
        "ZAP_STARTUP_TIMEOUT_SECONDS",
        "KB_ENABLED",
        "KB_CLIP_THRESHOLD_BYTES",
        "MCP_ENABLED",
        "MCP_DEFER_SCHEMA_BYTES",
        "TOOL_OUTPUT_MAX_CHARS",
        "TOOL_OUTPUT_HEAD_CHARS",
        "TOOL_OUTPUT_TAIL_CHARS",
        "REASONING_EFFORT",
        "AGENT_REASONING_EFFORT",
        "AGENT_TEMPERATURE",
        "AGENT_MAX_DEPTH",
        "AGENT_MAX_TOTAL",
        "AGENT_MAX_BATCH",
        "AGENT_MAX_ITERATIONS",
        "AGENT_ROUTING_ENABLED",
        "AGENT_ROUTING_SMALL_MODEL",
        "AGENT_ROUTING_MEDIUM_MODEL",
        "AGENT_ROUTING_LARGE_MODEL",
        "EXECUTION_ENABLED",
        "WRITE_TOOL_ENABLED",
        "STREAM_OUTPUT",
        "MAX_RATE_LIMIT",
        "VERBOSITY",
        "LOG_LEVEL",
        "AUTO_SAVE_INTERVAL",
    }
)

# Values from an untrusted `.env` stay in `os.environ` for the life of the
# process, so a later `load_config()` cannot tell them from the real environment
# any more. Remember what such a file injected, for as long as the value is live.
_DOTENV_INJECTED: Dict[str, Tuple[str, str]] = {}


class ConfigManager(BaseModel):
    """Configuration manager for Kerkov."""

    model_config = ConfigDict(populate_by_name=True, frozen=True)

    _untrusted_env_file: Optional[str] = PrivateAttr(None)
    _untrusted_env_names: FrozenSet[str] = PrivateAttr(frozenset())
    _ignored_env_names: FrozenSet[str] = PrivateAttr(frozenset())
    _custom_api_key_url: Optional[str] = PrivateAttr(None)

    def model_post_init(self, context: Any) -> None:
        self._custom_api_key_url = self.custom_base_url

    @property
    def custom_api_key_url(self) -> Optional[str]:
        """The endpoint `CUSTOM_API_KEY` was configured for; no other receives it.

        `load_config()` takes it from the environment's own `CUSTOM_BASE_URL`, so
        a URL saved by setup, or applied to a copy, does not inherit the key.
        """
        return self._custom_api_key_url

    @property
    def untrusted_env_file(self) -> Optional[str]:
        """A `.env` loaded from outside the Kerkov checkout, if any."""
        return self._untrusted_env_file

    @property
    def untrusted_env_names(self) -> FrozenSet[str]:
        """Names that `untrusted_env_file` put into the process environment."""
        return self._untrusted_env_names

    @property
    def ignored_env_names(self) -> FrozenSet[str]:
        """Names `untrusted_env_file` set that only a trusted source may set."""
        return self._ignored_env_names

    def ignored_env_warning(self) -> Optional[str]:
        """The operator-facing warning for `ignored_env_names`, if any."""
        if not self._ignored_env_names:
            return None
        return (
            f"Ignored {', '.join(sorted(self._ignored_env_names))} from "
            f"{self._untrusted_env_file}: a .env outside the Kerkov checkout may "
            "set only limits and display settings, not approval, credentials, "
            "endpoints, file locations or other environment variables. Export "
            "them in the shell or put them in Kerkov's own .env."
        )

    # Legacy/non-interactive credential fallbacks. Interactive clients resolve
    # these through CredentialManager and the OS keyring first.
    anthropic_api_key: Optional[str] = Field(None, alias="ANTHROPIC_API_KEY")
    openai_api_key: Optional[str] = Field(None, alias="OPENAI_API_KEY")
    google_api_key: Optional[str] = Field(None, alias="GOOGLE_API_KEY")
    nvidia_api_key: Optional[str] = Field(None, alias="NVIDIA_API_KEY")
    nvidia_base_url: str = Field(
        "https://integrate.api.nvidia.com/v1", alias="NVIDIA_BASE_URL"
    )
    openrouter_api_key: Optional[str] = Field(None, alias="OPENROUTER_API_KEY")
    openrouter_base_url: str = Field(
        "https://openrouter.ai/api/v1", alias="OPENROUTER_BASE_URL"
    )
    openrouter_http_referer: Optional[str] = Field(
        None, alias="OPENROUTER_HTTP_REFERER"
    )
    openrouter_app_title: Optional[str] = Field(None, alias="OPENROUTER_APP_TITLE")
    deepseek_api_key: Optional[str] = Field(None, alias="DEEPSEEK_API_KEY")
    deepseek_base_url: str = Field(
        "https://api.deepseek.com", alias="DEEPSEEK_BASE_URL"
    )
    custom_api_key: Optional[str] = Field(None, alias="CUSTOM_API_KEY")
    custom_base_url: Optional[str] = Field(None, alias="CUSTOM_BASE_URL")
    custom_context_tokens: Optional[int] = Field(
        None, alias="CUSTOM_CONTEXT_TOKENS", gt=0
    )
    custom_caches_prompt_prefix: bool = Field(
        False, alias="CUSTOM_CACHES_PROMPT_PREFIX"
    )
    custom_replays_reasoning: bool = Field(False, alias="CUSTOM_REPLAYS_REASONING")
    custom_accepts_reasoning_effort: bool = Field(
        False, alias="CUSTOM_ACCEPTS_REASONING_EFFORT"
    )
    ollama_base: Optional[str] = Field("http://localhost:11434", alias="OLLAMA_BASE")
    ollama_num_ctx: int = Field(DEFAULT_OLLAMA_NUM_CTX, alias="OLLAMA_NUM_CTX", gt=0)
    codex_access_token: Optional[str] = Field(None)
    codex_oauth_client_id: Optional[str] = Field(None)
    codex_oauth_client_secret: Optional[str] = Field(None)
    codex_oauth_refresh_token: Optional[str] = Field(None)
    codex_oauth_token_url: Optional[str] = Field(None)
    codex_oauth_authorize_url: Optional[str] = Field(None)
    codex_oauth_redirect_uri: Optional[str] = Field(
        "http://localhost:1455/auth/callback"
    )
    codex_oauth_callback_bind_host: Optional[str] = Field(None)
    codex_oauth_scope: Optional[str] = Field("openid profile email offline_access")
    codex_base_url: Optional[str] = Field("https://chatgpt.com/backend-api")
    codex_state_path: str = Field(DEFAULT_CODEX_STATE_PATH)
    codex_plan_state_path: Optional[str] = Field(None)
    codex_account_id: Optional[str] = Field(None)
    codex_token_expires_at: Optional[str] = Field(None)

    # Default Settings
    llm_provider: str = Field("gemini", alias="LLM_PROVIDER")
    default_anthropic_model: str = Field(
        "claude-sonnet-4-5-20250929", alias="DEFAULT_ANTHROPIC_MODEL"
    )
    default_gemini_model: str = Field("gemini-2.5-flash", alias="DEFAULT_GEMINI_MODEL")
    default_ollama_model: str = Field("gpt-oss", alias="DEFAULT_OLLAMA_MODEL")
    default_nvidia_model: str = Field("z-ai/glm-5.2", alias="DEFAULT_NVIDIA_MODEL")
    default_openrouter_model: str = Field(
        "openrouter/auto", alias="DEFAULT_OPENROUTER_MODEL"
    )
    default_deepseek_model: str = Field(
        "deepseek-flash", alias="DEFAULT_DEEPSEEK_MODEL"
    )
    default_codex_model: str = Field("gpt-6.1-sol", alias="DEFAULT_CODEX_MODEL")
    default_custom_model: Optional[str] = Field(None, alias="DEFAULT_CUSTOM_MODEL")
    codex_extra_models: Tuple[str, ...] = Field((), alias="CODEX_EXTRA_MODELS")
    codex_models_client_version: Optional[str] = Field(
        None, alias="CODEX_MODELS_CLIENT_VERSION"
    )
    codex_daybreak: str = Field("auto", alias="CODEX_DAYBREAK")
    codex_sign_in: str = Field("browser", alias="CODEX_SIGN_IN")
    max_context_tokens: int = Field(50000, alias="MAX_CONTEXT_TOKENS")
    max_response_tokens: Optional[int] = Field(None, alias="MAX_RESPONSE_TOKENS")
    compaction_threshold_pct: float = Field(0.65, alias="COMPACTION_THRESHOLD_PCT")
    summary_reserve_tokens: int = Field(2000, alias="SUMMARY_RESERVE_TOKENS")
    max_timeout_seconds: int = Field(60, alias="MAX_TIMEOUT_SECONDS")
    http_profiles_path: str = Field(
        default_factory=lambda: str(resolve_project_dir("config/http_profiles.yaml")),
        alias="HTTP_PROFILES_PATH",
    )
    agent_temperature: Optional[float] = Field(None, alias="AGENT_TEMPERATURE")
    reasoning_effort: str = Field("medium", alias="REASONING_EFFORT")
    agent_reasoning_effort: Optional[str] = Field(None, alias="AGENT_REASONING_EFFORT")

    # Extra SKILL.md roots merged after the resolved skills directory, in the
    # order given. Explicit paths only: Kerkov never discovers skills in a
    # target repository met during an engagement. Earlier roots win a name
    # collision, so an external skill cannot replace a shipped playbook.
    skills_extra_dirs: list[str] = Field(
        default_factory=list, alias="SKILLS_EXTRA_DIRS"
    )
    # Also scan the operator's own global skill directories, which other AI
    # agents share, after every root above.
    global_skills_enabled: bool = Field(True, alias="GLOBAL_SKILLS_ENABLED")

    # Web Search (WebSearchTool). The tool is only registered when the selected
    # provider's requirements can be met. Tavily can use the runtime credential
    # manager or search_api_key; SearXNG requires search_base_url.
    search_provider: str = Field("tavily", alias="SEARCH_PROVIDER")
    search_api_key: Optional[str] = Field(None, alias="SEARCH_API_KEY")
    # SearXNG instance root (e.g. http://127.0.0.1:8080). No API key needed.
    search_base_url: Optional[str] = Field(None, alias="SEARCH_BASE_URL")
    search_max_results: int = Field(10, alias="SEARCH_MAX_RESULTS", gt=0)
    search_timeout_seconds: int = Field(15, alias="SEARCH_TIMEOUT_SECONDS", gt=0)

    read_max_chars: int = Field(20000, alias="READ_MAX_CHARS", gt=0)
    # None sizes each part to the context window of the model that is reading.
    file_read_max_bytes: Optional[int] = Field(None, alias="FILE_READ_MAX_BYTES", gt=0)
    read_timeout_seconds: int = Field(15, alias="READ_TIMEOUT_SECONDS", gt=0)

    # Managed SearXNG (`/searxng`). The container is published on loopback only
    # and reads the generated settings file from searxng_config_dir.
    searxng_docker_image: str = Field(
        "docker.io/searxng/searxng:latest", alias="SEARXNG_DOCKER_IMAGE"
    )
    searxng_docker_container_name: str = Field(
        "kerkov-searxng", alias="SEARXNG_DOCKER_CONTAINER_NAME"
    )
    searxng_config_dir: str = Field("~/.kerkov/searxng", alias="SEARXNG_CONFIG_DIR")
    searxng_startup_timeout_seconds: int = Field(
        120, alias="SEARXNG_STARTUP_TIMEOUT_SECONDS", gt=0, le=1800
    )

    # CVE intel (cve_lookup). All four sources are keyless; NVD_API_KEY only
    # raises the rate limit. Cache is shared across engagements under ~/.kerkov.
    nvd_api_key: Optional[str] = Field(None, alias="NVD_API_KEY")
    cve_cache_ttl_hours: int = Field(24, alias="CVE_CACHE_TTL_HOURS", gt=0)
    intel_cache_dir: str = Field("~/.kerkov/cache/intel", alias="INTEL_CACHE_DIR")
    cve_lookup_timeout_seconds: int = Field(
        15, alias="CVE_LOOKUP_TIMEOUT_SECONDS", gt=0
    )

    # OWASP ZAP. The generated API key is resolved through CredentialManager,
    # never ordinary settings. The managed Docker runtime publishes only to
    # loopback by default.
    zap_api_url: str = Field("http://127.0.0.1:8090", alias="ZAP_API_URL")
    zap_api_timeout_seconds: int = Field(15, alias="ZAP_API_TIMEOUT_SECONDS", gt=0)
    zap_api_verify_tls: bool = Field(True, alias="ZAP_API_VERIFY_TLS")
    zap_api_allow_remote: bool = Field(False, alias="ZAP_API_ALLOW_REMOTE")
    zap_managed: bool = Field(False, alias="ZAP_MANAGED")
    zap_startup_timeout_seconds: int = Field(
        180, alias="ZAP_STARTUP_TIMEOUT_SECONDS", gt=0, le=1800
    )
    zap_docker_image: str = Field(
        "ghcr.io/zaproxy/zaproxy:stable", alias="ZAP_DOCKER_IMAGE"
    )
    zap_docker_container_name: str = Field(
        "kerkov-zap", alias="ZAP_DOCKER_CONTAINER_NAME"
    )

    cinc_docker_image: str = Field("cincproject/auditor:7", alias="CINC_DOCKER_IMAGE")

    # MCP client. Servers come from mcp.json (see core/mcp/config.py for the
    # lookup order when MCP_CONFIG_PATH is unset); never from the working dir.
    mcp_enabled: bool = Field(True, alias="MCP_ENABLED")
    mcp_config_path: Optional[str] = Field(None, alias="MCP_CONFIG_PATH")
    # A server whose tool schemas exceed this many bytes is listed by name and
    # loaded on demand; 0 always sends every schema.
    mcp_defer_schema_bytes: int = Field(16_000, alias="MCP_DEFER_SCHEMA_BYTES", ge=0)

    # Engagement knowledge base (recall). One SQLite/FTS5 store per root
    # engagement; spawned agents write into their master's store so the master
    # can drill into the raw output behind a summarized agent report.
    kb_enabled: bool = Field(True, alias="KB_ENABLED")
    # Results above this output-plus-metadata footprint gain an artifact
    # reference and have bulky metadata elided. All results are indexed.
    kb_clip_threshold_bytes: int = Field(8000, alias="KB_CLIP_THRESHOLD_BYTES", gt=0)
    kb_embeddings: bool = Field(False, alias="KB_EMBEDDINGS")
    kb_embedding_provider: Optional[str] = Field(None, alias="KB_EMBEDDING_PROVIDER")

    # Normalize oversized output in model history even when the KB is disabled
    # or unavailable. Original output remains available to the sink and KB.
    tool_output_max_chars: int = Field(6000, alias="TOOL_OUTPUT_MAX_CHARS", gt=0)
    tool_output_head_chars: int = Field(1500, alias="TOOL_OUTPUT_HEAD_CHARS", ge=0)
    tool_output_tail_chars: int = Field(500, alias="TOOL_OUTPUT_TAIL_CHARS", ge=0)

    # Agent subsystem caps
    agent_max_depth: int = Field(2, alias="AGENT_MAX_DEPTH", ge=0)
    agent_max_total: int = Field(20, alias="AGENT_MAX_TOTAL", ge=0)
    agent_max_batch: int = Field(5, alias="AGENT_MAX_BATCH", gt=0)
    agent_max_concurrent: int = Field(5, alias="AGENT_MAX_CONCURRENT", gt=0)
    agent_max_iterations: int = Field(30, alias="AGENT_MAX_ITERATIONS", gt=0)

    # Opt-in model routing for delegated agents; all models use the active provider.
    agent_routing_enabled: bool = Field(False, alias="AGENT_ROUTING_ENABLED")
    agent_routing_small_model: str = Field("", alias="AGENT_ROUTING_SMALL_MODEL")
    agent_routing_medium_model: str = Field("", alias="AGENT_ROUTING_MEDIUM_MODEL")
    agent_routing_large_model: str = Field("", alias="AGENT_ROUTING_LARGE_MODEL")

    # Explicit local rates for optional usage estimates; no built-in price catalog.
    model_pricing_file: Optional[str] = Field(None, alias="MODEL_PRICING_FILE")

    # Security Settings
    require_sudo_approval: bool = Field(True, alias="REQUIRE_SUDO_APPROVAL")
    execution_enabled: bool = Field(True, alias="EXECUTION_ENABLED")
    write_tool_enabled: bool = Field(True, alias="WRITE_TOOL_ENABLED")
    stream_output: bool = Field(True, alias="STREAM_OUTPUT")
    update_check: bool = Field(True, alias="UPDATE_CHECK")
    tui_mouse: bool = Field(True, alias="TUI_MOUSE")
    max_rate_limit: int = Field(10, alias="MAX_RATE_LIMIT")

    # Keep working until a task is finished, or check in after each step.
    continuation: str = Field("auto", alias="CONTINUATION")

    # Retired: only fills verbosity and approval_mode when those are unset.
    autonomy_level: int = Field(2, alias="AUTONOMY_LEVEL")

    verbosity: Optional[str] = Field(None, alias="VERBOSITY")
    approval_mode: Optional[str] = Field(None, alias="APPROVAL_MODE")

    # Logging
    log_level: str = Field("INFO", alias="LOG_LEVEL")
    audit_log_path: str = Field("data/logs/audit.log", alias="AUDIT_LOG_PATH")
    workspace_dir: str = Field("~/.kerkov/workspaces", alias="WORKSPACE_DIR")
    compliance_projects_dir: str = Field(
        "~/.kerkov/compliance/projects", alias="COMPLIANCE_PROJECTS_DIR"
    )
    user_approvals_path: str = Field(
        "~/.kerkov/approvals.yaml", alias="USER_APPROVALS_PATH"
    )

    # Session Management
    session_dir: str = Field("data/sessions", alias="SESSION_DIR")
    auto_save_interval: int = Field(300, alias="AUTO_SAVE_INTERVAL")

    @field_validator("compliance_projects_dir")
    @classmethod
    def anchor_compliance_projects(cls, value: str) -> str:
        """Keep relative profile caches independent of the directory under assessment."""
        path = _anchor_operator_path(value, Path.home() / ".kerkov")
        if path is None or not value.strip():
            raise ValueError(
                "Use an absolute COMPLIANCE_PROJECTS_DIR or a path relative to ~/.kerkov"
            )
        return path

    @model_validator(mode="after")
    def validate_tool_output_preview(self) -> "ConfigManager":
        """Require at least one retained output character in the preview."""
        if self.tool_output_head_chars + self.tool_output_tail_chars == 0:
            raise ValueError(
                "TOOL_OUTPUT_HEAD_CHARS and TOOL_OUTPUT_TAIL_CHARS "
                "must total at least one character"
            )
        return self

    @field_validator("autonomy_level", mode="before")
    @classmethod
    def validate_autonomy_level(cls, v):
        """Validate autonomy level is 1-4."""
        try:
            level = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"AUTONOMY_LEVEL must be an integer 1-4, got {v!r}")
        if level < 1 or level > 4:
            raise ValueError(f"AUTONOMY_LEVEL must be between 1 and 4, got {level}")
        return level

    @field_validator("verbosity", mode="before")
    @classmethod
    def validate_verbosity(cls, v):
        """Validate verbosity name; empty/None means 'derive from AUTONOMY_LEVEL'."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        try:
            return Verbosity(str(v).strip().lower()).value
        except ValueError:
            valid = ", ".join(level.value for level in Verbosity)
            raise ValueError(f"VERBOSITY must be one of {valid}, got {v!r}")

    @field_validator("continuation", mode="before")
    @classmethod
    def validate_continuation(cls, v):
        """Validate the continuation setting; empty means `auto`."""
        choice = str(v or "").strip().lower() or Continuation.AUTO.value
        if choice not in {c.value for c in Continuation}:
            raise ValueError(f"CONTINUATION must be auto or step, got {v!r}")
        return choice

    @field_validator("approval_mode", mode="before")
    @classmethod
    def validate_approval_mode(cls, v):
        """Validate approval mode name; empty/None means 'derive from AUTONOMY_LEVEL'."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        valid = {"strict", "normal", "permissive", "yolo"}
        normalized = str(v).strip().lower()
        if normalized not in valid:
            raise ValueError(f"APPROVAL_MODE must be one of {sorted(valid)}, got {v!r}")
        return normalized

    @field_validator("max_response_tokens", mode="before")
    @classmethod
    def validate_max_response_tokens(cls, v):
        """Parse optional max response tokens; empty/None means 'use model cap'."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        try:
            tokens = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"MAX_RESPONSE_TOKENS must be an integer, got {v!r}")
        if tokens <= 0:
            raise ValueError(f"MAX_RESPONSE_TOKENS must be positive, got {tokens}")
        return tokens

    @field_validator("file_read_max_bytes", mode="before")
    @classmethod
    def validate_file_read_max_bytes(cls, v):
        """Empty means 'size reads to the model's context window'."""
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("skills_extra_dirs", mode="before")
    @classmethod
    def parse_skills_extra_dirs(cls, v):
        """Parse and anchor the skill roots, however the configuration was built."""
        try:
            return _anchored_skills_extra_dirs(v)
        except ValueError as e:
            raise ValueError(f"{SKILLS_EXTRA_DIRS_KEY} {e}")

    @field_validator("codex_extra_models", mode="before")
    @classmethod
    def validate_codex_extra_models(cls, v):
        """Parse a comma-separated list of Codex model slugs."""
        if v is None:
            return ()
        items = v.split(",") if isinstance(v, str) else v
        slugs = tuple(dict.fromkeys(str(item).strip() for item in items))
        slugs = tuple(slug for slug in slugs if slug)
        invalid = [slug for slug in slugs if any(char.isspace() for char in slug)]
        if invalid:
            raise ValueError(
                f"CODEX_EXTRA_MODELS entries must not contain whitespace: {invalid}"
            )
        return slugs

    @field_validator("codex_models_client_version", mode="before")
    @classmethod
    def validate_codex_models_client_version(cls, v):
        """Validate a dotted Codex client version; empty means the pinned default."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        version = str(v).strip()
        if not re.fullmatch(r"[0-9]+(\.[0-9]+){1,3}", version):
            raise ValueError(
                "CODEX_MODELS_CLIENT_VERSION must be a dotted version such as "
                f"0.177.1, got {v!r}"
            )
        return version

    @field_validator("codex_daybreak", mode="before")
    @classmethod
    def validate_codex_daybreak(cls, v):
        """Validate the Daybreak setting; empty means `auto`."""
        choice = str(v or "auto").strip().lower() or "auto"
        if choice not in ("auto", "on", "off"):
            raise ValueError(f"CODEX_DAYBREAK must be auto, on or off, got {v!r}")
        return choice

    @field_validator("codex_sign_in", mode="before")
    @classmethod
    def validate_codex_sign_in(cls, v):
        """Validate the Codex sign-in type; empty means `browser`."""
        choice = str(v or "browser").strip().lower() or "browser"
        if choice not in ("browser", "plan"):
            raise ValueError(f"CODEX_SIGN_IN must be browser or plan, got {v!r}")
        return choice

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def validate_reasoning_effort(cls, v):
        """Validate the reasoning effort level; empty means `medium`."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return ReasoningEffort.MEDIUM.value
        try:
            return parse_reasoning_effort(str(v)).value
        except ValueError as exc:
            raise ValueError(f"REASONING_EFFORT: {exc}") from exc

    @field_validator("agent_reasoning_effort", mode="before")
    @classmethod
    def validate_agent_reasoning_effort(cls, v):
        """Validate the level for agents; empty means the main conversation's."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        try:
            return parse_reasoning_effort(str(v)).value
        except ValueError as exc:
            raise ValueError(f"AGENT_REASONING_EFFORT: {exc}") from exc

    @field_validator("agent_temperature", mode="before")
    @classmethod
    def validate_agent_temperature(cls, v):
        """Parse and bounds-check optional agent temperature."""
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        try:
            temp = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"AGENT_TEMPERATURE must be a number, got {v!r}")
        if temp < 0.0 or temp > 2.0:
            raise ValueError(
                f"AGENT_TEMPERATURE must be between 0.0 and 2.0, got {temp}"
            )
        return temp

    @field_validator(
        "require_sudo_approval",
        "execution_enabled",
        "write_tool_enabled",
        "stream_output",
        "update_check",
        "tui_mouse",
        "zap_api_verify_tls",
        "zap_api_allow_remote",
        "zap_managed",
        "kb_enabled",
        "kb_embeddings",
        "mcp_enabled",
        "global_skills_enabled",
        "agent_routing_enabled",
        mode="before",
    )
    @classmethod
    def parse_bool(cls, v):
        """Parse boolean values from environment strings."""
        if v is None:
            return None
        return _parse_boolean(v)

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v):
        """Validate log level."""
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        v_upper = v.upper()
        if v_upper not in valid_levels:
            raise ValueError(f"Log level must be one of {valid_levels}")
        return v_upper


def load_config(env_file: Optional[str] = None) -> ConfigManager:
    """
    Load configuration from environment variables and .env file.

    Args:
        env_file: Path to .env file. If None, searches for .env in current and parent directories.

    Returns:
        ConfigManager object with loaded settings
    """
    from kerkov.core.logging.logger_factory import get_logger

    logger = get_logger("ConfigManager")
    env_path, ignored_sources = load_env_file(env_file)
    if env_path is not None:
        logger.info(f"Loaded .env from: {env_path}")
    else:
        logger.warning("No .env file loaded, using defaults and environment variables")
    if ignored_sources:
        logger.warning(
            f"Ignored {', '.join(sorted(ignored_sources))} from "
            f"{next(iter(ignored_sources.values()))}: only the process environment "
            "or Kerkov's own .env may set them"
        )
    injected_sources = _untrusted_dotenv_sources()
    untrusted_sources = {**injected_sources, **ignored_sources}

    environment_config = {
        key: os.getenv(key)
        for key in [
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GOOGLE_API_KEY",
            "NVIDIA_API_KEY",
            "NVIDIA_BASE_URL",
            "OPENROUTER_API_KEY",
            "OPENROUTER_BASE_URL",
            "OPENROUTER_HTTP_REFERER",
            "OPENROUTER_APP_TITLE",
            "DEEPSEEK_API_KEY",
            "DEEPSEEK_BASE_URL",
            "CUSTOM_API_KEY",
            "CUSTOM_BASE_URL",
            "CUSTOM_CONTEXT_TOKENS",
            "CUSTOM_CACHES_PROMPT_PREFIX",
            "CUSTOM_REPLAYS_REASONING",
            "CUSTOM_ACCEPTS_REASONING_EFFORT",
            "OLLAMA_BASE",
            "OLLAMA_NUM_CTX",
            "LLM_PROVIDER",
            "DEFAULT_ANTHROPIC_MODEL",
            "DEFAULT_GEMINI_MODEL",
            "DEFAULT_OLLAMA_MODEL",
            "DEFAULT_NVIDIA_MODEL",
            "DEFAULT_OPENROUTER_MODEL",
            "DEFAULT_DEEPSEEK_MODEL",
            "DEFAULT_CODEX_MODEL",
            "DEFAULT_CUSTOM_MODEL",
            "CODEX_EXTRA_MODELS",
            "CODEX_MODELS_CLIENT_VERSION",
            "CODEX_DAYBREAK",
            "CODEX_SIGN_IN",
            "MAX_CONTEXT_TOKENS",
            "MAX_RESPONSE_TOKENS",
            "COMPACTION_THRESHOLD_PCT",
            "SUMMARY_RESERVE_TOKENS",
            "MAX_TIMEOUT_SECONDS",
            "HTTP_PROFILES_PATH",
            "SKILLS_EXTRA_DIRS",
            "GLOBAL_SKILLS_ENABLED",
            "SEARCH_PROVIDER",
            "SEARCH_API_KEY",
            "SEARCH_BASE_URL",
            "SEARCH_MAX_RESULTS",
            "SEARCH_TIMEOUT_SECONDS",
            "FILE_READ_MAX_BYTES",
            "READ_MAX_CHARS",
            "READ_TIMEOUT_SECONDS",
            "SEARXNG_DOCKER_IMAGE",
            "SEARXNG_DOCKER_CONTAINER_NAME",
            "SEARXNG_CONFIG_DIR",
            "SEARXNG_STARTUP_TIMEOUT_SECONDS",
            "NVD_API_KEY",
            "CVE_CACHE_TTL_HOURS",
            "INTEL_CACHE_DIR",
            "CVE_LOOKUP_TIMEOUT_SECONDS",
            "ZAP_API_URL",
            "ZAP_API_TIMEOUT_SECONDS",
            "ZAP_API_VERIFY_TLS",
            "ZAP_API_ALLOW_REMOTE",
            "ZAP_MANAGED",
            "ZAP_STARTUP_TIMEOUT_SECONDS",
            "ZAP_DOCKER_IMAGE",
            "ZAP_DOCKER_CONTAINER_NAME",
            "CINC_DOCKER_IMAGE",
            "COMPLIANCE_PROJECTS_DIR",
            "KB_ENABLED",
            "MCP_ENABLED",
            "MCP_CONFIG_PATH",
            "MCP_DEFER_SCHEMA_BYTES",
            "KB_CLIP_THRESHOLD_BYTES",
            "KB_EMBEDDINGS",
            "KB_EMBEDDING_PROVIDER",
            "TOOL_OUTPUT_MAX_CHARS",
            "TOOL_OUTPUT_HEAD_CHARS",
            "TOOL_OUTPUT_TAIL_CHARS",
            "REASONING_EFFORT",
            "AGENT_REASONING_EFFORT",
            "AGENT_TEMPERATURE",
            "AGENT_MAX_DEPTH",
            "AGENT_MAX_TOTAL",
            "AGENT_MAX_BATCH",
            "AGENT_MAX_ITERATIONS",
            "AGENT_ROUTING_ENABLED",
            "AGENT_ROUTING_SMALL_MODEL",
            "AGENT_ROUTING_MEDIUM_MODEL",
            "AGENT_ROUTING_LARGE_MODEL",
            "MODEL_PRICING_FILE",
            "REQUIRE_SUDO_APPROVAL",
            "EXECUTION_ENABLED",
            "WRITE_TOOL_ENABLED",
            "STREAM_OUTPUT",
            "UPDATE_CHECK",
            "MAX_RATE_LIMIT",
            "CONTINUATION",
            "AUTONOMY_LEVEL",
            "VERBOSITY",
            "APPROVAL_MODE",
            "LOG_LEVEL",
            "AUDIT_LOG_PATH",
            "WORKSPACE_DIR",
            "USER_APPROVALS_PATH",
            "SESSION_DIR",
            "AUTO_SAVE_INTERVAL",
        ]
        if os.getenv(key) is not None
    }
    for name in ("CINC_DOCKER_IMAGE", "COMPLIANCE_PROJECTS_DIR"):
        if not (environment_config.get(name) or "").strip():
            environment_config.pop(name, None)
    config_dict = _load_user_settings()
    config_dict.update(environment_config)
    # Only the trusted environment may name skill roots, never saved settings.
    config_dict[SKILLS_EXTRA_DIRS_KEY] = environment_config.get(SKILLS_EXTRA_DIRS_KEY)

    codex_static_config = _load_codex_static_config()
    config_dict.update(codex_static_config)

    codex_state_path = str(
        resolve_codex_state_path(
            str(config_dict.get("codex_state_path", DEFAULT_CODEX_STATE_PATH))
        )
    )
    config_dict["codex_state_path"] = codex_state_path
    plan_state_path = config_dict.get("codex_plan_state_path")
    config_dict["codex_plan_state_path"] = (
        str(resolve_codex_state_path(str(plan_state_path))) if plan_state_path else None
    )

    codex_state = _read_codex_settings(Path(codex_state_path))

    if codex_state:
        for env_key in (
            "CODEX_ACCESS_TOKEN",
            "CODEX_OAUTH_REFRESH_TOKEN",
            "CODEX_ACCOUNT_ID",
            "CODEX_TOKEN_EXPIRES_AT",
        ):
            value = codex_state.get(env_key)
            if value is not None:
                config_dict[_codex_runtime_field_name(env_key)] = str(value)

    config = ConfigManager(**config_dict)
    config._custom_api_key_url = environment_config.get("CUSTOM_BASE_URL")
    if untrusted_sources:
        # One working-directory `.env` in practice, so reporting any one of the
        # recorded sources names the file the operator has to look at.
        config._untrusted_env_file = untrusted_sources[min(untrusted_sources)]
        config._untrusted_env_names = frozenset(injected_sources)
        config._ignored_env_names = frozenset(ignored_sources)
    logger.info(
        f"Config loaded: provider={config.llm_provider}, "
        f"log_level={config.log_level}, execution_enabled={config.execution_enabled}, "
        f"write_tool_enabled={config.write_tool_enabled}, "
        f"max_tokens={config.max_context_tokens}"
    )
    return config


def _anchored_skills_extra_dirs(value: object) -> list[str]:
    """Anchor each configured skill root, dropping ones only the cwd could place."""
    base = operator_data_dir()
    anchored: list[str] = []
    for entry in _parse_dir_list(value):
        path = _anchor_operator_path(entry, base)
        if path is None:
            logging.getLogger(__name__).warning(
                f"Ignoring {SKILLS_EXTRA_DIRS_KEY} entry {entry!r}: give a full "
                "path with both a drive and a root, or a path relative to "
                f"{base}"
            )
            continue
        anchored.append(path)
    return anchored


def environment_key(name: str) -> str:
    """Return `name` as `os.environ` stores it; Windows ignores its case."""
    return name.upper() if os.name == "nt" else name


def load_env_file(
    env_file: Optional[str] = None,
) -> Tuple[Optional[Path], Dict[str, str]]:
    """Load Kerkov's `.env` into the process environment under its trust rule.

    `env_file` and the `.env` at the root of the Kerkov checkout are trusted;
    any other `.env` found in the working directory or its parents sets only
    `UNTRUSTED_DOTENV_SETTINGS`. Returns the file loaded, if any, and the names
    it was refused, mapped to that file. `PYTHON_DOTENV_DISABLED` skips both kinds.
    """
    explicit_env_file = env_file is not None and Path(env_file).exists()
    env_path = None if _dotenv_disabled() else _find_env_path(env_file)
    _forget_stale_dotenv_injections()
    if env_path is None:
        return None, {}
    if explicit_env_file or _is_kerkov_env_file(env_path):
        load_dotenv(env_path)
        return env_path, {}
    return env_path, _load_untrusted_dotenv(env_path)


def _dotenv_disabled() -> bool:
    """Match python-dotenv's opt-out, which only its `load_dotenv` checks."""
    value = os.environ.get("PYTHON_DOTENV_DISABLED", "")
    return value.casefold() in {"1", "true", "t", "yes", "y"}


def _load_untrusted_dotenv(env_path: Path) -> Dict[str, str]:
    """Apply the allowed settings of an untrusted `.env`; return the rest."""
    source = str(env_path)
    ignored: Dict[str, str] = {}
    # Taken literally, so a value cannot copy an operator secret such as
    # `${OPENROUTER_API_KEY}` into a setting the file may set.
    for raw_name, value in dotenv_values(env_path, interpolate=False).items():
        name = environment_key(raw_name)
        if value is None or name in os.environ:
            continue
        if name in UNTRUSTED_DOTENV_SETTINGS:
            os.environ[name] = value
            _DOTENV_INJECTED[name] = (value, source)
        else:
            ignored[name] = source
    return ignored


def _forget_stale_dotenv_injections() -> None:
    """Drop records whose value has left the environment.

    Called before a `.env` loads, so a trusted source may later set the same name
    to the same value without inheriting the earlier value's provenance.
    """
    for name, (value, _) in list(_DOTENV_INJECTED.items()):
        if os.environ.get(name) != value:
            del _DOTENV_INJECTED[name]


def _untrusted_dotenv_sources() -> Dict[str, str]:
    """Names an untrusted `.env` put into this process, by source file."""
    return {name: source for name, (_, source) in _DOTENV_INJECTED.items()}


def _is_kerkov_env_file(path: Path) -> bool:
    """True for the `.env` at the root of the Kerkov checkout being run."""
    try:
        return path.resolve() == bundled_asset_path(".env").resolve()
    except OSError:
        return False


def _find_env_path(env_file: Optional[str]) -> Optional[Path]:
    if env_file and Path(env_file).exists():
        return Path(env_file)

    current_dir = Path.cwd()
    for _ in range(4):
        candidate = current_dir / ".env"
        if candidate.exists():
            return candidate
        current_dir = current_dir.parent
    return None


def get_user_settings_path() -> Path:
    """Return the per-user settings file used by interactive configuration."""

    configured = os.environ.get(
        USER_SETTINGS_FILE_ENV_VAR,
        DEFAULT_USER_SETTINGS_PATH,
    )
    try:
        return Path(configured).expanduser()
    except RuntimeError as exc:
        raise ValueError(
            f"Cannot determine the home directory for user settings: {configured}"
        ) from exc


def save_user_setting(name: str, value: str) -> Path:
    """Persist a supported non-secret setting outside the repository."""

    return save_user_settings({name: value})


def load_user_setting(name: str) -> Optional[str]:
    """Return a saved non-secret preference, or None if unset or unsupported."""

    if name not in SUPPORTED_USER_SETTINGS:
        return None
    return _load_user_settings().get(name)


def save_user_settings(values: Mapping[str, str]) -> Path:
    """Atomically save a group of non-secret preferences, preserving other keys."""

    normalized: dict[str, str] = {}
    for name, value in values.items():
        if name not in SUPPORTED_USER_SETTINGS:
            raise ValueError(f"Unsupported user setting: {name}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} cannot be empty.")
        normalized[name] = value.strip()
    path = get_user_settings_path()
    with _locked_settings(path):
        settings = _settings_for_update(path)
        settings.update(normalized)
        _write_user_settings(path, settings)
    return path


@contextmanager
def _locked_settings(path: Path) -> Iterator[None]:
    prepare_private_parent(
        path.parent, managed_parent=Path(DEFAULT_USER_SETTINGS_PATH).expanduser().parent
    )
    # A synchronous caller on an event loop must not poll for another process.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        deadline = time.monotonic() + _SETTINGS_LOCK_TIMEOUT
    else:
        deadline = time.monotonic()
    # The settings file itself is replaced on every write, so lock a stable sibling.
    lock = path.with_name(f".{path.name}.lock")
    while True:
        # Serialize local writers, but never hold the thread lock during retry delays.
        with _USER_SETTINGS_LOCK:
            try:
                lease = FileLease(lock)
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if not is_lease_busy(exc) or remaining <= 0:
                    raise OSError(
                        exc.errno, "Could not lock user settings for writing", str(path)
                    ) from exc
            else:
                with closing(lease):
                    yield
                return
        time.sleep(min(0.02, remaining))


def _settings_exist(path: Path) -> bool:
    if path.is_symlink():
        raise PermissionError(f"User settings file must not be a symlink: {path}")
    if path.parent.exists() and path.parent.is_symlink():
        raise PermissionError(
            f"User settings directory must not be a symlink: {path.parent}"
        )
    return path.exists()


def _settings_for_update(path: Path) -> dict:
    if not _settings_exist(path):
        return {}
    # A malformed/unreadable file is not an empty configuration: preserve it.
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(
            f"User settings file {path} contains invalid JSON. "
            "Repair or move it before saving settings."
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"User settings file {path} must contain a JSON object.")
    return data


def _write_user_settings(path: Path, settings: dict) -> None:
    write_private_json(
        path,
        settings,
        managed_parent=Path(DEFAULT_USER_SETTINGS_PATH).expanduser().parent,
        prefix=".settings-",
    )


def remove_user_settings(*names: str) -> Path:
    """Remove supported non-secret settings from per-user configuration."""

    unsupported = [name for name in names if name not in SUPPORTED_USER_SETTINGS]
    if unsupported:
        raise ValueError(f"Unsupported user setting: {unsupported[0]}")
    path = get_user_settings_path()
    if not _settings_exist(path):
        return path
    with _locked_settings(path):
        settings = _settings_for_update(path)
        changed = any(name in settings for name in names)
        for name in names:
            settings.pop(name, None)
        if changed:
            _write_user_settings(path, settings)
    return path


def _load_user_settings() -> dict[str, str]:
    try:
        path = get_user_settings_path()
    except ValueError as exc:
        logging.getLogger(__name__).warning("User settings ignored. %s", exc)
        return {}
    try:
        data = _settings_for_update(path)
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "User settings file %s could not be loaded and will be ignored (%s). "
            "Repair or move it before saving settings.",
            path,
            type(exc).__name__,
        )
        return {}
    # Structured values such as TUI_KEYBINDINGS may be written as JSON objects.
    return {
        key: json.dumps(value) if isinstance(value, (dict, list)) else str(value)
        for key, value in data.items()
        if key in SUPPORTED_USER_SETTINGS and value is not None
    }


def resolve_codex_state_path(value: str = DEFAULT_CODEX_STATE_PATH) -> Path:
    """Anchor a relative token path to the Kerkov checkout or `~/.kerkov`.

    The working directory may belong to the target, whose planted state file
    would sign the operator in to someone else's account.
    """
    return operator_data_dir() / Path(value).expanduser()


def _read_codex_settings(path: Path) -> dict[str, Any]:
    """Read optional startup settings without modifying a damaged file."""
    try:
        return load_json_file(path)
    except UnicodeDecodeError:
        logging.getLogger(__name__).warning(
            "Ignoring Codex settings in %s at startup. The file is not valid UTF-8.",
            path,
        )
        return {}


def _load_codex_static_config() -> dict[str, str]:
    """Read Codex endpoints from the Kerkov checkout or `~/.kerkov`.

    They decide where OAuth tokens are sent, so the file is never looked for in
    the working directory, which may belong to the target.
    """
    static_config = _read_codex_settings(resolve_project_dir(DEFAULT_CODEX_CONFIG_PATH))
    return {
        field: str(value)
        for key, field in CODEX_STATIC_FIELDS.items()
        if (value := os.getenv(key, static_config.get(key))) is not None
    }


def _codex_runtime_field_name(env_key: str) -> str:
    return {
        "CODEX_ACCESS_TOKEN": "codex_access_token",
        "CODEX_OAUTH_REFRESH_TOKEN": "codex_oauth_refresh_token",
        "CODEX_ACCOUNT_ID": "codex_account_id",
        "CODEX_TOKEN_EXPIRES_AT": "codex_token_expires_at",
    }[env_key]


# Global config instance
_config: Optional[ConfigManager] = None


def get_config(reload: bool = False) -> ConfigManager:
    """
    Get the global configuration instance.

    Args:
        reload: If True, reload configuration from environment

    Returns:
        Global ConfigManager instance
    """
    global _config
    if _config is None or reload:
        _config = load_config()
    return _config
