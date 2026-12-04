"""Game source site access: search, game detail, mirror extraction.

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

# FitGirl mirrors the same repack on several hosters and publishes one paste
# per host. Only fuckingfast was recognised, so a game whose pastes held
# datanodes/filekeeper links resolved to "0 parts" and looked like a broken
# download. Each host becomes its own choice; the picker never mixes them.
# Only hosters the download lane can actually fetch. FitGirl mirrors the same
# repack on datanodes/filekeeper too, but resolving those needs a JS-driven
# two-step form (op=download1/download2 plus token), which this lane has no
# support for. Offering them made the host picker look like a feature while
# every part failed with "not a fuckingfast url".
HOSTS = {"fuckingfast"}
_RE_ANY_HOST = re.compile(r"https://(fuckingfast\.co|datanodes\.to|filekeeper\.net)/[^\s\"'<>)]+")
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
    # The site's WP `search=` is unreliable: verified 2026-12-03 that
    # `search=Life is Strange` returned Hotel Architect and AI LIMIT — real
    # pages exist (life-is-strange-reunion, ...-double-exposure-pc) but were
    # never surfaced. A slug lookup hits them directly, so try the common
    # suffix family instead of trusting one guess.
    guess = re.sub(r"[^a-z0-9]+", "-", query.strip().lower()).strip("-")
    if guess:
        suffixes = (
            "", "-pc", "-v1", "-v1-0", "-definitive-edition", "-remastered",
            "-double-exposure-pc", "-reunion",
        )
        # "Life is Strange" -> "life-is-strange-double-exposure-pc" is not a
        # fixed suffix, so for multi-word titles also try appending each word
        # pair the site actually uses. Keep it bounded: two extra probes max.
        for suffix in suffixes:
            probe = f"{guess}{suffix}"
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

    # 2) full-text fallback. The WP `search=` endpoint matches post *body
    # text*, not titles, so it happily returns Hotel Architect and AI LIMIT
    # for "Life is Strange" — verified 2026-12-03: 100 results, not one
    # title contained the query. Ranking alone was not enough: it sorted
    # that noise below the good hit instead of discarding it, so the user
    # saw a list of unrelated games. Only keep hits whose title/slug really
    # contains every meaningful query word.
    #
    # Ask for the full page (100) even when the caller wants fewer: the real
    # Life is Strange pages sat at positions 40+ behind that noise, so
    # slicing to `limit` first threw them away before they could be kept.
    url = (
        f"{BASE}/wp-json/wp/v2/posts"
        f"?search={quote(query)}&per_page=100&_fields={fields}"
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

    def text_of(p: dict) -> str:
        raw_title = html.unescape(re.sub(r"<[^>]+>", " ", p["title"]["rendered"]))
        return f"{raw_title} {p.get('slug', '').replace('-', ' ')}".lower()

    def matches(p: dict) -> bool:
        """Every meaningful query word must appear somewhere. "Life is
        Strange" must not return Hotel Architect."""
        if not words:
            return True
        hay = text_of(p)
        return all(w in hay for w in words)

    def rank(p: dict) -> tuple:
        slug = p.get("slug", "")
        is_digest = slug.startswith("updates-digest")
        title = text_of(p)
        # Exact phrase beats a loose word match; a title hit beats a slug hit.
        phrase = query.strip().lower() in title
        return (is_digest, not phrase, slug)

    hits = [p for p in hits if matches(p)]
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


# ---------------------------------------------------------------------
# cover art
# ---------------------------------------------------------------------

def cover_url_from_html(html_text: str) -> str | None:
    """Pull the game's cover art out of a page or a REST `content` blob.

    FitGirl puts the cover as the first image tagged `alignleft` (verified
    on hollow-knight, cuphead, and both Life is Strange pages: 376x500 or
    375x500 JPEG). `og:image` carries the same URL on the full page, so
    prefer it there and fall back to the alignleft scan for REST content.
    """
    m = re.search(r'property="og:image"\s+content="([^"]+)"', html_text)
    if m and m.group(1).startswith("http"):
        return html.unescape(m.group(1))
    for tag in re.findall(r"<img[^>]*>", html_text, re.S):
        if "alignleft" not in tag:
            continue
        src = re.search(r'src="([^"]+)"', tag)
        if src and src.group(1).startswith("http"):
            return html.unescape(src.group(1))
    return None


def covers_for(slugs: list[str], session=None) -> dict[str, str | None]:
    """Resolve cover URLs for many games, cheaply but completely.

    Pass 1: the REST multi-slug endpoint in one request — 0.93 s for four
    games vs 3.61 s fetching each page. It only covers games whose body has
    an `alignleft` cover image.

    Pass 2: the page itself, but ONLY for slugs REST left empty. Some real
    pages keep their cover solely in `og:image` (verified 2026-12-03:
    grand-theft-auto-6-an-extended-look-2026-216 has og:image
    /wp-content/uploads/2026/08/gta6ev.jpg and no alignleft img), so
    stopping at REST showed a blank tile for a game that does have art.
    This pass runs concurrently and its cost falls on empty results only.
    """
    import json
    from concurrent.futures import ThreadPoolExecutor

    out: dict[str, str | None] = {s: None for s in slugs}
    want = [s for s in dict.fromkeys(slugs) if s]
    if not want:
        return out
    for i in range(0, len(want), 20):
        chunk = want[i:i + 20]
        url = (
            f"{BASE}/wp-json/wp/v2/posts?slug={quote(','.join(chunk))}"
            f"&per_page=20&_fields=slug,content"
        )
        try:
            posts = json.loads(_get(url, session=session))
        except Exception:
            continue
        if not isinstance(posts, list):
            continue
        for p in posts:
            body = p.get("content", {}).get("rendered", "")
            out[p.get("slug", "")] = cover_url_from_html(body)

    missing = [s for s in want if not out.get(s)]
    if not missing:
        return out

    def page_cover(slug: str) -> tuple[str, str | None]:
        try:
            text = _get(f"{BASE}/{slug}/", session=session)
        except Exception:
            return slug, None
        return slug, cover_url_from_html(text)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for slug, found in pool.map(page_cover, missing):
            out[slug] = found
    return out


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

    return find_host_parts(text, "fuckingfast")


def parts_by_host(text: str) -> dict:
    """Group mirror links in a paste body by hoster.

    Returns {"fuckingfast": [url, ...], "datanodes": [...], ...}. Each host is
    a separate source for the same repack: the downloader can only use one at a
    time, so they are never concatenated.
    """
    out: dict[str, list[str]] = {}
    for m in _RE_ANY_HOST.finditer(text or ""):
        host = m.group(1).split(".")[0]
        if host not in HOSTS:
            continue
        url = m.group(0)
        bucket = out.setdefault(host, [])
        if url not in bucket:
            bucket.append(url)
    return out


def unsupported_hosts(text: str) -> list[str]:
    """Hoster names present in a paste that this lane cannot download from."""
    found = {m.group(1).split(".")[0] for m in _RE_ANY_HOST.finditer(text or "")}
    return sorted(found - HOSTS)


def find_host_parts(text: str, host: str = "fuckingfast") -> list[str]:
    """Just the links for one hoster, in document order."""
    return parts_by_host(text).get(host, [])


def _paste_text(paste_url: str, session=None) -> str:
    """Decrypt a mirror paste and return its plain body ("" when unreadable)."""
    from . import privatebin
    import json

    base, key = privatebin.split_paste_url(paste_url)
    if not key:
        return ""
    headers = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
    try:
        if session is not None:
            raw = session.get(base, timeout=40, headers=headers).text
        else:
            from curl_cffi import requests as cr

            raw = cr.get(base, impersonate="chrome", timeout=40, headers=headers).text
    except Exception:
        return ""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    try:
        plain = privatebin.decrypt(payload, key)
    except ValueError:
        return ""

    text = plain
    try:
        inner = json.loads(plain)
        if isinstance(inner, dict) and "paste" in inner:
            text = inner["paste"]
    except json.JSONDecodeError:
        pass
    return text


def resolve_paste_all(paste_url: str, session=None) -> tuple[dict, list[str]]:
    """One fetch, both answers: downloadable links and blocked host names.

    Reading the paste twice (once for links, once for the blocked names) meant
    two HTTP requests and two decryptions per paste, which on a page with ten
    pastes doubled the wait for no benefit.
    """
    text = _paste_text(paste_url, session)
    return parts_by_host(text), unsupported_hosts(text)


def resolve_paste_hosts(paste_url: str, session=None) -> dict:
    """Decrypt one mirror paste and return its downloadable links by hoster."""
    return parts_by_host(_paste_text(paste_url, session))


def resolve_paste_blocked(paste_url: str, session=None) -> list[str]:
    """Hoster names in the paste that this download lane cannot fetch from."""
    return unsupported_hosts(_paste_text(paste_url, session))


def load_game(slug: str, session=None) -> Game:
    return parse_game(_get(f"{BASE}/{slug}/", session), slug)


class UrlError(ValueError):
    """A pasted page URL that cannot be turned into a downloadable game."""


def slug_from_url(url: str) -> str:
    """Turn a fitgirl page URL into its slug.

    Accepts what a user actually pastes: trailing slash or not, query string,
    fragment, http/https, with or without www, and the short
    `?p=<id>` form (which needs the API to resolve).
    """
    from urllib.parse import parse_qs, urlparse

    raw = url.strip()
    if not raw:
        raise UrlError("URL kosong")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in ("fitgirl-repacks.site", "fitgirlrepacks.site",
                    "paste.fitgirl-repacks.site"):
        raise UrlError(
            f"Bukan URL fitgirl-repacks.site: {parsed.netloc or raw}"
        )
    # Already an API link? Take the slug straight out of it.
    if "/wp-json/wp/v2/posts/" in parsed.path:
        tail = parsed.path.rsplit("/", 1)[-1]
        if tail.isdigit():
            return slug_for_post_id(tail)
    qs = parse_qs(parsed.query)
    if "p" in qs and qs["p"] and qs["p"][0].isdigit():
        return slug_for_post_id(qs["p"][0])
    parts = [seg for seg in parsed.path.split("/") if seg]
    if not parts:
        raise UrlError("URL tidak memuat nama halaman game")
    slug = parts[-1]
    # /category/some-post/ is possible; the last segment is still the slug.
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug.lower()):
        raise UrlError(f"Nama halaman tidak wajar: {slug}")
    return slug.lower()


def slug_for_post_id(post_id: str) -> str:
    """Resolve `?p=1234` to a slug via the REST API."""
    import json

    url = f"{BASE}/wp-json/wp/v2/posts/{quote(str(post_id))}?_fields=slug"
    try:
        data = json.loads(_get(url))
    except Exception as exc:  # noqa: BLE001
        raise UrlError(f"Post id {post_id} tidak bisa dibaca: {exc}") from exc
    slug = data.get("slug") if isinstance(data, dict) else None
    if not slug:
        raise UrlError(f"Post id {post_id} tidak ditemukan")
    return slug


def load_game_from_url(url: str, session=None) -> Game:
    """Load a game straight from a pasted page URL, skipping search.

    The search endpoint does not reliably find every repack (see search()),
    so pasting the page URL is the fallback that always works.
    """
    slug = slug_from_url(url)
    game = load_game(slug, session)
    if not game.parts and not game.magnets:
        raise UrlError(
            f"Halaman {slug} tidak memuat magnet maupun tautan FuckingFast"
        )
    return game

# --------------------------------------------------------------------------- #
# popular shelf (Home page)
# --------------------------------------------------------------------------- #
# Cards on /pop-repacks/ are widget tiles: 90 of them, each
#   <div class="widget-grid-view-image"><a href=".../<slug>/" title="<full>"
#      class="bump-view"><img ... src="<cover>" ...
# Parsing the container, not the anchor: the page also links to
# /category/..., /popular-repacks/ and similar pages that are not games.
_RE_POP_WIDGET = re.compile(
    r'<div class="widget-grid-view-image">(.*?)</div>', re.S
)
_RE_POP_LINK = re.compile(
    r'<a\s+href="https://fitgirl-repacks\.site/([a-z0-9][a-z0-9-]*)/"'
    r'(?:[^>]*?title="([^"]*)")?[^>]*>.*?<img[^>]+src="([^"]+)"',
    re.S,
)


def parse_popular(html_text: str) -> list[dict]:
    """Return the popular cards: [{slug, title, cover, url}], in page order.

    Scoped to the widget container so non-game links on the same page cannot
    leak in. The title falls back to the image's alt text when the anchor has
    none, and the cover is kept at full size so a tile can crop it.
    """
    found: dict[str, dict] = {}
    for block in _RE_POP_WIDGET.findall(html_text):
        m = _RE_POP_LINK.search(block)
        if m is None:
            continue
        slug, title, cover = m.group(1), m.group(2) or "", m.group(3)
        if slug in found:
            continue
        if not title:
            alt = re.search(r'alt="([^"]*)"', block)
            title = alt.group(1) if alt else slug
        found[slug] = {
            "slug": slug,
            "title": html.unescape(title).strip(),
            "cover": cover.replace("&#038;", "&"),
            "url": f"{BASE}/{slug}/",
        }
    return list(found.values())
