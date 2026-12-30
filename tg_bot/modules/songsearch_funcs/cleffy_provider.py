from __future__ import annotations
import hashlib
import os
import re
import time
import json
import base64
import html
import asyncio
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse, quote_plus

from tg_bot import CLEFFY_REFRESH_TOKEN  # use app-provided token (no env)
import requests
from telegram import InlineQueryResultArticle, InputTextMessageContent, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode

from .base import Provider, Summary, InlineResult, DirectResult, to_thread, ActionLink

# ---------------------------------------------------------------------
# Config (match cleffy.py behavior)
# ---------------------------------------------------------------------

CLEFFY_WEB_BASE = os.getenv("CLEFFY_WEB_BASE", "https://cleffy.co").rstrip("/")
CLEFFY_API_BASE = os.getenv("CLEFFY_API_BASE", "https://cleffy.co").rstrip("/")

DEFAULT_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "User-Agent": "Cleffy Search Bot(SnowFuhrer)",
    "Origin": CLEFFY_WEB_BASE,
    "Referer": f"{CLEFFY_WEB_BASE}/browse",
}

THUMB_BASE = os.getenv("SONGSEARCH_THUMBNAIL_BASE", "").rstrip("/")
THUMB_COMPACT = os.getenv(
    "SONGSEARCH_THUMB_COMPACT",
    f"{THUMB_BASE}/compact.png" if THUMB_BASE else "https://res.cloudinary.com/dibpndwxe/image/upload/v1762929422/Screenshot_from_2025-11-11_23-33-19_l6aif6.png",
)
CLEFFY_THUMB_AVAILABLE = os.getenv(
    "CLEFFY_THUMB_AVAILABLE",
    "https://res.cloudinary.com/dibpndwxe/image/upload/v1762929422/Screenshot_from_2025-11-11_23-33-19_l6aif6.png",
)
CLEFFY_THUMB_UNAVAILABLE = os.getenv(
    "CLEFFY_THUMB_UNAVAILABLE",
    "https://res.cloudinary.com/dibpndwxe/image/upload/v1761787917/stanzaunavailable_esim4r.jpg",
)

STOPWORDS = {"the", "a", "an", "and", "of", "to", "in", "for", "on", "with"}

# ---------------------------------------------------------------------
# Helpers (ported from cleffy.py)
# ---------------------------------------------------------------------

def _esc(s: Optional[str]) -> str:
    return html.escape(s or "")

def _slugify(title: str) -> str:
    s = (title or "").strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"[\s_-]+", "-", s)
    return s.strip("-") or "song"

def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)

def _jwt_exp(token: str) -> Optional[int]:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)):
            return int(exp)
    except Exception:
        return None
    return None

def _cookie_get(jar: requests.cookies.RequestsCookieJar, name: str, domain_suffix: str):
    best = None
    for c in jar:
        if c.name == name and (c.domain == domain_suffix or c.domain.endswith("." + domain_suffix)):
            best = c
    return best

def _cleffy_thumb(hit: Dict[str, Any]) -> str:
    try:
        return CLEFFY_THUMB_AVAILABLE if (hit and (hit.get("pdfKey") or hit.get("pdf"))) else CLEFFY_THUMB_UNAVAILABLE
    except Exception:
        return CLEFFY_THUMB_AVAILABLE

# ---------------------------------------------------------------------
# Cleffy API client with automatic token refresh
# - First tries the search directly
# - Refreshes on 401/403
# - Proactive refresh only if an expiry is known and near
# - Accepts both Set-Cookie rotation and JSON token fields from /api/users/me
# ---------------------------------------------------------------------

class CleffyApi:
    def __init__(
        self,
        base_url: str = CLEFFY_API_BASE,
        refresh_path: str = "/api/users/me",            # kept for fallback
        search_path: str = "/api/search",
        refresh_margin: int = 600,
        bootstrap_token: Optional[str] = None,          # this is the LONG-LIVED base64 "refresh/broker" token
        token_mint_path: str = "/api/users/me/token",   # endpoint that mints access JWTs
    ):
        self.base_url = base_url.rstrip("/")
        self.refresh_path = refresh_path
        self.search_path = search_path
        self.token_mint_path = token_mint_path
        self.refresh_margin = int(refresh_margin)

        self.host = urlparse(self.base_url).hostname or "cleffy.co"

        self.s = requests.Session()
        self.s.headers.update(DEFAULT_HEADERS)

        # Long-lived broker token (NOT a JWT with exp)
        self.refresh_token: Optional[str] = None

        # Short-lived access JWT used for API requests
        self.access_token: Optional[str] = None
        self.access_exp: Optional[int] = None
        self.cookie_exp: Optional[int] = None

        tok = (bootstrap_token or "").strip()
        if tok.lower().startswith("bearer "):
            tok = tok.split(" ", 1)[1].strip()
        if tok:
            self.refresh_token = tok  # do not install as Authorization for general requests

    # ---- helpers ----

    def _install_access(self, token: str):
        self.access_token = token
        self.s.headers["Authorization"] = f"Bearer {token}"
        # keep cookie in sync for server paths that rely on it
        self.s.cookies.set("accessToken", token, domain=self.host, path="/", secure=True)
        self.access_exp = _jwt_exp(token)

    def _sync_header_from_cookie(self) -> bool:
        c = _cookie_get(self.s.cookies, "accessToken", self.host)
        if not c:
            return False
        if getattr(c, "expires", None):
            try:
                self.cookie_exp = int(c.expires)
            except Exception:
                pass
        if self.s.headers.get("Authorization") != f"Bearer {c.value}":
            self.s.headers["Authorization"] = f"Bearer {c.value}"
            self.access_token = c.value
            self.access_exp = _jwt_exp(self.access_token)
            return True
        return False

    def _extract_tokens_json(self, payload: Any) -> Dict[str, Optional[Any]]:
        if not isinstance(payload, dict):
            return {"access": None, "refresh": None, "expires_in": None}
        def pick(d: Dict[str, Any], *keys: str):
            for k in keys:
                if k in d and d[k]:
                    return d[k]
            return None
        candidates = [payload]
        for k in ("data", "auth", "tokens", "user"):
            v = payload.get(k)
            if isinstance(v, dict):
                candidates.append(v)
        access = refresh = expires_in = None
        for d in candidates:
            access = access or pick(d, "access_token", "accessToken", "jwt", "token")
            refresh = refresh or pick(d, "refresh_token", "refreshToken")
            expires_in = expires_in or pick(d, "expires_in", "expiresIn")
        return {"access": access, "refresh": refresh, "expires_in": expires_in}

    def _needs_refresh(self) -> bool:
        candidates = [t for t in (self.access_exp, self.cookie_exp) if isinstance(t, int)]
        if not candidates:
            return False  # unknown expiry -> try request first
        exp = min(candidates)
        remaining = exp - int(time.time())
        return remaining <= self.refresh_margin

    # ---- mint a fresh access token using the long-lived broker ----

    def _refresh_access_via_token_endpoint(self) -> bool:
        if not self.refresh_token:
            return False

        url = f"{self.base_url}{self.token_mint_path}"
        params = {"setCookie": "true"}  # server will also rotate Set-Cookie: accessToken=...
        # IMPORTANT: use refresh token only for this mint call
        headers = dict(self.s.headers)
        headers["Authorization"] = f"Bearer {self.refresh_token}"

        r = self.s.get(url, params=params, headers=headers, timeout=20)
        if not r.ok:
            return False

        # Try JSON first
        access_from_json = None
        try:
            data = r.json()
            toks = self._extract_tokens_json(data or {})
            access_from_json = toks.get("access")
        except Exception:
            pass

        if access_from_json:
            self._install_access(access_from_json)

        # Also honor Set-Cookie rotation
        self._sync_header_from_cookie()
        c = _cookie_get(self.s.cookies, "accessToken", self.host)
        if c and getattr(c, "expires", None):
            try:
                self.cookie_exp = int(c.expires)
            except Exception:
                pass

        return bool(self.access_token)


    def _refresh_via_me(self) -> bool:
        url = f"{self.base_url}{self.refresh_path}"
        # Try with Authorization header
        r = self.s.get(url, timeout=20)
        if r.ok:
            # 1) JSON token fields (if server returns them)
            try:
                data = r.json()
            except Exception:
                data = None
            if data:
                toks = self._extract_tokens_json(data)
                if toks.get("access"):
                    self._install_token(toks["access"])
            # 2) Set-Cookie rotation
            updated = self._sync_header_from_cookie()
            c = _cookie_get(self.s.cookies, "accessToken", self.host)
            if c and getattr(c, "expires", None):
                try:
                    self.cookie_exp = int(c.expires)
                except Exception:
                    pass
            return True

        # Retry cookie-only
        try:
            self.s.headers.pop("Authorization", None)
            r2 = self.s.get(url, timeout=20)
            if r2.ok:
                try:
                    data2 = r2.json()
                except Exception:
                    data2 = None
                if data2:
                    toks2 = self._extract_tokens_json(data2)
                    if toks2.get("access"):
                        self._install_token(toks2["access"])
                self._sync_header_from_cookie()
                c = _cookie_get(self.s.cookies, "accessToken", self.host)
                if c and getattr(c, "expires", None):
                    try:
                        self.cookie_exp = int(c.expires)
                    except Exception:
                        pass
                return True
        finally:
            self._sync_header_from_cookie()

        return False

    # ---- public ----

    def search(self, query: str) -> Dict[str, Any]:
        if not self.refresh_token:
            raise RuntimeError("CLEFFY_REFRESH_TOKEN is not installed (expected long-lived 'broker' token).")

        # Ensure we have a valid access token
        if not self.access_token:
            if not self._refresh_access_via_token_endpoint():
                # try legacy fallback once
                if not self._refresh_via_me():
                    raise RuntimeError("Failed to mint access token via /api/users/me/token")

        # Proactive refresh only if we know the expiry and it's close
        if self._needs_refresh():
            self._refresh_access_via_token_endpoint()

        # Perform search
        self.s.headers["Referer"] = f"{self.base_url}/browse?q={quote_plus(query)}"
        url = f"{self.base_url}{self.search_path}"
        params = {"query": query}
        r = self.s.get(url, params=params, timeout=30)

        # If access expired, refresh once and retry
        if r.status_code in (401, 403):
            if not self._refresh_access_via_token_endpoint():
                # fallback one last time
                if not self._refresh_via_me():
                    raise RuntimeError("Unauthorized and refresh failed; check CLEFFY_REFRESH_TOKEN.")
            r = self.s.get(url, params=params, timeout=30)

        r.raise_for_status()
        data = r.json()
        return {"hits": data.get("hits", [])}

# ---------------------------------------------------------------------
# Formatting (robust to Cleffy fields)
# ---------------------------------------------------------------------

def cleffy_pick_title(hit: Dict[str, Any]) -> str:
    for k in ("title", "altTitle", "name", "firstLine"):
        v = hit.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""

def _first_line(hit: Dict[str, Any]) -> str:
    return (hit.get("subtitle") or hit.get("firstLine") or hit.get("chorus") or "—") or "—"

def _year(hit: Dict[str, Any]) -> Optional[str]:
    return hit.get("yearPublished") or hit.get("publishedYear") or hit.get("year")

def _pdf_key(hit: Dict[str, Any]) -> Optional[str]:
    return hit.get("pdfKey") or hit.get("pdf") or hit.get("pdf_key")

def cleffy_is_meaningful(hit: Dict[str, Any]) -> bool:
    return bool(cleffy_pick_title(hit))

def cleffy_inline_desc(hit: Dict[str, Any], max_len: int = 110) -> str:
    def shorten(s: str, n: int) -> str:
        s = (s or "").strip()
        return s if len(s) <= n else s[: n - 1] + "…"
    first_line = (_first_line(hit) or "").strip()
    year = str(_year(hit) or "—").strip()
    prefix = "Cleffy • First: "
    core = shorten(first_line or "—", max_len - len(prefix))
    desc = prefix + core
    extra = " • Year: "
    space_left = max_len - len(desc)
    if year != "—" and space_left > len(extra) + 4:
        desc += extra + shorten(year, space_left - len(extra))
    return desc

def _inline_result_id(hit: Dict[str, Any], idx: int) -> str:
    # Build a compact, collision-resistant id within Telegram’s 1–64 byte limit
    sid = str(hit.get("id") or "")
    pdf = str(hit.get("pdfKey") or hit.get("pdf") or "")
    title = cleffy_pick_title(hit)
    first = str(hit.get("firstLine") or hit.get("subtitle") or "")
    payload = f"cleffy|{sid}|{pdf}|{title}|{first}|{idx}"
    digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=10).hexdigest()  # 20 hex chars
    return f"clef_{digest}_{idx}"  # ~27-30 chars, safe and unique per result

def cleffy_share_url(hit: Dict[str, Any]) -> Optional[str]:
    sid = hit.get("id")
    title = cleffy_pick_title(hit)
    slug = hit.get("slug") or _slugify(title)
    if sid is None:
        return None
    return f"{CLEFFY_WEB_BASE}/view/{sid}/{slug}"

def cleffy_format_hit(hit: Dict[str, Any]) -> str:
    sid = hit.get("id")
    title = cleffy_pick_title(hit) or (f"Untitled (ID {sid})" if sid is not None else "Untitled")
    url = cleffy_share_url(hit)

    title_html = _esc(title)
    if url:
        title_html = f'<a href="{url}">{title_html}</a>'

    first_line = _esc(_first_line(hit))
    year = _esc(str(_year(hit) or "—"))
    pdf_html = cleffy_pdf_display(hit)  # <-- changed

    lines = [
        f"<b>Title:</b> {title_html}",
        f"<b>First line:</b> {first_line}",
        f"<b>Year:</b> {year}",
        f"<b>PDF:</b> {pdf_html}",      # <-- changed
    ]
    return "\n".join(lines)

def _norm(s: Optional[str]) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s

def _tokens(s: Optional[str]) -> List[str]:
    return [t for t in _norm(s).split() if t]

def _qtokens(s: Optional[str]) -> List[str]:
    toks = [t for t in _tokens(s) if t not in STOPWORDS]
    return toks or _tokens(s)  # fall back if all were stopwords

def _bigrams(words: List[str]) -> List[str]:
    return [" ".join(words[i:i+2]) for i in range(len(words)-1)]

def _best_title_field(hit: Dict[str, Any]) -> str:
    for k in ("title", "altTitle", "name"):
        v = hit.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""

def _lyric_blob(hit: Dict[str, Any]) -> str:
    return " ".join([
        hit.get("firstLine") or "",
        hit.get("subtitle") or "",
        hit.get("chorus") or "",
    ])

def _coverage(qtok: List[str], text: str) -> float:
    if not qtok:
        return 0.0
    ftok = set(_tokens(text))
    return len(set(qtok) & ftok) / max(1, len(set(qtok)))

def _phrase_hit(bigrams: List[str], *fields: str) -> bool:
    fields_norm = [ _norm(f) for f in fields if f ]
    return any(bg and any(bg in f for f in fields_norm) for bg in bigrams)

def _extract_title_mode(query: str) -> (str, bool):
    q = query.strip()
    m = re.match(r"^\s*(?:\.song|song:)\s*(.*)$", q, flags=re.I)
    if m:
        q = m.group(1).strip()
    strict = False
    if len(q) >= 2 and q.startswith('"') and q.endswith('"'):
        strict = True
        q = q[1:-1].strip()
    return q, strict

def _soft_gate(hit: Dict[str, Any], qnorm: str, qtok: List[str], bigrams: List[str], strict: bool) -> bool:
    title = _best_title_field(hit)
    first_line = hit.get("firstLine") or ""
    lyr = _lyric_blob(hit)

    cov_title = _coverage(qtok, title)
    cov_lyric = _coverage(qtok, lyr)
    phrase_title = _phrase_hit(bigrams, title)
    phrase_first = _phrase_hit(bigrams, first_line)
    phrase_any = phrase_title or phrase_first or _phrase_hit(bigrams, lyr)

    # For one-word queries, require the token in title or first line to cut noise
    if len(qtok) == 1:
        t = qtok[0]
        if t not in _norm(title).split() and t not in _norm(first_line).split():
            return False

    if strict:
        # quoted queries: still not "title-only", but require a phrase anywhere prominent
        return phrase_title or phrase_first or cov_title >= 0.6

    # Soft acceptance: any strong signal is enough
    if phrase_title or phrase_first:
        return True
    if cov_title >= 0.5:
        return True
    if cov_lyric >= 0.6:
        return True

    # Last chance: strong fuzzy similarity of title to the whole query
    try:
        from difflib import SequenceMatcher
        ratio = SequenceMatcher(None, _norm(title), qnorm).ratio()
        if ratio >= 0.82:
            return True
    except Exception:
        pass

    return False

def _score_hit_soft(hit: Dict[str, Any], qnorm: str, qtok: List[str], bigrams: List[str]) -> float:
    title = _best_title_field(hit)
    first_line = hit.get("firstLine") or ""
    lyr = _lyric_blob(hit)
    title_norm = _norm(title)

    cov_title = _coverage(qtok, title)
    cov_lyric = _coverage(qtok, lyr)
    phrase_title = _phrase_hit(bigrams, title)
    phrase_first = _phrase_hit(bigrams, first_line)
    phrase_any = phrase_title or phrase_first or _phrase_hit(bigrams, lyr)

    score = 0.0
    # Title strength
    if title_norm == qnorm:
        score += 120
    if title_norm.startswith(qnorm) and qnorm:
        score += 80
    if qnorm and qnorm in title_norm:
        score += 50

    # Coverage weights
    score += 45 * cov_title + 25 * cov_lyric

    # Phrase bonuses
    if phrase_title:
        score += 30
    if phrase_first:
        score += 22
    elif phrase_any:
        score += 12

    # Fuzzy similarity on title
    try:
        from difflib import SequenceMatcher
        score += 22 * SequenceMatcher(None, title_norm, qnorm).ratio()
    except Exception:
        pass

    # Small boosts
    if _pdf_key(hit):
        score += 6

    return score

def _dynamic_cut(scored: List[tuple], keep_top: int = 8, thr_frac: float = 0.62, thr_abs: float = 28.0) -> List[Dict[str, Any]]:
    if not scored:
        return []
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[0][0]
    cut = max(thr_abs, top * thr_frac)

    kept: List[Dict[str, Any]] = []
    seen_titles = set()
    for idx, (sc, h) in enumerate(scored):
        tnorm = _norm(_best_title_field(h))
        if tnorm and tnorm in seen_titles:
            continue
        if idx < keep_top or sc >= cut:
            kept.append(h)
            seen_titles.add(tnorm)
    return kept

def _rerank_hits_soft(query: str, hits: List[Dict[str, Any]], strict: bool) -> List[Dict[str, Any]]:
    qnorm = _norm(query)
    qtok = _qtokens(query)
    bigrams = _bigrams(qtok)

    # Soft gate
    gated = [h for h in hits if _soft_gate(h, qnorm, qtok, bigrams, strict)]

    # Score and cut
    scored = [( _score_hit_soft(h, qnorm, qtok, bigrams), h ) for h in gated]
    return _dynamic_cut(scored)

def cleffy_download_url(hit: Dict[str, Any]) -> Optional[str]:
    sid = hit.get("id")
    if sid is None or not _pdf_key(hit):
        return None
    base = CLEFFY_API_BASE.rstrip("/")
    return f"{base}/api/songs/{sid}/download"

def cleffy_pdf_url(hit: Dict[str, Any]) -> Optional[str]:
    # 1) Direct download by id
    direct = cleffy_download_url(hit)
    if direct:
        return direct

    # 2) Otherwise try explicit URL-ish fields (if the API ever provides them)
    v = (
        hit.get("pdfUrl")
        or hit.get("pdfURL")
        or hit.get("pdfLink")
        or hit.get("pdf_link")
        or _pdf_key(hit)
    )
    if not v:
        return None
    s = str(v).strip()

    # Absolute/protocol-relative URLs: use as-is
    if re.match(r"^(?:https?:)?//", s):
        return ("https:" + s) if s.startswith("//") else s

    # 3) Fallback to share page with a download hint
    share = cleffy_share_url(hit)
    return f"{share}?download=1" if share else None

def cleffy_pdf_display(hit: Dict[str, Any]) -> str:
    url = cleffy_pdf_url(hit)
    if url:
        return f'<a href="{_esc(url)}">Download PDF</a>'
    return _esc(_pdf_key(hit) or "—")

def cleffy_pdf_display(hit: Dict[str, Any]) -> str:
    url = cleffy_pdf_url(hit)
    if url:
        return f'<a href="{_esc(url)}">Download PDF</a>'
    key = _pdf_key(hit)
    return _esc(key or "—")

# ---------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------

class CleffyProvider(Provider):
    key = "cleffy"
    name = "Cleffy"
    priority = 40

    def __init__(self):
        refresh = (CLEFFY_REFRESH_TOKEN or "").strip()
        if refresh.lower().startswith("bearer "):
            refresh = refresh.split(" ", 1)[1].strip()
        self.client = CleffyApi(
            base_url=CLEFFY_API_BASE,
            refresh_path="/api/users/me",
            search_path="/api/search",
            refresh_margin=600,
            bootstrap_token=refresh if refresh else None,  # long-lived broker token only
            token_mint_path="/api/users/me/token",
        )

    def enabled(self) -> bool:
        return bool(CLEFFY_REFRESH_TOKEN)

    async def _search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        q_core, strict = _extract_title_mode(query)

        # Don’t force quotes to the API; let our soft layer guide results
        data = await to_thread(self.client.search, q_core)
        raw_hits = data.get("hits") or []
        hits = [h for h in raw_hits if isinstance(h, dict) and cleffy_is_meaningful(h)]

        hits = _rerank_hits_soft(q_core, hits, strict=strict)
        return hits[:limit]

    async def inline_search(self, query: str, options: Dict[str, Any], limit: int, budget_ms: int) -> InlineResult:
        try:
            hits_task = asyncio.create_task(self._search(query, limit))
            hits = await asyncio.wait_for(hits_task, timeout=budget_ms / 1000.0)
        except Exception:
            return InlineResult(summary=None, articles=[])

        articles = []
        for i, h in enumerate(hits):
            sid = h.get("id")
            title = cleffy_pick_title(h) or f"Cleffy item {sid}"
            desc = cleffy_inline_desc(h, max_len=110)
            msg_html = cleffy_format_hit(h)
            open_url = cleffy_share_url(h) or CLEFFY_WEB_BASE
            pdf_url = cleffy_pdf_url(h)

            kb_rows = []
            if pdf_url:
                kb_rows.append([InlineKeyboardButton(text="Download PDF", url=pdf_url)])

            kb_rows.append([
                InlineKeyboardButton(text="Open on Cleffy", url=open_url),
                InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".song "),
            ])

            kb = InlineKeyboardMarkup(kb_rows)
            result_id = _inline_result_id(h, i)  # <-- new
            articles.append(
                InlineQueryResultArticle(
                    id=result_id,
                    title=title,
                    description=desc,
                    input_message_content=InputTextMessageContent(
                        msg_html, parse_mode=ParseMode.HTML, disable_web_page_preview=True
                    ),
                    reply_markup=kb,
                    thumbnail_url=_cleffy_thumb(h),
                )
            )

        summary = None
        if hits:
            h0 = hits[0]
            title = cleffy_pick_title(h0) or "Item"
            url = cleffy_share_url(h0)
            actions = [ActionLink("Open on Cleffy", url)] if url else []
            summary = Summary(label="Cleffy", title=title, subtitle="", actions=actions)

        return InlineResult(summary=summary, articles=articles)

    async def direct_search(self, query: str, options: Dict[str, Any], limit: int) -> DirectResult:
        if not CLEFFY_REFRESH_TOKEN:
            return DirectResult(blocks=[], error="CLEFFY_REFRESH_TOKEN is not configured in tg_bot.")
        try:
            hits = await self._search(query, limit)
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", None)
            if code in (401, 403):
                return DirectResult(blocks=[], error="Unauthorized. Token may be expired; update CLEFFY_REFRESH_TOKEN.")
            return DirectResult(blocks=[], error=f"HTTP error: {e}")
        except Exception as e:
            return DirectResult(blocks=[], error=str(e)[:300])

        if not hits:
            return DirectResult(blocks=["<b>Cleffy:</b>\nNo results found."])

        lines = []
        for i, h in enumerate(hits, 1):
            lines.append(f"<b>Cleffy {i}.</b>\n{cleffy_format_hit(h)}")
        return DirectResult(blocks=["\n\n".join(lines)])

def songsearch_provider() -> Provider:
    return CleffyProvider()
