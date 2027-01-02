"""
Pattern-based tool approval rules engine.

Rules are evaluated in order; first match wins, except that a deny from a
rules file outranks any allow saved from the approval prompt. If no rule
matches the caller decides what to do (typically: prompt the user).

Rule syntax in YAML:
  rules:
    - allow: exec({'command': 'ping *'})
    - deny:  exec({'command': 're:.*sudo.*'})

Only the fields listed in the rule dict need to match; extra params on the
actual call are ignored (partial match). Patterns are glob by default; prefix
a value with ``re:`` to use a regular expression instead. An unquoted value
(``None``, ``True``, ``30``) in an allow rule matches only that typed value.
"""

import ast
import fnmatch
import json
import os
import re
import tempfile
from importlib import resources
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Literal,
    Optional,
    Tuple,
)

import yaml
from pydantic import BaseModel, TypeAdapter, ValidationError

from kerkov.core.approval_scope import (
    exact_pattern,
    has_plain_authority,
    split_approval_url,
    split_navigation_url,
)
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.run_workspace import get_current_workspace, resolve_file_path
from kerkov.core.session.approval_mode_manager import ApprovalMode

if TYPE_CHECKING:  # importing kerkov.tools eagerly would pull in the whole suite
    from kerkov.tools.base_tool import BaseTool

logger = get_logger("ApprovalRules")

RuleAction = Literal["allow", "deny"]
_WRITE_APPEND_ADAPTER: TypeAdapter[Optional[bool]] = TypeAdapter(Optional[bool])

DEFAULT_APPROVALS_PATH = "config/approvals.yaml"
DEFAULT_APPROVALS_PACKAGE = "kerkov.config"
DEFAULT_APPROVALS_RESOURCE = "approvals.yaml"


def default_approvals_source(start_dir: Optional[Path] = None) -> Any:
    """Return the source-checkout approvals file, or the packaged default."""
    project_root = _find_project_root(start_dir or Path.cwd())
    if project_root is not None:
        repo_path = project_root / DEFAULT_APPROVALS_PATH
        if repo_path.exists():
            return repo_path
    return resources.files(DEFAULT_APPROVALS_PACKAGE).joinpath(
        DEFAULT_APPROVALS_RESOURCE
    )


def _find_project_root(start_dir: Path) -> Optional[Path]:
    current = start_dir.resolve()
    if current.is_file():
        current = current.parent

    for candidate in (current, *current.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return None


class ApprovalRule(BaseModel):
    """One rule; string params are patterns, other values are typed literals."""

    action: RuleAction
    tool: str
    params: Dict[str, Any]


def _parse_rule_string(rule_string: str) -> Tuple[str, Dict[str, Any]]:
    """Parse ``tool_name({'field': 'pattern', ...})`` into ``(tool_name, params)``."""
    rule_string = rule_string.strip()
    try:
        paren_index = rule_string.index("(")
    except ValueError:
        raise ValueError(f"Rule string missing opening paren: {rule_string!r}")

    tool_name = rule_string[:paren_index].strip()
    if not tool_name:
        raise ValueError(f"Rule string missing tool name: {rule_string!r}")

    dict_str = rule_string[paren_index + 1 :].rstrip(")")
    dict_str = dict_str.strip()
    if not dict_str:
        return tool_name, {}

    try:
        parsed = ast.literal_eval(dict_str)
    except (ValueError, SyntaxError) as exc:
        raise ValueError(
            f"Could not parse params dict in rule {rule_string!r}: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise ValueError(
            f"Expected dict in rule params, got {type(parsed).__name__}: {rule_string!r}"
        )

    return tool_name, parsed


def parse_rules(rules_data: List[Any]) -> List[ApprovalRule]:
    """Parse a list of ``{allow: ..., deny: ...}`` YAML entries into :class:`ApprovalRule` objects."""
    rules: List[ApprovalRule] = []
    for i, entry in enumerate(rules_data):
        if not isinstance(entry, dict):
            raise ValueError(
                f"Rule entry {i} must be a dict, got {type(entry).__name__}"
            )
        if "allow" in entry:
            tool, params = _parse_rule_string(entry["allow"])
            rules.append(ApprovalRule(action="allow", tool=tool, params=params))
        elif "deny" in entry:
            tool, params = _parse_rule_string(entry["deny"])
            rules.append(ApprovalRule(action="deny", tool=tool, params=params))
        else:
            raise ValueError(
                f"Rule entry {i} must have an 'allow' or 'deny' key: {entry!r}"
            )
    return rules


def _field_matches(pattern: str, value: Any, action: RuleAction) -> bool:
    """Match one field; globs in allow rules are always case-sensitive.

    `fnmatch.fnmatch` folds case on Windows, which would let an allow rule
    grant case variants of what the operator approved. Denies keep that
    folding: Windows paths and commands are case-insensitive, and a deny
    that missed `C:/SECRET` for `C:/secret` would fail open.
    """
    value_str = str(value)
    if pattern.startswith("re:"):
        return bool(re.search(pattern[3:], value_str))
    if action == "deny":
        return fnmatch.fnmatch(value_str, pattern)
    return fnmatch.fnmatchcase(value_str, pattern)


def _has_wildcard(pattern: str) -> bool:
    if pattern.startswith("re:"):
        return True
    unescaped = re.sub(r"\[[*?\[\]]\]", "", pattern)
    return any(character in unescaped for character in "*?[")


def _same_typed_value(expected: Any, value: Any) -> bool:
    """Compare as JSON, where `1`, `true`, `"1"` and `null` all differ."""
    try:
        return json.dumps(expected, sort_keys=True) == json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        return False


def _allow_types_match(pattern: Any, value: Any) -> bool:
    """Whether an allow rule's value may be compared with this argument at all.

    Text with no wildcard names one string, so it must not grant a null, number
    or boolean that merely prints the same: a `workdir` of None and a directory
    called "None" are different calls.
    """
    if not isinstance(pattern, str):
        return _same_typed_value(pattern, value)
    return isinstance(value, str) or _has_wildcard(pattern)


def _rule_matches(rule: ApprovalRule, tool_name: str, params: Dict[str, Any]) -> bool:
    if rule.tool != tool_name:
        return False
    for field, pattern in rule.params.items():
        if field not in params:
            return False
        value = params[field]
        # Denies keep comparing text, so a type mismatch cannot sidestep one.
        if rule.action == "allow":
            if not _allow_types_match(pattern, value):
                return False
            if not isinstance(pattern, str):
                continue
        candidates = [str(value)]
        try:
            if tool_name in {"read", "write"} and field == "file_path":
                target = resolve_file_path(str(value))
                candidates = [target.as_posix()]
                root = get_current_workspace() or Path.cwd()
                # Keep relative hand-written rules relative to the workspace.
                try:
                    candidates.append(Path(os.path.relpath(target, root)).as_posix())
                except ValueError:  # A different drive on Windows.
                    pass
            elif tool_name == "http" and field == "url":
                candidates = [split_approval_url(str(value)).geturl()]
            elif tool_name == "local_browser_navigate" and field == "url":
                # A hand-written rule may name a bare origin without its slash.
                candidates = [
                    split_navigation_url(str(value)).geturl(),
                    split_approval_url(str(value)).geturl(),
                ]
                # The normalized form hides a sign-in, or a host the browser
                # would read differently; neither was part of the saved grant.
                if rule.action == "allow" and not has_plain_authority(str(value)):
                    candidates = []
        except (OSError, RuntimeError, ValueError):
            candidates = []
        # Existing denies may refer to a symlink spelling or URL userinfo.
        if rule.action == "deny":
            candidates.append(str(value))
        if not any(
            _field_matches(str(pattern), candidate, rule.action)
            for candidate in candidates
        ):
            return False
    return True


def escape_display_controls(value: str) -> str:
    """Escape characters that can alter terminal or browser display layout."""
    return "".join(
        character if character.isprintable() else ascii(character)[1:-1]
        for character in value
    )


def split_write_content_lines(content: str) -> List[str]:
    """Split on LF only, preserving other controls for display escaping."""
    lines = content.split("\n")
    if not lines[-1]:
        lines.pop()
    return lines


def render_call_string(tool_name: str, params: Dict[str, Any]) -> str:
    """Render a stable tool call summary, omitting write payloads."""
    if tool_name == "write":
        file_path = str(params.get("file_path", "<unknown>"))
        display_path = escape_display_controls(file_path)
        file_type = Path(file_path).suffix.lstrip(".").lower() or "text"
        display_file_type = escape_display_controls(file_type)
        content = str(params.get("content", ""))
        line_count = len(split_write_content_lines(content))
        line_label = "line" if line_count == 1 else "lines"
        try:
            append = _WRITE_APPEND_ADAPTER.validate_python(params.get("append"))
            action = "append" if append else "write"
        except ValidationError:
            action = "write (invalid append)"
        return (
            f"{action} → {display_path} "
            f"({display_file_type}, {line_count} {line_label})"
        )

    sorted_params = {k: params[k] for k in sorted(params)}
    return f"{tool_name}({sorted_params!r})"


class AllowRuleChoice(BaseModel):
    """One selectable breadth for a saved allow rule, with its literal text."""

    label: str
    rule: ApprovalRule
    exact: bool

    @property
    def rule_string(self) -> str:
        return _format_rule_string(self.rule.tool, self.rule.params)


def with_param_defaults(
    tool: "BaseTool", params: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Return the call's params plus the default of every field it omitted.

    Sent values are kept as sent. Filling the rest makes an omitted field
    match a rule by the value the tool will actually run with, so an exact
    rule can pin it: `python run.py` approved with no `workdir` must not also
    match the same command in another directory. Returns None when the params
    fail validation, since the defaults are then unknown.
    """
    try:
        validated = tool.get_params_class().model_validate(params)
        dumped = validated.model_dump(mode="json")
    except (ValidationError, TypeError, ValueError):
        return None
    if not isinstance(dumped, dict):
        return None
    return {**tool.omitted_params(), **dumped, **params}


def exact_allow_rule(
    tool: "BaseTool", params: Dict[str, Any]
) -> Optional[ApprovalRule]:
    """Build an allow rule matching only this call, minus its volatile params.

    Omitted params are pinned to their defaults (see `with_param_defaults`), and
    non-string values keep their type. Returns None when the params fail
    validation, because a rule missing those defaults would allow other calls,
    or when a value has no literal form the rules file could be read back from,
    such as infinity.
    A tool may also substitute a value via ``exact_overrides`` — used for a
    parameter that identifies the call but carries a secret inside it.
    """
    scope = tool.approval_scope(params)
    if not scope.saveable or not scope.offers_exact:
        return None
    filled = with_param_defaults(tool, params)
    if filled is None:
        return None
    pinned = {
        k: scope.exact_overrides.get(k, exact_pattern(v))
        for k, v in filled.items()
        if k not in scope.volatile_params
    }
    try:
        json.dumps(pinned, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return ApprovalRule(action="allow", tool=tool.name, params=pinned)


def broad_allow_rule(
    tool: "BaseTool", params: Dict[str, Any]
) -> Optional[ApprovalRule]:
    """Build the widest allow rule the tool offers for this call, or None."""
    scope = tool.approval_scope(params)
    broad_params = scope.broad_params
    if not scope.saveable or broad_params is None:
        return None
    return ApprovalRule(action="allow", tool=tool.name, params=broad_params)


def allow_rule_choices(
    tool: "BaseTool", params: Dict[str, Any]
) -> List[AllowRuleChoice]:
    """Return the saveable allow rules for a call, broadest first.

    The exact rule is last when the tool offers one; invalid targets or params
    offer no saved rules. The broad rule is dropped when it would read as the
    same grant.
    """
    choices: List[AllowRuleChoice] = []
    exact = exact_allow_rule(tool, params)
    broad = broad_allow_rule(tool, params)
    if exact is None:
        if (
            broad is None
            or tool.approval_scope(params).offers_exact
            or with_param_defaults(tool, params) is None
        ):
            return choices
        return [_broad_choice(tool, broad)]

    # Compare what the call sent: a broad rule that differs from the exact one
    # only by the defaults the exact one pins would read as the same grant. The
    # whole tool never does, unless the exact rule pins nothing either.
    sent = {k: v for k, v in exact.params.items() if k in params}
    if broad is not None and broad.params != (sent or exact.params):
        choices.append(_broad_choice(tool, broad))

    # A rule that pins nothing is the whole tool; say so.
    label = "this exact call" if exact.params else f"any {tool.name} call"
    choices.append(AllowRuleChoice(label=label, rule=exact, exact=True))
    return choices


def _broad_choice(tool: "BaseTool", rule: ApprovalRule) -> AllowRuleChoice:
    matching = "matching " if rule.params else ""
    return AllowRuleChoice(
        label=f"any {matching}{tool.name} call", rule=rule, exact=False
    )


class ApprovalRulesEngine:
    """Evaluates an ordered allow/deny rule list against tool calls.

    Evaluation order (first match wins), after any matching file-tier deny:
      1. workspace rules – per-engagement rules; highest priority
      2. session rules   – approved interactively this run (no active workspace)
      3. file rules      – user-level then project-level, merged in priority order
    """

    def __init__(self, file_rules: Optional[List[ApprovalRule]] = None) -> None:
        self._file_rules: List[ApprovalRule] = file_rules or []
        self._session_rules: List[ApprovalRule] = []
        self._workspace_rules: List[ApprovalRule] = []

    @classmethod
    def from_file(cls, path: Any) -> "ApprovalRulesEngine":
        """Load rules from a YAML file; returns an empty engine if the file is absent."""
        if not _approval_source_exists(path):
            logger.debug(f"Approvals file not found at {path}; no file rules loaded")
            return cls()
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
        except yaml.YAMLError as exc:
            raise ValueError(f"Malformed YAML in {path}: {exc}") from exc

        rules = parse_rules(data.get("rules", []))
        logger.info(f"Loaded {len(rules)} approval rule(s) from {path}")
        return cls(file_rules=rules)

    @classmethod
    def from_files(cls, *paths: Any) -> "ApprovalRulesEngine":
        """Load and merge rules from multiple files in priority order.

        Rules from earlier paths take precedence over later ones (first-match-wins).
        Missing files are silently skipped.
        """
        merged: List[ApprovalRule] = []
        for path in paths:
            if not _approval_source_exists(path):
                logger.debug(f"Approvals file not found at {path}; skipping")
                continue
            try:
                with path.open("r", encoding="utf-8") as fh:
                    data = yaml.safe_load(fh) or {}
            except yaml.YAMLError as exc:
                raise ValueError(f"Malformed YAML in {path}: {exc}") from exc
            rules = parse_rules(data.get("rules", []))
            logger.info(f"Loaded {len(rules)} approval rule(s) from {path}")
            merged.extend(rules)
        return cls(file_rules=merged)

    def add_session_rule(self, rule: ApprovalRule) -> None:
        """Prepend a rule active only for the current session."""
        self._session_rules.insert(0, rule)

    def clear_session_rules(self) -> None:
        """Remove all session-scoped rules."""
        self._session_rules.clear()

    @property
    def file_rules(self) -> List[ApprovalRule]:
        """Return a defensive copy of the configured file-backed rules."""

        return list(self._file_rules)

    def set_workspace_rules(self, rules: List[ApprovalRule]) -> None:
        """Replace the workspace-tier rules."""
        self._workspace_rules = list(rules)

    def add_workspace_rule(self, rule: ApprovalRule) -> None:
        """Prepend a rule to the workspace tier (also used for interactive approvals when a workspace is active)."""
        self._workspace_rules.insert(0, rule)

    def evaluate_call(
        self, tool: "BaseTool", params: Dict[str, Any]
    ) -> Optional[RuleAction]:
        """Evaluate a call with omitted params filled in by their defaults.

        A call that fails validation is evaluated as sent; it will not run.
        A deny for any call this one implies denies it; an allow does not carry over.
        """
        for implied in tool.implied_calls(params):
            if self._evaluate_filled(tool, implied) == "deny":
                return "deny"
        return self._evaluate_filled(tool, params)

    def _evaluate_filled(
        self, tool: "BaseTool", params: Dict[str, Any]
    ) -> Optional[RuleAction]:
        filled = with_param_defaults(tool, params)
        return self.evaluate(tool.name, params if filled is None else filled)

    def evaluate(self, tool_name: str, params: Dict[str, Any]) -> Optional[RuleAction]:
        """Return ``'allow'``, ``'deny'``, or ``None`` (no match — caller should prompt).

        A file-tier deny is a floor under the interactive tiers: tier order alone
        would let a rule saved from the approval prompt retire the shipped denies
        for ``rm -rf``, ``sudo`` and ``mkfs``, which is the one grant a keystroke
        must not be able to make. Files keep their own precedence among
        themselves, so a hand-written user rule can still override a project
        deny — that is a deliberate edit, not a keystroke.
        """
        file_verdict = self._first_match(self._file_rules, tool_name, params)
        if file_verdict == "deny":
            return "deny"

        saved_verdict = self._first_match(
            self._workspace_rules + self._session_rules, tool_name, params
        )
        return saved_verdict if saved_verdict is not None else file_verdict

    @staticmethod
    def _first_match(
        rules: List[ApprovalRule], tool_name: str, params: Dict[str, Any]
    ) -> Optional[RuleAction]:
        for rule in rules:
            if _rule_matches(rule, tool_name, params):
                # Names only: the values can hold secrets.
                logger.debug(
                    f"Rule matched: {rule.action} {rule.tool} for a call with "
                    f"{sorted(params)}"
                )
                return rule.action
        return None


def permitted_without_prompt(
    engine: ApprovalRulesEngine,
    mode: ApprovalMode,
    tool: "BaseTool",
    params: Dict[str, Any],
) -> bool:
    """Whether the rules and mode approve a call with nobody asked."""
    if mode == ApprovalMode.YOLO:
        return True
    if mode == ApprovalMode.STRICT or tool.prompts_every_call:
        return False
    verdict = engine.evaluate_call(tool, params)
    return verdict == "allow" or (verdict is None and mode == ApprovalMode.PERMISSIVE)


def denied_by_rules(
    engine: ApprovalRulesEngine,
    mode: ApprovalMode,
    tool_name: str,
    params: Dict[str, Any],
) -> bool:
    """Whether the rules deny a call to the named tool; yolo ignores them."""
    return mode != ApprovalMode.YOLO and engine.evaluate(tool_name, params) == "deny"


def _approval_source_exists(source: Any) -> bool:
    if hasattr(source, "exists"):
        return bool(source.exists())
    if hasattr(source, "is_file"):
        return bool(source.is_file())
    return False


def _format_rule_string(tool: str, params: Dict[str, Any]) -> str:
    """Format a rule into ``tool({'key': 'value'})`` notation for YAML storage."""
    sorted_params = {k: params[k] for k in sorted(params)}
    return f"{tool}({sorted_params!r})"


def append_rule_to_file(path: Path, rule: ApprovalRule) -> None:
    """Append a single rule to a YAML approvals file, creating it if absent.

    The existing text, comments and order included, is kept and the new entry
    added after it; the file is replaced atomically. Only a layout the entry
    cannot be appended to as text (a flow-style list, or a key after `rules`)
    is re-serialized, which drops its comments.
    """
    raw = ""
    if path.exists():
        # `Path.read_text` only takes `newline` from Python 3.13.
        with path.open(encoding="utf-8", newline="") as fh:
            raw = fh.read()
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"Malformed YAML in {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("rules") or [], list):
        raise ValueError(f"{path} must be a mapping with a 'rules' list")

    entry = {rule.action: _format_rule_string(rule.tool, rule.params)}
    expected = {**data, "rules": [*(data.get("rules") or []), entry]}
    updated = _appended_rules_text(text, entry, expected)
    if updated is None:
        logger.warning(f"Rewriting {path} to add a rule; its comments are not kept")
        updated = yaml.safe_dump(expected, default_flow_style=False, sort_keys=False)

    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file_text(path, updated.replace("\n", newline))
    logger.debug(f"Appended {rule.action} rule for '{rule.tool}' to {path}")


def _appended_rules_text(
    text: str, entry: Dict[str, str], expected: Dict[str, Any]
) -> Optional[str]:
    """Return `text` with `entry` appended to its rules list, or None if it can't be."""
    item = yaml.safe_dump([entry], default_flow_style=False, width=float("inf"))
    base = text if not text or text.endswith("\n") else text + "\n"
    if "rules" not in (yaml.safe_load(text) or {}):
        candidates = [base + "rules:\n" + item]
    else:
        indents = [match.group(1) for match in re.finditer(r"(?m)^( *)- ", base)]
        candidates = [
            base + "".join(indent + line for line in item.splitlines(keepends=True))
            for indent in dict.fromkeys([*indents[-1:], "", "  "])
        ]
        # The user-level template ships `rules: []`.
        candidates.append(
            re.sub(r"(?m)^rules:[ \t]*\[\][ \t]*$", "rules:", base, count=1) + item
        )
    for candidate in candidates:
        try:
            if (yaml.safe_load(candidate) or {}) == expected:
                return candidate
        except yaml.YAMLError:
            continue
    return None


def _replace_file_text(path: Path, text: str) -> None:
    """Write `text` to a sibling temporary file, then swap it into place."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
