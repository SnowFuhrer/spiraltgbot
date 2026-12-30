from __future__ import annotations
import importlib
import logging
import pkgutil
import sys
from typing import List, Optional
from .base import Provider

_PROVIDERS: Optional[List[Provider]] = None
log = logging.getLogger("[Enterprise]")  # the bot's logger, so messages reach its log on the server

def _iter_modules(pkg_name: str):
    pkg = importlib.import_module(pkg_name)
    if not hasattr(pkg, "__path__"):
        return
    for m in pkgutil.iter_modules(pkg.__path__, pkg.__name__ + "."):
        yield m

def discover_providers() -> List[Provider]:
    providers: List[Provider] = []
    pkg_name = __name__  # tg_bot.modules.songsearch_funcs
    for modinfo in _iter_modules(pkg_name) or []:
        name = modinfo.name
        # skip obvious non-plugin helpers
        base = name.rsplit(".", 1)[-1]
        if base.startswith("_"):
            continue
        try:
            mod = importlib.import_module(name)
        except Exception:
            log.exception("[songsearch_funcs] import failed: %s", name)
            continue
        factory = getattr(mod, "songsearch_provider", None)
        if callable(factory):
            try:
                prov = factory()
                if getattr(prov, "enabled", None) and prov.enabled():
                    providers.append(prov)
            except Exception:
                log.exception("[songsearch_funcs] factory failed: %s", name)
                continue
    providers.sort(key=lambda p: getattr(p, "priority", 100))
    log.info("[songsearch_funcs] loaded providers: %s", ", ".join(p.key for p in providers) or "none")
    return providers

def get_providers(force_reload: bool = False) -> List[Provider]:
    global _PROVIDERS
    if force_reload or _PROVIDERS is None:
        _PROVIDERS = discover_providers()
    return _PROVIDERS or []
