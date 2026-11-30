"""Modal dialogs: the stack and its generic select, confirm and text prompts."""

from kerkov.tui.dialogs.confirm import ConfirmDialog
from kerkov.tui.dialogs.select import SelectDialog, SelectOption
from kerkov.tui.dialogs.stack import Dialog, DialogStack
from kerkov.tui.dialogs.text_prompt import TextPromptDialog

__all__ = [
    "ConfirmDialog",
    "Dialog",
    "DialogStack",
    "SelectDialog",
    "SelectOption",
    "TextPromptDialog",
]
