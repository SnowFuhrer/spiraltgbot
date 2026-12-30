from typing import List, Optional, Tuple

from tg_bot import log
from tg_bot.modules.users import get_user_id
from telegram import Message, MessageEntity
from telegram.error import BadRequest


def _rest_after(text: Optional[str], words: int) -> str:
    """Return `text` without its first `words` whitespace-separated words
    ("" if nothing is left). Leading whitespace of the rest is dropped."""
    parts = (text or "").split(None, words)
    return parts[words] if len(parts) > words else ""


def id_from_reply(message, skip: int = 0):
    """User from the replied-to message; the text is everything after the
    command and `skip` leading flag words."""
    prev_message = message.reply_to_message
    if not prev_message:
        return None, None
    user_id = prev_message.from_user.id
    if prev_message.sender_chat:
        user_id = prev_message.sender_chat.id
    return user_id, _rest_after(message.text, 1 + skip)


async def extract_user(message: Message, args: List[str], skip: int = 0) -> Optional[int]:
    return (await extract_user_and_text(message, args, skip))[0]


async def extract_user_and_text(
    message: Message, args: List[str], skip: int = 0
) -> Tuple[Optional[int], Optional[str]]:
    """`skip` = number of leading words after the command to ignore
    (e.g. flags like `-g` in `/ban -g <user> <reason>`)."""
    prev_message = message.reply_to_message
    args = list(args or [])[skip:]
    text_to_parse = _rest_after(message.text, 1 + skip)

    if not text_to_parse:
        return id_from_reply(message, skip)  # only option possible

    text = ""

    entities = list(message.parse_entities([MessageEntity.TEXT_MENTION]))
    ent = entities[0] if entities else None

    # if entity offset matches (command end/text start) then all good
    if entities and ent and ent.offset == len(message.text) - len(text_to_parse):
        user_id = ent.user.id
        text = message.text[ent.offset + ent.length :]

    elif len(args) >= 1 and args[0].startswith("@"):
        user = args[0]
        user_id = await get_user_id(user)
        if not user_id:
            await message.reply_text(
                "No idea who this user is. You'll be able to interact with them if "
                "you reply to that person's message instead, or forward one of that user's messages."
            )
            return None, None
        else:
            text = _rest_after(text_to_parse, 1)

    elif len(args) >= 1 and args[0].lstrip("-").isdigit():
        user_id = int(args[0])
        text = _rest_after(text_to_parse, 1)

    elif prev_message:
        user_id, text = id_from_reply(message, skip)

    else:
        return None, None

    try:
        # PTB v20+: must await and obtain Bot via get_bot() or use context.bot at call site
        await message.get_bot().get_chat(user_id)
    except BadRequest as excp:
        if excp.message in ("User_id_invalid", "Chat not found"):
            await message.reply_text(
                "I don't seem to have interacted with this user before - please forward a message from "
                "them to give me control! (like a voodoo doll, I need a piece of them to be able "
                "to execute certain commands...)"
            )
        else:
            log.exception("Exception %s on user %s", excp.message, user_id)
        return None, None

    return user_id, text


def extract_text(message) -> str:
    return (
        message.text
        or message.caption
        or (message.sticker.emoji if message.sticker else None)
    )


async def extract_unt_fedban(
    message: Message, args: List[str], skip: int = 0
) -> Tuple[Optional[int], Optional[str]]:
    """Like extract_user_and_text, but also accepts numeric IDs the bot has
    never seen. `skip` works the same way."""
    prev_message = message.reply_to_message
    args = list(args or [])[skip:]
    text_to_parse = _rest_after(message.text, 1 + skip)

    if not text_to_parse:
        return id_from_reply(message, skip)  # only option possible

    text = ""

    entities = list(message.parse_entities([MessageEntity.TEXT_MENTION]))
    ent = entities[0] if entities else None

    if entities and ent and ent.offset == len(message.text) - len(text_to_parse):
        user_id = ent.user.id
        text = message.text[ent.offset + ent.length :]

    elif len(args) >= 1 and args[0].startswith("@"):
        user = args[0]
        user_id = await get_user_id(user)
        if not user_id and not isinstance(user_id, int):
            await message.reply_text(
                "I don't have users on my DB.You will be able to interact with them if "
                "you reply to the person's message, or forward one of the user's message"
            )
            return None, None
        else:
            text = _rest_after(text_to_parse, 1)

    elif len(args) >= 1 and args[0].lstrip("-").isdigit():
        user_id = int(args[0])
        text = _rest_after(text_to_parse, 1)

    elif prev_message:
        user_id, text = id_from_reply(message, skip)

    else:
        return None, None

    try:
        await message.get_bot().get_chat(user_id)
    except BadRequest as excp:
        if excp.message in ("User_id_invalid", "Chat not found") and not isinstance(
            user_id, int
        ):
            await message.reply_text(
                "I seem to have never interacted with this user "
                "Previously - please forward a message from them to give me control! "
                "(Like a voodoo doll, I need a piece to be able to "
                "run a certain command ...)"
            )
            return None, None
        elif excp.message != "Chat not found":
            log.exception("Exception %s on user %s", excp.message, user_id)
            return None, None
        elif not isinstance(user_id, int):
            return None, None

    return user_id, text


async def extract_user_fban(message: Message, args: List[str], skip: int = 0) -> Optional[int]:
    return (await extract_unt_fedban(message, args, skip))[0]
