from __future__ import annotations

import os
import asyncio
import json
import re
import time
from typing import Any, Dict, List, Tuple, Optional
from urllib.parse import urljoin, quote

import requests
from bs4 import BeautifulSoup

from telegram import (
    InlineQueryResultArticle,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ParseMode

from .base import Provider, Summary, InlineResult, DirectResult, to_thread, ActionLink
from .options import get_provider_options

# ---- Optional Redis cache import with safe fallback ----
try:
    from tg_bot.modules.helper_funcs.decorators import redis_client  # cache helper
except Exception:
    class _DummyRedis:
        def get(self, key): return None
        def setex(self, key, ttl, value): pass
    redis_client = _DummyRedis()

# ---- TAC constants/search helpers ----
TAC_BASE = "https://store.acappella.org/"
TAC_REST = TAC_BASE + "wp-json/"
PH_INDEX = urljoin(TAC_BASE, "praise-and-harmony/")
_TAC_UA = "Mozilla/5.0 (compatible; TAC-SearchBot/1.3)"

def _esc(s: Optional[str]) -> str:
    import html as html_lib
    return html_lib.escape(s or "")

# Simple dual-layer cache (Redis + in-proc)
_TAC_MEMCACHE: Dict[str, Tuple[float, Any]] = {}

def _cache_get(key: str):
    try:
        raw = redis_client.get(key)
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    try:
        exp, val = _TAC_MEMCACHE.get(key, (0, None))
        if exp and exp > time.time():
            return val
    except Exception:
        pass
    return None

def _cache_set(key: str, val: Any, ttl: int):
    try:
        redis_client.setex(key, ttl, json.dumps(val))
    except Exception:
        pass
    try:
        _TAC_MEMCACHE[key] = (time.time() + ttl, val)
    except Exception:
        pass

def format_tac_result(d: Dict[str, Any]) -> str:
    title = _esc(d.get("title") or "Product")
    url = d.get("url") or ""
    m = _esc(d.get("matched_track") or "")
    tline = f'<a href="{url}">{title}</a>' if url else title
    if m:
        return f"<b>Product:</b> {tline}\n<b>Matched track:</b> {m}"
    return f"<b>Product:</b> {tline}"

def _tac_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": _TAC_UA,
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "Connection": "close",
    })
    return s

def _tac_tokens(s: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", (s or "").lower())

def _tac_match(q: str, hay: str) -> bool:
    qtok = [t for t in _tac_tokens(q) if t not in {"the","a","an","and","of","in","on","to","for","by","with"}]
    h = (hay or "").lower()
    return all(t in h for t in qtok) if qtok else False

def _tac_extract_tracks(page_text: str) -> List[str]:
    text = " ".join((page_text or "").split())
    pat = re.compile(r"\b(\d{1,2})\s+([A-Za-z0-9’'&.,?!()\- ]{2,100}?)\s+Price:\s*\$?\d", re.UNICODE)
    seen = set()
    out: List[str] = []
    for m in pat.finditer(text):
        name = (m.group(2) or "").strip(" -")
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out

# ---- UI/env configuration ----
THUMB_BASE = os.getenv("SONGSEARCH_THUMBNAIL_BASE", "").rstrip("/")
THUMB_TAC = os.getenv(
    "SONGSEARCH_THUMB_TAC",
    f"{THUMB_BASE}/compact.png" if THUMB_BASE else "https://res.cloudinary.com/dibpndwxe/image/upload/v1762318047/Screenshot_from_2025-11-04_21-46-49_yenajm.png",
)
TAC_ENABLED = os.getenv("SONGSEARCH_TAC_ENABLED", "1").strip().lower() not in ("0", "no", "false")
TAC_SCAN_INLINE = os.getenv("SONGSEARCH_TAC_SCAN_ALBUMS_INLINE", "1").strip().lower() not in ("0","no","false","off")

# Sheet-music behavior mode: require | prefer | off
TAC_SHEET_MODE = os.getenv("SONGSEARCH_TAC_SHEET_MODE", "prefer").strip().lower()
if TAC_SHEET_MODE not in ("require","prefer","off"):
    TAC_SHEET_MODE = "prefer"
TAC_SHEET_GRACEFUL = os.getenv("SONGSEARCH_TAC_SHEET_GRACEFUL_FALLBACK", "1").strip().lower() not in ("0","no","false","off")

# Classifier terms
_POS_STRONG = ("sheet-music","sheet music","lead sheet","leadsheet","octavo","choral score","choral sheet","piano/vocal","piano vocal","score","chart","arrangement","choral arrangement","satb","ssa","ssatb","ttbb")
_NEG_ALWAYS_DROP = ("slides","slide","video","dvd","cd","bundle","pack","karaoke","minus track","split-track","split track","practice track","practice tracks","accompaniment","powerpoint","propresenter","pro presenter","slides pack","collection")
_NEUTRAL_HINTS = ("/product/","/sheet-music/")

def _kind_score(title: Optional[str], url: Optional[str], matched: Optional[str] = None) -> Tuple[str,int]:
    """
    Returns (kind, score)
    kind: "sheet" | "other" | "drop"
    """
    t = (title or "").lower()
    u = (url or "").lower()
    m = (matched or "").lower()

    blob = f"{t} {u} {m}"

    if any(n in blob for n in _NEG_ALWAYS_DROP):
        return "drop", -999

    score = 0
    # product-ish hints
    if any(h in u for h in _NEUTRAL_HINTS):
        score += 4

    # positive signals
    pos_hits = sum(1 for p in _POS_STRONG if p in blob)
    if pos_hits:
        score += 20 + 5*min(3, pos_hits)

    # matched track is a weak positive
    if m:
        score += 2

    kind = "sheet" if pos_hits else "other"
    return kind, score

def _apply_sheet_mode(hits: List[Dict[str, Any]], mode: str, limit: int, graceful: bool) -> List[Dict[str, Any]]:
    scored: List[Tuple[int,str,Dict[str,Any]]] = []
    for h in hits:
        kind, sc = _kind_score(h.get("title"), h.get("url"), h.get("matched_track"))
        if kind == "drop":
            continue
        h["__kind"] = kind
        h["__score"] = sc
        scored.append((sc, kind, h))

    if not scored:
        return []

    if mode == "require":
        only = [h for sc, kind, h in scored if kind == "sheet"]
        if only:
            only.sort(key=lambda x: x["__score"], reverse=True)
            return only[:limit]
        if not graceful:
            return []
        # graceful downgrade to prefer
        mode = "prefer"

    if mode == "prefer":
        sheets = [h for sc, kind, h in scored if kind == "sheet"]
        others = [h for sc, kind, h in scored if kind != "sheet"]
        sheets.sort(key=lambda x: x["__score"], reverse=True)
        others.sort(key=lambda x: x["__score"], reverse=True)
        out = sheets + others
        return out[:limit]

    # mode == "off"
    scored.sort(key=lambda tup: tup[0], reverse=True)
    return [h for sc, kind, h in scored][:limit]

# ---- Searcher ----
class TacSearcher:
    def __init__(self):
        self.s = _tac_session()

    def _rest_search_any(self, query: str, limit: int = 60) -> List[Dict[str, Any]]:
        try:
            url = f"{TAC_REST}wp/v2/search?search={quote(query)}&per_page={min(100, max(1, limit))}"
            r = self.s.get(url, timeout=15)
            if r.status_code >= 400:
                return []
            out: List[Dict[str, Any]] = []
            for it in r.json():
                out.append({
                    "title": it.get("title"),
                    "url": it.get("url"),
                    "source": "tac-rest",
                    "matched_track": None,
                })
            return out
        except Exception:
            return []

    def _album_links(self) -> List[str]:
        cache_key = "song:tac:album_links:v1"
        cached = _cache_get(cache_key)
        if cached:
            return cached
        try:
            r = self.s.get(PH_INDEX, timeout=25)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            urls: List[str] = []
            for a in soup.select('a[href*="/praise-and-harmony/"]'):
                href = a.get("href") or ""
                if not href or href.rstrip("/") == PH_INDEX.rstrip("/") or "/collection/" in href:
                    continue
                if re.match(r"^https?://store\.acappella\.org/praise-and-harmony/[^/]+/?$", href):
                    if href not in urls:
                        urls.append(href)
            if urls:
                _cache_set(cache_key, urls, ttl=24*3600)
            return urls
        except Exception:
            return []

    def _album_tracks(self, album_url: str) -> Tuple[str, List[str]]:
        cache_key = f"song:tac:tracks:v1:{album_url}"
        cached = _cache_get(cache_key)
        if cached:
            return cached.get("title") or "", cached.get("tracks") or []
        title, tracks = "", []
        try:
            r = self.s.get(album_url, timeout=25)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            title = soup.title.get_text(strip=True) if soup.title else "Album"
            tracks = _tac_extract_tracks(soup.get_text(" ", strip=True))
            _cache_set(cache_key, {"title": title, "tracks": tracks}, ttl=7*24*3600)
        except Exception:
            pass
        return title, tracks

    def search(self, query: str, limit: int = 3, fallback_scan: bool = True) -> List[Dict[str, Any]]:
        # Broad REST search
        rest = self._rest_search_any(query, limit=max(60, limit * 12))
        if rest:
            # de-dup by URL
            seen: set[str] = set()
            uniq: List[Dict[str, Any]] = []
            for it in rest:
                u = (it.get("url") or "").strip()
                if not u or u in seen:
                    continue
                seen.add(u)
                uniq.append(it)
            return uniq[:max(limit*4, 20)]  # return a bit more for the ranker

        # Optional fallback: try album pages for track matches (non-sheet-specific)
        if not fallback_scan:
            return []
        hits: List[Dict[str, Any]] = []
        for url in self._album_links():
            title, tracks = self._album_tracks(url)
            for t in tracks:
                if _tac_match(query, t):
                    hits.append({
                        "title": title,
                        "url": url,
                        "source": "tac-album",
                        "matched_track": t,
                    })
                    if len(hits) >= max(limit*4, 20):
                        return hits
        return hits

def _thumb(url: str) -> str | None:
    u = (url or "").strip()
    return u if (u.startswith("http://") or u.startswith("https://")) else None

# ---- Provider ----
class TACProvider(Provider):
    key = "tac"
    name = "The Acappella Store"
    priority = 30

    def __init__(self):
        self.searcher = TacSearcher()

    def enabled(self) -> bool:
        return TAC_ENABLED

    def _resolve_sheet_mode(self, opts: Dict[str, Any]) -> Tuple[str,bool]:
        eff = get_provider_options(opts, "tac")
        # Back-compat booleans if caller still sends only_sheet_music
        if "only_sheet_music" in eff:
            mode = "require" if eff.get("only_sheet_music") else "off"
        else:
            mode = str(eff.get("sheet_mode", TAC_SHEET_MODE)).lower()
            if mode not in ("require","prefer","off"):
                mode = TAC_SHEET_MODE
        graceful = bool(eff.get("sheet_graceful_fallback", TAC_SHEET_GRACEFUL))
        return mode, graceful

    async def _search(self, query: str, limit: int, opts: Dict[str, Any]) -> List[Dict[str, Any]]:
        mode, _ = self._resolve_sheet_mode(opts)
        fb = get_provider_options(opts, "tac").get("fallback_scan")
        if fb is None:
            fb = TAC_SCAN_INLINE
        # In strict "require" mode, album scan doesn't help classification; keep it off.
        if mode == "require":
            fb = False
        return await to_thread(self.searcher.search, query, max(1, min(8, limit)), bool(fb))

    async def inline_search(self, query: str, options: Dict[str, Any], limit: int, budget_ms: int) -> InlineResult:
        try:
            task = asyncio.create_task(self._search(query, limit, options))
            raw_hits = await asyncio.wait_for(task, timeout=budget_ms / 1000.0)
        except Exception:
            return InlineResult(summary=None, articles=[])

        mode, graceful = self._resolve_sheet_mode(options)
        hits = _apply_sheet_mode(raw_hits, mode, limit, graceful)
        if not hits:
            return InlineResult(summary=None, articles=[])

        articles: List[InlineQueryResultArticle] = []
        for h in hits:
            title = (h.get("title") or "Product").strip() or "Product"
            url = (h.get("url") or "").strip()
            matched = (h.get("matched_track") or "").strip()

            desc_parts = ["The Acappella Store"]
            if h.get("__kind") == "sheet":
                desc_parts.append("Sheet music")
            if matched:
                desc_parts.append(f"Track: {matched}")
            desc = " • ".join(desc_parts)

            msg_html = format_tac_result(h)
            buttons = [InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".song ")]
            if url.startswith("http"):
                buttons.insert(0, InlineKeyboardButton(text="Open product", url=url))
            kb = InlineKeyboardMarkup([buttons])

            rid_basis = (url or title, matched, h.get("__kind",""))
            articles.append(
                InlineQueryResultArticle(
                    id=f"tac-{abs(hash(rid_basis))%10000000}",
                    title=title,
                    description=desc,
                    input_message_content=InputTextMessageContent(
                        msg_html,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    ),
                    reply_markup=kb,
                    thumbnail_url=_thumb(THUMB_TAC),
                )
            )

        h0 = hits[0]
        s_title = (h0.get("title") or "Product").strip() or "Product"
        s_sub = ("Sheet music" if h0.get("__kind") == "sheet" else (h0.get("matched_track") or "").strip())
        s_actions = []
        u0 = (h0.get("url") or "").strip()
        if u0.startswith("http"):
            s_actions.append(ActionLink("Open product", u0))
        summary = Summary(label="TAC", title=s_title, subtitle=s_sub, actions=s_actions)

        return InlineResult(summary=summary, articles=articles)

    async def direct_search(self, query: str, options: Dict[str, Any], limit: int) -> DirectResult:
        try:
            raw_hits = await self._search(query, limit, options)
        except Exception as e:
            return DirectResult(blocks=[], error=str(e)[:300])

        mode, graceful = self._resolve_sheet_mode(options)
        hits = _apply_sheet_mode(raw_hits, mode, limit, graceful)

        if not hits:
            return DirectResult(blocks=["<b>The Acappella Store:</b>\nNo results found."])

        lines: List[str] = []
        for i, h in enumerate(hits, 1):
            tag = "Sheet" if h.get("__kind") == "sheet" else "Product"
            lines.append(f"<b>TAC {i}.</b>\n{format_tac_result(h)}\n<i>{tag}</i>")
        return DirectResult(blocks=["\n\n".join(lines)])

def songsearch_provider() -> Provider:
    return TACProvider()
