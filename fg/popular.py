"""The Home page's default shelf: the site's popular repacks, with covers.

`/pop-repacks/` lists 90 games on one page and — measured 2026-12-04 — every
card carries both the title and the cover image in the same fetch, so no
per-game request is needed. The list is cached for a few hours because it
changes at most daily and the page is ~120 KB.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from . import site

POPULAR_URL = "https://fitgirl-repacks.site/pop-repacks/"
CACHE_TTL = 6 * 3600          # seconds; a stale shelf is worse than a slow one
CACHE_NAME = "popular.json"


# --------------------------------------------------------------------------- #
# cache
# --------------------------------------------------------------------------- #
def cache_path(config_dir: str | os.PathLike[str]) -> str:
    return os.path.join(str(config_dir), "cache", CACHE_NAME)


def _age(now: float, fetched: Any) -> float:
    """Seconds since the cache was written; a junk timestamp counts as ancient.

    `float("abc")` and `float(10**400)` both raised here, in the shelf worker
    and outside its try block — Home stayed on "memuat…" forever.
    """
    try:
        stamp = float(fetched)
    except (TypeError, ValueError, OverflowError):
        return float("inf")
    if stamp != stamp or stamp in (float("inf"), float("-inf")):
        return float("inf")
    return now - stamp


def _read_cache(config_dir: str) -> dict[str, Any] | None:
    try:
        with open(cache_path(config_dir), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("games"), list):
        return None
    # The shelf renderer indexes each entry ("slug", "title"); a hand-edited or
    # half-written cache with a bare int in the list raised there, in the Tk
    # thread, and froze the UI. Drop what cannot be drawn.
    games = [g for g in data["games"]
             if isinstance(g, dict)
             and isinstance(g.get("slug"), str) and g["slug"]
             and isinstance(g.get("title"), str)]
    for g in games:
        # `cover` must be a url string or nothing: a number here reached
        # url.encode() in the cover worker and killed the whole thumbnail batch.
        if not isinstance(g.get("cover"), str):
            g["cover"] = ""
    if not games:
        return None
    data["games"] = games
    return data


def _write_cache(config_dir: str, games: list[dict], fetched: float) -> None:
    path = cache_path(config_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"fetched": fetched, "games": games}, fh)
        os.replace(tmp, path)
    except OSError:
        # A read-only config dir must not break the Home page.
        pass


# --------------------------------------------------------------------------- #
# fetch
# --------------------------------------------------------------------------- #
def parse(html: str) -> list[dict]:
    """Extract the popular cards. Kept separate so it can be tested offline."""
    return site.parse_popular(html)


def fetch(session=None) -> list[dict]:
    """Fetch the popular page. Always hits the network; `load` caches."""
    sess = session or site.make_session()
    resp = sess.get(POPULAR_URL, timeout=30)
    resp.raise_for_status()
    return parse(resp.text)


def load(config_dir: str, session=None, *, force: bool = False,
         now: float | None = None) -> tuple[list[dict], bool]:
    """Return (games, from_cache). Never raises: an offline start still shows a shelf."""
    now = time.time() if now is None else now
    cached = None if force else _read_cache(config_dir)
    if cached and _age(now, cached.get("fetched")) < CACHE_TTL:
        return list(cached["games"]), True
    try:
        games = fetch(session)
    except Exception:
        # Network down, site changed shape: fall back to whatever we had, even
        # expired. A shelf that is a day old beats an empty Home page.
        if cached:
            return list(cached["games"]), True
        return [], False
    if games:
        _write_cache(config_dir, games, now)
    elif cached:
        return list(cached["games"]), True
    return games, False
