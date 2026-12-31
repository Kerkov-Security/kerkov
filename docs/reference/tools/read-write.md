# `read`, `search_files` and `write`

File access. `read` returns a file's contents as text, `search_files` finds files
and text in the workspace, and `write` creates, overwrites, or appends to a file.
`read` and `write` resolve paths the same way, and neither knows anything about
the engagement beyond that.

## `read`

Reads a file and returns its contents. A file over the size limit is refused,
not truncated — filter it with [`exec`](exec-process.md) instead.

### Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `file_path` | string | **required** | Path to read. Relative paths resolve inside the engagement workspace; absolute paths are honoured as explicit operator paths. |
| `max_size` | integer | `10485760` (10 MB) | Size ceiling in bytes, checked before reading. Must be positive. It *replaces* the 10 MB default rather than capping it, so a larger value raises the limit as well as lowers it. |
| `start_line` | integer | `1` | First line to return. |
| `end_line` | integer | last line | Last line to return. |
| `char_offset` | integer | unset | Start at this character. It is only for a line too long for one part, such as minified code, and cannot be combined with a line range. |

Every line starts with its number and a tab. A long file comes in parts, and each part
reaches the model whole. Anything less than the complete file starts with a notice:

```text
[PARTIAL: lines 1-410 of 1203. Continue with start_line=411.]
```

For a Markdown file, the notice lists later `##` sections and their line numbers when
space allows. If the limit cannot fit a numbered character and the required notice,
`read` returns an error asking for a larger `FILE_READ_MAX_BYTES`.

The size of a part depends on the context window of the model that is reading: 30% of the
window's token count, taken as bytes, between 6,000 and 60,000. A model with a 128,000-token
window gets about 38 KB. Reads requested together share what is left of the window: they return
no more bytes than it has free tokens, except that each may return 6,000 bytes. Set
[`FILE_READ_MAX_BYTES`](../configuration.md#file-and-web-page-reads) to use a fixed size instead.

### Approval

Auto-approved by the packaged rules (`allow: "read({})"`), in every mode except
`strict`. The allow covers any host path the process can open, not only the
workspace. Kerkov's own secrets at their default locations are denied before it:
`~/.kerkov/credentials.json`, `~/.kerkov/settings.json` and the Codex OAuth state
`auth.json` and `auth-plan.json` in `data/providers/codex/`. A deny also binds delegated agents and
`permissive` mode. If you move those files with `KERKOV_CREDENTIAL_FILE` or
`CODEX_STATE_PATH` or `CODEX_PLAN_STATE_PATH`, add a matching deny to `~/.kerkov/approvals.yaml`. If you remove that rule, an approval saved from a `read` prompt widens
to **the directory containing the file** — `read` of one file in `/etc` offers
`/etc/*`, not all of `read`. A bare filename with no directory component has no
parent to widen to, so it saves as that call only. `max_size`, the line range and
`char_offset` never reach a saved rule.

### Returns

The numbered lines as output. Metadata carries `file_path` (fully resolved),
`file_size`, `encoding`, `first_line`, `last_line` and `total_lines`. A start past the
end of the file is an error.

A file that will not decode as UTF-8 still succeeds, with `encoding: "binary"`:
the output is a `[Binary file - N bytes]` line followed by the first 500 bytes as
hex, so the model can identify the format without the bytes flooding context.

### Examples

```json
{ "file_path": "/etc/nginx/nginx.conf" }
```

```json
{ "file_path": "artifacts/sast/opengrep-toolu_01abc-9d2f4x.json", "max_size": 262144 }
```

```json
{ "file_path": "repo/src/Api/Service/OtpService.cs", "start_line": 230, "end_line": 290 }
```

The second path is relative, so it resolves under the engagement workspace —
which is where [`sast_scan`](sast.md) put that report, and where its
`metadata.report_artifact` said it was.

## `search_files`

Lists files in the engagement workspace, or finds a regular expression in them.
It runs no command, so it works with `EXECUTION_ENABLED=false` and for agents that
cannot use `exec`.

### Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `pattern` | string | unset | Regular expression to find. `^` and `$` match at each line. Omit it to list files. |
| `path` | string | `.` | Workspace directory or file to search. |
| `glob` | string | unset | Only matching files. Without a `/` it is compared with the file name (`*.{ts,tsx}`), otherwise with the path below `path` (`src/**/*.cs`). |
| `ignore_case` | boolean | `false` | Ignore case in `pattern`. |
| `opened` | boolean | `false` | List only the files `read` has opened. Cannot be combined with `pattern`. |
| `skip` | integer | `0` | Results to skip. Use the value the previous page gave. |

### Returns

Matches grouped by file, one per line of text, with the line number:

```text
repo/src/Api/Service/OtpService.cs
  245: public async Task<OtpResult> VerifyOtpAsync(
[1 matching line; 1 files searched]
```

A line over 200 characters is trimmed around the match. It then shows `@N` after the line
number, the `char_offset` where the excerpt starts. A page holds up to 20,000 bytes, or less
when `read` would return less.

The last line says what the search covered. It names skipped directories (`.git`,
`.hg`, `.svn`, `node_modules`), counts files that are binary, unreadable or over
10 MB, and counts files withheld by deny rules. It says `INCOMPLETE` with the reason if a
directory could not be opened or the search stopped early: after 30 seconds, at 5,000
results, or on a pattern that was too slow. To search a skipped directory, pass it as
`path`. Metadata carries `results`, `next_skip` and
`complete`. A file that is not UTF-8 is searched, but `read` cannot open it as text, so its
trimmed lines have no `@N`.

### Which files were read

Kerkov records every part of a file that `read` returns, so a source review can report what
it covered without relying on the model's memory. A list of files marks the ones that were
opened:

```text
repo/src/Api/Controllers/AuthController.cs [partly read: lines 1-727 of 1258]
repo/src/Api/Program.cs [read]
repo/src/Api/Startup.cs
[3 files; 1 read in full; 1 in part]
```

With `opened`, the list holds only those files, including any that were read outside the
workspace. A file counts as read when its parts together cover all of it. If it changes
afterwards, the list says so and it no longer counts.
For a partly read file, the listing shows up to eight line ranges and counts any
others. All ranges still count toward the file's read status.

The record covers the main assistant and its agents, and survives compaction and `/resume`.
It is stored in the [knowledge base](../../concepts/knowledge-base.md), so it needs
`KB_ENABLED`. Only `read` counts: a file printed with `exec`, or matched by a search, does not.
If Kerkov cannot load the read history, ordinary listings show the files without
annotations and explain the gap. Setting `opened=true` returns an error in that case.

### Approval

Auto-approved by the packaged rules (`allow: "search_files({})"`), in every mode
except `strict`. Unlike `read`, it cannot leave the workspace: absolute paths
outside it are refused, and symlinks and Windows junctions are not followed.

Deny rules for `read` apply to it file by file, for the main assistant and for agents.
A denied file is neither listed nor searched, and the last line says how many were
withheld without naming them. As with every rule, `yolo` turns this off.

## `write`

Writes content to a file, creating parent directories as needed. `content` must
be non-empty — writing an empty or whitespace-only string is rejected as a
probable mistake, so truncating a file is `exec`'s job.

For an overwrite, Kerkov writes a temporary file in the destination directory
and replaces the requested file only after the write succeeds. This requires
write access to the directory and the existing file. On POSIX, the write
fails if the replacement cannot retain the owner, group and ordinary
permission bits. Kerkov does not copy extended attributes or access control
lists. Other hard links keep the old contents. Appending still writes
directly to the file.

File operations run off the main event loop. If you stop a write, Kerkov
waits for the file operation to finish cleaning up. A stop before the final
replacement discards the staged file. An append or replacement already in
progress can still take effect.

### Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `file_path` | string | **required** | Path to write. Relative paths land in the engagement workspace; absolute paths are honoured as explicit operator paths. |
| `content` | string | **required** | Content to write. |
| `append` | boolean | `false` | Append instead of overwriting. |

### Approval

Prompts by default — there is no allow rule for `write`. An approval saved from
the prompt widens to **the directory containing the file**, so granting one
write into the workspace does not grant writes to `~/.ssh`.

`content` is never written into a saved rule. A rule pinned to one body would
never match a second time, and writing it down would copy whatever the file held
— a key, a token, a captured hash — into `approvals.yaml` in cleartext.

Set [`WRITE_TOOL_ENABLED=false`](../configuration.md#tool-execution) to leave
`write` out of the model's tools, regardless of approval mode.

### Returns

A confirmation line as output. Metadata carries `file_path`, `file_size`, `mode`
(`w` or `a`), and `workspace_path` — the workspace the relative path
resolved against, or `null` when none was active.

### Examples

```json
{ "file_path": "notes/10.10.10.5-enum.md", "content": "# 10.10.10.5\n\n- 22/tcp open ssh\n" }
```

```json
{ "file_path": "notes/10.10.10.5-enum.md", "content": "- 445/tcp open smb\n", "append": true }
```

## Path resolution

Both tools resolve a path through the same rule:

- **Absolute** (`/etc/passwd`, `~/loot/creds.txt`) — resolved as given. Treated
  as a deliberate operator path, and subject to approval like anything else.
- **Relative** (`notes/enum.md`) — resolved under the active engagement
  workspace. A relative path that would resolve outside the workspace, including
  through `..` or a symlink, is rejected.
- **Relative with no workspace active** — resolved against the current working
  directory.

The workspace lives under
[`WORKSPACE_DIR`](../configuration.md#storage-and-logging) and is shared by a
master and all of its agents, keyed on the root engagement. Two agents writing
the same relative filename will overwrite each other.

## Related

- [`exec`](exec-process.md) for anything requiring a command — `read` and `write`
  are not a shell, and a large file is often better filtered with `grep` than
  read whole.
- [`recall`](recall.md) — a file already read in this engagement is in the
  knowledge base; recalling it costs nothing and re-reading it costs context.
- [Approvals](../../guides/approvals.md) for the prompt and the rules file.
