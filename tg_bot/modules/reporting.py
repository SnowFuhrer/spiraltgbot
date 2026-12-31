import contextlib
import html

from tg_bot import log, SUDO_USERS, SARDEGNA_USERS, WHITELIST_USERS
from tg_bot.modules.helper_funcs.chat_status import user_not_admin
from tg_bot.modules.log_channel import loggable
from tg_bot.modules.sql import reporting_sql as sql
from telegram import Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    ContextTypes,
    filters,
)
import tg_bot.modules.sql.log_channel_sql as logsql
from telegram.helpers import mention_html
from tg_bot.modules.helper_funcs.decorators import kigcmd, kigmsg, kigcallback, rate_limit

from ..modules.helper_funcs.anonymous import user_admin, AdminPerms

REPORT_GROUP = 12
REPORT_IMMUNE_USERS = SUDO_USERS + SARDEGNA_USERS + WHITELIST_USERS


@kigcmd(command='reports')
@user_admin(AdminPerms.CAN_CHANGE_INFO)
@rate_limit(40, 60)
async def report_setting(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot, args = context.bot, context.args
    chat = update.effective_chat
    msg = update.effective_message

    if chat.type == chat.PRIVATE:
        if len(args) >= 1:
            if args[0] in ("yes", "on"):
                sql.set_user_setting(chat.id, True)
                await msg.reply_text(
                    "Turned on reporting! You'll be notified whenever anyone reports something."
                )

            elif args[0] in ("no", "off"):
                sql.set_user_setting(chat.id, False)
                await msg.reply_text("Turned off reporting! You wont get any reports.")
        else:
            await msg.reply_text(
                f"Your current report preference is: `{sql.user_should_report(chat.id)}`",
                parse_mode=ParseMode.MARKDOWN,
            )

    elif len(args) >= 1:
        if args[0] in ("yes", "on"):
            sql.set_chat_setting(chat.id, True)
            await msg.reply_text(
                "Turned on reporting! Admins who have turned on reports will be notified when /report "
                "or @admin is called."
            )

        elif args[0] in ("no", "off"):
            sql.set_chat_setting(chat.id, False)
            await msg.reply_text(
                "Turned off reporting! No admins will be notified on /report or @admin."
            )
    else:
        await msg.reply_text(
            f"This group's current setting is: `{sql.chat_should_report(chat.id)}`",
            parse_mode=ParseMode.MARKDOWN,
        )


async def _delete_quietly(message):
    with contextlib.suppress(TelegramError):
        await message.delete()


@kigcmd(command='report', filters=filters.ChatType.GROUPS, group=REPORT_GROUP)
@kigmsg(
    filters.Regex(r"(?i)(?<!\w)@admins?\b") & filters.ChatType.GROUPS,
    group=REPORT_GROUP,
)
@user_not_admin
@rate_limit(40, 60)
@loggable
async def report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    bot = context.bot
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    replied = message.reply_to_message

    if not sql.chat_should_report(chat.id):
        log.info("Report ignored in %s: reports are off (use /reports on)", chat.id)
        await _delete_quietly(message)
        return ""

    if replied and replied.from_user and not context.args:
        reported_id = replied.from_user.id
        if reported_id == user.id or reported_id in REPORT_IMMUNE_USERS:
            log.info("Report ignored in %s: target is the sender or an immune user", chat.id)
            await _delete_quietly(message)
            return ""

    chat_name = html.escape(chat.title or chat.username or str(chat.id))
    msg = f'{mention_html(user.id, user.first_name)} is calling for admins in "{chat_name}"!'

    # Include the text itself, because the original message gets deleted.
    text = message.text or ""
    pm_text = msg
    if len(text.split()) > 1:
        pm_text += f"\n\n{html.escape(text[:1000])}"

    reported = "Reported to admins."
    for admin in await bot.get_chat_administrators(chat.id):
        if admin.user.is_bot:  # AI didnt take over yet
            continue
        reported += f'<a href="tg://user?id={admin.user.id}">\u2063</a>'

        if not sql.user_should_report(admin.user.id):
            continue
        try:
            await bot.send_message(admin.user.id, pm_text, parse_mode=ParseMode.HTML)
            if replied:
                await replied.forward(admin.user.id)
        except Forbidden:
            log.warning("Can't PM admin %s: they haven't started the bot, or blocked it", admin.user.id)
        except TelegramError as excp:
            log.warning("Failed to send report to admin %s: %s", admin.user.id, excp)

    # Delete only after the admins have been alerted.
    await _delete_quietly(message)

    try:
        if replied:
            await replied.reply_text(reported, parse_mode=ParseMode.HTML)
        else:
            await bot.send_message(
                chat.id,
                reported,
                parse_mode=ParseMode.HTML,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
            )
    except TelegramError as excp:
        log.warning("Couldn't post the report notice in %s: %s", chat.id, excp)

    log_setting = logsql.get_chat_setting(chat.id)
    if not log_setting:
        logsql.set_chat_setting(logsql.LogChannelSettings(chat.id, True, True, True, True, True))
        log_setting = logsql.get_chat_setting(chat.id)
    return msg if log_setting.log_report else ""


def __migrate__(old_chat_id, new_chat_id):
    sql.migrate_chat(old_chat_id, new_chat_id)


def __chat_settings__(chat_id, _):
    return f"This chat is setup to send user reports to admins, via /report and @admin: `{sql.chat_should_report(chat_id)}`"


def __user_settings__(user_id):
    if sql.user_should_report(user_id) is True:
        return "You will receive reports from chats you're admin."
    else:
        return "You will *not* receive reports from chats you're admin."


@kigcallback(pattern=r"report_")
async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot = context.bot
    query = update.callback_query
    splitter = query.data.replace("report_", "").split("=")
    if splitter[1] == "kick":
        try:
            await bot.ban_chat_member(splitter[0], splitter[2])
            await bot.unban_chat_member(splitter[0], splitter[2])
            await query.answer("✅ Successfully kicked")
            return ""
        except Exception as err:
            await query.answer("🛑 Failed to kick")
            await bot.send_message(
                text=f"Error: {err}",
                chat_id=query.message.chat.id,
                parse_mode=ParseMode.HTML,
            )
    elif splitter[1] == "banned":
        try:
            await bot.ban_chat_member(splitter[0], splitter[2])
            await query.answer("✅  Succesfully Banned")
            return ""
        except Exception as err:
            await bot.send_message(
                text=f"Error: {err}",
                chat_id=query.message.chat.id,
                parse_mode=ParseMode.HTML,
            )
            await query.answer("🛑 Failed to Ban")
    elif splitter[1] == "delete":
        try:
            await bot.delete_message(splitter[0], splitter[3])
            await query.answer("✅ Message Deleted")
            return ""
        except Exception as err:
            await bot.send_message(
                text=f"Error: {err}",
                chat_id=query.message.chat.id,
                parse_mode=ParseMode.HTML,
            )
            await query.answer("🛑 Failed to delete message!")


from tg_bot.modules.language import gs


def get_help(chat):
    return gs(chat, "reports_help")


__mod_name__ = "Reporting"
