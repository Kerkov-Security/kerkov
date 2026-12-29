"""The action each slash command stands for, independent of any front end."""

from enum import Enum


class Intent(Enum):
    """What a parsed line asks the session to do."""

    CHAT = "chat"  # not a command — an ordinary message for the model
    UNKNOWN = "unknown"  # looks like a command but isn't one; never reaches the model
    HELP = "help"
    PROMPT = "prompt"
    CLEAR = "clear"
    QUIT = "quit"
    MODE = "mode"
    AUTONOMY = "autonomy"
    CONTINUATION = "continuation"
    VERBOSITY = "verbosity"
    APPROVAL = "approval"
    YOLO = "yolo"
    PROVIDER = "provider"
    MODEL = "model"
    EFFORT = "effort"
    DAYBREAK = "daybreak"
    SKILL = "skill"
    ASSET = "asset"
    TARGET = "target"
    AGENTS = "agents"
    BACK = "back"
    ENGAGEMENTS = "engagements"
    USAGE = "usage"
    FEEDBACK = "feedback"
    TRAINING = "training"
    RESUME = "resume"
    ZAP = "zap"
    SEARXNG = "searxng"
    MCP = "mcp"
    BROWSER = "browser"
    LAB = "lab"
    VULNHUB = "vulnhub"
    ASSESS = "assess"
    WORKFLOW = "workflow"
    AUTH = "auth"
    LOGOUT = "logout"
