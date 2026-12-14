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

`kerkov` with no arguments and an interactive terminal asks whether to start
the CLI or the web console on first launch, and can remember your choice;
`--interface cli|web` overrides it. See the [CLI reference](../reference/cli.md)
for the flag and the `INTERFACE` preference.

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

Assistant responses appear as text arrives, in a single message that is updated
with the completed answer. Providers that do not send text chunks still display
their completed response. Set `STREAM_OUTPUT=false` to wait for whole responses
in both the web console and CLI; delegated agents do not stream.

Completed responses are rendered as Markdown: headings, lists, tables, code
blocks and links. While a response streams, it shows as raw text. Links open in
a new tab. Raw HTML in a response is shown as text, and images are shown as
links rather than loaded, so text steered by a target cannot run scripts in the
console or send data out through an image request.

Stopping during generation keeps the text already received and saves it as a
partial assistant message in the engagement. The console labels unfinished text
**Partial response**, including when a provider fails or the connection closes.
Text left visible after a provider failure or disconnect is a preview and may
not have been saved. Streaming leaves your scroll position in place when you
are reading earlier messages.

Slash commands typed in the composer (`/help`, `/clear`, `/mode`,
`/verbosity`, `/approval`, `/autonomy` and `/mcp`) never reach the model, except
`/mcp prompt`, which sends the server's prompt as your message. Each of the
others answers with a reply card under the command. The card has a coloured edge,
red with ✗ when the command failed, so it is not mistaken for the model's
answer. Approval picker changes appear in the activity feed with tool calls,
warnings and other background events.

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

Use **Red**, **Purple**, or **Blue** in the header to switch operating modes.
Switching modes starts a new conversation. The welcome shortcuts and pending
notices stay visible if you switch before your first message. The accent color
follows the active mode in both light and dark themes, including when you
resume an engagement.

Opening a workflow leaves the mode unchanged and waits for you to start a run.
Select **Session context** to collapse or reopen the session details and
approval controls.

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
sessions, shared with its agents. Clearing the conversation, changing mode,
starting or resuming another engagement, or disconnecting closes them.
**Stop** interrupts the current turn and leaves established browser sessions
available. A saved engagement restores its transcript, not live browser state.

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
`/clear`, `/mode` or a new engagement. The objective is saved with the
engagement and restored on resume. CTF targets Red mode; starting it in another
mode only warns, because changing mode starts a new engagement. It does not
start an HTB machine.

Setup requires working persistent credential storage because HTB helpers run in
separate processes. If `HTB_API_TOKEN` is already set in the server environment,
update or remove that override and restart Kerkov before saving a different token.
Opening the dialog reports whether a token is configured; verifying it again
checks whether HTB still accepts it.

## Proving Ground

Open **Workflows → Proving Ground** to browse two catalogs, set up a private
lab or control an existing one. Each catalog loads only when you browse it.
Browsing leaves the machines alone and does not change the CTF objective.

### Set up and start a new lab

Choose **Browse machines** or **Browse labs** and open an entry. For a new
container lab, Kerkov checks the configuration and Docker availability
before offering setup. If the check fails, choose **Check again** to retry
without starting anything. If the configuration is unsupported, the page
explains why. You can still [register an existing lab](#my-labs).

Review the setup panel before starting. It shows the platform running
Kerkov and the network a new lab will use. Each new VM gets a dedicated
VirtualBox internal network. Each new container gets a Docker internal
bridge without published host ports. The platform label describes the
server process, so a Windows browser can show **WSL** when the server runs
there. It does not identify the machine hosting the Docker engine.

Choose **Set up & Start** to download and run third-party software on the
computer hosting Kerkov. Only run images you trust. Use a dedicated lab
host with adequate disk space. The server needs `KB_ENABLED` and
`EXECUTION_ENABLED`.

On Windows, **Start Docker & set up** opens Docker Desktop if it is closed
and waits up to two minutes for the local engine. If Docker Desktop is
missing, **Install Docker & set up** opens WinGet for `Docker.DockerDesktop`.
VM setup also uses WinGet for a missing `Oracle.VirtualBox`. Review any installer,
license and administrator prompts on the computer running Kerkov. Kerkov
checks the installed program and continues automatically. If Windows
requires a restart, restart and retry setup. On other hosts, or if WinGet
is unavailable, install the runtime first.

The server uses the local Docker connection selected in its own environment.
Windows Python normally uses a named pipe. Linux Python in WSL normally uses
a Unix socket. With Docker Desktop's WSL integration, both can reach the same
engine. Opening the console in another browser does not change that connection.

Keep the tab connected. **My Labs** shows setup progress and offers
**Cancel setup**. If setup fails, read the reason and choose **Retry setup**.
If the search results have changed, reopen the entry to check it again.
The message stays in this session until you dismiss it, replace it with
a new attempt or switch engagements. Only successful setup adds the target
to the inventory and network map. Its row in **My Labs** shows the private
IP, power controls and **Map ↗**.

Once the runtime reports **Running**, choose **Local access** in the
completion notice or on the lab's row. **Copy name** copies the exact
runtime name, which can differ from the catalog title.

- In VirtualBox Manager, select the named VM and choose **Show** to view its console.
- In Docker Desktop, open **Containers** and select the named container.
  If you use another Docker client, select the same local engine as Kerkov.

These steps use the runtime's local management interface. Opening the
instructions does not change the network or give the runner a connection
to guest services. Check **Direct runner access** separately.

An open manual draft stays intact. **Resume draft** brings it back into
view. If you cancel while VirtualBox is cloning a disk, Kerkov waits for
the copy to finish before removing the partial lab.
Canceling lab setup leaves any installed runtime in place. Check for a
separate Windows installer window if you cancel during installation.

- **VirtualBox 7** supports DHCP guests in selected VulnHub OVA and ZIP
  releases with one standalone VDI or sparse VMDK disk. The download limit
  is 4 GiB and the extracted disk file limit is 16 GiB. Kerkov checks the
  published transfer checksum and clones the disk into a writable VDI.
  This includes read-only stream-optimized VMDKs in VirtualBox exports.
  Kerkov creates a new headless VM with 2 CPUs and
  2 GiB RAM, and reserves its IP on a dedicated internal network. **My Labs**
  shows the DHCP reservation as soon as VirtualBox starts the VM. A guest
  can receive that address without an entry in the VirtualBox lease database.
  Check the guest console in VirtualBox to confirm that the OS finished
  booting. A VM that needs special firmware, drivers or network settings may
  need manual setup.
- **Docker** supports one service with a prebuilt `vulhub/` image identified
  by a tag or digest. Setup reads and validates the manifest again. It
  allows a single literal time zone such as `TZ=Asia/Shanghai` or `TZ: UTC`
  and rejects variable substitution, other environment settings, builds
  and mounts. Kerkov creates an internal bridge, starts the container with
  no published ports and checks the assigned IP. It never runs the Compose
  file or applies its port mappings.
  For the Vulhub ActiveMQ 5.17.3 image, Kerkov uses Docker's init
  process to forward shutdown signals. When the image includes OpenJDK
  11.0.16, Kerkov also sets JVM sizing explicitly to work around a startup
  failure on some cgroup v2 hosts. Docker still enforces 2 CPUs and 2 GiB RAM.

After starting a managed container, stay in **Proving Ground** or **Network
map** for a status check after 15 seconds, even with **Auto-sync** off.
If the container exits with an error, check **My Labs** for its exit code
and Docker for the logs. **Start** reuses the saved container. To apply new
setup options to an older lab, save any work you need before removing it
and setting it up again.

**My Labs** and the **Network map** details show power, network attachment
and **Direct runner access** separately. The runner here is the computer
running the Kerkov server. **Running** means that the runtime reports the
machine is on. A reserved IP does not guarantee that the guest has booted
or that a service is ready.

- A VM with only a VirtualBox internal adapter has no direct connection to
  the host. On Windows, Docker Desktop keeps an internal bridge inside its
  own VM. With no ports published, the host has no direct access to the lab.
  Restarting a machine leaves its network settings in place.
- **Unverified** means that local settings alone cannot establish access.
  For example, an internal Docker bridge on a native Linux engine can behave
  differently from Docker Desktop. A group of containers can also use
  different networks. Kerkov does not contact guests or test their ports
  when you refresh status.

An internal network alone cannot guarantee that a third-party image is safe. See the
[Docker internal network behavior](https://docs.docker.com/reference/cli/docker/network/create/#network-internal-mode---internal)
and [VirtualBox networking guide](https://docs.oracle.com/en/virtualization/virtualbox/7.1/user/networkingdetails.html).

To retire a lab created here, click **Stop**, wait for **Stopped**, then
choose **Remove** and confirm. This permanently removes the managed VM and
disk or container and its anonymous volumes, its private network setup and
its inventory row. Docker may keep the downloaded image. Manually linked
machines have **Unlink** instead.

If VirtualBox saved the VM's memory, **My Labs** shows **Saved** and offers
**Resume**. The guest is inactive until resumed. To retire a saved VM you
own, choose **Remove** and confirm **Discard saved state and remove VM**.
This permanently deletes both the saved session and the VM disk. If Kerkov
cannot verify the saved file or finds additional snapshots, review the VM
in VirtualBox.

If Docker shows another container on the managed network, removal pauses.
After that container leaves the network, try again. If a previous attempt
already removed the lab container, **Retry removal** can finish removing
the private network and its inventory entry.

If removal stops after VirtualBox unregisters a VM, refresh **My Labs**
and choose **Retry removal**. Kerkov checks the remaining disk and settings
against the files it recorded before unregistering the VM. It leaves
replaced files and unrelated disks alone. A VM that disappeared outside
this removal process must be checked in VirtualBox.

### Virtual Machines · VulnHub

Choose **Browse machines** under **Virtual Machines** to see recent releases.
Search by name or author, then choose a machine for its OS, format, DHCP
setting and any published file sizes and checksums. **View on VulnHub** opens
the original page, which may include spoilers. Kerkov leaves walkthroughs
and release descriptions out of the console.

#### Reuse a VM or create a fresh copy

Opening a release checks for local VMs that Kerkov created for that release
in other engagements. If there are several, select one by its private IP and
power state.

- **Use existing VM** links the selected machine to this engagement without
  downloading anything or changing its power state. Both engagements share
  the same disk and power controls. Changes in the guest are visible to
  anyone using that VM. **Unlink** drops this connection. Only the original
  engagement can remove the VM, which would leave other links unavailable.
- **Create fresh copy** builds a separate VM with its own writable disk.
  If there are no existing machines, **Set up & Start** creates the first
  one. An engagement that already has this release linked can use its
  **My Labs** controls.

#### VM download cache

Kerkov keeps the original OVA or ZIP under
`~/.kerkov/cache/vulnhub/<release-id>/` for other engagements on the same
server account. Setup checks the online release details, then verifies the
cached archive against the published checksum before extracting it. A missing
or mismatched archive requires another download. Existing VM disks under
`~/.kerkov/labs/` can contain changes, so they never seed a fresh copy.

**VM download cache** shows the archive count and disk usage.
**Clear cache** asks for confirmation and removes the shared downloads and
metadata. Installed machines, saved states and inventory records remain intact.
If setup is using the cache, wait for it to finish before clearing it.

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

With execution enabled, opening a new lab's details sends its catalog
path to GitHub to fetch the public Compose file. If the file passes
validation, Kerkov checks the local Docker engine version. The check
never installs software, starts Docker Desktop or pulls a container image.

### My Labs

For a lab you already run, choose **Add local VM to engagement** or **Add local lab to engagement** from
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

### Starting and stopping a saved lab

Labs created with **Set up & Start** are already linked. When a lab is
stopped, **Start** on its catalog page or in **My Labs** reuses the saved
machine without downloading a second copy. For a manually
registered lab in **My Labs**, link the saved row to existing machines on
the computer running the Kerkov server.

1. Choose **Link Docker** for a container lab or **Link VirtualBox** for a VM.
2. Select the containers that belong to the lab (up to 16), or one registered
   VirtualBox VM. Check the names and IDs, then choose **Link selected**.
3. Click **Start** or **Stop** on the row. Kerkov checks the power state
   again after the request. A partly running group offers both actions.
   **Refresh status** checks for changes made outside Kerkov.

The **Map ↗** shortcut on a running lab opens its saved address in
**Network map**. The card shows **LAB RUNNING** or **LAB PARTIAL** for a
partly running group. Selecting it shows the linked machine names and
the latest local network status. When
you stop or unlink the lab, the running label clears. Saved resources and
connection records remain in the engagement.

Turn on **Auto-sync** in **My Labs**, **Assets & targets** or **Network map**
to refresh this engagement's inventory every 15 seconds. The same switch
applies to all three views for this browser session. Proving Ground and the
map also refresh linked machine states. Sync pauses in other views, in a
hidden tab and during edits or pending operations. It never imports other
machines or changes their power state.

VirtualBox starts the VM headlessly. **Stop** requests a graceful shutdown.
The console checks for up to three minutes while the guest stops its services.
If the guest is still running, check it in VirtualBox. Docker controls
use the local Docker socket or named pipe. Containers configured to remove
themselves when stopped are unavailable. A running machine may still be
starting its services.

For manually linked labs, **Unlink** removes only the association. Closing the console, switching
engagements and changing progress leave the machines alone. The link survives
resume. If you change the address or catalog identity, or recreate a container,
link the correct machine again.

Controls require `EXECUTION_ENABLED=true` on the server. On Windows,
**Start** can also reopen Docker Desktop or install a missing runtime
through WinGet. It reuses the linked machine IDs. It cannot restore a
deleted VM, container or disk. Browsing, refreshing status and auto-sync
never install or launch a runtime. On other hosts, make sure the server
user can access the local Docker daemon or run `VBoxManage` and see the
registered VM. If one runtime is unavailable you can still use the other,
browse catalogs and edit your notes.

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

## Stopping a run

While Kerkov is working on your message, **Stop** appears in the workspace
header. In expanded view, it moves beside **Exit expanded console**. If **Stop**
has keyboard focus, it keeps focus when you press Escape to return. Select
**Stop** to cancel the current model request, tool call, or pending approval.
The button shows **Stopping…** until cancellation finishes, then the composer becomes
available for your next message in the same engagement. Conversation history,
assets, findings, provider selection, and approval settings are preserved.
A model response that completes after Stop is accepted is discarded instead of
being added to the conversation as a finished answer.

Stop ends the main conversation turn. Delegated agents and background processes
that were already started keep running. Use **Stop agent** for an agent or the
[process tool](../reference/tools/exec-process.md) for a background process.
Completed actions are not undone. Changing mode and clearing a conversation
are separate actions and do not offer Stop.

## Saved engagements

The **Engagements** tab lists saved conversations,
most recently updated first. It uses the same local storage as CLI engagements;
agent sub-runs are hidden. Search matches the session ID, summary (or first user
message when no summary exists), operating mode, and saved model. **Load more
sessions** pages through matching results. Changing the search starts again at
the first page and clears the previous results while the new results load.

Conversations saved before the separate verbosity and approval settings were
introduced also appear. Their legacy autonomy preset supplies those settings;
files with neither setting nor a preset use standard verbosity and normal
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
provider, this check runs when you select a model instead. Token usage starts at
zero for the resumed browser session. Finished agents are not restarted, and old
session-only approval rules are cleared. Saved `yolo` engagements restore their
approval mode directly.

If a saved session ends during a tool call, resume supplies a missing-result
notice for that call so the provider can continue reading the conversation.
Its execution outcome stays unknown: the tool may already have made changes.
Resume does not rerun it or rewrite the original transcript; inspect saved
evidence and target state before retrying remediation. In the resumed
conversation such a call is shown as **Tool outcome unknown**, with its activity
group expanded. Streamed provider failures
appear as errors instead of silently finishing a turn with no answer.

Recent messages appear first; **Load earlier messages** retrieves older messages
from the transcript as it was opened. Saved tool results appear as collapsed
activity entries (**Tool finished**, **Tool failed** or **Tool not completed**),
as they did during the live turn; expand one to read the saved result. Long individual messages have explicitly
clipped previews, while full messages and provider replay data remain in the
saved engagement and model history. Conversations above 20 MiB must be opened
in the CLI. Existing compaction summaries are preserved; resume cannot recover
messages previously replaced by compaction.

Use **New engagement** to start fresh without deleting the previous conversation.
The new conversation is saved when you send a message or save an inventory item.
Send or clear message drafts and save or cancel resource edits before
switching. Switching waits for chat, provider changes, and active agents to finish;
a failed load keeps the current conversation. The same engagement cannot be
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

Switching keeps the conversation, assets, findings, token usage, and completed
agent reports. Kerkov validates the selected model before activating it and
updates the conversation's context budget. A failed or timed-out request leaves
the current provider and model active; use **Retry** to reload a failed catalog.
When history is too large for a smaller model, the current provider summarizes
older messages before the switch is applied. This can use model tokens and has
a separate three-minute timeout. Errors identify when the current provider
cannot summarize the history. If the
remaining history cannot fit, the switch is rejected and the original history
stays active. Tool exchanges are translated for the selected provider.
Only models returned by the provider can be selected. Use **Refresh** beside
Model to reload the catalog if a model is added or becomes unavailable.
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

Host details, services, and findings match an explicitly recorded `host`, `ip`,
or `hostname` to the resource's exact normalized address. A URL or repository
finding uses its complete URL or absolute path in `host`; URL paths and repository
paths remain case-sensitive when matching. A domain does not inherit an IP's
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

**Compliance** is under **Workflows** in the sidebar. The welcome screen's
**Assess compliance** button opens the same workspace, and host resource profiles
have a **Make compliant** shortcut. Use the **Host** picker above setup and
results to switch to another host. Switching opens setup for that host and
retrieves its recorded SSH access. The selected benchmark carries over.
**Add host** opens the inventory form and
returns to Compliance with the saved host selected. **Scan host** opens
Conversation with the assessment. Kerkov uses the sole recorded host when
available. If there are multiple hosts or SSH endpoints, choose one in
Conversation. If the engagement has no host, enter its hostname or IP address
there and Kerkov records it for you. SSH access lookup, scan approvals,
progress and Stop stay in Conversation. If a community profile needs preparation,
Kerkov opens **Customize** so you can review and approve the download there.
Choose **View assessment results**
there when the assessment ends to open the saved report in Compliance.
The workspace lists each normalized
IP/domain host once, preferring its asset record when both roles exist.
The terminal runs the same workflow and reads the same saved runs through
[`/workflow compliance`](../reference/tools/compliance.md#terminal-workflow).

Setup runs from **Host** to **Profiles** to **Assessment**, with actions after the
profile choices. Use **Search profiles** to find a benchmark by platform,
version, or service. The source filter shows built-in, community, or local
profiles and keeps your current selection and connection details.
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
**Import** caches the pinned source and immediately shows its entry
point, hashes, and source preview. Imported items can be reopened with
**Review playbook**.

For assessments with failed checks and no configured remediation, **Review fixes**
opens Conversation directly with the failed checks ranked by impact, assessment
errors, and any available publisher guidance. If the assessment has a related
community playbook, choose **Import pinned playbook** or **Review playbook** on
the card. Imports require Linux, macOS or WSL and execution to be enabled. They use
the current tool approval mode. Community imports are whole roles
or profile-wide playbooks. Review the benchmark revision, role variables, and
required collections before considering a separately approved Ansible run.

The catalog PCI DSS profiles for RHEL 8, 9, and 10 also offer **Preview fixes**
directly on a saved assessment with root or sudo access. The first preview
lists eligible failed checks. Select checks under **Choose fixes**, then choose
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

Select **Auto assessment** and choose an **Assessment goal** if you need a
specific benchmark such as DISA STIG, CIS Linux, or PCI DSS. The default is
general Linux hardening. **Scan host** uses the selected SSH endpoint and its
recorded access to read the host's Linux release under the current approval
mode. Conversation shows the detected platform and recommended profile. Select
**Scan with recommended profile** to start the assessment. If the catalog lacks
a matching profile for the chosen goal, the card explains which platform was
detected so you can choose a profile manually.

For **PCI DSS v4.0.1**, choose the matching **RHEL 8**, **RHEL 9**, or **RHEL
10** community profile, then select **Scan host**. The controller downloads and
verifies the pinned SCAP Security Guide release on first use (about 175 MB). It
reuses the verified datastreams for subsequent scans. The approved assessment
checks the target's RHEL major release and uses its installed OpenSCAP scanner.
The report records host configuration evidence for your PCI DSS assessment.
See [PCI DSS community profiles](../reference/tools/compliance.md#pci-dss-community-profiles).

For a reviewed SCAP benchmark, select **SCAP datastream**, enter its local path,
and choose **Inspect datastream**. The controller computes the SHA-256, lists
profiles from the default checklist, and checks whether Ansible is available.
Select a profile and enter the target distribution and version. The approved
assessment checks SSH access, target prerequisites and OpenSCAP. If the scanner
is missing, request its installation separately in chat. See the
[OpenSCAP workflow](../reference/tools/compliance.md#assess-with-openscap).

After a saved assessment loads, setup collapses into a host/profile summary.
Choose **Edit setup** to review or change it. The result shows evaluated, passed,
failed and errored counts; OpenSCAP lists not-applicable and unselected rules
separately. Failed checks appear first with readable names and a single **Result**
column for assessment-only runs. Select a check for its full ID and saved evidence.
Preview/apply workflows retain their before/after comparison.
Select the passed, failed, or error count to filter loaded checks by that outcome.
**Clear check filters** restores the full list. Search, filter, or page through
the verified evidence. **Outside profile** shows OpenSCAP rules the selected
profile did not run. Older runs without original evidence references show
their saved summary.

**Run details** contains preflight readiness, plan hashes, evidence paths and logs;
preflight messages describe checks performed before execution. **Previous
assessments** holds run history. Both sections stay collapsed until opened.
**Download report** exports HTML, and JSON remains available under Run details.
**Scan host** reassesses the saved snapshot using the existing approval flow.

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
  Under **Community profiles**, choose a profile and select **Scan host**. The
  first scan checks the repository. Match the profile to the host, then review
  the commit and dependencies in **Customize**. Choose **Download & prepare**,
  then return to **Scan host**. Both steps use the current tool approvals.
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
  Ansible log.
- **Review fixes** reopens a saved preview from Compliance. Select **Apply fixes**
  on its conversation card. The workflow validates the same endpoint, settings
  and file hashes, assesses before applying the paired playbook, then verifies
  against the same profile snapshot. The remediation card shows tasks Ansible
  reported changing and the follow-up assessment outcome when available.

**Allow installing missing Python 3 during apply** is unchecked by default.
When enabled, remediation checks for a compatible interpreter over raw SSH before
Ansible gathers facts. An approved apply installs missing
Python 3 on Debian/Ubuntu/Alpine from the target repositories, then continues with the
selected playbook. Preview reports missing Python without installing it;
assessment-only actions do not bootstrap. Root or noninteractive sudo is required
for installation. Existing incompatible interpreters, unsupported systems and
unavailable repositories stop the workflow with diagnostics. This prerequisite step installs only Python and its required packages, never
Ansible itself, roles or collections.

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

Workflows reuse the shared execution loop and current approval mode. When a
workflow opens in Conversation, tool activity and assistant replies are visible
during the run. Its internal prompts and replies are saved as context for the
model and are hidden in the restored transcript. Open **Run details** or saved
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
the table can show the bounded saved summary. **Download HTML report** and
**Download JSON report** include every
control from the saved evidence regardless of table filters. HTML reports are
self-contained and printable. Assertion messages can contain sensitive target
configuration; these local details and downloads are not sent to the model.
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
The Docker lifecycle tool updates recorded container and port observations
during startup, status or shutdown. Run its status action again to update
those observations after external changes. [My Labs](#starting-and-stopping-a-saved-lab)
also shows live power state on the saved host card. That indicator uses the
linked machine IDs and makes no claim about ports, services or connectivity.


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
**Refresh** requests the latest saved relationships. Clearing the conversation
or changing mode clears the map; after a disconnect, the last received map
remains readable. The map requires the engagement knowledge base to be available.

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
created; **Refresh** requests the current files. Clearing the conversation,
changing mode, and resuming a saved engagement all reset the view to that
engagement's workspace. Scripts appear only once the engagement has started.

## Following agents

The **Agents** section below Session Context lists agents delegated in the
current conversation. Each row shows the agent's name, live state, and current
tool. Expand a row to see its task summary and iteration count. When a report
arrives, **Open report** shows its findings and next steps in a wider panel below
the conversation. In short windows, scroll between the conversation and the
report. The first pending approval comes into view without closing the report.
Opening a report does not consume it or prevent delivery to the main conversation.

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

Connections belong to the browser connection, not to an engagement. Clearing the
conversation, changing mode and opening another engagement cancel MCP calls
still running but keep the servers connected, so a stateful server keeps its
state. Closing the tab or losing the connection closes them; a second tab starts
its own.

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
