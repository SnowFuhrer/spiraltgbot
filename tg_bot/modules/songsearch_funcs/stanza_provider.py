from __future__ import annotations
import os
import asyncio
import time
import base64
import json
from typing import Dict, Any, List, Optional

import requests
from telegram import InlineQueryResultArticle, InputTextMessageContent, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode

from tg_bot import STANZA_REFRESH_TOKEN
from .base import Provider, Summary, InlineResult, DirectResult, to_thread, ActionLink

# ---------------------------------------------------------------------
# Embedded from stanza_search.py
# ---------------------------------------------------------------------

# Public constants used by the main module
BASE_URL = "https://api.stanzamusic.org"
SHARE_URL_BASE = "https://app.stanzamusic.org/share/song/"
DEFAULT_HEADERS = {
    "x-app-platform": "Android",
    "x-app-build": "105",
    "user-agent": "okhttp/5.1.0",
    "accept-encoding": "gzip",
}

def _esc(s: Optional[str]) -> str:
    import html as html_lib
    return html_lib.escape(s or "")

def _jwt_exp(token: str) -> Optional[int]:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = parts[1] + "==="
        payload = payload.replace("-", "+").replace("_", "/")
        data = json.loads(base64.b64decode(payload))
        return int(data.get("exp")) if "exp" in data else None
    except Exception:
        return None

class StanzaApi:
    def __init__(self, refresh_token: Optional[str] = None):
        self.s = requests.Session()
        self.s.headers.update(DEFAULT_HEADERS)
        self.refresh_token = None
        self.access_token = None
        self.access_exp_epoch = 0
        if refresh_token:
            self.set_refresh_token(refresh_token)

    def set_refresh_token(self, token: str):
        if token and token.lower().startswith("bearer "):
            token = token.split(" ", 1)[1].strip()
        self.refresh_token = token.strip()

    def token_about_to_expire(self, skew: int = 60) -> bool:
        if not self.access_token or not self.access_exp_epoch:
            return True
        return (time.time() + skew) >= self.access_exp_epoch

    def _set_access(self, token: str, expires_in: Optional[int] = None):
        self.access_token = token
        self.s.headers["authorization"] = f"Bearer {token}"
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            self.access_exp_epoch = int(time.time()) + int(expires_in) - 30
        else:
            exp = _jwt_exp(token)
            self.access_exp_epoch = exp or (int(time.time()) + 1800)

    def ensure_access(self):
        if self.access_token and not self.token_about_to_expire():
            return
        if not self.refresh_token:
            raise RuntimeError("STANZA_REFRESH_TOKEN not set.")
        url = BASE_URL + "/users/me/token"
        headers = {**self.s.headers, "authorization": f"Bearer {self.refresh_token}"}
        r = self.s.get(url, headers=headers, timeout=30)
        r.raise_for_status()
        data = r.json()
        access = data.get("access_token") or data.get("accessToken") or data.get("token") or data.get("jwt")
        refresh = data.get("refresh_token") or data.get("refreshToken")
        expires_in = data.get("expires_in") or data.get("expiresIn")
        if not access:
            raise RuntimeError(f"No access token in /users/me/token response: {data}")
        self._set_access(access, expires_in=expires_in)
        if refresh:
            self.set_refresh_token(refresh)

    def search(self, query: str, limit: int = 10) -> Dict[str, Any]:
        self.ensure_access()
        params = {
            "query": query,
            "searchTypes": "all",
            "includeNullPdfs": "true",
            "limit": str(limit),
        }
        r = self.s.get(BASE_URL + "/search", params=params, timeout=30)
        if r.status_code == 401:
            self.access_token = None
            self.ensure_access()
            r = self.s.get(BASE_URL + "/search", params=params, timeout=30)
        r.raise_for_status()
        return r.json()

def stanza_pick_title(hit: Dict[str, Any]) -> str:
    for k in ("title", "altTitle", "firstLine", "chorus"):
        v = hit.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""

def stanza_is_meaningful(hit: Dict[str, Any]) -> bool:
    if stanza_pick_title(hit):
        return True
    if hit.get("authors") or hit.get("books"):
        return True
    return False

def stanza_inline_desc(hit: Dict[str, Any], max_len: int = 110) -> str:
    def _shorten(s: str, n: int) -> str:
        s = (s or "").strip()
        return s if len(s) <= n else s[: n - 1] + "…"

    first_line = (hit.get("firstLine") or hit.get("chorus") or "").strip()
    authors = hit.get("authors") or []
    author_s = ", ".join(" ".join(x for x in [a.get("firstName"), a.get("lastName")] if x) for a in authors) or "—"

    prefix = "Stanza • First: "
    core = _shorten(first_line or "—", max_len - len(prefix))
    desc = prefix + core

    extra = " • Author(s): "
    space_left = max_len - len(desc)
    if author_s != "—" and space_left > len(extra) + 8:
        desc += extra + _shorten(author_s, space_left - len(extra))
    return desc

def stanza_format_hit(hit: Dict[str, Any]) -> str:
    sid = hit.get("id")
    pdf_key = hit.get("pdfKey")

    raw_title = stanza_pick_title(hit) or (f"Untitled (ID {sid})" if sid is not None else "Untitled")
    title_text = _esc(raw_title)

    if pdf_key and sid is not None:
        title_text = f'<a href="{SHARE_URL_BASE}{sid}">{title_text}</a>'
    elif not pdf_key:
        title_text = f'{title_text} <i>(unavailable)</i>'

    is_pd_val = hit.get("isPublicDomain")
    is_pd = True if is_pd_val is True or is_pd_val == "true" else False
    pd_text = "Yes" if is_pd else "No"

    first_line = _esc(hit.get("firstLine") or "—")
    chorus = _esc(hit.get("chorus") or "—")

    authors: List[Dict[str, Any]] = hit.get("authors") or []
    if authors:
        parts = []
        for a in authors:
            name = " ".join(x for x in [a.get("firstName"), a.get("lastName")] if x)
            roles = a.get("roles") or []
            parts.append(f"{_esc(name)} ({_esc(', '.join(roles))})" if roles else _esc(name))
        authors_text = ", ".join(parts)
    else:
        authors_text = "—"

    books: List[Dict[str, Any]] = hit.get("books") or []
    if books:
        b0 = books[0]
        book_title = _esc(b0.get("bookTitle") or "—")
        book_num = b0.get("bookSongNumber")
        book_str = f"{book_title} ({book_num})" if book_num is not None else book_title
    else:
        book_str = "—"

    lines = [
        f"<b>Title:</b> {title_text}",
        f"<b>Authors:</b> {authors_text}",
        f"<b>Public Domain:</b> {pd_text}",
        f"<b>First line:</b> {first_line}",
        f"<b>Chorus:</b> {chorus}",
        f"<b>Book:</b> {book_str}",
    ]
    return "\n".join(lines)

# ---------------------------------------------------------------------
# Provider (original stanza_provider.py)
# ---------------------------------------------------------------------

THUMB_BASE = os.getenv("SONGSEARCH_THUMBNAIL_BASE", "").rstrip("/")
THUMB_COMPACT = os.getenv("SONGSEARCH_THUMB_COMPACT", f"{THUMB_BASE}/compact.png" if THUMB_BASE else "https://res.cloudinary.com/dibpndwxe/image/upload/v1761714672/photo_2025-10-28_00-20-47_vnvpdm.jpg")
STANZA_THUMB_AVAILABLE = "https://res.cloudinary.com/dibpndwxe/image/upload/v1761715197/images_gbu6cy.jpg"
STANZA_THUMB_UNAVAILABLE = "https://res.cloudinary.com/dibpndwxe/image/upload/v1761787917/stanzaunavailable_esim4r.jpg"

def _stanza_thumb(hit: Dict[str, Any]) -> str:
    try:
        return STANZA_THUMB_AVAILABLE if (hit and hit.get("pdfKey")) else STANZA_THUMB_UNAVAILABLE
    except Exception:
        return STANZA_THUMB_AVAILABLE

class StanzaProvider(Provider):
    key = "stanza"
    name = "Stanza"
    priority = 10

    def __init__(self):
        token = (STANZA_REFRESH_TOKEN or "").strip()
        self.client = StanzaApi(refresh_token=token if token else None)

    def enabled(self) -> bool:
        return bool(self.client.refresh_token)

    async def _search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        data = await to_thread(self.client.search, query, min(25, max(limit + 5, limit)))
        raw_hits = data.get("hits") or []
        return [h for h in raw_hits if stanza_is_meaningful(h)][:limit]

    async def inline_search(self, query: str, options: Dict[str, Any], limit: int, budget_ms: int) -> InlineResult:
        try:
            hits_task = asyncio.create_task(self._search(query, limit))
            hits = await asyncio.wait_for(hits_task, timeout=budget_ms / 1000.0)
        except Exception:
            return InlineResult(summary=None, articles=[])

        articles = []
        for h in hits:
            sid = h.get("id")
            title = stanza_pick_title(h) or f"Stanza item {sid}"
            desc = stanza_inline_desc(h, max_len=110)
            msg_html = stanza_format_hit(h)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(text="Open in Stanza", url=f"{SHARE_URL_BASE}{sid}" if sid is not None else "https://app.stanzamusic.org"),
                InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".song "),
            ]])
            articles.append(
                InlineQueryResultArticle(
                    id=f"stanza-{sid}-{abs(hash(title))%100000}",
                    title=title,
                    description=desc,
                    input_message_content=InputTextMessageContent(msg_html, parse_mode=ParseMode.HTML, disable_web_page_preview=True),
                    reply_markup=kb,
                    thumbnail_url=_stanza_thumb(h),
                )
            )

        summary = None
        if hits:
            h0 = hits[0]
            title = stanza_pick_title(h0) or "Item"
            authors = h0.get("authors") or []
            author_s = ", ".join(" ".join(x for x in [a.get("firstName"), a.get("lastName")] if x) for a in authors) or "—"
            sid = h0.get("id")
            url = f"{SHARE_URL_BASE}{sid}" if sid is not None else None
            actions = [ActionLink("Open in Stanza", url)] if url else []
            summary = Summary(label="Stanza", title=title, subtitle=author_s, actions=actions)

        return InlineResult(summary=summary, articles=articles)

    async def direct_search(self, query: str, options: Dict[str, Any], limit: int) -> DirectResult:
        try:
            hits = await self._search(query, limit)
        except Exception as e:
            return DirectResult(blocks=[], error=str(e)[:300])

        if not hits:
            return DirectResult(blocks=[ "<b>Stanza:</b>\nNo results found." ])

        lines = []
        for i, h in enumerate(hits, 1):
            lines.append(f"<b>Stanza {i}.</b>\n{stanza_format_hit(h)}")
        return DirectResult(blocks=["\n\n".join(lines)])

def songsearch_provider() -> Provider:
    return StanzaProvider()
