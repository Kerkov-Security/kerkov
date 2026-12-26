"""
Verbosity-level prompt fragments for Kerkov.

Appended after the mode-specific system prompt overlay to control how verbose
the LLM is about its reasoning and tool usage. Approval gating is orthogonal
and lives in `approval_mode_manager.py`.
"""

from typing import List

from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.models.basic_models import Message

VERBOSITY_MARKER = "\n<!-- VERBOSITY -->\n"

# Narration belongs beside a tool call: a response without one ends the turn.
VERBOSITY_PROMPTS: dict[Verbosity, str] = {
    Verbosity.QUIET: """
COMMUNICATION STYLE:
- Execute tools without explanation. Focus entirely on results.
- Only explain your methodology if the user explicitly asks.
- Do NOT embed narration as `#` comments inside tool `command` strings or other
  tool parameters. Tool arguments must contain only what the tool will actually
  execute — no descriptive comments, no "what this does" annotations.
""",
    Verbosity.NORMAL: """
COMMUNICATION STYLE:
- When you start a new line of work, say briefly what you are doing in the same
  response as the tool call. Do not explain each call in a batch.
- Mention notable findings alongside your next tool call and save the full
  summary for your final reply.
""",
    Verbosity.DETAILED: """
COMMUNICATION STYLE:
- With EVERY tool call, explain in the same response:
  - What you are about to do and why
  - What you expect the result to tell you
  - How it fits into your overall approach
- Start by interpreting what the previous result showed.
""",
}


def apply_verbosity_to_system_prompt(
    conversation_history: List[Message], verbosity: Verbosity
) -> None:
    """Swap the verbosity fragment in the conversation's system message in place.

    The system prompt's verbosity fragment is set at engagement start, but
    later `/verbosity` switches or resumes need to keep it in sync with the
    active verbosity.
    """
    if not conversation_history:
        return
    system_msg = conversation_history[0]
    if system_msg.role != "system":
        return
    content = system_msg.content.split(VERBOSITY_MARKER, 1)[0]
    content += VERBOSITY_MARKER + VERBOSITY_PROMPTS[verbosity]
    system_msg.content = content
