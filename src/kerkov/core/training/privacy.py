"""Conservative checks on the two visible strings proposed for export."""

import ipaddress
import re
import unicodedata

from kerkov.models.basic_models import Message
from kerkov.providers.replay import replay_tool_calls

# Drop the whole pair. Editing a number or path can change the correct answer.
_PRIVATE = re.compile(r"""(?ix)
    -----BEGIN\s+[\w\ ]*PRIVATE\s+KEY(?:\s+BLOCK)?-----
    | (?:password|passwd|passphrase|secret|(?:api|access|private)[_ -]?key
        |authorization|token|cookie)
      \\?["']?\s*(?:[:=]|\bis\b)
    | \bbearer\s+\S+ | \b(?:sk-|hf_|gh[pousr]_|github_pat_|AKIA)[\w-]{8,}
    | \beyJ[\w-]+\.[\w-]+\.[\w-]+
    | @ | \b(?:\d{1,3}\.){3}\d{1,3}\b
    | (?:https?|ftp|ssh|file):// | \blocalhost\b
    | \b[\w.-]+\.(?:internal|corp|lan|local)\b
    | [a-z]:[\\/] | \\\\[^\\\s]+\\ | (?:^|[\s"'=\x60(])(?:~|\.{0,2})[\\/][\w.]
    | [\\/]+(?:Users|home|Documents\ and\ Settings)[\\/]
    | <\|[^>]*\|> | </?(?:think|thinking|reasoning|tool_call|tool_response)\b
    """)
_MAX_CHARS = 8192


def shareable(text: str) -> bool:
    """Reject common private values, hidden text, and terminal control sequences."""
    if not text.strip() or len(text) > _MAX_CHARS:
        return False
    if any(
        c not in "\n\t" and unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        for c in text
    ):
        return False
    visible = unicodedata.normalize("NFKC", text)
    if _PRIVATE.search(visible):
        return False
    for token in re.findall(r"[a-fA-F0-9:]+", visible):
        if token.count(":") >= 2:
            # Strip punctuation but keep compressed IPv6 addresses intact.
            token = re.sub(r"^:(?!:)|(?<!:):$", "", token)
            try:
                ipaddress.IPv6Address(token)
            except ValueError:
                continue
            return False
    return True


def direct_pair(prompt: Message, reply: Message) -> bool:
    """Only visible, standalone text turns have a label in this export format."""
    return (
        bool(prompt.turn_id)
        and prompt.turn_id == reply.turn_id
        and prompt.role == "user"
        and reply.role == "assistant"
        and not replay_tool_calls(reply.raw_blocks)
        and all(
            message.content.strip()
            and not message.partial
            and not message.context_only
            and not message.call_id
            and message.artifact_ref is None
            and message.summary_level is None
            for message in (prompt, reply)
        )
    )
