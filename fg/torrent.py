"""Torrent lane: hand a magnet to aria2c as a detached unit and poll its progress.

aria2c is already present on this machine (see the torrent-download skill).
We never shell out with user-controlled strings unquoted; the magnet goes to a
temp file and aria2c reads it via --input-file.

Resume across sessions is aria2c's job, not ours: it writes a `.aria2` control
file next to each payload and `--continue=true` picks the pieces back up. The
defect this module used to have was silence — if aria2c refused to start (for
example because `--allow-overwrite=false` clashed with an existing file) the
caller saw exit code 0 and reported "SELESAI" for a download that never ran.
Everything below exists to make failures loud and progress visible.
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Callable

ARIA2 = shutil.which("aria2c") or "/usr/bin/aria2c"


def available() -> bool:
    return os.path.exists(ARIA2)


# ---- error classification ------------------------------------------------ #
# aria2 exit codes that mean "nothing was transferred at all", as opposed to
# "some of it worked and then it stopped". Only the first group is fatal.
_FATAL_START = {
    1: "kesalahan umum aria2c",
    9: "download tidak ditemukan / tidak bisa dibaca",
    13: "file sudah ada dan overwrite dimatikan",
    16: "file tidak bisa dibuat atau ditulis",
    19: "resolve nama domain gagal",
    24: "autentikasi server gagal",
    32: "checksum gagal",
}


def explain_exit(code: int) -> str:
    return _FATAL_START.get(code, f"aria2c keluar dengan kode {code}")


@dataclass
class TorrentProgress:
    pct: int = 0
    speed: str = ""
    peers: str = ""
    eta: str = ""
    status: str = "downloading"     # downloading | done | error | cancelled
    error: str = ""


@dataclass
class TorrentJob:
    proc: subprocess.Popen
    dest: str
    progress: TorrentProgress = field(default_factory=TorrentProgress)
    _lines: queue.Queue = field(default_factory=queue.Queue)
    _reader: threading.Thread | None = None

    def __post_init__(self) -> None:
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    # aria2c prints its summary to stdout only when a console is attached; with
    # a pipe it still writes the periodic progress line, so we read it there.
    def _pump(self) -> None:
        assert self.proc.stdout is not None
        try:
            for raw in self.proc.stdout:
                self._lines.put(raw.rstrip("\n"))
        except (ValueError, OSError):
            pass

    def drain(self, on_progress: Callable[[TorrentProgress], None]) -> None:
        """Consume whatever aria2c printed since the last call."""
        changed = False
        while True:
            try:
                line = self._lines.get_nowait()
            except queue.Empty:
                break
            changed = _apply_line(self.progress, line) or changed
        if changed:
            on_progress(self.progress)


_RE_PCT = re.compile(r"\((\d+)%\)")
_RE_SPEED = re.compile(r"(?:DL|SPEED):\s*([0-9.]+[KMG]?i?B/s)", re.I)
_RE_PEERS = re.compile(r"SEED:(\d+)\s*\(SNUB:(\d+)\)")
_RE_ETA = re.compile(r"ETA:([0-9hms]+)")

# aria2c's non-summary lines that indicate a hard problem
_RE_ERR = re.compile(r"error|exception|failed|not found|refused", re.I)


def _apply_line(p: TorrentProgress, line: str) -> bool:
    low = line.lower()
    if not line.strip():
        return False
    if _RE_ERR.search(low) and "(" not in line:
        p.error = line.strip()[:200]
        return True
    m = _RE_PCT.search(line)
    if m:
        p.pct = int(m.group(1))
        p.status = "done" if p.pct >= 100 else "downloading"
        return True
    return False


def parse_progress_line(line: str) -> int | None:
    m = _RE_PCT.search(line)
    return int(m.group(1)) if m else None


def _parse_summary(line: str, p: TorrentProgress) -> bool:
    """Parse the one-line status aria2c emits every --summary-interval seconds.

    Example:
        [#1b2c3d 45MiB/1.2GiB(3%) CN:8 DL:2.1MiB ETA:4m32s]
    """
    m = _RE_PCT.search(line)
    if not m:
        return False
    p.pct = int(m.group(1))
    sm = _RE_SPEED.search(line)
    if sm:
        p.speed = sm.group(1)
    pm = _RE_PEERS.search(line)
    if pm:
        p.peers = f"peer {pm.group(1)}"
    em = _RE_ETA.search(line)
    if em:
        p.eta = em.group(1)
    return True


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
        "--summary-interval=2",
        "--console-log-level=warn",
        "--enable-color=false",
        # resume: keep the .aria2 control file, and let aria2c re-check pieces
        "--continue=true",
        "--bt-save-metadata=true",
        "--bt-seed-unverified=false",
        "--check-integrity=true",
        # an existing partial file must be resumed, not refused: only the final
        # rename is guarded, so allow overwrite here and rely on --continue
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    job = TorrentJob(proc=proc, dest=dest_dir)
    # Redirect the pump at the combined stream; TorrentJob.__post_init__ already
    # started a reader on proc.stdout, so nothing else to wire here.
    try:
        os.unlink(path)
    except OSError:
        pass
    return job


def final_status(job: TorrentJob) -> TorrentProgress:
    """Called once aria2c has exited. Never lies about success."""
    rc = job.proc.returncode
    p = job.progress
    if rc == 0:
        p.pct = max(p.pct, 100)
        p.status = "done"
        p.error = ""
    elif rc in (7, 8):
        # not strictly fatal: 7 = "some downloads finished with errors"
        p.status = "error"
        p.error = f"{explain_exit(rc)} (sebagian selesai, cek file)"
    else:
        p.status = "error"
        p.error = explain_exit(rc) if rc is not None else "aria2c berhenti tanpa kode"
    return p
