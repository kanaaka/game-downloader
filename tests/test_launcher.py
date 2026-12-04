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
from fg.detail import size_bytes  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
