"""Built-in slot fillers and commands."""

from kerkov.tui.features import status
from kerkov.tui.keymap import CommandRegistry
from kerkov.tui.slots import SlotRegistry


def register_builtin_features(slots: SlotRegistry, commands: CommandRegistry) -> None:
    """Fill the layout's slots with Kerkov's own sections."""
    status.register(slots)
