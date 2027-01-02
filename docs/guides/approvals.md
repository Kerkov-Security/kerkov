# Approvals

Every tool call passes through an approval gate before it runs. What the gate
does with a call depends on two things: the **approval mode**, and the
**rules** that match the call. This is how you make safe, repetitive work
frictionless without relaxing your whole policy.

Approval gating is independent of narration — see
[Modes and behavior](modes-and-autonomy.md) for continuation and verbosity.

## The four modes

| Mode | Allow rules | Deny rules | Unmatched calls |
|---|---|---|---|
| **strict** | ignored | applied | prompt |
| **normal** _(default)_ | applied | applied | prompt |
| **permissive** | applied | applied | auto-approved |
| **yolo** | — | — | auto-approved (no prompts, rules skipped) |

Set the mode with [`/approval`](../reference/slash-commands.md#modes-and-behavior)
or `--approval`; `/yolo` and `--yolo` are shorthand for toggling `yolo`:

```text
kerkov › /approval permissive
```

`yolo` is available directly, without an additional opt-in setting. In `strict`,
even a call your rules would allow still prompts — it's the mode for maximum
oversight.

## How a call is evaluated

The [approval flow diagram](../concepts/architecture-diagrams.md#interactive-approvals)
shows the checks for an interactive main conversation. In `yolo` mode Kerkov
skips rules and prompts. In the other modes, it follows these steps.

1. Find the first matching file rule, checking user rules before project
   defaults. A file denial blocks the call even if you saved an approval
   at a prompt.
2. Check workspace rules, then session rules. The first match takes precedence
   over a file allowance. If neither matches, keep the file verdict.
3. Reject a denial without prompting. Otherwise, ask the operator in `strict`
   mode or when the tool requires a prompt on every call.
4. Approve an allowed call. For an unmatched call, ask in `normal` mode and
   approve in `permissive` mode.

Deny rules are listed first in the packaged defaults so dangerous patterns are
caught before any allow rule can match them.

## Writing rules

Rules live in YAML. Packaged defaults load automatically; your overrides go in
`~/.kerkov/approvals.yaml` (`USER_APPROVALS_PATH`). Each rule is a single
`allow:` or `deny:` mapping whose value is a quoted pattern:

```yaml
rules:
  # deny first — dangerous exec patterns
  - deny:  "exec({'command': 're:(^|[^a-z])sudo($|[^a-z])'})"
  - deny:  'exec({"command": "re:^nmap\\s.*-iR"})'

  # auto-approve low-risk, read-only calls
  - allow: "read({})"
  - allow: "search_files({})"
  - allow: "http({'method': 'GET'})"
  - allow: "exec({'command': 'nmap *'})"
```

### Pattern syntax

- `"tool_name({'field': 'pattern', ...})"` matches a call to that tool whose
  named fields match.
- Values are **glob patterns** by default (`nmap *`, `http://127.0.0.1/*`).
  Globs in `allow` rules are case-sensitive everywhere. Globs in `deny` rules
  ignore case on Windows, where paths and commands do too, so a deny cannot be
  sidestepped by changing case there. `re:` patterns are case-sensitive unless
  they start with `(?i)`.
- Prefix a value with `re:` to match it as a **regular expression** instead.
- Leave a value **unquoted** to match a null, number, boolean or list by type:
  `{'workdir': None}` matches a call with no working directory, not a directory
  named `None`. In an `allow` rule, quoted text without a wildcard matches only
  text, so write `30`, not `'30'`, for a number. `deny` rules compare everything
  as text.
- **Omit a field** to match any value for it — the match is partial.
- An **empty dict** `{}` matches every call to that tool.
- Quote every rule string: the dict syntax contains `': '`.

The dict is read as a Python literal. For a regex that needs backslashes, quote
the rule with single quotes, as in the `nmap` example above: YAML keeps
backslashes literal there (write a literal `'` as `''`). Then double each
backslash, as in an ordinary Python string, so `\\s` reaches the regex as `\s`.
In a double-quoted YAML string, backslashes are YAML escapes too and would need
doubling twice.

### Approval breadth

When you approve a call interactively, Kerkov can offer to save it as a rule.
Each tool decides how broadly one approval may generalize — from "this exact
call only" to "any call to this tool" to a pattern drawn from a natural boundary
in the arguments (a directory, a host, an HTTP method). Values that vary per
call or would leak secrets into the rules file (a request body, headers, a
timeout) are never written into a saved rule.

Text typed into a `process` session could be a password, so it is never saved
either. A call that types something offers only the rule for its action, such as
any `run`, and not "this exact call".

"This exact call" also records the default of every parameter the call left
out, so it matches only a call that would run the same way. For example, an
`exec` approved with no `workdir` does not also allow the same command in
another directory. MCP tools are the exception: their defaults belong to the
server, so only the arguments sent are recorded. A call whose arguments fail
validation offers no rule to save, because its defaults are unknown.

## What's approved by default

The packaged defaults deny obviously destructive `exec` patterns (`rm` with a
recursive or force flag, `sudo`, `mkfs`, `shred`) and auto-approve read-only
calls — `read`, the read-only `process` actions (`list`, `poll`, `log`),
read-only `zap` actions, `skill_lookup`, `recall`, `ledger`,
`load_tools`, `cvss_calculate`, and agent report collection.

The `rm` deny matches only where `rm` runs as a command, so `docker run --rm`,
`docker rm -f` and `hydra … http-post-form … -f` are not caught. Deny rules
guard against accidents rather than sandboxing the model: `find -delete` or a
script can still delete files. A file deny is refused without a prompt, so to
allow a command it catches, add an `allow` for it to `~/.kerkov/approvals.yaml`.
User rules are checked before the packaged defaults.

A call refused by a deny rule shows as `denied by rule` in the CLI, the TUI and
the web console. The model is told that an approval rule blocked it and that you
were not asked. Unlike a denial at the prompt, it does not skip the other calls
in the same response: each still goes through approval.

`read` is auto-approved for any host path the process can open, not only the
workspace. The exception is Kerkov's own secrets at their default locations
(`~/.kerkov/credentials.json`, `~/.kerkov/settings.json` and the Codex OAuth
state `auth.json` and `auth-plan.json` in `data/providers/codex/`), which are
denied.

Denying the `process` action `paste`, `submit` or `poll` also denies `run`, which does
all three.

Deny rules bind [delegated agents](../reference/tools/delegate.md) too, in every
mode except `yolo`. An agent approves its other calls itself, without asking you:
allow rules and unmatched calls make no difference to it. A `--message` one-shot
auto-approves the main conversation's calls without checking any rule, but its
agents still honour deny rules; see
[Non-interactive use](non-interactive.md#approvals-in-non-interactive-runs).

Some tools are **deliberately left unmatched** so they prompt in `normal` mode:
`sbom_generate` and `vulnerability_scan` (they may pull images, update
databases, and consume real resources) and `sast_scan` (host-local and
read-only, but CPU-intensive).

!!! tip "Relax narrowly, not globally"
    Instead of switching the whole session to `permissive`, add an `allow` rule
    for the specific tool and pattern that's slowing you down. You keep prompts
    everywhere else and deny rules keep protecting you.

## Managing the override file

Keep only intentional overrides in `~/.kerkov/approvals.yaml`. The installer
seeds it empty; copied defaults left in it will shadow future default-rule
updates, so remove anything you didn't mean to pin.
