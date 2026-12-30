"""Find tool arguments that hold a credential, going by their names."""

import re
from typing import Any, Dict, List

_SECRET_ARGUMENT = re.compile(
    r"(?i)token|secret|passw|api[-_]?key|private[-_]?key|^key$|credential|cookie"
    r"|authorization|bearer"
)


def secret_arguments(params: Dict[str, Any]) -> List[str]:
    """Top-level argument names that name, or contain, something credential-like."""
    return sorted(
        name
        for name, value in params.items()
        if _SECRET_ARGUMENT.search(name) or _holds_secret_key(value)
    )


def _holds_secret_key(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _SECRET_ARGUMENT.search(str(key)) or _holds_secret_key(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_holds_secret_key(item) for item in value)
    return False
