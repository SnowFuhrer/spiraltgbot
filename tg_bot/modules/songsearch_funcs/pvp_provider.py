from __future__ import annotations
import os
import re
import asyncio
from typing import Dict, Any, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

from telegram import InlineQueryResultArticle, InputTextMessageContent, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode

from .options import get_provider_options
from .base import Provider, Summary, InlineResult, DirectResult, to_thread, ActionLink

# ---------------------------------------------------------------------
# Embedded from pvp_search.py
# ---------------------------------------------------------------------

SEARCH_URL = "https://www.prairieviewpress.com/songsearch.php"
DETAIL_POST_URL = "https://www.prairieviewpress.com/songsearch2.php"

TOPICS = {
    "all topics": 0,
    "children": 35,
    "consecration": 22,
    "decision": 18,
    "evening and closing": 4,
    "faith, trust and assurance": 24,
    "faithfulness": 23,
    "funeral": 32,
    "god": 5,
    "grace and peace": 20,
    "guidance and keeping": 25,
    "heaven": 31,
    "holy spirit": 11,
    "home": 29,
    "invitation": 16,
    "jesus": 7,
    "jesus' birth and life": 8,
    "jesus' resurrection & second coming": 10,
    "jesus' suffering and death": 9,
    "love and fellowship": 27,
    "mennonite & amish authors": 36,
    "mission": 15,
    "opening and morning songs": 2,
    "partings": 34,
    "praise & adoration": 1,
    "prayer": 21,
    "redemption and new birth": 19,
    "refuge and comfort": 26,
    "school songs": 38,
    "service": 14,
    "special occasions": 33,
    "sunday school & bible school": 37,
    "sunday": 3,
    "thanksgiving": 28,
    "the church and her ordinances": 13,
    "the love of god": 6,
    "the word of god": 12,
    "warning and judgment": 17,
    "wedding": 30,
}

def _esc(s: Optional[str]) -> str:
    import html as html_lib
    return html_lib.escape(s or "")

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

def _topic_to_id(topic: Optional[str]) -> int:
    if topic is None:
        return 0
    s = str(topic).strip()
    if s.isdigit():
        return int(s)
    key = _norm(s)
    for name, tid in TOPICS.items():
        if _norm(name) == key:
            return tid
    for name, tid in TOPICS.items():
        if key in _norm(name):
            return tid
    return 0

class PVPSongSearcher:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; PVP-SongSearchBot/1.0)",
            "Referer": SEARCH_URL,
        })
        self._fuzzy_field = None
        self._last_payload = None

    def _discover_fuzzy(self) -> Optional[str]:
        try:
            r = self.s.get(SEARCH_URL, timeout=15)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            form = soup.find("form", {"id": "myForm"}) or soup.find("form", {"name": "myForm"})
            if not form:
                return None
            for cb in form.select('input[type="checkbox"]'):
                name = cb.get("name") or ""
                _id = cb.get("id") or ""
                if "fuzz" in name.lower() or "fuzz" in _id.lower():
                    return name or _id or None
            if form.select('input[type="checkbox"]'):
                return form.select('input[type="checkbox"]')[0].get("name")
        except Exception:
            return None
        return None

    def _build_payload(
        self,
        title: Optional[str],
        first_line: Optional[str],
        chorus: Optional[str],
        author: Optional[str],
        topic: Optional[str],
        fuzzy: bool,
        startnum: Optional[int] = None,
    ) -> Dict[str, str]:
        payload = {
            "songtitle": title or "",
            "firstline": first_line or "",
            "chorus": chorus or "",
            "author": author or "",
            "songtopic": str(_topic_to_id(topic)),
        }
        if startnum is not None:
            payload["startnum"] = str(startnum)
        if fuzzy:
            if self._fuzzy_field is None:
                self._fuzzy_field = self._discover_fuzzy() or "fuzzy"
            payload[self._fuzzy_field] = "on"
        return payload

    def search(
        self,
        title: Optional[str] = None,
        first_line: Optional[str] = None,
        chorus: Optional[str] = None,
        author: Optional[str] = None,
        topic: Optional[str] = None,
        fuzzy: bool = False,
        startnum: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        if not any([title, first_line, chorus, author, topic]):
            raise ValueError("PVP: At least one search field required.")
        payload = self._build_payload(title, first_line, chorus, author, topic, fuzzy, startnum)
        self._last_payload = payload.copy()
        r = self.s.post(SEARCH_URL, data=payload, timeout=30)
        r.raise_for_status()
        return self._parse_results(r.text)

    def _parse_results(self, html: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        results = []
        seen = set()
        submit_pat = re.compile(r"submitform\((\d+)\)", re.I)

        for a in soup.find_all("a", href=True):
            href = a["href"] or ""
            if "submitform(" not in href:
                continue
            m = submit_pat.search(href)
            if not m:
                continue
            songnumber = int(m.group(1))
            title = a.get_text(strip=True)
            if not title or songnumber in seen:
                continue

            author = None
            tbl = a.find_parent("table")
            if tbl:
                for tr in tbl.find_all("tr"):
                    tds = tr.find_all("td")
                    if len(tds) < 2:
                        continue
                    label = tds[0].get_text(" ", strip=True).strip().rstrip(":").lower()
                    if "author" in label:
                        author = tds[1].get_text(" ", strip=True).strip()
                        break

            seen.add(songnumber)
            results.append({"songnumber": songnumber, "title": title, "author": author})
        return results

    def fetch_details(self, songnumber: int) -> Dict[str, Any]:
        if not self._last_payload:
            self._last_payload = {
                "songtitle": "",
                "firstline": "",
                "chorus": "",
                "author": "",
                "songtopic": "0",
            }
        payload = dict(self._last_payload)
        payload["songnumber"] = str(songnumber)
        headers = {"Origin": "https://www.prairieviewpress.com", "Referer": SEARCH_URL}
        r = self.s.post(DETAIL_POST_URL, data=payload, headers=headers, timeout=30)
        r.raise_for_status()
        return self._parse_detail(r.text, songnumber)

    def _parse_detail(self, html: str, song_id: int) -> Dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")
        info = {
            "song_id": song_id,
            "title": None,
            "first_verse": None,
            "chorus": None,
            "author": None,
            "composer": None,
            "arranger": None,
            "copyright_status": None,
            "copyright_year": None,
            "books": [],
        }

        def lab(s):
            return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

        info_table = None
        for table in soup.find_all("table"):
            txt = table.get_text(" ", strip=True).lower()
            if "title:" in txt and ("1st verse:" in txt or "first verse:" in txt or "first line:" in txt):
                info_table = table
                break

        if info_table:
            for tr in info_table.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) < 2:
                    continue
                label = lab(tds[0].get_text(" ", strip=True).rstrip(":"))
                val_td = tds[1]
                val_text = val_td.get_text(" ", strip=True).strip()
                if label in ("title", "song title"):
                    info["title"] = val_text
                elif label in ("1st verse", "first verse", "first line", "1st line"):
                    info["first_verse"] = val_text or None
                elif label == "chorus":
                    info["chorus"] = val_text or None
                elif label == "author":
                    info["author"] = val_text or None
                elif label == "composer":
                    info["composer"] = val_text or None
                elif label == "arranger":
                    info["arranger"] = val_text or None
                elif label == "copyright":
                    a = val_td.find("a")
                    info["copyright_status"] = (a.get_text(" ", strip=True) if a else val_text) or None
                elif label == "copyright year":
                    m = re.search(r"\b(1[89]\d{2}|20\d{2}|21\d{2})\b", val_text)
                    if m:
                        info["copyright_year"] = int(m.group(0))

        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if not rows:
                continue

            book_name = None
            song_num = None
            buy_url = None

            for tr in rows:
                tds = tr.find_all("td")
                if len(tds) < 2:
                    continue
                label = lab(tds[0].get_text(" ", strip=True).rstrip(":"))
                val_td = tds[1]
                val_text = val_td.get_text(" ", strip=True).strip()

                if label == "book":
                    book_name = val_text
                elif label == "song number":
                    m = re.search(r"\d+", val_text)
                    if m:
                        song_num = int(m.group(0))
                elif label == "":
                    for a in val_td.find_all("a"):
                        atxt = (a.get_text(" ", strip=True) or "").lower()
                        href = a.get("href") or ""
                        if "buy this book" in atxt and href.startswith("http"):
                            buy_url = href

            if book_name and song_num is not None:
                info["books"].append({"book": book_name, "song_number": song_num, "buy_url": buy_url})

        return info

def format_pvp_details(d: Dict[str, Any], max_books: int = 12) -> str:
    title = _esc(d.get("title") or "(unknown)")
    author = _esc(d.get("author") or "—")
    composer = _esc(d.get("composer") or "—")
    arranger = _esc(d.get("arranger") or "—")
    first_verse = _esc(d.get("first_verse") or "—")
    chorus = _esc(d.get("chorus") or "—")
    cstat = _esc(d.get("copyright_status") or "—")
    cyear = d.get("copyright_year")

    lines = [
        f"<b>Title:</b> {title}",
        f"<b>Author:</b> {author}",
        f"<b>Composer:</b> {composer}",
        f"<b>Arranger:</b> {arranger}",
        f"<b>First verse:</b> {first_verse}",
        f"<b>Chorus:</b> {chorus}",
        f"<b>Copyright:</b> {cstat}" + (f", {cyear}" if cyear else ""),
    ]

    books = d.get("books") or []
    if books:
        lines.append("<b>Books:</b>")
        shown = 0
        for b in books[:max_books]:
            book = _esc(b.get("book") or "")
            num = b.get("song_number")
            buy = b.get("buy_url")
            if buy:
                lines.append(f'- {book} — {num} [<a href="{_esc(buy)}">Buy</a>]')
            else:
                lines.append(f"- {book} — {num}")
            shown += 1
        hidden = len(books) - shown
        if hidden > 0:
            lines.append(f"... and {hidden} more")
    else:
        lines.append("<b>Books:</b> —")

    return "\n".join(lines)

_PVP_KEYS = {
    "title": "title",
    "t": "title",
    "first": "first",
    "firstline": "first",
    "f": "first",
    "chorus": "chorus",
    "c": "chorus",
    "author": "author",
    "a": "author",
    "topic": "topic",
    "p": "topic",
    "fuzzy": "fuzzy",
    "fz": "fuzzy",
}

def parse_pvp_options(tokens: List[str]) -> Tuple[Dict[str, Any], List[str]]:
    opts: Dict[str, Any] = {"title": None, "first": None, "chorus": None, "author": None, "topic": None, "fuzzy": False}
    used = [False] * len(tokens)

    def key_from(tok: str) -> Optional[str]:
        low = tok.lower()
        if low in ("fuzzy", "fz"):
            return "fuzzy"
        m = re.match(r"^([a-zA-Z]+)\s*[:=]", low)
        if m:
            k = m.group(1)
            return _PVP_KEYS.get(k)
        if ":" in low or "=" in low:
            k = low.split(":", 1)[0].split("=", 1)[0]
            return _PVP_KEYS.get(k)
        return None

    i = 0
    while i < len(tokens):
        if used[i]:
            i += 1
            continue
        tok = tokens[i]
        k = key_from(tok)
        if not k:
            i += 1
            continue

        used[i] = True
        if k == "fuzzy":
            m = re.match(r"^[a-zA-Z]+\s*[:=]\s*(.+)$", tok, re.I)
            if m:
                val = m.group(1).strip().lower()
                opts["fuzzy"] = val in ("1", "true", "yes", "on")
            else:
                opts["fuzzy"] = True
            i += 1
            continue

        m = re.match(r"^[a-zA-Z]+\s*[:=]\s*(.+)$", tok, re.I)
        if m and m.group(1).strip():
            val = m.group(1).strip()
            opts[k] = val
            i += 1
            continue

        i += 1
        vals = []
        while i < len(tokens):
            if used[i]:
                i += 1
                continue
            nxtk = key_from(tokens[i])
            if nxtk:
                break
            if tokens[i].isdigit() and i == len(tokens) - 1:
                break
            vals.append(tokens[i])
            used[i] = True
            i += 1
        if vals:
            opts[k] = " ".join(vals).strip()

    remaining = [t for j, t in enumerate(tokens) if not used[j]]
    return opts, remaining

# ---------------------------------------------------------------------
# Provider (original pvp_provider.py)
# ---------------------------------------------------------------------

THUMB_BASE = os.getenv("SONGSEARCH_THUMBNAIL_BASE", "").rstrip("/")
THUMB_PVP = os.getenv("SONGSEARCH_THUMB_PVP", f"{THUMB_BASE}/pvp.png" if THUMB_BASE else "https://res.cloudinary.com/dibpndwxe/image/upload/v1761787711/PVP-Letterhead-logo6_hk5ona.jpg")

def _thumb(url: str) -> str | None:
    u = (url or "").strip()
    return u if (u.startswith("http://") or u.startswith("https://")) else None

class PVPProvider(Provider):
    key = "pvp"
    name = "PrairieView Press"
    priority = 20

    def __init__(self):
        self.searcher = PVPSongSearcher()

    def enabled(self) -> bool:
        return True

    async def _search_details(self, query: str, opts: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
        eff = get_provider_options(opts, "pvp")
        title = eff.get("title") or (query if query else None)
        if not any([title, eff.get("first"), eff.get("chorus"), eff.get("author"), eff.get("topic")]):
            return []
        res = await to_thread(
            self.searcher.search,
            title,
            eff.get("first"),
            eff.get("chorus"),
            eff.get("author"),
            eff.get("topic"),
            bool(eff.get("fuzzy")),
        )
        # NEW: cap to limit before fetching details to avoid excessive requests
        res = (res or [])[:max(1, min(limit, 25))]

        details: List[Dict[str, Any]] = []
        for r in res:
            try:
                d = await to_thread(self.searcher.fetch_details, r["songnumber"])
                details.append(d)
            except Exception:
                continue
        return details

    async def inline_search(self, query: str, options: Dict[str, Any], limit: int, budget_ms: int) -> InlineResult:
        try:
            task = asyncio.create_task(self._search_details(query, options, limit))
            details = await asyncio.wait_for(task, timeout=budget_ms / 1000.0)
        except Exception:
            return InlineResult(summary=None, articles=[])

        articles: List[InlineQueryResultArticle] = []
        for d in details:
            title = d.get("title") or "(unknown title)"
            author = d.get("author") or "—"
            first_book = (d.get("books") or [{}])[0]
            bname = first_book.get("book")
            bnum = first_book.get("song_number")
            desc_parts = ["PrairieView Press"]
            if author and author != "—":
                desc_parts.append(f"Author: {author}")
            if bname:
                desc_parts.append(f"Book: {bname}" + (f" #{bnum}" if bnum is not None else ""))
            desc = " • ".join(desc_parts)

            msg_html = format_pvp_details(d, max_books=6)
            kb_buttons = [InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".song ")]
            buy_url = first_book.get("buy_url") if isinstance(first_book, dict) else None
            if buy_url:
                kb_buttons.insert(0, InlineKeyboardButton(text="Buy this book", url=buy_url))
            kb = InlineKeyboardMarkup([kb_buttons])

            articles.append(
                InlineQueryResultArticle(
                    id=f"pvp-{d.get('song_id','x')}-{abs(hash(title))%100000}",
                    title=f"{title}",
                    description=desc,
                    input_message_content=InputTextMessageContent(msg_html, parse_mode=ParseMode.HTML, disable_web_page_preview=True),
                    reply_markup=kb,
                    thumbnail_url=_thumb(THUMB_PVP),
                )
            )

        summary = None
        if details:
            d0 = details[0]
            title = d0.get("title") or "(unknown title)"
            first_book = (d0.get("books") or [{}])[0]
            bname = first_book.get("book")
            bnum = first_book.get("song_number")
            sub = d0.get("author") or ""
            if bname:
                sub = (sub + " — " if sub else "") + f"{bname}" + (f" #{bnum}" if bnum is not None else "")
            actions = []
            if first_book.get("buy_url"):
                actions.append(ActionLink("Buy this book", first_book["buy_url"]))
            summary = Summary(label="PVP", title=title, subtitle=sub, actions=actions)

        return InlineResult(summary=summary, articles=articles)

    async def direct_search(self, query: str, options: Dict[str, Any], limit: int) -> DirectResult:
        try:
            details = await self._search_details(query, options, limit)
        except Exception as e:
            return DirectResult(blocks=[], error=str(e)[:300])

        if not details:
            return DirectResult(blocks=[ "<b>PrairieView Press:</b>\nNo results found." ])

        lines = []
        for i, d in enumerate(details, 1):
            lines.append(f"<b>PVP {i}.</b>\n{format_pvp_details(d)}")
        return DirectResult(blocks=["\n\n".join(lines)])

def songsearch_provider() -> Provider:
    return PVPProvider()
