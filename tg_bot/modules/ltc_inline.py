import asyncio
import html
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
#from tg_bot.modules.ltc_inline import ltc_upload_callback
from telegram import (
    InlineQueryResultArticle,
    InlineQueryResultDocument,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    Update,
    InputFile,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError, Forbidden
from telegram.ext import ContextTypes, CallbackQueryHandler

from tg_bot import log, application, SUDO_USERS  # uses your existing logger
from tg_bot.modules.helper_funcs.decorators import kiginline, rate_limit

# Config
LTC_ROOT = Path(os.getenv("LTC_ROOT", "/mnt/seagate/samba/ltc/")).resolve()
LTC_AUDIO_SUBDIR = Path("recordings_save_trimmed")
LTC_THUMBS_SUBDIR = Path("thumbnails")
LTC_PUBLIC_BASE_URL = os.getenv("LTC_PUBLIC_BASE_URL", "").strip()  # e.g. https://files.example.com/ltc
MAX_RESULTS = int(os.getenv("LTC_MAX_RESULTS", "25"))

# Simple in-memory token cache for fallback uploads (no public URL)
# token -> (abs_path, caption, thumb_abs_path, created_ts)
_LTC_UPLOAD_TOKENS: Dict[str, Tuple[Path, str, Optional[Path], float]] = {}

_TOKEN_TTL = 10 * 60  # seconds


@dataclass
class LtcEntry:
    abs_path: Path
    rel_from_ltc: Path         # path relative to LTC_ROOT
    name: str                  # station/name
    date: str                  # YYYYMMDD
    time: str                  # HHMMSS
    size_mb: float
    thumb_abs: Optional[Path]
    thumb_url: Optional[str]
    doc_url: Optional[str]     # when public base URL is configured
    title: str                 # short title for the result
    caption_html: str          # HTML caption


def _sanitize_name(name: str) -> str:
    # allow only lowercase letters, digits, underscore, dash
    name = name.strip().lower()
    return re.sub(r"[^a-z0-9_-]", "", name)


def _is_valid_date(date: str) -> bool:
    return bool(re.fullmatch(r"\d{8}", date))


def _ltc_dirs_for_name(name: str) -> Path:
    return LTC_ROOT / LTC_AUDIO_SUBDIR / name


def _thumb_for_name(name: str) -> Tuple[Optional[Path], Optional[str]]:
    name_jpg = LTC_ROOT / LTC_THUMBS_SUBDIR / f"{name}.jpg"
    default_jpg = LTC_ROOT / LTC_THUMBS_SUBDIR / "default.jpg"
    chosen = name_jpg if name_jpg.exists() else (default_jpg if default_jpg.exists() else None)

    if LTC_PUBLIC_BASE_URL:
        # Build URL relative to LTC_ROOT
        rel = (chosen.relative_to(LTC_ROOT)).as_posix() if chosen else None
        return chosen, (f"{LTC_PUBLIC_BASE_URL.rstrip('/')}/{rel}" if rel else None)
    return chosen, None


def _public_url_for_rel(rel_from_ltc: Path) -> Optional[str]:
    if not LTC_PUBLIC_BASE_URL:
        return None
    return f"{LTC_PUBLIC_BASE_URL.rstrip('/')}/{rel_from_ltc.as_posix()}"


def _parse_file_datetime(fname: str) -> Optional[Tuple[str, str]]:
    # expected .../<name>_<YYYYMMDD>_<HHMMSS>_trimmed.mp3
    m = re.search(r"_(\d{8})_(\d{6})_trimmed\.mp3$", fname)
    if not m:
        return None
    return m.group(1), m.group(2)


def _human_mb(size_bytes: int) -> float:
    return round(size_bytes / (1024 * 1024), 2)


def _cleanup_tokens():
    now = time.time()
    for k in list(_LTC_UPLOAD_TOKENS.keys()):
        if now - _LTC_UPLOAD_TOKENS[k][3] > _TOKEN_TTL:
            _LTC_UPLOAD_TOKENS.pop(k, None)


def _find_entries(name: str, date: Optional[str]) -> List[LtcEntry]:
    name = _sanitize_name(name)
    base_dir = _ltc_dirs_for_name(name)
    if not base_dir.exists():
        return []

    # pattern by date
    if date and _is_valid_date(date):
        pattern = re.compile(rf"^{re.escape(name)}_{date}_(\d{{6}})_trimmed\.mp3$")
    else:
        pattern = re.compile(rf"^{re.escape(name)}_(\d{{8}})_(\d{{6}})_trimmed\.mp3$")

    entries: List[LtcEntry] = []
    try:
        for p in sorted(base_dir.glob("*.mp3"), key=lambda x: x.stat().st_mtime, reverse=True):
            m = pattern.match(p.name)
            if not m:
                continue

            # Extract date/time
            if date and _is_valid_date(date):
                dt_date = date
                dt_time = m.group(1)
            else:
                dt_date, dt_time = _parse_file_datetime(p.name) or ("00000000", "000000")

            rel_from_ltc = p.resolve().relative_to(LTC_ROOT)
            size_mb = _human_mb(p.stat().st_size)
            thumb_abs, thumb_url = _thumb_for_name(name)
            doc_url = _public_url_for_rel(rel_from_ltc)

            title = f"{name} {dt_date} {dt_time}"
            caption_html = (
                f"<b>{html.escape(name)}</b> • <code>{dt_date}</code> <code>{dt_time}</code>\n"
                #f"<b>Size</b>: <code>{size_mb} MB</code>"
            )

            entries.append(
                LtcEntry(
                    abs_path=p.resolve(),
                    rel_from_ltc=rel_from_ltc,
                    name=name,
                    date=dt_date,
                    time=dt_time,
                    size_mb=size_mb,
                    thumb_abs=thumb_abs,
                    thumb_url=thumb_url,
                    doc_url=doc_url,
                    title=title,
                    caption_html=caption_html,
                )
            )
            if len(entries) >= MAX_RESULTS:
                break
    except Exception as e:
        log.exception("LTC scan failed: %s", e)
    return entries


def _help_article() -> InlineQueryResultArticle:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(text="Try search", switch_inline_query_current_chat=".ltc beausejour 20251102")],
        ]
    )
    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title="Search LTC audio",
        description="Usage: .ltc <name> [YYYYMMDD]",
        input_message_content=InputTextMessageContent(
            "<b>Usage</b>: <code>.ltc &lt;name&gt; [YYYYMMDD]</code>\n"
            "Example: <code>.ltc beausejour 20251102</code>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        ),
        reply_markup=kb,
        thumbnail_url=f"{LTC_PUBLIC_BASE_URL.rstrip('/')}/thumbnails/default.jpg" if LTC_PUBLIC_BASE_URL else None,
    )

def _unauthorized_article(user_name: str = "User") -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title="Not authorized",
        description=f"{user_name} is not allowed to use .ltc",
        input_message_content=InputTextMessageContent(
            "This feature is restricted to sudo users.", parse_mode=ParseMode.HTML
        ),
    )

@kiginline(cmds=["ltc"], group=50, block=True)
@rate_limit(40, 60)
async def inline_ltc_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    match = context.matches[0] if context.matches else None
    query = ((match.groupdict().get("arg") if match else None) or "").strip() 
    uid = update.inline_query.from_user.id
    if uid not in SUDO_USERS:
        await update.inline_query.answer(
            [_unauthorized_article(update.inline_query.from_user.first_name or "User")],
            cache_time=5,
            is_personal=True,
        )
        return
    await inline_ltc_router(query, update, context)

def _result_id(seed: str) -> str:
    # stable but unique-enough ids per file path
    return uuid.uuid5(uuid.NAMESPACE_URL, seed).hex


async def inline_ltc_router(query: str, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Inline search for LTC audio: .ltc <name> [YYYYMMDD]
    If LTC_PUBLIC_BASE_URL is set, returns InlineQueryResultDocument for instant upload.
    Else, returns an Article with a button to upload via callback.
    """
    user = update.inline_query.from_user
    if user.id not in SUDO_USERS:
        await update.inline_query.answer([_unauthorized_article(user.first_name or "User")], cache_time=5, is_personal=True)
        return
    q = (query or "").strip()
    parts = q.split()
    if not parts:
        await update.inline_query.answer([_help_article()], cache_time=5, is_personal=True)
        return

    name = _sanitize_name(parts[0])
    date = parts[1] if len(parts) > 1 and _is_valid_date(parts[1]) else None

    log.info("LTC inline query: name=%s date=%s", name, date or "-")

    entries = _find_entries(name, date)

    if not entries:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".ltc ")]]
        )
        not_found = InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title="No matches",
            description=f"{name} {date or ''}".strip(),
            input_message_content=InputTextMessageContent(
                f"No audio found for <b>{html.escape(name)}</b> {html.escape(date or '')}".strip(),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            ),
            reply_markup=kb,
            thumbnail_url=(entries[0].thumb_url if entries else None),
        )
        await update.inline_query.answer([not_found], cache_time=5, is_personal=True)
        return

    results = []
    use_public = bool(LTC_PUBLIC_BASE_URL)

    if use_public:
        # Direct upload via HTTP URLs
        for e in entries:
            rid = _result_id(e.rel_from_ltc.as_posix())
            results.append(
                InlineQueryResultDocument(
                    id=rid,
                    title=f"{e.title} • {e.size_mb} MB",
                    document_url=e.doc_url,  # type: ignore[arg-type]
                    mime_type="audio/mpeg",
                    caption=e.caption_html,
                    parse_mode=ParseMode.HTML,
                    description=f"{e.name} {e.date} {e.time}",
                    thumbnail_url=e.thumb_url,
                )
            )
    else:
        # Fallback: article + callback to upload local file
        _cleanup_tokens()
        for e in entries:
            token = uuid.uuid4().hex[:12]
            _LTC_UPLOAD_TOKENS[token] = (e.abs_path, e.caption_html, e.thumb_abs, time.time())
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(text="Send Audio", callback_data=f"ltc_upload:{token}")],
                    [InlineKeyboardButton(text="Search again", switch_inline_query_current_chat=".ltc ")],
                ]
            )
            results.append(
                InlineQueryResultArticle(
                    id=_result_id(e.abs_path.as_posix()),
                    title=f"Upload: {e.title} • {e.size_mb} MB",
                    description=f"{e.name} {e.date} {e.time}",
                    input_message_content=InputTextMessageContent(
                        f"Ready to upload: <b>{html.escape(e.title)}</b>\nTap <b>Send Audio</b> below.",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    ),
                    reply_markup=kb,
                    thumbnail_url=e.thumb_url,
                )
            )

    await update.inline_query.answer(results, cache_time=5, is_personal=True)


async def _send_local_audio(chat_id: int, path: Path, caption_html: str, thumb_abs: Optional[Path], context: ContextTypes.DEFAULT_TYPE):
    kwargs = dict(caption=caption_html, parse_mode=ParseMode.HTML)
    if thumb_abs and thumb_abs.exists():
        kwargs["thumbnail"] = InputFile(thumb_abs.open("rb"))
    await context.bot.send_audio(chat_id=chat_id, audio=InputFile(path.open("rb")), **kwargs)

async def ltc_upload_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return

    try:
        action, token = q.data.split(":", 1)
    except ValueError:
        return
    if action != "ltc_upload":
        return

    data = _LTC_UPLOAD_TOKENS.get(token)
    if not data:
        await q.answer("This upload link has expired. Please search again.", show_alert=True)
        return

    abs_path, caption_html, thumb_abs, created_ts = data

    # Safety: ensure path lives under LTC_ROOT
    try:
        abs_path.resolve().relative_to(LTC_ROOT)
    except Exception:
        await q.answer("Invalid file path.", show_alert=True)
        return

    # If the inline button is in a chat where the bot is not a member,
    # Telegram gives inline_message_id only (q.message is None).
    # Fallback: DM the user if possible.
    target_chat_id = q.message.chat.id if q.message else q.from_user.id

    await q.answer("Uploading…")

    try:
        await _send_local_audio(target_chat_id, abs_path, caption_html, thumb_abs, context)
        # Cleanup token on success
        _LTC_UPLOAD_TOKENS.pop(token, None)

        # Update the inline message to show success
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
        # Can't DM the user (they never pressed Start)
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
        # Show a readable error
        err = f"Failed to upload: <code>{html.escape(str(e))}</code>"
        if q.message:
            await q.message.reply_text(err, parse_mode=ParseMode.HTML)
        else:
            await q.answer("Failed to upload. Check bot logs.", show_alert=True)

application.add_handler(CallbackQueryHandler(ltc_upload_callback, pattern=r"^ltc_upload:"))
