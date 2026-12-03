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
import sys
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable

ARIA2 = shutil.which("aria2c") or ("aria2c.exe" if sys.platform.startswith("win") else "/usr/bin/aria2c")
IS_WIN = sys.platform.startswith("win")

# Trackers appended to every magnet. The magnets scraped off the site carry a
# long list of their own, and every one of them was dead when tested (real
# Hollow Knight magnet: "0B CN:0 SD:0" for two full minutes). Measured against
# the same info-hash, tracker by tracker:
#   tracker.opentrackr.org      44 peers
#   tracker.torrent.eu.org      39 peers
#   open.tracker.cl              0 peers
#   exodus / stealth / dler      0 peers
# Only the two proven ones go in the list. Piling on dead trackers made the
# lane stall exactly as the site's own list did, so more is not better here.
FALLBACK_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
)


def with_trackers(magnet: str) -> str:
    """Append the fallback trackers a magnet does not already carry.

    The magnet stores trackers percent-encoded (`udp%3A%2F%2F…`), so comparing
    the raw tracker string against it never matches and every fallback would be
    appended twice. Decode the magnet first, then test for the host.
    """
    low = urllib.parse.unquote(magnet).lower()
    extra = [t for t in FALLBACK_TRACKERS if t.lower() not in low]
    if not extra:
        return magnet
    sep = "&" if "?" in magnet else "?"
    return magnet + sep + "&".join(f"tr={urllib.parse.quote(t, safe='')}" for t in extra)


def _spawn_kwargs() -> dict:
    """Platform-correct detachment for a child we own.

    `start_new_session` is POSIX-only: on Windows it raises TypeError, which
    would make the whole torrent lane crash on the platform the app is
    compiled for. CREATE_NO_WINDOW keeps the console from flashing up.
    """
    if IS_WIN:
        flags = 0x08000000  # CREATE_NO_WINDOW
        return {"creationflags": flags}
    return {"start_new_session": True}


def available() -> bool:
    return os.path.exists(ARIA2)


# ---- error classification ------------------------------------------------ #
# aria2 exit codes that mean "nothing was transferred at all", as opposed to
# "some of it worked and then it stopped". Only the first group is fatal.
_FATAL_START = {
    1: "kesalahan umum aria2c",
    3: "file tidak ditemukan di sumber",
    9: "ruang disk tidak cukup",
    10: "piece length beda dengan control file (pakai --allow-piece-length-change)",
    13: "file sudah ada dan tidak boleh ditimpa",
    16: "file tidak bisa dibuat atau ditulis",
    19: "resolve nama domain gagal",
    24: "autentikasi server gagal",
    32: "checksum gagal",
}

# 7 and 8 are documented aria2 exit states, not generic failures:
#   7 = unfinished downloads remained (all finished ones succeeded)
#   8 = remote server did not support resume
# 7 is the normal result of the user pressing Batal, so calling it "sebagian
# selesai" was wrong: nothing necessarily failed, the user stopped it.
SOFT_EXIT = {
    7: "dihentikan — masih ada unduhan yang belum selesai",
    8: "server tidak mendukung resume; unduhan harus diulang dari awal",
}


def explain_exit(code: int) -> str:
    if code in SOFT_EXIT:
        return SOFT_EXIT[code]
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
        except UnicodeDecodeError as exc:
            # UnicodeDecodeError subclasses ValueError, so the plain
            # ValueError branch below used to swallow it and silently kill
            # the reader: the bar froze at 0% while bytes kept flowing.
            # encoding="utf-8", errors="replace" on Popen is the real fix;
            # this keeps any future decode problem visible.
            self._lines.put(f"[reader error] decode: {exc}")
        except (ValueError, OSError):
            # Normal on shutdown: the pipe is closed under us.
            pass
        except Exception:
            # Anything else must not kill the reader silently — that would
            # freeze the progress display with no explanation.
            self._lines.put("[reader error]")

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
_RE_SPEED = re.compile(r"(?:DL|SPEED):\s*([0-9.]+[KMG]?i?B(?:/s)?)", re.I)
# aria2c prints `CN:` (connections) and `SD:` (seeders), not `SEED: (SNUB:)`.
# The old pattern never matched, so the GUI showed no peers while the transfer
# was actually running at full speed.
_RE_PEERS = re.compile(r"\bCN:(\d+)")
_RE_SEEDS = re.compile(r"\bSD:(\d+)")
_RE_ETA = re.compile(r"ETA:([0-9hms]+)")
# `0B/0.9GiB(0%)` — byte counts, used when the percentage rounds to 0 for a
# large torrent that has clearly started.
_RE_BYTES = re.compile(r"([0-9.]+[KMG]?i?B)/([0-9.]+[KMG]?i?B)")

_UNITS = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}


def _to_bytes(text: str) -> float:
    """`1.2GiB` / `45MiB` / `0B` -> bytes. Returns 0.0 when unparseable."""
    m = re.match(r"([0-9.]+)\s*([KMGTP]?)i?B", text.strip(), re.I)
    if not m:
        return 0.0
    try:
        value = float(m.group(1))
    except ValueError:
        return 0.0
    return value * _UNITS.get(m.group(2).lower() or "b", 1)


def parse_speed(text: str) -> int:
    """`2.1MiB/s` -> bytes per second; unknown or zero -> 0."""
    if not text:
        return 0
    m = re.match(r"([0-9.]+)\s*([KMGTP]?)i?B", text.strip(), re.I)
    if not m:
        return 0
    try:
        value = float(m.group(1))
    except ValueError:
        return 0
    return int(value * _UNITS.get(m.group(2).lower() or "b", 1))

# aria2c's non-summary lines that indicate a hard problem
_RE_ERR = re.compile(r"error|exception|failed|not found|refused", re.I)


def _apply_line(p: TorrentProgress, line: str) -> bool:
    """Fold one aria2c output line into the progress record.

    aria2c's periodic summary looks like:
        [#1b2c3d 45MiB/1.2GiB(3%) CN:8 DL:2.1MiB ETA:4m32s]
    Speed, peers and ETA used to be dropped on the floor (the old
    _parse_summary helper was never called), so the GUI compared a speed string
    that stayed empty forever.
    """
    low = line.lower()
    if not line.strip():
        return False

    m = _RE_PCT.search(line)
    if m:
        p.pct = int(m.group(1))
        # A 0.9 GiB torrent needs 9 MiB before aria2c's integer percentage
        # moves off zero; treating that as "not started" made a working
        # download look dead. Derive a finer share from the byte counts.
        if p.pct == 0:
            bm = _RE_BYTES.search(line)
            if bm:
                got, total = _to_bytes(bm.group(1)), _to_bytes(bm.group(2))
                if total > 0 and got > 0:
                    p.pct = max(1, min(99, int(got * 100 / total)))
        bm = _RE_BYTES.search(line)
        if bm and _to_bytes(bm.group(2)) < 1024 * 1024:
            # Metadata exchange, not the payload: keep the bar near zero so the
            # GUI's percentage never claims the game is complete. Speed, peers
            # and ETA on this same line are still real; parse them below.
            p.pct = 0
            p.status = "downloading"
        else:
            p.status = "done" if p.pct >= 100 else "downloading"
        sm = _RE_SPEED.search(line)
        # Do not keep a stale speed: when the transfer stalls aria2c prints
        # 0B/s and the UI must stop claiming the old rate.
        if sm:
            p.speed = "" if sm.group(1) in ("0B", "0B/s") else sm.group(1)
        pm = _RE_PEERS.search(line)
        if pm:
            sd = _RE_SEEDS.search(line)
            seeds = sd.group(1) if sd else "0"
            p.peers = f"{pm.group(1)} (seed {seeds})" if int(pm.group(1)) > 0 else ""
        em = _RE_ETA.search(line)
        if em:
            p.eta = em.group(1)
        return True

    if _RE_ERR.search(low):
        p.error = line.strip()[:200]
        return True
    return False


def parse_progress_line(line: str) -> int | None:
    m = _RE_PCT.search(line)
    return int(m.group(1)) if m else None


def start(magnet: str, dest_dir: str) -> TorrentJob:
    """Launch aria2c for a magnet. Returns the handle so the caller can poll."""
    if not available():
        raise RuntimeError("aria2c tidak ditemukan — instal dulu (skill torrent-download)")
    os.makedirs(dest_dir, exist_ok=True)

    # Pass the magnet through a file to keep it off the process list and out of
    # shell quoting problems.
    fd, path = tempfile.mkstemp(prefix="fg-magnet-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(with_trackers(magnet) + "\n")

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
        # --check-integrity=true must NOT be used here. Against a fresh download
        # directory aria2c tries to hash the not-yet-existing target file and
        # aborts with "Checksum error detected" + "Exception caught while
        # allocating file space", leaving a 0-byte file and never starting the
        # transfer. Resuming from a partial still works: pieces are verified as
        # they arrive, and aria2c resumes from its own control file.
        "--allow-overwrite=true",
        # an existing partial file must be resumed, not refused: only the final
        # rename is guarded, so allow overwrite here and rely on --continue
        "--auto-file-renaming=false",
        # Preallocation asks the filesystem to reserve the full torrent size up
        # front. On a small or nearly-full volume that fails with "Exception
        # caught while allocating file space" and the download never starts,
        # even though the real download might have fit. Allocate as pieces
        # arrive instead.
        "--file-allocation=none",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **_spawn_kwargs(),
    )
    job = TorrentJob(proc=proc, dest=dest_dir)
    # aria2c opens --input-file asynchronously, AFTER Popen returns, so the
    # magnet file must survive until then. Unlinking it right here made aria2c
    # fail with "Failed to open the file ... File not found" on every single
    # run — the whole lane was dead. Delete it only once the process has
    # exited, and tolerate a failure (a stray file in %TEMP% is harmless).
    def _cleanup() -> None:
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    threading.Thread(target=_cleanup, daemon=True).start()
    return job


def final_status(job: TorrentJob) -> TorrentProgress:
    """Called once aria2c has exited. Never lies about success."""
    rc = job.proc.returncode
    p = job.progress
    if rc == 0:
        p.pct = max(p.pct, 100)
        p.status = "done"
        p.error = ""
    elif rc == 7:
        # Finished downloads succeeded; something stayed unfinished. That is
        # what Batal produces, so it is not an error — but it is not success
        # either, and the user must be told which one it is.
        p.status = "cancelled"
        p.error = SOFT_EXIT[7]
    elif rc in SOFT_EXIT:
        p.status = "error"
        p.error = SOFT_EXIT[rc]
    else:
        p.status = "error"
        p.error = explain_exit(rc) if rc is not None else "aria2c berhenti tanpa kode"
    return p
