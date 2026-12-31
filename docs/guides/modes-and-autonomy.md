# Modes and Behavior

A **mode** sets the posture Kerkov takes toward the target. Three separate
settings decide how it works with you:

| Setting | Question it answers | Default |
|---|---|---|
| [Approval](approvals.md) | Which tool calls ask first? | `normal` |
| [Continuation](#continuation) | Does it keep going or check in after each step? | `auto` |
| [Verbosity](#verbosity) | How much does it explain while it works? | `normal` |

None of them changes another. You can run defensive Blue work without prompts, or
Red work with confirmation on every call.

## Modes

A mode is a **security-team role** that sets the assistant's methodology and
boundaries through its system prompt. Three are available:

| Mode | Best for | Posture |
|---|---|---|
| **red** | Red-team exercises | Objective-driven exploitation, attack chaining, deeper attack-path analysis, and evasion; no remediation unless asked. |
| **purple** _(default)_ | Professional penetration tests | Find, confirm with controlled exploitation, and report with remediation guidance and evidence. |
| **blue** | Hardening and defense | Harden, assess compliance, manage vulnerabilities (SBOM/Grype/SAST, prioritized by KEV/EPSS), review detections, and fix-then-verify; no exploitation of targets. |

Use `--mode` to choose a starting role in the CLI or with `--interface tui`.
In any interface, use [`/mode`](../reference/slash-commands.md#modes-and-behavior)
to see the current role or switch roles.

```bash
kerkov --mode red
```

```text
kerkov › /mode blue
```

**Switching roles keeps the same engagement.** Your conversation, assets,
findings and workspace stay in place, and the model receives the new role.
Any [browsers in the web console](web-console.md#controlling-the-browser)
stay open. For a separate conversation, use `/clear`. This leaves the
previous transcript on disk.

Kerkov stops running agents before switching. Their reports arrive with your
next message. If an agent cannot stop or the switch cannot be saved, you stay
in the old role. Agents that already stopped stay stopped.

A successful switch clears session-only approval rules. Workspace rules
stay in effect, and new approvals you save still go to the same workspace.
Leaving Red ends the CTF objective. Resuming restores the new role. If Kerkov
warns that it could not save the note about the switch, the resumed
conversation will lack that note.

The pre-release mode names (`recon`, `audit`, `offensive`, `ctf`) are no longer
accepted: `--mode` and `/mode` take only `red`, `purple`, and `blue`, and a saved
engagement that recorded an old name fails to resume rather than being silently
remapped to a different posture. There is no reconnaissance mode: Red and
Purple delegate enumeration to the `recon`
[agent profile](../reference/agent-profiles.md). CTF is now a
[workflow](../reference/slash-commands.md#workflows) (`/workflow ctf start`)
that adds the flag objective on top of Red.

Mode is independent of your provider, model, approval, continuation and
verbosity. Switching mode keeps them all.

## Continuation

Continuation decides when Kerkov hands the turn back to you.

| Setting | What happens |
|---|---|
| `auto` _(default)_ | Keeps working until the task is done, it is blocked, or it needs a decision from you. |
| `step` | Does one step, reports the result and what it would do next, then waits. |

```text
kerkov › /continuation step
```

The choice is saved for future sessions. `CONTINUATION` in the environment or
`.env` overrides it at startup.

In `auto`, the model marks a turn as finished when it stops. If it stops partway
through a task without doing so, Kerkov asks it once whether the work is
finished, which costs one extra model call. It does this at most five times in a
turn. Kerkov never asks after you deny or interrupt a call, after a deny rule
blocks one, while background agents are still working, or during a
[compliance run](../reference/slash-commands.md#workflows).

Continuation does not approve anything. With `normal` approval, Kerkov still
stops at every call that needs your say-so. One-shot runs (`--message`) always
use `auto`, because nobody is there to answer.

## Verbosity

Verbosity changes only the narration.

| Level | What you see |
|---|---|
| `quiet` | Results only. |
| `normal` _(default)_ | A short note when Kerkov starts a new line of work, and a summary at the end. |
| `detailed` | The reason for each call and what its result means. |

```text
kerkov › /verbosity detailed
```

Or at launch: `--verbosity detailed`. The former names still work: `guided` is
`detailed`, `standard` is `normal`, and `aggressive` and `silent` are `quiet`.

## Choosing a combination

- **Learning a target, or a sensitive engagement:** purple with
  `/continuation step`, `/verbosity detailed` and `/approval strict`.
- **Hardening and remediation work:** blue with `normal` or `strict` approval, so
  you review each change before it is applied.
- **Repetitive, well-scoped work:** keep the defaults and relax approvals with
  rules rather than a blanket mode. See [Approvals](approvals.md).
- **A disposable lab or CTF:** red with `/approval permissive`, or YOLO in a
  throwaway environment. Add the CTF objective with `/workflow ctf start`.

!!! warning "YOLO bypasses every prompt"
    `--yolo`, `/yolo` and `/approval yolo` run every tool call without asking.
    Deny rules still apply under permissive, but YOLO ignores rules entirely.
    Use it only in isolated environments with a tightly scoped target.

## Autonomy levels

Autonomy levels are retired. A level only ever set verbosity and approval
together, and said nothing about whether Kerkov kept working. Existing
`AUTONOMY_LEVEL` settings and `/autonomy <level>` still apply the same pair:

| Level | Verbosity | Approval |
|---|---|---|
| 1 | `detailed` | `strict` |
| 2 | `normal` | `normal` |
| 3 | `quiet` | `permissive` |
| 4 | `quiet` | `yolo` |

`VERBOSITY` and `APPROVAL_MODE` override a level. Prefer them in new setups.
