# tg_bot/modules/songsearch_funcs/mycool_provider.py
from __future__ import annotations
from typing import Dict, Any
from .base import Provider, InlineResult, DirectResult, Summary

class MyCoolProvider(Provider):
    key = "mycool"
    name = "MyCool"
    priority = 40
    def enabled(self) -> bool: return True
    async def inline_search(self, query: str, options: Dict[str, Any], limit: int, budget_ms: int) -> InlineResult:
        # build articles list and a Summary if you want to appear on the compact card
        return InlineResult(summary=Summary(label="MyCool", title="Something"), articles=[])
    async def direct_search(self, query: str, options: Dict[str, Any], limit: int) -> DirectResult:
        return DirectResult(blocks=["<b>MyCool:</b>\nResults here"])

def songsearch_provider():
    return MyCoolProvider()
