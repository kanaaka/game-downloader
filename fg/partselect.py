"""Modal checklist that lets the user pick which parts to download.

Why this exists: when a download dies at 7/12 the CDN token expires, and a
resume against a *new* token occasionally yields bytes that will not stitch.
The practical fix is not to guess — it is to show the user every part, mark the
ones already complete or already on disk, and let them re-tick the rest.

Default selection is deliberately "only the ones that still need work". Ticking
everything by default would silently re-download gigabytes of finished data.
"""
from __future__ import annotations

import os
import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk


@dataclass
class PartRow:
    key: str            # fuckingfast file id, the stable identity
    name: str
    url: str
    total: int = 0      # known size from state, 0 if unknown
    done: int = 0       # bytes already on disk
    status: str = ""    # done | partial | error | "" (new)
    on_disk: bool = False

    @property
    def complete(self) -> bool:
        # Exact equality, not `>=`: an over-size file is a double-appended
        # stitch (corrupt), and state.is_complete() rejects it for that reason.
        # `>=` here made the dialog offer a corrupt part as "selesai".
        return self.on_disk and bool(self.total) and self.done == self.total

    @property
    def label(self) -> str:
        if not self.on_disk:
            return "belum ada"
        if self.complete:
            return "selesai"
        if self.total:
            # Percent reads better than MB for a half-finished 500 MB part.
            pct = self.done * 100 // self.total
            return f"{pct}% ({human(self.done)})"
        return f"{human(self.done)}"


def human(n: int) -> str:
    """Reuse config's formatter so the dialog and the main window agree."""
    from .config import human as _h

    return _h(float(n)) if n else "—"


def build_rows(urls: list[str], dest: str, state_parts: dict) -> list[PartRow]:
    """Cross-reference the URL list with the state file and the filesystem."""
    from . import fast  # local import keeps this module importable standalone

    rows: list[PartRow] = []
    for u in urls:
        key = fast.file_id(u)
        name = fast.filename_from_url(u)
        ent = state_parts.get(key) or {}
        name = ent.get("name") or name
        total = int(ent.get("total") or 0)
        path = os.path.join(dest, name)
        on_disk = os.path.exists(path)
        done = os.path.getsize(path) if on_disk else 0
        # State is a hint, the filesystem is the truth.
        if on_disk and total and done == total:
            status = "done"
        elif on_disk and done:
            status = "partial"
        elif ent.get("status") == "error":
            status = "error"
        else:
            status = ""
        rows.append(
            PartRow(
                key=key,
                name=name,
                url=u,
                total=total,
                done=done,
                status=status,
                on_disk=on_disk,
            )
        )
    return rows


class PartSelector(tk.Toplevel):
    """Returns a list of selected urls via `.result` (None on cancel)."""

    def __init__(self, parent: tk.Misc, rows: list[PartRow], title: str = "Pilih Part"):
        super().__init__(parent)
        self.title(title)
        self.result: list[str] | None = None
        self._rows = rows
        self._vars: list[tk.BooleanVar] = []

        self.transient(parent)
        self.resizable(True, True)
        self.minsize(560, 380)

        head = ttk.Frame(self, padding=(14, 12, 14, 6))
        head.pack(fill="x")
        ttk.Label(head, text=title, style="Title.TLabel").pack(anchor="w")
        done_n = sum(1 for r in rows if r.complete)
        ttk.Label(
            head,
            text=f"{done_n} dari {len(rows)} part sudah lengkap di disk",
            style="Meta.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        body = ttk.Frame(self, padding=(14, 0, 14, 0))
        body.pack(fill="both", expand=True)

        cols = ("pick", "name", "size", "state")
        tv = ttk.Treeview(body, columns=cols, show="headings", height=12)
        tv.heading("pick", text="")
        tv.heading("name", text="Part")
        tv.heading("size", text="Ukuran")
        tv.heading("state", text="Status")
        tv.column("pick", width=36, anchor="center", stretch=False)
        tv.column("name", width=300, anchor="w")
        tv.column("size", width=90, anchor="e", stretch=False)
        tv.column("state", width=110, anchor="w", stretch=False)

        vs = ttk.Scrollbar(body, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=vs.set)
        tv.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")

        # Treeview has no real checkboxes: we render a glyph and toggle on click.
        for r in rows:
            default = not r.complete
            var = tk.BooleanVar(value=default)
            self._vars.append(var)
            tv.insert(
                "",
                "end",
                iid=r.key,
                values=(
                    "[x]" if default else "[ ]",
                    r.name,
                    human(r.total),
                    r.label,
                ),
                tags=("done",) if r.complete else (("partial",) if r.on_disk else ()),
            )
        tv.tag_configure("done", foreground="#3a7d44")
        tv.tag_configure("partial", foreground="#8a6d00")

        def toggle(_ev=None) -> None:
            sel = tv.selection()
            if not sel:
                return
            iid = sel[0]
            try:
                idx = [r.key for r in rows].index(iid)
            except ValueError:
                return
            var = self._vars[idx]
            var.set(not var.get())
            self._paint(idx)
            self._update_go()

        tv.bind("<Button-1>", toggle)
        tv.bind("<space>", toggle)

        # Keyboard-friendly: a real click also selects the row, so <space> works.
        tv.configure(selectmode="browse")
        self._tree = tv

        bar = ttk.Frame(self, padding=(14, 8, 14, 12))
        bar.pack(fill="x")

        def pick_missing() -> None:
            for i, r in enumerate(rows):
                self._vars[i].set(not r.complete)
            self._paint_all()

        def pick_all() -> None:
            for i in range(len(rows)):
                self._vars[i].set(True)
            self._paint_all()

        def pick_none() -> None:
            for i in range(len(rows)):
                self._vars[i].set(False)
            self._paint_all()

        ttk.Button(bar, text="Yang kurang", command=pick_missing).pack(side="left")
        ttk.Button(bar, text="Semua", command=pick_all).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Kosongkan", command=pick_none).pack(side="left", padx=(6, 0))

        ttk.Button(bar, text="Batal", command=self._cancel).pack(side="right")
        self.go = ttk.Button(bar, text="Unduh Terpilih", style="Go.TButton",
                             command=self._accept)
        self.go.pack(side="right", padx=(0, 8))

        self.bind("<Escape>", lambda _e: self._cancel())
        self.bind("<Return>", lambda _e: self._accept())

        self._paint_all()
        self.grab_set()
        tv.focus_set()

    # ---- helpers -------------------------------------------------------- #
    def _paint(self, idx: int) -> None:
        r = self._rows[idx]
        iid = r.key
        if not (self._tree.exists(iid)):
            return
        vals = list(self._tree.item(iid, "values"))
        vals[0] = "[x]" if self._vars[idx].get() else "[ ]"
        self._tree.item(iid, values=vals)

    def _paint_all(self) -> None:
        for i in range(len(self._rows)):
            self._paint(i)
        self._update_go()

    def _update_go(self) -> None:
        n = sum(1 for v in self._vars if v.get())
        self.go.configure(text=f"Unduh {n} part" if n else "Tidak ada yang dipilih",
                          state="normal" if n else "disabled")

    def _cancel(self) -> None:
        self.result = None
        self.destroy()

    def _accept(self) -> None:
        picked = [r.url for r, v in zip(self._rows, self._vars) if v.get()]
        if not picked:
            return
        self.result = picked
        self.destroy()


def ask(parent: tk.Misc, urls: list[str], dest: str, state_parts: dict) -> list[str] | None:
    """Show the selector modally and block until the user decides."""
    rows = build_rows(urls, dest, state_parts)
    dlg = PartSelector(parent, rows)
    parent.wait_window(dlg)
    return dlg.result
