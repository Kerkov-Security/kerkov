# Install

Kerkov needs [uv](https://docs.astral.sh/uv/) and Python 3.11.5–3.14. A few features
have extra prerequisites, all optional:

- **Docker** with a running daemon — only for the managed OWASP ZAP and managed
  SearXNG integrations, and for running Kerkov itself in containers.
- **Syft / Grype** on `PATH` — for `sbom_generate` and `vulnerability_scan`.
- **[Chromium](#chromium)** — for the `browser` tool.

You can choose an interface and configure a provider interactively without a
`.env` file.

## Intel macOS build prerequisites

Patched `cryptography` releases no longer publish Intel macOS wheels, and
neither does `cbor2` 6.x, which patched `autobahn` requires for web installs.
Intel Macs build both from source. Install the Xcode command line tools, Rust,
and OpenSSL before using any of the installation methods below. With Homebrew:

```bash
xcode-select --install  # Skip if the command line tools are already installed.
brew install rust openssl@3
export OPENSSL_DIR="$(brew --prefix openssl@3)"
```

Run the installation command in the same shell so the build can find OpenSSL.
See the upstream [cryptography build instructions](https://cryptography.io/en/latest/installation/#building-cryptography-on-macos)
for other package managers. Do not downgrade cryptography or cbor2 to restore
wheel-only installation: the older Intel wheels, and the `autobahn` releases
that an older cbor2 would hold back, have known security vulnerabilities.

## Install from PyPI

Install the latest release as an isolated uv tool:

```bash
uv tool install --python 3.13 kerkov
kerkov
```

Use `"kerkov[web]"` to include the [web console](#the-web-console-optional). uv
downloads Python 3.13 if it is missing. If your shell cannot find `kerkov`, run
`uv tool update-shell` and open a new terminal.

[pipx](https://pipx.pypa.io/) works too: `pipx install kerkov`. Avoid a plain
`pip install` outside a virtual environment, because Kerkov's dependencies can
conflict with other packages.

Run [`kerkov update`](../reference/cli.md#kerkov-update) to upgrade a uv
install, or `pipx upgrade kerkov` for pipx. Uninstall with
`uv tool uninstall kerkov` or `pipx uninstall kerkov`. Your `~/.kerkov/` data is
left intact.

## From source

Use a checkout to contribute or to run unreleased changes:

```bash
git clone https://github.com/Kerkov-Security/kerkov.git
cd kerkov
uv sync --locked
uv run kerkov
```

On first launch, choose `cli` for the classic terminal prompt or `tui` for
the [full-screen terminal](../guides/terminal-ui.md). The `web` option needs
the [web extra](../guides/web-console.md#running-it). Kerkov can remember
your choice. See [Configuration](configuration.md) for provider setup.

Patched Soup Sieve releases require Python 3.11.5 or newer.
The development pin and one-line installer use Python 3.13.

!!! note "Command names in these docs"
    The rest of the documentation writes commands as `kerkov` and `kerkov-web`,
    the names an installed build puts on your `PATH`. From a source checkout,
    prefix them with `uv run` — `uv run kerkov --mode purple`.

## Install directly from GitHub

To install the current `main` branch as an isolated uv tool without a working
tree:

```bash
uv tool install --python 3.13 git+https://github.com/Kerkov-Security/kerkov.git
kerkov
```

## One-line installer (Linux and macOS)

Installs the latest [GitHub release](https://github.com/Kerkov-Security/kerkov/releases):

```bash
curl -fsSL https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/install.sh | bash
kerkov
```

The installer supports x86_64 and arm64. It installs uv if needed, provisions
Python when missing, and installs the wheel into an isolated uv tool
environment with commands in `~/.kerkov/bin`. It sets up `PATH` for bash, zsh,
fish, and sh login profiles; open a new terminal or run the printed `PATH`
command before launching. Run [`kerkov update`](../reference/cli.md#kerkov-update)
or re-run the installer to upgrade; uninstall with
`uv tool uninstall kerkov` (your `~/.kerkov/` data is left intact). If the
installer added uv and your shell cannot find it, use `~/.kerkov/bin/uv`.

Common variations:

```bash
# Pin a release
curl -fsSL .../install.sh | VERSION=0.2.0 bash
# Include the web console and download Chromium
curl -fsSL .../install.sh | bash -s -- --web --chromium
# Unattended: no Chromium, no shell-profile edits
curl -fsSL .../install.sh | bash -s -- --no-chromium --no-modify-path
```

It also seeds skills, agent profiles, `config/http_profiles.yaml`, and an empty
`approvals.yaml` override template under `~/.kerkov/`. A private
`.bundled-assets.json` records hashes of shipped files. Upgrades refresh defaults
that still match their recorded version, while preserving edits, unknown files,
credentials, and approval overrides. Differences without a recorded version are
preserved with a comparison notice. Symlinked files and directories are preserved.
Installed CLI and web sessions also perform this refresh at startup, including
after a direct `uv tool` upgrade. Source checkouts use repository assets directly.

## One-line installer (Windows)

In PowerShell (Windows PowerShell 5.1 or PowerShell 7):

```powershell
irm https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/install.ps1 | iex
kerkov
```

It mirrors the Linux and macOS installer: x86_64 and arm64, uv bootstrap,
Python 3.13, commands in `%USERPROFILE%\.kerkov\bin`, and the same seeded
defaults. Instead of editing shell profiles, it prepends that directory to your
**user** `PATH` in the registry and keeps `%VAR%`-style entries unexpanded.
Windows puts system `PATH` entries before user ones, so an older `kerkov`
installed system-wide still wins until you uninstall it.

Options are environment variables, plus flags passed through a script block:

```powershell
# Pin a release
$env:VERSION = '0.2.0'; irm .../install.ps1 | iex
# Include the web console and download Chromium
& ([scriptblock]::Create((irm .../install.ps1))) --web --chromium
# From a downloaded copy
powershell -ExecutionPolicy Bypass -File install.ps1 --no-chromium --no-modify-path
```

Some interactive features are POSIX-only. For example, `Ctrl-O` during a turn
needs a POSIX TTY; at the chat prompt it works everywhere.

## Manual install

To install a specific release file with pip, download the universal wheel from
[GitHub Releases](https://github.com/Kerkov-Security/kerkov/releases) and, with
a compatible Python (3.11.5–3.14) in an activated virtual environment:

```bash
python -m pip install /path/to/kerkov-<version>-py3-none-any.whl
kerkov --version
kerkov
```

## Docker Compose

Build the local image and start the hardened Kerkov + ZAP stack:

```bash
docker buildx build --load --file image/Dockerfile --tag kerkov:local .
export ZAP_API_KEY="$(openssl rand -hex 32)"
KERKOV_IMAGE=kerkov:local docker compose run --rm --service-ports kerkov
docker compose down
```

Kerkov runs as a non-root user on a read-only root filesystem. Runtime state
lives in the `kerkov-state` volume; `./workspace` is mounted at `/workspace`.
The ZAP API stays internal to the Compose network.

## The web console (optional)

The web console needs the `web` extra. Install `"kerkov[web]"` from PyPI, pass
`--web` to the installer, or run `uv sync --locked --extra web` in a checkout:

```bash
kerkov --interface web   # starts the server and opens a browser
kerkov-web runserver     # or start it directly on http://127.0.0.1:8764
```

See the [web console guide](../guides/web-console.md) for what it does and does
not support.

## Chromium

The `browser` tool needs Chromium. Install it with the same Playwright version
Kerkov uses. For a uv tool install on Linux or macOS:

```bash
"$(uv tool dir)/kerkov/bin/python" -m playwright install chromium
```

On Windows, in PowerShell:

```powershell
& "$(uv tool dir)\kerkov\Scripts\python.exe" -m playwright install chromium
```

From a checkout:

```bash
uv run python -m playwright install chromium
```

## OpenGrep (optional, for `sast_scan`)

`sast_scan` uses the local OpenGrep engine — no account or API key. Kerkov uses
an `opengrep` already on `PATH`, or you can install the official binary
explicitly:

```bash
kerkov setup opengrep
```

This verifies the download against the SHA-256 digest in GitHub's release
metadata and installs under `~/.kerkov/tools/opengrep/` without `sudo`. Scans
never install software themselves: if OpenGrep is missing, `sast_scan` reports
this command and stops before producing artifacts.

## Next

- [Your first engagement](first-engagement.md) — a ten-minute walkthrough.
- [Configuration](configuration.md) — credentials, `.env`, and precedence.
