"""The one table of slash commands: names, intent, and docs.

Both front ends read this. The CLI pairs each spec with a handler that builds a
terminal `UserMessage`; the web console exposes a subset in its suggestion menu.
`HelpEntry` and `CATEGORIES` live here (not in `cli/`) because this is the shared
layer — `cli/messages/help_entry.py` re-exports them for existing importers.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from kerkov.core.commands.intents import Intent
from kerkov.core.workflows.registry import workflow_names

# Category display order for the grouped /help listing.
CATEGORIES = [
    "Session",
    "Modes & Behavior",
    "Providers & Models",
    "Skills",
    "Agents",
    "Engagements",
    "Workflows",
    "Tools",
    "Auth",
]


@dataclass(frozen=True)
class HelpEntry:
    """Docs for a single slash command (paired with a CommandSpec)."""

    category: str
    summary: str
    syntax: List[str] = field(default_factory=list)
    details: str = ""
    examples: List[str] = field(default_factory=list)
    related: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class CommandSpec:
    """One slash command's identity (names + intent) and its docs.

    `names[0]` is canonical; the rest are aliases (e.g. `quit`, `exit` for `/q`).
    """

    names: List[str]
    intent: Intent
    help: HelpEntry

    @property
    def name(self) -> str:
        return self.names[0]

    @property
    def aliases(self) -> List[str]:
        return self.names[1:]


def _resource_spec(role: str, intent: Intent) -> CommandSpec:
    meaning = (
        "resources we protect"
        if role == "asset"
        else "subjects of offensive assessments"
    )
    return CommandSpec(
        names=[f"/{role}", f"/{role}s"],
        intent=intent,
        help=HelpEntry(
            category="Engagements",
            summary=f"Manage {role}s: {meaning}.",
            syntax=[
                f"/{role}",
                f"/{role} list",
                f'/{role} add <kind> <value> ["name"]',
                f"/{role} remove <id>",
            ],
            details=(
                "Kinds: domain, ip, url (HTTP/S), repository (absolute local path). "
                "Quote values or names containing spaces. Records belong to the "
                "current engagement, survive /resume, and are shared with its agents. "
                "Adding before the first chat message starts an engagement. "
                "Requires KB_ENABLED=true. Roles do not change tool approvals."
            ),
            examples=[
                f'/{role} add url https://api.example.com "Example API"',
                f"/{role}",
                f"/{role} remove 1",
            ],
            related=["/asset", "/target", "/resume"],
        ),
    )


COMMAND_SPECS: List[CommandSpec] = [
    # --- Session ------------------------------------------------------------
    CommandSpec(
        names=["/help"],
        intent=Intent.HELP,
        help=HelpEntry(
            category="Session",
            summary="Show this command help; pass a command for detailed docs.",
            syntax=["/help", "/help <command>"],
            details=(
                "With no argument, lists every slash command grouped by category. "
                "Pass a command name (with or without the leading slash) to see its "
                "full syntax, aliases, examples, and related commands."
            ),
            examples=["/help", "/help skill", "/help /mode"],
            related=["/mode", "/skill"],
        ),
    ),
    CommandSpec(
        names=["/prompt"],
        intent=Intent.PROMPT,
        help=HelpEntry(
            category="Session",
            summary="Compose a message in your editor, or send one loaded from a file.",
            syntax=["/prompt", "/prompt <path>"],
            details=(
                "With no argument, opens $VISUAL or $EDITOR. Save and close to send. "
                "Lines starting with # are ignored in the editor. "
                "With a path, sends the file including # lines. "
                "Both files must be UTF-8 text up to 100 KiB."
            ),
            examples=["/prompt", "/prompt ./notes/recon-brief.md"],
        ),
    ),
    CommandSpec(
        names=["/clear"],
        intent=Intent.CLEAR,
        help=HelpEntry(
            category="Session",
            summary="Clear conversation history and start a fresh session.",
            syntax=["/clear"],
            details=(
                "Resets the conversation history, token tracker, and session "
                "approval rules. The current mode, approval mode, provider, and model "
                "are kept."
            ),
        ),
    ),
    CommandSpec(
        names=["/q", "quit", "exit"],
        intent=Intent.QUIT,
        help=HelpEntry(
            category="Session",
            summary="Exit Kerkov.",
            syntax=["/q"],
            details="Exits the CLI and prints the command to resume this engagement later.",
            related=["/resume"],
        ),
    ),
    # --- Modes & Behavior ---------------------------------------------------
    CommandSpec(
        names=["/mode"],
        intent=Intent.MODE,
        help=HelpEntry(
            category="Modes & Behavior",
            summary="Show the current operational mode, or switch to another.",
            syntax=["/mode", "/mode [red|purple|blue]"],
            details=(
                "With no argument, shows the current mode and lists all modes. With "
                "a mode name, switches to it and keeps the engagement. Each mode "
                "is a security-team role with its own system prompt and posture: "
                "red (offensive), purple "
                "(default; find and report with remediation), and blue (defensive)."
            ),
            examples=["/mode", "/mode red", "/mode blue"],
            related=["/continuation", "/approval"],
        ),
    ),
    CommandSpec(
        names=["/continuation"],
        intent=Intent.CONTINUATION,
        help=HelpEntry(
            category="Modes & Behavior",
            summary="Choose whether Kerkov keeps going or checks in after each step.",
            syntax=["/continuation", "/continuation [auto|step]"],
            details=(
                "'auto' (default) keeps working until the task is done, blocked or "
                "needs a decision from you. 'step' stops after each step and waits. "
                "Tool approval is separate; see /approval. The choice is saved for "
                "future sessions. CONTINUATION in the environment or .env overrides "
                "it at startup."
            ),
            examples=["/continuation", "/continuation step"],
            related=["/approval", "/verbosity"],
        ),
    ),
    CommandSpec(
        names=["/verbosity"],
        intent=Intent.VERBOSITY,
        help=HelpEntry(
            category="Modes & Behavior",
            summary="Change how much Kerkov explains while it works.",
            syntax=["/verbosity", "/verbosity <quiet|normal|detailed>"],
            details=(
                "Only changes the narration, not which calls ask first or when "
                "Kerkov stops. The former names still work: guided is detailed, "
                "standard is normal, and aggressive and silent are quiet."
            ),
            examples=["/verbosity", "/verbosity quiet"],
            related=["/continuation", "/approval"],
        ),
    ),
    CommandSpec(
        names=["/approval"],
        intent=Intent.APPROVAL,
        help=HelpEntry(
            category="Modes & Behavior",
            summary="Change tool-approval gating only (not narration).",
            syntax=["/approval", "/approval <strict|normal|permissive|yolo>"],
            details=(
                "Controls when tool calls require your approval, independent of "
                "verbosity. 'yolo' bypasses all approvals."
            ),
            examples=["/approval", "/approval permissive"],
            related=["/yolo", "/continuation", "/verbosity"],
        ),
    ),
    CommandSpec(
        names=["/yolo"],
        intent=Intent.YOLO,
        help=HelpEntry(
            category="Modes & Behavior",
            summary="Toggle the approval bypass (sugar for /approval yolo|normal).",
            syntax=["/yolo", "/yolo [on|off]"],
            details=(
                "With no argument, toggles YOLO mode. YOLO bypasses all "
                "tool-approval prompts for the session; turning it off restores "
                "normal gating."
            ),
            examples=["/yolo", "/yolo on", "/yolo off"],
            related=["/approval"],
        ),
    ),
    CommandSpec(
        names=["/autonomy"],
        intent=Intent.AUTONOMY,
        help=HelpEntry(
            category="Modes & Behavior",
            summary="Retired; use /approval, /continuation and /verbosity.",
            syntax=["/autonomy", "/autonomy <1-4>"],
            details=(
                "A level only set verbosity and approval together, and still does: "
                "1 is detailed and strict, 2 normal and normal, 3 quiet and "
                "permissive, 4 quiet and yolo."
            ),
            related=["/approval", "/continuation", "/verbosity"],
        ),
    ),
    # --- Providers & Models -------------------------------------------------
    CommandSpec(
        names=["/provider", "/providers"],
        intent=Intent.PROVIDER,
        help=HelpEntry(
            category="Providers & Models",
            summary="Choose an LLM provider or switch directly by name.",
            syntax=["/provider", "/provider <name>", "/provider codex plan|browser"],
            details=(
                "With no name, opens an interactive provider picker and highlights "
                "the active provider. `/providers` is a compatibility alias. "
                "Providers: anthropic (alias claude), gemini (aliases google, "
                "google-gemini), nvidia, openrouter, deepseek, ollama, codex (alias "
                "openai-codex), custom (alias openai-compatible). Selecting Codex "
                "starts browser sign-in when needed; `codex plan` uses OpenAI's "
                "ChatGPT plan sign-in and `codex browser` returns to the default "
                "one. custom asks for the URL, key and model of any "
                "OpenAI-compatible endpoint."
            ),
            examples=[
                "/provider",
                "/provider claude",
                "/provider codex",
                "/provider custom",
            ],
            related=["/model", "/auth", "/logout"],
        ),
    ),
    CommandSpec(
        names=["/model", "/models"],
        intent=Intent.MODEL,
        help=HelpEntry(
            category="Providers & Models",
            summary="Choose a model or enable automatic routing for delegates.",
            syntax=["/model", "/model <name>", "/model auto"],
            details=(
                "With no name, opens an interactive model picker and highlights "
                "the active model. `/models` is a compatibility alias. A direct "
                "model name switches without opening the picker and disables "
                "agent routing. `/model auto` uses configured small/medium/large "
                "models for future delegates while keeping the main model. "
                "Running agents keep their selected model. `openrouter/auto` "
                "is an OpenRouter model name, separate from agent routing."
            ),
            examples=[
                "/model",
                "/model auto",
                "/model gpt-5.6-sol",
                "/models gpt-5.6-terra",
            ],
            related=["/provider"],
        ),
    ),
    CommandSpec(
        names=["/effort"],
        intent=Intent.EFFORT,
        help=HelpEntry(
            category="Providers & Models",
            summary="Pick or set how much the model reasons before it answers.",
            syntax=["/effort", "/effort [low|medium|high|xhigh|max]"],
            details=(
                "Higher levels reason longer and cost more. Each model is sent "
                "the nearest level it accepts. With no argument, opens a picker "
                "in an interactive terminal; cancel it to see the level and what "
                "the current model is sent. The web console and --message show "
                "that directly. A change applies from the next turn, which may "
                "rewrite the prompt cache on providers that keep one. The choice "
                "is saved for future sessions. "
                "REASONING_EFFORT in the environment or .env overrides it at "
                "startup."
            ),
            examples=["/effort", "/effort low", "/effort high"],
            related=["/model", "/provider"],
        ),
    ),
    CommandSpec(
        names=["/daybreak"],
        intent=Intent.DAYBREAK,
        help=HelpEntry(
            category="Providers & Models",
            summary="Show or set OpenAI Daybreak access for the Codex provider.",
            syntax=["/daybreak", "/daybreak [on|off|auto]"],
            details=(
                "Daybreak reduces refusals on authorized security work for "
                "accounts OpenAI has approved. `on` requests the tier your "
                "account has for the current model: Blue, or Red for the "
                "dedicated cyber models. `off` blocks prompts unless the model "
                "catalog lists standard safeguards for the model. "
                "`auto` leaves the choice to OpenAI. With no "
                "argument, shows the setting and what the account offers. The "
                "choice is saved for future sessions. CODEX_DAYBREAK in the "
                "environment or .env overrides it at startup."
            ),
            examples=["/daybreak", "/daybreak on", "/daybreak off"],
            related=["/provider", "/model"],
        ),
    ),
    # --- Skills -------------------------------------------------------------
    CommandSpec(
        names=["/skill"],
        intent=Intent.SKILL,
        help=HelpEntry(
            category="Skills",
            summary="List, search, install or reload skills, or load one with input.",
            syntax=[
                "/skill",
                "/skill search <query>",
                "/skill reload",
                "/skill install <owner/repo | URL> [skill] [--ref <ref>]",
                "/skill update <name> [--ref <ref>]",
                "/skill remove <name>",
                "/skill <name> [args]",
            ],
            details=(
                "With no argument, lists available skills. 'search <query>' filters "
                "by keyword. 'reload' picks up added, edited and removed skills "
                "without a restart. 'install' downloads a skill from a public GitHub "
                "repository and shows its source, commit and files before you "
                "decide; 'update' shows what would change. 'update' and 'remove' "
                "only touch skills installed this way. '<name> [args]' loads a skill, optionally passing input "
                "to it."
            ),
            examples=[
                "/skill",
                "/skill search sqli",
                "/skill reload",
                "/skill install vercel-labs/skills find-skills",
                "/skill localhost-scan 10.0.0.1",
            ],
        ),
    ),
    # --- Engagements --------------------------------------------------------
    _resource_spec("asset", Intent.ASSET),
    _resource_spec("target", Intent.TARGET),
    # --- Agents -------------------------------------------------------------
    CommandSpec(
        names=["/agents"],
        intent=Intent.AGENTS,
        help=HelpEntry(
            category="Agents",
            summary="List this session's agents and switch which one you are watching.",
            syntax=[
                "/agents",
                "/agents <name|id>",
                "/agents stop <name|id>",
                "/agents review <name|id> [on|off]",
            ],
            details=(
                "With no argument, lists every agent spawned this session and opens "
                "a picker to switch focus. Pass a name or id (a1) to attach directly, "
                "or `master` to return to the main conversation. Attaching replays "
                "the agent's output so far and then follows it live; what you type "
                "while attached is queued for that agent and read at its next loop "
                "boundary. `/agents stop <name|id>` asks one agent to stop and "
                "report what it has so far. `/agents review <name|id>` puts that "
                "agent's tool calls to you instead of auto-approving them, for as "
                "long as you stay attached to it."
            ),
            examples=[
                "/agents",
                "/agents google-pinger",
                "/agents a1",
                "/agents stop a1",
                "/agents review a1 on",
            ],
            related=["/back"],
        ),
    ),
    CommandSpec(
        names=["/back"],
        intent=Intent.BACK,
        help=HelpEntry(
            category="Agents",
            summary="Return focus to the main conversation.",
            syntax=["/back"],
            details="Detaches from the agent you are watching. Esc in the picker does the same.",
            related=["/agents"],
        ),
    ),
    CommandSpec(
        names=["/engagements"],
        intent=Intent.ENGAGEMENTS,
        help=HelpEntry(
            category="Engagements",
            summary="List saved engagements, or the agent sub-runs behind them.",
            syntax=["/engagements", "/engagements agents"],
            details=(
                "Engagements persist as JSONL under ~/.kerkov/engagements/. "
                "Agent sub-runs are stored there too but hidden by default; "
                "`/engagements agents` lists them with the conversation each "
                "was spawned from. `/resume <id>` on one opens it read-only."
            ),
            examples=["/engagements", "/engagements agents"],
            related=["/resume", "/agents"],
        ),
    ),
    CommandSpec(
        names=["/feedback"],
        intent=Intent.FEEDBACK,
        help=HelpEntry(
            category="Engagements",
            summary="Rate the last direct answer or supply a correction locally.",
            syntax=[
                "/feedback good|bad|skip",
                "/feedback correct <replacement answer>",
            ],
            details=(
                "Good answers and corrections wait for review. Bad answers stay "
                "out of the export. Skip clears your rating for this turn."
            ),
            examples=["/feedback good", "/feedback correct The total is 12."],
            related=["/training"],
        ),
    ),
    CommandSpec(
        names=["/training"],
        intent=Intent.TRAINING,
        help=HelpEntry(
            category="Engagements",
            summary="Review and export approved examples from this conversation.",
            syntax=[
                "/training status",
                "/training review [page]",
                "/training approve <code>",
                "/training revoke <code>",
                "/training export",
            ],
            details=(
                "Review the exact question and answer before approving their code. "
                "Export writes approved examples to local JSONL. Nothing is uploaded."
            ),
            examples=["/training review", "/training export"],
            related=["/feedback"],
        ),
    ),
    CommandSpec(
        names=["/usage"],
        intent=Intent.USAGE,
        help=HelpEntry(
            category="Engagements",
            summary="Show saved token usage and optional estimated model costs.",
            syntax=["/usage", "/usage <engagement-id>"],
            details=(
                "Shows the active engagement's saved usage, or a supplied ID, "
                "including that engagement and its delegated agents. Groups "
                "usage by provider, model and routing tier, and lists agent "
                "outcomes. MODEL_PRICING_FILE supplies optional USD rates per "
                "million tokens; estimates are not provider bills. Missing "
                "usage or prices remain unknown."
            ),
            examples=["/usage", "/usage 2026-09-20-abc12345"],
            related=["/engagements", "/model", "/agents"],
        ),
    ),
    CommandSpec(
        names=["/resume"],
        intent=Intent.RESUME,
        help=HelpEntry(
            category="Engagements",
            summary="Resume a previous engagement.",
            syntax=["/resume", "/resume <id>"],
            details=(
                "With no argument, resumes the most recent engagement. Pass an id to "
                "resume a specific one (see /engagements for ids). An agent sub-run "
                "id opens that run's transcript read-only: an agent conversation "
                "belongs to its task and cannot be continued."
            ),
            examples=["/resume", "/resume abc123"],
            related=["/engagements", "/agents"],
        ),
    ),
    # --- Workflows ----------------------------------------------------------
    CommandSpec(
        names=["/lab"],
        intent=Intent.LAB,
        help=HelpEntry(
            category="Workflows",
            summary="Start a Proving Ground VM or container and connect Kerkov.",
            syntax=[
                "/lab",
                "/lab list",
                "/lab start vm <VulnHub entry or release ID>",
                "/lab start container <Vulhub path>",
                "/lab start|stop <id>",
                "/lab connect <id> [<TCP port>]",
                "/lab disconnect <id>",
                "/lab remove <id> --confirm",
            ],
            details=(
                "Requires KB_ENABLED and EXECUTION_ENABLED. "
                "Starting a catalog entry downloads and runs third-party software. "
                "Use only trusted labs on a dedicated host. For a saved lab, use "
                "its inventory ID from /lab list. Connect can add a Docker port. "
                "Disconnect or exit closes this session's local forwards. Remove permanently "
                "deletes a stopped lab and its inventory entry."
            ),
            examples=["/lab list", "/lab start 1", "/lab connect 1 8080"],
            related=["/vulnhub", "/target", "/resume"],
        ),
    ),
    CommandSpec(
        names=["/vulnhub"],
        intent=Intent.VULNHUB,
        help=HelpEntry(
            category="Workflows",
            summary="Browse VulnHub and track local VMs in this engagement.",
            syntax=[
                "/vulnhub",
                "/vulnhub list",
                "/vulnhub browse [<page>]",
                "/vulnhub search <query> [--page N]",
                "/vulnhub show <entry>",
                '/vulnhub add <ip> ["name"] [--entry <entry>]',
                "/vulnhub progress <id> planned|in-progress|completed|untracked",
                "/vulnhub notes <id> <text>",
            ],
            details=(
                "Browse, search and show contact www.vulnhub.com. Show and add "
                "accept a catalog key or release ID. Add tags an existing target "
                "at the same IP and keeps its details. Local inventory requires "
                "KB_ENABLED. Progress and notes use the saved target ID from list. "
                "Notes replace the previous text. No VM is downloaded or started."
            ),
            examples=[
                "/vulnhub search basic pentesting",
                "/vulnhub show basic-pentesting-1,216",
                '/vulnhub add 192.0.2.1 "My lab" --entry basic-pentesting-1,216',
                "/vulnhub progress 1 completed",
            ],
            related=["/lab", "/target", "/resume"],
        ),
    ),
    CommandSpec(
        names=["/assess"],
        intent=Intent.ASSESS,
        help=HelpEntry(
            category="Workflows",
            summary="Start a guided compliance assessment or restart a saved one.",
            syntax=["/assess", "/assess restart [run-id]"],
            details=(
                "Choose a recorded host, a built-in, OpenSCAP or prepared "
                "profile, and SSH settings. "
                "Use /assess restart to pick a saved assessment in this engagement "
                "or supply its ID (a unique prefix of at least 6 characters works). "
                "A restart checks the original settings and asks for approvals "
                "as usual. It never applies fixes. Requires an interactive terminal."
            ),
            examples=["/assess", "/assess restart", "/assess restart 3f9c2a"],
            related=["/asset", "/workflow", "/resume"],
        ),
    ),
    CommandSpec(
        names=["/workflow", "/workflows"],
        intent=Intent.WORKFLOW,
        help=HelpEntry(
            category="Workflows",
            summary="List guided workflows, run one, and review its saved runs.",
            syntax=[
                "/workflow",
                "/workflow list",
                "/workflow compliance runs",
                "/workflow compliance show <run-id>",
                "/workflow compliance assess",
                "/workflow compliance fix <run-id>",
                "/workflow compliance preview [run-id]",
                "/workflow compliance apply <run-id>",
                "/workflow compliance reassess <run-id>",
                "/workflow compliance restart [run-id]",
                "/workflow ctf [start|stop]",
            ],
            details=(
                f"Available workflows: {', '.join(workflow_names())}. Each "
                "declares the team roles it supports; running one in a "
                "different mode only warns. `assess` and `preview` prompt for a "
                "recorded asset, a baseline and SSH settings (prefilled from "
                "recorded SSH "
                "access). Give `preview` a saved OpenSCAP catalog run ID to "
                "select individual failed checks without changing the host, or "
                "an ID from a prerequisite installation to preview the full fixes. "
                "`fix` previews eligible fixes for a saved assessment, applies "
                "that selection and verifies. Whole roles require a separate scope choice. "
                "`apply` re-issues a completed preview's exact plan, and "
                "`reassess` repeats a run's assessment with its original "
                "settings. `restart` offers the /assess restart picker for saved "
                "assessments when no ID is given. Tool calls outside the plan are refused and the rest "
                "go through normal approvals; Esc or Ctrl-C stops a run. Runs "
                "are saved in the engagement workspace and are shared with the "
                "web console. A run ID may be shortened to any unique prefix of "
                "at least 6 characters. Runs need the interactive CLI, not "
                "--message. `ctf start` sets the capture-the-flag objective for "
                "the whole engagement (every later turn carries it) until "
                "`ctf stop`, /clear or leaving Red; bare `ctf` shows whether it is "
                "active."
            ),
            examples=[
                "/workflow",
                "/workflow compliance preview",
                "/workflow compliance apply 3f9c2a",
                "/workflow compliance runs",
                "/workflow ctf start",
            ],
            related=["/asset", "/mode", "/resume"],
        ),
    ),
    # --- Tools --------------------------------------------------------------
    CommandSpec(
        names=["/zap"],
        intent=Intent.ZAP,
        help=HelpEntry(
            category="Tools",
            summary="Inspect or stop Kerkov's automatically managed ZAP scanner.",
            syntax=["/zap", "/zap status", "/zap stop"],
            details=(
                "Kerkov automatically starts the official stable ZAP Docker image "
                "on the first spider or active scan, generates its API key, waits "
                "for readiness, and keeps the API on loopback. `/zap` is shorthand "
                "for status. `/zap stop` resets managed state so the next scan "
                "starts a fresh ZAP runtime automatically."
            ),
            examples=["/zap status", "/zap stop"],
            related=["/auth"],
        ),
    ),
    CommandSpec(
        names=["/searxng"],
        intent=Intent.SEARXNG,
        help=HelpEntry(
            category="Tools",
            summary="Install and run a local SearXNG instance for `web_search`.",
            syntax=[
                "/searxng",
                "/searxng setup",
                "/searxng start",
                "/searxng stop",
                "/searxng status",
            ],
            details=(
                "SearXNG is a self-hosted metasearch engine: no API key and no "
                "per-query cost, so it is the keyless alternative to Tavily. "
                "`/searxng setup` writes a settings file that enables the JSON "
                "results API — without it every request Kerkov makes is answered "
                "403 — then pulls the official image, publishes it on loopback "
                "and points SEARCH_PROVIDER/SEARCH_BASE_URL at it. Requires "
                "Docker. `/searxng` is shorthand for status."
            ),
            examples=["/searxng setup", "/searxng stop"],
            related=["/auth", "/zap"],
        ),
    ),
    CommandSpec(
        names=["/mcp"],
        intent=Intent.MCP,
        help=HelpEntry(
            category="Tools",
            summary="Show, connect, add or remove MCP servers, or use their prompts.",
            syntax=[
                "/mcp",
                "/mcp status",
                "/mcp list [server]",
                "/mcp prompts [server]",
                "/mcp prompt <server> <prompt> [name=value ...]",
                "/mcp connect [server]",
                "/mcp disconnect <server>",
                "/mcp key <server> [NAME]",
                "/mcp login <server>",
                "/mcp logout <server>",
                "/mcp add <server> [-e KEY=VALUE ...] -- <command> [args...]",
                "/mcp add <server> --url <url> [--transport http|sse] "
                "[-H 'Name: value' ...]",
                "/mcp remove <server>",
            ],
            details=(
                "Servers are declared in mcp.json (Claude Code's `mcpServers` "
                "shape), never read from the working directory, and reached over "
                "stdio, streamable HTTP or legacy SSE. Each discovered "
                "tool is advertised as `mcp__<server>__<tool>`, and a server "
                "that lists resources also gets `mcp__<server>__resources`. "
                "Calls are approved one by one and cannot be saved as rules "
                "unless the server is marked `trusted`; agents only get a trusted "
                "server's tools that their profile names. `connect` and "
                "`disconnect` change the advertised tool list, so the next "
                "request rebuilds the provider's prompt cache. Store a referenced "
                "key with `/mcp key <server>` (or `/auth set <NAME>`), which "
                "reconnects the server. `/mcp login` runs an OAuth sign-in in the "
                "browser, after showing the authorization server; nothing else "
                "opens one. `/mcp prompt` sends a server's prompt template as "
                "your next message, asking for any required argument not given. "
                "`/mcp` is shorthand for status."
            ),
            examples=[
                "/mcp",
                "/mcp list burp",
                "/mcp add burp -e BURP_API_KEY=${BURP_API_KEY} -- npx -y @example/burp-mcp",
                "/mcp add intel --url https://mcp.example.com/mcp "
                "-H 'Authorization: Bearer ${INTEL_MCP_KEY}'",
                "/mcp key intel",
                "/mcp prompt intel triage cve=CVE-2026-0001",
                "/mcp disconnect burp",
            ],
            related=["/auth", "/browser"],
        ),
    ),
    CommandSpec(
        names=["/browser"],
        intent=Intent.BROWSER,
        help=HelpEntry(
            category="Tools",
            summary="Let Kerkov act in the Chrome or Edge you already have open.",
            syntax=[
                "/browser",
                "/browser status",
                "/browser local [chrome|edge] [profile]",
                "/browser off",
            ],
            details=(
                "For sites you are signed in to, such as a CTF platform that "
                "starts challenges from a web page. Off by default. Needs Node.js "
                "20 or later and the Playwright Extension in Chrome or Edge on this "
                "computer. `/browser local` opens the extension's page, where you "
                "choose the tabs to share. Kerkov can use only those tabs and ones "
                "it opens, but the connection can read cookies for every site in "
                "the profile, so a separate browser profile is safer. In normal mode, "
                "unmatched actions prompt for approval. Permissive and yolo modes "
                "can skip prompts. Agents never get these "
                "tools. `/browser off`, `/clear`, `/resume` and quitting disconnect "
                "and leave your tabs open. `/browser` is shorthand for status."
            ),
            examples=[
                "/browser local",
                "/browser local edge",
                "/browser local chrome CTF",
                "/browser off",
            ],
            related=["/mcp", "/approval"],
        ),
    ),
    # --- Auth ---------------------------------------------------------------
    CommandSpec(
        names=["/auth", "/credentials"],
        intent=Intent.AUTH,
        help=HelpEntry(
            category="Auth",
            summary="Show, enter, or remove API credentials securely.",
            syntax=[
                "/auth",
                "/auth set <provider|tool|PROFILE_ENV_VAR> [--session]",
                "/auth remove <provider|tool|PROFILE_ENV_VAR>",
            ],
            details=(
                "Secret values are collected in a separate masked prompt and never "
                "belong in the command itself. By default credentials are saved in "
                "the operating-system keyring, or a user-only local file when no "
                "keyring is available. Pass --session to keep a value only until "
                "Kerkov exits."
            ),
            examples=[
                "/auth",
                "/auth set gemini",
                "/auth tavily",
                "/auth set openrouter --session",
                "/auth set HTB_API_TOKEN",
                "/auth remove HTB_API_TOKEN",
                "/auth remove gemini",
            ],
            related=["/provider", "/logout"],
        ),
    ),
    CommandSpec(
        names=["/logout", "/signout"],
        intent=Intent.LOGOUT,
        help=HelpEntry(
            category="Auth",
            summary="Remove a local credential through a confirmed picker.",
            syntax=["/logout", "/logout <provider|tool|PROFILE_ENV_VAR>"],
            details=(
                "With no name, opens an interactive picker containing locally "
                "available provider, Tavily, and Codex credentials. After "
                "confirmation, removes the selected value from session memory and "
                "persistent storage. If its provider is active, Kerkov disconnects "
                "it. This removes the local credential but does not revoke the key "
                "at the provider, except that signing out of a ChatGPT plan "
                "(`/logout codex plan`) also revokes that sign-in at OpenAI."
            ),
            examples=["/logout", "/logout gemini", "/logout codex"],
            related=["/auth", "/provider"],
        ),
    ),
]


_SPEC_BY_NAME: Dict[str, CommandSpec] = {
    name: spec for spec in COMMAND_SPECS for name in spec.names
}


def spec_by_name(name: str) -> Optional[CommandSpec]:
    """Exact-name lookup (case-insensitive on the first token), as the parser uses."""
    return _SPEC_BY_NAME.get(name.strip().lower())


def find_spec(token: str) -> Optional[CommandSpec]:
    """Look up a spec by any of its names (slash optional, case-insensitive)."""
    bare = token.strip().lower().lstrip("/")
    candidates = {bare, "/" + bare}
    for spec in COMMAND_SPECS:
        if candidates & set(spec.names):
            return spec
    return None
