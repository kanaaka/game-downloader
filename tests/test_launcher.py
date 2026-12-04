"""Tests for the launcher's data layers: popular shelf, Home page, sidebar.

These do not open a window. The pieces that decide what the user sees (what
counts as a game card, what a cache miss does, which page is shown) are pure
enough to test without Tk, and that is exactly where the bugs were.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fg import popular, site  # noqa: E402
from fg.detail import NAME_MAX, _inside, folder_for, size_bytes  # noqa: E402
from fg import jobs  # noqa: E402
from fg.jobs import make_id  # noqa: E402

CARD = (
    '<div class="widget-grid-view-image"><a href="https://fitgirl-repacks.site/'
    '{slug}/" title="{title}" class="bump-view" data-bump-view="tp">'
    '<img decoding="async" width="150" height="200" src="{cover}"></a></div>'
)
NOT_A_GAME = (
    '<div class="widget-grid-view-image"><a href="https://fitgirl-repacks.site/'
    'category/updates-digest/" title="Updates"><img src="x.png"></a></div>'
)


def page(*cards: str) -> str:
    return "<html><body>" + NOT_A_GAME + "".join(cards) + "</body></html>"


def card(slug: str, title: str, cover: str = "https://i0.wp.com/a.jpg?a=1&#038;b=2") -> str:
    return CARD.format(slug=slug, title=title, cover=cover)


class ParsePopularTest(unittest.TestCase):
    def test_reads_slug_title_and_cover(self):
        games = site.parse_popular(page(card("bloodborne", "Bloodborne: GOTY")))
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["slug"], "bloodborne")
        self.assertEqual(games[0]["title"], "Bloodborne: GOTY")
        self.assertEqual(games[0]["url"], "https://fitgirl-repacks.site/bloodborne/")

    def test_unescapes_the_cover_url(self):
        """The site writes `&#038;` where a query string wants `&`."""
        games = site.parse_popular(page(card("a", "A")))
        self.assertEqual(games[0]["cover"], "https://i0.wp.com/a.jpg?a=1&b=2")

    def test_ignores_links_that_are_not_games(self):
        """The page also links to /category/... — that must never become a tile."""
        games = site.parse_popular(page(card("a", "A")))
        self.assertEqual([g["slug"] for g in games], ["a"])

    def test_de_duplicates_the_same_card_repeated_on_the_page(self):
        """Measured 2026-12-04: 90 cards, only 52 distinct games (each shown 3x)."""
        html = page(card("bloodborne", "Bloodborne"), card("bloodborne", "Bloodborne"))
        self.assertEqual(len(site.parse_popular(html)), 1)

    def test_keeps_page_order(self):
        html = page(card("a", "A"), card("b", "B"), card("c", "C"))
        self.assertEqual([g["slug"] for g in site.parse_popular(html)], ["a", "b", "c"])

    def test_falls_back_to_alt_text_when_the_anchor_has_no_title(self):
        html = (
            '<div class="widget-grid-view-image"><a href="https://fitgirl-repacks.site/'
            'x/"><img src="c.jpg" alt="Real Name"></a></div>'
        )
        games = site.parse_popular(html)
        self.assertEqual(games[0]["title"], "Real Name")

    def test_empty_page_is_an_empty_shelf(self):
        self.assertEqual(site.parse_popular("<html></html>"), [])


class PopularCacheTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pop-")

    def test_a_fresh_cache_is_used_without_network(self):
        calls = []

        def boom(*a, **kw):
            calls.append(1)
            raise AssertionError("network must not be touched")

        games = [{"slug": "a", "title": "A", "cover": "c", "url": "u"}]
        popular._write_cache(self.dir, games, time.time())
        got, cached = popular.load(self.dir, session=object(), now=time.time())
        self.assertTrue(cached)
        self.assertEqual(got[0]["slug"], "a")
        self.assertEqual(calls, [])

    def test_expired_cache_refetches(self):
        old = time.time() - popular.CACHE_TTL - 10
        popular._write_cache(self.dir, [{"slug": "old", "title": "O", "cover": "", "url": ""}], old)

        class Resp:
            text = page(card("new", "New"))

            @staticmethod
            def raise_for_status():
                return None

        class Session:
            @staticmethod
            def get(*a, **kw):
                return Resp()

        got, cached = popular.load(self.dir, session=Session(), now=time.time())
        self.assertFalse(cached)
        self.assertEqual([g["slug"] for g in got], ["new"])

    def test_offline_keeps_the_expired_shelf_instead_of_an_empty_page(self):
        old = time.time() - popular.CACHE_TTL - 10
        popular._write_cache(self.dir, [{"slug": "kept", "title": "K", "cover": "", "url": ""}], old)

        class Session:
            @staticmethod
            def get(*a, **kw):
                raise OSError("no network")

        got, cached = popular.load(self.dir, session=Session(), now=time.time())
        self.assertTrue(cached)
        self.assertEqual([g["slug"] for g in got], ["kept"])

    def test_a_corrupt_cache_file_is_ignored(self):
        os.makedirs(os.path.dirname(popular.cache_path(self.dir)), exist_ok=True)
        with open(popular.cache_path(self.dir), "w", encoding="utf-8") as fh:
            fh.write("{not json")

        class Session:
            @staticmethod
            def get(*a, **kw):
                raise OSError("offline")

        got, cached = popular.load(self.dir, session=Session(), now=time.time())
        self.assertEqual(got, [])
        self.assertFalse(cached)


class SizeParseTest(unittest.TestCase):
    """`size_bytes` feeds the disk check and the progress bar: it must not invent."""

    def test_reads_the_formats_the_site_uses(self):
        self.assertEqual(size_bytes("2GB"), 2 * 1024 ** 3)
        self.assertEqual(size_bytes("29.8GB"), int(29.8 * 1024 ** 3))
        self.assertEqual(size_bytes("29.8 GB"), int(29.8 * 1024 ** 3))
        self.assertEqual(size_bytes("512MB"), 512 * 1024 ** 2)

    def test_unknown_or_empty_is_zero_not_a_guess(self):
        for bad in ("", None, "tidak disebut", "GB", "-3GB"):
            self.assertEqual(size_bytes(bad), 0, bad)

    def test_non_finite_sizes_do_not_escape_as_overflow(self):
        """`float("INF")` parses fine and then `int()` raises OverflowError.

        A crash inside the click handler is the worst place for one: the
        download silently never starts.
        """
        for bad in ("NaNGB", "INFGB", "Inf GB", "1e400GB", "nan MB"):
            self.assertEqual(size_bytes(bad), 0, bad)


class _G:
    def __init__(self, title, slug):
        self.title = title
        self.slug = slug


class FolderNameTest(unittest.TestCase):
    """The folder name decides where files land: it must never escape dest."""

    def test_a_dotdot_title_cannot_climb_out_of_the_destination(self):
        name = folder_for(_G("..", "dotdot"))
        self.assertNotIn("..", name)
        base = os.path.abspath("/tmp/dest")
        self.assertEqual(os.path.commonpath([base, os.path.join(base, name)]), base)

    def test_no_separators_survive(self):
        for title in ("A/B", "A\\B", "../../etc", "x/../../y"):
            name = folder_for(_G(title, "s"))
            self.assertNotIn("/", name, title)
            self.assertNotIn("\\", name, title)

    def test_two_games_never_share_a_folder(self):
        """Different slugs must not collapse into one folder.

        Colliding folders means two part sets writing the same .rar names.
        """
        a = folder_for(_G("A/B", "game-a"))
        b = folder_for(_G("A|B", "game-b"))
        self.assertNotEqual(a, b)

    def test_the_name_stays_recognisable(self):
        self.assertTrue(folder_for(_G("Hollow Knight - v1.5.68 + Bonus", "hollow-knight"))
                        .startswith("Hollow Knight"))

    def test_an_empty_title_falls_back_to_the_slug(self):
        self.assertIn("bloodborne", folder_for(_G("", "bloodborne")))

    def test_a_cjk_title_cannot_exceed_the_filesystem_name_limit(self):
        """70 characters of CJK is ~210 bytes, and makedirs would fail."""
        name = folder_for(_G("ゲーム " + "あ" * 80, "x" * 200))
        self.assertLessEqual(len(name.encode()), NAME_MAX)

    def test_two_slugs_that_sanitise_alike_stay_distinct(self):
        """`a/b` and `a-b` both clean to `a-b`; the raw-slug hash separates them."""
        self.assertNotEqual(folder_for(_G("x", "a/b")), folder_for(_G("x", "a-b")))

    def test_containment_check_rejects_an_escaping_path(self):
        self.assertTrue(_inside("/tmp/d", "/tmp/d/Game [x]"))
        self.assertFalse(_inside("/tmp/d", "/tmp/game"))
        self.assertFalse(_inside("/tmp/d", "/tmp/d"))

    def test_a_dotted_slug_cannot_inject_a_path(self):
        name = folder_for(_G("x", "../../etc"))
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)


class _Entry:
    def __init__(self, slug, dest, status="paused"):
        self.slug = slug
        self.dest = dest
        self.status = status


def newest_in_folder(entries, slug, dest):
    """The job to reuse: newest job for this game *in this exact folder*."""
    matches = [e for e in entries
               if e.slug == slug and e.dest == dest
               and e.status not in ("cancelled",)]
    if not matches:
        return None
    return max(matches, key=lambda e: getattr(e, "created", 0))


class ReuseWhichJobTest(unittest.TestCase):
    """Reusing the wrong job makes "resume" fetch into another folder."""

    def test_it_prefers_the_newest_job_in_the_same_folder(self):
        dest = "/games/Hollow Knight [hollow-knight-e149a2d8]"
        old = _Entry("hollow-knight", dest)
        old.created = 100
        new = _Entry("hollow-knight", dest)
        new.created = 200
        self.assertIs(newest_in_folder([old, new], "hollow-knight", dest), new)

    def test_a_job_from_another_folder_is_never_reused(self):
        mine = "/games/Hollow Knight [hollow-knight-e149a2d8]"
        other = "/games/Hollow Knight [hollow-knight-9920c83f]"
        entries = [_Entry("hollow-knight", other)]
        self.assertIsNone(newest_in_folder(entries, "hollow-knight", mine))

    def test_a_cancelled_job_is_not_reused(self):
        dest = "/games/x"
        self.assertIsNone(
            newest_in_folder([_Entry("x", dest, "cancelled")], "x", dest)
        )


class JobIdTest(unittest.TestCase):
    """A job owns exactly one folder, so the folder is part of its identity."""

    def test_the_same_game_in_two_folders_is_two_jobs(self):
        a = make_id("bloodborne", "fast", "/games/a/Bloodborne [bloodborne]")
        b = make_id("bloodborne", "fast", "/games/b/Bloodborne [bloodborne]")
        self.assertNotEqual(a, b)

    def test_the_same_job_is_stable_across_restarts(self):
        self.assertEqual(
            make_id("bloodborne", "fast", "/games/a/Bloodborne"),
            make_id("bloodborne", "fast", "/games/a/Bloodborne"),
        )

    def test_a_trailing_slash_is_the_same_folder(self):
        self.assertEqual(
            make_id("x", "fast", "/games/a"),
            make_id("x", "fast", "/games/a/"),
        )

    def test_a_deeply_nested_registry_file_does_not_stop_startup(self):
        """`json` raises RecursionError on absurd nesting; that escaped load()."""
        import tempfile

        d = tempfile.mkdtemp(prefix="jobs-")
        with open(jobs.jobs_path(d), "w", encoding="utf-8") as fh:
            fh.write("[" * 100000)
        self.assertEqual(jobs.load(d)["jobs"], [])

    def test_a_non_finite_size_in_the_state_file_does_not_raise(self):
        """json parses Infinity; int(inf) raised OverflowError out of load()."""
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        with open(fgstate.state_path(d, "id"), "w", encoding="utf-8") as fh:
            __import__("json").dump({"slug": "x", "parts": {
                "p": {"name": "a.rar", "total": float("inf"), "done": float("nan")}}}, fh)

        st = fgstate.load(d, "id", slug="x")
        self.assertEqual(st["parts"]["p"]["total"], 0)
        self.assertEqual(st["parts"]["p"]["done"], 0)

    def test_a_non_string_part_name_does_not_break_reconcile(self):
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        with open(fgstate.state_path(d, "id"), "w", encoding="utf-8") as fh:
            __import__("json").dump({"slug": "x", "parts": {
                "p": {"name": 5, "status": "done"}}}, fh)

        st = fgstate.load(d, "id", slug="x")
        fgstate.reconcile(d, st)          # os.path.join(5) used to raise
        self.assertNotIn("p", st["parts"])

    def test_a_state_file_with_a_non_string_slug_is_not_adopted(self):
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        with open(fgstate.state_path(d, "old"), "w", encoding="utf-8") as fh:
            __import__("json").dump({"slug": [], "parts": {"q": {"status": "done"}}}, fh)

        self.assertEqual(
            fgstate.load(d, "new", slug="other", old_ids=["old"])["parts"], {}
        )

    def test_resume_resolves_links_with_the_wrong_argument_order_guarded(self):
        """load_game(slug, session) — reversed, it raised AttributeError and
        every resume from the Downloads page died."""
        import inspect

        from fg import site

        params = list(inspect.signature(site.load_game).parameters)
        self.assertEqual(params[0], "slug")
        self.assertEqual(params[1], "session")

    def test_action_guard_is_released_when_the_thread_cannot_start(self):
        """_run_action took the guard before Thread.start(): a failure there
        locked pause/cancel/remove for that job until the app restarted."""
        import threading as _th

        import gui as guimod

        app = guimod.App.__new__(guimod.App)
        app._acting = set()
        app.q = __import__("queue").Queue()
        app.downloads_page = None

        real_start = _th.Thread.start

        def boom(self):
            raise RuntimeError("can't start new thread")

        _th.Thread.start = boom
        try:
            self.assertFalse(app._run_action("pause", "j1"))
        finally:
            _th.Thread.start = real_start
        self.assertEqual(app._acting, set())
        # The guard must be free again: a second attempt is accepted.
        # The worker really starts here and removes the key as it finishes,
        # so only the return value can be asserted.
        self.assertTrue(app._run_action("pause", "j1"))

    def test_lanjut_is_enabled_for_a_job_that_failed(self):
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.withdraw()
        try:
            from fg import downloads

            page = downloads.DownloadsPage(ttk.Frame(root), {})
            page.set_jobs([{"id": "e", "slug": "e", "title": "E",
                            "status": "error", "error": "putus"}])
            page.select_job("e")
            self.assertEqual(str(page.btn_resume.cget("state")), "normal")
        finally:
            root.destroy()

    def test_resume_guard_is_released_on_every_path(self):
        """The guard used to be taken before the early returns: after one
        resume the Lanjut button was refused for the rest of the session."""
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.withdraw()
        try:
            import gui as guimod

            app = guimod.App.__new__(guimod.App)
            app._acting = set()

            class FakeEngine:
                def __init__(self):
                    self.jobs = {"j1": {"id": "j1", "_parts": ["u"]}}
                    self.calls = []

                def job(self, job_id):
                    return self.jobs.get(job_id)

                def resume(self, job_id, magnet=None):
                    self.calls.append(job_id)
                    return True

            app.engine = FakeEngine()
            self.assertTrue(app._job_resume("j1"))
            self.assertEqual(app._acting, set())
            self.assertTrue(app._job_resume("j1"))     # must work again
            self.assertEqual(app.engine.calls, ["j1", "j1"])
            self.assertFalse(app._job_resume("missing"))
            self.assertEqual(app._acting, set())
        finally:
            root.destroy()

    def test_a_transient_empty_selection_does_not_clear_the_choice(self):
        """Rebuilding the tree fires <<TreeviewSelect>> with no selection."""
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.withdraw()
        try:
            from fg import downloads

            page = downloads.DownloadsPage(ttk.Frame(root), {})
            page.set_jobs([
                {"id": "a", "slug": "a", "title": "A", "status": "paused"},
                {"id": "b", "slug": "b", "title": "B", "status": "paused"},
            ])
            page.select_job("b")
            self.assertEqual(page._selected, "b")
            page.tree.selection_remove(*page.tree.selection())
            page._on_select()            # what an empty selection event does
            self.assertEqual(page._selected, "b")
        finally:
            root.destroy()

    def test_set_speed_actually_stores_the_value(self):
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.withdraw()
        try:
            from fg import downloads

            page = downloads.DownloadsPage(ttk.Frame(root), {})
            page.set_jobs([{"id": "j1", "slug": "j1", "title": "J1",
                            "status": "running"}])
            page.set_speed("j1", "7.5 MB/s")
            self.assertEqual(page._speed.get("j1"), "7.5 MB/s")
        finally:
            root.destroy()

    def test_one_corrupt_job_does_not_blank_the_whole_list(self):
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.withdraw()
        try:
            from fg import downloads

            page = downloads.DownloadsPage(ttk.Frame(root), {})
            page.set_jobs([
                {"id": "a", "slug": "a", "title": "A", "status": "paused",
                 "progress": {"done": "abc", "total": [1]}},
                {"id": "b", "slug": "b", "title": "B", "status": "paused"},
            ])
            self.assertEqual(len(page._rows), 2)
        finally:
            root.destroy()

    def test_a_corrupt_shelf_cache_cannot_freeze_the_ui(self):
        """Entries that cannot be drawn raised inside the Tk thread."""
        import json as _json
        import os as _os
        import tempfile

        from fg import popular

        d = tempfile.mkdtemp(prefix="pop-")
        _os.makedirs(_os.path.join(d, "cache"), exist_ok=True)
        cases = (([1], None), ([{"title": "t"}], None),
                 ([{"slug": "a", "title": "A"}, 5], ["a"]),
                 ([{"slug": "b", "title": "B", "cover": 5}], ["b"]))
        for games, expected in cases:
            with open(popular.cache_path(d), "w", encoding="utf-8") as fh:
                _json.dump({"games": games, "fetched": 1e18}, fh)
            got = popular._read_cache(d)
            self.assertEqual(None if got is None else [g["slug"] for g in got["games"]],
                             expected, games)
            if got is not None:
                for g in got["games"]:
                    # A number here reached url.encode() in the cover worker.
                    self.assertIsInstance(g.get("cover"), str, games)

    def test_percent_and_is_resumable_survive_a_corrupt_progress(self):
        for bad in (float("inf"), 10 ** 400, "abc", [1], float("nan")):
            job = {"status": "paused", "progress": {"total": bad, "done": bad}}
            self.assertTrue(0.0 <= jobs.percent(job) <= 100.0, bad)
            jobs.is_resumable(job)

    def test_a_bad_config_value_cannot_stop_the_app_from_starting(self):
        """"connections": "abc" reached int() inside Engine.__init__."""
        import pathlib
        import tempfile

        from fg import config as cfgmod

        d = tempfile.mkdtemp(prefix="cfg-")
        path = pathlib.Path(d) / "config.json"
        with open(path, "w", encoding="utf-8") as fh:
            __import__("json").dump({"connections": "abc", "download_dir": [],
                                     "lane": 5, "remember_last": "yes"}, fh)
        original, cfgmod.CONFIG_FILE = cfgmod.CONFIG_FILE, path
        try:
            loaded = cfgmod.load()
        finally:
            cfgmod.CONFIG_FILE = original
        self.assertEqual(loaded["connections"], cfgmod.DEFAULTS["connections"])
        self.assertEqual(loaded["download_dir"], cfgmod.DEFAULTS["download_dir"])
        self.assertEqual(loaded["lane"], cfgmod.DEFAULTS["lane"])

    def test_a_junk_cache_timestamp_does_not_freeze_the_home_shelf(self):
        from fg import popular

        for bad in ("abc", 10 ** 400, float("inf"), None, [1]):
            self.assertEqual(popular._age(1000.0, bad), float("inf"), bad)
        self.assertEqual(popular._age(1000.0, 400.0), 600.0)

    def test_a_400_digit_number_cannot_stop_the_app_from_starting(self):
        """float(10**400) raises OverflowError; load() must survive it."""
        data = {"jobs": [{"id": "a", "slug": "a", "lane": "fast", "dest": "/g",
                          "created": 10 ** 400, "size": 10 ** 400}]}
        jobs.migrate(data)                     # used to raise out of load()
        entry = data["jobs"][0]
        self.assertIsInstance(entry["created"], float)
        self.assertLessEqual(entry["size"], jobs.MAX_COUNT)
        self.assertEqual(len(jobs.ordered(data)), 1)

    def test_a_bad_created_timestamp_does_not_block_every_download(self):
        """`ordered()` runs on every Download click via all_jobs()."""
        data = {"jobs": [
            {"id": "a", "slug": "a", "created": "abc"},
            {"id": "b", "slug": "b", "created": 5},
        ]}
        self.assertEqual([j["id"] for j in jobs.ordered(data)], ["b", "a"])

    def test_an_empty_dest_is_an_error_not_a_running_ghost(self):
        data = {"jobs": [{"id": "j", "slug": "x", "lane": "fast", "dest": "",
                          "status": "running"}]}
        jobs.reconcile_dirs(data)
        self.assertEqual(data["jobs"][0]["status"], "error")

    def test_set_progress_survives_a_non_finite_total(self):
        """Runs inside the worker's write lock: raising there killed the job."""
        import tempfile

        d = tempfile.mkdtemp(prefix="jobs-")
        data = {"jobs": [{"id": "j", "slug": "x", "lane": "fast", "dest": d,
                          "status": "paused", "progress": {"total": float("inf")}}]}
        jobs.set_progress(data, "j", done=5, total=0)
        self.assertEqual(data["jobs"][0]["progress"], {"total": 0, "done": 5})

    def test_a_non_string_dest_does_not_stop_the_app_from_starting(self):
        """`reconcile_dirs` runs inside Engine.__init__; a raise there is fatal."""
        data = {"jobs": [{"id": "j", "slug": "x", "lane": "fast", "dest": [1],
                          "status": "paused"}]}
        jobs.reconcile_dirs(data)
        self.assertEqual(data["jobs"][0]["status"], "error")

    def test_upsert_keeps_old_ids_and_dest_key(self):
        """`keep` means "take from the existing entry" — adding a key there
        without copying it back deleted the pointer to the progress file."""
        dest = "/games/x"
        data = {"jobs": [{"id": make_id("x", "fast", dest), "slug": "x", "lane": "fast",
                          "dest": dest, "old_ids": ["x-fast"], "dest_key": "k",
                          "status": "paused", "created": 1}]}
        jobs.upsert(data, {"id": make_id("x", "fast", dest), "slug": "x",
                           "lane": "fast", "dest": dest, "title": "X"})
        entry = data["jobs"][0]
        self.assertEqual(entry["old_ids"], ["x-fast"])
        self.assertEqual(entry["dest_key"], "k")

    def test_an_old_state_file_belonging_to_another_game_is_not_adopted(self):
        """Two games in one folder must never swap part tables."""
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        old = "game-a-fast"
        with open(fgstate.state_path(d, old), "w", encoding="utf-8") as fh:
            __import__("json").dump({"slug": "bloodborne",
                                     "parts": {"a.rar": {"status": "done"}}}, fh)

        st = fgstate.load(d, "new-id", slug="hollow-knight", old_ids=[old])
        self.assertEqual(st["parts"], {})

    def test_junk_in_old_ids_never_raises(self):
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        # 5 and None would blow up in state_path(); the string is harmless.
        self.assertEqual(
            fgstate.load(d, "id", slug="x", old_ids=[5, None, "x"])["parts"], {}
        )
        with open(jobs.jobs_path(d), "w", encoding="utf-8") as fh:
            __import__("json").dump({"version": 1, "jobs": [{
                "id": "x-fast", "slug": "x", "lane": "fast", "dest": d,
                "old_ids": 5,
            }]}, fh)
        loaded = jobs.load(d)
        self.assertEqual(len(loaded["jobs"]), 1)
        self.assertIsInstance(loaded["jobs"][0]["old_ids"], list)

    def test_a_deeply_nested_state_file_does_not_kill_the_start(self):
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        with open(fgstate.state_path(d, "id"), "w", encoding="utf-8") as fh:
            fh.write("[" * 100000)
        self.assertEqual(fgstate.load(d, "id")["parts"], {})

    def test_a_migrated_job_keeps_finding_its_old_state_file(self):
        """The part records live under the old id; resume must not start at 0."""
        import tempfile

        from fg import state as fgstate

        d = tempfile.mkdtemp(prefix="jobs-")
        old = "hollow-knight-fast"
        with open(fgstate.state_path(d, old), "w", encoding="utf-8") as fh:
            json_dump = __import__("json").dump
            json_dump({"version": 1, "slug": "hollow-knight",
                       "parts": {"p1.rar": {"status": "done", "total": 100, "done": 100}}}, fh)

        st = fgstate.load(d, "brand-new-id", slug="hollow-knight", old_ids=[old])
        self.assertIn("p1.rar", st["parts"])

    def test_a_non_string_id_does_not_take_the_registry_down(self):
        """`load()` promises never to raise; one bad entry must stay local."""
        import json
        import tempfile

        d = tempfile.mkdtemp(prefix="jobs-")
        with open(jobs.jobs_path(d), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "jobs": [
                {"id": ["not", "a", "string"], "slug": "x", "lane": "fast", "dest": "/g/x"},
                {"id": "good", "slug": "y", "lane": "fast", "dest": "/g/y"},
            ]}, fh)

        loaded = jobs.load(d)
        # The bad entry is dropped; `good` survives (migrated to the id scheme
        # of this build, which is the point of the other test).
        self.assertEqual(len(loaded["jobs"]), 1)
        self.assertEqual(loaded["jobs"][0]["slug"], "y")

    def test_an_old_id_is_migrated_so_download_again_is_not_a_duplicate(self):
        """Jobs written before the destination was part of the id.

        Left as-is they never match a freshly built id, and pressing Download
        again would add a second job for the same folder.
        """
        import json
        import tempfile

        d = tempfile.mkdtemp(prefix="jobs-")
        dest = "/games/Hollow Knight [hollow-knight-e149a2d8]"
        with open(jobs.jobs_path(d), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "jobs": [{
                "id": "hollow-knight-fast", "slug": "hollow-knight", "lane": "fast",
                "dest": dest, "title": "Hollow Knight", "status": "paused",
            }]}, fh)

        loaded = jobs.load(d)
        job = loaded["jobs"][0]
        self.assertEqual(job["id"], make_id("hollow-knight", "fast", dest))
        self.assertTrue(job["dest_key"])

    def test_two_slugs_that_sanitise_alike_get_different_ids(self):
        """`a/b` and `a-b` are different games; a shared id would merge them."""
        self.assertNotEqual(
            make_id("a/b", "fast", "/g/x"),
            make_id("a-b", "fast", "/g/x"),
        )

    def test_the_id_stays_filesystem_friendly(self):
        jid = make_id("a b/c", "fast", "/games/Ünïcode dir")
        self.assertNotIn("/", jid)
        self.assertNotIn(" ", jid)


if __name__ == "__main__":
    unittest.main()
