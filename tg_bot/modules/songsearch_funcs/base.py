from __future__ import annotations
import asyncio
from dataclasses import dataclass, field
from typing import List, Optional, Protocol, Dict, Any, Tuple

@dataclass
class ActionLink:
    text: str
    url: str

@dataclass
class Summary:
    label: str           # e.g., "Stanza", "PrairieView Press", "Acappella Store"
    title: str           # short title to show in compact card
    subtitle: str = ""   # optional subline (authors, book, track)
    actions: List[ActionLink] = field(default_factory=list)

@dataclass
class InlineResult:
    summary: Optional[Summary]
    articles: List[Any]  # telegram.InlineQueryResultArticle entries

@dataclass
class DirectResult:
    blocks: List[str]            # HTML strings to send as one or more messages
    error: Optional[str] = None  # optional error string (HTML-safe)

class Provider(Protocol):
    key: str           # stable id, e.g. "stanza", "pvp", "tac"
    name: str          # display name
    priority: int      # for ordering in compact summary (lower first)

    def enabled(self) -> bool: ...

    async def inline_search(
        self, query: str, options: Dict[str, Any], limit: int, budget_ms: int
    ) -> InlineResult: ...

    async def direct_search(
        self, query: str, options: Dict[str, Any], limit: int
    ) -> DirectResult: ...

async def to_thread(fn, *a, **kw):
    return await asyncio.to_thread(fn, *a, **kw)
