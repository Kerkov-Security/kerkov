"""Decoding shared by usage reports, resume and local feedback."""

import json
from typing import Any, Optional

_EVENT_TYPES = ("measurement_start", "measurement_gap", "model_call", "run_outcome")


def parse_usage_event(line: bytes) -> Optional[dict[str, Any]]:
    """Return a recognized usage record or None for an unreadable event."""
    try:
        event = json.loads(line.decode("utf-8"))
    except ValueError:
        return None
    if (
        not isinstance(event, dict)
        or type(event.get("version")) is not int
        or event["version"] != 1
        or event.get("type") not in _EVENT_TYPES
    ):
        return None
    return event
