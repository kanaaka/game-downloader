"""Multi-job download engine.

`fg/jobs.py` owns the *list* of downloads; this module owns the *running* ones.
One `Engine` per application, holding a worker thread per active job.

Why a separate module instead of teaching gui.py to juggle jobs: the old GUI
had a single `stop_event`, a single `_running` flag and a single set of progress
bars. Multi-download needs that state moved out of the widget tree, because
three downloads at once must not fight over which one "the" cancel button
refers to.

Threading contract, unchanged from gui.py:

- Everything here runs on worker threads. The engine never touches Tk.
- Every notification is a plain callback (`on_event`) invoked on the worker
  thread; the GUI adapter is responsible for marshalling into a queue.Queue.
- A job is never silently dropped: whatever happens to its worker, exactly one
  terminal event (`done` / `error` / `cancelled`) is emitted for it.

State ownership:

- `<dest>/.fgstate.json`   -> part bytes, via fg/state.py (unchanged)
- `<config>/jobs.json`     -> the job list, via fg/jobs.py
- this module              -> in-memory handle per running job, nothing persistent
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import fast, jobs as jobsmod, state as fgstate, torrent


# --------------------------------------------------------------------------- #
# events
# --------------------------------------------------------------------------- #
# kind: 'job'    -> coarse job status changed (payload = job dict)
#       'part'   -> a part made progress        (payload = (job_id, fast.Progress))
#       'torrent'-> torrent progress tick       (payload = (job_id, TorrentProgress))
#       'log'    -> human-readable line         (payload = (job_id, text))
EventFn = Callable[[str, object], None]


@dataclass
class _FastJob:
    job_id: str
    dest: str
    stop_event: threading.Event = field(default_factory=threading.Event)
    paused: threading.Event = field(default_factory=threading.Event)
    threads: list[threading.Thread] = field(default_factory=list)
    # shared counters, guarded by `lock`
    lock: threading.Lock = field(default_factory=threading.Lock)
    finished: int = 0
    cancelled: int = 0
    failed: int = 0
    total_parts: int = 0
    active: int = 0
    closed: bool = False
    # How many workers have actually been launched. `active` alone cannot say
    # whether the start loop is finished, and closing the job before it is
    # would let a second writer start on the same files.
    started: int = 0
    # True until every worker of this handle has returned. A stopped worker can
    # still be unwinding, and one of its children may still be writing, so a
    # second writer must not be started on the same files while it is open.
    gate_open: bool = True
    # Set when a part failed and the rest of the set was drained. The workers
    # then stop fetching, but this is NOT a pause: the job must still publish
    # an "error" terminal state. Sharing `stopping` with pause() made
    # `_finish_fast` believe pause() owned the status and write nothing, so the
    # row stayed "running" forever with no worker alive to change it.
    aborted: bool = False
    # True when pause() gave up waiting for a worker that ignored stop_event.
    # Its thread is still alive, so a second writer must not be started on the
    # same files; start() refuses until a fresh process (or a finished worker)
    # clears it.
    orphaned: bool = False
    # Set when the user asked to stop, so the worker that unwinds must not
    # publish a terminal state — pause()/cancel() own the status in that case.
    stopping: bool = False


class _StartAborted(RuntimeError):
    """Raised by a lane when it lost the start race and must not register."""


def _join_threads(threads, timeout: float) -> None:
    """Wait for threads without touching the caller's lock.

    `pause()` used to hold nothing but still had to know when the old worker
    had really exited before a resume could reuse the slot.
    """
    deadline = time.monotonic() + timeout
    current = threading.current_thread()
    for t in list(threads):
        if t is current:
            continue
        if t.ident is None and not t.is_alive():
            # A thread whose start() raised was never started; joining it
            # raises "cannot join thread before it is started" and would take
            # pause()/shutdown() down with it.
            continue
        left = max(0.0, deadline - time.monotonic())
        t.join(left)


def _thread_ran(t: threading.Thread) -> bool:
    """True when this worker thread really executed its body.

    A thread that never started never sets the flag; one that started and
    already finished still has it set, which is what the rollback needs.
    """
    flag = getattr(t, "_alita_began", None)
    return bool(flag is not None and flag.is_set())


@dataclass
class _TorrentJob:
    job_id: str
    dest: str
    handle: object = None            # torrent.TorrentJob
    stop_event: threading.Event = field(default_factory=threading.Event)
    paused: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    active: int = 0


class Engine:
    """Runs and controls download jobs. Tk-free by design."""

    def __init__(
        self,
        config_dir: str,
        *,
        on_event: EventFn,
        session=None,
        connections: int = 4,
    ) -> None:
        self.config_dir = config_dir
        self.on_event = on_event
        self.session = session or fast.make_session()
        # A malformed config value must not stop the app from starting.
        try:
            self.connections = min(64, max(1, int(connections or 4)))
        except (TypeError, ValueError, OverflowError):
            self.connections = 4
        self.data = jobsmod.load(config_dir)
        jobsmod.reconcile_dirs(self.data)
        self._fast: dict[str, _FastJob] = {}
        self._torrent: dict[str, _TorrentJob] = {}
        # Guards the two handle maps. Never held while waiting on a worker
        # thread; `_write_lock` guards self.data so a json.dump can never run
        # while another thread is mutating the registry.
        self._lock = threading.RLock()
        self._write_lock = threading.RLock()
        # Set only while THIS thread holds `_lock`; events raised in that window
        # are queued instead of calling the GUI from under the lock.
        self._lock_local = threading.local()
        self._pending_events: list[tuple[str, object]] = []
        self._starting: set[str] = set()
        # Jobs that already published a terminal status in this process. The
        # engine promises exactly one; `start()`'s error fallback and the
        # worker close path both want to be the one to write it.
        self._terminal_emitted: dict[str, bool] = {}
        # A pause() that arrived while start() was still preparing the job.
        self._pause_pending: set[str] = set()

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def save(self) -> None:
        try:
            with self._write_lock:
                jobsmod.save(self.config_dir, self.data)
        except OSError as exc:
            self._emit("log", (None, f"Gagal menyimpan daftar unduhan: {exc}"))
        except RuntimeError as exc:
            # "dictionary changed size during iteration": the registry was
            # mutated while it was being serialised. Losing one snapshot is
            # recoverable; letting this escape killed the worker thread and
            # skipped the terminal event, so the job spun forever in the UI.
            self._emit("log", (None, f"Gagal menyimpan daftar unduhan: {exc}"))

    def _emit(self, kind: str, payload: object) -> None:
        try:
            self.on_event(kind, payload)
        except Exception:
            # A broken GUI callback must never kill a download worker.
            pass

    def _set_status(self, job_id: str, status: str, **fields) -> None:
        """Record a status and publish it, never while holding the registry lock.

        The write happens inline because callers must be able to claim a
        terminal status under `_lock`. The *event* is deferred: `_emit` runs
        `on_event`, and a GUI that blocks on its own main loop while holding
        that lock would deadlock the worker that is trying to publish.
        """
        if getattr(self._lock_local, "held", False):
            with self._write_lock:
                job = jobsmod.update(self.data, job_id, status=status, **fields)
                self.save()
            if job is not None:
                self._pending_events.append(("job", self._snapshot(job)))
            return
        with self._write_lock:
            job = jobsmod.update(self.data, job_id, status=status, **fields)
            self.save()
        if job is not None:
            self._emit("job", self._snapshot(job))

    def _progress_snapshot_locked(self, job_id: str) -> dict | None:
        """Detached copy of one job. Caller already holds `_write_lock`."""
        job = jobsmod.get(self.data, job_id)
        return None if job is None else self._snapshot(job)

    @staticmethod
    def _snapshot(job: dict) -> dict:
        """Copy a job, detached from the registry dict that progress mutates.

        Handing the live dict to the GUI made every earlier event retroactively
        read as the newest status — a "running" event looked identical to the
        "done" one that followed it.
        """
        snapshot = dict(job)
        snapshot["progress"] = dict(job.get("progress") or {})
        return snapshot

    def _flush_events(self) -> None:
        """Publish events deferred while the registry lock was held."""
        while True:
            with self._lock:
                self._lock_local.held = True
                try:
                    if not self._pending_events:
                        return
                    pending, self._pending_events = self._pending_events, []
                finally:
                    self._lock_local.held = False
            for kind, payload in pending:
                self._emit(kind, payload)

    # ------------------------------------------------------------------ #
    # registration
    # ------------------------------------------------------------------ #
    def add(
        self,
        *,
        slug: str,
        title: str,
        lane: str,
        dest: str,
        size: int = 0,
        parts_expected: int = 0,
    ) -> dict:
        """Register a job (idempotent per game+lane) and return it.

        A re-added game keeps its byte progress: the id is derived from
        (slug, lane), so "download again" after a cancel resumes instead of
        resetting the bars.
        """
        job = jobsmod.new_job(
            slug=slug, title=title, lane=lane, dest=dest,
            size=size, parts_expected=parts_expected,
        )
        existing = jobsmod.get(self.data, job["id"])
        if existing is not None:
            # Preserve live state; refresh the folder and title. Carrying only
            # `progress` and a "running" status meant a finished or paused game
            # dropped back to "queued 0%" the moment it was added again.
            for field in ("progress", "status", "error", "started", "finished"):
                if field in existing:
                    job[field] = existing[field]
            job["created"] = existing.get("created", job["created"])
            for key in jobsmod.PERSIST_DROP:
                if key in existing:
                    job[key] = existing[key]
        merged = jobsmod.upsert(self.data, job)
        self.save()
        self._emit("job", dict(merged))
        return merged

    def job(self, job_id: str) -> dict | None:
        return jobsmod.get(self.data, job_id)

    def all_jobs(self) -> list[dict]:
        return jobsmod.ordered(self.data)

    def active_count(self) -> int:
        with self._lock:
            self._lock_local.held = True
            try:
                return len(self._fast) + len(self._torrent)

            finally:
                self._lock_local.held = False
    # ------------------------------------------------------------------ #
    # start / pause / resume / cancel
    # ------------------------------------------------------------------ #
    def start(self, job_id: str, magnet: str | None = None) -> bool:
        """Start or resume a job. Returns False when it is already running.

        The check for an existing handle and the registration of the new one
        are one atomic step, guarded by `_starting`. They used to be two, with
        the lane call in between: two clicks in the same millisecond both
        passed the check and spawned duplicate workers on the same parts.
        """
        job = self.job(job_id)
        if job is None:
            return False
        with self._lock:
            self._lock_local.held = True
            try:
                stale = self._fast.get(job_id)
                if stale is not None and stale.orphaned:
                    # The flag means "a worker survived the last pause". If it has
                    # since exited on its own, the handle is dead weight: reap it
                    # here instead of refusing this job until the app restarts.
                    # Any thread that ever ran counts as a possible writer while the
                    # gate is still open, even if it is parked between checks: it
                    # may hold a curl child that is still writing this file.
                    if stale.gate_open or any(t.is_alive() for t in stale.threads):
                        self._emit("log", (
                            job_id,
                            "Unduhan ini masih menyisakan worker lama. Tutup dan buka "
                            "aplikasi untuk melanjutkannya dengan aman.",
                        ))
                        return False
                    if self._fast.get(job_id) is stale:
                        self._fast.pop(job_id, None)
                    stale.closed = True
                if job_id in self._fast or job_id in self._torrent:
                    return False
                if job_id in self._starting:
                    return False
                self._starting.add(job_id)
                # A fresh attempt may publish its own terminal status. The guard
                # only exists to stop ONE attempt emitting twice, so it must not
                # survive into the next one — job ids are deterministic
                # (`<slug>-<lane>`), so a retry reuses the id.
                self._terminal_emitted.pop(job_id, None)
            finally:
                self._lock_local.held = False
        self._flush_events()
        started = False
        try:
            lane = job.get("lane")
            if lane == "fast":
                started = self._start_fast(job)
            elif lane == "torrent":
                started = self._start_torrent(job, magnet)
            else:
                self._set_status(job_id, "error", error=f"lane tidak dikenal: {lane}")
                return False
        except BaseException as exc:
            # The lane may have died before it registered a handle (state
            # load, reconcile, a save that raised). Nobody would ever close
            # such a job, so record the failure here — but only when no worker
            # owns it, because a lane that did register one publishes its own
            # terminal state and must not be overwritten.
            self._set_status_if_idle(job_id, "error",
                                     error=f"gagal memulai unduhan: {exc}")
            raise
        finally:
            with self._lock:
                self._lock_local.held = True
                try:
                    self._starting.discard(job_id)
                    # Always cleared here, on every path. Leaving it behind turned
                    # the *next* legitimate start of this game into a silent pause.
                    self._pause_pending.discard(job_id)

                finally:
                    self._lock_local.held = False
            self._flush_events()
        if started:
            # The threads are already live, so a quick transfer may have
            # finished and closed the handle. Check and write under the same
            # lock the worker uses to evict itself — a check here and a write
            # outside the lock could land after the worker's terminal status
            # and resurrect the job.
            with self._lock:
                self._lock_local.held = True
                try:
                    handle = self._fast.get(job_id) or self._torrent.get(job_id)
                    if handle is None:
                        return started      # already finished: keep its status
                    paused = handle.paused.is_set()
                    # RLock: _set_status does not touch _lock itself, but a plain
                    # Lock would deadlock the moment that changes.
                    self._set_status(job_id, "paused" if paused else "running",
                                     **({} if paused else {"error": ""}))
                finally:
                    self._lock_local.held = False
            self._flush_events()
        return started

    def pause(self, job_id: str) -> bool:
        """Stop fetching but keep everything needed to resume.

        The worker is given a moment to unwind and is then evicted from the
        handle map by this thread. Previously only the worker removed itself
        and only on a *completed* run: a paused job left a dead handle behind,
        `start()` saw it and refused, and resume() silently did nothing.
        """
        found = False
        with self._lock:
            self._lock_local.held = True
            try:
                handle = self._fast.get(job_id)
                pending_start = job_id in self._starting and handle is None
                if pending_start:
                    self._pause_pending.add(job_id)
            finally:
                self._lock_local.held = False
        if handle is not None:
            handle.stopping = True
            handle.paused.set()
            handle.stop_event.set()   # curl children exit, partial files stay
            found = True
            _join_threads(handle.threads, 12.0)
            if any(t.is_alive() for t in handle.threads):
                # The worker refused to die. Keep the handle registered but
                # flagged, so the GUI can offer "hentikan paksa" instead of us
                # pretending the pause completed and letting resume() corrupt
                # the same part file with a second writer.
                handle.orphaned = True
                self._emit("log", (
                    job_id,
                    "Worker lama masih berjalan; unduhan tidak akan dimulai ulang "
                    "di file yang sama sampai proses ini ditutup.",
                ))
            else:
                handle.gate_open = False
                with self._lock:
                    self._lock_local.held = True
                    try:
                        if self._fast.get(job_id) is handle:
                            self._fast.pop(job_id, None)
                            # Claimed under the same lock: a retry that registers
                            # the moment the handle goes must not be overwritten by
                            # this older attempt's "paused".
                            self._terminal_emitted[job_id] = True
                            self._set_status(job_id, "paused")
                    finally:
                        self._lock_local.held = False
        with self._lock:
            self._lock_local.held = True
            try:
                thandle = self._torrent.get(job_id)
            finally:
                self._lock_local.held = False
        if thandle is not None:
            thandle.paused.set()
            found = True
            self._stop_torrent(thandle)
            _join_threads([thandle.thread], 12.0)
            with self._lock:
                self._lock_local.held = True
                try:
                    if self._torrent.get(job_id) is thandle:
                        self._torrent.pop(job_id, None)
                finally:
                    self._lock_local.held = False
        if found:
            with self._lock:
                self._lock_local.held = True
                try:
                    # A torrent pause, or a fast handle that was still alive, has
                    # not published yet.
                    if not self._terminal_emitted.get(job_id):
                        self._terminal_emitted[job_id] = True
                        self._set_status(job_id, "paused")
                finally:
                    self._lock_local.held = False
        return found

    def resume(self, job_id: str, magnet: str | None = None) -> bool:
        """Continue a paused job from the bytes already on disk."""
        job = self.job(job_id)
        if job is None:
            return False
        # A previous process left the job "paused" in jobs.json with no handle
        # here, so there may be nothing to clear — start() handles both cases.
        with self._lock:
            self._lock_local.held = True
            try:
                handle = self._fast.get(job_id)
            finally:
                self._lock_local.held = False
        if handle is not None:
            handle.paused.clear()
            handle.stopping = False
        return self.start(job_id, magnet)

    def set_parts(self, job_id: str, parts: list[str], magnet: str | None = None) -> None:
        """Attach freshly resolved links to a job, then the caller starts it.

        Kept on the dict only; jobsmod.save() strips underscore keys, so these
        expiring URLs never reach jobs.json.
        """
        job = self.job(job_id)
        if job is None:
            return
        job["_parts"] = list(parts or [])
        if magnet:
            job["_magnet"] = magnet

    def cancel(self, job_id: str) -> bool:
        """Stop and mark cancelled. Partial files are kept on disk."""
        # pause() writes "paused" as its last act, so the terminal status has to
        # be written after it — one status, one event, cancelled last.
        self.pause(job_id)
        self._set_status(job_id, "cancelled")
        return True

    def remove(self, job_id: str) -> bool:
        """Forget a job. Never deletes downloaded files."""
        with self._lock:
            self._lock_local.held = True
            try:
                # Claim the slot so a start() accepted during pause()'s join window
                # cannot resurrect the job while this removal deletes it from the
                # registry underneath.
                if job_id in self._starting:
                    return False
                self._starting.add(job_id)
                self._terminal_emitted.pop(job_id, None)
            finally:
                self._lock_local.held = False
        try:
            return self._remove_locked(job_id)
        finally:
            with self._lock:
                self._lock_local.held = True
                try:
                    self._starting.discard(job_id)
                    # pause() saw our claim and queued a pause for a start that
                    # will never happen. Left behind, it silently paused the next
                    # legitimate start of this job id.
                    self._pause_pending.discard(job_id)

                finally:
                    self._lock_local.held = False
    def _remove_locked(self, job_id: str) -> bool:
        # pause() joins the workers, so nothing can write to this job's state
        # file after we drop it from the registry.
        self.pause(job_id)
        with self._lock:
            self._lock_local.held = True
            try:
                handle = self._fast.get(job_id)
                if handle is not None and handle.orphaned and any(t.is_alive() for t in handle.threads):
                    # A worker that ignored stop_event is still writing those files.
                    # Dropping the job now hides it from the UI while it keeps
                    # downloading behind the user's back.
                    self._emit("log", (
                        job_id,
                        "Tidak bisa dihapus: worker lama masih menulis file. "
                        "Tutup aplikasi lalu hapus dari daftar setelah proses berhenti.",
                    ))
                    return False
            finally:
                self._lock_local.held = False
        with self._lock:
            self._lock_local.held = True
            try:
                if job_id in self._fast or job_id in self._torrent:
                    self._emit("log", (job_id, "Job masih berjalan; tidak dihapus."))
                    return False
            finally:
                self._lock_local.held = False
        with self._write_lock:
            ok = jobsmod.remove(self.data, job_id)
        if ok:
            self.save()
            self._emit("job", {"id": job_id, "removed": True})
        return ok

    # ------------------------------------------------------------------ #
    # fast lane
    # ------------------------------------------------------------------ #
    def _start_fast(self, job: dict) -> bool:
        job_id = job["id"]
        dest = job["dest"]
        parts = list(job.get("_parts") or [])
        if not parts:
            # The URL list is not persisted in jobs.json (it is a transient
            # resolve cache), so a job restored from disk after a restart cannot
            # resume on its own. Say that, and keep the job resumable instead of
            # marking it a permanent error: the UI re-resolves the links and
            # calls start() again with them.
            self._emit("log", (
                job_id,
                "Link part belum dimuat ulang untuk job ini — buka game-nya lalu lanjutkan.",
            ))
            self._set_status(job_id, "paused", error="link part belum dimuat")
            return False

        # Per-job state file: two games in the same folder used to share one
        # `.fgstate.json`, so each run overwrote the other's part records and
        # both progress bars counted the other game's bytes.
        st = fgstate.load(dest, job_id, slug=job["slug"],
                          old_ids=job.get("old_ids") or [])
        st["slug"] = job["slug"]
        st["lane"] = "fast"
        # Trust the filesystem: a part deleted outside the app must not keep
        # reporting the byte count it had before the file disappeared.
        fgstate.reconcile(dest, st)
        try:
            fgstate.save(dest, st, job_id)
        except OSError as exc:
            self._emit("log", (job_id, f"Gagal menulis state: {exc}"))

        handle = _FastJob(job_id=job_id, dest=dest)
        handle.total_parts = len(parts)
        # Registered before any thread exists. The workers used to start first,
        # so a transfer that finished instantly closed the job, and pause()
        # called a moment later found no handle and reported False.
        with self._lock:
            self._lock_local.held = True
            try:
                if job_id in self._starting:
                    pass          # legitimate start, we hold the slot
                elif job_id in self._fast or job_id in self._torrent:
                    return False  # lost the race to another start()
                if job_id in self._pause_pending:
                    # pause() arrived while this job was still being prepared. It
                    # found no handle and returned False, which would have silently
                    # dropped the user's click; honour it here instead.
                    self._set_status(job_id, "paused")
                    return False
                self._fast[job_id] = handle

            finally:
                self._lock_local.held = False
        pending = list(parts)
        pending_lock = threading.Lock()
        state_lock = threading.Lock()

        st_has_parts = {"recorded": False}

        def record(key: str, *, name: str, total: int, done: int, status: str) -> None:
            st_has_parts["recorded"] = True
            with state_lock:
                fgstate.record(st, key, name=name, total=total, done=done, status=status)
                try:
                    fgstate.save(dest, st, job_id)
                except OSError:
                    pass
                # Mirror onto the job so the list pane shows a percentage
                # without having to open every .fgstate.json. The snapshot is
                # taken inside state_lock; the registry write is done under
                # _write_lock, in that order, so two workers cannot apply an
                # older snapshot after a newer one and make `done` go backwards.
                tot = sum(int(e.get("total") or 0) for e in st.get("parts", {}).values())
                dn = sum(int(e.get("done") or 0) for e in st.get("parts", {}).values())
            with self._write_lock:
                jobsmod.set_progress(self.data, job_id, done=dn, total=tot)
                # The list pane reads only job snapshots. Without this, a
                # multi-part job showed 0% in the list while the panel
                # underneath showed the truth.
                snap = self._progress_snapshot_locked(job_id)
            # _emit takes the same lock: never call it while holding it.
            if snap is not None:
                self._emit("job", snap)

        def worker() -> None:
            # Only the thread itself knows it really ran: a worker can finish
            # before start() even returns (every part already on disk, a dead
            # URL), so a flag set by the caller would be set too late.
            began = getattr(threading.current_thread(), "_alita_began", None)
            if began is not None:
                began.set()
            while True:
                if handle.paused.is_set():
                    # Pause path: do NOT emit a terminal state, pause() owns it.
                    self._park(handle)
                    return
                with pending_lock:
                    if not pending:
                        self._close_if_idle(handle, empty=True)
                        return
                    url = pending.pop(0)
                if handle.paused.is_set():
                    self._park(handle)
                    return
                # Everything that can raise for this part lives inside one
                # try. `fast.file_id` and the PartDownloader constructor used
                # to sit outside it: a malformed URL killed the thread with no
                # decrement of `active` and no terminal status, leaving the job
                # "running" with nobody left to close it.
                name = url
                key = url
                try:
                    # filename_from_url can itself call file_id: a URL with no
                    # fragment and no recognisable id raised here, outside the
                    # try, and the thread died without decrementing `active`.
                    name = fast.filename_from_url(url)
                    key = fast.file_id(url)

                    with state_lock:
                        ent = dict((st.get("parts", {}).get(key) or {}))
                    name = ent.get("name") or name

                    # Adopt the size learned in a previous session. The CDN url
                    # dies with the resolve token, so a resume whose probe fails
                    # must not reset `total` to 0 — that is exactly the
                    # indeterminate-progress bug fg/state.py exists to prevent.
                    known_total = int(ent.get("total") or 0)

                    def on_part(p: fast.Progress) -> None:
                        self._emit("part", (job_id, p))
                        record(key, name=p.name, total=p.total, done=p.done,
                               status="done" if p.status == "done" else "partial")

                    dl = fast.PartDownloader(
                        self.session, url, dest, on_part, handle.stop_event,
                        lambda m, _j=job_id: self._emit("log", (_j, m)), known=ent,
                    )
                    if known_total and not dl.total:
                        dl.total = known_total
                    # Learn the size without erasing the bytes already on disk.
                    # Recording done=0 here reset the part's counter whenever a
                    # range probe answered after the transfer had started, which
                    # made the percentage jump backwards mid-download.
                    dl.on_total = lambda tot, _k=key, _n=name: record(
                        _k, name=_n, total=tot,
                        done=int(getattr(dl, "done", 0) or 0), status="partial",
                    )
                    dl.start()
                    dl.join()
                except Exception as exc:
                    self._emit("log", (job_id, f"{name}: {exc}"))
                    self._abort_all(handle, pending, pending_lock,
                                    f"part gagal: {name}")
                    with handle.lock:
                        handle.failed += 1
                        handle.finished += 1
                    # Do NOT `continue`: this worker is parked, so a failure it
                    # found can never be closed by anyone else. `empty=True`
                    # because _abort_all drained the queue: requiring
                    # finished == total_parts here left the job "running" for
                    # good when the failure came before the other parts ran.
                    self._close_if_idle(handle, empty=True)
                    return

                try:
                    size = os.path.getsize(dl.dest) if os.path.exists(dl.dest) else 0
                except OSError:
                    # Deleted between exists() and getsize(), or unreadable:
                    # treat the part as unverified rather than killing a worker
                    # that still owes this job a decrement of `active`.
                    size = -1
                # Only "done" counts as a finished part. Anything else — a
                # downloader that gave up without saying so, an unknown status,
                # a file shorter than the size we recorded — is a failure, not a
                # tick. Counting it as success made the job report "done" with a
                # part missing.
                expected = int(dl.total or ent.get("total") or 0)
                part_status = str(dl.status)
                if part_status == "done":
                    # A "done" we cannot verify is not a success: no recorded
                    # size, a size that does not match, or an empty file in a
                    # multi-part set. Claiming done here shipped jobs with a
                    # missing part.
                    if size <= 0 or (expected and size != expected):
                        part_status = "error"
                elif part_status not in ("error", "cancelled"):
                    part_status = "error"
                # `size` can be -1 (unmeasurable). The status already says the
                # part failed; the byte count must not go negative.
                record(key, name=dl.name, total=expected,
                       done=max(0, size), status=part_status)

                with handle.lock:
                    handle.finished += 1
                    user_stop = handle.paused.is_set() and not handle.aborted
                    aborted = handle.aborted
                    stop_now = aborted or user_stop
                    if part_status == "error":
                        handle.failed += 1
                    elif part_status == "cancelled" and not user_stop and not aborted:
                        # A part we cancelled ourselves after another part died
                        # is not the user cancelling the job: the verdict has to
                        # stay "error", or the status flipped to "cancelled".
                        handle.cancelled += 1

                if part_status == "cancelled" and not user_stop:
                    self._abort_all(handle, pending, pending_lock,
                                    f"part dibatalkan: {name}")
                elif part_status == "error":
                    # A dead part poisons the whole .rar set, so stop feeding the
                    # queue. Without this the survivors kept downloading for
                    # minutes while the job could never reach a terminal state:
                    # a failed part that finished *first* left `finished` below
                    # `total_parts` forever and the row sat at "running".
                    self._abort_all(handle, pending, pending_lock,
                                    f"part gagal: {name}")

                if stop_now:
                    # Aborted or paused: this worker is done, its slot is freed.
                    self._close_if_idle(handle, empty=True)
                    return
                # Otherwise keep consuming the queue. Returning here made every
                # worker fetch exactly one part, so any job with more parts than
                # connections (Bloodborne: 8 parts, 4 workers) stopped halfway
                # and sat at "running" forever.
                continue

        # One worker per connection, each popping from the shared queue.
        n = max(1, min(self.connections, len(parts)))
        # `active` counts worker threads that are actually running, not the
        # number we meant to start: a thread whose start() raised never
        # decrements it, so seeding it with n left active stuck at 1 forever
        # after a partial start, and gate_open never closed.
        handle.active = 0
        for _ in range(n):
            t = threading.Thread(target=worker, daemon=True)
            handle.threads.append(t)
        handled = []
        launched = 0
        try:
            for t in handle.threads:
                # Reserve the slot BEFORE starting: a worker can finish and
                # decrement `active` the instant start() returns, and an
                # un-reserved slot let it see 0 (or -1) and close the job while
                # a sibling was still writing to disk.
                with handle.lock:
                    handle.active += 1
                    handle.started += 1
                began = threading.Event()
                t._alita_began = began             # type: ignore[attr-defined]
                # Counted BEFORE the thread runs: a worker can finish before
                # start() even returns, and then `launching` (started < threads)
                # stayed True forever because the increment came afterwards,
                # so the job never closed.
                try:
                    t.start()
                except BaseException:
                    with handle.lock:
                        handle.active -= 1
                        if handle.active <= 0:
                            handle.gate_open = False
                    raise
                # Only a start() that returned counts as "this part was
                # attempted". Counting the attempt before it succeeded let a
                # failed last launch look like a full set and be reported
                # "done" with parts missing.
                launched += 1
                handled.append(t)
        except BaseException:
            # This is a failure, not a pause: pause() would own the status and
            # leave the job "paused"/"queued" with parts nobody ever fetched.
            # Drain the queue and let the normal error path publish "error".
            self._abort_all(handle, pending, pending_lock, "gagal memulai worker")
            with handle.lock:
                # The start loop is over, however it ended. A worker that was
                # about to close the job must not wait for threads that will
                # never be launched.
                handle.started = len(handle.threads)
                none_running = handle.active <= 0
            # `started` is tracked explicitly: a thread that was running a
            # moment ago can already be dead by the time we look, and its
            # `ident` stays set, so neither ident nor is_alive() alone proves
            # it never ran.
            # The job must never be called "done" after a failed start: only
            # `launched` workers were told to fetch, so the rest of the set was
            # never attempted. A part that finished before the failure must not
            # be mistaken for a complete download.
            handle.aborted = True
            if launched < len(parts):
                with handle.lock:
                    handle.failed = max(handle.failed, 1)
            if launched == 0:
                # No worker ever started, so nothing is going to close this job.
                # Do it here and now instead of waiting for a watcher.
                handle.gate_open = False
                handle.orphaned = False
                self._finish_fast(handle)
                raise
            really_ran = [t for t in handle.threads if _thread_ran(t)]
            if none_running:
                # Every worker that did start has already returned, so nobody is
                # left to close the job: do it here. This covers both a failure
                # before any worker ran (a constructor raising) and one where
                # the survivors already returned.
                handle.gate_open = False
                handle.orphaned = bool(really_ran)
                self._finish_fast(handle)
            else:
                # Some workers did start before the failing one and are still
                # winding down — or were launched but have not reached
                # `worker()` yet, in which case `really_ran` is still empty
                # while a live thread exists. Keep the handle and flag it so
                # start() refuses until they are gone; a separate watcher
                # clears the flag once the last one has really stopped.
                handle.orphaned = True
                self._emit("log", (
                    job_id,
                    "Sebagian worker gagal dimulai; unduhan ini menunggu worker "
                    "lama berhenti sebelum bisa dimulai lagi.",
                ))
                keeper = threading.Thread(
                    target=self._release_orphan, args=(handle,), daemon=True,
                )
                keeper.name = f"orphan-{job_id}"
                try:
                    keeper.start()
                except BaseException as exc:
                    # The handle must stay registered: a surviving worker may
                    # still be writing these part files. Its own normal exit
                    # closes the job, so say so instead of silently leaving a
                    # "running" row that nobody explains.
                    self._emit("log", (
                        job_id,
                        f"pemantau worker tidak bisa dijalankan ({exc}); job "
                        "menunggu worker lama benar-benar berhenti.",
                    ))
            raise
        self._emit("log", (job_id, f"Mulai {len(parts)} part, {n} paralel."))
        return True

    _TERMINAL = ("done", "error", "cancelled")

    def _set_status_if_idle(self, job_id: str, status: str, *, error: str = "") -> None:
        """Write a terminal status only when nobody else already owns this job.

        Two guards, both required:
        - no handle in `_fast`/`_torrent` (a worker is not about to publish one)
        - the job is not already terminal (a lane that published "error" and
          then re-raised must not have `start()` publish a second one: the
          contract is exactly one terminal event per job)
        """
        with self._lock:
            self._lock_local.held = True
            try:
                if job_id in self._fast or job_id in self._torrent:
                    return
                if self._terminal_emitted.get(job_id):
                    return
                self._terminal_emitted[job_id] = True
                self._set_status(job_id, status, error=error)

            finally:
                self._lock_local.held = False
    def _release_orphan(self, handle: _FastJob) -> None:
        """Wait for the survivors of a half-started set, then drop the handle.

        Nothing else can close such a handle: every worker that was launched
        belongs to a start loop that already failed, so it only parks. This
        watcher turns "orphaned" from a permanent refusal into a short wait.
        """
        while True:
            alive = [t for t in handle.threads if t.is_alive()]
            if not alive:
                break
            # No timeout. A worker that is still unwinding may still have a
            # curl child writing a part; closing the gate here would let the
            # next start() put a second writer on the same file.
            alive[0].join(1.0)
        with handle.lock:
            handle.gate_open = False
            closed = handle.closed
        if not closed:
            self._finish_fast(handle)

    def _abort_all(self, handle: _FastJob, pending: list, pending_lock, reason: str) -> None:
        """Drain the queue so no survivor starts another part for this job."""
        dropped = 0
        with pending_lock:
            dropped = len(pending)
            pending.clear()
        with handle.lock:
            handle.aborted = True
        handle.stop_event.set()
        if dropped:
            self._emit("log", (handle.job_id, f"{reason} — {dropped} part sisa dibatalkan."))

    def _park(self, handle: _FastJob) -> None:
        """Release one worker slot and, if it was the last, close the gate.

        Closing the job is deliberately NOT done here: only `_close_if_idle`
        may emit a terminal state, and it can be called many times safely.
        """
        with handle.lock:
            handle.active -= 1
            last = handle.active <= 0
        if last:
            handle.gate_open = False
            self._forget_fast(handle)

    def _close_if_idle(self, handle: _FastJob, *, empty: bool = False) -> None:
        """Close the job once every worker is parked and nothing is left to fetch.

        Workers park one by one, so the last one to leave is the only thread that
        may emit the terminal state. `closed` in `_finish_fast` makes a duplicate
        call from a slower worker harmless.
        """
        with handle.lock:
            handle.active -= 1
            user_stopped = handle.paused.is_set() and not handle.aborted
            remaining = handle.active
            launching = handle.started < len(handle.threads) and not handle.closed
            if empty:
                # The queue is drained, so this worker is done whether or not
                # every part produced a result (an aborted one still counts).
                # Not while the start loop is still running, though: a sibling
                # that has not been launched yet must not be orphaned mid-set.
                # And never with no worker at all — a partial Thread.start()
                # whose survivors already returned leaves that to the rollback,
                # which knows the loop is finished and closes right there.
                ready = remaining <= 0 and not launching and handle.started > 0
            else:
                ready = (remaining <= 0 and not launching and handle.started > 0
                         and handle.finished >= handle.total_parts)
        if user_stopped:
            # The user stopped this job. pause() has written (or is about to
            # write) the status; closing here reported the leftover counter as a
            # terminal state a moment before "paused".
            if remaining <= 0:
                # _forget_fast is called outside handle.lock on purpose: nesting
                # handle.lock -> self._lock is the reverse of _finish_fast's
                # order and would deadlock the moment either side changes.
                handle.gate_open = False
                self._forget_fast(handle)
            return
        if ready:
            handle.gate_open = False
            self._finish_fast(handle)

    def _forget_fast(self, handle: _FastJob) -> None:
        """Drop a finished handle from the map, without holding its lock.

        `_finish_fast` needs both `handle.lock` and `self._lock`; taking them in
        the opposite order from here is what turns a busy job into a deadlock.
        """
        handle.closed = True
        with self._lock:
            self._lock_local.held = True
            try:
                if self._fast.get(handle.job_id) is handle:
                    self._fast.pop(handle.job_id, None)

            finally:
                self._lock_local.held = False
    def _finish_fast(self, handle: _FastJob) -> None:
        with handle.lock:
            # Guard here, not only on the registry lookup in `_fast`: two
            # workers can reach this point in the same millisecond, both see
            # themselves present, and both emit a terminal state. The GUI then
            # logs "selesai" twice for one job.
            if handle.closed:
                return
            failed, cancelled = handle.failed, handle.cancelled
        with self._lock:
            self._lock_local.held = True
            try:
                if self._fast.get(handle.job_id) is not handle:
                    return  # already finished (or paused) by someone else
                if cancelled:
                    status = "cancelled"
                elif failed:
                    status = "error"
                else:
                    status = "done"
                # Claim the terminal status and record it while the lock is still
                # held, and only while this handle still owns the job. Popping the
                # handle and *then* writing let a retry start in the gap and be
                # overwritten by this (older) attempt's status.
                if handle.paused.is_set() and not handle.aborted:
                    # pause()/cancel() owns the status; mark it closed so a worker
                    # reaching its own close path later cannot publish a second one.
                    handle.closed = True
                    return
                handle.closed = True
                self._fast.pop(handle.job_id, None)
                self._terminal_emitted[handle.job_id] = True
                # Written here, not after releasing the lock: once the handle is
                # popped a retry can register and write "running", and this older
                # attempt would then overwrite it. `_lock` is an RLock and the lock
                # order is always _lock -> _write_lock, so this cannot deadlock.
                self._set_status(handle.job_id, status,
                                 **({"error": ""} if status == "done" else {}))

            finally:
                self._lock_local.held = False
        self._flush_events()

    # ------------------------------------------------------------------ #
    # torrent lane
    # ------------------------------------------------------------------ #
    def _start_torrent(self, job: dict, magnet: str | None) -> bool:
        job_id = job["id"]
        with self._lock:
            self._lock_local.held = True
            try:
                paused_early = job_id in self._pause_pending
            finally:
                self._lock_local.held = False
        if paused_early:
            # Same rule as the fast lane: a pause that landed before the handle
            # existed must not be thrown away by the torrent that follows it.
            self._set_status(job_id, "paused")
            return False
        magnet = magnet or job.get("_magnet")
        if not magnet:
            self._emit("log", (job_id, "Magnet tidak tersedia untuk job ini."))
            self._set_status(job_id, "error", error="magnet tidak tersedia")
            return False
        try:
            th = torrent.start(magnet, job["dest"])
        except Exception as exc:
            self._emit("log", (job_id, f"Torrent gagal mulai: {exc}"))
            self._set_status(job_id, "error", error=str(exc))
            return False

        handle = _TorrentJob(job_id=job_id, dest=job["dest"], handle=th)

        def poll() -> None:
            described = False
            try:
                while not handle.stop_event.is_set():
                    th.drain(lambda p: self._torrent_tick(job_id, p))
                    if th.proc.poll() is not None:
                        break
                    # Read the torrent's file table once metadata has landed.
                    # --show-files does not need the transfer, so it runs in
                    # this thread and never blocks the UI.
                    if not described:
                        try:
                            files, trackers = th.describe()
                            # describe() caches its own success and rate-limits
                            # its retries, so an empty table keeps being
                            # retried without spawning aria2c every tick.
                            described = bool(files or trackers) or th._described
                            if described:
                                self._emit("torrent", (job_id, th.progress))
                        except Exception:
                            described = False
                    time.sleep(0.4)
                th.drain(lambda p: self._torrent_tick(job_id, p))
                final = torrent.final_status(th)
            except Exception as exc:
                # A dying monitor thread used to leave the handle in _torrent
                # and the job "running" forever, with start() silently refusing.
                # Exception, not BaseException: swallowing KeyboardInterrupt and
                # SystemExit kept a shutdown from ever finishing.
                self._emit("log", (job_id, f"pemantau torrent berhenti: {exc}"))
                final = None
                failure = str(exc)
                try:
                    # The monitor is gone but aria2c may still be writing these
                    # files; stop it before anyone is allowed to start again.
                    self._stop_torrent(handle)
                except Exception:
                    pass
            else:
                failure = th.progress.error or "torrent gagal"
            with self._lock:
                self._lock_local.held = True
                try:
                    if self._torrent.get(job_id) is handle:
                        self._torrent.pop(job_id, None)
                    if handle.paused.is_set() or handle.stop_event.is_set():
                        return  # pause() owns the status
                    if self._terminal_emitted.get(job_id):
                        return  # a newer attempt already published
                    if final is not None and final.status == "done":
                        status, detail = "done", ""
                    elif final is not None and final.status == "cancelled":
                        status, detail = "cancelled", ""
                    else:
                        status, detail = "error", failure
                    self._terminal_emitted[job_id] = True
                    self._set_status(job_id, status, error=detail)

                finally:
                    self._lock_local.held = False
            self._flush_events()

        t = threading.Thread(target=poll, daemon=True)
        handle.thread = t
        with self._lock:
            self._lock_local.held = True
            try:
                if job_id in self._starting:
                    pass          # legitimate start, we hold the slot
                elif job_id in self._fast or job_id in self._torrent:
                    return False  # lost the race to another start()
                if job_id in self._pause_pending:
                    # Re-checked here: the first check ran before `torrent.start()`
                    # launched aria2c, and a pause landing during that launch would
                    # otherwise be lost while the torrent kept running.
                    paused_late = True
                else:
                    paused_late = False
                    self._torrent[job_id] = handle
            finally:
                self._lock_local.held = False
        if paused_late:
            self._stop_torrent(handle)
            self._set_status(job_id, "paused")
            return False
        try:
            t.start()
        except Exception as exc:
            with self._lock:
                self._lock_local.held = True
                try:
                    if self._torrent.get(job_id) is handle:
                        self._torrent.pop(job_id, None)
                finally:
                    self._lock_local.held = False
            handle.stop_event.set()
            self._stop_torrent(handle)
            self._set_status_if_idle(job_id, "error",
                                     error=f"gagal memulai torrent: {exc}")
            raise
        self._emit("log", (job_id, "Torrent mulai."))
        return True

    def _torrent_tick(self, job_id: str, p: "torrent.TorrentProgress") -> None:
        self._emit("torrent", (job_id, p))
        # Use aria2c's own byte counters. Deriving them from the repack size
        # multiplied by the percentage invented a filled progress bar from the
        # first tick: a 140 GB repack reported "1.4 GB" at 1% while the torrent
        # had barely exchanged metadata. When aria2c has no size yet the
        # counters stay 0 and the row shows the real percentage instead.
        pct = max(0, min(100, int(getattr(p, "pct", 0) or 0)))
        done = int(getattr(p, "done_bytes", 0) or 0)
        total = int(getattr(p, "total_bytes", 0) or 0)
        if done < 0:
            done = 0
        if total < 0:
            total = 0
        if total:
            done = min(done, total)
        with self._write_lock:
            jobsmod.set_progress(self.data, job_id, done=done, total=total)
            snap = self._progress_snapshot_locked(job_id)
        # Same reason as the fast lane: the Downloads list reads job snapshots,
        # so a torrent row sat at 0% while the torrent was actually moving.
        if snap is not None:
            snap["_pct"] = pct
            self._emit("job", snap)

    def _stop_torrent(self, handle: _TorrentJob) -> None:
        handle.stop_event.set()
        th = handle.handle
        if th is None:
            return
        try:
            th.proc.terminate()
        except Exception:
            pass
        try:
            th.proc.wait(timeout=10)
        except Exception:
            try:
                th.proc.kill()
            except Exception:
                pass
        # aria2c checkpoints its own .aria2 control file on a clean exit, which
        # is what makes resume work. A terminate() mid-write can leave it stale,
        # so note it rather than pretending the resume is guaranteed.
        self._emit("log", (handle.job_id, "Torrent dihentikan — resume memakai kontrol aria2c."))

    # ------------------------------------------------------------------ #
    # shutdown
    # ------------------------------------------------------------------ #
    def shutdown(self) -> None:
        with self._lock:
            self._lock_local.held = True
            try:
                fast_ids = list(self._fast)
                tor_ids = list(self._torrent)
            finally:
                self._lock_local.held = False
        for job_id in fast_ids:
            self.pause(job_id)
        for job_id in tor_ids:
            with self._lock:
                self._lock_local.held = True
                try:
                    handle = self._torrent.get(job_id)
                finally:
                    self._lock_local.held = False
            if handle is not None:
                handle.paused.set()
                self._stop_torrent(handle)
                _join_threads([handle.thread], 8.0)
                with self._lock:
                    self._lock_local.held = True
                    try:
                        if self._torrent.get(job_id) is handle:
                            self._torrent.pop(job_id, None)
                    finally:
                        self._lock_local.held = False
                # Without this the job stayed "running" in jobs.json after the
                # app closed, and the next start showed a ghost download.
                self._set_status(job_id, "paused")
        self.save()
