import re
import inspect
from typing import Iterable, List, Optional, Union

from telegram import Update
from telegram.ext import MessageHandler, ContextTypes
from telegram.ext import filters as tg_filters
from tg_bot import DEV_USERS, SUDO_USERS, WHITELIST_USERS, SUPPORT_USERS, SARDEGNA_USERS
import time
from collections import defaultdict, deque

try:
    from tg_bot import CUSTOM_CMD
except Exception:
    CUSTOM_CMD = False

CMD_STARTERS: List[str] = (CUSTOM_CMD or ["/", "!"])

class AntiSpam:
    def __init__(self):
        self.whitelist = set(
            (DEV_USERS or [])
            + (SUDO_USERS or [])
            + (WHITELIST_USERS or [])
            + (SUPPORT_USERS or [])
            + (SARDEGNA_USERS or [])
        )
        # (max hits, window in seconds) — values are experimental
        self.rates = [
            (6, 15),        # 6 / 15s
            (20, 60),       # 20 / minute
            (100, 3600),    # 100 / hour
            (1000, 86400),  # 1000 / day
        ]
        self.longest = max(window for _, window in self.rates)
        self.history: dict[int, deque] = defaultdict(deque)

    def check_user(self, user_id: Optional[int]) -> bool:
        """
        Return True if user should be ignored (rate-limited), else False.
        """
        if user_id is None or user_id in self.whitelist:
            return False

        now = time.monotonic()
        hits = self.history[user_id]

        # forget hits older than the longest window
        while hits and now - hits[0] > self.longest:
            hits.popleft()

        for limit, window in self.rates:
            if sum(1 for t in hits if now - t <= window) >= limit:
                return True

        hits.append(now)
        return False


SpamChecker = AntiSpam()
MessageHandlerChecker = AntiSpam()

class CustomCommandHandler(MessageHandler):
    """
    PTB 20+ compatible handler that supports multiple command prefixes (e.g. '/', '!').

    It uses a Regex filter internally and:
    - Respects mentions: '/cmd@ThisBot' will only trigger if it matches context.bot.username.
    - Populates context.args similar to CommandHandler.
    - Applies AntiSpam checks before invoking your callback.
    """

    def __init__(
        self,
        command: Union[str, Iterable[str]],
        callback,
        *,
        extra_filters: Optional[tg_filters.BaseFilter] = None,
        block: bool = False,
        prefixes: Optional[Iterable[str]] = None,
        # legacy kwargs for compatibility (ignored)
        **kwargs,
    ):
        self._orig_callback = callback
        self._commands = [command] if isinstance(command, str) else list(command)
        self._prefixes = list(prefixes) if prefixes else list(CMD_STARTERS)

        cmds_pattern = "|".join(re.escape(c) for c in self._commands)
        prefixes_pattern = "".join(re.escape(p) for p in self._prefixes)

        # Start-anchored command with optional @mention and args after space or EOL
        self._regex = re.compile(
            rf"^(?P<prefix>[{prefixes_pattern}])(?P<cmd>{cmds_pattern})"
            r"(?:@(?P<mention>[A-Za-z0-9_]{5,64}))?(?:\s|$)",
            re.IGNORECASE,
        )

        base_filter = tg_filters.Regex(self._regex) & tg_filters.TEXT
        if extra_filters is not None:
            base_filter = base_filter & extra_filters

        super().__init__(base_filter, self._callback_wrapper, block=block)

    async def _callback_wrapper(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        message = update.effective_message
        if not message or not message.text:
            return

        m = self._regex.match(message.text)
        if not m:
            return

        mention = m.group("mention")
        if mention and context.bot and mention.lower() != (context.bot.username or "").lower():
            # Mention to another bot -> ignore
            return

        # Anti-spam (only count commands actually meant for this bot)
        user_id = update.effective_user.id if update.effective_user else None
        if SpamChecker.check_user(user_id):
            return

        # Build args similar to CommandHandler
        args_str = message.text[m.end():].strip()
        args = args_str.split() if args_str else []
        context.args = args

        res = self._orig_callback(update, context)
        if inspect.isawaitable(res):
            await res
