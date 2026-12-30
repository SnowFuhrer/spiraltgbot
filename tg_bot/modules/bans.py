import html
import re
from typing import List, Optional, Set, Tuple

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes, filters
from telegram.helpers import mention_html

from tg_bot import (
    DEV_USERS,
    SUDO_USERS,
    SARDEGNA_USERS,
    SUPPORT_USERS,
    OWNER_ID,
    WHITELIST_USERS,
    log as LOGGER,
)
from tg_bot.modules.helper_funcs.chat_status import (
    bot_admin,
    can_restrict,
    connection_status,
    is_user_admin,
    is_user_ban_protected,
    is_user_in_chat,
    is_support_plus,
)
from tg_bot.modules.helper_funcs.extraction import extract_user_and_text, extract_unt_fedban
from tg_bot.modules.helper_funcs.string_handling import extract_time
from tg_bot.modules.log_channel import loggable, gloggable
from tg_bot.modules.helper_funcs.decorators import kigcmd, rate_limit

from ..modules.helper_funcs.anonymous import user_admin, AdminPerms


BAN_FLAGS = {"f": "fed", "t": "temp", "g": "global", "s": "silent"}
FLAG_TOKEN = re.compile(r"^-[A-Za-z]+$")  # "-100123" (a chat ID) is not a flag
FLAG_HELP = "Flags: -f (fed), -t (temp), -g (global), -s (silent). Combine like -fs or -f -s."


def parse_ban_flags(args: List[str]) -> Tuple[Set[str], int, Optional[str]]:
    """Read leading flag tokens from args.
    Returns (flags, number of tokens consumed, first unknown token or None)."""
    flags: Set[str] = set()
    used = 0
    for arg in args:
        if not FLAG_TOKEN.match(arg):
            break
        letters = set(arg[1:].lower())
        if letters - BAN_FLAGS.keys():
            return flags, used, arg
        flags |= letters
        used += 1
    return flags, used, None


async def delete_command(message):
    try:
        await message.delete()
    except TelegramError:
        pass  # no delete rights / already gone


@kigcmd(command='ban', pass_args=True)
@rate_limit(40, 60)
async def ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ban [-f] [-t] [-g] [-s] <user> [time if -t] [reason]"""
    message = update.effective_message
    flags, _, unknown = parse_ban_flags(context.args or [])

    if unknown:
        await message.reply_text(f"Unknown flag: {unknown}\n{FLAG_HELP}")
        return
    if "t" in flags and flags & {"f", "g"}:
        await message.reply_text("-t can't be combined with -f or -g: fed and global bans are permanent.")
        return

    if flags & {"f", "g"}:
        await network_ban(update, context)
    else:
        await local_ban(update, context)


async def network_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ban -f and/or -g. Permissions are the fed/global ones, not chat admin."""
    from tg_bot.modules import ALL_MODULES

    message = update.effective_message
    user = update.effective_user
    args = context.args or []
    flags, skip, _ = parse_ban_flags(args)
    silent = "s" in flags

    if "f" in flags and "feds" not in ALL_MODULES:
        await message.reply_text("The federations module isn't loaded.")
        return
    if "g" in flags:
        if "antispam" not in ALL_MODULES:
            await message.reply_text("The antispam module isn't loaded.")
            return
        if not is_support_plus(update.effective_chat, user.id):
            await message.reply_text("Only support users and above can global ban.")
            return

    if "f" in flags:
        from tg_bot.modules.feds import fban_user

        # fed extraction also accepts IDs the bot hasn't seen yet
        user_id, reason = await extract_unt_fedban(message, args, skip)
        if not await fban_user(update, context, user_id, reason, silent):
            return
    else:
        user_id, reason = await extract_user_and_text(message, args, skip)

    if "g" in flags:
        from tg_bot.modules.antispam import gban_user

        if not await gban_user(update, context, user_id, reason, silent):
            return

    if silent:
        await delete_command(message)


@connection_status
@bot_admin
@can_restrict
@user_admin(AdminPerms.CAN_RESTRICT_MEMBERS)
@loggable
async def local_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    """/ban, /ban -t, /ban -s in this chat. Re-parses flags itself because the
    anonymous-admin flow re-calls it with only (update, context)."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    args = context.args or []
    bot = context.bot
    flags, skip, _ = parse_ban_flags(args)
    silent, temp = "s" in flags, "t" in flags

    if message.reply_to_message and message.reply_to_message.sender_chat:
        sender_chat = message.reply_to_message.sender_chat
        if temp:
            await message.reply_text("Channels can't be temp banned.")
            return ""
        try:
            banned = await bot.ban_chat_sender_chat(chat_id=chat.id, sender_chat_id=sender_chat.id)
        except BadRequest:
            banned = False
        if not banned:
            await message.reply_text("Failed to ban channel")
            return ""
        if silent:
            await delete_command(message)
        else:
            await message.reply_text(
                "Channel {} was banned successfully from {}".format(
                    html.escape(sender_chat.title or ""), html.escape(chat.title)
                ),
                parse_mode=ParseMode.HTML,
            )
        return (
            f"<b>{html.escape(chat.title)}:</b>\n"
            f"#BANNED\n"
            f"<b>Admin:</b> {mention_html(user.id, user.first_name)}\n"
            f"<b>Channel:</b> {html.escape(sender_chat.title or '')} ({sender_chat.id})"
        )

    user_id, reason = await extract_user_and_text(message, args, skip)

    if not user_id:
        await message.reply_text("I doubt that's a user.")
        return ""

    try:
        member = await chat.get_member(user_id)
    except BadRequest as excp:
        if excp.message != "User not found":
            raise
        await message.reply_text("Can't seem to find this person.")
        return ""

    if user_id == bot.id:
        await message.reply_text("Oh yeah, ban myself, noob!")
        return ""

    if await is_user_ban_protected(update, user_id, member) and user.id not in DEV_USERS:
        if user_id == OWNER_ID:
            await message.reply_text("I'd never ban my owner.")
        elif user_id in DEV_USERS:
            await message.reply_text("I can't act against our own.")
        elif user_id in SUDO_USERS:
            await message.reply_text("My sudos are ban immune")
        elif user_id in SUPPORT_USERS:
            await message.reply_text("My support users are ban immune")
        elif user_id in SARDEGNA_USERS:
            await message.reply_text("Bring an order from Eagle Union to fight a Sardegna.")
        elif user_id in WHITELIST_USERS:
            await message.reply_text("Neptunians are ban immune!")
        else:
            await message.reply_text("This user has immunity and cannot be banned.")
        return ""

    bantime = None
    time_val = ""
    if temp:
        if not reason:
            await message.reply_text("You haven't specified a time to ban this user for!")
            return ""
        time_val, *rest = reason.split(None, 1)
        time_val = time_val.lower()
        reason = rest[0] if rest else ""
        bantime = extract_time(message, time_val)
        if not bantime:
            return ""  # extract_time already replied

    log = (
        f"<b>{html.escape(chat.title)}:</b>\n"
        f"{'#TEMP BANNED' if temp else '#BANNED'}\n"
        f"<b>Admin:</b> {mention_html(user.id, user.first_name)}\n"
        f"<b>User:</b> {mention_html(member.user.id, member.user.first_name)}"
    )
    if temp:
        log += f"\n<b>Time:</b> {html.escape(time_val)}"
    if reason:
        log += f"\n<b>Reason:</b> <code>{html.escape(reason)}</code>"

    try:
        await bot.ban_chat_member(chat.id, user_id, until_date=bantime)
    except BadRequest as excp:
        LOGGER.warning(update)
        LOGGER.exception(
            "ERROR banning user %s in chat %s (%s) due to %s",
            user_id,
            chat.title,
            chat.id,
            excp.message,
        )
        await message.reply_text("Well damn, I can't ban that user.")
        return ""

    if silent:
        await delete_command(message)
        return log

    banned = mention_html(member.user.id, member.user.first_name)
    if temp:
        text = f"Banned! User {banned} will be banned for {html.escape(time_val)}."
    else:
        text = (
            f"{banned} was banned by {mention_html(user.id, user.first_name)} "
            f"in <b>{html.escape(chat.title)}</b>"
        )
    text += f"\n<b>Reason</b>: <code>{html.escape(reason or '')}</code>"
    try:
        await bot.send_message(chat.id, text, parse_mode=ParseMode.HTML)
    except TelegramError as excp:
        LOGGER.warning("Banned %s in %s but couldn't announce it: %s", user_id, chat.id, excp.message)
    return log


@kigcmd(command='kick', pass_args=True)
@connection_status
@bot_admin
@can_restrict
@user_admin(AdminPerms.CAN_RESTRICT_MEMBERS)
@rate_limit(40, 60)
@loggable
async def kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    log_message = ""
    bot, args = context.bot, (context.args or [])
    user_id, reason = await extract_user_and_text(message, args)

    if not user_id:
        await message.reply_text("I doubt that's a user.")
        return log_message

    try:
        member = await chat.get_member(user_id)
    except BadRequest as excp:
        if excp.message != 'User not found':
            raise
        await message.reply_text("I can't seem to find this user.")
        return log_message

    if user_id == bot.id:
        await message.reply_text("Yeahhh I'm not gonna do that.")
        return log_message

    if await is_user_ban_protected(update, user_id, member):
        await message.reply_text("I really wish I could kick this user....")
        return log_message

    try:
        await bot.ban_chat_member(chat.id, user_id)
        await bot.unban_chat_member(chat.id, user_id)
        await bot.send_message(
            chat.id,
            "{} was kicked by {} in <b>{}</b>\n<b>Reason</b>: <code>{}</code>".format(
                mention_html(member.user.id, member.user.first_name),
                mention_html(user.id, user.first_name),
                html.escape(message.chat.title),
                html.escape(reason or ""),
            ),
            parse_mode=ParseMode.HTML,
        )
        log = (
            f"<b>{html.escape(chat.title)}:</b>\n"
            f"#KICKED\n"
            f"<b>Admin:</b> {mention_html(user.id, user.first_name)}\n"
            f"<b>User:</b> {mention_html(member.user.id, member.user.first_name)}"
        )
        if reason:
            log += f"\n<b>Reason:</b> <code>{html.escape(reason)}</code>"
        return log

    except BadRequest:
        await message.reply_text("Well damn, I can't kick that user.")

    return log_message


@kigcmd(command='kickme', pass_args=True, filters=filters.ChatType.GROUPS)
@bot_admin
@can_restrict
@rate_limit(40, 60)
async def kickme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_message.from_user.id
    if await is_user_admin(update, user_id):
        await update.effective_message.reply_text("I wish I could... but you're an admin.")
        return

    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user_id)
        await context.bot.unban_chat_member(update.effective_chat.id, user_id)
        await update.effective_message.reply_text(
            "<i>kicks you out of the group</i>", parse_mode=ParseMode.HTML
        )
    except BadRequest:
        await update.effective_message.reply_text("Huh? I can't :/")


@kigcmd(command='unban', pass_args=True)
@connection_status
@bot_admin
@can_restrict
@user_admin(AdminPerms.CAN_RESTRICT_MEMBERS)
@rate_limit(40, 60)
@loggable
async def unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    log_message = ""
    bot, args = context.bot, (context.args or [])

    if message.reply_to_message and message.reply_to_message.sender_chat:
        r = await bot.unban_chat_sender_chat(
            chat_id=chat.id,
            sender_chat_id=message.reply_to_message.sender_chat.id,
        )
        if r:
            await message.reply_text(
                "Channel {} was unbanned successfully from {}".format(
                    html.escape(message.reply_to_message.sender_chat.title),
                    html.escape(chat.title),
                ),
                parse_mode=ParseMode.HTML,
            )
            return (
                f"<b>{html.escape(chat.title)}:</b>\n"
                f"#UNBANNED\n"
                f"<b>Admin:</b> {mention_html(user.id, user.first_name)}\n"
                f"<b>Channel:</b> {html.escape(message.reply_to_message.sender_chat.title)} "
                f"({message.reply_to_message.sender_chat.id})"
            )
        else:
            await message.reply_text("Failed to unban channel")
        return

    user_id, reason = await extract_user_and_text(message, args)
    if not user_id:
        await message.reply_text("I doubt that's a user.")
        return log_message

    try:
        member = await chat.get_member(user_id)
    except BadRequest as excp:
        if excp.message != 'User not found':
            raise
        await message.reply_text("I can't seem to find this user.")
        return log_message

    if user_id == bot.id:
        await message.reply_text("How would I unban myself if I wasn't here...?")
        return log_message

    if await is_user_in_chat(chat, user_id):
        await message.reply_text("Isn't this person already here??")
        return log_message

    await bot.unban_chat_member(chat.id, user_id)
    await bot.send_message(
        chat.id,
        "{} was unbanned by {} in <b>{}</b>\n<b>Reason</b>: <code>{}</code>".format(
            mention_html(member.user.id, member.user.first_name),
            mention_html(user.id, user.first_name),
            html.escape(message.chat.title),
            html.escape(reason or ""),
        ),
        parse_mode=ParseMode.HTML,
    )

    log = (
        f"<b>{html.escape(chat.title)}:</b>\n"
        f"#UNBANNED\n"
        f"<b>Admin:</b> {mention_html(user.id, user.first_name)}\n"
        f"<b>User:</b> {mention_html(member.user.id, member.user.first_name)}"
    )
    if reason:
        log += f"\n<b>Reason:</b> <code>{html.escape(reason)}</code>"

    return log


@kigcmd(command='selfunban', pass_args=True)
@connection_status
@bot_admin
@can_restrict
@gloggable
@rate_limit(40, 60)
async def selfunban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    message = update.effective_message
    user = update.effective_user
    bot, args = context.bot, (context.args or [])

    if user.id not in SUDO_USERS and user.id not in SARDEGNA_USERS:
        return

    try:
        chat_id = int(args[0])
    except Exception:
        await message.reply_text("Give a valid chat ID.")
        return

    chat = await bot.get_chat(chat_id)

    try:
        member = await chat.get_member(user.id)
    except BadRequest as excp:
        if excp.message == "User not found":
            await message.reply_text("I can't seem to find this user.")
            return
        else:
            raise

    if await is_user_in_chat(chat, user.id):
        await message.reply_text("Aren't you already in the chat??")
        return

    await bot.unban_chat_member(chat_id, user.id)
    await message.reply_text("Yep, I have unbanned you.")

    log = (
        f"<b>{html.escape(chat.title)}:</b>\n"
        f"#UNBANNED\n"
        f"<b>User:</b> {mention_html(member.user.id, member.user.first_name)}"
    )

    return log


from tg_bot.modules.language import gs


def get_help(chat):
    return gs(chat, "bans_help")


__mod_name__ = "Bans"
