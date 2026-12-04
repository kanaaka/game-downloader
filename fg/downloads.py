"""The Downloads page: every job in one list, one job's innards below it.

A launcher earns the name when you can start three games, leave the page, come
back and see all three still moving. That needs three things this module keeps
apart on purpose:

- the **list** is rebuilt from `engine.all_jobs()` snapshots, never from a
  counter kept in the widget. Every number shown here comes from disk or from
  the engine, so a restarted app shows the truth instead of a lost tally;
- **actions** (pause/resume/cancel/remove) are callbacks owned by the window,
  which runs them on a worker thread: `pause()` joins its workers for up to 12
  seconds, and doing that from a button handler froze the whole window;
- **part progress** is keyed by `(job_id, part_name)`. Keying by name alone
  merged two games' counters as soon as they shared part filenames.

Tk cannot draw a progress bar inside a `Treeview` cell, so the list row carries
a text percentage and a Unicode bar, and the selected job gets a real progress
bar in the panel underneath.
"""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk
from typing import Callable

from fg import config
from fg.jobs import MAX_COUNT

BAR_FULL = "█"
BAR_EMPTY = "░"
BAR_CELLS = 12


def bar(pct: float, cells: int = BAR_CELLS) -> str:
    """A text progress bar, clamped: a corrupt 250% must not draw 30 cells."""
    pct = max(0.0, min(100.0, float(pct or 0.0)))
    filled = int(round(pct / 100.0 * cells))
    return BAR_FULL * filled + BAR_EMPTY * (cells - filled)


STATE_WORDS = {
    "queued": "menunggu",
    "running": "berjalan",
    "paused": "dijeda",
    "done": "selesai",
    "error": "gagal",
    "cancelled": "dibatalkan",
}


def state_word(status: str) -> str:
    return STATE_WORDS.get(status or "", status or "—")


def count(value) -> int:
    """A bounded, non-negative int from a value that came off disk.

    `jobs.json` can hold anything: "abc", a list, Infinity. `int()` on those
    raised inside `_row_values`, and one bad job blanked the entire list.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        return min(max(0, int(value or 0)), MAX_COUNT)
    except (TypeError, ValueError, OverflowError):
        return 0


def _pct(status: str, done: int, total: int, job: dict | None = None) -> float:
    """Percent for a row.

    A torrent reports its share from aria2c long before aria2c reports byte
    counts, so when no bytes are known yet we use the percentage the lane gave
    us instead of pinning the bar at 0%. Bytes win whenever both exist.
    """
    if status == "done":
        return 100.0
    if total:
        return min(100.0, done * 100.0 / total)
    hint = (job or {}).get("_pct")
    if (job or {}).get("lane") == "torrent" and isinstance(hint, (int, float)):
        # A full bar must mean finished. aria2c prints "(100%)" while it is
        # still verifying the download, and the metadata phase can report 100%
        # of itself, so the hint is capped just below the end until the job
        # actually reports done.
        return max(0.0, min(99.0, float(hint)))
    return 0.0


class DownloadsPage(ttk.Frame):
    """Dual pane: job list on top, the selected job's parts underneath."""

    def __init__(self, master, actions: dict[str, Callable]):
        super().__init__(master, padding=(18, 14))
        self.actions = actions
        self._rows: dict[str, str] = {}       # iid -> job id
        self._jobs: dict[str, dict] = {}      # job id -> latest snapshot
        self._selected: str | None = None
        self._user_picked = False      # True once the user clicked a row
        self._parts: dict[tuple[str, str], object] = {}
        self._speed: dict[str, str] = {}
        # job id -> latest TorrentProgress. A torrent has files and peers, not
        # HTTP parts, so the bottom pane switches layout for this lane instead
        # of pretending the torrent is a list of rar parts.
        self._torrent: dict[str, object] = {}
        self._torrent_mode = ""
        self._build()

    # ------------------------------------------------------------------ #
    # layout
    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        head = ttk.Frame(self)
        head.pack(fill="x")
        ttk.Label(head, text="Unduhan", style="Title.TLabel").pack(side="left")
        self.count_lbl = ttk.Label(head, text="", style="Meta.TLabel")
        self.count_lbl.pack(side="left", padx=(12, 0), pady=(4, 0))

        body = ttk.PanedWindow(self, orient="vertical")
        body.pack(fill="both", expand=True, pady=(12, 0))

        # ---------------- top: the list ---------------- #
        top = ttk.Frame(body)
        cols = ("title", "state", "progress", "size", "speed")
        self.tree = ttk.Treeview(top, columns=cols, show="headings", height=9,
                                 selectmode="browse")
        self.tree.heading("title", text="Game")
        self.tree.heading("state", text="Status")
        self.tree.heading("progress", text="Progres")
        self.tree.heading("size", text="Ukuran")
        self.tree.heading("speed", text="Laju")
        self.tree.column("title", width=330, anchor="w")
        self.tree.column("state", width=96, anchor="w", stretch=False)
        self.tree.column("progress", width=210, anchor="w", stretch=False)
        self.tree.column("size", width=130, anchor="e", stretch=False)
        self.tree.column("speed", width=96, anchor="e", stretch=False)
        self.tree.tag_configure("done", foreground="#15803d")
        self.tree.tag_configure("error", foreground="#b91c1c")
        self.tree.tag_configure("paused", foreground="#a16207")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        sb = ttk.Scrollbar(top, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.empty_lbl = ttk.Label(
            top, text="Belum ada unduhan. Buka Home dan pilih sebuah game.",
            style="Meta.TLabel",
        )

        # ---------------- bottom: the selected job ---------------- #
        bottom = ttk.Frame(body)
        self.detail_title = ttk.Label(bottom, text="Pilih satu unduhan",
                                      style="H1.TLabel")
        self.detail_title.pack(anchor="w", pady=(10, 2))
        self.detail_meta = ttk.Label(bottom, text="", style="Meta.TLabel")
        self.detail_meta.pack(anchor="w")

        self.overall = ttk.Progressbar(bottom, maximum=100.0, length=520)
        self.overall.pack(anchor="w", fill="x", pady=(10, 4))
        self.overall_lbl = ttk.Label(bottom, text="", style="Meta.TLabel")
        self.overall_lbl.pack(anchor="w")

        btns = ttk.Frame(bottom)
        btns.pack(anchor="w", pady=(10, 6))
        self.btn_pause = ttk.Button(btns, text="Jeda", command=lambda: self._act("pause"))
        self.btn_resume = ttk.Button(btns, text="Lanjut", style="Go.TButton",
                                     command=lambda: self._act("resume"))
        self.btn_cancel = ttk.Button(btns, text="Batalkan", command=lambda: self._act("cancel"))
        self.btn_remove = ttk.Button(btns, text="Hapus dari daftar",
                                     command=lambda: self._act("remove"))
        for b in (self.btn_pause, self.btn_resume, self.btn_cancel, self.btn_remove):
            b.pack(side="left", padx=(0, 8))

        self.hint = ttk.Label(bottom, text="", style="Meta.TLabel")
        self.hint.pack(anchor="w", pady=(0, 4))

        self.parts = ttk.Treeview(bottom, columns=("part", "state", "bytes"),
                                  show="headings", height=5)
        self.parts.heading("part", text="Part")
        self.parts.heading("state", text="Status")
        self.parts.heading("bytes", text="Byte")
        self.parts.column("part", width=330, anchor="w")
        self.parts.column("state", width=140, anchor="w", stretch=False)
        self.parts.column("bytes", width=280, anchor="e", stretch=False)
        self.parts.pack(fill="both", expand=True, pady=(4, 0))

        # Extra line shown only for torrents: peers, seeds, ETA, trackers.
        self.torrent_meta = ttk.Label(bottom, text="", style="Meta.TLabel")
        self.torrent_meta.pack(anchor="w", pady=(2, 0))

        body.add(top, weight=3)
        body.add(bottom, weight=2)

    # ------------------------------------------------------------------ #
    # data in
    # ------------------------------------------------------------------ #
    def set_jobs(self, jobs: list[dict]) -> None:
        """Replace the list from engine snapshots, keeping the selection.

        The list is rebuilt from scratch every tick. Reusing rows by index made
        a removed job inherit the next job's row, and the user then paused a
        game they had never selected.
        """
        self._jobs = {j.get("id"): j for j in jobs if isinstance(j, dict)}
        # Drop part/speed entries for jobs that are gone: a late part event
        # arriving after a remove used to leave an orphan row behind.
        for key in [k for k in self._parts if k[0] not in self._jobs]:
            self._parts.pop(key, None)
        for jid in [j for j in self._torrent if j not in self._jobs]:
            self._torrent.pop(jid, None)
        for jid in [j for j in self._speed if j not in self._jobs]:
            self._speed.pop(jid, None)
        wanted = self._selected if self._selected in self._jobs else None
        # Rebuilding the tree fires <<TreeviewSelect>> with an EMPTY selection,
        # and that used to reset `_selected` to None mid-refresh — so a click
        # landing next to a 120 ms refresh could target the wrong job.
        self._rebuilding = True
        try:
            self.tree.delete(*self.tree.get_children())
            self._rows.clear()
            for job in jobs:
                jid = job.get("id")
                if not isinstance(jid, str):
                    continue
                try:
                    values = self._row_values(job)
                except Exception:  # noqa: BLE001 - one bad job, not a blank list
                    values = (job.get("slug") or jid, "data rusak", "", "", "")
                tags = (job.get("status") or "",) if job.get("status") in (
                    "done", "error", "paused") else ()
                iid = self.tree.insert("", "end", values=values, tags=tags)
                self._rows[iid] = jid
            if wanted is not None:
                for iid, jid in self._rows.items():
                    if jid == wanted:
                        self.tree.selection_set(iid)
                        self.tree.see(iid)
                        break
                else:
                    self._selected = None
                    self._user_picked = False
            elif self._rows:
                first = next(iter(self._rows))
                self.tree.selection_set(first)
                self._selected = self._rows[first]
        finally:
            self._rebuilding = False
        self._refresh_empty()
        self._refresh_buttons()
        self._draw_parts()

    def _row_values(self, job: dict) -> tuple:
        status = job.get("status") or ""
        prog = job.get("progress") if isinstance(job.get("progress"), dict) else {}
        done = count(prog.get("done"))
        total = count(prog.get("total"))
        pct = _pct(status, done, total, job)
        size = f"{config.human(float(done))} / {config.human(float(total))}" if total \
            else (config.human(float(done)) if done else "—")
        if not total and job.get("lane") == "torrent":
            pct_t = job.get("_pct")
            if isinstance(pct_t, (int, float)) and 0 <= pct_t <= 100:
                # Torrent with no known size: bytes are unknown, but the
                # percentage is real. Never print a fabricated byte count.
                size = f"{float(pct_t):.1f}%"
        speed = self._speed.get(job.get("id"), "") if status == "running" else ""
        return (
            job.get("title") or job.get("slug") or job.get("id") or "?",
            state_word(status),
            f"{bar(pct)}  {pct:5.1f}%",
            size,
            speed,
        )

    def set_speed(self, job_id: str, text: str) -> None:
        """Live throughput from the part events; the snapshot has no clock."""
        self._speed[job_id] = text
        # Update just this row: a full rebuild on every part event would make
        # the selection flicker while the user is trying to click it.
        for iid, jid in self._rows.items():
            if jid == job_id:
                try:
                    self.tree.set(iid, "speed", text)
                except Exception:  # noqa: BLE001 - the row may be gone
                    pass
                break

    def part_event(self, job_id: str, p) -> None:
        """A part moved. Only redraw when the affected job is on screen."""
        self._parts[(job_id, p.name)] = p
        if job_id == self._selected:
            self._draw_parts()

    def torrent_event(self, job_id: str, prog) -> None:
        """Remember the torrent's own progress record and refresh the pane."""
        self._torrent[job_id] = prog
        if job_id == self._selected:
            self._draw_parts()

    def forget_parts(self, job_id: str) -> None:
        for key in [k for k in self._parts if k[0] == job_id]:
            self._parts.pop(key, None)
        self._speed.pop(job_id, None)
        self._torrent.pop(job_id, None)

    # ------------------------------------------------------------------ #
    # drawing
    # ------------------------------------------------------------------ #
    def _refresh_empty(self) -> None:
        if self._rows:
            self.empty_lbl.pack_forget()
        else:
            self.empty_lbl.pack(in_=self.tree.master, side="top", anchor="w")

    def _refresh_buttons(self) -> None:
        job = self._jobs.get(self._selected or "")
        status = (job or {}).get("status") or ""
        # `resume()` is also the "start from disk" path: engine.start() accepts a
        # job with no handle whether it was paused, queued or cancelled.
        # `error` belongs here: engine.start() accepts a job that has no
        # worker, and a failure is usually transient (a dead CDN url, a dropped
        # connection). Leaving Lanjut disabled stranded the user with no way
        # to retry from this page.
        can = {
            "pause": status in ("running", "queued"),
            "resume": status in ("paused", "queued", "cancelled", "error"),
            "cancel": status in ("running", "queued", "paused"),
            "remove": bool(job) and status not in ("running", "queued"),
        }
        for name, widget in (("pause", self.btn_pause),
                             ("resume", self.btn_resume), ("cancel", self.btn_cancel),
                             ("remove", self.btn_remove)):
            widget.configure(state="normal" if can[name] else "disabled")
        if not job:
            self.detail_title.configure(text="Pilih satu unduhan")
            self.detail_meta.configure(text="")
            self.hint.configure(text="")

    def _draw_parts(self) -> None:
        job = self._jobs.get(self._selected or "")
        self.parts.delete(*self.parts.get_children())
        if not job:
            self.overall.configure(value=0)
            self.overall_lbl.configure(text="")
            self.torrent_meta.configure(text="")
            return
        status = job.get("status") or ""
        prog = job.get("progress") if isinstance(job.get("progress"), dict) else {}
        done = count(prog.get("done"))
        total = count(prog.get("total"))
        pct = _pct(status, done, total, job)
        self.detail_title.configure(text=job.get("title") or job.get("slug") or "?")
        lane = "torrent" if job.get("lane") == "torrent" else "Fucking Fast"
        self.detail_meta.configure(
            text=f"{state_word(status)} · {lane} · {job.get('dest') or '—'}"
        )
        self.overall.configure(value=pct)
        self.overall_lbl.configure(
            text=f"{bar(pct)}  {pct:.1f}%  ·  {config.human(float(done))} / "
                 f"{config.human(float(total)) if total else '—'}"
        )
        if job.get("error"):
            self.hint.configure(text=str(job["error"]))
        else:
            self.hint.configure(text="")
        if job.get("lane") == "torrent":
            self._draw_torrent(job)
            return
        # Back on an HTTP job: the torrent headings and the peer/ETA line must
        # not linger, or the pane keeps describing the previous lane.
        self._set_parts_columns("fast")
        self.torrent_meta.configure(text="")
        mine = {k: v for k, v in self._parts.items() if k[0] == job.get("id")}
        if mine:
            for (_jid, name), p in sorted(mine.items()):
                pdone, ptotal = count(p.done), count(p.total)
                ppct = (min(100.0, pdone * 100.0 / ptotal) if ptotal else 0.0)
                self.parts.insert("", "end", values=(
                    name,
                    f"{bar(ppct, 8)} {ppct:4.0f}% {p.status}",
                    f"{config.human(float(pdone))} / "
                    f"{config.human(float(ptotal)) if ptotal else '—'}",
                ))
        else:
            expected = job.get("parts_expected") or 0
            self.parts.insert("", "end", values=(
                "—", "belum ada part aktif", f"{expected} part" if expected else "",
            ))

    def _set_parts_columns(self, mode: str) -> None:
        """Swap the bottom table's headings for the lane being shown."""
        if mode == self._torrent_mode:
            return
        self._torrent_mode = mode
        self.parts.delete(*self.parts.get_children())
        if mode == "torrent":
            headings = (("part", "File dalam torrent", 330),
                        ("state", "Ukuran", 140),
                        ("bytes", "Bagian", 280))
        else:
            headings = (("part", "Part", 330),
                        ("state", "Status", 140),
                        ("bytes", "Byte", 280))
        for col, text, width in headings:
            self.parts.heading(col, text=text)
            self.parts.column(col, width=width)

    def _draw_torrent(self, job: dict) -> None:
        """Bottom pane for the torrent lane: files, peers, trackers, ETA.

        The FuckingFast pane lists HTTP parts with a per-part status, which
        does not exist for BitTorrent. Showing that table for a torrent was the
        "looks like it is still downloading over HTTP" complaint.
        """
        self._set_parts_columns("torrent")
        prog = self._torrent.get(job.get("id") or "")

        files = list(getattr(prog, "files", None) or [])
        trackers = list(getattr(prog, "trackers", None) or [])
        peers = getattr(prog, "peers", "") or ""
        eta = getattr(prog, "eta", "") or ""

        bits = []
        if peers:
            bits.append(f"Peer: {peers}")
        if eta:
            bits.append(f"ETA: {eta}")
        if trackers:
            bits.append(f"{len(trackers)} tracker")
        self.torrent_meta.configure(
            text="  ·  ".join(bits) if bits else "menunggu metadata torrent…"
        )

        if files:
            total_files = sum(size for _name, size in files)
            for name, size in files:
                share = (size * 100.0 / total_files) if total_files else 0.0
                self.parts.insert("", "end", values=(
                    name, config.human(float(size)), f"{share:4.1f}%",
                ))
        elif trackers:
            # Metadata has landed but the file table did not: still better to
            # show the trackers than the HTTP part table.
            for host in trackers:
                self.parts.insert("", "end", values=(host, "tracker", "—"))
        else:
            self.parts.insert("", "end", values=(
                "menunggu metadata dari tracker…", "—", "—",
            ))

    # ------------------------------------------------------------------ #
    # interaction
    # ------------------------------------------------------------------ #
    def _on_select(self, _ev=None) -> None:
        if getattr(self, "_rebuilding", False):
            return                     # our own rebuild, not a user click
        sel = self.tree.selection()
        if not sel:
            return                     # never clear a choice on a transient event
        self._selected = self._rows.get(sel[0])
        self._user_picked = True
        self._refresh_buttons()
        self._draw_parts()

    def select_job(self, job_id: str) -> None:
        for iid, jid in self._rows.items():
            if jid == job_id:
                self.tree.selection_set(iid)
                self.tree.see(iid)
                self._selected = job_id
                self._refresh_buttons()
                self._draw_parts()
                return

    def _act(self, name: str) -> None:
        job = self._jobs.get(self._selected or "")
        if not job:
            return
        fn = self.actions.get(name)
        if fn is None:
            return
        # The callback owns the engine and may block (pause joins its workers),
        # so it reports back through the page's own hint instead of returning a
        # value this method would have to guess at.
        try:
            ok = fn(job["id"])
        except Exception as exc:  # noqa: BLE001 - report, never crash the page
            self.hint.configure(text=f"{name} gagal: {exc}")
            return
        if ok is False:
            self.hint.configure(text=f"{name} tidak bisa dijalankan sekarang")
