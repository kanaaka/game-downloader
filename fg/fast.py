"""FuckingFast resolver + downloader.

Resolve: curl_cffi with Chrome impersonation (clears Cloudflare, reads the
HTMX hx-post endpoint for the CDN redirect).

Download: the `curl` CLI as a child process. This is deliberate. libcurl's
sync streaming loop inside curl_cffi blocks in C and cannot be interrupted
from another thread, so a stalled socket would freeze a worker forever.
A child process can always be terminated, and curl gives us native resume
(`-C -`) and a bandwidth watchdog (`--speed-limit/--speed-time`) for free.

Verified chain:
  1. GET  https://fuckingfast.co/<id>        -> page containing hx-post
  2. POST https://fuckingfast.co/f/<id>/go   -> header 'hx-redirect' = CDN url
  3. curl -C - <CDN url>                     -> ranges honoured (206)
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

from curl_cffi import requests as cr

from . import state as fgstate

UA_IMPERSONATE = "chrome"
HOST = "https://fuckingfast.co"
CURL = shutil.which("curl") or ("/usr/bin/curl" if not sys.platform.startswith("win") else "curl.exe")
IS_WIN = sys.platform.startswith("win")


def _spawn_kwargs() -> dict:
    """Detach the curl child without breaking Windows.

    start_new_session is POSIX-only and raises TypeError on Windows; the
    Windows equivalent for "do not pop a console" is CREATE_NO_WINDOW. Without
    this the FuckingFast lane could not start at all on the compiled build.
    """
    if IS_WIN:
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {"start_new_session": True}

_RE_ID = re.compile(r"fuckingfast\.co/([A-Za-z0-9]+)")
RESOLVE_ATTEMPTS = 3

# curl exit codes worth retrying (transient network) vs giving up
RETRY_CODES = {18, 28, 52, 55, 56, 92}   # partial, timeout, empty reply, send/recv err
FATAL_CODES = {22, 23}                  # http error, write error


class ResolveError(RuntimeError):
    pass


def file_id(url: str) -> str:
    m = _RE_ID.search(url)
    if not m:
        raise ResolveError(f"not a fuckingfast url: {url}")
    return m.group(1)


def filename_from_url(url: str) -> str:
    if "#" in url:
        name = url.split("#", 1)[1]
        if name:
            return name
    return file_id(url) + ".bin"


def make_session() -> cr.Session:
    return cr.Session(impersonate=UA_IMPERSONATE)


def resolve_cdn_url(
    session: cr.Session, url: str, *, log: Callable[[str], None] = lambda *_: None
) -> str:
    """Turn a fuckingfast.co page url into a direct CDN download url."""
    fid = file_id(url)
    page = f"{HOST}/{fid}"
    last_err = ""

    for attempt in range(1, RESOLVE_ATTEMPTS + 1):
        try:
            g = session.get(page, timeout=40)
            if g.status_code != 200:
                last_err = f"page HTTP {g.status_code}"
                log(f"  resolve {fid}: {last_err} (percobaan {attempt})")
                time.sleep(2 * attempt)
                continue

            m = re.search(r'hx-post="([^"]+)"', g.text)
            hx_path = m.group(1) if m else f"/f/{fid}/go"
            post_url = hx_path if hx_path.startswith("http") else HOST + hx_path

            r = session.post(
                post_url,
                headers={
                    "Referer": page,
                    "HX-Request": "true",
                    "HX-Current-URL": page,
                    "Origin": HOST,
                },
                timeout=40,
                allow_redirects=False,
            )
            cdn = r.headers.get("hx-redirect") or r.headers.get("HX-Redirect")
            if cdn:
                return cdn
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                return r.headers["location"]

            last_err = f"no redirect (HTTP {r.status_code})"
            log(f"  resolve {fid}: {last_err} (percobaan {attempt})")
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            log(f"  resolve {fid}: {last_err} (percobaan {attempt})")

        time.sleep(2 * attempt)

    raise ResolveError(f"gagal resolve {fid}: {last_err}")


@dataclass
class Progress:
    name: str
    total: int
    done: int
    speed: float
    status: str        # waiting | downloading | done | error | cancelled
    error: str = ""


def _positive_or_zero(raw) -> int:
    """Content-Range totals we cannot use are reported as "unknown".

    A CDN that answers with `bytes 0-0/-1` or a garbage header used to put a
    negative number into the part record, which then corrupted the byte sum.
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


class PartDownloader(threading.Thread):
    """Downloads one part with curl, resuming across sessions.

    The child process is killed when stop_event is set, so cancellation is
    immediate and the partial file survives for the next run.
    """

    def __init__(
        self,
        session: cr.Session,
        url: str,
        dest_dir: str,
        on_progress: Callable[[Progress], None],
        stop_event: threading.Event,
        log: Callable[[str], None] = lambda *_: None,
        known: dict | None = None,
    ):
        super().__init__(daemon=True)
        self.session = session
        self.url = url
        self.name = filename_from_url(url)
        self.dest_dir = dest_dir
        self.dest = os.path.join(dest_dir, self.name)
        self.on_progress = on_progress
        self.stop_event = stop_event
        self.log = log
        # Entry from .fgstate.json for this part: {"total": int, "done": int}
        self.known = known or {}
        self.total = int(self.known.get("total") or 0)
        self.done = 0
        self.status = "waiting"
        self.error = ""
        self._proc: subprocess.Popen | None = None
        self._prev_size: int | None = None
        self._prev_t: float | None = None

    def on_total(self, total: int) -> None:
        """Hook the caller overrides to persist a freshly discovered size."""
        return None

    # ---- reporting ----------------------------------------------------- #
    def _emit(self, speed: float = 0.0) -> None:
        self.on_progress(
            Progress(self.name, self.total, self.done, speed, self.status, self.error)
        )

    def _fail(self, msg: str) -> None:
        self.status = "error"
        self.error = msg
        self.log(f"  {self.name}: GAGAL {msg}")
        self._emit()

    # ---- main ---------------------------------------------------------- #
    def run(self) -> None:
        try:
            self._run()
        except Exception as exc:
            self._fail(f"{type(exc).__name__}: {exc}")

    def _run(self) -> None:
        os.makedirs(self.dest_dir, exist_ok=True)
        self.status = "downloading"
        # Surface the resume point immediately, before curl even resolves, so the
        # bar shows real numbers instead of sitting indeterminate.
        if os.path.exists(self.dest):
            self.done = os.path.getsize(self.dest)
            # Over-size means two resume runs appended into the same file: the
            # bytes are garbage past the true length. curl -C - would ask for
            # a range beyond the end and fail forever (416), so start over.
            if self.total and self.done > self.total:
                self.log(
                    f"  {self.name}: file {self.done} byte melebihi ukuran asli "
                    f"{self.total} — dihapus, unduh ulang dari awal"
                )
                try:
                    os.unlink(self.dest)
                except OSError as exc:
                    self.log(f"  {self.name}: gagal hapus file rusak: {exc}")
                self.done = 0
            elif self.total and self.done == self.total:
                # Already complete: curl -C - against a full file returns 416
                # and the part was reported failed despite being perfect.
                self.status = "done"
                self._emit()
                self.log(f"  {self.name}: sudah lengkap di disk ({self.total} byte)")
                return
            elif self.total and self.done < self.total:
                self.log(
                    f"  {self.name}: lanjut dari {self.done/1e6:.1f} MB "
                    f"({self.done*100//self.total}%)"
                )
        self._emit()

        for round_no in range(1, 6):
            if self.stop_event.is_set():
                self.status = "cancelled"
                self._emit()
                return

            try:
                cdn = resolve_cdn_url(self.session, self.url, log=self.log)
            except ResolveError as exc:
                self._fail(str(exc))
                return

            code = self._curl_once(cdn)

            if self.stop_event.is_set() or code in (-15, -9):
                self.status = "cancelled"
                self._emit()
                return

            got = os.path.getsize(self.dest) if os.path.exists(self.dest) else 0
            # Exact equality, matching state.is_complete: `>=` accepted a
            # double-appended over-size file as success.
            # A curl exit of 0 is not proof by itself: a truncated response
            # (proxy cut, server lie) also exits 0, and marking that "done"
            # made reconcile() the only thing that noticed — after the UI had
            # already announced success. When the size is known, require it.
            if self.total and got == self.total:
                self.done = got
                self.status = "done"
                self._emit()
                return
            if code == 0 and not self.total:
                self.done = got
                self.total = got
                self.status = "done"
                self._emit()
                return
            if code == 0 and got != self.total:
                self.log(
                    f"  {self.name}: curl selesai tapi ukuran {got} != {self.total}"
                    " — mencoba ulang"
                )
                code = 18  # partial transfer: retryable, not fatal

            if code in FATAL_CODES:
                self._fail(f"curl keluar kode {code}")
                return

            if code not in RETRY_CODES and code != 33:
                self._fail(f"curl keluar kode {code}")
                return

            self.log(
                f"  {self.name}: terputus ({got}/{self.total or '?'} B), coba lagi "
                f"[{round_no}/5]"
            )
            time.sleep(1)

        self._fail("terlalu banyak percobaan ulang")

    def _curl_once(self, cdn: str) -> int:
        """Run one curl child process. Returns its exit code."""
        existing = os.path.getsize(self.dest) if os.path.exists(self.dest) else 0

        cmd = [
            CURL,
            "-L",                        # follow redirects
            "--fail",                    # HTTP errors become exit 22
            "--silent",
            "--show-error",
            "--location-trusted",
            "-C", "-",                   # resume from wherever the file ends
            "--retry", "0",
            "--speed-limit", "1024",     # < 1 KB/s ...
            "--speed-time", "30",        # ... for 30 s counts as failure
            "--connect-timeout", "20",
            "-A", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
            "-e", f"{HOST}/{file_id(self.url)}",
            "-o", self.dest,
            # NOT "--stderr -": that would redirect curl's errors onto stdout,
            # which is DEVNULL below — every error message vanished. Leave
            # stderr alone so the PIPE actually carries the reason a part died.
            cdn,
        ]

        if existing:
            self.log(f"  {self.name}: lanjut dari {existing/1e6:.1f} MB")

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_spawn_kwargs(),
        )

        speed = 0.0
        last_emit = 0.0
        while True:
            if self.stop_event.is_set():
                self._kill_proc()
                break
            rc = self._proc.poll()
            if rc is not None:
                break

            now = time.time()
            if now - last_emit >= 0.4:
                last_emit = now
                new = os.path.getsize(self.dest) if os.path.exists(self.dest) else 0
                if self._prev_size is not None and self._prev_t is not None:
                    dt = now - self._prev_t
                    if dt > 0:
                        speed = (new - self._prev_size) / dt
                self.done = new
                self._prev_size, self._prev_t = new, now
                if not self.total:
                    tot = self._probe_total(cdn)
                    if tot:
                        self.total = tot
                        self.on_total(self.total)
                self._emit(speed)
            time.sleep(0.15)

        try:
            _, err = self._proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            self._kill_proc()
            err = ""
        rc = self._proc.returncode

        if rc not in (0, None) and err:
            snippet = err.strip().splitlines()[-1][:120] if err.strip() else ""
            if snippet and rc not in (-15, -9):
                self.log(f"  {self.name}: curl: {snippet}")
        if not self.total and os.path.exists(self.dest):
            self.done = os.path.getsize(self.dest)
        self._emit(speed)
        return rc if rc is not None else -15

    def _kill_proc(self) -> None:
        p = self._proc
        if not p or p.poll() is not None:
            return
        try:
            p.terminate()
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        except ProcessLookupError:
            pass

    def _probe_total(self, cdn: str) -> int:
        """One cheap ranged request to learn the full size."""
        try:
            r = self.session.get(
                cdn,
                headers={"Range": "bytes=0-0", "Referer": f"{HOST}/{file_id(self.url)}"},
                timeout=20,
            )
            crange = r.headers.get("content-range", "")
            if "/" in crange:
                return _positive_or_zero(crange.rsplit("/", 1)[1])
            if r.headers.get("content-length"):
                return _positive_or_zero(r.headers["content-length"])
        except Exception:
            pass
        return 0

    def cancel(self) -> None:
        self.stop_event.set()
        self._kill_proc()
