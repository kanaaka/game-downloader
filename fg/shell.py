"""Launcher shell: sidebar (Home / Downloads) plus the two pages.

The old window was a single scrolling column: search on top, one download's
progress at the bottom, one destination. That shape cannot show a shelf, a
game page, or more than one running job, so the window becomes a launcher.

This module owns only the *chrome*: the sidebar, the page switch, and a
pluggable "Home" page. Download bookkeeping stays in `fg.engine`, which is
already multi-job; the Downloads page (phase 4) is where its list lands.

Threading: Tk is touched from the main thread only. Pages that do network
work post results onto `ui.events` (a queue this class drains every 120 ms),
exactly like the previous GUI did.
"""
from __future__ import annotations

import queue
import tkinter as tk
from tkinter import ttk
from typing import Callable

NAV = (
    ("home", "Home", "🏠"),
    ("downloads", "Downloads", "⬇"),
)


class Sidebar(ttk.Frame):
    """Left rail. Two items today; the shape is what matters for later pages."""

    def __init__(self, master, on_pick: Callable[[str], None]):
        super().__init__(master, style="Side.TFrame", width=176)
        self.pack_propagate(False)
        self.on_pick = on_pick
        self._buttons: dict[str, tk.Widget] = {}
        self._active: str | None = None

        brand = ttk.Frame(self, style="Side.TFrame")
        brand.pack(fill="x", padx=14, pady=(18, 22))
        ttk.Label(brand, text="Game", style="Brand.TLabel",
                  background="#16181d", foreground="#f3f4f6").pack(anchor="w")
        ttk.Label(brand, text="Downloader", style="Brand2.TLabel",
                  background="#16181d", foreground="#8b93a7").pack(anchor="w")

        for key, label, glyph in NAV:
            btn = tk.Label(
                self, text=f"  {glyph}   {label}", anchor="w", padx=12, pady=11,
                background="#16181d", foreground="#b9c0d0",
                font=("Cantarell", 11), cursor="hand2",
            )
            btn.pack(fill="x", padx=8, pady=1)
            btn.bind("<Button-1>", lambda _e, k=key: self.select(k))
            btn.bind("<Enter>", lambda _e, b=btn, k=key: self._hover(b, key, True))
            btn.bind("<Leave>", lambda _e, b=btn, k=key: self._hover(b, key, False))
            self._buttons[key] = btn

        # A job counter on the Downloads row: the whole point of a launcher is
        # that you can leave the page and still see work happening.
        self.count_lbl = ttk.Label(self, text="", anchor="e",
                                   background="#16181d", foreground="#7dd3fc",
                                   font=("Cantarell", 9, "bold"))
        self.count_lbl.pack(fill="x", padx=16, pady=(6, 0))

    def _hover(self, btn: tk.Widget, key: str, entering: bool) -> None:
        if key == self._active:
            return
        btn.configure(background="#1f2229" if entering else "#16181d")

    def select(self, key: str, *, notify: bool = True) -> None:
        """Paint the rail, and optionally tell the window which page to show.

        Painted separately from the navigation so a page that asks for itself
        cannot bounce back into the window's handler (that recursion was a
        hard crash on start-up).
        """
        for k, btn in self._buttons.items():
            if k == key:
                btn.configure(background="#262a33", foreground="#ffffff")
            else:
                btn.configure(background="#16181d", foreground="#b9c0d0")
        self._active = key
        if notify:
            self.on_pick(key)

    def set_active_jobs(self, n: int) -> None:
        self.count_lbl.configure(text=f"{n} aktif" if n else "")
