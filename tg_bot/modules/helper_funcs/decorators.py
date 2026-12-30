import logging
import re
import time
import redis
import inspect
from functools import wraps
from typing import Optional, List, Callable, Union, Sequence, Pattern

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    InlineQueryHandler,
    ChosenInlineResultHandler,
    ContextTypes,
    filters as tg_filters,
)

from tg_bot import REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD, dispatcher
from tg_bot.modules.helper_funcs.handlers import CustomCommandHandler


# If you have PTB20-compatible disable handlers, keep these imports.
# Otherwise, the fallback below uses regular handlers.
try:
    from tg_bot.modules.disable import (
        DisableAbleCommandHandler,
        DisableAbleMessageHandler,
    )
    HAS_DISABLEABLE = True
except Exception:
    DisableAbleCommandHandler = None
    DisableAbleMessageHandler = None
    HAS_DISABLEABLE = False

redis_client = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
    password=REDIS_PASSWORD,
)


def rate_limit(messages_per_window: int, window_seconds: int):
    """
    Async-safe Redis-backed rate limiter decorator.
    Drops execution when the user exceeds messages_per_window within window_seconds.
    """
    def decorator(func):
        if inspect.iscoroutinefunction(func):
            @wraps(func)
            async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
                user_id = update.effective_user.id if update.effective_user else 0
                current_time = time.time()
                key = f"rate_limit:{user_id}"

                user_history = [float(t) for t in redis_client.lrange(key, 0, -1)]
                user_history = [t for t in user_history if current_time - t <= window_seconds]

                if len(user_history) >= messages_per_window:
                    logging.info(
                        f"Rate limit exceeded for user {user_id}. "
                        f"Allowed {messages_per_window} updates in {window_seconds} seconds."
                    )
                    return

                pipe = redis_client.pipeline()
                pipe.lpush(key, current_time)
                pipe.ltrim(key, 0, messages_per_window - 1)
                pipe.expire(key, window_seconds)
                pipe.execute()

                return await func(update, context)
            return wrapper
        else:
            @wraps(func)
            def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
                user_id = update.effective_user.id if update.effective_user else 0
                current_time = time.time()
                key = f"rate_limit:{user_id}"

                user_history = [float(t) for t in redis_client.lrange(key, 0, -1)]
                user_history = [t for t in user_history if current_time - t <= window_seconds]

                if len(user_history) >= messages_per_window:
                    logging.info(
                        f"Rate limit exceeded for user {user_id}. "
                        f"Allowed {messages_per_window} updates in {window_seconds} seconds."
                    )
                    return

                pipe = redis_client.pipeline()
                pipe.lpush(key, current_time)
                pipe.ltrim(key, 0, messages_per_window - 1)
                pipe.expire(key, window_seconds)
                pipe.execute()

                return func(update, context)
            return wrapper
    return decorator


class KigyoTelegramHandler:
    """
    PTB 20+ compatible decorator helper to register handlers on the Application
    (or a DispatcherShim exposing add_handler/remove_handler).
    """
    def __init__(self, dispatcher: Application):
        self._dispatcher = dispatcher

    @property
    def application(self) -> Application:
        # Back-compat attribute name used elsewhere in the codebase
        return self._dispatcher

    def _add_handler(self, handler, group: Optional[int] = None):
        if group is not None:
            self._dispatcher.add_handler(handler, group=group)
        else:
            self._dispatcher.add_handler(handler)

    def command(
        self,
        command: Union[str, List[str]],
        filters: Optional[tg_filters.BaseFilter] = None,
        admin_ok: bool = False,     # kept for compatibility; pass through if your DisableAble* uses it
        pass_args: bool = False,    # ignored in PTB 20+
        pass_chat_data: bool = False,  # ignored in PTB 20+
        can_disable: bool = True,
        group: Optional[int] = 40,
        block: bool = False,
    ):
        def decorator(func: Callable):
            commands = [command] if isinstance(command, str) else command

            # Prefer your disableable handler if it’s PTB20-ready; otherwise fall back to CustomCommandHandler.
            if can_disable and HAS_DISABLEABLE and DisableAbleCommandHandler is not None:
                handler = DisableAbleCommandHandler(
                    commands,
                    func,
                    filters=filters,
                    admin_ok=admin_ok,  # if your implementation supports it
                    block=block,
                )
            else:
                handler = CustomCommandHandler(
                    commands,
                    func,
                    extra_filters=filters,
                    block=block,
                )

            # FIX: call the correct helper
            self._add_handler(handler, group)
            logging.debug(f"[KIGCMD] Loaded handler {commands} for function {func.__name__}")
            return func
        return decorator

    def message(
        self,
        pattern: Optional[tg_filters.BaseFilter] = None,
        can_disable: bool = True,
        group: Optional[int] = 60,
        friendly: Optional[str] = None,  # kept for compatibility with your DisableAbleMessageHandler
        block: bool = False,
    ):
        def decorator(func: Callable):
            message_filter = pattern if pattern is not None else tg_filters.ALL

            if can_disable and HAS_DISABLEABLE and DisableAbleMessageHandler is not None:
                handler = DisableAbleMessageHandler(
                    message_filter,
                    func,
                    friendly=friendly,
                    block=block,
                )
            else:
                handler = MessageHandler(message_filter, func, block=block)

            self._add_handler(handler, group)
            logging.debug(f"[KIGMSG] Loaded filter for function {func.__name__}")
            return func
        return decorator

    def callbackquery(self, pattern: str = None, block: bool = False):
        def decorator(func: Callable):
            handler = CallbackQueryHandler(func, pattern=pattern, block=block)
            self._add_handler(handler)
            logging.debug(f"[KIGCALLBACK] Loaded callbackquery handler for function {func.__name__}")
            return func
        return decorator

    def inlinequery(
        self,
        pattern: Optional[Union[str, Pattern[str], Sequence[Union[str, Pattern[str]]]]] = None,
        *,
        cmds: Optional[Sequence[str]] = None,
        extra_patterns: Optional[Sequence[Union[str, Pattern[str]]]] = None,
        also_plain: bool = False,
        prefix: str = ".",
        arg_group: str = "arg",
        require_arg: bool = False,
        flags: int = re.I,
        block: bool = False,
        chat_types: Optional[List[str]] = None,
        group: Optional[int] = None,
        plain_group: Optional[int] = None,
        plain_block: Optional[bool] = None,
    ):
        r"""
        Registers one or more InlineQueryHandlers for the same callback.

        - pattern: str | compiled regex | list/tuple of those
        - cmds: list of dot-commands (e.g. ["info", "about"])
          Captures the rest as (?P<arg>...) so you can read it from context.matches[0].
        - also_plain: if True, also handle non-dot plain text (^(?!\s*\.).*\S$)
        - group/plain_group: priority buckets for command vs plain patterns
        - block/plain_block: concurrency control per registration
        - flags: re flags (default re.I)
        """
        PatternType = type(re.compile(""))

        def _compile(p) -> Pattern[str]:
            if isinstance(p, str):
                return re.compile(p, flags)
            if isinstance(p, PatternType):
                return p
            raise TypeError(f"inlinequery: unsupported pattern type: {type(p)!r}")

        def _ensure_list(x):
            if x is None:
                return []
            if isinstance(x, (list, tuple, set)):
                return list(x)
            return [x]

        # Build all patterns
        pats: list[Pattern[str]] = []

        if cmds:
            cmd_alt = "|".join(map(re.escape, cmds))
            arg_part = rf"\s+(?P<{arg_group}>.+)" if require_arg else rf"(?:\s+(?P<{arg_group}>.*))?"
            pats.append(re.compile(rf"^{re.escape(prefix)}(?:{cmd_alt})\b{arg_part}$", flags))

        for p in _ensure_list(pattern):
            pats.append(_compile(p))

        for p in _ensure_list(extra_patterns):
            pats.append(_compile(p))

        plain_pat: Optional[Pattern[str]] = None
        if also_plain:
            # at least one non-space and not starting with a dot
            plain_pat = re.compile(r"^(?!\s*\.).*\S$", flags)

        def decorator(func: Callable):
            # Register command/explicit patterns
            for pat in pats:
                handler = InlineQueryHandler(
                    func,
                    pattern=pat,
                    block=block,
                    chat_types=chat_types,
                )
                self._add_handler(handler, group)
                logging.debug(f"[KIGINLINE] Loaded inlinequery pattern {pat.pattern!r} for {func.__name__} (group={group}, block={block})")

            # Register plain pattern if requested
            if plain_pat is not None:
                handler = InlineQueryHandler(
                    func,
                    pattern=plain_pat,
                    block=(plain_block if plain_block is not None else block),
                    chat_types=chat_types,
                )
                self._add_handler(handler, (plain_group if plain_group is not None else group))
                logging.debug(f"[KIGINLINE] Loaded inlinequery plain pattern {plain_pat.pattern!r} for {func.__name__} (group={plain_group or group}, block={plain_block if plain_block is not None else block})")

            return func

        return decorator

    def chosen(self, block: bool = False):
        """
        Decorator to register a ChosenInlineResultHandler.
        Fires when a user selects (sends) one of your inline results.
        """
        def decorator(func: Callable):
            handler = ChosenInlineResultHandler(func, block=block)
            self._add_handler(handler)
            logging.debug(f"[KIGCHOSEN] Loaded chosen_inline_result handler for function {func.__name__}")
            return func
        return decorator


kigyo_handler = KigyoTelegramHandler(dispatcher)

kigcmd = kigyo_handler.command
kigmsg = kigyo_handler.message
kigcallback = kigyo_handler.callbackquery
kiginline = kigyo_handler.inlinequery
kigchosen = kigyo_handler.chosen
