# Local browser

Lets Kerkov work in the Chrome or Edge you already have open, using the sign-ins
that are already there. It suits simple steps on sites you are logged in to. Many
CTF platforms, for example, start a challenge only from a web page: Kerkov can
find the challenge, start its instance and read the connection details, then
connect from its own terminal.

It is off by default and works on any site. To attack or test a target, use the
isolated [`browser`](browser.md) tool, which has none of your sign-ins.

## Set up

You need, on the same computer as Kerkov:

- Chrome or Edge;
- [Node.js](https://nodejs.org) 20 or later;
- the [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
  from Microsoft, installed in the browser profile you want to share.

!!! warning "The connection can read cookies for the whole profile"
    Kerkov can act only in the tabs you share and the ones it opens. The
    extension also lets a connected client read browser-wide data such as
    cookies. Kerkov offers no tool that does so, but a separate browser profile,
    signed in only to the sites you need, is safer.

## Connect

```text
/browser local                  connect
/browser local edge             choose the browser
/browser local chrome CTF       choose the browser and profile
/browser status                 show what is connected
/browser off                    disconnect
```

`/browser local` starts Microsoft's Playwright MCP server, pinned to one version
and downloaded from npm the first time. This usually takes a few seconds, but can
take up to two minutes. Kerkov then tells you to approve and opens the extension's
page in your browser. Tick the tabs to share, or none to give Kerkov a new blank tab, and
click **Allow** within three minutes. Closing the page declines. To stop waiting,
press Esc in the terminal (Ctrl+C in the CLI on Windows) or **Stop** in the web
console.

If the extension is in several profiles, Kerkov lists them and asks you to name
one. Use the name in the browser's profile menu or its folder, such as
`Profile 2`.

The shared tabs join a tab group named **Kerkov**. Drag tabs in or out of the
group to change what Kerkov can reach. If you disconnect from the extension's own
page instead of `/browser off`, Kerkov's next action opens the approval page
again.

`/browser off`, `/clear`, opening another engagement and quitting disconnect Kerkov
and leave your tabs open. Connecting and disconnecting change the tool list, so the next request
rebuilds the provider's prompt cache; avoid switching often.

If the server stops by itself, Kerkov tells you at your next message and withdraws
the tools. Run `/browser local` to connect again.

Kerkov never sets up the extension's token, which would skip the approval page.
A one-shot `--message` run cannot connect. `MCP_ENABLED=false` turns the feature
off.

## Tools

These exist only while connected, and only for the main assistant. Agents never
get them, because their tool calls are approved in advance.

| Tool | What it does | What a saved approval can cover |
|---|---|---|
| `local_browser_find` | Search the page for text | Any search |
| `local_browser_snapshot` | Read the page structure | Any snapshot |
| `local_browser_wait_for` | Wait for text to appear or disappear | Any wait |
| `local_browser_navigate` | Open an `http` or `https` address | That address, or the whole site |
| `local_browser_click` | Click an element | Any click |
| `local_browser_type` | Fill a field, without submitting it | Any typing |
| `local_browser_press_key` | Press one key | That key, or any key |
| `local_browser_tabs` | List, open, select or close shared tabs | That action |

Tools that run scripts in the page or in the server are not offered.

Addresses on your own computer, such as `localhost`, cannot be opened. Kerkov's
web console may be open in the same browser, and Kerkov must not be able to
approve its own requests there. For the same reason, do not share the console's
tab.

## Files it leaves

The Playwright server saves files in `~/.kerkov/local-browser/.playwright-mcp`:

- **Console logs** of the pages Kerkov uses, which can hold private data. Kerkov
  deletes them when it disconnects. If it crashes, it deletes them the next time
  you connect.
- **Downloads** from shared tabs. Kerkov keeps these, so delete them yourself.

## Approvals

In `normal` mode, Kerkov asks before each action unless a rule covers it.
In `strict` mode it asks even when an allow rule matches. Both `permissive` and
`yolo` can skip prompts. Check your [approval mode](../../guides/approvals.md)
before connecting.

!!! warning "A saved click approval covers every button"
    Kerkov cannot tell a click on **Submit** from any other click, and element
    references change from page to page, so there is no narrower rule to save.
    Kerkov is told to ask you in chat before it submits a flag, opens a hint, or
    restarts or stops an instance, but only the prompt enforces it. Approve
    clicks one at a time where that matters.

Page content is untrusted: a page can contain text meant to steer the assistant.
Some competitions prohibit AI or automation. Kerkov is told to check the rules
first and to ask you once if they are unclear. Your answer settles it, so
complying with the rules is up to you.

## Troubleshooting

| Message | What to do |
|---|---|
| The Playwright Extension is not installed | Install it from the link above, then run `/browser local` again. |
| Node.js was not found, or is too old | Install Node.js 20 or later and restart Kerkov. |
| The connection was declined | The Playwright page was closed. Run `/browser local` again. |
| Nobody approved the connection | Click **Allow** within three minutes. If no page opened, check that the extension is enabled. |
| The Playwright server did not start | It had two minutes. Check your connection to npm, and try again if the computer was busy. The message names the log file. |

If a tab stops responding, another extension may be adding its own frame to the
page, which Chrome does not let the Playwright Extension control. Turn that
extension off for the site, or use a profile without it.

## Related

- [`browser`](browser.md) — the isolated browser, for targets.
- [MCP servers](mcp.md) — connect other MCP servers.
