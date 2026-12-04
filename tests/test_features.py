"""Tests for the resume / part-select / torrent-progress work.

No network: every test builds its own temp dir and fake state. The GUI dialog
is exercised only for row construction, since a Tk window needs a display.
"""
from __future__ import annotations

import json
import inspect
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fg import state as fgstate  # noqa: E402
from fg import config  # noqa: E402
from fg import partselect  # noqa: E402
from fg import site  # noqa: E402
from fg import torrent  # noqa: E402


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()

    def test_record_keeps_total_when_probe_returns_zero(self) -> None:
        """A later failed probe must not erase a size we already learned."""
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="p1.rar", total=500, done=100, status="partial")
        fgstate.record(s, "k1", name="p1.rar", total=0, done=120, status="partial")
        self.assertEqual(s["parts"]["k1"]["total"], 500)
        self.assertEqual(s["parts"]["k1"]["done"], 120)

    def test_save_load_roundtrip(self) -> None:
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="p1.rar", total=1000, done=1000, status="done")
        fgstate.save(self.dir, s)
        again = fgstate.load(self.dir)
        self.assertEqual(again["parts"]["k1"]["total"], 1000)
        self.assertEqual(again["parts"]["k1"]["status"], "done")

    def test_corrupt_state_does_not_raise(self) -> None:
        with open(fgstate.state_path(self.dir), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        s = fgstate.load(self.dir)
        self.assertEqual(s["parts"], {})

    def test_reconcile_trusts_filesystem(self) -> None:
        """A file deleted behind our back must be re-marked as partial."""
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="gone.rar", total=100, done=100, status="done")
        fgstate.reconcile(self.dir, s)
        self.assertEqual(s["parts"]["k1"]["done"], 0)
        self.assertEqual(s["parts"]["k1"]["status"], "partial")

    def test_reconcile_marks_truncated_file_partial(self) -> None:
        path = os.path.join(self.dir, "short.rar")
        with open(path, "wb") as fh:
            fh.write(b"x" * 30)
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="short.rar", total=100, done=100, status="done")
        fgstate.reconcile(self.dir, s)
        self.assertEqual(s["parts"]["k1"]["done"], 30)
        self.assertEqual(s["parts"]["k1"]["status"], "partial")

    def test_save_is_atomic_no_tmp_left(self) -> None:
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="p.rar", total=10, done=5)
        fgstate.save(self.dir, s)
        leftovers = [f for f in os.listdir(self.dir) if f.startswith(".fgstate-")]
        self.assertEqual(leftovers, [])
        with open(fgstate.state_path(self.dir), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["parts"]["k1"]["total"], 10)


class PartSelectTest(unittest.TestCase):
    def test_complete_requires_known_total(self) -> None:
        """An unknown-size file is never assumed complete."""
        from fg.partselect import PartRow

        r = PartRow(key="k", name="n", url="u", total=0, done=100, on_disk=True)
        self.assertFalse(r.complete)
        r.total = 100
        self.assertTrue(r.complete)

    def test_build_rows_default_selection_is_unfinished(self) -> None:
        from fg import fast, partselect

        d = tempfile.mkdtemp()
        urls = [
            "https://fuckingfast.co/AAAA#done.rar",
            "https://fuckingfast.co/BBBB#partial.rar",
            "https://fuckingfast.co/CCCC#new.rar",
        ]
        with open(os.path.join(d, "done.rar"), "wb") as fh:
            fh.write(b"x" * 50)
        with open(os.path.join(d, "partial.rar"), "wb") as fh:
            fh.write(b"x" * 20)
        st = {
            "AAAA": {"name": "done.rar", "total": 50, "done": 50, "status": "done"},
            "BBBB": {"name": "partial.rar", "total": 50, "done": 50, "status": "done"},
            "CCCC": {"name": "new.rar", "total": 50, "done": 0, "status": ""},
        }
        rows = partselect.build_rows(urls, d, st)
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0].complete)      # matches recorded size
        self.assertFalse(rows[1].complete)     # truncated on disk -> not complete
        self.assertEqual(rows[1].done, 20)     # filesystem wins over state
        self.assertFalse(rows[2].complete)
        # keys are stable ids, independent of filename
        self.assertEqual([r.key for r in rows], [fast.file_id(u) for u in urls])


class TorrentTest(unittest.TestCase):
    def test_parse_summary_fills_speed_and_eta(self) -> None:
        """_apply_line is the live path; _parse_summary was dead code, so speed
        stayed empty forever and the GUI compared a constant empty string."""
        p = torrent.TorrentProgress()
        ok = torrent._apply_line(
            p, "[#1b2c3d 45MiB/1.2GiB(3%) CN:8 SD:3 DL:2.1MiB/s ETA:4m32s]"
        )
        self.assertTrue(ok)
        self.assertEqual(p.pct, 3)
        self.assertEqual(p.eta, "4m32s")
        self.assertEqual(p.speed, "2.1MiB/s")
        # aria2c prints CN: (connections) and SD: (seeders); the old SEED:(SNUB:)
        # pattern never matched a real line, so peers stayed blank forever.
        self.assertEqual(p.peers, "8 (seed 3)")

    def test_zero_percent_with_bytes_moving_is_not_reported_as_dead(self) -> None:
        """A 0.9 GiB torrent needs 9 MiB before aria2c's integer percent moves
        off 0%, which made a working download look stalled."""
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#5c7629 96KiB/0.9GiB(0%) CN:44 SD:2 DL:12KiB ETA:22h28m49s]")
        self.assertGreater(p.pct, 0)
        self.assertEqual(p.peers, "44 (seed 2)")
        self.assertEqual(p.speed, "12KiB")

    def test_no_peers_reported_as_empty(self) -> None:
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#51c07b 0B/0.9GiB(0%) CN:0 SD:0 DL:0B]")
        self.assertEqual(p.pct, 0)
        self.assertEqual(p.peers, "")

    def test_metadata_100_percent_is_not_a_finished_download(self) -> None:
        """aria2c reports 100% for the ~40 KiB .torrent metadata before the
        payload starts. That made the GUI announce success with 0 bytes of the
        actual game on disk."""
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#x 40KiB/40KiB(100%) CN:29 SD:0]")
        self.assertNotEqual(p.status, "done")

    def test_real_payload_100_percent_is_done(self) -> None:
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#x 0.9GiB/0.9GiB(100%) CN:1 SD:1]")
        self.assertEqual(p.pct, 100)
        self.assertEqual(p.status, "done")

    def test_magnet_file_survives_until_aria2c_reads_it(self) -> None:
        """Unlinking the --input-file right after Popen made aria2c fail with
        'Failed to open the file ... File not found' on every run."""
        import inspect

        src = inspect.getsource(torrent.start)
        self.assertIn("_cleanup", src)
        self.assertNotIn("    try:\n        os.unlink(path)\n    except OSError:\n        pass\n    return job", src)

    def test_percent_line(self) -> None:
        self.assertEqual(torrent.parse_progress_line("[#x 1MiB/2MiB(50%)]"), 50)
        self.assertIsNone(torrent.parse_progress_line("no percent here"))

    def test_exit_codes_are_explained(self) -> None:
        self.assertIn("ditimpa", torrent.explain_exit(13))
        self.assertIn("checksum", torrent.explain_exit(32))
        self.assertTrue(torrent.explain_exit(999))

    def test_exit_7_is_cancel_not_error(self) -> None:
        """aria2 documents 7 as 'unfinished downloads remained', which is what
        pressing Batal produces. Calling that an error was the reported bug."""
        self.assertIn("dihentikan", torrent.explain_exit(7))

        class FakeProc:
            returncode = 7
            stdout = None

        job = torrent.TorrentJob.__new__(torrent.TorrentJob)
        job.proc = FakeProc()
        job.dest = "/tmp"
        job.progress = torrent.TorrentProgress()
        self.assertEqual(torrent.final_status(job).status, "cancelled")

    def test_spawn_kwargs_never_uses_posix_only_flag_on_windows(self) -> None:
        """start_new_session raises TypeError on Windows; the compiled build
        must not crash when the torrent lane starts."""
        kw = torrent._spawn_kwargs()
        if torrent.IS_WIN:
            self.assertNotIn("start_new_session", kw)
            self.assertIn("creationflags", kw)
        else:
            self.assertTrue(kw.get("start_new_session"))

    def test_final_status_never_reports_success_on_failure(self) -> None:
        """The old bug: a failed aria2c printed 'SELESAI'. It must not."""

        class FakeProc:
            def __init__(self, rc: int) -> None:
                self.returncode = rc
                self.stdout = None

        job = torrent.TorrentJob.__new__(torrent.TorrentJob)
        job.proc = FakeProc(13)
        job.dest = "/tmp"
        job.progress = torrent.TorrentProgress()
        final = torrent.final_status(job)
        self.assertEqual(final.status, "error")
        self.assertTrue(final.error)

    # ---- regressions found by the three-agent audit --------------------- #

    def test_metadata_line_does_not_raise_percent(self) -> None:
        """A 40 KiB .torrent metadata line reports 100%; the payload hasn't
        started. It must stay at 0, not 99 (which then froze the bar)."""
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#x 40KiB/40KiB(100%) CN:29 SD:4 DL:15KiB]")
        self.assertEqual(p.pct, 0)
        self.assertEqual(p.status, "downloading")

    def test_metadata_line_still_yields_peers_and_speed(self) -> None:
        """Returning early on metadata dropped CN/SD/DL: peers stayed empty."""
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#x 40KiB/40KiB(100%) CN:29 SD:4 DL:15KiB]")
        self.assertEqual(p.peers, "29 (seed 4)")
        self.assertEqual(p.speed, "15KiB")

    def test_progress_snapshot_changes_on_every_tick(self) -> None:
        """The GUI compared `last = p` against job.progress, which IS `last`:
        the bar froze after the first update. Snapshot tuples must differ."""
        prog = torrent.TorrentProgress()
        last_key = (None, None, None, None)
        sent = 0
        for line in (
            "[#x 10MiB/0.9GiB(1%) CN:8 SD:3 DL:2.1MiB]",
            "[#x 500MiB/0.9GiB(50%) CN:20 SD:9 DL:15MiB]",
            "[#x 800MiB/0.9GiB(85%) CN:30 SD:11 DL:9MiB]",
        ):
            torrent._apply_line(prog, line)
            key = (prog.pct, prog.speed, prog.peers, prog.eta)
            if key != last_key:
                last_key = key
                sent += 1
        self.assertEqual(sent, 3)

    def test_stall_clears_stale_speed_and_peers(self) -> None:
        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#x 500MiB/0.9GiB(55%) CN:8 SD:3 DL:2.1MiB]")
        torrent._apply_line(p, "[#x 500MiB/0.9GiB(55%) CN:0 SD:0 DL:0B]")
        self.assertEqual(p.peers, "")
        self.assertEqual(p.speed, "")

    def test_parse_speed_reaches_bytes_per_second(self) -> None:
        self.assertEqual(torrent.parse_speed("2.1MiB"), 2202009)
        self.assertEqual(torrent.parse_speed(""), 0)
        self.assertEqual(torrent.parse_speed("0B"), 0)

    def test_oversize_part_is_not_complete(self) -> None:
        """`>=` let a double-appended (corrupt) file show as 'selesai' and be
        left unticked in the pick dialog."""
        row = partselect.PartRow(
            key="k", name="p", url="u", total=100, done=150, on_disk=True
        )
        self.assertFalse(row.complete)
        exact = partselect.PartRow(
            key="k", name="p", url="u", total=100, done=100, on_disk=True
        )
        self.assertTrue(exact.complete)

    def test_free_bytes_works_without_statvfs(self) -> None:
        """os.statvfs is missing on Windows; free_bytes raised AttributeError
        during App.__init__ and crashed startup."""
        self.assertGreater(config.free_bytes("/"), 0)
        self.assertEqual(config.free_bytes("/tidak/ada/dir"), 0)

    def test_torrent_popen_decodes_non_ascii(self) -> None:
        """text=True without an encoding inherits the locale: on a cp1252 box
        a UTF-8 filename killed the reader thread silently."""
        src = inspect.getsource(torrent)
        self.assertIn('encoding="utf-8"', src)
        self.assertIn('errors="replace"', src)

    # ---- manual URL loading --------------------------------------------- #

    def test_slug_from_url_accepts_real_shapes(self) -> None:
        cases = {
            "https://fitgirl-repacks.site/life-is-strange-reunion/":
                "life-is-strange-reunion",
            "https://fitgirl-repacks.site/life-is-strange-reunion":
                "life-is-strange-reunion",
            "http://www.fitgirl-repacks.site/cuphead/?ref=x": "cuphead",
            "fitgirl-repacks.site/hollow-knight/": "hollow-knight",
        }
        for url, want in cases.items():
            self.assertEqual(site.slug_from_url(url), want, url)

    def test_slug_from_url_rejects_other_sites(self) -> None:
        """Pasting any URL must not silently hand a typo to the downloader."""
        with self.assertRaises(site.UrlError):
            site.slug_from_url("https://example.com/life-is-strange/")
        with self.assertRaises(site.UrlError):
            site.slug_from_url("")
        with self.assertRaises(site.UrlError):
            site.slug_from_url("https://fitgirl-repacks.site/")

    def test_search_probes_slug_suffix_variants(self) -> None:
        """A plain title guess is not enough: the page is stored as
        life-is-strange-double-exposure-pc, which the bare slug misses."""
        src = inspect.getsource(site.search)
        for suffix in ('"-pc"', '"-v1"', '"-remastered"', '"-reunion"'):
            self.assertIn(suffix, src)

    def test_search_discards_unrelated_hits(self) -> None:
        """Reported 2026-12-03: searching "Life is Strange" listed Hotel
        Architect, Cuphead and 27 other games. WP search matches body text,
        so the query was only *ranked*, never actually filtered."""
        src = inspect.getsource(site.search)
        self.assertIn("hits = [p for p in hits if matches(p)]", src)
        # The filter has to stay after the full page is collected: the real
        # Life is Strange pages sat behind 40+ noise hits.
        self.assertIn("per_page=100", src)

    # ---- cover art / grid -------------------------------------------------- #

    def test_cover_from_og_image(self) -> None:
        html = (
            '<meta property="og:image" content="https://i1.imageban.ru/a.jpg">'
            '<img class="alignleft" src="https://i1.imageban.ru/other.jpg">'
        )
        self.assertEqual(site.cover_url_from_html(html),
                         "https://i1.imageban.ru/a.jpg")

    def test_cover_from_rest_content_without_og(self) -> None:
        """REST `content.rendered` has no <meta>, only the alignleft img."""
        html = (
            '<img decoding="async" class="alignleft" width="150" '
            'src="https://i2.imageban.ru/b.jpg" />'
            '<img class="alignleft" src="https://i3.imageban.ru/c.jpg" />'
        )
        self.assertEqual(site.cover_url_from_html(html),
                         "https://i2.imageban.ru/b.jpg")

    def test_cover_returns_none_when_absent(self) -> None:
        self.assertIsNone(site.cover_url_from_html("<p>no images</p>"))

    def test_grid_prefers_jetpack_proxy(self) -> None:
        """imageban.ru refuses this host (reset / HTML anti-bot page), so the
        i0.wp.com proxy fitgirl already uses must be tried first."""
        from fg import grid

        cands = grid._candidates("https://i5.imageban.ru/out/x.jpg")
        self.assertTrue(cands[0].startswith("https://i0.wp.com/i5.imageban.ru/"))
        self.assertIn("resize=", cands[0])
        self.assertEqual(cands[-1], "https://i5.imageban.ru/out/x.jpg")

    def test_grid_rejects_html_disguised_as_image(self) -> None:
        """A 200 response whose body is an HTML anti-bot page is not a cover."""
        from fg import grid

        class Fake:
            def get(self, *_a, **_k):
                class R:
                    content = b"<!DOCTYPE html><title>blocked</title>"
                return R()

        self.assertIsNone(grid._fetch_bytes("https://x/y.jpg", Fake()))

    def test_grid_columns_are_fixed_width(self) -> None:
        """Reported by testing "Grand Theft": one long caption made tile0
        1208px wide and pushed the rest to x=1764, x=2991 — off-screen.
        Columns must be pinned instead of sized by the widest child."""
        from fg import grid

        src = inspect.getsource(grid.CoverGrid._relayout)
        self.assertIn("grid_columnconfigure", src)
        self.assertIn("minsize=col_w", src)

    def test_tile_is_fixed_size(self) -> None:
        from fg import grid

        src = inspect.getsource(grid.CoverGrid._make_tile)
        self.assertIn("grid_propagate(False)", src)
        self.assertIn("pack_propagate(False)", src)

    def test_missing_cover_is_reported_not_spinner(self) -> None:
        """Trailers have no image at all; the tile used to say "memuat…"
        forever, which reads like a network failure."""
        from fg import grid

        self.assertTrue(hasattr(grid.CoverGrid, "_mark_no_cover"))

    def test_network_failure_is_not_labelled_no_cover(self) -> None:
        """All three auditors (gpt-6-luna, gemini-4-argon, claude-haiku-5-5)
        converged on this: a failed fetch used to print "tanpa cover", which
        tells the user the page has no art when actually the network broke."""
        from fg import grid

        self.assertTrue(hasattr(grid.CoverGrid, "_mark_failed"))
        self.assertIn("failed", inspect.getsource(grid.CoverGrid._start_covers))
        self.assertIn("gagal muat", inspect.getsource(grid.CoverGrid._mark_failed))

    def test_fetch_thumb_temp_name_is_unique(self) -> None:
        """A shared "<path>.part" made 4 of 8 concurrent callers return None
        even though the cover was written. Reproduced, then fixed."""
        from fg import grid

        src = inspect.getsource(grid.fetch_thumb)
        self.assertIn("threading.get_ident()", src)
        self.assertNotIn('tmp = path + ".part"', src)

    def test_relayout_restores_state(self) -> None:
        """Resizing rebuilt tiles and lost both "tanpa cover" (back to
        "memuat…" forever) and the selected highlight."""
        from fg import grid

        src = inspect.getsource(grid.CoverGrid._relayout)
        self.assertIn("self.select(self._selected_slug)", src)
        self.assertIn("_cols_pinned", src)
        mksrc = inspect.getsource(grid.CoverGrid._make_tile)
        self.assertIn("self._no_cover", mksrc)

    def test_apply_cover_closes_file(self) -> None:
        from fg import grid

        self.assertIn("with Image.open", inspect.getsource(grid.CoverGrid._apply_cover))

    def test_covers_for_falls_back_to_page(self) -> None:
        """Some pages keep the cover only in og:image, absent from REST
        content; covers_for must not stop at the cheaper pass."""
        src = inspect.getsource(site.covers_for)
        self.assertIn("missing", src)
        self.assertIn("og:image", inspect.getsource(site.cover_url_from_html))

    def test_download_panel_scrolls(self) -> None:
        """The part list was a plain Frame: with many parts the lower rows
        were clipped at the window edge and could not be reached at all."""
        import os as _os
        _os.environ.setdefault("DISPLAY", ":77")
        try:
            import tkinter as tk
            import gui
        except Exception as exc:  # noqa: BLE001 - no display in CI
            self.skipTest(f"Tk tidak tersedia: {exc}")
        try:
            app = gui.App()
            if getattr(app, "bars_holder", None) is None:
                # The launcher shell replaced the single-column window; the
                # scrolling part list now belongs to the Downloads page
                # (phase 4), so this test has nothing to measure until then.
                app.destroy()
                self.skipTest("panel part pindah ke halaman Downloads (fase 4)")
            app.geometry("1200x820+0+0")
            for _ in range(2):
                app.update_idletasks()
                app.update()
            for i in range(20):
                app._row(f"part{i+1}.bin")
            for _ in range(4):
                app.update_idletasks()
                app.update()
            canvas = app.bars_canvas
            self.assertTrue(hasattr(canvas, "yview"))
            self.assertGreater(
                app.bars_holder.winfo_reqheight(), canvas.winfo_height()
            )
            canvas.yview_moveto(1.0)
            app.update_idletasks()
            app.update()
            self.assertGreater(canvas.yview()[0], 0.0)
            app.destroy()
        except tk.TclError as exc:
            self.skipTest(f"Tk tidak bisa membuka display: {exc}")



class PickerStateIdTests(unittest.TestCase):
    """The part picker must read the state file the engine actually writes.

    It used to build "<slug>-<lane>", a name nothing ever wrote, so the dialog
    showed no progress at all while looking perfectly healthy.
    """

    def test_picker_uses_jobs_make_id(self) -> None:
        import inspect

        from fg import detail

        src = inspect.getsource(detail.GamePage._pick_parts)
        self.assertIn("make_id", src)
        self.assertNotIn('f"{slug}-{lane}"', src)

    def test_state_path_matches_make_id(self) -> None:
        from fg import jobs, state

        dest = "/home/user/Games/Some Game [some-game-1234abcd]"
        jid = jobs.make_id("some-game", "fast", dest)
        self.assertIn(jid, state.state_path(dest, jid))
        # A guessed "<slug>-<lane>" id points at a different file.
        self.assertNotEqual(state.state_path(dest, jid),
                            state.state_path(dest, "some-game-fast"))


class BlockedMirrorTests(unittest.TestCase):
    """An unsupported mirror must never crash the detail page.

    The handler called `.set(True)` on the Radiobutton widget instead of the
    StringVar behind it, so opening a game whose mirrors are only datanodes
    raised AttributeError inside the Tk event loop.
    """

    def test_handler_sets_the_variable_not_the_widget(self) -> None:
        import inspect

        from fg import detail

        src = inspect.getsource(detail)
        self.assertNotIn("rb_tor.set(", src)
        self.assertIn('self._lane.set("torrent")', src)

    def test_paste_is_read_once_per_url(self) -> None:
        import inspect

        from fg import detail, site

        src = inspect.getsource(detail.GamePage.resolve_paste_urls)
        self.assertIn("resolve_paste_all", src)
        # A single call returns both answers.
        self.assertTrue(hasattr(site, "resolve_paste_all"))

    def test_resolve_paste_all_returns_links_and_blocked(self) -> None:
        from fg import site

        text = ("https://datanodes.to/aa/x.part1.rar "
                "https://fuckingfast.co/bb#x.part1.rar")
        old = site._paste_text
        site._paste_text = lambda *_a, **_k: text
        try:
            hosts, blocked = site.resolve_paste_all("https://x/y#k")
        finally:
            site._paste_text = old
        self.assertEqual(list(hosts), ["fuckingfast"])
        self.assertIn("datanodes", blocked)


class DescribeBackoffTests(unittest.TestCase):
    """A failed --show-files must retry soon enough to be useful."""

    def test_backoff_starts_small_and_is_capped(self) -> None:
        import fg.torrent as mod

        h = mod.TorrentJob.__new__(mod.TorrentJob)
        h.dest = "/tmp"
        h._described = False
        h._describe_next = 0.0
        h.progress = mod.TorrentProgress()

        old_run, old_ctl = mod._run_show_files, mod._control_file
        mod._run_show_files = lambda *_a, **_k: ""
        mod._control_file = lambda _dest: "/tmp/info.torrent"
        self.addCleanup(setattr, mod, "_run_show_files", old_run)
        self.addCleanup(setattr, mod, "_control_file", old_ctl)

        first = None
        for _ in range(6):
            h._describe_next = 0.0
            h.describe()
            if first is None:
                first = h._describe_backoff
        self.assertLessEqual(first, 6.0, "first retry must not wait as long as 6s")
        self.assertLessEqual(h._describe_backoff, 10.0, "backoff ceiling is too long")


class BlockedMirrorHandlerTests(unittest.TestCase):
    """Deliver a blocked-mirror event through the real handler, no crash.

    The handler referenced a bare `game` and called `.set()` on the widget; both
    raised inside the Tk event loop, where the user just saw nothing happen.
    """

    def _page(self):
        import tkinter as tk
        from tkinter import ttk

        from fg import detail

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk tidak bisa membuka display: {exc}")
        self.addCleanup(root.destroy)
        for name in ("Title.TLabel", "H1.TLabel", "Meta.TLabel", "Go.TButton"):
            ttk.Style().configure(name)
        page = detail.GamePage(root, session=None, on_back=lambda: None,
                               on_download=lambda _d: None)
        page.pack(fill="both", expand=True)

        # The REAL Game dataclass, not a stand-in: a fake with a `magnet`
        # attribute passed while the app reads `magnets`, so the test proved
        # something the application never does.
        from fg import site as fgsite

        page.game = fgsite.Game(title="Only DataNodes", slug="only-datanodes",
                                url="https://fitgirl-repacks.site/only-datanodes/")
        page._seq += 1
        return root, page

    def _deliver(self, page, magnet):
        page.game.magnets = [magnet] if magnet else []
        page.events.put((page._seq, "parts",
                         {"hosts": {}, "blocked": ["datanodes", "filekeeper"]}))
        page.drain()

    def test_torrent_repack_steers_to_torrent(self) -> None:
        root, page = self._page()
        self._deliver(page, "magnet:?xt=urn:btih:abc")
        root.update()
        self.assertEqual(page._lane.get(), "torrent")
        self.assertIn("belum didukung", page.hint.cget("text"))

    def test_no_torrent_says_so_instead_of_offering_a_dead_end(self) -> None:
        root, page = self._page()
        self._deliver(page, "")
        root.update()
        self.assertNotEqual(page._lane.get(), "torrent")
        self.assertIn("tidak tersedia", page.hint.cget("text"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
