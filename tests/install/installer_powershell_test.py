"""Parse the commands install.ps1 prints without running the installer."""

import base64
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "install.ps1"
ROUND_TRIP = r"""
$ErrorActionPreference = 'Stop'
$path = '{path}'
$ast = [Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$null, [ref]$null)
$helpers = $ast.FindAll({{
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -like 'Format-*'
}}, $true)
foreach ($helper in $helpers) {{ . ([scriptblock]::Create($helper.Extent.Text)) }}

$errors = $null
$printed = "$(Format-Command $path) tool uninstall kerkov"
$parsed = [Management.Automation.Language.Parser]::ParseInput($printed, [ref]$null, [ref]$errors)
if ($errors) {{ throw "$printed does not parse: $errors" }}
$words = @($parsed.EndBlock.Statements[0].PipelineElements[0].CommandElements.Value)
if (($words -join '|') -cne "$path|tool|uninstall|kerkov") {{ throw "Parsed as: $words" }}
if ((& ([scriptblock]::Create((Format-Literal "$path;")))) -cne "$path;") {{
    throw 'PATH literal changed'
}}
"""


def _single_quoted(value):
    for quote in "'\u2018\u2019\u201a\u201b":
        value = value.replace(quote, quote * 2)
    return value


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
@pytest.mark.parametrize(
    "home", ["Renée Smith", "D'Arcy", "D\u2019Arcy", "\u2018a\u201ab\u201b $x `y"]
)
def test_printed_commands_round_trip(shell, home):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    path = rf"C:\Users\{home}\.kerkov\bin\uv.exe"
    command = ROUND_TRIP.format(
        path=_single_quoted(path), script=_single_quoted(str(SCRIPT))
    )
    result = subprocess.run(
        [
            executable,
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(command.encode("utf-16-le")).decode(),
        ],
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
