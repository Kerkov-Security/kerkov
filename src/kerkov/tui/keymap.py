"""TUI commands and their key bindings: one registry for keys, palette and help.

Every command has an id, a title and an action on the app. It may have a
direct key (a Textual binding carrying the command id, so Textual's keymap can
rebind it) and a leader key (pressed after the leader chord). The palette and
the help dialog are generated from this registry, which is what keeps every
action reachable from the keyboard.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Callable,
    Iterable,
    Iterator,
    Optional,
)

from textual.binding import Binding, BindingsMap, Keymap
from textual.keys import _character_to_key, format_key

if TYPE_CHECKING:
    from textual.app import App

KEYBINDINGS_SETTING = "TUI_KEYBINDINGS"
LEADER_COMMAND_ID = "leader"
LEADER_PREFIX = "<leader>"
DEFAULT_LEADER_KEY = "ctrl+x"

# Layers say where a command applies. `global` commands are app bindings; the
# others are handled by the widget that owns the layer.
LAYERS = ("global", "dialog", "drawer", "approval")


@dataclass(frozen=True)
class TuiCommand:
    """One user-visible action."""

    id: str
    title: str
    group: str
    action: str
    help: str = ""
    key: Optional[str] = None
    leader_key: Optional[str] = None
    palette: bool = True
    priority: bool = True
    layer: str = "global"
    enabled: Optional[Callable[["App[Any]"], bool]] = field(default=None, compare=False)

    def is_enabled(self, app: "App[Any]") -> bool:
        return self.enabled is None or bool(self.enabled(app))


class CommandRegistry:
    """Ordered commands keyed by id."""

    def __init__(self, commands: Iterable[TuiCommand] = ()) -> None:
        self._commands: dict[str, TuiCommand] = {}
        for command in commands:
            self.register(command)

    def register(self, command: TuiCommand) -> None:
        if command.id in self._commands:
            raise ValueError(f"Duplicate TUI command id: {command.id}")
        if command.layer not in LAYERS:
            raise ValueError(f"Unknown layer {command.layer!r} for {command.id}")
        self._commands[command.id] = command

    def get(self, command_id: str) -> Optional[TuiCommand]:
        return self._commands.get(command_id)

    def __iter__(self) -> Iterator[TuiCommand]:
        return iter(list(self._commands.values()))

    def __len__(self) -> int:
        return len(self._commands)

    def palette_commands(self, app: "App[Any]") -> list[TuiCommand]:
        """Commands to list in the palette right now."""
        return [c for c in self if c.palette and c.is_enabled(app)]

    def bindings(self) -> list[Binding]:
        """Textual bindings for every command with a direct key."""
        bindings = [
            Binding(
                DEFAULT_LEADER_KEY,
                "leader",
                "Leader",
                show=False,
                priority=True,
                id=LEADER_COMMAND_ID,
            )
        ]
        for command in self:
            if command.key is None or command.layer != "global":
                continue
            bindings.append(
                Binding(
                    command.key,
                    command.action,
                    command.title,
                    show=False,
                    priority=command.priority,
                    id=command.id,
                )
            )
        return bindings


def direct_key_labels(
    bindings: list[Binding], overrides: Keymap
) -> dict[str, list[str]]:
    """Keep displaced commands blank when a shortcut is reassigned."""
    effective = BindingsMap(bindings)
    effective.apply_keymap(overrides)
    keys: dict[str, list[str]] = {
        binding.id: [] for binding in bindings if binding.id is not None
    }
    for key, choices in effective.key_to_bindings.items():
        binding = max(choices, key=lambda choice: choice.priority)
        if binding.id is not None:
            keys[binding.id].append(format_key(key))
    return keys


def key_hint(app: "App[Any]", command_id: str) -> str:
    """Show one usable shortcut in a hint, leaving alternatives to Help."""
    direct: dict[str, list[str]] = getattr(app, "direct_keys", {})
    if keys := direct.get(command_id):
        return keys[0]
    leader_map: Optional[LeaderMap] = getattr(app, "leader_map", None)
    leader = direct.get(LEADER_COMMAND_ID)
    if leader and leader_map and (suffix := leader_map.key_for(command_id)):
        return f"{leader[0]} {format_key(suffix)}"
    return ""


@dataclass
class KeyOverrides:
    """User key overrides, split by how they are applied."""

    direct: dict[str, str] = field(default_factory=dict)
    leader: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def parse_key_overrides(raw: Optional[str], registry: CommandRegistry) -> KeyOverrides:
    """Read `TUI_KEYBINDINGS`: a JSON object of command id to key.

    A value starting with ``<leader>`` rebinds the command's leader key;
    anything else rebinds its direct key. `leader` rebinds the leader chord
    itself. Bad entries are reported, never fatal.
    """
    overrides = KeyOverrides()
    if not raw or not raw.strip():
        return overrides
    try:
        data = json.loads(raw)
    except ValueError as exc:
        overrides.errors.append(f"{KEYBINDINGS_SETTING} is not valid JSON: {exc}")
        return overrides
    if not isinstance(data, dict):
        overrides.errors.append(f"{KEYBINDINGS_SETTING} must be a JSON object.")
        return overrides

    for command_id, value in data.items():
        if not command_id.isprintable():
            overrides.errors.append(f"Invalid command id {command_id!a}.")
            continue
        if not isinstance(value, str) or not value.strip():
            overrides.errors.append(f"{command_id}: key must be a non-empty string.")
            continue
        if not value.isprintable():
            overrides.errors.append(f"{command_id}: use a printable key or key name.")
            continue
        key = value.strip()
        if command_id == LEADER_COMMAND_ID:
            if key.startswith(LEADER_PREFIX):
                overrides.errors.append("leader: cannot be bound under itself.")
                continue
            overrides.direct[LEADER_COMMAND_ID] = key
            continue
        command = registry.get(command_id)
        if command is None:
            overrides.errors.append(f"{command_id}: no such command.")
            continue
        if key.startswith(LEADER_PREFIX):
            leader_key = key[len(LEADER_PREFIX) :].strip()
            if not leader_key:
                overrides.errors.append(f"{command_id}: missing key after <leader>.")
                continue
            if leader_key in ("esc", "escape"):
                overrides.errors.append(f"{command_id}: escape closes the leader menu.")
                continue
            if ("," in leader_key and leader_key != ",") or len(leader_key.split()) > 1:
                overrides.errors.append(
                    f"{command_id}: expected one key after <leader>."
                )
                continue
            overrides.leader[command_id] = leader_key
        elif command.key is None:
            overrides.errors.append(
                f"{command_id}: has no direct key to rebind; "
                f'use "{LEADER_PREFIX} <key>".'
            )
        else:
            overrides.direct[command_id] = key
    return overrides


def _leader_key(key: str) -> str:
    """Use Textual's event name so '?' and 'question_mark' share one binding."""
    return _character_to_key(key) if len(key) == 1 else key


class LeaderMap:
    """Keys accepted after the leader chord, defaults plus overrides."""

    def __init__(
        self,
        registry: CommandRegistry,
        overrides: Optional[dict[str, str]] = None,
        *,
        priority_keys: AbstractSet[str] = frozenset(),
    ) -> None:
        self._registry = registry
        self.errors: list[str] = []
        custom: dict[str, list[str]] = {}
        for command_id, key in (overrides or {}).items():
            if registry.get(command_id) is not None:
                custom.setdefault(_leader_key(key), []).append(command_id)

        self._by_key: dict[str, str] = {}
        for key, commands in custom.items():
            label = format_key(key)
            if key in priority_keys:
                self.errors.append(
                    f"{', '.join(commands)}: {label} is already a global shortcut. "
                    "Choose a different key after <leader>."
                )
            elif len(commands) == 1:
                self._by_key[key] = commands[0]
            else:
                self.errors.append(
                    f"<leader> {label} disabled. Assigned to {', '.join(commands)}."
                )

        # A conflicting chord must never fall through to its default (e.g. Quit).
        rebound = set(self._by_key.values())
        for command in registry:
            if command.leader_key is None:
                continue
            default = _leader_key(command.leader_key)
            if (
                default not in custom
                and default not in priority_keys
                and command.id not in rebound
            ):
                self._by_key[default] = command.id

    def resolve(self, key: str) -> Optional[TuiCommand]:
        command_id = self._by_key.get(key)
        return self._registry.get(command_id) if command_id else None

    def entries(self) -> list[tuple[str, TuiCommand]]:
        """(key, command) pairs in registry order."""
        order = {c.id: i for i, c in enumerate(self._registry)}
        pairs = [
            (key, command)
            for key, command_id in self._by_key.items()
            if (command := self._registry.get(command_id)) is not None
        ]
        return sorted(pairs, key=lambda pair: order[pair[1].id])

    def key_for(self, command_id: str) -> Optional[str]:
        for key, mapped in self._by_key.items():
            if mapped == command_id:
                return key
        return None


def builtin_commands() -> list[TuiCommand]:
    """The commands the app shell itself provides."""
    return [
        TuiCommand(
            id="palette.open",
            title="Command palette",
            group="General",
            action="command_palette",
            help="Search every command.",
            key="ctrl+p",
            palette=False,
        ),
        TuiCommand(
            id="help.show",
            title="Keys and commands",
            group="General",
            action="show_help",
            help="List every command and its keys.",
            key="f1",
            leader_key="h",
        ),
        TuiCommand(
            id="prompt.clear_or_quit",
            title="Copy selection, clear prompt, interrupt, or quit",
            group="General",
            action="clear_or_quit",
            key="ctrl+c",
            palette=False,
        ),
        TuiCommand(
            id="prompt.paste",
            title="Paste",
            group="General",
            action="paste",
            help="Paste the clipboard into the prompt or the focused field.",
            key="ctrl+v",
            palette=False,
        ),
        TuiCommand(
            id="app.quit",
            title="Quit",
            group="General",
            action="quit",
            help="Leave Kerkov.",
            leader_key="q",
        ),
        TuiCommand(
            id="sidebar.toggle",
            title="Toggle sidebar",
            group="View",
            action="toggle_sidebar",
            help="Show or hide the session sidebar.",
            leader_key="b",
        ),
    ]


def conversation_commands() -> list[TuiCommand]:
    """Commands that act on the conversation and its transcript."""
    return [
        TuiCommand(
            id="turn.interrupt",
            title="Interrupt the turn (press twice)",
            group="Conversation",
            action="interrupt",
            key="escape",
            priority=False,
            palette=False,
        ),
        TuiCommand(
            id="queue.send_now",
            title="Send now",
            group="Conversation",
            action="send_now",
            help="Interrupt the turn for the draft, or for the first queued message.",
            leader_key="s",
            # The queue belongs to the main conversation, not the attached agent.
            enabled=lambda app: getattr(app, "current_view", "") != "agent",
        ),
        TuiCommand(
            id="conversation.new",
            title="New conversation",
            group="Conversation",
            action="new_conversation",
            help="Settle agents and start over (/clear).",
            leader_key="n",
        ),
        TuiCommand(
            id="conversation.resume",
            title="Resume a conversation",
            group="Conversation",
            action="resume_picker",
            help="Pick a saved conversation to continue (/resume).",
            leader_key="r",
        ),
        TuiCommand(
            id="transcript.latest",
            title="Jump to latest",
            group="Transcript",
            action="jump_to_latest",
            help="Scroll to the newest row and follow it.",
            key="end",
        ),
        TuiCommand(
            id="transcript.page_up",
            title="Scroll transcript up",
            group="Transcript",
            action="page_transcript(-1)",
            priority=False,
            key="pageup",
            palette=False,
        ),
        TuiCommand(
            id="transcript.page_down",
            title="Scroll transcript down",
            group="Transcript",
            action="page_transcript(1)",
            priority=False,
            key="pagedown",
            palette=False,
        ),
    ]


def approval_commands() -> list[TuiCommand]:
    return [
        TuiCommand(
            id="approval.cycle",
            title="Cycle approval mode",
            group="Approvals",
            action="cycle_approval",
            help="strict → normal → permissive (yolo always asks first).",
            key="shift+tab",
        ),
    ]


def agent_commands() -> list[TuiCommand]:
    return [
        TuiCommand(
            id="activity.toggle",
            title="Agents and processes",
            group="Agents",
            action="toggle_activity",
            help="Open the activity drawer; enter on an agent opens its view.",
            leader_key="a",
        ),
    ]


def panel_commands() -> list[TuiCommand]:
    return [
        TuiCommand(
            id="panel.ledger",
            title="Ledger browser",
            group="Panels",
            action="toggle_ledger",
            help="Browse and filter every ledger entry.",
            leader_key="l",
        ),
        TuiCommand(
            id="panel.output",
            title="Full tool output",
            group="Panels",
            action="open_output",
            help="Open the focused (or latest) tool call's complete output.",
            leader_key="o",
        ),
        TuiCommand(
            id="copy.response",
            title="Copy last response",
            group="Copy",
            action="copy_last_response",
            help="Copy the latest reply to the clipboard.",
            leader_key="y",
        ),
        TuiCommand(
            id="copy.tool_output",
            title="Copy tool output",
            group="Copy",
            action="copy_tool_output",
            help="The focused tool call's output, or the latest one's.",
            leader_key="c",
        ),
        TuiCommand(
            id="effort.pick",
            title="Reasoning effort",
            group="Conversation",
            action="pick_effort",
            help="Pick how much the model reasons before it answers (/effort).",
            leader_key="e",
        ),
        TuiCommand(
            id="theme.pick",
            title="Change theme",
            group="View",
            action="pick_theme",
            help="Pick a colour theme; the choice is saved.",
            leader_key="t",
        ),
    ]
