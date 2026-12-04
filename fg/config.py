"""Preference storage for Game Downloader.

Kept deliberately small and human-readable: ~/.config/game-downloader/config.json
"""
from __future__ import annotations

import json
import math
import os
import shutil
import string
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "game-downloader"
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULTS: dict = {
    "download_dir": str(Path.home() / "Games"),
    "lane": "fast",              # 'fast' | 'torrent'
    "connections": 4,            # simultaneous parts
    "remember_last": True,
}


_MISSING = object()


def load() -> dict:
    """Settings, with every stored value checked against its default's type.

    A hand-edited `"connections": "abc"` used to reach `int(connections or 4)`
    in Engine.__init__ and stop the app from starting at all, so a stored value
    is adopted only when it looks like the default it replaces.
    """
    data = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return data
    if not isinstance(stored, dict):
        return data
    for key, value in stored.items():
        default = DEFAULTS.get(key, _MISSING)
        if default is _MISSING:
            continue                     # unknown key: ignore, never crash
        if isinstance(default, bool):
            if isinstance(value, bool):
                data[key] = value
        elif isinstance(default, (int, float)):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    if math.isfinite(float(value)):
                        data[key] = value
                except (OverflowError, ValueError):
                    pass
        elif isinstance(default, str):
            if isinstance(value, str):
                data[key] = value
        else:
            data[key] = value
    return data


def save(data: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        tmp.replace(CONFIG_FILE)
    except OSError:
        pass  # never let a config write failure break a download


def writable_mounts() -> list[str]:
    """Candidate download targets: home dirs plus removable/mounted volumes."""
    out: list[str] = []
    seen: set[str] = set()

    def add(p: str) -> None:
        if not p or p in seen:
            return
        if os.path.isdir(p) and os.access(p, os.W_OK):
            seen.add(p)
            out.append(p)

    add(str(Path.home() / "Games"))
    add(str(Path.home()))

    if os.name == "nt":
        return out + _windows_drives()

    roots = ["/media", "/run/media", "/mnt"]
    user = os.environ.get("USER", "")
    for root in roots:
        try:
            for entry in sorted(os.listdir(root)):
                p = os.path.join(root, entry)
                if not os.path.isdir(p):
                    continue
                add(p)
                if user and os.path.isdir(os.path.join(p, user)):
                    add(os.path.join(p, user))
                try:
                    for sub in sorted(os.listdir(p)):
                        sp = os.path.join(p, sub)
                        if os.path.ismount(sp) or os.path.isdir(sp):
                            add(sp)
                except OSError:
                    pass
        except OSError:
            continue

    # any other mount point under /media-ish names discovered via /proc/mounts
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = parts[1].replace("\\040", " ")
                if mp.startswith(("/media/", "/mnt/", "/run/media/")):
                    add(mp)
    except OSError:
        pass

    return out


def _windows_drives() -> list[str]:
    """Every drive letter that currently has media in it.

    The list is built from letters rather than os.listdrives() so this keeps
    working on Python 3.10/3.11, still the default on many Windows machines.
    Reading a drive letter with no media (empty card reader, unplugged USB)
    raises OSError, so a failed probe simply means "skip this letter".
    """
    out: list[str] = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        try:
            if os.path.exists(root):
                out.append(root)
        except OSError:
            continue
    return out


def free_bytes(path: str) -> int:
    # os.statvfs does not exist on Windows (AttributeError, not OSError), and
    # this runs during App.__init__ -> _update_space(), so the old version
    # crashed the app at startup on Windows.
    try:
        return shutil.disk_usage(path).free
    except (OSError, ValueError):
        return 0


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"
