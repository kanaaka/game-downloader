"""Grid result view — cover-art tiles, Steam/Epic style.

The list view stays the default: it is instant and needs no network beyond
the search itself. The grid exists because a title like "Life is Strange:
Double Exposure" is ambiguous next to "...Remastered", and a cover settles it
in one glance.

Cost is kept down by resolving every cover in a single REST call (see
site.covers_for) and by decoding each image once, off the Tk thread.
"""
from __future__ import annotations

import os
import queue
import sys
import re
import threading
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk  # Pillow: Tk 8.6 cannot read JPEG natively

TILE_W = 150
TILE_H = 200          # covers are 376x500 / 375x500, so 3:4 fits naturally
PAD = 10
LABEL_LINES = 2


def _cache_dir() -> str:
    base = os.path.join(os.path.expanduser("~"), ".cache", "game-downloader", "covers")
    os.makedirs(base, exist_ok=True)
    return base


def thumb_path(url: str) -> str:
    """Local cache path for a cover URL (thumbnails are immutable)."""
    import hashlib

    name = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    return os.path.join(_cache_dir(), f"{name}_{TILE_W}x{TILE_H}.png")


def _candidates(url: str) -> list[str]:
    """Same image, ordered by how reliably this host can actually fetch it.

    The cover lives on imageban.ru, which refuses this machine outright: the
    raw URL gives "Connection reset by peer" or an HTML anti-bot page
    (verified 2026-12-03, 23964 bytes starting with `<!DO`). FitGirl already
    proxies its thumbnails through Jetpack (`i0.wp.com`), which answers 200
    with a properly sized WebP, so try that first and keep the original as
    a fallback.
    """
    out: list[str] = []
    m = re.match(r"^(?:https?:)?//([^/]+)/(.*)$", url)
    if m and not m.group(1).startswith("i0.wp.com"):
        host, path = m.group(1), m.group(2)
        out.append(f"https://i0.wp.com/{host}/{path}?resize={TILE_W * 2},{TILE_H * 2}")
        out.append(f"https://i0.wp.com/{host}/{path}")
    out.append(url)
    return out


def _fetch_bytes(url: str, session=None) -> bytes | None:
    """Fetch one URL and reject HTML pretending to be an image."""
    headers = {"Referer": "https://fitgirl-repacks.site/"}
    try:
        if session is not None:
            r = session.get(url, timeout=30, headers=headers)
            data = r.content
        else:
            from curl_cffi import requests as cr

            data = cr.get(url, impersonate="chrome", timeout=30,
                          headers=headers).content
    except Exception:
        return None
    if not data or data[:1] == b"<":  # HTML error/anti-bot page
        return None
    return data


def fetch_thumb(url: str, session=None) -> str | None:
    """Download, resize and PNG-encode one cover. Returns the cached path.

    Done on a worker thread: PIL decoding of a 376x500 JPEG is fast but not
    free, and the Tk main loop must never wait on it.
    """
    path = thumb_path(url)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    data = None
    for cand in _candidates(url):
        data = _fetch_bytes(cand, session)
        if data:
            break
    if not data:
        return None
    # Unique temp name per call. Two threads cover the same slug whenever a
    # search is retyped or the view is toggled mid-flight; with a shared
    # "<path>.part" the loser of the race hit os.replace on an already
    # renamed file, raised, and returned None even though the cover was
    # written. Measured: 4 of 8 concurrent callers returned None.
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    try:
        from io import BytesIO

        im = Image.open(BytesIO(data)).convert("RGB")
        im = im.resize((TILE_W, TILE_H), Image.LANCZOS)
        im.save(tmp, format="PNG", optimize=True)
        os.replace(tmp, path)
        return path
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return None


class CoverGrid(ttk.Frame):
    """Scrollable canvas of clickable cover tiles."""

    def __init__(self, master, on_pick, session=None):
        super().__init__(master)
        self.on_pick = on_pick
        self.session = session
        self.hits: list[dict] = []
        self._thumbs: dict[str, ImageTk.PhotoImage] = {}
        self._no_cover: set[str] = set()
        self._failed: set[str] = set()
        self._tiles: list[tuple[tk.Widget, dict]] = []
        self._selected_slug: str | None = None
        self._results_q: queue.Queue = queue.Queue()
        self._gen = 0
        self._live_slugs: set[str] = set()

        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0)
        self.vs = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vs.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vs.pack(side="right", fill="y")

        self.inner = tk.Frame(self.canvas)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)
        self._cols = 0
        self._drain()

    # ---- geometry ---------------------------------------------------- #
    def _on_inner(self, _e=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, ev) -> None:
        # Content width follows the canvas so tiles reflow at any window size.
        self.canvas.itemconfigure(self._win, width=ev.width)
        cols = max(1, ev.width // (TILE_W + PAD * 2))
        if cols != self._cols:
            self._cols = cols
            self._relayout()

    def _bind_wheel(self, _e=None) -> None:
        self.canvas.bind_all("<Button-4>", self._wheel)
        self.canvas.bind_all("<Button-5>", self._wheel)
        self.canvas.bind_all("<MouseWheel>", self._wheel)

    def _unbind_wheel(self, _e=None) -> None:
        for seq in ("<Button-4>", "<Button-5>", "<MouseWheel>"):
            self.canvas.unbind_all(seq)

    def _wheel(self, ev) -> None:
        delta = 0
        if getattr(ev, "num", None) == 4:
            delta = -1
        elif getattr(ev, "num", None) == 5:
            delta = 1
        elif getattr(ev, "delta", 0):
            delta = -1 if ev.delta > 0 else 1
        if delta:
            self.canvas.yview_scroll(delta, "units")

    # ---- data -------------------------------------------------------- #
    def set_hits(self, hits: list[dict]) -> None:
        self.hits = hits
        self._gen += 1
        self._live_slugs = {h["slug"] for h in hits}
        self._selected_slug = None
        self._no_cover = set()
        self._failed = set()
        self.canvas.yview_moveto(0)
        self._relayout()
        self._start_covers(self._gen, hits)

    def _start_covers(self, gen: int, hits: list[dict]) -> None:
        """Resolve every cover in one REST call, then decode on threads."""
        if not hits:
            return

        def work() -> None:
            from fg import site

            # The popular shelf already ships its cover urls in one fetch, so
            # only the games that arrived without one need the REST lookup.
            urls: dict[str, str | None] = {
                h["slug"]: h["cover"] for h in hits if h.get("cover")
            }
            missing = [h["slug"] for h in hits if not h.get("cover")]
            if missing:
                try:
                    urls.update(site.covers_for(missing, self.session))
                except Exception:
                    # A whole-batch failure is NOT "this game has no cover".
                    pass
            for h in hits:
                url = urls.get(h["slug"])
                if not url:
                    # "none" = the page really has no art; "failed" = we could
                    # not find out. Conflating them told users a network
                    # problem was a missing cover (found by all 3 auditors).
                    state = "none" if h["slug"] in urls else "failed"
                    self._results_q.put((gen, h["slug"], state))
                    continue
                path = fetch_thumb(url, self.session)
                self._results_q.put((gen, h["slug"], path or "failed"))

        threading.Thread(target=work, daemon=True).start()

    def _drain(self) -> None:
        try:
            while True:
                gen, slug, state = self._results_q.get_nowait()
                if gen != self._gen:
                    continue
                if slug not in self._live_slugs:
                    # A cover that arrived for the previous shelf must not be
                    # painted onto a tile that no longer exists. Its thumbnail
                    # is still kept on disk, so the current shelf gets a cache
                    # hit when it asks for the same slug.
                    continue
                if state == "none":
                    self._no_cover.add(slug)
                    self._mark_no_cover(slug)
                elif state == "failed":
                    self._failed.add(slug)
                    self._mark_failed(slug)
                else:
                    self._apply_cover(slug, state)
        except queue.Empty:
            pass
        except Exception as exc:  # noqa: BLE001 - the pump must survive
            # Anything raised in the body skipped the `after()` below and the
            # cover queue stopped draining for the rest of the session.
            print(f"grid: {exc!r}", file=sys.stderr)
        self.after(120, self._drain)

    def _mark_no_cover(self, slug: str) -> None:
        """Say so plainly when the page really has no cover art.

        Without this the tile said "memuat…" forever, which reads like a
        network failure. Trailers and a few old posts genuinely ship no
        image (verified: grand-theft-auto-vi-trailer-1/2 have zero <img>
        and no og:image).
        """
        self._set_tile_note(slug, "tanpa cover")

    def _mark_failed(self, slug: str) -> None:
        """Network/CDN failure — must not look like "this game has no art"."""
        self._set_tile_note(slug, "gagal muat")

    def _set_tile_note(self, slug: str, text: str) -> None:
        tile = getattr(self, "_tile_widgets", {}).get(slug)
        if tile is None or not tile.winfo_exists():
            return
        lbl = getattr(tile, "_img_label", None)
        if lbl is not None and lbl.winfo_exists():
            lbl.configure(text=text, image="")

    def _apply_cover(self, slug: str, path: str) -> None:
        try:
            # Close the file: PIL otherwise leans on the garbage collector,
            # and a long grid scan can hold hundreds of descriptors.
            with Image.open(path) as pil_im:
                img = ImageTk.PhotoImage(pil_im)
        except Exception:
            return
        self._thumbs[slug] = img
        tile = getattr(self, "_tile_widgets", {}).get(slug)
        if tile is not None and tile.winfo_exists():
            lbl = getattr(tile, "_img_label", None)
            if lbl is not None and lbl.winfo_exists():
                lbl.configure(image=img, text="")

    # ---- layout ------------------------------------------------------ #
    def _relayout(self) -> None:
        for w in self.inner.winfo_children():
            w.destroy()
        self._tile_widgets: dict[str, tk.Widget] = {}
        self._tiles = []
        if not self.hits:
            tk.Label(self.inner, text="Belum ada hasil.", fg="#888").grid(
                row=0, column=0, padx=PAD, pady=PAD
            )
            return
        cols = max(1, self._cols or 1)
        # Every column must be the same, fixed width. With only sticky="n" Tk
        # sizes a column to the widest child, and a long caption made one
        # tile 1208px wide — the other tiles were then pushed to x=1764,
        # x=2991, entirely off-screen. Pin the column instead of trusting
        # the geometry manager.
        col_w = TILE_W + 4
        # Reset columns that no longer exist, or a 6→2 column shrink kept
        # 154px minsizes on columns 2..5 and inner stayed 964px wide.
        for c in range(getattr(self, "_cols_pinned", 0)):
            self.inner.grid_columnconfigure(c, minsize=0, weight=0)
        self._cols_pinned = cols
        for c in range(cols):
            self.inner.grid_columnconfigure(c, minsize=col_w, weight=0)
        for i, h in enumerate(self.hits):
            tile = self._make_tile(h)
            tile.grid(row=i // cols, column=i % cols, padx=PAD, pady=PAD,
                      sticky="n")
            self._tile_widgets[h["slug"]] = tile
            self._tiles.append((tile, h))
        # Rebuilds lose the highlight; restore it so the chosen game does not
        # silently look unselected after a resize.
        if self._selected_slug:
            self.select(self._selected_slug)

    def _make_tile(self, hit: dict) -> tk.Widget:
        slug = hit["slug"]
        box = tk.Frame(self.inner, bd=1, relief="solid", highlightthickness=0,
                       bg="#2b2b2b", cursor="hand2", width=TILE_W + 4,
                       height=TILE_H + 44)
        box.grid_propagate(False)
        box.pack_propagate(False)

        img = self._thumbs.get(slug)
        if img:
            note = ""
        elif slug in self._no_cover:
            note = "tanpa cover"
        elif slug in self._failed:
            note = "gagal muat"
        else:
            note = "memuat…"
        lbl = tk.Label(
            box,
            text=note,
            image=img if img else "",
            width=TILE_W,
            height=TILE_H,
            bg="#1e1e1e",
            fg="#999",
            bd=0,
            cursor="hand2",
        )
        lbl.place(x=2, y=2, width=TILE_W, height=TILE_H)
        box._img_label = lbl  # type: ignore[attr-defined]

        title = hit["title"]
        if len(title) > 40:
            title = title[:38].rstrip() + "…"
        cap = tk.Label(
            box,
            text=title,
            wraplength=TILE_W - 6,
            justify="center",
            bg="#2b2b2b",
            fg="#ddd",
            font=("Cantarell", 9),
            cursor="hand2",
            anchor="n",
        )
        cap.place(x=2, y=TILE_H + 6, width=TILE_W)

        for w in (box, lbl, cap):
            w.bind("<Button-1>", lambda _e, s=slug: self._pick(s))
            w.bind("<Double-1>", lambda _e, s=slug: self._pick(s, go=True))
        return box

    def _pick(self, slug: str, go: bool = False) -> None:
        self.select(slug)
        if self.on_pick:
            self.on_pick(slug, go)

    def select(self, slug: str) -> None:
        """Highlight without firing on_pick (keeps the list view in sync)."""
        self._selected_slug = slug
        for tile, h in self._tiles:
            if not tile.winfo_exists():
                continue
            chosen = h["slug"] == slug
            bg = "#3d6ea8" if chosen else "#2b2b2b"
            try:
                tile.configure(bg=bg, bd=2 if chosen else 1)
                for child in tile.winfo_children():
                    child.configure(bg=bg)
            except tk.TclError:
                pass
