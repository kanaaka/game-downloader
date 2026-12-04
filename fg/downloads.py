"""The Downloads page: every job in one list, one job's innards below it.

A launcher earns the name when you can start three games, leave the page, come
back and see all three still moving. That needs three things this module keeps
apart on purpose:

- the **list** is rebuilt from `engine.all_jobs()` snapshots, never from a
  counter kept in the widget. Every number shown here comes from disk or from
  the engine, so a restarted app shows the truth instead of a lost tally;
- **actions** (start/pause/resume/cancel/remove) are callbacks owned by the
  window. This page never touches the engine, so a slow `pause()` join cannot
  freeze the Tk thread behind a button;
- **part progress** is keyed by `(job_id, part_name)`. Keying by name alone
  merged two games' counters as soon as they shared part filenames.

Tk cannot draw a progress bar inside a `Treeview` cell, so the list row carries
a text percentage and a Unicode bar, and the selected job gets a real progress
bar in the panel underneath.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from fg import config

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


class DownloadsPage(ttk.Frame):
    """Dual pane: job list on top, the selected job's parts underneath."""

    def __init__(self, master, actions: dict[str, Callable]):
        super().__init__(master, padding=(18, 14))
        self.actions = actions
        self._rows: dict[str, str] = {}       # iid -> job id
        self._jobs: dict[str, dict] = {}      # job id -> latest snapshot
        self._selected: str | None = None
        self._parts: dict[tuple[str, str], object] = {}
        self._speed: dict[str, str] = {}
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
        wanted = self._selected if self._selected in self._jobs else None
        self.tree.delete(*self.tree.get_children())
        self._rows.clear()
        for job in jobs:
            jid = job.get("id")
            if not isinstance(jid, str):
                continue
            iid = self.tree.insert("", "end", values=self._row_values(job),
                                   tags=(job.get("status") or "",))
            self._rows[iid] = jid
        if wanted is not None:
            for iid, jid in self._rows.items():
                if jid == wanted:
                    self.tree.selection_set(iid)
                    self.tree.see(iid)
                    break
        elif self._rows:
            first = next(iter(self._rows))
            self.tree.selection_set(first)
        self._refresh_empty()
        self._refresh_buttons()
        self._draw_parts()

    def _row_values(self, job: dict) -> tuple:
        status = job.get("status") or ""
        prog = job.get("progress") if isinstance(job.get("progress"), dict) else {}
        done = max(0, int(prog.get("done") or 0))
        total = max(0, int(prog.get("total") or 0))
        pct = 100.0 if status == "done" else (done * 100.0 / total if total else 0.0)
        size = f"{config.human(float(done))} / {config.human(float(total))}" if total \
            else (config.human(float(done)) if done else "—")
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
        if not hasattr(self, "_speed"):
            self._speed[job_id] = text

    def part_event(self, job_id: str, p) -> None:
        """A part moved. Only redraw when the affected job is on screen."""
        self._parts[(job_id, p.name)] = p
        if job_id == self._selected:
            self._draw_parts()

    def forget_parts(self, job_id: str) -> None:
        for key in [k for k in self._parts if k[0] == job_id]:
            self._parts.pop(key, None)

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
        can = {
            "pause": status in ("running", "queued"),
            "resume": status in ("paused", "queued", "cancelled"),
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
            return
        status = job.get("status") or ""
        prog = job.get("progress") if isinstance(job.get("progress"), dict) else {}
        done = max(0, int(prog.get("done") or 0))
        total = max(0, int(prog.get("total") or 0))
        pct = 100.0 if status == "done" else (done * 100.0 / total if total else 0.0)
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
        mine = {k: v for k, v in self._parts.items() if k[0] == job.get("id")}
        if mine:
            for (_jid, name), p in sorted(mine.items()):
                ppct = (min(100.0, p.done * 100.0 / p.total) if p.total else 0.0)
                self.parts.insert("", "end", values=(
                    name,
                    f"{bar(ppct, 8)} {ppct:4.0f}% {p.status}",
                    f"{config.human(float(p.done))} / "
                    f"{config.human(float(p.total)) if p.total else '—'}",
                ))
        else:
            expected = job.get("parts_expected") or 0
            self.parts.insert("", "end", values=(
                "—", "belum ada part aktif", f"{expected} part" if expected else "",
            ))

    # ------------------------------------------------------------------ #
    # interaction
    # ------------------------------------------------------------------ #
    def _on_select(self, _ev=None) -> None:
        sel = self.tree.selection()
        self._selected = self._rows.get(sel[0]) if sel else None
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
