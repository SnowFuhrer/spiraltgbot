from __future__ import annotations

import asyncio
import html
import os
import re
import time
import uuid
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

from telegram import (
    InlineQueryResultArticle,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    Update,
    InputFile,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError, Forbidden
from telegram.ext import ContextTypes, CallbackQueryHandler

from tg_bot import log, application
from tg_bot.modules.helper_funcs.decorators import kiginline, rate_limit
from tg_bot.modules.sql import lyrics_search_sql as lyrics_sql

__mod_name__ = "LyricsSearch"

# Trigger syntax: "@BotUsername .lyrics [music|speech|both] <query>"
MEDIA_TRIGGER = ".lyrics"

MAX_RESULTS = 40
DEFAULT_TYPE = "music"     # music | speech | both
DEFAULT_MODE = "mixed"     # mixed | phrase | fuzzy
DEFAULT_MIN_SCORE = 0.0

_TRIGGER_RE = re.compile(rf"^\s*{re.escape(MEDIA_TRIGGER)}(\s|$)", re.IGNORECASE)

# Reuse LTC paths/thumbnails convention from ltc_inline
LTC_ROOT = Path(os.getenv("LTC_ROOT", "/mnt/seagate/samba/ltc/")).resolve()
LTC_THUMBS_SUBDIR = Path("thumbnails")
LTC_PUBLIC_BASE_URL = os.getenv("LTC_PUBLIC_BASE_URL", "").strip()

# token -> (abs_path, caption_html, thumb_abs, created_ts)
_LYRICS_UPLOAD_TOKENS: Dict[str, Tuple[Path, str, Optional[Path], float]] = {}
_TOKEN_TTL = 10 * 60  # seconds


def _result_id(seed: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, seed).hex


def _shorten(text: str, max_len: int = 200) -> str:
    text = text or ""
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def _parse_type_and_query(arg: str) -> tuple[str, str]:
    """
    Optional first word: music | speech | both
    Examples:
      ".lyrics music amazing grace how sweet the sound"
      ".lyrics speech good day everyone"
      ".lyrics both somephrase"
    """
    arg = (arg or "").strip()
    if not arg:
        return DEFAULT_TYPE, ""

    parts = arg.split(maxsplit=1)
    first = parts[0].lower()
    if first in ("music", "speech", "both"):
        q = parts[1].strip() if len(parts) > 1 else ""
        return first, q
    return DEFAULT_TYPE, arg


def _help_article() -> InlineQueryResultArticle:
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Search music lyrics",
                    switch_inline_query_current_chat=f"{MEDIA_TRIGGER} music never gonna give you up",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Search speech",
                    switch_inline_query_current_chat=f"{MEDIA_TRIGGER} speech hello world",
                )
            ],
        ]
    )

    usage_html = (
        f"<b>Usage</b>: "
        f"<code>{MEDIA_TRIGGER} [music|speech|both] &lt;query&gt;</code>\n"
        f"Examples:\n"
        f"  <code>{MEDIA_TRIGGER} music never gonna give you up</code>\n"
        f"  <code>{MEDIA_TRIGGER} speech hello world</code>\n"
        f"  <code>{MEDIA_TRIGGER} guitar solo</code> (both types)"
    )

    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title="Search media (music/speech)",
        description=f"Usage: {MEDIA_TRIGGER} [music|speech|both] <query>",
        input_message_content=InputTextMessageContent(
            usage_html,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        ),
        reply_markup=kb,
    )


def _error_article(title: str, message: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title=title,
        description="Media search error",
        input_message_content=InputTextMessageContent(
            f"<b>{html.escape(title)}</b>\n<code>{html.escape(message)}</code>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        ),
    )


def _no_results_article(query: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title="No matches",
        description=_shorten(query, 64),
        input_message_content=InputTextMessageContent(
            f"No media segments found for: <b>{html.escape(query)}</b>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        ),
    )


def _audio_path_from_row(row: Dict[str, Any]) -> Optional[Path]:
    """
    Resolve the audio file path from DB row.

    If file_path is absolute, use it as-is.
    If relative, treat it as relative to LTC_ROOT (same tree as ltc_inline).
    """
    fp = str(row.get("file_path") or "").strip()
    if not fp:
        return None
    p = Path(fp)
    if not p.is_absolute():
        p = LTC_ROOT / p
    return p.resolve()


def _thumb_for_alias(alias: str) -> Tuple[Optional[Path], Optional[str]]:
    """
    Thumbnail lookup compatible with ltc_inline:
      LTC_ROOT / thumbnails/<alias>.jpg
      or LTC_ROOT / thumbnails/default.jpg
    """
    name = (alias or "").strip().lower()
    name = re.sub(r"[^a-z0-9_-]", "", name)

    name_jpg = LTC_ROOT / LTC_THUMBS_SUBDIR / f"{name}.jpg"
    default_jpg = LTC_ROOT / LTC_THUMBS_SUBDIR / "default.jpg"
    chosen = name_jpg if name_jpg.exists() else (default_jpg if default_jpg.exists() else None)

    if LTC_PUBLIC_BASE_URL and chosen:
        try:
            rel = chosen.relative_to(LTC_ROOT)
            return chosen, f"{LTC_PUBLIC_BASE_URL.rstrip('/')}/{rel.as_posix()}"
        except Exception:
            pass
    return chosen, None


def _cleanup_tokens():
    now = time.time()
    for k in list(_LYRICS_UPLOAD_TOKENS.keys()):
        if now - _LYRICS_UPLOAD_TOKENS[k][3] > _TOKEN_TTL:
            _LYRICS_UPLOAD_TOKENS.pop(k, None)


def _build_article_from_row(row: Dict[str, Any]) -> InlineQueryResultArticle:
    """
    Build an inline result that also carries a "Send Audio" button.

    The button triggers a callback that uploads the matching audio file
    and uses the same thumbnail logic as ltc_inline.
    """
    rtype = row.get("type") or "unknown"
    alias = row.get("alias") or "-"
    ts = row.get("ts") or "--:--.--"
    line = row.get("line") or ""
    file_path = row.get("file_path") or ""
    score = float(row.get("score", 0.0))
    rank = float(row.get("rank", 0.0))
    seg_id = row.get("segment_id")

    title = f"[{rtype}] {alias} {ts}".strip()
    description = _shorten(line, 200)

    body = (
        #f"<b>Type</b>: <code>{html.escape(str(rtype))}</code>\n"
        f"<b>Alias</b>: <code>{html.escape(str(alias))}</code>\n"
        #f"<b>Time</b>: <code>{html.escape(str(ts))}</code>\n\n"
        f"<b>Text</b>:\n{html.escape(line)}\n\n"
        #f"<b>File</b>:\n<code>{html.escape(str(file_path))}</code>\n\n"
        #f"<b>Score</b>: <code>{score:.1f}</code>   "
        #f"<b>Rank</b>: <code>{rank:.4f}</code>\n"
        #f"<b>Segment ID</b>: <code>{html.escape(str(seg_id))}</code>"
    )

    abs_path = _audio_path_from_row(row)
    thumb_abs, thumb_url = _thumb_for_alias(str(alias))
    caption_html = body

    _cleanup_tokens()

    # If we have a resolvable path, create a token and a "Send Audio" button.
    if abs_path is not None:
        token = uuid.uuid4().hex[:12]
        _LYRICS_UPLOAD_TOKENS[token] = (abs_path, caption_html, thumb_abs, time.time())
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(text="Send Audio", callback_data=f"lyrics_upload:{token}")],
                [InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=f"{MEDIA_TRIGGER} ")],
            ]
        )
    else:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=f"{MEDIA_TRIGGER} ")]]
        )

    rid_seed = f"{rtype}|{seg_id}|{row.get('start_time') or 0}|{alias}|{file_path}"
    rid = _result_id(rid_seed)

    return InlineQueryResultArticle(
        id=rid,
        title=title,
        description=description,
        input_message_content=InputTextMessageContent(
            body,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        ),
        reply_markup=kb,
        thumbnail_url=thumb_url,
    )


async def _send_local_audio(
    chat_id: int,
    path: Path,
    caption_html: str,
    thumb_abs: Optional[Path],
    context: ContextTypes.DEFAULT_TYPE,
):
    kwargs = dict(caption=caption_html, parse_mode=ParseMode.HTML)
    if thumb_abs and thumb_abs.exists():
        kwargs["thumbnail"] = InputFile(thumb_abs.open("rb"))
    await context.bot.send_audio(chat_id=chat_id, audio=InputFile(path.open("rb")), **kwargs)


async def lyrics_upload_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return

    try:
        action, token = q.data.split(":", 1)
    except ValueError:
        return
    if action != "lyrics_upload":
        return

    data = _LYRICS_UPLOAD_TOKENS.get(token)
    if not data:
        await q.answer("This upload link has expired. Please search again.", show_alert=True)
        return

    abs_path, caption_html, thumb_abs, created_ts = data

    # Safety: ensure path stays under LTC_ROOT
    try:
        abs_path.resolve().relative_to(LTC_ROOT)
    except Exception:
        await q.answer("Invalid file path.", show_alert=True)
        return

    target_chat_id = q.message.chat.id if q.message else q.from_user.id

    await q.answer("Uploading…")

    try:
        await _send_local_audio(target_chat_id, abs_path, caption_html, thumb_abs, context)
        _LYRICS_UPLOAD_TOKENS.pop(token, None)

        success_text = f"{(q.message.text_html if q.message else 'Upload') or 'Upload'}\n\n<b>Uploaded ✅</b>"
        if q.message:
            await q.message.edit_text(success_text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        else:
            await context.bot.edit_message_text(
                inline_message_id=q.inline_message_id,
                text=success_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

    except Forbidden:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(text="Start the bot to receive the file", url=f"https://t.me/{context.bot.username}")]]
        )
        warn = "I can’t message you yet. Tap Start on the bot, then press the button again."
        if q.message:
            try:
                await q.message.edit_reply_markup(reply_markup=kb)
            except Exception:
                pass
        else:
            try:
                await context.bot.edit_message_reply_markup(inline_message_id=q.inline_message_id, reply_markup=kb)
            except Exception:
                pass
        await q.answer(warn, show_alert=True)

    except TelegramError as e:
        err = f"Failed to upload: <code>{html.escape(str(e))}</code>"
        if q.message:
            await q.message.reply_text(err, parse_mode=ParseMode.HTML)
        else:
            await q.answer("Failed to upload. Check bot logs.", show_alert=True)


@kiginline(cmds=["lyrics"], group=50, block=True)
@rate_limit(80, 30)
async def inline_media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Inline search for media.

    Trigger in chat: "@YourBot .lyrics [music|speech|both] <query>"
    """
    iq = update.inline_query
    if not iq:
        return

    raw = iq.query or ""
    if not _TRIGGER_RE.match(raw):
        return

    raw_stripped = raw.strip()
    if raw_stripped.lower().startswith(MEDIA_TRIGGER):
        arg = raw_stripped[len(MEDIA_TRIGGER) :].strip()
    else:
        arg = raw_stripped

    if not arg:
        await iq.answer([_help_article()], cache_time=5, is_personal=True)
        return

    search_type, query_text = _parse_type_and_query(arg)
    if not query_text:
        await iq.answer([_help_article()], cache_time=5, is_personal=True)
        return

    try:
        results = await asyncio.to_thread(
            lyrics_sql.search_media,
            query_text,
            search_type=search_type,
            mode=DEFAULT_MODE,
            min_score=DEFAULT_MIN_SCORE,
            limit=MAX_RESULTS,
            alias=None,
            path_like=None,
        )
    except RuntimeError as e:
        log.exception("Media search configuration error: %s", e)
        art = _error_article("Media search configuration error", str(e))
        await iq.answer([art], cache_time=5, is_personal=True)
        return
    except Exception as e:
        log.exception("Media search failed: %s", e)
        art = _error_article("Media search failed", "Check bot logs for details.")
        await iq.answer([art], cache_time=5, is_personal=True)
        return

    if not results:
        art = _no_results_article(query_text)
        await iq.answer([art], cache_time=5, is_personal=True)
        return

    tg_results: List[InlineQueryResultArticle] = [
        _build_article_from_row(r) for r in results
    ]
    await iq.answer(tg_results, cache_time=5, is_personal=True)


# Register callback handler for "Send Audio" buttons
application.add_handler(CallbackQueryHandler(lyrics_upload_callback, pattern=r"^lyrics_upload:"))
