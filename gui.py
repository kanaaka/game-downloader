#!/usr/bin/env python3
"""Game Downloader — tkinter GUI.

Single window: search box, result list, destination picker, lane switch,
download button, and a live per-part progress area.

Threading model: all network work happens on worker threads that post
messages into a queue.Queue; the Tk main loop drains it every 120 ms via
after(), so the UI never blocks and Tk is only ever touched from the main
thread.
"""
from __future__ import annotations

import os
import queue
import sys
import subprocess
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from fg import config, fast, partselect, site, state as fgstate, torrent
from fg import engine as enginemod
from fg.grid import CoverGrid
from fg.detail import GamePage
from fg.home import HomePage
from fg.shell import Sidebar


# --------------------------------------------------------------------------- #
# events passed from workers to the UI
# --------------------------------------------------------------------------- #
@dataclass
class Ev:
    kind: str                      # 'search' | 'detail' | 'log' | 'part' | 'done' | 'error'
    payload: object = None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def size_str(n: int) -> str:
    return config.human(float(n)) if n else "—"


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Game Downloader")
        self.geometry("1040x720")
        self.minsize(900, 600)

        self.cfg = config.load()
        self.q: queue.Queue[Ev] = queue.Queue()
        self.session = fast.make_session()
        self._acting: set[tuple[str, str]] = set()
        self._closing = False
        self._shutdown_done = threading.Event()
        self.stop_event = threading.Event()

        self.results: list[dict] = []
        self.iid_to_idx: dict[str, int] = {}
        self._auto_load_job: str | None = None
        self._loaded_slug: str | None = None
        self._loading_slug: str | None = None
        self.game: site.Game | None = None
        self.parts: dict[tuple[str, str], fast.Progress] = {}
        self.worker: threading.Thread | None = None
        self.search_seq = 0
        # Download state for the folder currently in use: totals, resume points.
        self._state: dict = {}
        self._state_dest: str | None = None
        # Serialises the read-modify-write of self._state and the save to disk.
        # Without it, four parallel workers interleave: one snapshots the dict
        # mid-update while another has already replaced it, and the last writer
        # wins with stale data — silently losing a part's recorded total.
        # A threading.Lock, not the queue_lock below: that one only guards the
        # pending-list/finished counter.
        self._state_lock = threading.Lock()
        self._running = False
        self._torrent_job: torrent.TorrentJob | None = None

        self._build_style()
        # Launcher shell replaces the old single column: the legacy widgets
        # (single-download progress, log) move to the Downloads page.
        self._build_shell()
        self._shell_ready = True
        self._drain_after = self.after(120, self._drain)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- styling ---------------- #
    def _build_style(self) -> None:
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure(".", font=("Cantarell", 10))
        st.configure("Title.TLabel", font=("Cantarell", 15, "bold"))
        st.configure("Meta.TLabel", foreground="#666")
        st.configure("H1.TLabel", font=("Cantarell", 16, "bold"))
        st.configure("Brand.TLabel", font=("Cantarell", 15, "bold"))
        st.configure("Brand2.TLabel", font=("Cantarell", 10))
        st.configure("Side.TFrame", background="#16181d")
        st.configure("Go.TButton", font=("Cantarell", 11, "bold"))
        st.configure("Treeview", rowheight=26)

    # ---------------- layout ---------------- #
    def _build_shell(self) -> None:
        """Launcher chrome: sidebar + page stack.
        Also the single place that kicks off the Home shelf's first load.

        The old single column could only show one download. The pages own
        their own widgets; this method only decides which one is visible.
        """
        root = ttk.Frame(self)
        root.pack(fill="both", expand=True)
        self.sidebar = Sidebar(root, on_pick=self._show_page)
        self.sidebar.pack(side="left", fill="y")
        self.pages = ttk.Frame(root)
        self.pages.pack(side="left", fill="both", expand=True)
        self.home_page = HomePage(
            self.pages, cfg=self.cfg, session=self.session, on_open=self._open_game,
        )
        # Built on first visit (`_ensure_downloads`): the page costs nothing
        # until someone asks for it.
        self.detail_page = GamePage(
            self.pages, session=self.session, on_back=self._page_back,
            on_download=self._start_from_detail,
        )
        self.detail_page.set_targets(config.writable_mounts())
        self.downloads_page: ttk.Frame | None = None
        self._page = ""
        self._show_detail = False
        self._show_page("home")
        # Loaded here, not in HomePage.__init__: a page must not start network
        # work while it is still being constructed (Tk crashes if the window is
        # torn down mid-construction).
        self.home_page.load_shelf()
        # One engine for every job. Jobs survive restarts because the registry
        # lives in <config>/jobs.json, not in this window.
        self.engine = enginemod.Engine(
            str(config.CONFIG_DIR), on_event=self._on_engine_event,
        )
        # Legacy widgets still referenced by download helpers exist only once
        # the Downloads page is built (phase 4); mark them absent on purpose so
        # helpers can no-op instead of touching a missing attribute.
        self.bars_holder = None
        self.bars_canvas = None

    def _show_page(self, key: str) -> None:
        if key == self._page:
            self.sidebar.select(key, notify=False)
            return
        for page in (self.home_page, self.detail_page, self.downloads_page):
            if page is not None:
                page.pack_forget()
        # The engine keeps running while the user is elsewhere; keep the rail
        # honest on every page change instead of only at launch.
        try:
            self.sidebar.set_active_jobs(self.engine.active_count())
        except Exception:
            pass
        if key == "downloads":
            self._ensure_downloads()
            self._refresh_downloads()
        if key == "home" and self._show_detail:
            target: ttk.Frame | None = self.detail_page
        else:
            target = self.home_page if key == "home" else self.downloads_page
        if target is not None:
            target.pack(fill="both", expand=True)
        self._page = key
        self.sidebar.select(key, notify=False)

    def _ensure_downloads(self) -> None:
        """Build the Downloads page once, wired to engine calls only."""
        if self.downloads_page is not None:
            return
        from fg import downloads as downloadsmod

        actions = {
            "pause": self._job_pause,
            "resume": self._job_resume,
            "cancel": self._job_cancel,
            "remove": self._job_remove,
        }
        self.downloads_page = downloadsmod.DownloadsPage(self.pages, actions)

    def _refresh_downloads(self) -> None:
        page = self.downloads_page
        if page is None or not page.winfo_exists():
            return
        try:
            page.set_jobs(self.engine.all_jobs())
        except Exception as exc:  # noqa: BLE001 - a bad row must not stop the UI
            print(f"downloads: {exc!r}", file=sys.stderr)

    def _job_pause(self, job_id: str) -> bool:
        return self._run_action("pause", job_id)

    def _job_cancel(self, job_id: str) -> bool:
        return self._run_action("cancel", job_id)

    def _job_remove(self, job_id: str) -> bool:
        return self._run_action("remove", job_id)

    def _run_action(self, name: str, job_id: str) -> bool:
        """Run an engine action OFF the Tk thread.

        engine.pause() joins its workers (up to 12 s, 22 s for a torrent).
        Called straight from a button handler, the whole window froze — no
        repaint, no other button responsive — which also made it impossible to
        pause a second job while the first was winding down.
        """
        page = self.downloads_page
        # One action in flight per (job, action). Without this, an impatient
        # double click queued two pause() calls that each joined for 12 s.
        key = (name, job_id)
        if key in self._acting:
            return False
        self._acting.add(key)
        if page is not None and page.winfo_exists():
            page.hint.configure(text=f"{name}…")

        def work() -> None:
            ok = False
            try:
                ok = self._do_action(name, job_id)
            except Exception as exc:  # noqa: BLE001 - report through the log
                self.q.put(Ev("log", (job_id, f"{name} gagal: {exc}")))
            self.q.put(Ev("job", dict(self.engine.job(job_id) or {"id": job_id})))
            self.q.put(Ev("action_done", (name, job_id, ok)))

        def run() -> None:
            try:
                work()
            finally:
                self._acting.discard(key)
                self.q.put(Ev("action_done", (name, job_id, None)))

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - never leave the guard stuck
            self._acting.discard(key)
            self.q.put(Ev("log", (job_id,
                                  f"{name}: gagal memulai thread ({exc})")))
            return False
        return True

    def _do_action(self, name: str, job_id: str) -> bool:
        if name == "pause":
            # pause() returns False when no worker holds the job. A queued job
            # is still something the user meant to stop, so record the intent:
            # start() refuses a `cancelled` job, which is exactly "do not go".
            ok = self.engine.pause(job_id)
            job = self.engine.job(job_id) or {}
            if not ok and job.get("status") in ("queued", "running"):
                self.engine.cancel(job_id)
                ok = True
            return ok
        if name == "cancel":
            return self.engine.cancel(job_id)
        if name == "remove":
            # Never touch the page's part dict from here: this runs on a worker
            # thread while Tk iterates it in _draw_parts. The refresh that
            # follows in _handle_action_done is on the Tk thread and prunes it.
            return self.engine.remove(job_id)
        return False

    def _job_resume(self, job_id: str) -> bool:
        """Resume from the Downloads page, resolving links first.

        `_parts` and `_magnet` are stripped from jobs.json on purpose (they
        expire), so a job loaded after a restart has none and start() would
        fail with "link part belum dimuat". The site page is fetched again on
        a worker thread, never on the Tk thread.

        The in-flight guard is released on EVERY exit path. It used to be
        taken before the early returns, so resuming a job that still had its
        links in memory left the guard behind and every later click on Lanjut
        for that job was silently refused until the app restarted.
        """
        key = ("resume", job_id)
        if key in self._acting:
            return False
        job = self.engine.job(job_id)
        if job is None:
            return False
        if job.get("_parts"):
            # Nothing to resolve: start() is cheap enough for the Tk thread.
            return self.engine.resume(job_id)

        self._acting.add(key)
        self.log(f"memuat ulang link untuk {job.get('slug')}…")

        def run() -> None:
            try:
                self._resume_worker(job_id, dict(job))
            finally:
                self._acting.discard(key)
                self.q.put(Ev("action_done", ("resume", job_id, None)))

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - never leave the guard stuck
            self._acting.discard(key)
            self.q.put(Ev("log", (job_id, f"gagal memulai thread: {exc}")))
            return False
        return True

    def _resume_worker(self, job_id: str, job: dict) -> None:
        parts: list[str] = []
        magnet = None
        try:
            game = site.load_game(job["slug"], self.session)
            parts = list(getattr(game, "parts", []) or [])
            magnets = getattr(game, "magnets", []) or []
            magnet = magnets[0] if magnets else None
            # Mirror pages carry no fuckingfast links at all: the parts live
            # behind a PrivateBin paste. Without this, resume always failed
            # with "link part tidak ditemukan di halaman".
            if not parts:
                for paste_url in list(getattr(game, "paste_urls", []) or []):
                    try:
                        got = site.resolve_paste(paste_url, self.session)
                    except Exception as exc:  # noqa: BLE001 - try the next mirror
                        self.q.put(Ev("log", (job_id,
                                              f"paste gagal: {type(exc).__name__}")))
                        continue
                    if got:
                        parts.extend(got)
                        break
        except Exception as exc:  # noqa: BLE001 - report through the queue
            self.q.put(Ev("log", (job_id, f"gagal memuat link: {exc}")))
            # Do NOT publish a locally patched status: this thread does not own
            # the job, and `dict(job, status="error")` could repaint a job that
            # is already running or finished as failed.
            current = self.engine.job(job_id)
            if current is not None:
                self.q.put(Ev("job", dict(current)))
            return
        if not parts and job.get("lane") != "torrent":
            self.q.put(Ev("log", (job_id, "link part tidak ditemukan di halaman")))
            return
        try:
            self.engine.set_parts(job_id, parts, magnet)
            started = self.engine.resume(job_id, magnet=magnet)
        except Exception as exc:  # noqa: BLE001
            self.q.put(Ev("log", (job_id, f"gagal melanjutkan: {exc}")))
            return
        current = self.engine.job(job_id)
        if current is None:
            # Removed while the links were being fetched: say so instead of
            # reporting "sudah berjalan" for a job that no longer exists.
            self.q.put(Ev("log", (job_id, "unduhan sudah dihapus dari daftar")))
            return
        self.q.put(Ev("job", dict(current)))
        self.q.put(Ev("log", (job_id, "dilanjutkan" if started
                              else "sudah berjalan; tidak dimulai ulang")))

    def _open_game(self, hit: dict) -> None:
        """A cover click opens the game page; Home keeps its shelf underneath."""
        self._show_detail = True
        self.detail_page.open(hit)
        self._page = ""
        self._show_page("home")

    def _page_back(self) -> None:
        self._show_detail = False
        self._page = ""
        self._show_page("home")

    def _on_engine_event(self, kind: str, payload) -> None:
        """Engine callbacks arrive on worker threads: never touch Tk here."""
        try:
            self.q.put(Ev(kind, payload))
        except Exception:
            pass

    def _launch_job(self, spec: dict) -> None:
        """Create (or reuse) the job for a game and start it."""
        slug, lane = spec["slug"], spec["lane"]
        # Reuse the NEWEST matching job, not the first one found: an earlier
        # attempt in the same folder may still be sitting in the registry
        # (paused after a restart), and resuming that one would show the wrong
        # progress while the actual bytes belong to another job.
        job = None
        for existing in self.engine.all_jobs():
            if existing.get("slug") != slug or existing.get("lane") != lane:
                continue
            if existing.get("dest") != spec["dest"]:
                continue
            if existing.get("status") == "cancelled":
                continue
            if job is None or (existing.get("created") or 0) > (job.get("created") or 0):
                job = existing
        if job is not None and job.get("status") in ("running", "queued"):
            # A second click while this game is already fetching must not
            # register a second writer on the same part files.
            self.detail_page.hint.configure(text="unduhan ini sudah berjalan")
            self._show_detail = False
            self._page = ""
            self._show_page("downloads")
            return
        self.detail_page.go.configure(state="disabled")
        if job is None:
            job = self.engine.add(
                slug=slug, title=spec["title"], lane=lane, dest=spec["dest"],
                size=spec.get("size") or 0,
                parts_expected=spec.get("parts_expected") or 0,
            )
        # ALWAYS refresh the links: `_parts`/`_magnet` are stripped from
        # jobs.json, so a job loaded after a restart has none, and reusing it
        # without new links made resume fail with "link part belum dimuat".
        self.engine.set_parts(
            job["id"], list(spec.get("parts") or []),
            (spec.get("magnets") or [None])[0],
        )
        try:
            started = self.engine.start(job["id"], magnet=job.get("_magnet"))
        except Exception as exc:
            # The button was disabled before the attempt; leaving it disabled
            # stranded the page with no way to retry.
            self.detail_page.go.configure(state="normal")
            self.detail_page.hint.configure(text=f"gagal mulai: {exc}")
            self.log(f"gagal mulai {slug}: {exc!r}")
            return
        if not started:
            self.detail_page.go.configure(state="normal")
            self.detail_page.hint.configure(
                text=f"status: {job.get('status')} — tidak dimulai ulang"
            )
            self.log(f"tidak dimulai: {slug} ({job.get('status')})")
            return
        self.detail_page.hint.configure(text="unduhan dimulai")
        self._show_detail = False
        self._page = ""
        self.sidebar.set_active_jobs(self.engine.active_count())
        # Stay put: the job has just moved to Downloads, and jumping there
        # without being asked hides the page the user was reading.
        self._refresh_downloads()
        self._show_page("downloads")

    def _start_from_detail(self, spec: dict) -> None:
        """Hand a game to the engine. The Downloads page (phase 4) watches it."""
        self.detail_page.hint.configure(text="menyiapkan unduhan…")
        self.after(60, lambda: self._launch_job(spec))

    def _build_ui(self) -> None:
        pad = {"padx": 14, "pady": 6}

        head = ttk.Frame(self)
        head.pack(fill="x", **pad)
        ttk.Label(head, text="Game Downloader", style="Title.TLabel").pack(side="left")
        self.lane_badge = ttk.Label(head, text="", style="Meta.TLabel")
        self.lane_badge.pack(side="right")

        # search row
        srow = ttk.Frame(self)
        srow.pack(fill="x", **pad)
        self.search_var = tk.StringVar()
        ent = ttk.Entry(srow, textvariable=self.search_var, font=("Cantarell", 11))
        ent.pack(side="left", fill="x", expand=True)
        ent.bind("<Return>", lambda _e: self.do_search())
        self.search_btn = ttk.Button(srow, text="Cari", command=self.do_search, width=8)
        self.search_btn.pack(side="left", padx=(8, 0))
        self.grid_var = tk.BooleanVar(value=False)
        self.grid_chk = ttk.Checkbutton(
            srow, text="Grid + cover", variable=self.grid_var,
            command=self._toggle_view,
        )
        self.grid_chk.pack(side="left", padx=(8, 0))
        ent.focus_set()

        # manual URL row: some repacks never surface through the site's
        # search endpoint (verified: "Life is Strange" returned Hotel
        # Architect), so pasting the page URL is the reliable fallback.
        urow = ttk.Frame(self)
        urow.pack(fill="x", **pad)
        ttk.Label(urow, text="URL halaman:").pack(side="left")
        self.url_var = tk.StringVar()
        url_ent = ttk.Entry(urow, textvariable=self.url_var, font=("Cantarell", 10))
        url_ent.pack(side="left", fill="x", expand=True, padx=8)
        url_ent.bind("<Return>", lambda _e: self.do_load_url())
        self.url_btn = ttk.Button(urow, text="Muat URL", command=self.do_load_url,
                                  width=10)
        self.url_btn.pack(side="left")

        # results
        rframe = ttk.LabelFrame(self, text="Hasil")
        rframe.pack(fill="both", expand=True, **pad)
        self.rframe = rframe
        self._list_holder = ttk.Frame(rframe)
        cols = ("title", "date", "slug")
        self.tree = ttk.Treeview(self._list_holder, columns=cols, show="headings", height=7)
        for c, w, t in (("title", 520, "Judul"), ("date", 110, "Tanggal"), ("slug", 150, "Slug")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w", stretch=(c == "title"))
        vs = ttk.Scrollbar(self._list_holder, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _e: self.do_select())
        self.grid = CoverGrid(rframe, on_pick=self._grid_pick, session=self.session)
        self._list_holder.pack(fill="both", expand=True)

        # detail
        dbox = ttk.LabelFrame(self, text="Detail")
        dbox.pack(fill="x", **pad)
        self.title_lbl = ttk.Label(dbox, text="Belum ada game dipilih", font=("Cantarell", 11, "bold"))
        self.title_lbl.pack(anchor="w", padx=10, pady=(6, 0))
        self.meta_lbl = ttk.Label(dbox, text="", style="Meta.TLabel")
        self.meta_lbl.pack(anchor="w", padx=10, pady=(0, 8))

        # destination
        tbox = ttk.Frame(self)
        tbox.pack(fill="x", **pad)
        ttk.Label(tbox, text="Tujuan:").pack(side="left")
        self.dest_var = tk.StringVar(value=self.cfg["download_dir"])
        self.dest_combo = ttk.Combobox(tbox, textvariable=self.dest_var, values=self._mounts())
        self.dest_combo.pack(side="left", fill="x", expand=True, padx=8)
        self.dest_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_space())
        ttk.Button(tbox, text="Pilih…", command=self.pick_dir, width=8).pack(side="left")

        self.space_lbl = ttk.Label(self, text="", style="Meta.TLabel")
        self.space_lbl.pack(anchor="w", padx=14)

        # lane
        lbox = ttk.Frame(self)
        lbox.pack(fill="x", **pad)
        ttk.Label(lbox, text="Jalur:").pack(side="left", padx=(0, 10))
        self.lane_var = tk.StringVar(value=self.cfg["lane"])
        ttk.Radiobutton(lbox, text="FuckingFast", value="fast", variable=self.lane_var,
                        command=self._lane_changed).pack(side="left")
        ttk.Radiobutton(lbox, text="Torrent", value="torrent", variable=self.lane_var,
                        command=self._lane_changed).pack(side="left", padx=(12, 0))
        self.go_btn = ttk.Button(lbox, text="Unduh", style="Go.TButton",
                                 command=self.do_download, state="disabled")
        self.go_btn.pack(side="right")
        self.cancel_btn = ttk.Button(lbox, text="Batal", command=self.do_cancel,
                                     state="disabled", width=8)
        self.cancel_btn.pack(side="right", padx=(0, 8))
        self.pick_btn = ttk.Button(lbox, text="Pilih Part…", command=self.do_pick_parts,
                                   state="disabled", width=12)
        self.pick_btn.pack(side="right", padx=(0, 8))

        # progress
        pframe = ttk.LabelFrame(self, text="Unduhan")
        pframe.pack(fill="both", expand=True, **pad)
        self.bars: dict[str, dict] = {}
        # A plain Frame just clips: with 20+ parts (or a short window) the
        # lower rows were unreachable — no scrollbar existed at all. A canvas
        # holding the rows, with a scrollbar, keeps every part reachable.
        scroll_wrap = ttk.Frame(pframe)
        scroll_wrap.pack(fill="both", expand=True, padx=10, pady=(8, 0))
        self.bars_canvas = tk.Canvas(scroll_wrap, highlightthickness=0, bd=0,
                                     height=120)
        bars_vs = ttk.Scrollbar(scroll_wrap, orient="vertical",
                                command=self.bars_canvas.yview)
        self.bars_canvas.configure(yscrollcommand=bars_vs.set)
        bars_vs.pack(side="right", fill="y")
        self.bars_canvas.pack(side="left", fill="both", expand=True)
        self.bars_holder = ttk.Frame(self.bars_canvas)
        self._bars_window = self.bars_canvas.create_window(
            (0, 0), window=self.bars_holder, anchor="nw"
        )
        self.bars_holder.bind(
            "<Configure>",
            lambda e: self.bars_canvas.configure(
                scrollregion=self.bars_canvas.bbox("all")
            ),
        )
        self.bars_canvas.bind(
            "<Configure>",
            lambda e: self.bars_canvas.itemconfigure(
                self._bars_window, width=e.width
            ),
        )
        # Mouse wheel: only bind while the pointer is over the list, otherwise
        # it would steal scrolling from the results tree above.
        self.bars_canvas.bind("<Enter>", self._bind_wheel)
        self.bars_canvas.bind("<Leave>", self._unbind_wheel)
        self.total_lbl = ttk.Label(pframe, text="", style="Meta.TLabel")
        self.total_lbl.pack(anchor="w", padx=10)

        lrow = ttk.Frame(pframe)
        lrow.pack(fill="x", padx=10, pady=(4, 8))
        ttk.Label(lrow, text="Log:").pack(side="left", anchor="n")
        self.logbox = tk.Text(lrow, height=5, wrap="none", font=("monospace", 8))
        self.logbox.pack(side="left", fill="both", expand=True, padx=(6, 0))
        self.logbox.configure(state="disabled")

        self._update_space()
        self._lane_changed()

    def _bind_wheel(self, _evt=None) -> None:
        """Wheel scrolling only while the pointer is over the part list."""
        self.bars_canvas.bind_all("<MouseWheel>", self._on_wheel)
        self.bars_canvas.bind_all("<Button-4>", self._on_wheel)
        self.bars_canvas.bind_all("<Button-5>", self._on_wheel)

    def _unbind_wheel(self, _evt=None) -> None:
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.bars_canvas.unbind_all(seq)

    def _on_wheel(self, evt) -> None:
        delta = 0
        if getattr(evt, "num", None) == 4:
            delta = -1
        elif getattr(evt, "num", None) == 5:
            delta = 1
        elif getattr(evt, "delta", 0):
            # Windows/macOS reports multiples of 120.
            delta = -1 if evt.delta > 0 else 1
        if delta:
            self.bars_canvas.yview_scroll(delta, "units")

    def _mounts(self) -> list[str]:
        return config.writable_mounts()

    # ---------------- small UI ops ---------------- #
    def log(self, msg: str) -> None:
        """Append a line to the log box, safely from any thread.

        Download workers run on background threads while Tk widgets may only
        be touched from the main thread; calling configure() straight from a
        worker raised `RuntimeError: main thread is not in main loop` and
        aborted every part. Route through the queue when we are off-thread.
        """
        if threading.current_thread() is not threading.main_thread():
            self.q.put(Ev("log", msg))
            return
        self._log_now(msg)

    def _log_now(self, msg: str) -> None:
        # The log widget belongs to the Downloads page; until it exists (or if
        # the user is on Home) a log line must not raise — an AttributeError
        # here killed the queue drain, which in turn froze every other event.
        box = getattr(self, "logbox", None)
        if box is None or not box.winfo_exists():
            return
        box.configure(state="normal")
        box.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
        box.see("end")
        box.configure(state="disabled")

    def _lane_changed(self) -> None:
        if not hasattr(self, "space_lbl") and not getattr(self, "_shell_ready", False):
            return
        lane = self.lane_var.get()
        self.lane_badge.configure(
            text="FuckingFast (paralel)" if lane == "fast" else "Torrent (aria2c)"
        )
        if self.game:
            self.go_btn.configure(state="normal")
            # Part selection only makes sense for the FuckingFast lane.
            self._sync_pick_btn()

    def _sync_pick_btn(self) -> None:
        """Enable "Pilih Part…" only when a fast-lane batch could be started.

        `running` is tracked explicitly rather than by reading go_btn's state:
        go_btn also starts out disabled (no game yet) and is re-enabled by
        _lane_changed, so button state alone cannot tell those apart.
        """
        has_parts = bool(self.game and self.game.parts)
        # Read the radio, not cfg["lane"]: cfg is only written when a download
        # starts, so switching lane without starting left pick_btn stale.
        lane = self.lane_var.get() if hasattr(self, "lane_var") else self.cfg.get("lane", "fast")
        self.pick_btn.configure(
            state="normal" if has_parts and lane == "fast" and not self._running
            else "disabled"
        )

    def _update_space(self) -> None:
        if not hasattr(self, "space_lbl") and not getattr(self, "_shell_ready", False):
            return
        d = self.dest_var.get()
        if not os.path.isdir(d):
            self.space_lbl.configure(text=f"Folder tidak ada: {d}")
            return
        free = config.free_bytes(d)
        need = 0
        if self.game and self.game.repack_size:
            try:
                need = int(float(self.game.repack_size.rstrip("GB")) * 1e9)
            except ValueError:
                need = 0
        if need and free < need:
            self.space_lbl.configure(
                text=f"Sisa {config.human(free)} — TIDAK cukup untuk {self.game.repack_size}"
            )
        else:
            self.space_lbl.configure(text=f"Sisa ruang: {config.human(free)}")

    def pick_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.dest_var.get(), title="Pilih folder unduhan")
        if d:
            self.dest_var.set(d)
            if d not in self.dest_combo["values"]:
                self.dest_combo.configure(values=list(self.dest_combo["values"]) + [d])
            self._update_space()

    # ---------------- search ---------------- #
    def do_search(self) -> None:
        q = self.search_var.get().strip()
        if not q:
            return
        self.search_btn.configure(state="disabled", text="…")
        self.search_seq += 1
        seq = self.search_seq

        def work() -> None:
            try:
                hits = site.search(q, limit=30)
                self.q.put(Ev("search", (seq, hits)))
            except Exception as exc:
                self.q.put(Ev("error", f"pencarian gagal: {type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    def _toggle_view(self) -> None:
        """Swap the results area between the compact list and the cover grid."""
        if self.grid_var.get():
            self._list_holder.pack_forget()
            self.grid.pack(fill="both", expand=True)
            self.grid.set_hits(self.results)
            if self._loaded_slug:
                self.grid.select(self._loaded_slug)
        else:
            self.grid.pack_forget()
            self._list_holder.pack(fill="both", expand=True)

    def _grid_pick(self, slug: str, go: bool = False) -> None:
        """A tile was clicked: mirror the choice into the list and load it."""
        for iid, idx in self.iid_to_idx.items():
            if 0 <= idx < len(self.results) and self.results[idx]["slug"] == slug:
                self._cancel_auto_load()
                self.tree.selection_set(iid)
                self.tree.focus(iid)
                self._load(idx)
                return

    def do_load_url(self) -> None:
        """Load a game straight from a pasted fitgirl page URL.

        The site's own search does not reliably find every repack (verified
        2026-12-03: "Life is Strange" returned Hotel Architect / AI LIMIT),
        so a pasted URL is the dependable path. It still ends up going
        through parse_game(), so parts, magnets and mirror pastes all work
        exactly as they do for a search result.
        """
        raw = self.url_var.get().strip()
        if not raw:
            messagebox.showinfo("URL kosong", "Tempel URL halaman game dulu.")
            return
        self.url_btn.configure(state="disabled", text="…")
        # A pending auto-load of the first search hit would land a second
        # later and overwrite this URL with an unrelated game (observed:
        # Double Exposure URL replaced by "Life is Strange Remastered").
        self._cancel_auto_load()
        self.title_lbl.configure(text="Memuat URL…")
        self.meta_lbl.configure(text=raw)
        self.go_btn.configure(state="disabled")

        def work() -> None:
            try:
                slug = site.slug_from_url(raw)
                g = site.load_game(slug, self.session)
                if not g.parts and g.paste_urls:
                    for pu in g.paste_urls:
                        got = site.resolve_paste(pu, self.session)
                        if got:
                            g.parts = got
                            break
                if not g.parts and not g.magnets:
                    self.q.put(Ev("error", f"{slug}: tidak ada part maupun magnet di halaman itu"))
                    self.q.put(Ev("url_failed", None))
                    return
                self.q.put(Ev("detail", g))
            except site.UrlError as exc:
                self.q.put(Ev("error", f"URL tidak dipakai: {exc}"))
                self.q.put(Ev("url_failed", None))
            except Exception as exc:  # noqa: BLE001
                self.q.put(Ev("error", f"muat URL gagal: {type(exc).__name__}: {exc}"))
                self.q.put(Ev("url_failed", None))

        threading.Thread(target=work, daemon=True).start()

    def _auto_load_first(self) -> None:
        self._auto_load_job = None
        if self.game is not None:
            return
        kids = self.tree.get_children()
        if kids:
            idx = self.iid_to_idx.get(kids[0])
            if idx is not None:
                self._load(idx)

    def _cancel_auto_load(self) -> None:
        job = getattr(self, "_auto_load_job", None)
        if job:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
            self._auto_load_job = None

    def _on_select(self, _ev=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        # Prefer the row under the keyboard/mouse focus. Tk can report a stale
        # first item in selection() right after the tree is repopulated, which
        # used to load the wrong game.
        iid = self.tree.focus() or sel[0]
        idx = self.iid_to_idx.get(iid)
        if idx is None:
            idx = self.iid_to_idx.get(sel[0])
        if idx is None or not (0 <= idx < len(self.results)):
            return
        # Don't re-fetch the row we are showing or already fetching.
        slug = self.results[idx]["slug"]
        if slug == self._loaded_slug or slug == self._loading_slug:
            return
        self._load(idx)

    def do_select(self) -> None:
        self._cancel_auto_load()
        sel = self.tree.selection()
        if sel:
            idx = self.iid_to_idx.get(sel[0])
            if idx is not None:
                self._load(idx)

    def _load(self, idx: int) -> None:
        r = self.results[idx]
        # A tree repopulation fires <<TreeviewSelect>> while the 250 ms
        # auto-load timer is also pending, so the same row was fetched twice
        # and both results raced into the UI. Refuse the duplicate.
        if r["slug"] == self._loading_slug:
            return
        self._loading_slug = r["slug"]
        self.title_lbl.configure(text=r["title"])
        self.meta_lbl.configure(text="memuat detail…")
        self.go_btn.configure(state="disabled")

        def work() -> None:
            try:
                g = site.load_game(r["slug"], self.session)
                # if the page has no direct hoster links, try the mirror pastes
                if not g.parts and g.paste_urls:
                    for pu in g.paste_urls:
                        got = site.resolve_paste(pu, self.session)
                        if got:
                            g.parts = got
                            break
                self.q.put(Ev("detail", g))
            except Exception as exc:
                self.q.put(Ev("error", f"detail gagal: {type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    # ---------------- download ---------------- #
    def do_download(self) -> None:
        if not self.game:
            return
        lane = self.lane_var.get()
        dest = self.dest_var.get()
        if not os.path.isdir(dest):
            messagebox.showerror("Folder tidak ada", f"Folder tujuan tidak ditemukan:\n{dest}")
            return

        if lane == "fast" and not self.game.parts:
            messagebox.showerror(
                "Tidak ada link", "Game ini tidak punya link FuckingFast. Coba jalur Torrent."
            )
            return
        if lane == "torrent" and not self.game.magnets:
            messagebox.showerror(
                "Tidak ada magnet", "Game ini tidak punya magnet. Coba jalur FuckingFast."
            )
            return

        self.cfg["download_dir"] = dest
        self.cfg["lane"] = lane
        config.save(self.cfg)

        self._clear_bars()
        self.stop_event.clear()
        self._running = True
        self.go_btn.configure(state="disabled", text="Berjalan…")
        self.cancel_btn.configure(state="normal")

        if lane == "fast":
            self._start_fast(dest)
        else:
            self._start_torrent(dest)

    def do_cancel(self) -> None:
        if not messagebox.askyesno("Batal", "Hentikan unduhan? File parsial disimpan untuk dilanjutkan."):
            return
        self.stop_event.set()
        self.cancel_btn.configure(state="disabled")
        self.log("Dibatalkan — file parsial disimpan, bisa dilanjutkan nanti.")

    def _clear_bars(self) -> None:
        if not hasattr(self, "space_lbl") and not getattr(self, "_shell_ready", False):
            return
        for w in self.bars_holder.winfo_children():
            w.destroy()
        self.bars.clear()
        self.parts.clear()
        self.total_lbl.configure(text="")
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.configure(state="disabled")

    def _row(self, name: str) -> dict:
        f = ttk.Frame(self.bars_holder)
        f.pack(fill="x", pady=1)
        lbl = ttk.Label(f, text=name[:44], width=45, anchor="w")
        lbl.pack(side="left")
        pb = ttk.Progressbar(f, length=280, mode="determinate", maximum=100)
        pb.pack(side="left", padx=8)
        info = ttk.Label(f, text="menunggu", style="Meta.TLabel", width=26, anchor="w")
        info.pack(side="left")
        d = {"frame": f, "pb": pb, "info": info}
        self.bars[name] = d
        return d

    def _load_state(self, dest: str) -> dict:
        """Load (and reconcile) the on-disk state for a destination folder."""
        with self._state_lock:
            if self._state_dest != dest:
                self._state = fgstate.load(dest)
                self._state_dest = dest
            fgstate.reconcile(dest, self._state)
            return self._state

    def _save_state(self) -> None:
        with self._state_lock:
            if not self._state_dest:
                return
            try:
                fgstate.save(self._state_dest, self._state)
            except OSError as exc:
                self.log(f"  (state tidak tersimpan: {exc})")

    def _record_part(self, key: str, *, name: str, total: int, done: int,
                     status: str) -> None:
        """Update one part and persist, atomically with respect to other workers."""
        with self._state_lock:
            if not self._state_dest:
                return
            fgstate.record(self._state, key, name=name, total=total,
                           done=done, status=status)
            try:
                fgstate.save(self._state_dest, self._state)
            except OSError as exc:
                self.log(f"  (state tidak tersimpan: {exc})")

    def _start_fast(self, dest: str, urls: list[str] | None = None) -> None:
        all_urls = list(self.game.parts)
        if urls is None:
            urls = list(all_urls)
        if not urls:
            self.log("Tidak ada part yang dipilih.")
            self._running = False
            self.go_btn.configure(state="normal", text="Unduh")
            self.cancel_btn.configure(state="disabled")
            self._sync_pick_btn()
            return

        st = self._load_state(dest)
        with self._state_lock:
            st["slug"] = self.game.slug
            st["lane"] = "fast"
        self._save_state()

        # Only draw rows for what the user asked for, so a 12-part game that is
        # 7 parts done does not present 12 empty bars.
        for u in urls:
            key = fast.file_id(u)
            ent = st.get("parts", {}).get(key) or {}
            name = ent.get("name") or fast.filename_from_url(u)
            row = self._row(name)
            total, done = int(ent.get("total") or 0), int(ent.get("done") or 0)
            if total and done:
                row["pb"].configure(value=min(100.0, done * 100.0 / total))
                row["info"].configure(text=f"lanjut {size_str(done)}/{size_str(total)}")
            elif done:
                row["info"].configure(text=f"lanjut {size_str(done)}")

        n = max(1, min(int(self.cfg.get("connections", 4)), len(urls)))
        queue_lock = threading.Lock()
        pending = list(urls)
        finished = {"n": 0, "err": 0}
        cancelled = {"n": 0}

        def worker() -> None:
            while True:
                with queue_lock:
                    if not pending:
                        return
                    u = pending.pop(0)
                if self.stop_event.is_set():
                    # Skipped because the user cancelled: count it as cancelled,
                    # not silently as neither done nor failed — otherwise the
                    # final event says "SELESAI" for a cancelled batch.
                    with queue_lock:
                        finished["n"] += 1
                        cancelled["n"] += 1
                        complete = finished["n"] >= len(urls)
                    if complete:
                        self.q.put(Ev("cancelled", 0))
                    continue
                try:
                    dl = fast.PartDownloader(
                        self.session, u, dest, self._on_part, self.stop_event, self.log
                    )
                    key = fast.file_id(u)
                    ent = st.get("parts", {}).get(key) or {}
                    dl.known = ent
                    dl.total = int(ent.get("total") or 0)

                    # Persist the size the moment we learn it: this is the whole
                    # point of the state file, since the CDN url dies with the token.
                    # _record_part takes the lock, so parallel workers cannot clobber
                    # each other's snapshot of the state dict.
                    def _persist_total(tot: int, _k: str = key, _n: str = dl.name) -> None:
                        self._record_part(_k, name=_n, total=tot, done=dl.done,
                                          status="partial")

                    dl.on_total = _persist_total  # type: ignore[method-assign]

                    dl.start()
                    dl.join()

                    size_on_disk = (
                        os.path.getsize(dl.dest) if os.path.exists(dl.dest) else 0
                    )
                    # Never adopt the on-disk size as the total when the probe
                    # failed: a truncated file would then look complete to
                    # reconcile() and be reported as done. Keep whatever total
                    # we already know; the part stays "partial" and is retried
                    # next run, which is honest.
                    self._record_part(
                        key,
                        name=dl.name,
                        total=dl.total or int(ent.get("total") or 0),
                        done=size_on_disk,
                        status="done" if dl.status == "done" else dl.status,
                    )
                    # A user cancel is not a completed part: dl.status is
                    # "cancelled", not "error", so counting only "error" as
                    # failure sent errs=0 and the UI announced "SELESAI — semua
                    # part berhasil" for a cancelled download. Track it apart
                    # so the final event can say what really happened.
                    failed = dl.status == "error"
                    if dl.status == "cancelled":
                        with queue_lock:
                            cancelled["n"] += 1
                    # "done" with no known total means curl exited 0 on a
                    # zero-length file: the UI would announce success while
                    # state.reconcile() (exact-size match) calls it partial.
                    # Trust reconcile and count it as a failure instead.
                    if dl.status == "done" and not (dl.total or ent.get("total")):
                        failed = True
                        self.log(
                            f"  {dl.name}: selesai tanpa ukuran yang diketahui "
                            "— dianggap gagal, coba lagi"
                        )
                except Exception as exc:  # noqa: BLE001
                    # file_id(), the constructor, or state I/O can raise. Left
                    # unguarded, `finished["n"]` never increments and the "done"
                    # event is never sent: the UI hangs on "Berjalan…" forever.
                    self.log(f"  part gagal disiapkan: {exc!r}")
                    failed = True

                with queue_lock:
                    finished["n"] += 1
                    if failed:
                        finished["err"] += 1
                    complete = finished["n"] >= len(urls)
                    stopped = cancelled["n"] > 0
                if complete:
                    self.q.put(Ev("cancelled", 0) if stopped
                               else Ev("done", finished["err"]))

        for _ in range(n):
            threading.Thread(target=worker, daemon=True).start()
        self.log(f"Mulai {len(urls)} part, {n} paralel → {dest}")
        done_n = sum(1 for u in urls if (st.get("parts", {}).get(fast.file_id(u)) or {}).get("status") == "done")
        if done_n:
            self.log(f"  {done_n} part sudah tercatat selesai")

    def do_pick_parts(self) -> None:
        """Let the user re-select which parts to fetch for the loaded game."""
        # Starting a second batch while one is running would spawn a second
        # worker set appending to the same files with `curl -C -`: interleaved
        # bytes and a corrupt archive, with no error shown. Refuse instead.
        if str(self.go_btn.cget("state")) == "disabled":
            messagebox.showinfo(
                "Sedang berjalan",
                "Tunggu unduhan selesai atau tekan Batal sebelum memilih part lagi.",
            )
            return
        if not self.game or not self.game.parts:
            messagebox.showinfo(
                "Tidak ada part", "Game ini belum dimuat atau tidak punya link FuckingFast."
            )
            return
        dest = self.dest_var.get()
        if not os.path.isdir(dest):
            messagebox.showerror("Folder tidak ada", f"Folder tujuan tidak ditemukan:\n{dest}")
            return
        st = self._load_state(dest)
        picked = partselect.ask(self, list(self.game.parts), dest, st.get("parts", {}))
        if picked is None:
            self.log("Pemilihan part dibatalkan.")
            return
        self.log(f"Mulai ulang: {len(picked)} part dipilih")
        self._clear_bars()
        self.stop_event.clear()
        self._running = True
        self.go_btn.configure(state="disabled", text="Berjalan…")
        self.cancel_btn.configure(state="normal")
        self.cfg["download_dir"] = dest
        self.cfg["lane"] = "fast"
        config.save(self.cfg)
        self._start_fast(dest, picked)

    def _on_part(self, p: fast.Progress) -> None:
        self.q.put(Ev("part", p))

    def _start_torrent(self, dest: str) -> None:
        try:
            job = torrent.start(self.game.magnets[0], dest)
        except Exception as exc:
            messagebox.showerror("aria2c gagal", str(exc))
            self._running = False
            self.go_btn.configure(state="normal", text="Unduh")
            self.cancel_btn.configure(state="disabled")
            self._sync_pick_btn()
            return

        self._torrent_job = job
        self._running = True
        self._row("torrent")
        self.log(f"aria2c PID {job.proc.pid} → {dest}")
        self.log("  melanjutkan dari file parsial bila ada (.aria2 control file)")

        def poll() -> None:
            last_key = (None, None, None, None)
            while job.proc.poll() is None:
                if self.stop_event.is_set():
                    job.proc.terminate()
                    try:
                        # Let aria2c flush its .aria2 control file before the
                        # UI re-enables Unduh; a new instance racing the old
                        # one over the same control file corrupts both.
                        job.proc.wait(timeout=10)
                    except Exception:  # noqa: BLE001
                        job.proc.kill()
                    self.q.put(Ev("part", fast.Progress("torrent", 100, 0, 0, "cancelled")))
                    # Cancelled by the user is not a failure: reporting errs=1
                    # printed "SELESAI (1 gagal)", which is simply untrue.
                    self.q.put(Ev("cancelled", 0))
                    return
                job.drain(lambda p: None)
                p = job.progress
                # `last = p` would alias job.progress: _apply_line() mutates
                # that same object in place, so the next comparison is always
                # equal and the bar freezes after the very first update.
                # Snapshot the values, and carry the real speed/peers to the UI.
                key = (p.pct, p.speed, p.peers, p.eta)
                if key != last_key:
                    last_key = key
                    self.q.put(
                        Ev(
                            "part",
                            fast.Progress(
                                "torrent", 100, p.pct, torrent.parse_speed(p.speed), "downloading"
                            ),
                        )
                    )
                    if p.peers:
                        self.log(f"  torrent {p.pct}% {p.speed or ''} peer {p.peers}")
                time.sleep(1)

            # aria2c exited: ask it what that actually means.
            job.drain(lambda p: None)
            final = torrent.final_status(job)
            if final.status == "done":
                self.q.put(Ev("part", fast.Progress("torrent", 100, 100, 0, "done")))
                self.q.put(Ev("done", 0))
            elif final.status == "cancelled" or self.stop_event.is_set():
                # Stopping aria2c gives exit 7, and a stop that lands during
                # time.sleep() exits the loop without the flag check above.
                # Both are the user's doing, not a failure: reporting
                # "SELESAI (1 gagal)" here was simply untrue.
                self.q.put(Ev("part", fast.Progress("torrent", 100, 0, 0, "cancelled")))
                self.q.put(Ev("cancelled", 0))
            else:
                msg = final.error or "aria2c berhenti"
                self.q.put(Ev("part", fast.Progress("torrent", 100, final.pct, 0, "error", msg)))
                self.q.put(Ev("log", f"  torrent GAGAL: {msg}"))
                self.q.put(Ev("done", 1))

        threading.Thread(target=poll, daemon=True).start()

    # ---------------- queue drain ---------------- #
    def _drain(self) -> None:
        # Per-page try: an exception escaping here skipped the `after()` at the
        # bottom of this method, and the whole UI stopped pumping — no queue
        # drain, no repaint, Home stuck on "memuat…" with no error shown.
        for page in (getattr(self, "home_page", None),
                     getattr(self, "detail_page", None)):
            try:
                if page is not None and page.winfo_exists():
                    page.drain()
            except Exception as exc:  # noqa: BLE001 - never stop the pump
                # _log_now is silent while the log widget does not exist (the
                # Downloads page is not built yet), so a render failure would
                # vanish. Keep it on record and surface it in the status line.
                print(f"halaman: {exc!r}", file=sys.stderr)
                try:
                    self._log_now(f"  (kesalahan halaman: {exc!r})")
                except Exception:
                    pass
        # An exception escaping here would kill the `after()` chain permanently:
        # the queue stops being consumed and the GUI freezes on "Berjalan…"
        # with no error. Catch per-event, log, and keep the pump alive.
        try:
            while True:
                ev = self.q.get_nowait()
                try:
                    self._handle(ev)
                except Exception as exc:  # noqa: BLE001 - last line of defence
                    try:
                        self._log_now(f"  (kesalahan UI: {exc!r})")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        # Tracked so the teardown can stop it: an `after` callback that fires
        # against a destroyed window logs "invalid command name".
        if self._closing:
            # Teardown: keep pumping so the window stays alive and the final
            # destroy() happens on this thread, where Tk is safe.
            if self._shutdown_done.is_set():
                try:
                    self.destroy()
                except Exception:
                    pass
                return
            self._drain_after = self.after(50, self._drain)
            return
        self._drain_after = self.after(120, self._drain)

    def _handle_action_done(self, ev: Ev) -> None:
        name, job_id, ok = ev.payload
        if ok is None:                 # guard released, nothing to report
            return
        if name == "remove":
            page = self.downloads_page
            if page is not None and page.winfo_exists():
                page.forget_parts(job_id)
        self._refresh_downloads()
        page = self.downloads_page
        if page is not None and page.winfo_exists():
            label = {"pause": "dijeda", "cancel": "dibatalkan",
                     "remove": "dihapus dari daftar"}.get(name, name)
            page.hint.configure(text=label if ok else f"{name} tidak bisa dijalankan")

    def _handle_job_event(self, ev: Ev) -> None:
        """Engine events: keep the rail honest and keep the log readable.

        The sidebar counter used to be written only when a download started,
        so it never went down — and a job that failed in the background was
        invisible behind the placeholder downloads page.
        """
        if ev.kind == "log":
            payload = ev.payload
            text = payload[1] if isinstance(payload, (tuple, list)) and len(payload) > 1 else str(payload)
            self.log(text)
            return
        if ev.kind == "torrent":
            payload = ev.payload
            if isinstance(payload, (tuple, list)) and len(payload) == 2:
                job_id, prog = payload
                # TorrentProgress.speed is a formatted string ("2.1MiB"), not a
                # number: dividing it by 1e6 raised TypeError and the torrent
                # row never showed a rate at all.
                speed = getattr(prog, "speed", "") or ""
                page = getattr(self, "downloads_page", None)
                if page is not None and speed:
                    page.set_speed(job_id, str(speed))
                if page is not None:
                    page.torrent_event(job_id, prog)
            return
        job = ev.payload if isinstance(ev.payload, dict) else None
        if job is None:
            return
        try:
            self.sidebar.set_active_jobs(self.engine.active_count())
        except Exception:
            pass
        if job.get("removed"):
            page = getattr(self, "downloads_page", None)
            if page is not None:
                page.forget_parts(job.get("id") or "")
        self._refresh_downloads()
        if job.get("status") == "error" and job.get("error"):
            self.log(f"{job.get('slug')}: {job['error']}")

    def _handle(self, ev: Ev) -> None:
        if ev.kind == "action_done":
            self._handle_action_done(ev)
            return
        if ev.kind in ("job", "log", "torrent"):
            self._handle_job_event(ev)
            return
        if ev.kind == "search":
            seq, hits = ev.payload
            if seq != self.search_seq:
                return
            self.results = hits
            self.iid_to_idx.clear()
            self.game = None
            self._cancel_auto_load()
            self.tree.delete(*self.tree.get_children())
            for i, h in enumerate(hits):
                iid = self.tree.insert("", "end", values=(h["title"], h["date"], h["slug"]))
                self.iid_to_idx[iid] = i
            self.search_btn.configure(state="normal", text="Cari")
            self.log(f"{len(hits)} hasil untuk pencarian")
            if self.grid_var.get():
                self.grid.set_hits(hits)
            if hits:
                first = self.tree.get_children()[0]
                self.tree.selection_set(first)
                self.tree.focus(first)
                # Auto-loading the first hit races with a fast user click and
                # used to overwrite the row they actually picked. Do it on a
                # short timer that a real click can cancel.
                self._auto_load_job = self.after(250, self._auto_load_first)

        elif ev.kind == "detail":
            g: site.Game = ev.payload
            self.game = g
            self._loaded_slug = g.slug
            self._loading_slug = None
            self.title_lbl.configure(text=g.title)
            bits = []
            if g.repack_size:
                bits.append(f"Repack {g.repack_size}")
            bits.append(f"{len(g.parts)} part FuckingFast")
            bits.append(f"{len(g.magnets)} magnet")
            self.meta_lbl.configure(text=" · ".join(bits))
            self._update_space()
            self._lane_changed()
            self.url_btn.configure(state="normal", text="Muat URL")

        elif ev.kind == "url_failed":
            self.url_btn.configure(state="normal", text="Muat URL")
            self.title_lbl.configure(text="Belum ada game dipilih")
            self.meta_lbl.configure(text="")

        elif ev.kind == "part":
            # The engine sends ("part", (job_id, Progress)). Reading the tuple
            # as a Progress raised AttributeError here, and keying by p.name
            # alone would merge two games' counters once Downloads lists more
            # than one job.
            job_id, p = ev.payload
            p: fast.Progress
            self.parts[(job_id, p.name)] = p
            page = getattr(self, "downloads_page", None)
            if page is not None:
                page.part_event(job_id, p)
                if p.speed:
                    page.set_speed(job_id, f"{p.speed / 1e6:.1f} MB/s")
            row = self.bars.get(p.name)
            if not row:
                return
            if p.total:
                pct = min(100.0, p.done * 100.0 / p.total)
                row["pb"].configure(value=pct)
                txt = f"{size_str(p.done)}/{size_str(p.total)}"
            else:
                row["pb"].configure(value=0)
                txt = size_str(p.done)
            if p.status == "downloading":
                txt += f"  {p.speed/1e6:.1f} MB/s"
            else:
                txt += "  " + p.status
            row["info"].configure(text=txt)
            self._recalc_total()

        elif ev.kind == "done":
            errs = ev.payload
            self._running = False
            self.go_btn.configure(state="normal", text="Unduh")
            self.cancel_btn.configure(state="disabled")
            self._sync_pick_btn()
            self.total_lbl.configure(
                text="Semua part selesai." if not errs else f"Selesai dengan {errs} part gagal."
            )
            self.log("SELESAI" if not errs else f"SELESAI ({errs} gagal)")
            if not errs:
                messagebox.showinfo(
                    "Unduhan selesai",
                    "Semua part berhasil diunduh.\n\nEkstrak manual dengan WinRAR/7z "
                    "dari part1.",
                )

        elif ev.kind == "cancelled":
            self._running = False
            self.go_btn.configure(state="normal", text="Unduh")
            self.cancel_btn.configure(state="disabled")
            self._sync_pick_btn()
            self.total_lbl.configure(text="Dihentikan. File parsial dipertahankan.")
            self.log("DIHENTIKAN oleh pengguna — jalankan lagi untuk melanjutkan.")

        elif ev.kind == "error":
            self._log_now(str(ev.payload))
            self.search_btn.configure(state="normal", text="Cari")
            messagebox.showerror("Kesalahan", str(ev.payload))

        elif ev.kind == "log":
            self._log_now(str(ev.payload))

    def _recalc_total(self) -> None:
        if not hasattr(self, "space_lbl") and not getattr(self, "_shell_ready", False):
            return
        done = sum(min(p.done, p.total) if p.total else p.done for p in self.parts.values())
        total = sum(p.total for p in self.parts.values())
        waiting = sum(1 for p in self.parts.values() if p.status == "waiting")
        if total:
            suffix = f"  · {waiting} part menunggu" if waiting else ""
            self.total_lbl.configure(text=f"Total: {size_str(done)} / {size_str(total)}{suffix}")

    # ---------------- lifecycle ---------------- #
    def _on_close(self) -> None:
        """Stop the engine before the window dies.

        Without this the workers were killed with the process and jobs.json
        kept "running" for downloads that no longer existed — the next start
        showed ghosts, and a resume had nothing to resume.
        """
        try:
            running = self.engine.active_count()
        except Exception:
            running = 0
        if running:
            if not messagebox.askyesno(
                "Keluar?", f"{running} unduhan masih berjalan. Hentikan dan keluar?"
            ):
                return
        self.stop_event.set()
        # shutdown() joins every worker (12 s each, 20 s for a torrent). Doing
        # that here froze the window during the whole teardown, and the window
        # manager drew "not responding" over a close that was working fine.
        # Hide first, then join off-thread.
        try:
            self.withdraw()
        except Exception:
            pass
        self._closing = True
        # Stop the regular pump: its scheduled tick would fire against a
        # window that is about to be destroyed and log "invalid command name".
        # `_wait_shutdown` owns the teardown from here.
        try:
            if getattr(self, "_drain_after", None) is not None:
                self.after_cancel(self._drain_after)
            self._drain_after = None
        except Exception:
            pass

        def finish() -> None:
            try:
                self.engine.shutdown()
            except Exception:
                pass
            # Only a flag: the Tk thread owns destroy(). Calling after() from a
            # worker while mainloop is idle could fail to wake Tcl, and the
            # process then hung with no window at all.
            self._shutdown_done.set()

        try:
            threading.Thread(target=finish, daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - never strand a hidden window
            # The window is already withdrawn at this point: if no thread can
            # run the shutdown, nothing would ever call destroy() and the
            # process would sit there with no window at all.
            print(f"tutup: gagal memulai shutdown ({exc})", file=sys.stderr)
            self._shutdown_done.set()
        # Poll from the Tk thread. Relying on the regular pump was wrong: the
        # window is withdrawn by now, and after() callbacks were dropped
        # ("invalid command name"), so destroy() never ran and the process
        # stayed alive with no visible window.
        self._wait_shutdown()

    def _shutdown_quietly(self) -> None:
        try:
            self.engine.shutdown()
        except Exception:
            pass

    def _wait_shutdown(self, tries: int = 600) -> None:
        """Close the window once the engine has wound down.

        600 ticks of 50 ms ≈ 30 s; past that we destroy anyway rather than
        leave an invisible process behind.
        """
        if self._shutdown_done.is_set():
            try:
                self.destroy()
            except Exception:
                pass
            return
        if tries <= 0:
            # Shutdown is taking longer than 30 s. Destroying the window first
            # keeps the Tk thread responsive; shutdown() already ran on the
            # worker and this call only nudges it, never blocking the UI.
            try:
                self.destroy()
            except Exception:
                pass
            threading.Thread(target=self._shutdown_quietly, daemon=True).start()
            return
        try:
            self.after(50, lambda: self._wait_shutdown(tries - 1))
        except Exception:
            try:
                self.destroy()
            except Exception:
                pass


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
