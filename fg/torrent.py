"""Torrent lane: hand a magnet to aria2c as a detached unit and poll its progress.

aria2c is already present on this machine (see the torrent-download skill).
We never shell out with user-controlled strings unquoted; the magnet goes to
a temp file and aria2c reads it via --torrent-file / positional args.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

ARIA2 = shutil.which("aria2c") or "/usr/bin/aria2c"


def available() -> bool:
    return os.path.exists(ARIA2)


@dataclass
class TorrentJob:
    proc: subprocess.Popen
    dest: str


def start(magnet: str, dest_dir: str) -> TorrentJob:
    """Launch aria2c for a magnet. Returns the handle so the caller can poll."""
    if not available():
        raise RuntimeError("aria2c tidak ditemukan — instal dulu (skill torrent-download)")
    os.makedirs(dest_dir, exist_ok=True)

    # Pass the magnet through a file to keep it off the process list and out of
    # shell quoting problems.
    fd, path = tempfile.mkstemp(prefix="fg-magnet-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(magnet + "\n")

    cmd = [
        ARIA2,
        "--input-file=" + path,
        "--dir=" + dest_dir,
        "--seed-time=0",
        "--max-connection-per-server=8",
        "--split=8",
        "--summary-interval=5",
        "--console-log-level=warn",
        "--allow-overwrite=false",
        "--auto-file-renaming=false",
        "--continue=true",
    ]
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )
    return TorrentJob(proc=proc, dest=dest_dir)


_RE_PCT = re.compile(r"\((\d+)%\)")


def parse_progress_line(line: str) -> int | None:
    m = _RE_PCT.search(line)
    return int(m.group(1)) if m else None
