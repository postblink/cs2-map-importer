"""Locate the Cities: Skylines II user-data folder on Windows and Linux (Steam/Proton).

CS2 is a Windows game. On Windows it keeps user data under ``LocalLow``; on Linux it
runs through Proton, which keeps that same ``LocalLow`` tree inside a per-game Wine
prefix in whichever Steam library the game is installed to. This module finds that
folder without importing any GUI code, so it can be tested and reused on its own.

Nothing here creates directories except :func:`ensure_subdirs`, which the pipeline
calls only when it is about to write output.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Mapping

STEAM_APP_ID = "949230"

# Relative to a LocalLow directory.
GAME_SUBPATH = Path("Colossal Order") / "Cities Skylines II"

# Relative to a Steam library folder: the Proton prefix's LocalLow for CS2.
PROTON_LOCALLOW = (
    Path("steamapps") / "compatdata" / STEAM_APP_ID / "pfx" / "drive_c" / "users"
    / "steamuser" / "AppData" / "LocalLow"
)

HEIGHTMAPS_DIR = "Heightmaps"
OVERLAYS_DIR = "Overlays"

# Steam install roots on Linux, relative to $HOME. Native package, Debian package,
# the legacy symlinks, Flatpak, and Snap.
LINUX_STEAM_ROOTS = (
    Path(".local/share/Steam"),
    Path(".steam/steam"),
    Path(".steam/root"),
    Path(".steam/debian-installation"),
    Path(".var/app/com.valvesoftware.Steam/.local/share/Steam"),
    Path("snap/steam/common/.local/share/Steam"),
)

_VDF_PATH_RE = re.compile(r'"path"\s+"((?:[^"\\]|\\.)*)"', re.IGNORECASE)


def parse_libraryfolders(vdf_text: str) -> list[str]:
    """Return every ``"path"`` value in a ``libraryfolders.vdf`` file.

    Handles both the current nested format (``"0" { "path" "/mnt/games" ... }``) and
    the pre-2021 flat format (``"1" "/mnt/games"``). VDF escapes backslashes, so
    ``D:\\\\SteamLibrary`` in the file is ``D:\\SteamLibrary`` in reality.
    """
    paths = [_unescape_vdf(m.group(1)) for m in _VDF_PATH_RE.finditer(vdf_text)]
    if not paths:
        # Legacy format: numeric keys map straight to a path string.
        legacy = re.findall(r'^\s*"\d+"\s+"((?:[^"\\]|\\.)*)"\s*$', vdf_text, re.MULTILINE)
        paths = [_unescape_vdf(p) for p in legacy]
    return paths


def _unescape_vdf(value: str) -> str:
    return value.replace("\\\\", "\\").replace('\\"', '"')


def windows_candidates(env: Mapping[str, str]) -> list[Path]:
    """LocalLow-based candidates on Windows, most reliable first."""
    candidates: list[Path] = []
    if env.get("USERPROFILE"):
        candidates.append(Path(env["USERPROFILE"]) / "AppData" / "LocalLow" / GAME_SUBPATH)
    if env.get("LOCALAPPDATA"):
        # %LOCALAPPDATA% is ...\AppData\Local, so LocalLow is its sibling.
        candidates.append(Path(env["LOCALAPPDATA"]).parent / "LocalLow" / GAME_SUBPATH)
    return _dedupe(candidates)


def linux_steam_roots(home: Path) -> list[Path]:
    """Steam install roots that exist under ``home``, symlinks collapsed."""
    return _dedupe(home / rel for rel in LINUX_STEAM_ROOTS if (home / rel).is_dir())


def linux_library_folders(home: Path) -> list[Path]:
    """Every Steam library folder: each root itself plus those in libraryfolders.vdf."""
    libraries: list[Path] = []
    for root in linux_steam_roots(home):
        libraries.append(root)
        for vdf in (root / "steamapps" / "libraryfolders.vdf",
                    root / "config" / "libraryfolders.vdf"):
            try:
                text = vdf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            libraries.extend(Path(p) for p in parse_libraryfolders(text))
    return _dedupe(libraries)


def linux_candidates(home: Path) -> list[Path]:
    """CS2 data folders inside each library's Proton prefix."""
    return [lib / PROTON_LOCALLOW / GAME_SUBPATH for lib in linux_library_folders(home)]


def candidate_paths(
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    """All places the CS2 data folder might be on this platform, in priority order."""
    platform = platform or sys.platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    if platform.startswith("win"):
        return windows_candidates(env)
    if platform.startswith("linux"):
        return linux_candidates(home)
    return []  # CS2 has no macOS build.


def find_game_data_dir(**kwargs) -> Path | None:
    """The first candidate that exists, or None.

    The folder only exists once the game has been launched at least once, so None
    usually means "never launched" or "installed somewhere unusual" — the GUI falls
    back to a Browse button either way.
    """
    for path in candidate_paths(**kwargs):
        if path.is_dir():
            return path
    return None


def looks_like_game_dir(path: Path) -> bool:
    """Loose check used to warn (not block) when a user browses to a folder by hand."""
    if path.name == GAME_SUBPATH.name:
        return True
    return any((path / d).is_dir() for d in (HEIGHTMAPS_DIR, OVERLAYS_DIR, "Maps", "Saves"))


def ensure_subdirs(base: Path) -> tuple[Path, Path]:
    """Create ``Heightmaps/`` and ``Overlays/`` under ``base``; return both paths.

    Raises ``PermissionError`` / ``OSError`` unchanged so the caller can report them.
    """
    heightmaps = base / HEIGHTMAPS_DIR
    overlays = base / OVERLAYS_DIR
    heightmaps.mkdir(parents=True, exist_ok=True)
    overlays.mkdir(parents=True, exist_ok=True)
    return heightmaps, overlays


def _dedupe(paths) -> list[Path]:
    """Drop duplicates, treating symlinked aliases (~/.steam/steam) as the same path."""
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


if __name__ == "__main__":
    for candidate in candidate_paths():
        print(("FOUND  " if candidate.is_dir() else "missing ") + str(candidate))
