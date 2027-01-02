# Compliance assessment

Use `compliance_scan` to assess an authorized SSH host. InSpec profiles use
**Cinc Auditor in an ephemeral Docker container**. SCAP source datastreams use
[OpenSCAP on the target](#assess-with-openscap). Approve any remediation
separately through [`ansible`](ansible.md), then assess again. A successful
playbook recap confirms execution; the evidence records control outcomes.

For Cinc, the controller needs a running local Docker daemon and the Docker CLI. Linux,
macOS (Docker Desktop or an equivalent local runtime), and WSL controllers are
supported. The SSH target needs normal system utilities and sufficient
permissions. Cinc, Ruby, OpenSCAP, Python, and Docker are not required on the
target by this assessment transport; individual controls can have additional
requirements. Ansible remediation retains its own target requirements.

The Docker integration uses the same preflight diagnostics, missing-image pull
policy, and ownership labels as Kerkov's ZAP/SearXNG runtimes. Long assessment
execution uses the shared command runner for private logs, process ownership,
timeouts, and cancellation. There is no published API port or long-running Cinc
service.

Ask chat which profiles support automatic fixes for your OS and benchmark.
The offline `compliance_profile` action `benchmarks` shows the same OpenSCAP
choices as **Compliance** and `/assess`. For example, on a scanner-ready RHEL 9
host, choose **DISA STIG · RHEL 9** for individual fixes. The MITRE InSpec
alternative pairs with a whole Ansible-Lockdown role.

For InSpec, use `compliance_profile` to discover the upstream catalog, validate
a public GitHub URL, and prepare a project before assessment. This
preparation uses the same approved tool loop, Docker ownership/cleanup and
cancellable process runner. It does not connect to or assess an SSH target.

## Web workflow

Open **Workflows → Compliance**, choose the host and SSH access, then select
a [benchmark](#openscap-community-profiles). Choose **Find matching profile** to check
the host release. For an OpenSCAP match, choose **Scan with recommended
profile**. If you picked a profile yourself, **Scan host** runs the assessment.

After a privileged [OpenSCAP scan](#openscap-community-profiles), choose
**Automatic fixes** to preview, apply and verify eligible failures. Use
**Review checks** to inspect the results or **Choose individual fixes** to
select specific changes when available. Whole-role fixes have a separate
[review process](#community-remediation-library).

For an Ansible playbook, **Preview fixes** assesses first, then requests
check mode when changes are needed. Review the saved plan before choosing
**Apply fixes**. Apply requires a
completed preview with matching asset, connection settings, profile/playbook/input
hashes and configured scanner image. For Ansible previews, the saved result
must confirm a successful check-mode run. Prerequisite and community role
previews also require the playbook hash in the result. Review the logs and run
a fresh preview if evidence is missing, a reported hash conflicts with the plan,
or the saved settings have changed. OpenSCAP fix previews use saved evidence
and do not run Ansible.

The workflow rechecks the complete scanner profile and reviewed plan
files before approval and again after approval, including the profile used for
verification. Workflow assessments keep the plan's `max_controls` of 200 for
the summary. The control browser reads the full report. Normal approval rules
and execution gating still apply to every tool.

Controller readiness checks cover the profile, credential-file references and
key permissions, Docker availability, and Ansible availability when needed.
These do not authenticate to the target or establish target OS compatibility or
sudo privileges; the approved scan and remediation check those prerequisites.
Kerkov does not install controller dependencies from this screen. Preview does
not install target Python, though other check-mode tasks can still mutate.
New built-in and custom Ansible previews check for a compatible Python 3 over
SSH. There is no separate install prompt. If Python is missing, **Apply
prerequisites & verify** covers installation only. Use **Preview fixes again**
to review the actual playbook before applying it. Root or noninteractive sudo
and a supported package manager are required. Tool approvals still apply.
Existing previews with different inputs must be reviewed again.

The panel shows saved stages, readiness failures, a remediation plan, and
control-level before/after outcomes. Failed, errored, skipped, waived and empty
checks remain distinct. **Before evidence**, **After evidence** and **Remediation
log** open bounded local artifact previews. Full evidence paths remain in the
plan details. After is unassessed until a follow-up scan has produced evidence;
a successful playbook alone never verifies the baseline.

## Create a test machine in chat

If your Linux or WSL controller already has QEMU, KVM and a verified
cloud image with a matching cloud-init seed, you can use a request like this in chat.

> Create a disposable compliance VM using the verified image and seed in
> my lab directory. Use a new disk overlay in this engagement, restricted
> networking and an unused loopback SSH port. Verify the public SSH host
> key against the new guest's serial console before connecting. Record the
> asset, port, username, private key path and trusted known_hosts path for
> Compliance. Show me how to stop only this guest. Stop before scanning.

Supply your lab paths and SSH username. Keep the private key contents out
of chat. Review the proposed commands and approve only what you intend.
Keep privilege checks in the approved assessment. Once the endpoint is
recorded, open **Compliance** or type `/assess` in the same engagement.
Confirm the forwarded port and choose a benchmark matching the guest.
Chat-created guests are separate from managed Proving Ground labs.

## Terminal workflow

In the CLI or TUI, record the host with `/asset add ip <address>` or
`/asset add domain <name>`. Enter `/assess` and choose a host, then select
a [benchmark](#openscap-community-profiles) from **Benchmark**. Choose the profile for the host's OS and release, then
check the SSH settings. **Other profiles** includes built-in checks and
existing projects. Use ↑/↓ and Enter to choose, **Back to benchmarks** to
change benchmarks, or Esc to cancel.

For a shortcut, type `rhel 10 cis` at **Benchmark** to search all profiles
directly. You can also filter the host list by name or IP.

Use `/assess review` for the results or `/assess fix` for automatic fixes.
Choose by host, port, benchmark and scan time. To narrow the choices,
enter `/assess fix 192.0.2.1:2222` or type part of an address or benchmark
in the picker. You still choose the assessment, even if only one matches.
New OpenSCAP scans with no failed checks on the automatic fix list stay in
`/assess review` and are omitted from `/assess fix`. Preview still checks the
matching playbook before any changes.

After OpenSCAP verifies a change, `/assess fix` removes that source scan
from the picker. If verification finds eligible newly applicable failures,
choose **Rescan** in the same picker to run a separate pass. Each new pass
uses the verified report and requires the usual tool approvals. Use
`/assess review` to see either result.

Use `/assess restart` to repeat a scan. In any interactive interface you
can also type **run compliance** or **restart compliance** on its own
to open the same guided flow. Questions and requests with additional
conditions stay in chat.

The profile list includes the OpenSCAP catalog sorted by OS and
release, along with prepared
Cinc catalog projects, such as the RHEL 9 STIG profile. Choose the entry for
your host's distribution and release. OpenSCAP entries supply the datastream,
digest and profile ID. They require Ansible on the controller and Python and
OpenSCAP on the target. For a [prepared Cinc project](#catalog-and-url-downloads),
check the commit shown in the picker. Kerkov verifies the cached files
before using them.

A restart rechecks the asset and files and creates a new assessment.
It never applies fixes. If setup stopped before saving a profile, use
`/assess` to start over. The full workflow commands are also available.

```text
/assess                                    # choose a host and benchmark
/assess review                             # inspect checks and evidence
/assess fix                                # choose a scan for automatic fixes
/assess restart                            # repeat a saved scan
/workflow compliance fix 192.0.2.1:2222    # narrow the list to one endpoint
/workflow compliance preview 192.0.2.1:2222  # choose individual fixes
/workflow compliance apply                 # review a saved preview and apply it
/workflow compliance runs                  # see the engagement history
/workflow compliance reassess              # recheck a host without changes
```

The terminal and web console run OpenSCAP catalog plans, verified community
Cinc scans and pinned community roles without a model call. The usual tool
approvals still apply to each scan, change and verification. You can stop a
run while it waits for approval or during tool execution.

The CLI and TUI highlight the next command in **bold**. Large assessments
show counts and verification outcomes. Use `/assess review` for the saved
table. If the table shows a subset, open the listed evidence file for all
checks. When a run fails, inspect its evidence and recheck the host before
retrying changes.

After a scan, `/assess fix` and `/workflow compliance fix` use the same
picker. Selecting an assessment starts preview, Apply and verification.
The standard tool approvals still apply. For OpenSCAP, automatic selection includes only reviewed low-disruption
tasks that require no reboot. Login and firewall changes stay out. If no
checks qualify, the sequence stops before Apply. For a paired community
role, confirm that you want to run the whole role. Use
`/assess review` to review evidence separately.

To choose individual OpenSCAP fixes after a catalog assessment with root
or noninteractive sudo access, follow these steps.

1. Run `/workflow compliance preview <host:port>`. Kerkov uses the saved
   evidence to list eligible checks and explain which need manual review.
   No host tasks run during these previews.
2. The picker starts with no checks selected. Type part of a title or rule ID
   to filter the list. Use ↑/↓ and Enter to add or remove a check. The filter
   clears after each choice and your selections stay marked. Choose
   **Preview selected fixes** to save them, or press Esc to cancel.
   Use the same command and choose the earlier preview to reopen the picker.
3. Review the SSH endpoint, selected checks, tasks and pinned modules. Run
   `/workflow compliance apply` only if you want those
   changes. The initial list cannot be applied. Kerkov checks the host again
   before applying and verifies the result afterward under the usual approvals.

When a [community Cinc assessment](#community-remediation-library) such
as RHEL 9 STIG completes with failed checks, run
`/workflow compliance preview <host:port>` to preview the **whole role**.
This option is available when the profile was cache-verified, the scan
used root or noninteractive sudo, and the matching pinned role was already
imported. Check the publisher, revision and warnings before approval.
The role can affect settings beyond failed checks and interrupt access.
Even check mode can change the host. Use `/workflow compliance apply`
only after reviewing the successful preview. If the matching role is
unavailable, review the findings manually. The terminal never imports a
role automatically.

If an apply installed only prerequisites, use
`/workflow compliance preview <host:port>` to preview the full fixes with
the original settings. This starts a new preview under the usual approvals.
Ansible check mode can make changes. Review the new plan before applying it.

Use `/workflow compliance preview` without a host to start a new preview.
It prompts for the asset, a baseline or existing profile and SSH settings.
Custom remediation also asks for the saved Ansible profile, playbook and
host alias. For a saved preview, choose `/workflow compliance apply`, check
the host and exact plan, then confirm. To recheck a host without making
changes, use `/workflow compliance reassess`. Esc or Ctrl-C stops a run.
Run these commands in an interactive CLI or TUI on Linux, macOS or WSL.
See [workflows](../../concepts/workflows.md) for how the two front
ends share one implementation.

## Review evidence in the web console

Select a control ID to open its evidence drawer. It shows the saved before/after
assertions, observed failure messages, skip reasons and errors, plus an explicit
remediation mapping for newly prepared built-in baseline plans. Custom profiles
and older plans without a saved mapping require manual review. Check descriptions
and messages come from Cinc evidence; Kerkov does not invent expected or observed
values. Search all saved controls by control ID, title or profile, filter by
outcome or impact, and sort by priority, impact, title or ID. A control missing
from a reassessment is **Unassessed** in the current result. Its previous outcome
remains available in the control details.
**Outside profile** shows OpenSCAP rules the selected profile did not run.
The **Unresolved** filter omits those rules. Impact bands are high
(at least 0.7), medium (0.4 to below 0.7), low (below 0.4), or unknown.
The table labels impact bands beside their numeric values and uses labeled
outcome badges. Column headers stay visible while scrolling long result pages,
and keyboard focus scrolls into view below them.
The browser reads complete, hash-verified evidence in pages of 25, 50 or 100
controls, independently of the model's 200-control summary. Changing a filter
starts at page one. Missing or changed evidence shows an explicit error with a
retry action; older records without evidence references show their saved summary
only. Browsing does not start a model turn or execute tools.

In Blue and Purple modes, the console displays the recorded outcomes without
making a separate model request to summarize the report.

### Export a saved report

**Download HTML report** and **Download JSON report** export the selected saved
run directly to your browser, without starting a model turn or executing tools.
Exports include every control from the original evidence, independently of the
table's filters and display limit, with asset/SSH identity, timestamps, baseline
and scanner versions, profile/evidence hashes, scanner image identity, remediation
execution and before/after outcomes. HTML reports are self-contained and printable;
JSON reports use `schema_version: 1`. Reports do not include SSH file contents,
profile source, input attributes or backtraces. Assertion descriptions and messages
can contain sensitive target configuration and are included in these local reviews
and downloads, but are not added to model summaries or conversation history.

Both views show at most 20 assertions per control per phase and 2,000 characters
per text field, with visible truncation notices. Full assertions remain in the
saved source JSON. Exports are limited to 16 MiB and fail explicitly above that
limit. Large reports travel in ordered parts over the existing connection.
The browser starts the download only after all parts arrive for the same
request, run and engagement. Switching runs or disconnecting discards an
unfinished transfer. Original evidence must remain under this engagement's
compliance artifact directory and match its saved SHA-256. Unavailable, altered
or ambiguous evidence cannot produce an export. An interrupted run exports an
incomplete final outcome. Remediation success never fills an unassessed
verification column.

The server records runs atomically under
`automation/compliance-runs/` in the engagement workspace, independently of chat
compaction. Each run record is limited to 2 MiB. If an update exceeds that
limit, Kerkov reports a save failure and preserves the last readable version.
The latest 30 records are restored when the engagement is opened.
An unfinished record from a previous connection is shown as interrupted with an
unknown outcome. **Reassess this asset** starts assessment only using the saved
profile snapshot and original connection/input settings, comparing with prior
control outcomes when available. It does not repeat remediation or rewrite the
previous result. Changed original profile/input/trust files require a new
assessment with reviewed settings. Runs that failed before preparing a profile
require a new assessment; **Reassess this asset** is disabled for those records.

The GUI submits a structured plan. Server-side stage checks reject unexpected
calls, changed SSH endpoints, remediation before assessment, preview calls that
apply changes, and repeated remediation within a run. Execution remains on the
shared conversation engine and approval strategy. The tool list remains stable
for provider caching; the plan gate rejects unrelated calls without ending the
workflow. Denied execution or changed reviewed files stop further changes.
Read-only inspection of the selected saved Ansible profile uses normal approvals.
Run-history write failures are reported in the panel and block further execution;
local scanner and remediation artifacts remain available for review. These checks
constrain the selected workflow; trusted Ruby profiles and Ansible playbooks remain executable
code, including delegation or controller-side actions they contain.

For custom remediation, select an existing immutable Ansible profile, declared
playbook and exact host alias matching the assessment endpoint. The workflow
generates a single-host inventory that preserves the selected alias and its group
memberships, with explicit SSH trust settings. The generated inventory is also
included in the reviewed plan hashes. Supply
additional playbook variables through the reviewed variables file. Custom
control-to-fix mapping and applicability still require review; the GUI does not
generate benchmark controls or infer framework certification.

The stock Kerkov/ZAP Compose stack does not grant Kerkov access to a Docker
daemon, so it does not run this scanner out of the box. Use Kerkov on your Mac
as the controller. A custom containerized controller needs Docker CLI/daemon
access and matching absolute paths visible to the daemon for bind mounts; this
feature does not add a Docker socket mount to the default stack.

## Built-in baselines

The web console's first **Compliance** tab offers two built-in baselines with
matching Ansible playbooks. Each lives under the installed package's
`config/compliance/<baseline>/` directory: `inspec.yml` and `controls/baseline.rb`
define the checks, and `remediate.yml` defines their fixes. The catalog in
`core/compliance/baselines.py` binds each baseline to its control IDs and packaged
paths. There are no downloads or automatic baseline generation.

- **Linux account protection** (`linux-accounts`) supports Debian and Ubuntu.
  It checks four existing regular files: passwd/group must be `root:root` with
  mode `0644`, and shadow/gshadow must be `root:shadow` with mode `0640`. Its
  playbook checks OS compatibility, refuses symlinks or missing/non-regular files,
  and applies these ownership/mode settings. It does not change account entries.
- **SSH essentials** (`ssh-essentials`) supports Debian/Ubuntu with an existing,
  running systemd `ssh` or `sshd` service. It checks `sshd -T` for
  `PermitEmptyPasswords no`, `IgnoreRhosts yes`, `X11Forwarding no`,
  positive `MaxAuthTries` values up to 4, and positive `LoginGraceTime` values up
  to 60 seconds. Version 1.1 reads effective limits before remediation and retains
  stricter positive values. A zero (unlimited) login grace is replaced with 60.
  Its playbook places a managed global
  block before the existing configuration, validates a candidate with `sshd -t`,
  saves a backup, and reloads the service only when changed. Root/password login
  and unrelated settings remain as configured.

SSH coverage is global: `Match` blocks can override global values for specific
connections and need separate review. OpenSSH uses the first global value for
each keyword. See the [OpenSSH configuration reference](https://man.openbsd.org/sshd_config).
Candidate validation uses Ansible's existing
[`blockinfile` validation](https://docs.ansible.com/projects/ansible/latest/collections/ansible/builtin/blockinfile_module.html).

Built-in GUI remediation selects `remediate.yml` from the initial scan's profile
snapshot. Reassessment must use the same profile hash and connection settings;
playbook success alone is not a verified baseline result.

Both baselines require elevated target access and normal existing target
utilities. When Python 3 is missing, an approved prerequisite step installs
it on supported hosts before the next playbook preview.
Preview reports a missing interpreter without installing it. Assessment itself
does not need target-side Python and never installs it. Only Python and its required packages are
installed by the bootstrap; host-key verification stays enabled. These are focused, versioned technical
baselines, not complete CIS, STIG or PCI benchmarks. The existing Linux example
below remains an integration sample.

Locate all built-in paths from the installed package:

```bash
uv run python -c 'from kerkov.core.compliance.baselines import builtin_baselines; print(builtin_baselines())'
```

### Community remediation library

The GUI library imports pinned DevSec roles for Linux, SSH, and NGINX,
Ansible-Lockdown roles for Ubuntu 22.04 and 24.04 and RHEL 8 and 9 STIG,
and [ComplianceAsCode playbooks](#openscap-community-profiles) for
native profiles. It groups entries
by benchmark family and identifies the platform, release, and breadth of each
import. Importing a playbook only prepares its source for review. Imports
require Linux, macOS or WSL and `EXECUTION_ENABLED`. They use the current
tool approval mode.

GitHub role imports are cached beneath `COMPLIANCE_PROJECTS_DIR/fixes/`
and use the same bounded archive extraction as community assessment profiles.
The import creates an Ansible playbook entry point with its local role or collection.
The library verifies the cached bundle before opening its playbook. ComplianceAsCode
playbooks share the verified SCAP cache. The review shows the resolved version,
archive digest and playbook digest. A new release can require a fresh import.

**Preview whole role** binds a failed, cache-verified InSpec assessment to
its catalog role. The controller stages the role and pinned Ansible collection
plugins in the run workspace. It caches verified archives under
`COMPLIANCE_PROJECTS_DIR/fixes/collections/`. Installed collections are
unchanged. The first preview requires access to GitHub for missing sources.
The role can run tasks unrelated to the individual findings. Check mode may
change the host. Review the generated playbook as well as the pinned source.

The RHEL 9 STIG role uses [Ansible-Lockdown 2.9.1](https://github.com/ansible-lockdown/RHEL9-STIG/releases/tag/2.9.1).
It discovers the audit log path in check mode and handles a missing default
IPv4 route. Import and preview the new revision before applying it. A preview
from 2.9.0 cannot authorize the new source. Preview checks installed RPMs,
systemd units and DNF availability before running the role. If packages such
as `openssl-pkcs11` cannot be resolved, make trusted BaseOS and AppStream
repositories available and retry. Kerkov never registers the host or adds
repositories. Apply installs missing requirements from configured sources.

If a service such as USBGuard is absent, Ansible cannot preview its settings
until the package is installed. The first preview then covers prerequisites
only. After **Apply prerequisites & verify**, choose **Preview fixes again**
to review the role. A failed preview blocks Apply. A successful package
installation alone does not verify the baseline.

The generated playbook handles the graphical login banner for RHEL-09-171011.
On GNOME hosts it writes the pinned role's text as a quoted, single-line
`banner-message-text` value. The upstream 2.9.1 task writes that text into
the boolean `banner-message-enable` key, which can stop `dconf update`.
Kerkov replaces that task and keeps the role's separate enable step.
If an earlier Apply stopped at RHEL-09-271090, review the partial result
and start a fresh preview. The correction removes only the exact stray
banner paragraphs left by this version. Other malformed entries need
manual review. The change leaves the cached source intact.

During apply, [RHEL-09-251020](https://github.com/ansible-lockdown/RHEL9-STIG/blob/d01963d8216a156078a9dbcec7220b60d9eb955a/tasks/Cat2/RHEL-09-251xxx.yml#L44-L117)
can move the host interface into the drop zone before the role reloads
the permanent service list. The generated RHEL 9 playbook activates the
role's existing SSH service allowance in the running configuration as well.
It leaves the zone target and allowed services unchanged from the upstream
policy. The role assumes standard SSH on the host. Confirm recovery console
access before applying. A successful preview cannot guarantee connectivity.

The role can report settings that require manual review even when every
Ansible task succeeds. The recap counts completed, visible Lockdown warning
tasks. It excludes skipped and hidden tasks. A reboot warning in check mode
is a prediction. If the role defers a required reboot during apply, the
immediate verification reflects the host before restart. After the planned
restart, rescan to verify the active settings.

On RHEL 9, review services that use systemd user namespaces before applying
the STIG role. RHEL-09-213105 sets `user.max_user_namespaces` to zero.
On a RHEL 9.9 test VM this prevented `irqbalance.service` from starting
with `PrivateUsers=yes`. Review `systemctl --failed` before and after
restart. If a service fails, check its journal and review the conflict with
the system owner. The benchmark scan alone does not verify service health.

**Apply whole role & verify** requires a matching successful preview. The
workflow checks the saved evidence, profile, host identity, access settings,
playbook and collection contents again. It uses the same approval path for
manual and automatic runs. It reassesses before making changes and after
Ansible runs. A successful playbook alone cannot establish compliance.
See [community role controls](../../guides/web-console.md#preview-and-apply-community-roles).

For catalog OpenSCAP **Preview fixes**, Kerkov includes the pinned
[community.general.ini_file](https://github.com/ansible-collections/community.general/blob/049524674b13ad9782849c427266935c8ec61954/plugins/modules/ini_file.py)
and [ansible.posix.sysctl](https://github.com/ansible-collections/ansible.posix/blob/e54b8bf68f583f2324861a8cb113d4f1bb20f3de/plugins/modules/sysctl.py)
modules when the selected checks need them. The controller caches their
verified contents under COMPLIANCE_PROJECTS_DIR and copies only the needed
modules alongside the generated playbook. Their SHA-256 digests are bound to the
preview and rechecked before approved remediation. This keeps the upstream
playbook intact and leaves the controller's installed collections alone.

Starting firewalld can interrupt the SSH connection used for assessment and
verification. Installing it can enable the service at the next boot through
the systemd preset. Kerkov leaves both checks for manual review on any SSH port.

### Custom profiles from the web console

**New profile** on the Compliance screen builds an assessment from file,
package, and service checks. Kerkov saves your checks under
`COMPLIANCE_PROJECTS_DIR/custom/` and generates an InSpec snapshot at scan time.
The current profile revision is checked before preparing a scan. Reassessment
uses the snapshot stored with the original run.

In the browser, choose a **Benchmark** in the `/assess` card or in **Compliance**
and select **Find matching profile**. A read-only SSH probe
uses the current approval mode and trusted host key. The recommendation is
shown in Conversation for review before the normal assessment begins.

## Prepare a profile and SSH access

The default image is `cincproject/auditor:7`. Set `CINC_DOCKER_IMAGE` in your
operator configuration to select a specific official release or digest. Kerkov
pulls it only when missing, resolves its immutable local image ID, and executes
that ID. It records the configured reference and resolved ID in the run manifest.
It does not update an already-cached tag on each scan.

### Catalog and URL downloads

Select a community InSpec profile to check its source. If the check fails,
review the error and choose **Check profile again**. For a new profile,
review the revision and dependencies under **Assessment**, then choose
**Download & prepare**. Once Kerkov verifies the prepared copy, **Scan host**
appears. Preparation and scanning each use the current approval mode.
Subsequent scans reuse the prepared copy.

If the downloaded copy fails verification or its revision has changed, choose
**Check profile again**. Review the source and dependencies before choosing
**Replace cached profile**. Scanning stays unavailable until the replacement
passes verification.

| Profile | Select for | Upstream |
| --- | --- | --- |
| Ubuntu 24.04 STIG | Ubuntu 24.04 LTS | [MITRE SAF](https://github.com/mitre/canonical-ubuntu-24.04-lts-stig-baseline) |
| Ubuntu 22.04 STIG | Ubuntu 22.04 LTS | [MITRE SAF](https://github.com/mitre/canonical-ubuntu-22.04-lts-stig-baseline) |
| RHEL 9 STIG | Red Hat Enterprise Linux 9 | [MITRE SAF](https://github.com/mitre/redhat-enterprise-linux-9-stig-baseline) |
| RHEL 8 STIG | Red Hat Enterprise Linux 8 | [MITRE SAF](https://github.com/mitre/redhat-enterprise-linux-8-stig-baseline) |
| Linux hardening | General Linux host checks | [DevSec](https://github.com/dev-sec/linux-baseline) |
| CIS Linux (distribution independent) | CIS Distribution Independent Linux 2.0.0 | [DevSec](https://github.com/dev-sec/cis-dil-benchmark) |
| OpenSSH hardening | Linux hosts running OpenSSH | [DevSec](https://github.com/dev-sec/ssh-baseline) |
| Apache HTTP Server hardening | Linux hosts running Apache HTTP Server | [DevSec](https://github.com/dev-sec/apache-baseline) |
| NGINX hardening | Linux hosts running NGINX | [DevSec](https://github.com/dev-sec/nginx-baseline) |

Match the OS release or installed service before scanning. Community profile
runs collect assessment evidence. For your own public GitHub repository, paste
the URL in **Customize → Profile imports** and choose **Validate URL**. Catalog
and custom URLs follow the same preparation path.

URL validation checks HTTPS/GitHub syntax, public repository accessibility, a
usable revision and an ordinary root `inspec.yml` with supported metadata. It
does not execute profile code, download the archive, validate every control or
assess a target. Invalid links, unavailable/private repositories, missing profile
metadata and API rate limits produce an actionable error before preparation.
Only `https://github.com/owner/repository` and optional `/tree/branch-or-tag`
URLs are accepted. Credentials, query strings, fragments, subdirectory URLs and
slash-containing branch/tag URLs are unsupported in this version.

Validation displays the resolved project commit and each direct and transitive
dependency's GitHub URL and full Git commit. Imported dependencies must use a
public GitHub repository root in `git` and a full commit in `ref` that is
reachable from that repository's default branch.

**Download & prepare** requires normal tool approval and `EXECUTION_ENABLED`
because trusted profile code may execute
during Cinc's offline check. Kerkov verifies that the reviewed commit is
reachable from the repository's default branch or the branch or tag in the URL.
It downloads that exact commit even if the branch has advanced, then rebuilds
the offline bundle and lockfile for Cinc to check.
**Scan host** starts the target assessment. Supply an inputs file when the
profile requires environment-specific inputs.

Ready copies live under `COMPLIANCE_PROJECTS_DIR`, outside the source repository.
Selecting a downloaded catalog project checks the local copy without contacting
GitHub. Choose **Check for updates** to compare the installed and upstream
revisions and dependency pins. When a new commit is available, choose
**Update to …** after reviewing it. Errors, timeouts and
cancellation during preparation retain the previous ready copy. Concurrent
preparation of the same source is rejected. After a successful refresh, old
cache generations are pruned. Saved assessment snapshots and reports remain
available. If another session refreshes a project you have selected, reselect
the project to pick up the new ready path.

The ready cache record stores the downloaded commit and source URL. The copy
also carries them in `.kerkov-source.json`. A scan or plan prepared directly
from the cache marks the source as cache-verified when the generation, source
identity and copied profile digest match the ready record. Other copies report
their sidecar metadata as self-reported.
Downloads reject unsafe redirects, traversal, archive links/special
files, duplicate files, and excessive compressed/expanded content. Preparation
requires a local Unix-socket Docker daemon on Linux/macOS/WSL. Only the staged
project is mounted for preparation; assessment SSH files are not mounted there.

The CLI/model-facing tool has these operations:

```json
{"action": "benchmarks"}
{"action": "list"}
{"action": "import_fix", "fix_id": "<ID from community_fix_catalog>"}
{"action": "validate", "url": "https://github.com/dev-sec/linux-baseline"}
{"action": "prepare", "url": "https://github.com/dev-sec/linux-baseline", "expected_commit": "<validated commit>"}
{"action": "prepare", "url": "https://github.com/dev-sec/linux-baseline", "expected_commit": "<validated commit>", "refresh": true}
```

Invoke them with `compliance_profile`. Use `benchmarks` to look up eligible
profiles without reading the project cache. The `openscap.automatic_fixes`
table groups platforms by benchmark title. Mapped profiles support automatic
fixes for eligible checks even though they have no whole-profile import.
Select these profiles in the workflow without `prepare` or `import_fix`.

The full `list` includes the same table, cached projects, the InSpec `catalog`
and `community_fix_catalog` IDs for `import_fix`. An approved import caches the
pinned source and returns its review preview. `prepare` returns a ready `profile` path
for `compliance_scan`. It requires an active engagement for private preparation
logs. The read-only `benchmarks`, `list` and `validate` actions run no processes
and are the only actions that allow saved grants. Preparation defaults to
600 seconds (the `timeout_seconds` range is 30–1,800). A ready copy can be reused offline
without `expected_commit`. The cache is shared across engagements.
Upstream checks and downloads require direct access to GitHub. They ignore
ambient proxy and CA override variables and use GitHub's anonymous API quota.
Upstream licenses and notices remain with the downloaded project.

Profiles are trusted executable Ruby, including any local resources. Review and
select a profile matching the target OS and benchmark. Kerkov accepts an existing
**local InSpec project directory with `inspec.yml`**, including custom resources,
inputs and prepared offline profile dependencies. You can use downloaded
projects without rewriting their controls or registering a built-in baseline.
Direct URLs in `compliance_scan`, gem dependencies and automatic dependency
installation during assessments remain unsupported; use `compliance_profile`
for URL preparation first.
Profile metadata must have a simple `name`. The snapshot excludes `.git`, the
workspace artifact subtree, and the explicitly supplied SSH/input files. It refuses
profiles rooted inside that artifact subtree, unreadable directories, symlinks,
and special files and is bounded to 5,000 files / 64 MiB. Rejected
snapshots are removed before returning the error. Its SHA-256
covers the ordered relative file paths and contents. The entire copied profile
is mounted read-only for that assessment.

### Reuse an existing profile project

For projects already downloaded using other tooling, the local workflow remains
available:

1. Download or check out a reviewed upstream release into a local directory.
   Pin its full commit or retain a verified release archive; keep its license
   and notice files. The catalog/URL workflow above automates acquisition when
   using a supported public GitHub project.
2. If `inspec.yml` declares `depends`, prepare the dependencies using upstream
   `inspec vendor` or `cinc-auditor vendor`. Review the resolved versions before
   scanning. The project must contain a version-1 `inspec.lock` and unpacked
   `vendor/<cache-key>/` directories for every dependency, including transitive
   resources. Cache keys must be SHA-256 content hashes or full Git commit IDs.
   Gem resource packs and archive-only cache entries are unsupported.
3. Supply a reviewed inputs file when the project needs environment-specific
   values. Use the upstream input definitions; do not guess approved users,
   time sources or other organizational settings.
4. In the console, choose **Existing InSpec project**, enter its local directory
   and optional inputs file, then choose **Scan host**. An Ansible profile
   is needed only when explicitly requesting preview/apply remediation.
   The CLI's `compliance_scan` uses the same project directory and inputs file.

For an installed Cinc Auditor, preparation uses:

```bash
cinc-auditor vendor /absolute/path/to/reviewed-project
```

Alternatively, prepare a downloaded public project with the scanner image:

```bash
docker run --rm --user "$(id -u):$(id -g)" \
  --read-only --tmpfs /tmp --env HOME=/tmp \
  --mount type=bind,src=/absolute/path/to/reviewed-project,dst=/profile \
  cincproject/auditor:7 vendor /profile
```

Preparation can access the upstream dependency sources and writes the lockfile
and vendor directory; it is separate from an assessment. For private sources,
prepare with your existing authenticated tooling rather than embedding secrets
in project metadata. Transfer the complete prepared directory for offline use.

Kerkov checks that the declared and locked dependency graphs agree and that
every referenced vendor entry is present inside the project before execution.
It rejects missing entries, gem dependencies, cycles, active cache locks,
nested vendor caches, and graphs exceeding 64 dependencies or 8 levels. Flatten
any dependency's own vendor cache into the root project cache during preparation.
The full bundle remains subject to the 5,000-file / 64 MiB snapshot limit.
Missing dependencies never trigger a scanner download. Source URLs and original
checkout paths in the lockfile are locators for preparation; execution uses the
copied vendor entries. Cinc receives a private writable temporary cache while
the evidence snapshot stays read-only.

The scan manifest and saved web plan record the original project name/version
and each dependency's name, profile name, version and cache key. These fields
exclude input defaults and source credentials. The bundle's `profile_sha256`
hash covers its actual files, including controls, libraries, inputs declared in
metadata, lockfiles and vendored resources; a vendor cache key is not a separate
Kerkov attestation of upstream authenticity. Reassessment uses the original
snapshot and rejects changed bundle contents. HTML/JSON exports retain the
project/dependency identity alongside the saved evidence and hashes.

Useful upstream projects include the
[MITRE SAF validation profiles](https://saf.mitre.org/framework/validate) for
technology-specific STIG assessments and the
[DevSec Linux baseline](https://github.com/dev-sec/linux-baseline) for general
hardening checks. Profile coverage, supported targets, manual checks and input
requirements come from those projects. Kerkov has no MITRE- or DevSec-specific
execution path. Use the [OpenSCAP workflow](#assess-with-openscap) for SCAP
datastreams. The InSpec project catalog accepts InSpec profiles.

A small starter profile ships at:

```text
src/kerkov/config/compliance/linux-example/
```

Locate the installed example with:

```bash
uv run python -c 'from pathlib import Path; import kerkov.config; print(Path(kerkov.config.__file__).parent / "compliance" / "linux-example")'
```

Copy it into the workspace and review it. It checks `/etc/passwd` ownership and
whether `sshd -T` reports direct root login disabled. Use sufficient privileges
for `sshd -T`. This is an integration example, **not a CIS/STIG benchmark**.

Provide a dedicated SSH private-key file and an independently trusted
`known_hosts` file. On POSIX the key must belong to the current user and have
owner-only permissions, such as 0600 or 0400. Only those individual files are mounted, read-only; Kerkov does
not mount your whole home directory, forward an SSH agent, or expose the Docker
socket to the scanner. Encrypted keys requiring interactive passphrases and
password authentication are not exposed by this first version.

Host-key verification is explicitly enabled. Unknown or mismatched keys fail;
Kerkov never adds trust-on-first-use entries. Host SSH configuration is not
inherited, so proxies/jump hosts and custom SSH aliases must not be assumed.
With a local Unix-socket daemon, native Linux Docker uses host networking for
loopback targets. Docker Desktop, including its WSL integration, routes
`127.0.0.1` and `localhost` through `host.docker.internal`. The generated SSH
configuration sets `HostKeyAlias` to preserve the approved host and port.
Existing trusted or hashed entries still apply. The scanner leaves trust files
unchanged and records both the target and the transport route in the manifest.
Other Docker Desktop loopback addresses and remote Docker endpoints for
loopback scans are rejected before container creation.

Other addresses must be reachable directly from the scanner. An explicitly
selected `host.docker.internal` is a separate SSH identity and needs a matching
known-host entry. For non-default ports, use `[host]:port`.

A follow-up scan may use an earlier completed assessment's `profile` snapshot.
Its name and SHA-256 must still match that assessment's manifest; changed or
incomplete snapshots and other artifact directories are rejected.

## Run an assessment

Arguments to `compliance_scan`:

```json
{
  "host": "192.0.2.10",
  "user": "audit",
  "profile": "profiles/linux-baseline",
  "private_key_file": "/home/operator/.ssh/audit_key",
  "known_hosts_file": "/home/operator/.ssh/known_hosts",
  "sudo": true,
  "timeout_seconds": 900,
  "max_controls": 30
}
```

Replace the example address and controller-local credential paths. Paths relative
to the active engagement workspace cannot escape it, including through symlinks;
absolute local paths are accepted. Docker mount paths cannot contain commas or
control characters. `sudo=true` requests target-side elevation and requires
noninteractive sudo authorization; no sudo password is sent in tool arguments.
Assessment profiles can issue commands on the target and execute code in the
scanner. Assessment is not an enforced read-only permission boundary.

| Parameter | Default | Meaning |
|---|---|---|
| `host`, `user` | Required | SSH hostname/IP reachable from the container and login user. No credential-bearing URI. |
| `port` | `22` | SSH port, 1–65535. |
| `profile` | Required | Reviewed local InSpec project with any dependencies already locked and vendored. |
| `private_key_file` | Required | Owner-only local SSH private-key reference. |
| `known_hosts_file` | Required | Trusted local known-hosts reference. |
| `inputs_file` | — | Optional reviewed local YAML input file, mounted read-only. Input values are not tool arguments. |
| `sudo` | `false` | Request target-side sudo for assessment commands. |
| `timeout_seconds` | `600` | Preflight, optional image pull, and assessment deadline, 1–3600 seconds. Bounded container cleanup follows. |
| `max_controls` | `30` | Returned controls, 1–200, with errors/failures first. Full normalized results remain on disk. |

`EXECUTION_ENABLED=false` prevents Docker access and run artifact creation. The
tool is registered for both CLI and web sessions through ToolSuite and is absent
from built-in agent whitelists. Default approval rules leave it unmatched, so
NORMAL and STRICT modes prompt. Mutable executable profiles are not offered as
saved interactive grants. No target software or configuration is installed or
changed by built-in preparation tasks; reviewed profiles themselves remain
trusted executable input.

## Results, artifacts, and cleanup

Each assessment gets `artifacts/compliance/scan-*/` in the shared root engagement
workspace. It contains the profile snapshot, generated connection settings,
`scanner.log`, exact `output/source.json`, complete `normalized.json`, and
`manifest.json`. The container writes evidence into a dedicated `output/` directory;
normalization reuses that source without making a second full copy.
Credential file contents are not copied into these artifacts. Raw scanner JSON
can contain input values and sensitive configuration details; directories are
private on POSIX, and artifacts remain plaintext on local disk.

The manifest records the explicit SSH target, sudo request, profile snapshot hash,
image reference/ID, container name, execution outcome, and evidence references.
Image and cleanup diagnostics remain in the result and manifest when execution
fails or is cancelled. Timeouts name the phase that exhausted the deadline.
When Cinc exits unsuccessfully, Kerkov checks the last 32 KiB of `scanner.log`
for common connection, host-key, authentication and sudo errors. It reports
a short explanation and a `failure_code` without copying the log into chat.
For an unrecognized failure, inspect the saved log on the controller.
It does not infer or update ledger asset bindings. Record confirmed findings
through [`ledger`](ledger.md) with appropriate evidence links.

Cinc exit codes 0, 100 (test failures), and 101 (skips) are accepted only when a
valid report is present. Other exit codes, missing/malformed evidence, failed
profiles, and cleanup errors fail the tool call. A completed assessment with
failed controls is a successful execution with findings, not a clean bill of
health. Summaries separate passed, failed, errored, skipped, empty and waived
controls. Mixed pass/skip controls remain skipped and exceptions remain errors.
A control is waived only when the report explicitly marks it skipped due to a
waiver; expired waivers and waivers that allow evaluation preserve test outcomes.
Failures and errors take precedence even when waiver data is present. Unknown
status strings are errors. Full per-control test counts remain available. Raw
messages, code, inputs, backtraces, and resource payloads are excluded from model
summaries.

Fresh assessments carry `evidence_status: "scanned"` in their results, normalized
reports, and manifests. Importing existing JSON uses `evidence_status: "imported"`.

The runtime uses a fresh ownership-labeled container, drops capabilities, uses a
read-only root filesystem, and mounts the profile/configuration/SSH files
read-only. It publishes no ports, uses no privileged mode, and mounts no Docker
socket. Cleanup verifies this run's ownership labels before removal; an unrelated
container is never removed on a name collision. Timeout/cancellation terminate
the local Docker client and remove the owned scanner container, including a
container whose creation finishes after cancellation. If Docker is unavailable
during cleanup, inspect the saved container name and ownership labels. Stopping
the scanner cannot roll back changes made by trusted profile code or guarantee
that every remote command has terminated.

## Import existing evidence

`compliance_report` reads existing Cinc/InSpec JSON and OpenSCAP XCCDF or ARF XML.
Evidence import works with execution disabled and requires only a local file and
an active engagement workspace.

```json
{
  "report": "reports/audit.json",
  "expected_profile": "linux-baseline",
  "max_controls": 30
}
```

| Parameter | Default | Meaning |
|---|---|---|
| `report` | Required | Local report, up to 64 MiB (256 MiB for ARF). Relative paths stay workspace-confined; absolute paths are accepted. |
| `format` | `cinc` | Use `cinc` for Cinc/InSpec JSON or `openscap` for XCCDF/ARF XML. |
| `expected_profile` | — | Require the named Cinc profile or the full XCCDF profile ID. |
| `result_id` | — | Exact XCCDF TestResult ID, required when an OpenSCAP report contains multiple assessments. |
| `max_controls` | `30` | Returned controls or XCCDF rule results, 1–200. Saved normalization retains all entries. |

Successful imports preserve an exact source copy, its SHA-256, import time, and
normalized JSON under `artifacts/compliance/report-*/`. Reports within the input
size limit that are rejected by either parser still return the evidence path
and hash. Imported host labels
are not independently authenticated. Hashes identify bytes, not the producer.
The importer does not certify compliance, bind resources, approve exceptions,
or update the ledger. Its default approval scope is the exact report
call. `max_controls` and runtime deadlines do not enter saved rules.

The importer rejects duplicate keys in Cinc JSON objects. In XCCDF, the selected
TestResult may reference at most one profile and one benchmark. The benchmark ID
must agree with the enclosing Benchmark when both specify an ID. Each override
must contain exactly one original outcome and one replacement outcome.

### OpenSCAP evidence

Set `format` to `openscap` to import XCCDF 1.1/1.2 Benchmark or TestResult XML, or
XCCDF results embedded in ARF 1.1. The parser rejects DTDs, malformed reports,
missing completion times, empty results, duplicate TestResult IDs, and missing
or unsupported outcomes. Normalized rule results are capped at 16 MiB to prevent
repeated benchmark definitions from amplifying a small input. Reports exceeding
that cap are rejected with their original evidence preserved. It resolves
neither XML entities nor network resources.

The summary distinguishes `pass`, `fail`, `error`, `unknown`, `notapplicable`,
`notchecked`, `notselected`, `informational`, `fixed`, and `waived`. It includes the
selected result, profile, assessment time, reported targets, and a bounded list
of rules with errors and failures first. Repeated results for one rule are
retained as distinct instances. `evaluated_rule_result_count` counts pass and
fail results only. Reassess a `fixed` rule to verify its outcome.
XCCDF overrides are normalized as waived, never passed; the original and replacement
outcomes, authority, time and remark remain in the normalized artifact and control
review. Summaries return rule ID, title, outcome, severity, identifiers and instance
count; descriptions, rationales and instance payloads remain in artifacts and exports.
ARF has a separate 256 MiB input limit because it embeds benchmark and system
evidence; XCCDF and source datastreams retain the 64 MiB limit.
Control reviews include bounded benchmark descriptions and rationales when
available. These explain the check; they are not observed target evidence.

## Assess with OpenSCAP

In **Workflows → Compliance**, select **SCAP datastream**. Enter the path to a
reviewed, self-contained SCAP source datastream on the controller and select
**Inspect datastream**. Relative paths resolve within the engagement workspace.
Inspection reads the local file, displays its SHA-256, and lists non-abstract XCCDF
profiles from the default checklist used by the scanner. It can run with execution
disabled. Changing the path clears the digest and profile selection. Scan
preparation rechecks the selected digest and profile before requesting approval.

Select a profile, enter the target distribution and the release reported by
Ansible, and select **Scan host**. Enter a major version followed by `.*` (such
as `9.*`) to allow any minor release in that series. The controller can check
its own Ansible executable and the local SSH files. If Ansible is missing, install it and
select **Recheck Ansible** to update readiness with the current profile intact.
The approved scan checks target access,
privileges, Python, platform and OpenSCAP. In chat, supply the same settings
including the full XCCDF profile ID and digest for `compliance_scan`. Use
`oscap info <datastream>` on a system with OpenSCAP to inspect the datastream. It can also
list profiles from other checklists.

OpenSCAP assessment needs Ansible on the controller and Python and `oscap` on
the target. The approved scan stages the reviewed XML over SSH in a private
directory, verifies the staged SHA-256, and scans that exact file. The
assessment preserves XCCDF and ARF XML, HTML and a per-host manifest.
Managed assessments normalize the ARF evidence so benchmark titles and guidance
remain available when the separate XCCDF results contain only a `TestResult`.
A controller run manifest also records completion, failure or cancellation;
its path is returned as `run_manifest_artifact`. SSH known-hosts paths must not
contain double quotes, `%`, `$`, or control characters, which can change SSH's
interpretation of the selected trust file.

### OpenSCAP community profiles

Choose the benchmark for the target's distribution and release and select **Scan host**.
The profile card supplies both the datastream and the exact XCCDF profile.
Expand **Profile source and dependencies** for the publisher and profile ID.
The prepared plan records the resolved release and digests. **CIS** selects the
Level 1 Server option on supported OpenSCAP hosts. Choose **CIS Level 2 Server**
explicitly for the more restrictive profile.

| Benchmark | Target releases | XCCDF profile suffix |
|---|---|---|
| CIS Level 1 Server | RHEL, AlmaLinux and Rocky Linux 9 and 10 | `cis_server_l1` |
| CIS Level 1 Server | Ubuntu 24.04 LTS and Debian 12, 13 | `cis_level1_server` |
| CIS Level 2 Server | RHEL, AlmaLinux and Rocky Linux 9 and 10 | `cis` |
| CIS Level 2 Server | Ubuntu 24.04 LTS and Debian 12, 13 | `cis_level2_server` |
| [NIST SP 800-171 Rev. 3](https://github.com/ComplianceAsCode/content/blob/v0.1.83/controls/nist_800_171.yml) | RHEL 9 and 10, AlmaLinux 9, Rocky Linux 9 and 10 | `cui` |
| HIPAA Security Rule | RHEL, AlmaLinux and Rocky Linux 9 and 10 | `hipaa` |
| BSI SYS.1.1 and SYS.1.3 | RHEL, AlmaLinux and Rocky Linux 9 and 10 | `bsi` |
| ACSC Essential Eight | RHEL, AlmaLinux and Rocky Linux 9 and 10 | `e8` |
| ANSSI BP-028 Intermediary | RHEL, AlmaLinux and Rocky Linux 9 and 10, Debian 12 and 13 | `anssi_bp28_intermediary` |
| IEC 62443-4-2 SL2 | RHEL 9, AlmaLinux 9 and Rocky Linux 9 | `iec_62443_sl2` |
| DISA STIG | RHEL 9 and 10, Ubuntu 24.04 LTS | `stig` |
| STIG-aligned | AlmaLinux and Rocky Linux 9 and 10 | `stig` |
| [PCI DSS v4.0.1](https://complianceascode.github.io/content-pages/guides/ssg-rhel9-guide-pci-dss.html) | RHEL 8, 9 and 10, AlmaLinux and Rocky Linux 9 and 10 | `pci-dss` |
| [STIG mapped (partial)](#mapped-profile-coverage) | Debian 12, 13 | `stig_mapped` |
| [PCI DSS mapped (partial)](#mapped-profile-coverage) | Debian 12, 13 and Ubuntu 24.04 LTS | `pci_dss_mapped` |

These profiles support [automatic and individual fixes](../../guides/web-console.md#select-openscap-fixes)
from a saved scan with root or noninteractive sudo access. The assessment and
preview must use the same benchmark even when two profiles share a datastream.
For RHEL 9 STIG, detection selects OpenSCAP when both `/usr/bin/oscap` and
`/usr/bin/python3` are executable. Otherwise it selects the MITRE InSpec
assessment. You can also select **RHEL 9 STIG** manually to use MITRE and
the [Ansible-Lockdown role](#community-remediation-library).

**STIG-aligned** means the distribution adapted RHEL content. Some Rocky Linux
checks retain RHEL titles. The scan and the fixes use Rocky Linux files and
check the target release. These results do not establish DISA certification.
On RHEL, AlmaLinux and Rocky Linux 9, Apply ensures `initscripts-service` is present
when selected tasks use `/usr/sbin/service` to restart auditd.
For selected audit watches on AlmaLinux and Rocky Linux 10, Apply ensures the
`audit-rules` package is present and restricts group and other access to the
default `audit.rules` file if the package creates it. Existing files keep their
permissions unless you also select a permission fix.

Apply checks the local RPM database first so these two prerequisites do not
require repository access when already installed. If DNF cannot refresh its
metadata for a missing package, check the host's network and enabled mirrors.
Kerkov leaves the repository settings unchanged. Review verification for
partial changes and rescan after restoring package access.

On Debian and Ubuntu, standard package installs and removals in selected
OpenSCAP fixes wait up to five minutes for APT if an update holds the dpkg
lock. Apply leaves the updater and its lock alone. If the wait expires,
review verification and rescan once the update finishes.

Debian and Ubuntu AIDE fixes install `aide` and `aide-common` without optional APT
recommendations. This keeps the database tools available and avoids installing
a mail server as a side effect. The preview lists the packages. If installing
audit tools creates a new `/etc/audit/rules.d/audit.rules`, Apply restricts
group and other access to that file. Installation can make more audit checks
applicable. Review these separately from previously passing checks that failed
verification. If all the selected checks passed and the only new failures
were previously inapplicable, Kerkov can offer another pass for eligible
checks. A changed selection or a report with check errors stops this shortcut.

#### SCAP content updates

For RHEL, Ubuntu, Debian and non-STIG profiles on AlmaLinux 9, the controller checks
the [latest stable ComplianceAsCode release](https://github.com/ComplianceAsCode/content/releases/latest)
on the first new scan or playbook import after six hours. Browsing profiles
works offline. The first download is about 210 MB. Kerkov checks GitHub's
asset digests, the published SHA-512 checksum and the selected files before
using a release for a profile. Each profile remembers its last compatible release.
If an update is interrupted or drops a profile, its playbook or its shared
controls, Kerkov can revalidate the cached release for that profile. This also
applies when a new playbook has an unsupported structure. A scan using this
fallback displays a warning and records the version it used. Kerkov remembers
the incompatible release for up to six hours, then tries again on the next scan
or import. Other profiles can still update. If a first scan has no compatible
content, preparation stops. Kerkov still reuses the verified release for other
profiles during that interval. Checksum errors, changed tags and downgrades from the
publisher also stop preparation.

A new release can change the tasks behind a rule. Automatic selection checks
the task groups, including nested tasks, for known modules, directives and
commands in addition to checking the rule IDs and disruption tags. For
example, automatic permission fixes can set modes on files and directories.
Tasks that touch timestamps require individual review. An automatic auditd
restart requires a matching audit rule change in `/etc/audit/rules.d/logins.rules`
or `/etc/audit/audit.rules`. On RHEL 9, AlmaLinux 9 and Rocky Linux 9, the
restart can regenerate the combined rules file with group read access.
For these reviewed login rules the plan removes group and other access from
the combined file after a restart, preserving the requested permissions
without triggering another restart on the next run.

Apply reassesses the host before running a saved plan. If a selected check
already passes, the plan stops before remediation. Use the latest scan to
select any remaining fixes. Treat the upstream publisher as a source of
executable code and review the planned changes before approval.

The release and file digests belong to the saved assessment. Preview, Apply,
verification and **Rescan saved profile** reuse that release, even after an
update. Start a new assessment to use new content. Older saved assessments
using 0.1.82 still resolve to their original files. Keep the cache for offline
use. If you clear it, restoring a release requires network access and the
original archive must still match the saved digests.

AlmaLinux 9 STIG, AlmaLinux 10 and Rocky Linux use the respective
[AlmaLinux](https://git.almalinux.org/rpms/scap-security-guide) or
[Rocky Linux](https://git.rockylinux.org/staging/rpms/scap-security-guide)
AppStream build (under 4 MB per RPM). Kerkov reads the RPM without installing
it or running its scripts. Distribution builds retain their own reviewed
SHA-256 digests because upstream and distribution files differ. Kerkov keeps separate caches under
`COMPLIANCE_PROJECTS_DIR/scap/`. Concurrent requests for the same release
share one download. A waiting request can be cancelled independently.
Subsequent scans reverify cached content.
Reassessment uses the original run's datastream snapshot. The approved
OpenSCAP call checks the target distribution and requires the matching major
version or Ubuntu 24.04 before staging the content. Ansible is required on
the controller. Target scanner installation uses the separate provisioning flow.

On Debian and Ubuntu, OpenSCAP 1.3 can occasionally stop responding during
a scan. For a verified catalog profile with a timeout of at least 180 seconds,
Kerkov can retry the read-only evaluation once within the original deadline.
It requires a minute with every scanner thread waiting on a lock and no
observed progress. It stops the stalled scanner, checks the datastream
digest again and refuses to reuse partial reports. The assessment manifest
records the number of scanner attempts. This never repeats remediation.

These checks produce host configuration evidence for the selected baseline.
An automatic fix can only address an eligible failed technical check. Policies,
organizational controls and other systems still need their own review.
The NIST Rev. 3 profile does not assess [CMMC Level 2](https://dodcio.defense.gov/Portals/0/Documents/CMMC/AssessmentGuideL2v2.pdf),
which uses Rev. 2.
PCI DSS validation uses the applicable reporting method from the organization's
acquirer or payment brand.
[PCI SSC validation guidance](https://www.pcisecuritystandards.org/faqs/1473/).

### Mapped profile coverage

The [0.1.83 release](https://github.com/ComplianceAsCode/content/releases/tag/v0.1.83)
has no native STIG or PCI DSS profile for Debian 12 or 13, or PCI DSS profile
for Ubuntu 24.04. Kerkov labels these local profiles **mapped (partial)**.
They cover a subset of host settings and cannot establish compliance with
the full benchmark. The table shows the 0.1.83 rule counts. Kerkov computes
coverage again for each release and records the result in the plan.

| Target | Reference profile | Selected rules |
|---|---|---:|
| Debian 12 | Ubuntu 22.04 STIG | 84 |
| Debian 13 | Ubuntu 24.04 STIG | 86 |
| Debian 12 | RHEL 10 PCI DSS v4.0.1 | 159 |
| Debian 13 | RHEL 10 PCI DSS v4.0.1 | 160 |
| Ubuntu 24.04 LTS | RHEL 10 PCI DSS v4.0.1 | 156 |

Kerkov starts with the target release's CIS Level 2 Server rules. It keeps
matches with the same rule ID, the same exported check values and a shared
OS Security Requirements Guide identifier or PCI DSS requirement number.
Rules with unmet dependencies drop out. Some selected rules may be
inapplicable on the assessed host.

Only the target release's checks and matching Ansible tasks run. A mapped
profile never imports the entire Level 2 playbook into the remediation
library. Kerkov builds the local and reference profiles from the same verified release.
It checks the generated datastream, playbook and selected rule IDs against the
resolved digests. If the scanner returns a
different rule set, the assessment stops before remediation.

### Provision a missing scanner

Ask in chat to install OpenSCAP on the selected target, or call `ansible` with
`playbook: "builtin:openscap_install"`, an explicit static inventory and host
limit, and `check: false`. This is a separate operation under the normal tool
approval policy. It uses privilege escalation and the target's existing
repositories. The playbook supports Debian, Ubuntu, Red Hat Enterprise Linux,
AlmaLinux, Rocky Linux and Fedora. It installs the release-appropriate scanner package when
`/usr/bin/oscap` is missing. In check mode it reports whether the scanner is
present and whether installation is needed; it neither installs packages nor
runs scanner verification. Supply benchmark content separately. For offline
targets, provision OpenSCAP and its libraries using the target's approved
package repository or an offline package bundle.

### Assess multiple hosts with Ansible

For reviewed multi-host runs, use `builtin:openscap_assess` with a static
inventory, or declare `openscap_assess.yml` in an engagement Ansible profile.
Start with `openscap-vars.example.yaml`. Set the distribution, exact release or
major version pattern (such as `9.*`), full XCCDF profile ID, absolute datastream
path, and SHA-256. The path is on the target
by default. To upload a reviewed controller file, set
`openscap_controller_content: true`. Configure SSH host-key verification and
`become` in the reviewed inventory where applicable.

```json
{
  "playbook": "builtin:openscap_assess",
  "inventory": "hosts.yaml",
  "vars_files": ["openscap-vars.yaml"],
  "limit": "applications",
  "check": false,
  "timeout_seconds": 1800
}
```

The playbook checks the platform and hashes a private datastream copy before
invoking the scanner on that copy. Controller content is also hashed and checked
against the reviewed digest before upload.
It requires `check=false` and runs without remediation or remote resource
fetching. It accepts OpenSCAP exit codes 0 and 2 as completed evaluations.
Missing reports, failed transfers, and other exit codes fail the Ansible run.
It saves the following under the returned `artifact_directory` for each host:

```text
openscap/<inventory-alias>/results.xml
openscap/<inventory-alias>/results-arf.xml
openscap/<inventory-alias>/report.html
openscap/<inventory-alias>/manifest.json
```

The manifest records the inventory alias and address, platform, content path
and digest, selected profile, scanner version, and exit code. Import
`results.xml` or `results-arf.xml` with `compliance_report` and
`format: "openscap"`. Check the Ansible recap for failed or unreachable hosts
before interpreting coverage. The playbook removes each host's temporary
directory on normal success or failure. An interrupted controller can leave
remote work or temporary files behind.

## Remediate and reassess

Cinc profiles express checks in Ruby; Ansible playbooks express changes in YAML.
There is no automatic conversion of findings into reviewed remediation. Map failed
control IDs to appropriate trusted playbooks, inspect the proposed host/configuration
changes, obtain normal Ansible approval, and reassess against the same pinned
profile after execution. A successful remediation recap alone does not close a
finding. Exception approval, automatic drift comparison, scheduling, and
organization-wide certification are outside this first integration.

Managed OpenSCAP runs save a controller manifest with completion, failure or
cancellation status. Interrupted Ansible may leave remote temporary files. The
Compliance panel reports a pass only when selected rules have pass outcomes;
notapplicable, informational and other unresolved outcomes require attention.
Rules marked notselected remain outside that profile's scope and are not passes.
Offline imports retain individual XCCDF rule results; managed assessments project
them into the shared control view for review and export.

See the [Cinc container documentation](https://cinc.sh/docs/containers/) for the
upstream runtime and [Ansible automation](ansible.md) for remediation execution.

The trusted `builtin:openscap_assess` playbook accepts `openscap_binary` for
nonstandard scanner installations. It must be an absolute path ending in `/oscap`
(default `/usr/bin/oscap`); the selected executable is recorded in the manifest.
This validation does not authenticate the executable or grant execution permission.
