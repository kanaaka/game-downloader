"""The game page: what you see after clicking a cover.

One job per game, so this page answers exactly four questions before the user
commits: what is it, how big is it, how many parts, and which lane. Every number
comes from the site page itself (`fg.site.load_game`); nothing is estimated,
because a wrong size is worse than no size — the disk-space check and the
progress bar both depend on it.

Downloads start through a callback owned by the window, so this page never
touches the engine or the filesystem directly.
"""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable

import hashlib
import math
import os

from fg import config, site


def gb(n_bytes: int) -> str:
    return config.human(float(n_bytes)) if n_bytes else "—"


NAME_MAX = 255          # bytes in one path component on ext4/xfs/NTFS


def _truncate_bytes(text: str, limit: int) -> str:
    """Cut `text` to at most `limit` UTF-8 bytes without splitting a character."""
    if limit <= 0:
        return ""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", "ignore").strip(" .-_")


def _inside(root: str, path: str) -> bool:
    """True when `path`, resolved, is strictly inside `root`."""
    try:
        root_real = os.path.realpath(os.path.abspath(root))
        path_real = os.path.realpath(os.path.abspath(path))
        # `commonpath` raises ValueError on Windows when the two paths sit on
        # different drives; that is an escape, not a crash.
        return path_real != root_real and os.path.commonpath(
            [root_real, path_real]
        ) == root_real
    except (OSError, ValueError):
        return False


def folder_for(game) -> str:
    """A filesystem-safe folder name for one game, unique to its slug.

    Three things must hold, and all three were broken before:
    - it can never escape the chosen destination (a title of ".." used to
      produce "<dest>/..");
    - two different games can never share a folder, because two part sets with
      the same part names would overwrite each other;
    - the name stays recognisable, since it is the folder the user browses.
    The slug suffix guarantees uniqueness; the cleaned title keeps it readable.
    """
    raw_slug = (getattr(game, "slug", "") or "").strip().lower()
    slug = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in raw_slug)
    slug = slug.strip("-_") or "game"
    title = (getattr(game, "title", "") or "").strip()
    keep = []
    for ch in title.split(" - v")[0]:
        if ch.isalnum() or ch in " -_":
            keep.append(ch)
        elif ch in ".()[],:":
            continue          # silent: these read as noise in a folder name
        else:
            keep.append(" ")
    cleaned = " ".join("".join(keep).split()).strip(" .-_")

    # Limits are in BYTES, not characters: a 70-character CJK or emoji title is
    # ~285 bytes and makedirs fails with ENAMETOOLONG. Budget for it, and hash
    # the *raw* slug so two slugs that sanitise to the same text stay distinct.
    tag = hashlib.sha1(raw_slug.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    suffix = f" [{_truncate_bytes(slug, 40)}-{tag}]"
    room = NAME_MAX - len(suffix.encode("utf-8"))
    cleaned = _truncate_bytes(cleaned, room) or "game"
    return f"{cleaned}{suffix}"


def size_bytes(text: str) -> int:
    """`site.parse_game` reports "29.8GB"; the engine wants bytes."""
    if not text:
        return 0
    t = text.strip().replace(" ", "").upper()
    for unit, mult in (("TB", 1024 ** 4), ("GB", 1024 ** 3),
                       ("MB", 1024 ** 2), ("KB", 1024)):
        if t.endswith(unit):
            try:
                n = float(t[: -len(unit)])
            except ValueError:
                return 0
            # "NaN"/"INF"/"1e400" all parse as floats; converting them
            # overflows or produces a negative size that would let a
            # disk-space check pass backwards.
            if not math.isfinite(n) or n <= 0:
                return 0
            return int(n * mult)
    return 0


class GamePage(ttk.Frame):
    """Detail view for one game. Reused for every slug, so it never leaks widgets."""

    def __init__(self, master, *, session, on_back: Callable[[], None],
                 on_download: Callable[[dict], None]):
        super().__init__(master)
        self.session = session
        self.on_back = on_back
        self.on_download = on_download
        self.events: queue.Queue = queue.Queue()
        self._slug: str | None = None
        self._seq = 0
        self.game = None
        self._hit: dict = {}
        self._lane = tk.StringVar(value="fast")
        self._dest = tk.StringVar()

        head = ttk.Frame(self)
        head.pack(fill="x", padx=18, pady=(14, 4))
        ttk.Button(head, text="‹  Kembali", width=12,
                   command=self.on_back).pack(side="left")
        self.badge = ttk.Label(head, text="", style="Meta.TLabel")
        self.badge.pack(side="right")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=18, pady=(6, 14))

        left = ttk.Frame(body)
        left.pack(side="left", anchor="n")
        self.cover = tk.Canvas(left, width=240, height=320, highlightthickness=0,
                               bd=0, background="#252932")
        self.cover.pack()
        self._cover_img = None

        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True, padx=(18, 0))

        self.title_lbl = ttk.Label(right, text="", style="H1.TLabel",
                                   wraplength=620, justify="left")
        self.title_lbl.pack(anchor="w")
        self.status_lbl = ttk.Label(right, text="memuat…", style="Meta.TLabel")
        self.status_lbl.pack(anchor="w", pady=(2, 10))

        facts = ttk.Frame(right)
        facts.pack(fill="x", pady=(0, 12))
        self.f_size = self._fact(facts, "Ukuran repack", "—", 0)
        self.f_parts = self._fact(facts, "Jumlah part", "—", 1)
        self.f_lane = self._fact(facts, "Jalur tersedia", "—", 2)

        ttk.Label(right, text="Tujuan unduhan", style="Meta.TLabel").pack(anchor="w")
        drow = ttk.Frame(right)
        drow.pack(fill="x", pady=(2, 10))
        self.dest_combo = ttk.Combobox(drow, textvariable=self._dest, values=[])
        self.dest_combo.pack(side="left", fill="x", expand=True)
        ttk.Button(drow, text="Pilih…", width=8,
                   command=self._pick_dir).pack(side="left", padx=(8, 0))

        lrow = ttk.Frame(right)
        lrow.pack(fill="x", pady=(0, 12))
        ttk.Label(lrow, text="Jalur", style="Meta.TLabel").pack(anchor="w")
        lanes = ttk.Frame(lrow)
        lanes.pack(anchor="w", pady=(2, 0))
        self.rb_fast = ttk.Radiobutton(lanes, text="FuckingFast (HTTP)",
                                       value="fast", variable=self._lane,
                                       command=self._sync_buttons)
        self.rb_fast.pack(side="left")
        self.rb_tor = ttk.Radiobutton(lanes, text="Torrent",
                                      value="torrent", variable=self._lane,
                                      command=self._sync_buttons)
        self.rb_tor.pack(side="left", padx=(16, 0))

        actions = ttk.Frame(right)
        actions.pack(fill="x", pady=(4, 0))
        self.go = ttk.Button(actions, text="Unduh", style="Go.TButton", width=16,
                             command=self._download, state="disabled")
        self.go.pack(side="left")
        self.hint = ttk.Label(actions, text="", style="Meta.TLabel")
        self.hint.pack(side="left", padx=(12, 0))

        self._dest.set(config.load().get("download_dir", ""))

    def _fact(self, parent, label: str, value: str, col: int) -> ttk.Label:
        cell = ttk.Frame(parent)
        cell.grid(row=0, column=col, sticky="w", padx=(0, 34))
        ttk.Label(cell, text=label, style="Meta.TLabel").pack(anchor="w")
        val = ttk.Label(cell, text=value, font=("Cantarell", 12, "bold"))
        val.pack(anchor="w")
        return val

    # ------------------------------------------------------------------ #
    # data
    # ------------------------------------------------------------------ #
    def open(self, hit: dict) -> None:
        """Show a placeholder immediately, then fill it when the page loads."""
        self._hit = dict(hit)
        self._slug = hit.get("slug")
        self._seq += 1
        seq = self._seq
        self.game = None
        self.title_lbl.configure(text=hit.get("title") or hit.get("slug", ""))
        self.status_lbl.configure(text="memuat detail…")
        self.f_size.configure(text="—")
        self.f_parts.configure(text="—")
        self.f_lane.configure(text="—")
        self.badge.configure(text="")
        self.go.configure(state="disabled")
        self.hint.configure(text="")
        self._draw_cover(hit.get("cover") or "")

        slug = self._slug

        def work() -> None:
            try:
                game = site.load_game(slug, self.session)
            except Exception as exc:
                self.events.put((seq, "error", f"Gagal memuat halaman game: {exc}"))
                return
            self.events.put((seq, "game", game))
            # The shelf card and the game page share a poster, but a search hit
            # may arrive without one. `load_game` already fetched the page, so
            # reading its og:image costs nothing extra.
            if not self._hit.get("cover"):
                try:
                    html_text = site._get(f"{site.BASE}/{slug}/", self.session)
                    url = site.cover_url_from_html(html_text) or ""
                except Exception:
                    url = ""
                if url:
                    self.events.put((seq, "cover_url", url))

        threading.Thread(target=work, daemon=True).start()

    def resolve_paste_urls(self) -> None:
        """Expand PrivateBin mirror pages into real part urls.

        Some repacks list no direct FuckingFast link: the page carries a
        paste.fitgirl-repacks.site url instead, and without resolving it the
        game looks undownloadable even though every part exists.
        """
        game = self.game
        if game is None or game.parts or not game.paste_urls:
            return
        seq = self._seq
        pastes = list(game.paste_urls)
        self.status_lbl.configure(text="membuka halaman mirror…")

        def work() -> None:
            parts: list[str] = []
            for url in pastes:
                try:
                    parts.extend(site.resolve_paste(url, self.session))
                except Exception:
                    continue
            self.events.put((seq, "parts", parts))

        threading.Thread(target=work, daemon=True).start()

    def drain(self) -> None:
        try:
            while True:
                seq, kind, payload = self.events.get_nowait()
                if seq != self._seq:
                    continue          # a newer game was opened meanwhile
                if kind == "error":
                    self.status_lbl.configure(text=str(payload))
                    self.go.configure(state="disabled")
                elif kind == "game":
                    self._apply(payload)
                elif kind == "cover":
                    self._apply_cover(payload)
                elif kind == "cover_url":
                    self._draw_cover(payload)
                elif kind == "parts":
                    if self.game is not None:
                        if payload:
                            self.game.parts = list(payload)
                            self._apply(self.game)
                        else:
                            self.status_lbl.configure(
                                text="halaman mirror tidak memuat tautan part"
                            )
                            self.hint.configure(
                                text="coba jalur Torrent bila tersedia"
                            )
        except queue.Empty:
            pass

    def _apply(self, game: site.Game) -> None:
        self.game = game
        self.title_lbl.configure(text=game.title or self._slug)
        n_fast = len(game.parts)
        n_tor = len(game.magnets)
        self.f_size.configure(text=game.repack_size or "tidak disebut")
        self.f_parts.configure(
            text=f"{n_fast} part" if n_fast else "—"
        )
        avail = []
        if n_fast:
            avail.append("FuckingFast")
        if n_tor:
            avail.append("Torrent")
        self.f_lane.configure(text=", ".join(avail) if avail else "tidak ada")
        self.rb_fast.configure(state=("normal" if n_fast else "disabled"))
        self.rb_tor.configure(state=("normal" if n_tor else "disabled"))
        if not n_fast and n_tor:
            self._lane.set("torrent")
        elif n_fast and not n_tor:
            self._lane.set("fast")

        notes = []
        if game.date:
            notes.append(game.date)
        if not n_fast and not n_tor:
            notes.append("halaman ini tidak memuat tautan unduhan")
        self.status_lbl.configure(text=" · ".join(notes) if notes else "siap")
        self.badge.configure(text=self._slug or "")
        self._sync_buttons()
        if not n_fast and game.paste_urls:
            self.resolve_paste_urls()
        else:
            self.go.configure(state=("normal" if self._can_start() else "disabled"))

    def _can_start(self) -> bool:
        game = self.game
        if game is None:
            return False
        has = bool(game.parts) if self._lane.get() == "fast" else bool(game.magnets)
        return has

    def _sync_buttons(self) -> None:
        game = self.game
        if game is None:
            self.go.configure(state="disabled")
            return
        lane = self._lane.get()
        has = bool(game.parts) if lane == "fast" else bool(game.magnets)
        self.go.configure(state=("normal" if has else "disabled"))
        if not has:
            self.hint.configure(text=f"jalur {lane} tidak tersedia untuk game ini")
        elif not self._dest.get().strip():
            self.hint.configure(text="pilih folder tujuan dulu")
        else:
            self.hint.configure(text="")

    def set_targets(self, mounts: list[str]) -> None:
        """Offer the same destinations the old window did (home + mounted volumes)."""
        self.dest_combo.configure(values=mounts)

    def _pick_dir(self) -> None:
        from tkinter import filedialog

        chosen = filedialog.askdirectory(initialdir=self._dest.get() or None)
        if chosen:
            self._dest.set(chosen)
            self._sync_buttons()

    def _download(self) -> None:
        game = self.game
        if game is None:
            return
        lane = self._lane.get()
        dest_root = self._dest.get().strip()
        if not dest_root:
            self.hint.configure(text="pilih folder tujuan dulu")
            return
        dest = os.path.join(os.path.abspath(dest_root), folder_for(game))
        if not _inside(dest_root, dest):
            # Belt and braces: `folder_for` cannot produce a separator, but the
            # destination is where every byte lands, so verify containment on
            # the resolved path instead of trusting the name.
            self.hint.configure(text="folder tujuan tidak sah")
            return
        self.on_download({
            "slug": game.slug,
            "title": game.title,
            "lane": lane,
            "dest": dest,
            "size": size_bytes(game.repack_size),
            "parts": list(game.parts),
            "magnets": list(game.magnets),
            "parts_expected": len(game.parts),
        })

    # ------------------------------------------------------------------ #
    # cover
    # ------------------------------------------------------------------ #
    def _draw_cover(self, url: str) -> None:
        self.cover.delete("all")
        self.cover.create_text(120, 160, text="memuat cover…", fill="#8b93a7",
                               font=("Cantarell", 9))
        if not url:
            return
        seq = self._seq

        def work() -> None:
            from fg.grid import fetch_thumb

            path = fetch_thumb(url, self.session)
            self.events.put((seq, "cover", path))

        threading.Thread(target=work, daemon=True).start()

    def _apply_cover(self, path: str | None) -> None:
        if not path:
            self.cover.delete("all")
            self.cover.create_text(120, 160, text="tanpa cover", fill="#8b93a7",
                                   font=("Cantarell", 9))
            return
        try:
            from PIL import Image, ImageTk

            im = Image.open(path).convert("RGB")
            # Fill the poster box without distorting the art.
            im = im.resize((240, 320), Image.LANCZOS)
            self._cover_img = ImageTk.PhotoImage(im)
        except Exception:
            return
        self.cover.delete("all")
        self.cover.create_image(0, 0, anchor="nw", image=self._cover_img)
