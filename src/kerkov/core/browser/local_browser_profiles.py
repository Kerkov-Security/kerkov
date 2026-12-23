"""Find the Chrome or Edge profiles that hold the Playwright Extension."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, Optional

EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
EXTENSION_URL = (
    f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION_ID}"
)
CHROME = "chrome"
EDGE = "msedge"
BROWSER_LABELS = {CHROME: "Chrome", EDGE: "Edge"}


_PROFILE_DIRECTORY = re.compile(r"Default|Profile \d+")


@dataclass(frozen=True)
class BrowserProfile:
    """One browser profile; `name` is what the browser's profile menu shows."""

    channel: str
    directory: str
    name: str

    @property
    def label(self) -> str:
        profile = self.directory
        if self.name != self.directory:
            profile = f"{self.name} ({self.directory})"
        return f"{BROWSER_LABELS[self.channel]}, profile {profile}"

    def called(self, wanted: str) -> bool:
        return wanted.casefold() in (self.directory.casefold(), self.name.casefold())


def user_data_directory(
    channel: str,
    *,
    platform: str = sys.platform,
    environment: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Where the browser keeps its profiles; the Playwright server looks here too."""
    env = os.environ if environment is None else environment
    home = home or Path.home()
    if platform == "win32":
        local = Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local")
        vendor = ("Google", "Chrome") if channel == CHROME else ("Microsoft", "Edge")
        return local.joinpath(*vendor, "User Data")
    if platform == "darwin":
        support = home / "Library" / "Application Support"
        return support / ("Google/Chrome" if channel == CHROME else "Microsoft Edge")
    config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return config / ("google-chrome" if channel == CHROME else "microsoft-edge")


def profiles_with_extension(
    directories: Optional[Mapping[str, Path]] = None,
) -> List[BrowserProfile]:
    """Every profile with the extension, Chrome first and `Default` first."""
    if directories is None:
        directories = {
            channel: user_data_directory(channel) for channel in (CHROME, EDGE)
        }
    found: List[BrowserProfile] = []
    for channel, root in directories.items():
        try:
            entries = [entry for entry in root.iterdir() if entry.is_dir()]
        except OSError:
            continue
        names = _profile_names(root)
        candidates = [e for e in entries if _PROFILE_DIRECTORY.fullmatch(e.name)]
        for entry in sorted(candidates, key=_profile_order):
            if _has_extension(entry):
                name = names.get(entry.name) or entry.name
                found.append(BrowserProfile(channel, entry.name, name))
    return found


def _profile_order(entry: Path) -> int:
    return -1 if entry.name == "Default" else int(entry.name.rpartition(" ")[2])


def _has_extension(profile: Path) -> bool:
    if (profile / "Extensions" / EXTENSION_ID).is_dir():
        return True
    # An unpacked copy is only recorded in the preferences.
    for name in ("Preferences", "Secure Preferences"):
        settings = _nested(_read_json(profile / name), "extensions", "settings")
        if settings.get(EXTENSION_ID):
            return True
    return False


def _profile_names(root: Path) -> Mapping[str, str]:
    cache = _nested(_read_json(root / "Local State"), "profile", "info_cache")
    return {
        directory: info["name"]
        for directory, info in cache.items()
        if isinstance(info, dict) and isinstance(info.get("name"), str)
    }


def _nested(value: Any, *keys: str) -> Mapping[str, Any]:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
