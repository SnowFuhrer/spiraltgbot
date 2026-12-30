from __future__ import annotations

import os
import re
import time
import logging
import asyncio
import html as html_lib
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, quote

import requests
from telegram import (
    InlineQueryResultArticle,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ParseMode

from .base import Provider, Summary, InlineResult, DirectResult, to_thread, ActionLink
from .options import get_provider_options

# ---------------------------------------------------------------------
# J.W. Pepper (jwpepper.com) runs on VTEX. We use VTEX's public catalog
# search API (no key). VTEX's newer "Intelligent Search" API answers
# HTTP 429 to this bot every time, so it isn't used.
# ---------------------------------------------------------------------

SITE = "https://www.jwpepper.com"
VTEX_ACCOUNT = os.getenv("SONGSEARCH_JWP_ACCOUNT", "jwpepper")
CATALOG_URL = f"https://{VTEX_ACCOUNT}.vtexcommercestable.com.br/api/catalog_system/pub/products/search/"

JWP_ENABLED = os.getenv("SONGSEARCH_JWP_ENABLED", "1").strip().lower() not in ("0", "no", "false", "off")
JWP_DEBUG = os.getenv("SONGSEARCH_JWP_DEBUG", "0").strip().lower() in ("1", "yes", "true", "on")
JWP_THUMB = os.getenv(
    "SONGSEARCH_THUMB_JWP",
    "https://jwpepper.vtexassets.com/arquivos/ids/1464347/covers-11331609.jpg",
)
CACHE_TTL = 600  # seconds

# Voicing to rank first ("SATB" = plain four-part mixed). "any" turns ranking off.
# Per query: jwp.voicing:SSA, jwp.voicing:any, jwp.strict:yes (only show matches)
JWP_VOICING = os.getenv("SONGSEARCH_JWP_VOICING", "SATB").strip()

# Inline mode fires on every keystroke: wait for a few characters and a short pause.
INLINE_MIN_CHARS = int(os.getenv("SONGSEARCH_JWP_INLINE_MIN_CHARS", "3"))
INLINE_DEBOUNCE_S = float(os.getenv("SONGSEARCH_JWP_INLINE_DEBOUNCE_MS", "500")) / 1000.0

_UA = "Mozilla/5.0 (compatible; SongSearchBot/1.0)"
_TIMEOUT = float(os.getenv("SONGSEARCH_JWP_TIMEOUT", "4"))  # per request; inline budget is ~3.5s

_logger = logging.getLogger("[Enterprise]")  # the bot's logger


def _log(msg: str, always: bool = False):
    if always or JWP_DEBUG:
        (_logger.warning if always else _logger.info)("[jwp] %s", msg)


# J.W. Pepper's catalog fields (exact names):
#   product: Composer, Index Composer ("Watson, Scott"), Index Title ("... (SATB)"),
#            Editors Choice (Yes/No), Publisher Copy / Marketing Copy (descriptions)
#   per edition (SKU): Voice ("SATB"), Voice Category ("SATB and Divisi"), Format ("Octavo"),
#            Grade ("ME"), Delivery ("Ships from J.W. Pepper", "Print Immediately in My Account")
#   publisher = the product's `brand`
_CONTRIB_KEYS = ("composer", "arranger", "composer/arranger", "lyricist", "author")
_CONTRIB_FALLBACK = ("index composer",)
_GRADES = {"E": "Easy", "ME": "Medium Easy", "M": "Medium", "MD": "Medium Difficult",
           "D": "Difficult", "VD": "Very Difficult"}


def _esc(s: Optional[str]) -> str:
    return html_lib.escape(s or "")


def _shorten(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


# ---- tiny in-process cache ----
_MEMCACHE: Dict[Tuple, Tuple[float, List[Dict[str, Any]]]] = {}


def _cache_get(key):
    exp, val = _MEMCACHE.get(key, (0.0, None))
    return val if exp > time.time() else None


def _cache_set(key, val):
    if len(_MEMCACHE) > 500:
        _MEMCACHE.clear()
    _MEMCACHE[key] = (time.time() + CACHE_TTL, val)


# ---- parsing catalog product JSON ----
_TAG_RE = re.compile(r"<[^>]+>")
_JUNK_VALUES = {"yes", "no", "true", "false", "n/a", "na", "none", "-", "0", "1"}
_EDITION_RE = re.compile(r"\b(?:print immediately|digital(?: download)?|download|pdf)\b", re.I)
_VOICING_TOKEN = re.compile(r"(?<![A-Za-z])[SATB]{2,8}(?![A-Za-z])")  # SATB, SAB, TTBB, SSAATTBB...
_CHORAL_WORDS = re.compile(r"\b(?:\d-part|two-part|three-part|unison|choral|choir|octavo|a cappella)\b", re.I)
_DIVISI = re.compile(r"\bdiv(?:isi|\.)", re.I)


def _clean(v: Any, max_len: int = 80) -> str:
    """Strip HTML, drop yes/no flags and long text (descriptions)."""
    v = " ".join(_TAG_RE.sub(" ", str(v)).split())
    if not v or v.lower() in _JUNK_VALUES or len(v) > max_len:
        return ""
    return v


def _values(obj: Dict[str, Any], name: str, max_len: int = 80) -> List[str]:
    out: List[str] = []
    vals = obj.get(name)
    for v in vals if isinstance(vals, list) else []:
        v = _clean(v, max_len)
        if v and v not in out:
            out.append(v)
    return out


def _specs(p: Dict[str, Any]) -> Dict[str, List[str]]:
    """Product-level specs: name -> values (for debug output and contributors)."""
    return {n: p[n] for n in p.get("allSpecifications") or [] if isinstance(p.get(n), list)}


def _pick(p: Dict[str, Any], keys: Tuple[str, ...], max_len: int = 80) -> List[str]:
    found: List[str] = []
    for name in p.get("allSpecifications") or []:
        if name.strip().lower() in keys:
            for v in _values(p, name, max_len):
                if v.lower() not in (f.lower() for f in found):
                    found.append(v)
    return found


def _dedupe_names(names: List[str]) -> List[str]:
    """Drop "Watson, Scott" / "JASPERSE, G" when "Scott Watson" is already listed."""
    plain = [n for n in names if "," not in n]
    out: List[str] = []
    for n in names:
        if "," in n and plain:
            surname = n.split(",", 1)[0].strip().lower()
            if surname and any(surname in p.lower() for p in plain):
                continue
        out.append(n)
    return out


def _matches_voicing(text: str, voicing: str) -> bool:
    """Exact voicing in free text: "SATB Octavo" yes; "SSATB", "SATB divisi", "SSAATTBB" no."""
    if not text or _DIVISI.search(text):
        return False
    return re.search(rf"(?<![A-Za-z]){re.escape(voicing)}(?![A-Za-z])", text) is not None


def _voicing_tier(h: Dict[str, Any], voicing: Optional[str]) -> int:
    """0 = wanted voicing, 1 = other choral, 2 = everything else (band, piano, ...)."""
    voices = [v.upper() for v in h.get("voices") or []]
    texts = list(h.get("formats") or []) + [h.get("title") or "", h.get("index_title") or ""]
    if voicing:
        if voicing in voices:  # J.W. Pepper's own Voice field, e.g. "SATB"
            return 0
        if not voices and any(_matches_voicing(t, voicing) for t in texts):
            return 0
    blob = " ".join(texts + voices + [h.get("category") or ""])
    if voices or _VOICING_TOKEN.search(blob) or _CHORAL_WORDS.search(blob):
        return 1
    return 2


def _price(p: Dict[str, Any]) -> Optional[float]:
    prices = []
    for it in p.get("items") or []:
        for s in it.get("sellers") or []:
            pr = (s.get("commertialOffer") or {}).get("Price")
            if isinstance(pr, (int, float)) and pr > 0:
                prices.append(float(pr))
    return min(prices) if prices else None


def _parse_product(p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    title = (p.get("productName") or p.get("productTitle") or "").strip()
    link_text = (p.get("linkText") or "").strip()
    if not title or not link_text:
        return None
    items = p.get("items") or []

    m = re.search(r"-(\d+)$", link_text)
    pepper_id = m.group(1) if m else (p.get("productReference") or p.get("productId") or "")

    # Per edition: "SATB" + "Octavo" -> "SATB Octavo"; else the edition name
    formats: List[str] = []
    voices: List[str] = []
    grades: List[str] = []
    digital = False
    for it in items:
        voice = _values(it, "Voice")
        fmt = _values(it, "Format")
        for v in voice:
            if v not in voices:
                voices.append(v)
        for g in _values(it, "Grade"):
            if g not in grades:
                grades.append(g)
        if any("print immediately" in d.lower() for d in _values(it, "Delivery")):
            digital = True
        label = " ".join(x for x in (" / ".join(voice), " ".join(fmt)) if x)
        if not label:
            n = _clean(it.get("name") or it.get("nameComplete") or "")
            n = _EDITION_RE.sub("", n).strip(" -–—()")  # "SATB Octavo - Print Immediately" -> "SATB Octavo"
            label = n if n.lower() != title.lower() else ""
        if label and label not in formats:
            formats.append(label)

    index_title = (_pick(p, ("index title",), 160) or [""])[0]
    if not formats:  # e.g. take "SATB" from "Amazing Grace (SATB)"
        m2 = re.search(r"\(([^()]{2,40})\)\s*$", index_title)
        if m2:
            formats.append(m2.group(1).strip())

    category = ""
    cats = p.get("categories") or []
    if cats:
        parts = [c for c in str(cats[0]).split("/") if c]
        category = " › ".join(parts[-2:])

    image = ""
    for it in items:
        imgs = it.get("images") or []
        if imgs and imgs[0].get("imageUrl"):
            image = imgs[0]["imageUrl"]
            break

    contributors = _pick(p, _CONTRIB_KEYS) or _pick(p, _CONTRIB_FALLBACK)
    return {
        "title": title,
        "url": f"{SITE}/{link_text}/p",
        "pepper_id": str(pepper_id),
        "contributors": _dedupe_names(contributors)[:4],
        "index_title": index_title,
        "formats": formats,
        "voices": voices,
        "level": ", ".join(_GRADES.get(g.upper(), g) for g in grades),
        "digital": digital,
        "publisher": _clean(p.get("brand") or ""),
        "category": category,
        "price": _price(p),
        "image": image if image.startswith("http") else "",
    }


# ---- searcher ----
class JWPepperSearcher:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": _UA, "Accept": "application/json"})

    def _fetch(self, query: str, count: int) -> List[Dict[str, Any]]:
        params = {"ft": query, "_from": "0", "_to": str(max(0, count - 1))}
        # Spaces as %20, not "+": VTEX rejects "+" with "Bad Request! Scripts are not allowed!"
        url = f"{CATALOG_URL}?{urlencode(params, quote_via=quote)}"
        r = self.s.get(url, timeout=_TIMEOUT)
        _log(f"GET {url} -> {r.status_code}, {len(r.content)} bytes")
        if r.status_code >= 400:
            _log(f"catalog search HTTP {r.status_code}: {r.text[:300]!r}", always=True)
            r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else []

    @staticmethod
    def cache_key(query: str, limit: int, voicing: Optional[str], strict: bool):
        return (query.strip().lower(), max(1, min(25, limit)), voicing, strict)

    def search(self, query: str, limit: int, voicing: Optional[str] = None,
               strict: bool = False) -> List[Dict[str, Any]]:
        key = self.cache_key(query, limit, voicing, strict)
        limit = key[1]
        cached = _cache_get(key)
        if cached is not None:
            return cached

        # Fetch a few more than we show so the voicing ranking has something to pick from.
        fetch = min(50, max(limit * 2, 8)) if voicing else limit
        hits: List[Dict[str, Any]] = []
        seen: set = set()

        queries = [query]
        if voicing and not re.search(rf"(?<![A-Za-z]){re.escape(voicing)}(?![A-Za-z])", query, re.I):
            queries.insert(0, f"{query} {voicing}")  # e.g. "amazing grace SATB"

        for i, q in enumerate(queries):
            raw = self._fetch(q, fetch)
            if raw and i == 0:
                _log(f"specs: {_specs(raw[0])}")
            for prod in raw:
                h = _parse_product(prod)
                if h and h["url"] not in seen:
                    seen.add(h["url"])
                    hits.append(h)
            if not voicing or sum(1 for h in hits if _voicing_tier(h, voicing) == 0) >= limit:
                break  # enough matches; skip the plain-query search

        if voicing:
            hits.sort(key=lambda h: _voicing_tier(h, voicing))  # stable: keeps the site's order
            if strict:
                hits = [h for h in hits if _voicing_tier(h, voicing) == 0]
            for h in hits:  # show the matching edition(s) first
                h["formats"].sort(key=lambda f: not _matches_voicing(f, voicing))
        hits = hits[:limit]
        _log(f"{query!r} (voicing={voicing}, strict={strict}): {len(seen)} found -> {len(hits)} shown")
        _cache_set(key, hits)
        return hits


# ---- formatting ----
def _price_s(h: Dict[str, Any]) -> str:
    return f"${h['price']:.2f}" if h.get("price") else ""


def format_jwp_hit(h: Dict[str, Any]) -> str:
    lines = [f'<b>Title:</b> <a href="{_esc(h["url"])}">{_esc(h["title"])}</a>']
    if h.get("contributors"):
        lines.append(f"<b>Composer/Arranger:</b> {_esc(', '.join(h['contributors']))}")
    if h.get("formats"):
        lines.append(f"<b>Format:</b> {_esc(', '.join(h['formats'][:3]))}")
    elif h.get("category"):
        lines.append(f"<b>Category:</b> {_esc(h['category'])}")
    if h.get("level"):
        lines.append(f"<b>Level:</b> {_esc(h['level'])}")
    if h.get("publisher"):
        lines.append(f"<b>Publisher:</b> {_esc(h['publisher'])}")
    if _price_s(h):
        price = _price_s(h) + (" (Print Immediately available)" if h.get("digital") else "")
        lines.append(f"<b>Price:</b> {price}")
    if h.get("pepper_id"):
        lines.append(f"<b>Pepper ID:</b> {_esc(h['pepper_id'])}")
    return "\n".join(lines)


def _inline_desc(h: Dict[str, Any], max_len: int = 110) -> str:
    parts = ["J.W. Pepper"]
    if h.get("formats"):
        parts.append(h["formats"][0])
    elif h.get("category"):
        parts.append(h["category"])
    if h.get("contributors"):
        parts.append(", ".join(h["contributors"][:2]))
    if _price_s(h):
        parts.append(_price_s(h))
    return _shorten(" • ".join(parts), max_len)


# ---- provider ----
class JWPepperProvider(Provider):
    key = "jwp"
    name = "J.W. Pepper"
    priority = 50  # after Cleffy (40)

    def __init__(self):
        self.searcher = JWPepperSearcher()
        self._inline_seq = 0
        self._inline_active: Dict[int, str] = {}  # seq -> normalized query, for debouncing

    def enabled(self) -> bool:
        return JWP_ENABLED

    def _settings(self, options: Dict[str, Any], limit: int) -> Tuple[int, Optional[str], bool]:
        eff = get_provider_options(options or {}, "jwp")
        lim = eff.get("limit")  # jwp.limit:N overrides the shared limit for this site only
        if isinstance(lim, int) and lim > 0:
            limit = lim
        voicing = eff.get("voicing", JWP_VOICING)
        if voicing is False or str(voicing).strip().lower() in ("", "any", "all", "off", "none", "true"):
            voicing = None  # "true" = bare "jwp.voicing:" with no value
        else:
            voicing = str(voicing).strip().upper()
        return limit, voicing, eff.get("strict") is True

    async def _search(self, query: str, limit: int, options: Dict[str, Any]) -> List[Dict[str, Any]]:
        limit, voicing, strict = self._settings(options, limit)
        return await to_thread(self.searcher.search, query, limit, voicing, strict)

    async def _superseded(self, query: str) -> bool:
        """Wait briefly; True if the user kept typing (a newer query extends or trims this one)."""
        q = query.strip().lower()
        self._inline_seq += 1
        seq = self._inline_seq
        self._inline_active[seq] = q
        try:
            await asyncio.sleep(INLINE_DEBOUNCE_S)
            return any(s > seq and (o.startswith(q) or q.startswith(o))
                       for s, o in list(self._inline_active.items()))
        finally:
            self._inline_active.pop(seq, None)

    async def inline_search(self, query: str, options: Dict[str, Any], limit: int, budget_ms: int) -> InlineResult:
        empty = InlineResult(summary=None, articles=[])
        if len(query.strip()) < INLINE_MIN_CHARS:
            return empty
        lim, voicing, strict = self._settings(options, limit)
        cached = _cache_get(self.searcher.cache_key(query, lim, voicing, strict)) is not None
        if not cached and INLINE_DEBOUNCE_S > 0 and await self._superseded(query):
            return empty
        try:
            remaining = budget_ms / 1000.0 - (0 if cached else INLINE_DEBOUNCE_S)
            hits = await asyncio.wait_for(self._search(query, limit, options), timeout=max(0.5, remaining))
        except asyncio.TimeoutError:
            _log(f"inline search for {query!r} took longer than {budget_ms} ms")
            return empty
        except Exception as e:
            _log(f"inline search for {query!r} failed: {e!r}", always=True)
            return empty
        if not hits:
            return empty

        articles: List[InlineQueryResultArticle] = []
        for h in hits:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(text="Open in J.W. Pepper", url=h["url"]),
                InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".song "),
            ]])
            articles.append(
                InlineQueryResultArticle(
                    id=f"jwp-{h.get('pepper_id') or abs(hash(h['url'])) % 10000000}",
                    title=h["title"],
                    description=_inline_desc(h),
                    input_message_content=InputTextMessageContent(
                        format_jwp_hit(h),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    ),
                    reply_markup=kb,
                    thumbnail_url=h.get("image") or JWP_THUMB,
                )
            )

        h0 = hits[0]
        subtitle = " • ".join(x for x in [
            ", ".join(h0.get("contributors") or []),
            (h0.get("formats") or [""])[0],
        ] if x)
        summary = Summary(
            label="J.W. Pepper",
            title=h0["title"],
            subtitle=subtitle,
            actions=[ActionLink("Open in J.W. Pepper", h0["url"])],
        )
        return InlineResult(summary=summary, articles=articles)

    async def direct_search(self, query: str, options: Dict[str, Any], limit: int) -> DirectResult:
        try:
            hits = await self._search(query, limit, options)
        except Exception as e:
            _log(f"search for {query!r} failed: {e!r}", always=True)
            return DirectResult(blocks=[], error=str(e)[:300])  # songsearch.py escapes it

        if not hits:
            return DirectResult(blocks=["<b>J.W. Pepper:</b>\nNo results found."])

        lines = [f"<b>J.W. Pepper {i}.</b>\n{format_jwp_hit(h)}" for i, h in enumerate(hits, 1)]
        return DirectResult(blocks=["\n\n".join(lines)])


def songsearch_provider() -> Provider:
    _logger.info("[jwp] provider loaded (enabled=%s, debug=%s)", JWP_ENABLED, JWP_DEBUG)
    return JWPepperProvider()
