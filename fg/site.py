"""FitGirl Repacks site access: search, game detail, mirror extraction.

Verified against the live site:
  * WP REST API at /wp-json/wp/v2/posts?search=... returns JSON, no Cloudflare issue
  * game pages expose mirror links directly in HTML (no paste needed for most titles)
  * FuckingFast links look like https://fuckingfast.co/<id>#<filename>
  * magnets look like href="magnet:?xt=urn:btih:..."
  * a few titles still route mirrors through paste.fitgirl-repacks.site
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from urllib.parse import quote

BASE = "https://fitgirl-repacks.site"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_RE_FF = re.compile(r"https://fuckingfast\.co/[A-Za-z0-9]+#[^\"'\s<]+")
_RE_MAGNET = re.compile(r"magnet:\?xt=urn:btih:[A-Za-z0-9]{20,}[^\"'\s<]*")
_RE_PASTE = re.compile(
    r"https://paste\.fitgirl-repacks\.site/\?([a-z0-9]{16})#([A-Za-z0-9]+)"
)
_RE_SIZE = re.compile(
    r"(?:Repack Size|Original Size)\s*:?\s*</?[^>]*>?\s*([0-9.]+\s*GB)", re.I
)


@dataclass
class Game:
    title: str
    slug: str
    url: str
    date: str = ""
    repack_size: str = ""
    parts: list[str] = field(default_factory=list)      # fuckingfast urls
    magnets: list[str] = field(default_factory=list)
    paste_urls: list[str] = field(default_factory=list)


def _get(url: str, session=None) -> str:
    if session is not None:
        r = session.get(url, timeout=40)
        r.raise_for_status()
        return r.text
    from curl_cffi import requests as cr

    r = cr.get(url, impersonate="chrome", headers=HEADERS, timeout=40)
    r.raise_for_status()
    return r.text


def search(query: str, limit: int = 25) -> list[dict]:
    """Search titles via the WordPress REST API. Returns light dicts.

    The WP `search=` parameter matches post *body text*, not titles, so a game
    name that merely appears inside a monthly digest outranks the actual game
    page. Verified 2026-12-03: `search=hollow knight` returned Maseylia plus
    seven digest posts. Strategy: try an exact title match first by turning the
    query into the slug the site would use, then fall back to `search=` and
    rank real game pages above digests.
    """
    import json

    fields = "id,slug,title,link,date"
    hits: list[dict] = []
    seen: set[str] = set()

    # 1) exact slug guess: "hollow knight" -> "hollow-knight"
    guess = re.sub(r"[^a-z0-9]+", "-", query.strip().lower()).strip("-")
    if guess:
        for probe in (guess, f"{guess}-v1"):
            url = (
                f"{BASE}/wp-json/wp/v2/posts?slug={quote(probe)}"
                f"&per_page=10&_fields={fields}"
            )
            try:
                posts = json.loads(_get(url))
            except Exception:
                posts = []
            if isinstance(posts, list):
                for p in posts:
                    if p.get("slug") in seen:
                        continue
                    seen.add(p["slug"])
                    hits.append(p)

    # 2) full-text fallback
    url = (
        f"{BASE}/wp-json/wp/v2/posts"
        f"?search={quote(query)}&per_page={limit}&_fields={fields}"
    )
    try:
        posts = json.loads(_get(url))
    except Exception:
        posts = []
    if isinstance(posts, list):
        for p in posts:
            if p.get("slug") in seen:
                continue
            seen.add(p["slug"])
            hits.append(p)

    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if len(w) > 2]

    def rank(p: dict) -> tuple:
        slug = p.get("slug", "")
        is_digest = slug.startswith("updates-digest")
        title = html.unescape(re.sub(r"<[^>]+>", "", p["title"]["rendered"])).lower()
        all_words = all(w in title or w in slug for w in words) if words else False
        return (is_digest, not all_words, slug)

    hits.sort(key=rank)

    out = []
    for p in hits:
        title = html.unescape(re.sub(r"<[^>]+>", "", p["title"]["rendered"]))
        out.append(
            {
                "title": title.strip(),
                "slug": p["slug"],
                "url": p.get("link", f"{BASE}/{p['slug']}/"),
                "date": p.get("date", "")[:10],
            }
        )
    return out[:limit]


def parse_game(html_text: str, slug: str, url: str | None = None) -> Game:
    title_m = re.search(r"<title>([^<]*)</title>", html_text)
    title = html.unescape(title_m.group(1)) if title_m else slug
    title = re.sub(r"\s*[-–]\s*FitGirl Repacks.*$", "", title).strip()

    parts: list[str] = []
    for m in _RE_FF.finditer(html_text):
        u = html.unescape(m.group(0))
        if u not in parts:
            parts.append(u)

    magnets: list[str] = []
    for m in _RE_MAGNET.finditer(html_text):
        u = html.unescape(m.group(0))
        if u not in magnets:
            magnets.append(u)

    pastes: list[str] = []
    for m in _RE_PASTE.finditer(html_text):
        u = f"https://paste.fitgirl-repacks.site/?{m.group(1)}#{m.group(2)}"
        if u not in pastes:
            pastes.append(u)

    size_m = _RE_SIZE.search(html_text)
    repack_size = size_m.group(1).replace(" ", "") if size_m else ""

    return Game(
        title=title,
        slug=slug,
        url=url or f"{BASE}/{slug}/",
        repack_size=repack_size,
        parts=parts,
        magnets=magnets,
        paste_urls=pastes,
    )


def resolve_paste(paste_url: str, session=None) -> list[str]:
    """Decrypt a PrivateBin mirror paste and pull fuckingfast part URLs out."""
    from . import privatebin

    base, key = privatebin.split_paste_url(paste_url)
    if not key:
        return []
    import json

    if session is not None:
        r = session.get(
            base,
            timeout=40,
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        raw = r.text
    else:
        from curl_cffi import requests as cr

        r = cr.get(
            base,
            impersonate="chrome",
            timeout=40,
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        )
        raw = r.text

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return []

    try:
        plain = privatebin.decrypt(payload, key)
    except ValueError:
        return []

    # plaintext is itself JSON with a "paste" field containing the markdown
    text = plain
    try:
        inner = json.loads(plain)
        if isinstance(inner, dict) and "paste" in inner:
            text = inner["paste"]
    except json.JSONDecodeError:
        pass

    found = _RE_FF.findall(text) if False else [
        u for u in re.findall(r"https://fuckingfast\.co/[A-Za-z0-9]+#[^\s\"'<>)]+", text)
    ]
    return found


def load_game(slug: str, session=None) -> Game:
    return parse_game(_get(f"{BASE}/{slug}/", session), slug)
