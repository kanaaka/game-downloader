"""The Home page: a shelf of popular repacks, plus search.

Two ways to pick a game, one visual language: a grid of covers. Search results
replace the shelf in the same grid instead of switching to a table, so a click
means the same thing wherever the eye is.

Data: `fg.popular` (cached shelf, 52 unique games on the page as of
2026-12-04 — each card appears three times in the markup and is de-duplicated)
and `fg.site.search` for queries.
"""
from __future__ import annotations

import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable

from fg.grid import CoverGrid


class HomePage(ttk.Frame):
    def __init__(self, master, *, cfg: dict, session, on_open: Callable[[dict], None]):
        super().__init__(master)
        self.cfg = cfg
        self.session = session
        self.on_open = on_open
        self.events: queue.Queue = queue.Queue()
        self._q: queue.Queue = self.events
        self._showing_search = False
        self._busy = False

        head = ttk.Frame(self)
        head.pack(fill="x", padx=18, pady=(16, 6))
        self.heading = ttk.Label(head, text="Populer", style="H1.TLabel")
        self.heading.pack(side="left")
        self.sub = ttk.Label(head, text="", style="Meta.TLabel")
        self.sub.pack(side="left", padx=(10, 0))
        self.refresh_btn = ttk.Button(head, text="Muat ulang", width=12,
                                      command=lambda: self.load_shelf(force=True))
        self.refresh_btn.pack(side="right")

        # Search lives on Home, not in a top bar: it is a way to browse the
        # shelf, and it disappears from the eye once a game is open.
        srow = ttk.Frame(self)
        srow.pack(fill="x", padx=18, pady=(0, 10))
        self.search_var = tk.StringVar()
        ent = ttk.Entry(srow, textvariable=self.search_var, font=("Cantarell", 11))
        ent.pack(side="left", fill="x", expand=True)
        ent.bind("<Return>", lambda _e: self.do_search())
        self.search_btn = ttk.Button(srow, text="Cari", width=8, command=self.do_search)
        self.search_btn.pack(side="left", padx=(8, 0))
        self.back_btn = ttk.Button(srow, text="Kembali ke populer", width=20,
                                   command=self.show_shelf, state="disabled")
        self.back_btn.pack(side="left", padx=(8, 0))
        self._search_entry = ent
        ent.focus_set()

        self.grid = CoverGrid(self, on_pick=self._pick, session=self.session)
        self.grid.pack(fill="both", expand=True, padx=12, pady=(0, 12))

    # ------------------------------------------------------------------ #
    # data
    # ------------------------------------------------------------------ #
    def load_shelf(self, *, force: bool = False) -> None:
        if self._busy:
            return
        self._busy = True
        self.refresh_btn.configure(state="disabled")
        self.sub.configure(text="memuat…")
        self.heading.configure(text="Populer")
        self._showing_search = False
        self.back_btn.configure(state="disabled")

        from fg import config, popular

        cfg_dir = str(config.CONFIG_DIR)

        def work() -> None:
            # No try here used to mean a raising shelf left `_busy` True and the
            # page stuck on "memuat…" forever, with no way to retry.
            try:
                games, cached = popular.load(cfg_dir, self.session, force=force)
            except Exception as exc:  # noqa: BLE001 - report, never hang
                self.events.put(("shelf_failed", exc))
                return
            self.events.put(("shelf", (games, cached)))

        threading.Thread(target=work, daemon=True).start()

    def do_search(self) -> None:
        q = self.search_var.get().strip()
        if not q:
            self.show_shelf()
            return
        if self._busy:
            return
        self._busy = True
        self.search_btn.configure(state="disabled")
        self.heading.configure(text=f'Hasil untuk "{q}"')
        self.sub.configure(text="mencari…")

        from fg import site

        def work() -> None:
            try:
                hits = site.search(q, limit=60)
            except Exception as exc:
                self.events.put(("error", f"Pencarian gagal: {exc}"))
                return
            self.events.put(("search", hits))

        threading.Thread(target=work, daemon=True).start()

    def show_shelf(self) -> None:
        self.search_var.set("")
        self.back_btn.configure(state="disabled")
        self._search_entry.focus_set()
        self.load_shelf()

    def _pick(self, slug: str, go: bool = False) -> None:
        hit = next((h for h in self.grid.hits if h["slug"] == slug), None)
        if hit is not None:
            self.on_open(hit)

    # ------------------------------------------------------------------ #
    # results from workers
    # ------------------------------------------------------------------ #
    def drain(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "shelf":
                    games, cached = payload
                    self._busy = False
                    self.refresh_btn.configure(state="normal")
                    self.grid.set_hits(games)
                    self.sub.configure(
                        text=f"{len(games)} game" + (" · cache" if cached else "")
                    )
                elif kind == "shelf_failed":
                    self._busy = False
                    self.refresh_btn.configure(state="normal")
                    self.sub.configure(text=f"gagal memuat katalog: {payload}")
                    print(f"shelf: {payload!r}", file=sys.stderr)
                elif kind == "search":
                    self._busy = False
                    self.search_btn.configure(state="normal")
                    self.grid.set_hits(payload)
                    self.sub.configure(text=f"{len(payload)} hasil")
                    self.back_btn.configure(state="normal")
                    self._showing_search = True
                elif kind == "error":
                    self._busy = False
                    self.search_btn.configure(state="normal")
                    self.refresh_btn.configure(state="normal")
                    self.sub.configure(text=str(payload))
        except queue.Empty:
            pass
