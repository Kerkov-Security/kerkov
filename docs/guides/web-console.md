# Web Console

Kerkov ships a browser-based console over the same runtime as the CLI — the same
conversation engine, providers, tools, and approval layer, presented in a
browser instead of a terminal.

!!! warning "Unauthenticated, loopback only"
    The console has no user authentication and intentionally binds to localhost
    only. Do not publish it to a LAN, tunnel, or reverse proxy.

## Running it

The console needs the `web` extra — pass `--web` to the installer, or run
`uv sync --locked --extra web` in a checkout:

```bash
kerkov --interface web   # starts the server and opens a browser
kerkov-web runserver     # or start the server directly
```

If your browser does not open automatically, open the address printed in the
terminal. If the server exits during startup, check the error above the exit
status before retrying.

With no saved interface, running `kerkov` in an interactive terminal offers the
[CLI](../reference/cli.md), the experimental [full-screen terminal](terminal-ui.md)
and the web console. Use
`kerkov --interface web` to open the console for one run regardless of your
[saved interface](../reference/configuration.md#interface-selection).

The **Docs** link in the console header opens this guide in a new tab.

Then open `http://127.0.0.1:8764/` (the `--interface web` path opens it for
you). It reads the same `.env` and credentials as the CLI. To bind a different
loopback port:

```bash
kerkov-web runserver 127.0.0.1:9000
```

Binding to any non-loopback host is refused by design. Access is guarded by
`KERKOV_WEB_ACCESS_TOKEN`; if you don't set one, a fresh token is generated and
printed at startup.

## What works

The console runs the full conversation loop over WebSockets: sending messages,
receiving responses, tool execution, and interactive tool **approvals**. It
opens the knowledge base and findings ledger the same way the CLI does, so
[recall and the ledger](memory.md) work here too.

In every mode, **Thinking…** shows how long the browser has waited for the
current reply. It disappears as the first text arrives or the wait ends.
Expand **Activity** to read grouped updates. The timer stays out of chat history.

Assistant responses appear as text arrives, in a single message that is updated
with the completed answer. Providers that do not send text chunks still display
their completed response. Set `STREAM_OUTPUT=false` to wait for whole responses
in both the web console and CLI; delegated agents do not stream.

Completed responses are rendered as Markdown: headings, lists, tables, code
blocks and links. While a response streams, it shows as raw text. Links open in
a new tab. The console displays raw HTML as text and never loads Markdown
images automatically. Image links show the alternative text or, if that is
blank, the image URL. An image with no destination appears as plain text.

Stopping during generation keeps the text already received and saves it as a
partial assistant message in the engagement. The console labels unfinished text
**Partial response**, including when a provider fails or the connection closes.
Text left visible after a provider failure or disconnect is a preview and may
not have been saved. If you scroll up to read earlier messages, new replies
leave your position in place whether they arrive in chunks or all at once.
Scroll back to the bottom to follow incoming replies again. The latest
reply then stays in view as you resize the window or type a longer draft.

Slash commands typed in the composer (`/help`, `/clear`, `/mode`,
`/continuation`, `/verbosity`, `/approval`, `/autonomy`, `/effort`, `/daybreak`,
`/mcp`, `/skill` and `/browser`) never reach the model, except
`/mcp prompt`, which sends the server's prompt as your message. Each of the
others answers with a reply card under the command. The card has a coloured edge,
red with ✗ when the command failed, so it is not mistaken for the model's
answer. Approval picker changes appear in the activity feed with tool calls,
warnings and other background events.

Each tool call has one row, which shows what it does and updates as it runs.
Select it to see the parameters, how it was approved and the output. The closed row
shows `[redacted]` for an argument named like a credential, such as `api_key`.
Commands and URLs appear as they were sent. The row says
**awaiting approval** only when Kerkov is waiting for you. Once a call succeeds, it
folds into a collapsed group with the calls around it, such as **Ran 3 commands,
read 1 file · 14s**. Text from the model starts a new group. Calls that failed, were
denied or were interrupted stay visible, as do warnings, scans, compliance tools,
`ansible` and `delegate`. A command that ran but exited nonzero folds, and the group
counts it: **Ran 3 commands · 1 nonzero exit**. A row you have open does not
fold until you close it.

The page keeps the latest 200 calls of a live conversation. Past that, a line
says how many earlier calls are hidden. Reload the page and resume the
engagement to see them.

Command names ignore case. For example, `/Help` opens the command list in
the browser. Pressing Enter on a complete name with a trailing space runs
the command without an argument unless you select one. A complete setting
such as `/Verbosity quiet` submits on the first Enter. For a partial value
such as `/verbosity qui`, the first Enter completes it and the next sends it.

Use the arrow keys to choose a suggestion and Tab to fill it in. A new list
of matches starts with its first option highlighted, including when you
complete a command and its arguments appear.
Press Escape to dismiss slash-command suggestions until you edit the message
again. If you switch windows and return, Enter still submits the text as typed.

## Workspace navigation

The left sidebar groups **Conversation**, **Assets & targets**, and **Network map**
under Workspace. Workflows contains **Compliance**, **CTF**, and **Proving Ground**.
Find **Scripts** and **Browser** under Tools, with **Engagements** and **Settings**
at the bottom. On wide screens the **Engagements** shortcut in the header also
opens saved engagements.

On smaller screens, swipe the tab strip above the current view or use its
scroll buttons to reveal more tabs. Scrolling keeps the current view open.
With a tab focused, use the arrow keys, Home, or End to switch views.
The conversation's side panel and the network map's details move below their
respective views when space is limited.

Choose **Expand console** beside the navigation to hide the header and footer.
Press Escape to return. If a menu or dialog is open, Escape dismisses it first.
The theme button in the header switches between light and dark themes.

The **Role** button in the header shows the current team role. To switch,
choose another role and select **Change role**. **Cancel** or Escape closes
the dialog without sending a command. You can also use `/mode` in the composer.

Switching keeps your conversation, draft, assets, findings and workspace.
It clears approvals granted for this session and ends the CTF objective when
you leave Red. Running agents stop first and their reports arrive with your
next message. If an agent cannot stop, the role stays the same. The header and
accent color change once the server confirms the switch.

On the welcome screen, type a message to start a conversation in the role
shown above the cards. The **Compliance** and **CTF** cards show the suggested
roles for each workflow. Opening a card keeps your role and draft intact.
You choose when to start a run.

Select **Session context** to collapse or reopen the session details and
approval controls.

**Context** shows the size of the main conversation in tokens at the latest
measured reply. After compaction, it reads **unknown** until the next measured
reply. **Session total** adds the input and output tokens processed across
all calls for the main conversation, including repeated history and compaction.
It excludes delegated agents. If usage is missing, the panel marks the known
subtotal **partial** or shows **unknown**. **Cached** shows how much of the
last prompt the provider read from its cache.

The welcome screen stays until the conversation starts. Background notices
that arrive first, such as a provider that is not ready, wait behind a line
under it (**1 warning waiting · Show**); they join the activity feed above your
first message, or straight away if you select the line.

## Controlling the browser

Select the **Browser** tab and **Open browser**, or ask Kerkov to open a page
using the `browser` tool. Install Chromium once if needed:

```bash
uv run python -m playwright install chromium
```

Choose an active session to see its page title, URL, and viewport preview.
Previews refresh after browser actions while the tab is visible. Select
**Refresh** to see changes that happen while the page is idle. Expand
**Latest agent snapshot** to inspect the page elements from Kerkov's most recent
`snapshot` action; that text may be older than the preview.
While a browser action is running, the last preview stays visible and refreshes
after the action finishes. Temporary capture errors or timeouts leave that
preview visible with a status message; closing the session or changing
engagements clears it. If **Open browser** or another action fails, or does not
finish within 40 seconds, the panel shows the reason until your next action.

Navigation, clicking, typing, and JavaScript execution requested through the
main conversation use its configured tool approval rules. Custom agents whose
`AGENT.md` profiles allow `browser` use whitelist auto-approval, so their browser
actions run without an operator prompt. No built-in agent profile includes
`browser`.

Select **Take control** to interact with an existing page. A browser you open
from the panel starts under your control. Use the address bar, Back, Forward,
and Reload to navigate; click or scroll the viewport to interact. Click a field,
then type with your keyboard on the preview or use **Type text**. The text field
is masked and cleared after submission. Use **Send key** for Tab, Enter, Escape,
or shortcuts. Tab on the preview itself moves focus through the console for
keyboard accessibility. Direct keyboard input is queued while previews update.

**Return to Kerkov** lets the assistant change the page again. While you control
a page, assistant and agent actions that change or close it are rejected;
inspection remains available. Tell Kerkov to continue when you are ready.
Your direct controls run as operator actions without a tool approval prompt.
They do not create conversation messages or automatically send typed text to the
model. The assistant can inspect the resulting page through its browser tools.

Target pages are displayed as images and plain text, so their scripts do not run
in the console. Previews are not saved or sent to the model. To save evidence,
ask for a `browser` screenshot.

Browsers run headless on the Kerkov server. Each console connection owns its
sessions, shared with its agents. **Changing roles leaves open browsers
and their sign-ins in place.** Selecting **Stop** also leaves established
sessions open. Clearing the conversation, starting or resuming another
engagement, or disconnecting closes them. Resuming restores the transcript
without reopening the browsers.

Choose a session mode before opening a browser:

- **Fresh (private)** is the default. Each new session gets isolated cookies and
  site storage, discarded when it closes. Assistant-created sessions are fresh.
- **Persistent profile** keeps cookies and site storage on the Kerkov server
  under `~/.kerkov/browser/profiles/<profile-name>/`. Enter a name such as
  `target-login`, sign in, then close the session normally to save it. After a
  disconnect, engagement change, or server restart, choose Persistent profile
  with that same name to reuse the saved login state. Persistent profiles are
  shared across console connections on this local server; use different names
  for different targets or identities. A profile can be open in only one session
  at a time, including across server processes.

Closing a persistent browser saves its profile and releases its lock. It does
not erase the saved data. Profile directories are private to your OS account on
POSIX and can contain sensitive credentials; they are separate from engagement
transcripts. Pages, current input, and live sessions are not automatically
restored. The panel opens at most eight browser sessions per connection.

Browser sessions normally expire 60 minutes after launch when a tool call next
checks for expired sessions. The page under operator control is exempt until
**Return to Kerkov**; if it is already older than the limit, the next tool call
can close it. Persistent profile data remains available when reopened.

### Using the browser you already have open

`/browser local` connects Kerkov to tabs you choose in your own Chrome or Edge,
with your sign-ins, for steps such as starting a CTF challenge from its web page.
It is separate from the **Browser** panel, and the browser must be on the computer
running Kerkov. **Stop** ends the wait for your approval, and drops the connection
if you approved at the same moment. `/browser off`, `/clear`,
opening another engagement and closing the console all disconnect it. Do not share
the console's own tab. See [Local browser](../reference/tools/local-browser.md)
for setup and risks.

## Connecting Hack The Box

Choose **Workflows → CTF → Connect HTB** and paste an App Token from
[HTB profile settings](https://app.hackthebox.com/profile/settings). Select
**Verify and save** to check the token against HTB and save it in Kerkov's
protected credential store. HTB skills and future sessions use the same saved
token. The token is submitted outside chat and cleared from the password field.
The same setup dialog is also available under **Settings → Integrations**.
**Start CTF** on the same page (or typing `/workflow ctf start`) sets the
capture-the-flag objective for the current engagement: every later turn carries
the flag objective and lab-scope rules until **Stop CTF**, `/workflow ctf stop`,
`/clear`, a switch away from Red or a new engagement. The objective is saved with the
engagement and restored on resume. CTF targets Red mode; starting it in another
mode only warns. It does not start an HTB machine.

Setup requires working persistent credential storage because HTB helpers run in
separate processes. If `HTB_API_TOKEN` is already set in the server environment,
update or remove that override and restart Kerkov before saving a different token.
Opening the dialog reports whether a token is configured; verifying it again
checks whether HTB still accepts it.

## Proving Ground

Open **Workflows → Proving Ground** to browse two catalogs and track local
labs independently of the CTF objective. Each catalog loads only when you
choose to browse it. Browsing alone leaves machines unchanged.

### Virtual Machines · VulnHub

Choose **Browse machines** under **Virtual Machines** to see recent releases.
Search by name or author, then choose a machine for its OS, format, DHCP
setting and any published file sizes and checksums. **View on VulnHub** opens
the original page, which may include spoilers. Kerkov leaves walkthroughs
and release descriptions out of the console.

Browsing sends search text and page or entry requests to
[www.vulnhub.com](https://www.vulnhub.com/) from the Kerkov server. Avoid
including private engagement details in searches. Browsing requires no token.
Checksums alone cannot establish safety. Follow
[VulnHub's isolation guidance](https://www.vulnhub.com/faq/) for local labs.

### Container Labs · Vulhub

Choose **Browse labs** under **Container Labs** to search by name, software,
catalog path, CVE or category. Each word must match somewhere in the entry.
Select a lab to see its metadata and catalog ID. **View on GitHub** opens the
lab's directory in a new tab. Some labs have no listed CVE. Kerkov fetches the public
[Vulhub index](https://github.com/vulhub/vulhub/blob/master/environments.toml)
from GitHub and caches the metadata for 15 minutes per connection. If a refresh
fails, Kerkov keeps the previous index and retries on the first search after a
minute. Search terms stay on the Kerkov server.

### Start and connect to a lab

Use a computer with VirtualBox 7 or a running local Docker engine. Enable
`KB_ENABLED` and `EXECUTION_ENABLED`. Only run third-party images you trust.

1. Open a catalog entry and choose **Set up & Start**. Kerkov downloads
   the image, starts the lab and saves its private IP in this engagement.
   Keep the tab open until setup finishes, or choose **Cancel setup**.
2. Find the lab in **My Labs**. Use **Copy address** to copy the address
   that works from the Kerkov server. **Running** describes power only.
   Guest services may still be starting. **Refresh status** checks local
   network settings without sending traffic to the guest.
3. Choose **Stop** and later **Start** to reuse the installation. Docker gives
   the container 10 seconds to exit before forcing it to stop. For VMs,
   **Stop** requests a graceful shutdown. **Resume** restores a saved VM.
   **Remove** deletes the stopped machine, its managed disk or anonymous
   volumes, its private network and its inventory entry. Removing a saved
   VM also discards its memory after confirmation.

**VirtualBox** setup requires VirtualBox 7 on Linux or Windows. Automatic
VM setup is unavailable on macOS because it requires a host-only adapter.
Kerkov supports selected DHCP-enabled VulnHub OVA and ZIP releases with
a single VDI or sparse VMDK disk. Kerkov verifies the published
checksum, clones the disk, and reserves the guest IP on a dedicated
host-only adapter. The guest can reach services listening on that host
interface. Keep host routing and network sharing off. Older VMs created
on internal-only networks keep their original settings.

**Docker** supports one prebuilt `vulhub/` service without builds, mounts
or custom environment settings apart from a literal time zone. Kerkov
creates an internal bridge and uses the private IP when the server has a
direct route. On Linux, Kerkov uses `ip` from iproute2 to avoid overlapping
existing IPv4 routes, including VPN routes. Kerkov reads TCP targets from
the image and manifest without executing Compose or publishing host ports.

When the IP is inaccessible, as on Docker Desktop, Kerkov opens local
forwards for up to 16 declared TCP ports. Each lab accepts up to eight
simultaneous connections across all its forwarded ports. For **Container TCP 80 via
127.0.0.1:49152**, use `127.0.0.1:49152` on the Kerkov server. Kerkov
also includes current endpoints in chat context. Use **Connect** with
a known container TCP port if none were declared, or **Add port** to
forward another service. **Disconnect** closes the forwards. They also
close on session exit or engagement switch. Choose **Connect** with a
blank field to restore declared ports and check the new addresses.

The terminal uses the same runtime. Use `/help lab` for syntax and
`/lab list` for managed labs and their addresses.

### My Labs

For inventory tracking only, choose **Add local VM to engagement** or **Add local lab to engagement** from
a catalog entry. To skip the catalog, choose **Add existing VM** or
**Add existing lab**. In **Assets & targets**, enter the address of your
isolated environment, review the name and role, choose progress and add
optional notes. The default address type is IP for a VM and URL for a container
lab. Choose **Add resource** to return to **Proving Ground**.

Select a row in **My Labs** to edit the saved resource. Progress and notes
return when you resume the engagement. Saving requires `KB_ENABLED`. The
address and notes stay in the engagement ledger and may appear in model
context. Neither catalog receives these details.

Each role can have one entry per address in an engagement. Registering another
lab at the same address leaves the existing record unchanged. Use a separate
engagement to keep independent notes and progress for labs that reuse an
address. To include an existing resource in **My Labs**, edit it in
**Assets & targets** and add the `vulnhub` tag for a VM
or `vulhub` for a container lab. Entries added from a catalog also carry
`vulnhub:<id>` or `vulhub:<path>`. Both sources use `ctf:planned`,
`ctf:in-progress` and `ctf:completed` for progress. These tags leave the CTF
objective unchanged. The terminal command
[`/vulnhub list`](../reference/slash-commands.md#vulnhub-labs) shows VulnHub
VMs only.

## Approval mode

The **Session Context** panel has an approval picker with **strict**,
**normal**, **permissive**, and **yolo**, the same modes as `/approval`. A
change applies to the next tool call, including during a run, so you can loosen
or tighten gating while Kerkov is working. Approval prompts that are already
waiting still need your answer. The new mode is saved with the engagement, so
resuming it restores the mode.

**yolo** runs every tool call without asking, including calls a deny rule would
block. Select it directly in the approval picker; no environment setting,
restart, or confirmation dialog is required.

## Sending messages during a run

Press **Enter** once. Your message appears immediately in Conversation.
If a reply or tool is running, the assistant reads your follow-up after the
current step. If the run ends first, your message starts the next one.
Sending leaves pending approvals open. Up to 20 messages can wait at a time.
While a message is waiting you can use these controls.

| Button | Action |
| --- | --- |
| **Resume messages** | Continue in order when messages are on hold and the conversation is idle |
| **Move to top** | Send this message first, without interrupting |
| **Edit** | Move the message back to the composer, before any draft |
| **Remove** | Drop the message |

- **Commands** wait for the run to end and then run one at a time. Messages
  queued after a command wait for it unless you move them to the top. `/help`
  opens immediately.
- **Stop** puts messages on hold until you resume them or send a new message.
  A failed run or a run that reaches the iteration limit does the same.
  While the queue is on hold and
  nothing is running, commands run immediately, so you can change a setting
  before you send the rest.
- **Compliance runs** finish before queued messages are sent. A run that fails,
  is blocked or ends incomplete puts the queue on hold, as does a project
  preparation or fix import that fails or is denied. When **Automatic fixes**
  is on, a queued message takes priority at the end of the current step.
  The next step stays off until you review
  the result and continue manually. Queueing a message does not stop work
  already in progress. Use **Stop** to request an interruption.
- **Changing engagements** drops what is still queued. The exception is what you
  queued behind `/clear`, which goes to the new conversation.

Queued messages are saved to the conversation only when they are sent. Closing
or reloading the page, or losing the connection, discards the rest. A message
that is refused, or not yet accepted when the connection drops, returns to the
composer.

## Stopping a run

In **Conversation**, the send arrow changes to a **Stop** square while a run
can be cancelled. Select it to cancel the current model request, tool call, or
pending approval. The square stays disabled during cleanup. When you type a
message, **Send** replaces **Stop** in the same spot. Send the message or
clear the draft to bring **Stop** back. Sending lets the current step finish.
If you type during cleanup, **Stopping…** stays visible below the composer.

On other tabs, **Stop** appears in the workspace header or beside
**Exit expanded console** in expanded view. It keeps keyboard focus when
you press Escape to return.

Stopping a run preserves conversation history, assets, findings, provider
selection, and approval settings. Queued messages stay on hold until you send
another message in the same engagement.
A model response that completes after Stop is accepted is discarded instead of
being added to the conversation as a finished answer.

Stop ends the main conversation turn. Delegated agents and background processes
that were already started keep running. Use **Stop agent** for an agent or the
[process tool](../reference/tools/exec-process.md) for a background process.
Completed actions are not undone. Changing mode and clearing a conversation
are separate actions and do not offer Stop.

## Saved engagements

Use the thumbs to rate a completed reply or choose **Write correction**
to suggest a replacement. Feedback stays local. **Review examples** lets you
inspect each proposed question and answer, approve or discard it and export
the approved pairs as JSONL.
See [Review local training examples](engagements.md#review-local-training-examples)
for eligibility, storage and removal.

The **Engagements** tab lists saved conversations,
most recently updated first. It uses the same local storage as CLI engagements;
agent sub-runs are hidden. Search matches the session ID, summary, operating
mode, and saved model. Without a summary, search uses the first readable,
visible user message with nonblank text. **Load more
sessions** pages through matching results. If another session changes the
page order while you browse, the console reloads the affected list. If the
order changes again during that refresh, it returns to the first page.
If a refresh removes the row you were using, keyboard focus moves to
**Load more sessions**, the first remaining row or **Refresh** for an empty list.
Changing the search starts again at the first page and clears the previous
results while the new results load. If **New engagement** or **Resume** fails
while results are loading, the console reloads the interrupted page and
keeps the reason for the failure visible.

Conversations saved before the separate verbosity and approval settings were
introduced also appear. Their legacy autonomy preset supplies those settings;
files with neither setting nor a preset use normal verbosity and normal
approvals. Opening or listing a conversation does not rewrite its transcript.

Select a session to expand it in place, showing its saved mode, approval
setting, and model, with a **Resume** button in the selected row itself. The
button reads "Current" for the open conversation and "In use" for one held by
another tab. Resume restores the saved conversation, operating mode,
verbosity, approval setting, workspace, inventory, and findings. It keeps your
currently selected provider and model; it does not generate a response or rerun
tools just to open the conversation. Before switching, the console checks that the saved
history, tool schemas, and findings fit the active model with room for its reply.
If they do not fit, choose a larger-context model and retry; your current
conversation stays open and neither transcript is changed. With no active
provider, this check runs when you select a model instead. Resume restores
**Context** and **Session total** from saved usage. Starting a new conversation
resets both counts. Finished agents are not restarted, and old
session-only approval rules are cleared. Saved `yolo` engagements restore their
approval mode directly.

If a saved session ends during a tool call, resume supplies a missing-result
notice for that call so the provider can continue reading the conversation.
Its execution outcome stays unknown: the tool may already have made changes.
Resume does not rerun it or rewrite the original transcript; inspect saved
evidence and target state before retrying remediation. In the resumed
conversation such a call is marked **result unknown** and stays outside the
collapsed groups. Streamed provider failures
appear as errors instead of silently finishing a turn with no answer. A provider
error names the HTTP status and, where you can act on it, a next step such as
checking the API key; when OpenAI refuses a Codex request under its access
programs, it names the next step, such as `/daybreak on`. The provider's own
response text can echo request content, so it goes to the server log instead of
the browser.

Recent messages appear first. Blank chat messages do not take up a slot on
the page. Activity entries and incomplete reply notices remain visible.
**Load earlier messages** appears only when
the saved transcript has older messages to display. It reads from the copy
opened when you resumed the conversation. The button is unavailable while
the console is busy, disconnected or already loading a page.
If you switch tabs while earlier messages load, the console adds them
when you return to Conversation and keeps your place in the transcript.
Saved tool calls appear in the same rows and groups as during the live turn,
without their run times. Expand one to read its parameters and saved result. Long
messages, parameters and results have explicitly clipped previews, while full
messages and provider replay data remain in the saved engagement and model
history. Conversations above 20 MiB must be opened
in the CLI. Existing compaction summaries are preserved; resume cannot recover
messages previously replaced by compaction.

Use **New engagement** to start fresh without deleting the previous conversation.
The new conversation is saved when you send a message or save an inventory item.
Send or clear message drafts and save or cancel resource edits before
switching. Switching waits for chat, provider changes, and active agents to finish.
If **New engagement** or **Resume** fails, the current conversation stays open.
Keyboard focus stays on the button so you can press Enter to retry.
The same engagement cannot be
opened by two browser connections to this server at once. This guard is local to
the server process: avoid editing the same engagement simultaneously through the
CLI or another server process.

If the WebSocket disconnects, the visible transcript stays readable. Reload the
page and resume the saved engagement to continue.

## Providers and models

Use the provider and model selector inside the message composer to choose a
configured provider, search its available models, and apply a selection to the
next message. The console uses the same saved credentials and configured
endpoints as the CLI. Providers that still need credentials are marked as
unconfigured; open **Manage providers** in the selector to set them up.

The **Effort** selector beside it sets how much the model reasons, from the next
message on. It is unavailable while Kerkov is working. See
[Reasoning effort](providers.md#reasoning-effort).

Enter an API key for Anthropic, Gemini, NVIDIA, OpenRouter, or DeepSeek, or set
the HTTP(S) server address for Ollama, including a reverse-proxy path prefix
such as `https://host/ollama`. Leaving the key field empty keeps the
existing credential; saving with a blank key field does not copy an environment
key into persistent storage. A session-only key can still be saved without
retyping it. **Test connection** checks the submitted settings without
saving them. **Save setup** validates before saving; use the model picker
afterward to activate a model. A failed test or save keeps the current model.
Connection checks can make a small model request and consume provider tokens.

**Save for future sessions** stores keys through the shared protected credential
store (OS keyring or the private local-file fallback), and stores the Ollama
address in user settings. If credential persistence is unavailable, the console
reports that the key is available only for the current browser connection.
Unsaved keys are isolated from other tabs and discarded on disconnect. Keys are
never returned to the browser or placed in browser storage.

To use any other OpenAI-compatible server, choose **Custom** and enter its URL,
model ID, context window and, if it needs one, API key. Check **The service
caches repeated prompts** if it offers prompt caching. Keys are kept per
server, so changing the URL never sends the previous server's key, and a blank
key field sends `CUSTOM_API_KEY` only to its own `CUSTOM_BASE_URL`. Leave the
context window blank to use the size the server reports.

If a configured custom endpoint's model list fails to load, choose **Retry**
or type a model ID into the search box. Select the **Use** row for that ID,
then **Use model**. Kerkov checks the model with a short request before
switching. A failed check leaves your current model and conversation intact. See
[Custom endpoints](providers.md#custom-endpoints).

For Codex, select **Sign in with ChatGPT**, then **Continue to ChatGPT** to
authorize in a new tab. Return to the console and choose a Codex model after
sign-in completes. OAuth tokens stay in the protected local Codex state file;
the browser receives only the sign-in link. You can cancel or retry a sign-in;
the callback wait expires after five minutes and closes on disconnect. Start
sign-in after existing requests and agents finish. Chat and inventory stay
usable while you finish sign-in: closing the provider dialog keeps sign-in
running. A persistent sign-in notice lets you reopen its controls or cancel.
After authorization, the credential save waits
for the current chat turn and running agents. The panel confirms authorization
and shows that wait; Cancel remains available. Only the final save briefly
blocks changes. Each new sign-in requires
a new refresh token from the authorization server. Use a browser
on the same computer as Kerkov for the local callback to work. If the callback
port is occupied by another sign-in, finish it first and retry.

**Use your ChatGPT plan** is a second Codex sign-in, in preview. Choose
**Continue with ChatGPT**, allow plan use, then choose a model. While it is
active, **Using ChatGPT plan** appears by the model picker with a **Manage usage**
link, and changes to **Usage limit reached** when OpenAI refuses a request for
that reason. If you are signed in both ways, **Use this sign-in** changes which
one Codex uses without signing in again. See
[Sign in with a ChatGPT plan](providers.md#sign-in-with-a-chatgpt-plan).

Switching keeps the conversation, assets, findings, token usage, and completed
agent reports. Kerkov validates the selected model before activating it and
updates the conversation's context budget. A failed or timed-out request leaves
the current provider and model active; use **Retry** to reload a failed catalog.
When history is too large for a smaller model, the current provider summarizes
older messages before the switch is applied. This can use model tokens and has
a separate three-minute timeout. Errors identify when the current provider
cannot summarize the history. If the shorter history still cannot fit or
Kerkov cannot save it, the current model and original history stay active.
Usage still includes the work spent on the summary.
Tool exchanges are translated for the selected provider.
Use **Refresh** beside Model to reload the catalog. For **Custom**, the
picker keeps your active model selected even if the server omits it from
the list. If you set up a different endpoint, the picker suggests the model
you configured there. The current session stays on the old endpoint until
you choose **Use model**.
Connection validation can make a small model request and consume provider
tokens; these checks do not send conversation history.

Model switches apply to this browser session. Use **Save as default** for the
selected provider and model to use them in future sessions, including the CLI.
The selected setup must also be available in future sessions. If its key or
Ollama address is temporary, first use **Save setup** with **Save for future
sessions** enabled, then save the default. A failed setup save leaves the
previous default unchanged.
Explicit environment or `.env` values still take precedence over saved defaults;
the console shows a warning when those values override the saved choice. If
your `.env` was copied from an older template, remove or comment out its
`LLM_PROVIDER` and `DEFAULT_*_MODEL` lines to use saved defaults.

Switching and saving provider changes are unavailable while a message, inventory
save, or agent is working. Wait for a provider change to finish before sending
another message or changing mode.

## Resource profiles

Select an asset or target and choose **Open resource profile**. The network map's
**Open asset profile** and **Open target profile** links open the same view.
Profiles are scoped to the current saved engagement and use the shared ledger;
opening one does not call the model, run a scan, or create a second database.

The header shows the resource address, its asset/target roles, the latest linked
record update, and the latest explicitly timestamped connection observation.
Unknown times remain unknown. One normalized resource identity has one profile,
including when it has separate asset and target records with different names,
environments, tags, or notes. **Edit this role’s details** edits that role's record.

- **Overview** shows saved context, host details, technologies when recorded,
  and counts of services and findings.
- **Services & connections** shows recorded ports, service versions, and
  incident graph connections. Follow a related resource link to open its profile.
  Declared connections remain labeled unverified; derived URL-host links are not
  connection tests.
- **Findings** shows severity, status, descriptions, remediation, and linked
  evidence when these fields have been recorded. Missing severity/status remain
  unknown. An empty list does not establish that a resource is secure.
- **Activity & evidence** shows current linked ledger records in order of last
  update, with creation/update times and evidence previews. It is not a scan log
  or a version history: overwritten or retracted entries are not retained here,
  and scans without linked ledger records do not appear.

Host details and services match an explicitly recorded `host`, `ip`, or `hostname`
to the resource's exact normalized address. Findings also match an origin-only
URL resource when their `host` is an endpoint on the same scheme, host, and port.
URL resources with a path and repository resources still match exact addresses;
path case is preserved. A domain does not inherit an IP's
findings through DNS, and a URL does not inherit every finding on its host.
Unassigned findings stay in the ledger without being guessed into a profile.

**View evidence** previews only an artifact currently linked to a displayed
record or connection in this profile. Previews are plain text, limited to 32,000
characters. Sections show at most 200 records, indicate clipping, and retain full
counts; use the ledger and `recall` for the complete data. Profiles refresh with
inventory updates as the main conversation and agents record facts. After a
disconnect the last received profile stays readable with controls disabled.

**Investigate** appends the selected resource's context and its ledger profile
handle to your existing conversation draft. Its instruction is separate from
saved resource notes and asks the model to confirm the kind/value before
trusting the engagement-local ID, including if you switch engagements while
keeping the draft. Review and send the draft yourself.
The same profile is available to CLI conversations and agents through
`ledger` with `op="profile"` and an asset/target `entry_id`. No separate CLI
profile screen is needed.

## Compliance

In **Conversation**, type **run compliance** or `/assess`. Check the host
and port on the card. Choose a [supported profile family](../reference/tools/compliance.md#openscap-community-profiles)
from **Benchmark**, then choose **Find matching profile**. Selecting a benchmark
alone does not contact the host. Check the detected OS and profile before
starting the scan. **Other profiles** opens the profile library.

To scan with the current profile, choose **Start assessment**. **Review
setup** opens the profile and connection settings. For a prepared profile
with a paired role, **Automatic fixes** is a separate action. Read the
whole-role warning before choosing it. Asking for an assessment in chat
never approves a tool or applies a fix.

Use `/assess review` to inspect saved checks or `/assess fix` to find a
host with fixes to review. To narrow either list, include a host and SSH
port, for example `/assess fix 192.0.2.1:2222`. Choose by endpoint,
benchmark and time. **View fixes** opens the saved result. Use
**Automatic fixes** to start the sequence or select individual fixes.

To repeat a scan, type **restart compliance** or `/assess restart`. Pick a
saved assessment and choose **Restart assessment**. You can also use
`/assess restart 3f9c2a` with a unique run ID prefix of at least six
characters. Immediately after a failed assessment card, **try again** or
**restart assessment** offers that specific run. After another reply those
phrases go to the assistant as usual.
Questions such as **Why did compliance fail?** stay in chat.

**Compliance** is under **Workflows** in the sidebar. The welcome screen's
**Compliance** card opens the same workspace, and host resource profiles
have a **Make compliant** shortcut. From **Assets & targets**, select an IP
address or domain and choose **Set up SSH** to open its connection fields.
Use key and trusted host file paths on the controller. Never paste a private
key or password. **Done** returns to setup without starting a scan.
Use the **Host** picker above setup and
results to switch to another host. Switching opens setup for that host and
retrieves its recorded SSH access. The selected benchmark carries over within
the engagement. A new engagement starts with the default baseline.
**Add host** opens the inventory form and
returns to Compliance with the saved host selected. **Scan host** opens
Conversation with the assessment. Kerkov uses the sole recorded host when
available. If there are multiple hosts or SSH endpoints, choose one in
Conversation. If the engagement has no host, enter its hostname or IP address
there and Kerkov records it for you. SSH access lookup, scan approvals,
progress and Stop stay in Conversation.

If the lookup fails or an endpoint is missing details, choose **Review SSH
settings** on the card. Compliance opens **Customize** at the first missing
field. Complete the connection, choose **Done**, then select **Scan host**.
Entering the details alone does not start a scan. When the assessment ends, choose
**Review checks** or **View assessment results** to open the saved report in Compliance.

If a scan failed, stopped, or was blocked after the profile was saved, choose
**Restart assessment** on the Conversation card or the saved result. This
starts a new scan of the same host, SSH endpoint and saved profile under the
usual approval rules. It leaves the earlier result intact and runs no fixes,
even if you previously selected **Automatic fixes**. To change the connection
or use a different profile, edit the setup and choose **Scan host** instead.
If no profile was saved, start a new assessment from setup.

The workspace lists each normalized
IP/domain host once, preferring its asset record when both roles exist.
The terminal runs the same workflow and reads the same saved runs through
[`/workflow compliance`](../reference/tools/compliance.md#terminal-workflow).

Setup runs from **Host** to **Profiles** to **Assessment**. Check the supported
platform on the profile card. For example, **SSH essentials** supports Debian
and Ubuntu. For RHEL 9, select **DISA STIG · RHEL 9** for OpenSCAP
or **RHEL 9 STIG** for the MITRE assessment.
Use **Search profiles** to find a benchmark by platform,
version, or service. The source filter shows built-in, community, or local
profiles and keeps your current selection and connection details.

The highlighted action follows your current step. For example, after a failed
STIG check, choose **Review source & failed checks** in Conversation to inspect
the role and evidence before previewing changes. **View assessment results**
opens the full report. A failed Ansible task highlights **View Ansible log**
when a log is available. Earlier cards stay available for reference.
Highlighting never starts a task or grants approval.

**Customize** opens the SSH key-file references, profile settings, remediation
options, and **Profile imports** for GitHub URLs. **Done** closes it while
preserving your edits. **Complete missing settings** opens and focuses the first
missing field. When hosts share an address, choose the intended port
from **SSH endpoint** beside **Host** before scanning. Saved results show the
port they assessed.
Available settings do not confirm access: the workflow checks the connection when
it runs.

#### Import community fixes

Open **Community fixes** from the profile picker. Search by platform,
benchmark, or publisher, and filter by benchmark family or local availability.
Choose **STIG-aligned** for AlmaLinux and Rocky Linux. **DISA STIG** lists
the separate DISA profiles. For a **mapped (partial)** profile on Debian
or Ubuntu, start with a scan. Kerkov offers individual tasks from the
target OS after assessment and excludes the full playbook from this library.
**Import** verifies and caches the source and immediately shows its entry
point, hashes, and source preview. Imported items can be reopened with
**Review playbook**.

#### Preview and apply community roles

For a failed DevSec Linux, SSH or NGINX assessment, or an eligible
Ansible-Lockdown STIG profile, the Conversation card offers **Preview whole
role**. From a saved assessment, choose **Review community fixes** to open
the same controls. The assessment must come from a verified catalog download,
use root or noninteractive sudo, and have at least one confirmed failure.
The controller needs Linux, macOS or WSL, Ansible, and execution enabled.

**A whole role can change settings beyond the failed checks and interrupt
SSH access.** Review the platform, role defaults and recovery options first.
Preview uses Ansible check mode, which can still make changes. Some upstream
tasks do not support it.

1. Choose **Preview whole role**. The console prepares the pinned source and
   required collections, reassesses the same host, and runs the role in check
   mode if failures remain. **Review source & failed checks** shows the
   evidence and lets you inspect the source separately.
2. Review the predicted changes in Conversation. If a manual preview shows
   role warnings, choose **View Ansible log**. The preview omits the middle
   of long logs. Check the full saved log if needed. After reviewing the warnings,
   choose **I’ve reviewed the warnings · Back to preview**. This highlights
   the next action on that preview without approving or applying changes.
3. Choose **Apply whole role & verify** to recheck the host and reviewed
   files, run the role, and assess the same profile again.
   The final assessment shows remaining
   failures and inconclusive results. If verification is interrupted, check
   the host before retrying.

To start the sequence from a prepared community profile, check the SSH
username, host and port and read the whole-role warning. Choose **Automatic
fixes** to scan and continue to preview, apply and verification when checks
fail. **Scan host** stops after assessment. On a failed result, choose
**Automatic fixes** to continue or **Preview whole role** to stop for review
before applying. Each choice applies to one run. The current approval
mode still governs each tool call. Stopping, disconnecting or a failed
preview cancels automatic continuation. Reopening a result never starts work.
The console reassesses the host before preview and apply. If no checks fail
but some are inconclusive, the role stays off. Review the latest evidence
for skipped checks, errors or waivers.

On RHEL, AlmaLinux, Rocky Linux and Oracle Linux 9 or 10, the DevSec Linux
role needs both `service` and `auditctl` to restart auditd. Preview checks
package availability. Apply installs missing helpers from `initscripts-service`
and `audit` (version 9) or `audit-rules` (version 10) using the target's
configured repositories before hardening.

The active card shows elapsed time, including waits for approval. After
verification, compare the failed checks before and after the change. Expand
the task list for examples and open the result for complete evidence.

For profiles without a paired role, **View fix guidance** shows failed checks,
assessment errors and available publisher guidance in Conversation.

#### Select OpenSCAP fixes

Run a [catalog assessment](../reference/tools/compliance.md#openscap-community-profiles)
as root or with noninteractive sudo. If checks fail, choose how to proceed.

- **Automatic fixes** previews eligible failed checks, applies the saved
  selection after a fresh scan and verifies the result. Tool approvals still
  apply. Only reviewed, low-disruption tasks without a reboot qualify. Examples
  include package installation, audit rules and log settings. Login and firewall
  policy changes stay out. An empty selection stops before Apply.
- **Review checks** opens the evidence without applying changes. Use **Review
  new failures** when verification shows new findings. Installing a package
  can make previously skipped checks applicable.
- **Choose individual fixes** opens the list so you can choose a different
  set and review it before applying.

If a new OpenSCAP scan finds only failures outside the automatic fix list,
**Review checks** becomes the primary action. You can still choose individual
fixes. Older saved scans may need a preview to determine availability.

For example, installing auditd can activate six audit checks. When all the
selected fixes pass and the only new failures were previously inapplicable,
you may see **Fix 6 newly applicable checks**. The number counts only eligible
fixes. Choose it to start a separate preview, Apply and verification using
the rescan. The first pass never starts a second pass on its own. If a
previously passing check fails, review the results before trying more fixes.

On RHEL 9, **DISA STIG · RHEL 9** supports automatic and individual fixes.
The MITRE **RHEL 9 STIG** profile uses the [whole-role workflow](#preview-and-apply-community-roles).

The first preview lists eligible failed checks. **Previous assessments** shows
**Choose fixes** for that list and the number of selected checks for later
previews. The short run ID distinguishes previews of the same size.
You can return to a preview through
**Open saved preview**. Under **Choose fixes**, filter by title or rule ID
and select individual checks. The counter includes selections outside the
current filter. Clear the filter to review them before choosing
**Preview selected fixes**. Kerkov generates a per-run playbook that keeps the
publisher's package and service fact-gathering tasks in their original order.
Conversation shows
the planned tasks and checks that need manual review. The plan lists pinned
Ansible modules when selected fixes use them. Kerkov downloads and verifies
those modules on the controller the first time it needs them. Preview reads the
saved evidence without running tasks on the host.

Choose **Apply fixes** on the preview card to start the reviewed workflow.
Kerkov rechecks the same SSH endpoint and confirms the selected checks still
fail before Ansible runs under the current approval mode. It then reassesses
with the same datastream. Fixes that disable the active root SSH login,
require a sudo password for a sudo-based connection, or can expire the SSH
account stay in manual review. Fixes that require unreviewed modules or lack
a matching rule also stay in manual review.

#### Build your own profile

Select **New profile**, name it, and add the checks you want to run. The builder
supports file existence, ownership and permissions, package presence or absence,
and whether a service is enabled or disabled. Enter an absolute Linux file path
or the package or service name. For a permissions check, use a four-digit octal
mode such as 0644. Save the profile to add it to **My profiles**. You can edit it
there and scan it using **Scan host**. Custom profiles collect evidence, and
saved scans retain the checks from the revision they assessed.

#### Choose a profile automatically

To enter a new host, choose **+ Add host** and fill in the resource form.
**Add resource** saves the host and returns to Compliance.

In **Profiles**, choose a **Benchmark** to narrow the library. For example,
select **PCI DSS** to see only PCI DSS profiles. Choose a specific profile
to scan directly, or let Kerkov match the host to a profile. **All profiles**
restores the full library. **Recommend a profile** defaults to **General
Linux hardening** when no benchmark is selected.

**Find matching profile** uses the selected SSH endpoint and its
recorded access to read the host's Linux release under the current approval
mode. Conversation shows the detected platform and recommended profile.
For eligible community profiles, **Automatic fixes** lets you continue
in Conversation. If the profile is new, review the commit and dependencies
before choosing **Download, scan & fix automatically**.
Choose **Review recommended profile** to return to
Compliance, prepare the profile if needed, then choose **Scan host**.
For an OpenSCAP recommendation,
choose **Scan with recommended profile**. If the catalog lacks
a matching profile for the chosen benchmark, choose **Review assessment setup**.
Change the highlighted **Benchmark** or select a compatible profile
manually. Reviewing setup does not run another probe or start a scan.

The recommendation depends on the host release, installed tools and benchmark.

| Benchmark | RHEL 9 | RHEL 10 | Ubuntu 24.04 LTS with OpenSCAP and Python 3 |
|---|---|---|---|
| CIS Linux | CIS Level 1 Server | CIS Level 1 Server | CIS Level 1 Server |
| DISA STIG | DISA STIG with OpenSCAP and Python 3, otherwise MITRE RHEL 9 STIG | DISA STIG | DISA STIG |
| PCI DSS v4.0.1 | PCI DSS v4.0.1 | PCI DSS v4.0.1 | PCI DSS mapped (partial) |
| CIS Level 2 Server | Supported | Supported | Supported |
| NIST SP 800-171 Rev. 3 | Supported | Supported | — |
| HIPAA Security Rule | Supported | Supported | — |
| BSI SYS.1.1 and SYS.1.3 | Supported | Supported | — |
| ACSC Essential Eight | Supported | Supported | — |
| ANSSI BP-028 Intermediary | Supported | Supported | — |
| IEC 62443-4-2 SL2 | Supported | — | — |

Debian 12 and 13 support CIS Levels 1 and 2, ANSSI BP-028 Intermediary and partial mappings for STIG and
PCI DSS. A **mapped (partial)** profile covers only checks that the selected
benchmark and the distribution share. The prepared plan records the reference
profile and rule count. Use **Automatic fixes** or **Choose individual fixes**
as usual. See [mapped profile coverage](../reference/tools/compliance.md#mapped-profile-coverage)
before using these results as evidence.

AlmaLinux and Rocky Linux
9 and 10 support both CIS server levels, STIG-aligned, PCI DSS, HIPAA, BSI,
Essential Eight and ANSSI with automatic fixes. IEC SL2 covers version 9.
NIST Rev. 3 covers AlmaLinux 9 and both Rocky Linux releases. STIG-aligned profiles use RHEL content adapted by the
distribution. **General Linux hardening** remains a separate DevSec role.

On Ubuntu 24.04, Debian, AlmaLinux and Rocky Linux the read-only probe checks for executable `/usr/bin/oscap` and
`/usr/bin/python3`. If either is missing, CIS uses the distribution-independent
DevSec assessment. On Ubuntu 24.04, STIG then uses the MITRE profile with its optional whole role.
To enable individual fixes, [provision the scanner](../reference/tools/compliance.md#provision-a-missing-scanner)
and make sure Python 3 is available before repeating detection.

You can also choose **Sort by OS** or **Sort by name** in the profile picker,
search for a benchmark and release, such as **CIS RHEL 10**, and
select **Scan host**. For [catalog OpenSCAP profiles](../reference/tools/compliance.md#openscap-community-profiles),
the controller verifies the latest stable upstream release on first use and
checks for updates every six hours when used. Distribution RPMs have separate
verified versions. [Saved scans and their fixes](../reference/tools/compliance.md#scap-content-updates)
keep the same content through verification. The approved scan checks the target's distribution
and release and uses its installed OpenSCAP scanner. Use
[individual fix selection](#select-openscap-fixes) to review the changes.

For a reviewed SCAP benchmark, select **SCAP datastream**, enter its local path,
and choose **Inspect datastream**. The controller computes the SHA-256, lists
profiles from the default checklist, and checks whether Ansible is available.
Select a profile and enter the target distribution and version. The approved
assessment checks SSH access, target prerequisites and OpenSCAP. If the scanner
is missing, request its installation separately in chat. See the
[OpenSCAP workflow](../reference/tools/compliance.md#assess-with-openscap).

After a saved assessment loads, setup collapses into a host/profile summary.
Choose **Edit setup** to review or change it. **Close setup** brings back
the saved result actions without starting a scan. Restarting the saved
assessment uses its original settings. The result shows evaluated, passed,
failed and errored counts. OpenSCAP lists not-applicable and unselected rules
separately. Failed checks appear first with readable names and a single **Result**
column for assessment-only runs. Select a check for its full ID and saved evidence.
Preview/apply workflows retain their before/after comparison.
If an assessment stops before it records any results, the empty checks table
and filters stay hidden. Open **Run details** to review the recorded reason
and readiness checks.
Select the passed, failed, or error count to filter loaded checks by that outcome.
**Clear check filters** restores the full list. Search, filter, or page through
the verified evidence. **Outside profile** shows OpenSCAP rules the selected
profile did not run. Older runs without original evidence references show
their saved summary.

**Run details** contains preflight readiness, plan hashes, evidence paths and logs;
preflight messages describe checks performed before execution. **Previous
assessments** holds run history. Both sections stay collapsed until opened.
**Download HTML report** exports the saved result. **Download JSON report** is
under **Run details**. **Rescan saved profile** reassesses the saved snapshot
using the existing approval flow. When editing setup, check the host and
profile on the saved result before choosing a fix action.

Two paired assessment/remediation baselines ship with Kerkov:

| Baseline | Supported hosts | Included checks and fixes |
|---|---|---|
| Linux account protection | Debian / Ubuntu | Four controls for ownership and modes on `/etc/passwd`, `/etc/group`, `/etc/shadow` and `/etc/gshadow`. |
| SSH essentials | Debian / Ubuntu with running systemd OpenSSH | Five global daemon settings: empty passwords disabled, rhosts ignored, X11 forwarding disabled, at most 4 authentication attempts, and positive login grace of at most 60 seconds. |

The built-in choices need no profile directory, playbook name, saved automation
profile, or inventory alias. **SSH connection** holds the login user, port,
private-key file and trusted `known_hosts` file. Use file references on the
Kerkov controller, not key contents or passwords. Privileged checks require root
access or noninteractive sudo; the assessment sudo request defaults on and can
be turned off for an appropriate root connection. Connection fields stay in
memory while using the selected host, survive baseline changes, and reset when
the host identity or engagement changes. Conversation drafts are preserved.
For host-published SSH ports on a local Docker daemon, keep the asset as
`127.0.0.1` / `localhost`: the scanner handles the Docker network boundary while
retaining that address and port for host-key verification and recorded identity.
This works with both native Linux Docker and Docker Desktop under WSL.

If Docker blocks an assessment, the conversation card and the saved result
show what to check on the controller. Start Docker Desktop or the local
service as needed. In WSL, confirm integration for the distribution running
Kerkov. Choose **Check Docker** to test the connection. It runs a read-only
`docker info` check with a ten-second timeout. It leaves the host and settings
alone. A successful check replaces the startup instructions with a ready
message and highlights **Restart assessment**. If setup is open, close it
to see the restart button. The next chat turn receives the latest recheck
outcome without raw diagnostics or a change to the saved result. A new
assessment or engagement clears the update. Choose **Restart assessment**
to run the checks again with the saved profile and normal approvals.

To revisit a specific assessment, open it in **Previous assessments** and
choose **Ask about this result**. Kerkov adds an editable question to your
conversation draft. It includes the run reference, host, profile, known failure
cause and any new control counts available for that run. Raw logs and SSH
file paths stay out of the question. Review it and press Enter when ready.
Opening the draft makes no model call and runs no assessment.

If an assessment cannot connect, choose **Review SSH settings** in the
conversation to check the selected host's connection before starting a new run.
This button opens the relevant field without retrying. The Cinc scanner runs
inside Docker, so a VM reachable from the controller may still refuse the
container's connection. Check the VM's SSH port and the Docker network route.
Kerkov leaves firewall rules and trusted host keys unchanged.

Recorded access is retrieved automatically when a host is selected. A unique
matching SSH credential fills the username, explicit port, key-file reference,
trusted known-hosts reference and recorded sudo setting. Multiple endpoints need
an explicit choice; manual connection edits are kept. Refresh reads newly recorded
facts without starting a scan or authenticating. Only file references reach this
form, never credential secrets, passwords or private-key contents.
Numeric port strings and `true`/`false` sudo strings are accepted. Invalid optional
values are ignored while valid details remain available to review and complete.
Learning the first port enriches a portless SSH entry; distinct recorded ports
remain separate choices.

If the connection details are only in the conversation or earlier container setup
output, use **Find known access** inside SSH connection. This starts an assistant
lookup through the existing conversation, credential ledger and `recall`, and asks
it to record confirmed SSH references for automatic retrieval. It does not start
containers, create keys, add host-key trust, scan or apply fixes. Missing file
references remain missing; password-only access is not converted into key access.
Choose **Make compliant** after the connection has been recovered.

For setup workflows, record a `credentials` entry such as:

```json
{
  "kind": "ssh",
  "host": "192.0.2.10",
  "username": "audit",
  "port": 2222,
  "private_key_file": "/home/operator/.ssh/lab_key",
  "known_hosts_file": "/home/operator/.ssh/lab_known_hosts",
  "sudo": true
}
```

Retrieval matches the exact normalized IP/domain in this engagement tree,
including facts recorded by setup agents. It does not infer credentials from
container names, DNS/deployment relationships, or published-port mappings. Raw
keys stay in their existing files; normal approvals still govern execution.

- **Scan host** checks the selected baseline without requesting remediation.
  When you select a community InSpec profile, Kerkov checks the repository or
  verifies the downloaded copy. Review the commit and dependencies under
  **Assessment** and choose **Download & prepare** if needed. Once the profile
  is ready, choose **Scan host**. Both steps use the current tool approvals.
  Later scans use the prepared copy. Use **Customize → Profile imports** to
  validate your own public GitHub URL
  or explicitly update a prepared profile. A failed update keeps the previous
  copy. See [catalog and URL downloads](../reference/tools/compliance.md#catalog-and-url-downloads).
  **Existing InSpec project** accepts downloaded or local projects, including
  prepared offline dependencies. Enter the project directory and any inputs
  file; Ansible settings are optional for assessment. See
  [reusing an existing project](../reference/tools/compliance.md#reuse-an-existing-profile-project).
- After a scan finds failed checks with paired remediation, **Preview fixes**
  opens Conversation and requests Ansible check mode. The preview card identifies
  the SSH endpoint, shows tasks that Ansible predicts will change, and lists the
  proposed settings for failed built-in checks. Check mode can still make
  changes. **View preview evidence** opens the saved run, where you can open the
  Ansible log. If Ansible fails, the card marks the estimates as partial,
  shows up to three reported task names where available, and offers **View
  Ansible log**. Long log previews keep the beginning and the final recap.
  For STIG roles that report manual warnings, **View Ansible log** is also
  available on a successful run. In a saved result, select **View Ansible log**
  beside a failure or warning to jump to the log and final recap. If the
  connection drops, reopen the saved result and retry the log without
  repeating Apply. The result shows the warning count separately from failed
  checks. If the role defers a required reboot, plan the restart with the host
  owner and use **Rescan saved profile** afterward.
- **Open saved preview** reopens a preview in Conversation. Select **Apply fixes**
  on its conversation card. The workflow validates the same endpoint, settings
  and file hashes, assesses before applying the paired playbook, then verifies
  against the same profile snapshot. The remediation card shows tasks Ansible
  reported changing and the follow-up assessment outcome when available.
  If both apply and verification fail, the saved result shows both errors in
  order. A lost SSH connection after changes leaves the host state unknown.
  Check access and reassess before trying further changes.
  If a community role stops before Ansible starts, **Review preview again**
  returns to the current preview for a manual decision. An interrupted or
  uncertain apply needs a fresh assessment before another attempt.

Preview checks Python 3 for built-in and custom Ansible fixes. The RHEL 9
STIG role also checks its RPMs and service units. Preview leaves missing
packages uninstalled. Only an approved Apply can install them, using the
host's configured sources. There is no additional setup question.

If a missing prerequisite prevents the playbook preview, **Apply prerequisites
& verify** installs only what is needed. Choose **Preview fixes again** to
review the actual changes before applying them. The host needs root or
noninteractive sudo access. If a package cannot be resolved, check the
host's trusted repositories and repeat the preview.

The account baseline applies `root:root` / `0644` to passwd/group and
`root:shadow` / `0640` to shadow/gshadow. It refuses missing, linked or non-regular
files. The SSH baseline preserves root/password login, validates the proposed
configuration before writing it, and reloads the existing SSH service. Version
1.1 preserves stricter positive authentication limits rather than loosening them
to the defaults. It checks
global daemon settings; connection-specific `Match` overrides need separate
review. Both playbooks reject unsupported operating systems, require existing
target utilities; GUI remediation can bootstrap missing Python as described above.
These are focused technical
baselines, not complete CIS, STIG or PCI certification. See the
[built-in baseline reference](../reference/tools/compliance.md#built-in-baselines)
for their source and coverage.

**Your own baseline** exposes the existing Cinc profile and saved Ansible profile
settings for custom workflows. Custom remediation still requires its declared
playbook name and one exact host alias with matching resource/address/user/port.
Selecting a saved preview restores its original profile source path. The reviewed
snapshot remains evidence; substituting that snapshot path would change the plan
signature and prevent applying the preview.

Workflows use the current approval mode. The console runs OpenSCAP catalog
assessments and selected fixes, verified community profiles and their pinned
roles directly from your selections. Conversation shows tool activity and
results without waiting for a model response. OpenSCAP previews use saved
evidence and run no tools. Apply starts with a fresh assessment and checks
that the selected rules still fail before running Ansible. If an apply reports
an error after starting, the console still requests verification once because
the host may have changed. Stop or a denied approval prevents the next operation.

For model-driven workflows, assistant replies are visible during the run.
Their internal prompts and replies are saved as context for the model and are
hidden in the restored transcript. Open **Run details** or saved
assessment history to review the durable evidence. The conversation composer
becomes available again when the workflow ends.
The status line under the actions reports the saved outcome when a run ends, for
example **Assessment failed:** with the reason, rather than a generic finish.

**Before you run**, above the form, lists conditions that are known before any
connection details are entered. With `EXECUTION_ENABLED` off, or on a Windows
controller (use Linux, macOS or WSL), the run buttons are disabled. Compliance
works in both Blue and Purple with the current engagement. Red shows a mode
advisory and still allows runs. The list updates when the mode changes or a saved
engagement is resumed, and the server checks every prerequisite when a run starts.
Execution requires `EXECUTION_ENABLED`, Docker/Cinc and Ansible prerequisites;
see [assessment](../reference/tools/compliance.md) and
[automation](../reference/tools/ansible.md). For built-in remediation, the
assistant writes a unique, single-host static inventory in the engagement
workspace and calls the packaged playbook's copy in the initial assessment's
profile snapshot through the existing Ansible tool. The checks and fixes therefore
use the same snapshot, rather than rereading a mutable package source.
It retains the specified trusted known-hosts reference and strict checking.

Saved assessments and reviewed plans survive engagement resume. Select a history
entry to inspect its stages, readiness checks, evidence and control outcomes.
Select a control ID to open its before/after assertion details and remediation
mapping. Search all checks in verified evidence and filter by latest outcome,
Cinc impact or OpenSCAP severity. Sort by priority, impact or severity, title,
or ID, and choose 25, 50, or 100 rows per page. After verification, checks
missing from it appear as **Unassessed**. **Unresolved** includes failed, errored,
skipped, waived, empty, and unassessed checks. Select **Outside profile** to see
OpenSCAP rules the assessment did not select. If the evidence is unavailable,
the table can show the bounded saved summary. If verification finishes while the
report is being saved, the table retries automatically with the same filters.

After applying catalog OpenSCAP fixes, the console and terminal show how
many selected checks passed, still failed or could not be confirmed. They
show up to three selected checks and three new failures with their before and
after results. The summary uses the check title when available. The full
report also shows the rule ID. For example, installing AIDE can satisfy
one check and make its scan notification check apply for the first time.

After Apply, **Review new failures** filters the table to checks that failed
during verification and had a different result before Apply. Check the
**Before** column to distinguish a previous pass from a skip, error, waiver or
empty check. This comparison requires both complete evidence files and matching
target, scanner, profile and sudo settings. It excludes checks missing from
either report and rules outside the selected profile.
The comparison shows what changed without assuming a cause.

**Download HTML report** and
**Download JSON report** include every control from the saved evidence
regardless of table filters. HTML reports are self-contained and printable.
The download status appears beside the selected format. If a large transfer
is interrupted, reopen the saved result and retry the download. There is no
need to rescan the host. Assertion messages can contain sensitive target
configuration. These local details and downloads stay out of model requests.
See the [review and export limits](../reference/tools/compliance.md#web-workflow).

**Baseline verified** requires a matching successful
remediation and a follow-up assessment with the same SSH settings and profile
hash. Missing follow-up evidence, changed profiles, rejected requests, denied
approvals and failed remediation cannot produce that outcome. An initial passing
assessment can instead report **Baseline checks passed** when no fixes were run.
Failed, skipped, waived, errored and empty controls remain distinct. Saved raw
reports and manifests are the durable evidence; switching engagements clears the
current view and discards outstanding detail/download responses. These workflows
are assistant-driven, so review the actual calls and
verified outcomes in the Compliance panel.

If an assessment shows **Workflow incomplete**, expand **Workflow details &
evidence** to inspect the rejected call or execution error. Unset optional scan
arguments are omitted from the workflow prompt. The Codex provider preserves
optional tool fields so an InSpec assessment does not require OpenSCAP settings
or an inputs file. Plan matching and normal tool approvals still apply.

## Assets and targets

Open the **Assets & targets** tab beside Conversation, or use the inventory
summary below Operating Mode. Assets are resources you protect; targets are
subjects of an offensive assessment. These roles provide context and do not
change operating mode or tool approvals.

Add or edit a domain, IP address, HTTP(S) URL, or absolute local repository path,
with an optional name. Records use the same [ledger](../reference/tools/ledger.md)
as the CLI and agents. Saving the same type and value in the same role updates
the existing record; the same resource can appear independently in both roles.
Saving does not call the model. The first save starts an engagement if needed;
opening an empty inventory does not.

Select a record to inspect its details and preview any linked evidence.
Expand **More details (optional)** when adding or editing a resource to save an
**Environment** (128 characters), comma-separated **Tags** (up to 20 tags of 64
characters), and multiline **Notes** (4,096 characters). These details appear in
the inventory inspector and the map's saved resources. Clearing a field while
editing removes its saved value; the resource's address and role define its
identity independently of these details.

**Use in conversation** appends the resource's name, address, environment, tags,
and notes to your existing message draft so you can edit it before sending.
It does not send a message automatically. The inventory refreshes as the
conversation and its agents work.

Clearing the conversation or changing operating mode starts a fresh inventory;
the previous records remain in their saved engagement. If the connection closes,
the last received inventory remains visible but cannot be edited. Inventory is
unavailable when `KB_ENABLED=false` or the engagement knowledge base cannot open.

## Network map

Docker containers recorded by `container_lifecycle` appear as separate **Container**
cards, even when several labs publish ports on `127.0.0.1`. Confirmed access to a
published address, port, and protocol appears on the matching container card.
The route details retain the original host endpoint, evidence, and observation
time. Several containers sharing an IP stay distinct by their published ports;
ambiguous mappings leave the route on the host.

The shared host remains visible for unmatched services, unconfirmed port
mappings, or independent host context. When it only duplicates confirmed
container endpoints, the map hides its card and the redundant mapping lines.
Saved resources remain available in the container's details and inventory.
Choose **Containers** in the type filter to focus on labs; search also matches
their saved endpoint addresses.

Select a container to inspect its service, Compose scope, published TCP/UDP ports,
last-known running/stopped/removed state, readiness basis, timestamp, and log
artifact path. Saved endpoints link to their resource profiles for context,
findings, and **Investigate**.
Port mappings are not access routes and do not create observed-route arrows.
Docker state refreshes when the lifecycle tool runs startup, status, or shutdown;
changes made outside Kerkov require a new status call. Existing labs started
before this feature need a status call in their engagement to populate the map.


The **Network map** tab groups saved URLs and domains by their exact normalized
hostname. IP-literal URLs share a card with that exact IP. Different hostnames
stay separate even when their saved DNS answers share an IP. A DNS-only IP is
shown inside its host's details; IPs with access routes or other relationships
retain their own cards. Repositories appear in a compact list and in related
hosts' details instead of adding more nodes to the canvas.

Ledger `hosts` and `services` rows also draw: a host joins the card for the same
IP or hostname, so a machine recorded both as a host and as an IP target appears
once. A host recorded only in `hosts`/`services` has no asset/target role and is
excluded by the role filter. Its card counts recorded services and lists their
ports; the inspector shows the host record and each service. Recorded services
describe the host and never draw arrows: only `reaches` connections show how
hosts connect. Credentials, findings, and flags never reach the map.

Arrows show only explicit **reaches** connections, from their recorded source
to a destination host. Multiple services between the same directed pair share
a line; select it to see each protocol, port, service, observation timestamp,
and evidence reference. Reverse connections remain separate. A solid line
means all bundled services have observed evidence. Dashed lines contain at
least one declared, unverified service; the inspector shows each service's
individual status. Observations describe their recorded time, not live access.

**View from** selects a recorded origin, including explicitly named runners,
and shows only that origin's direct outgoing routes. **All origins** is the
default. The map does not infer transit paths, authenticated access, or routes
from DNS and deployment relationships. **No recorded route** means no incoming
access evidence is saved. With filters active, **No matching route** means no
incoming route matches those filters; other routes may be recorded. Neither
status means the host is unreachable. Record
access through the [ledger tool's connections section](../reference/tools/ledger.md).

Search by hostname, URL, saved name, DNS address, or associated repository.
Role and type filters match the resources inside each host. Direct connection
sources remain visible as context when their destinations match a filter.
Only routes to matching destinations are shown; keeping a source visible does
not show reverse routes to that source unless it also matches the filter.
Card status and service counts use visible incoming routes, and the inspector
lists visible incoming and outgoing routes. The header shows engagement totals;
the footer shows the visible hosts and routes.
Select a host to inspect its saved resources, DNS/deployment evidence, and related repositories. Use
**Open URL** to open a saved HTTP(S) endpoint or its profile action to inspect
the original record. Addresses whose host the browser would reinterpret, such
as `https://127.1/`, remain visible without an **Open URL** link.

Drag a host, origin, or container card to rearrange the map. Curved connections,
arrowheads, and service labels follow the cards. Card positions survive inventory
refreshes and filter changes within the current engagement view; opening another
engagement restores the automatic layout. Updates that arrive mid-drag apply when
the drag ends.

Drag the background to pan, scroll or use **+ / −** to zoom, and use **Fit** to
see the whole map. The canvas supports arrow keys to pan, **+ / −** to zoom,
and **0** to fit. Tab through hosts and routes and press Enter or Space to
inspect them. Selecting a host or route keeps the rest of the map at full
opacity. Click the background or press Escape to clear the selection and restore
the default highlights and inspector. Panning preserves the selection.

**Add resource** stays available in the map toolbar, including on populated maps.

The map refreshes with inventory updates from the conversation and its agents.
Until you zoom, pan, or move a card, refreshes re-fit the map to show new hosts;
afterwards they keep your view, and **Fit** shows the whole map again.
**Refresh** requests the latest saved relationships. Switching roles keeps the
map. Clearing the conversation clears the map. After a disconnect, the last
received map remains readable. The map requires the engagement knowledge base
to be available.

## Scripts

The **Scripts** tab beside Network map lists the scripts and proof-of-concept
code the engagement and its agents have written to the run workspace's `scripts/`
directory (`~/.kerkov/workspaces/<root-engagement-id>/scripts/`), where the mode
prompt tells the model to keep them. Other workspace files, such as scanner
reports and workspace approval rules, are not listed, and a `scripts/` that is
itself a symlink is ignored wherever it points. Files are listed by path
relative to `scripts/`; select one to view its contents with language-aware syntax
highlighting and a line gutter, and use **Copy** to copy the source. Filter the
list by path with the search box.

The view is read-only — it never edits or runs anything. Binary files are listed
but not rendered, files are read up to the first 512 KB, and at most 1,000 files
are listed. The contents are whatever the tools wrote, so a file may contain
harvested secrets or raw tool output; treat it as working memory, not a
sanitized report.

The list refreshes when a run or agent turn finishes and when the workspace is
created; **Refresh** requests the current files. When the selected file's size
or modification time changes, the view reloads it, and **Copy** stays disabled
until the new contents arrive. Switching roles keeps the current workspace.
Clearing the conversation or opening another engagement resets the view.
Scripts appear only once the engagement has started.

## Following agents

The **Agents** section below Session Context lists agents delegated in the
current conversation. Each row shows the agent's name, live state, and current
tool. Expand a row to see its task summary and iteration count. When a report
arrives, **Open report** shows its findings and next steps in a wider panel below
the conversation. In short windows, scroll between the conversation and the
report. The first pending approval comes into view without closing the report.
Opening a report does not consume it or prevent delivery to the main conversation.

When an agent finishes and nothing else is running, Kerkov continues the
conversation with its report. If a message is queued too, one run reads both. You can stop that turn like any other, and text in
the composer is kept. After you press **Stop**, or when you stop the agent
yourself, its report waits for your next message.

Clearing the conversation or changing operating mode settles its agents and
clears the panel. If the browser disconnects, active rows are marked
disconnected; previously received reports remain readable on that page.

Expand an agent and choose **Inspect output** to follow its recent conversation
and tool results. The panel also shows recent activity, including tool calls and
status messages. It refreshes while open and marks clipped output; inspecting
an agent does not consume its report or change the main conversation.

Use **Send instructions** to queue a message for that agent at its next iteration.
The confirmation means queued, not read: if the run finishes first, its activity
records how many messages went unread. **Stop agent** requests a graceful stop,
allowing a partial report before cancellation if needed. These controls work
while the main conversation is busy and leave sibling agents running. Stopping
an agent also cancels any child runs it is waiting on.
Finished or stopping agents cannot receive new instructions. On disconnect, the
last received output remains readable and controls are disabled.

Reviewing individual agent tool calls before execution still requires the CLI
(see the [agent subsystem](../concepts/agent-subsystem.md)).

## MCP servers

Each browser connection connects the [MCP servers](../reference/tools/mcp.md)
in `mcp.json` when it opens, before the console reports ready, and their tools
join the conversation as they do in the CLI: approved call by call, never saved
as rules, and given to agents only by a profile that names them. **Session
context** shows how many servers are connected and the tools they expose, in
the warning colour while any configured server is not connected. Startup
warnings and failed servers appear in the activity feed.

Each console tab has its own MCP connections. Switching roles keeps the
connections and server state. Clearing the conversation or opening another
engagement cancels outstanding MCP calls but keeps the servers connected.
Closing the tab or losing the connection closes them.

**Settings → MCP servers** shows each server's transport, connection state,
auth state and how many of its tools are exposed; expand a server for the
mapped tool names beside the originals and any tool skipped with its reason.
The panel loads when the console connects and with **Refresh**, including
during a run. It is read-only, and auth states name where a key came from
(`key (keyring)`), never its value.

Type `/mcp` (or `/mcp status`) in the conversation for the same server rows in a
reply card, or `/mcp list [server]` for those rows already expanded to their
tools. `/mcp connect [server]` re-reads
`mcp.json`, closes servers removed from it and connects one server or every
enabled one that is not connected; `/mcp disconnect <server>` closes one. Both
change the advertised tool list, so the next request rebuilds the provider's
prompt cache once; like any message, they are accepted only between runs. None of
these reach the model.

`/mcp prompts [server]` lists the prompt templates the servers offer, and
`/mcp prompt <server> <prompt> [name=value ...]` sends one as your message: that
one does start a run, which **Stop** can end like any other. Give every required
argument, since the console cannot ask for one.

The console uses keys and OAuth logins the CLI stored, but cannot enter them,
and it does not edit `mcp.json`: `/mcp key`, `/mcp login`, `/mcp logout`,
`/mcp add` and `/mcp remove` say to run them in the CLI. Afterwards,
`/mcp connect` in the console picks up the change.

## Configuration

Web-specific variables are listed in the
[configuration reference](../reference/configuration.md#web-console-kerkov-web):
`KERKOV_WEB_SECRET_KEY`, `KERKOV_WEB_ACCESS_TOKEN`, `KERKOV_WEB_ALLOWED_HOSTS`,
and `KERKOV_WEB_DEBUG`. The runtime boundary and threat model are described in
[Web architecture](../concepts/web-architecture.md).
