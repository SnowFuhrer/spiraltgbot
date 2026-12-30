from __future__ import annotations
import re
from typing import Dict, Any, List, Tuple

# Canonical keys for common fields
_KEY_ALIASES = {
    "title": "title", "t": "title",
    "first": "first", "firstline": "first", "f": "first",
    "chorus": "chorus", "c": "chorus",
    "author": "author", "a": "author",
    "topic": "topic", "p": "topic",
    "fuzzy": "fuzzy", "fz": "fuzzy",
}

# Provider aliases to normalize namespaces
_PROVIDER_ALIASES = {
    "pvp": "pvp", "prairieviewpress": "pvp", "prairie": "pvp",
    "stanza": "stanza",
    "tac": "tac", "acappella": "tac", "acappellastore": "tac", "acappella_store": "tac",
    "cleffy": "cleffy",
    "jwp": "jwp", "jwpepper": "jwp", "pepper": "jwp",
}

_BOOL_TRUE = {"1", "true", "yes", "on"}
_BOOL_FALSE = {"0", "false", "no", "off"}

def _canon_provider(ns: str | None) -> str | None:
    if not ns:
        return None
    ns = ns.strip().lower()
    return _PROVIDER_ALIASES.get(ns, ns)

def _canon_key(k: str) -> str:
    low = (k or "").strip().lower()
    return _KEY_ALIASES.get(low, low)

def _is_key_token(tok: str) -> Tuple[str | None, str | None, str | None]:
    """
    Returns (provider_ns, key, inline_val_or_None) if token looks like a key[:=]value start.
    Examples:
      "title: Amazing"        -> (None, "title", "Amazing")
      "pvp.title: foo bar"    -> ("pvp", "title", "foo bar")  [val continues in subsequent tokens]
      "tac.fallback_scan=no"  -> ("tac", "fallback_scan", "no")
    """
    s = (tok or "").strip()
    if not s:
        return (None, None, None)
    # bare booleans like "fuzzy"
    if _canon_key(s) == "fuzzy":
        return (None, "fuzzy", None)
    m = re.match(r"^([A-Za-z][\w]*)[.:]([A-Za-z][\w]*)\s*[:=]\s*(.*)$", s)
    if m:
        ns = _canon_provider(m.group(1))
        key = _canon_key(m.group(2))
        val = m.group(3).strip()
        return (ns, key, val)
    m = re.match(r"^([A-Za-z][\w]*)\s*[:=]\s*(.*)$", s)
    if m:
        ns = None
        key = _canon_key(m.group(1))
        val = m.group(2).strip()
        return (ns, key, val)
    return (None, None, None)

def _parse_scalar(s: str):
    low = s.strip().lower()
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    # Try int, then float
    if re.fullmatch(r"[+-]?\d+", s):
        try:
            return int(s)
        except Exception:
            pass
    if re.fullmatch(r"[+-]?\d+\.\d+", s):
        try:
            return float(s)
        except Exception:
            pass
    return s.strip()

def parse_query_options(tokens: List[str]) -> Tuple[Dict[str, Any], List[str]]:
    """
    Returns (options, leftover_tokens).

    options schema:
    {
      "global": { ... generic keys like title/first/chorus/author/topic/fuzzy ... },
      "providers": {
        "pvp": { ... overrides ... },
        "stanza": { ... overrides ... },
        "tac": { ... overrides ... },
        "jwp": { "limit": 5 },
        ...
      }
    }
    """
    opts: Dict[str, Any] = {"global": {}, "providers": {}}
    used = [False] * len(tokens)

    i = 0
    while i < len(tokens):
        if used[i]:
            i += 1
            continue

        ns, key, inline_val = _is_key_token(tokens[i])

        # Handle bare "fuzzy" (toggle on)
        if key == "fuzzy" and inline_val is None and ns is None:
            opts["global"]["fuzzy"] = True
            used[i] = True
            i += 1
            continue

        if key is None:
            i += 1
            continue

        # Collect value possibly spanning multiple tokens until the next key token
        used[i] = True
        val_parts: List[str] = []
        if inline_val:
            if inline_val:
                val_parts.append(inline_val)

        j = i + 1
        while j < len(tokens):
            if used[j]:
                j += 1
                continue
            ns2, key2, _ = _is_key_token(tokens[j])
            # stop if next token starts a new key or looks like the trailing numeric limit (handled elsewhere)
            if key2 is not None:
                break
            # protect trailing limit: don't consume a lone integer if it's the final token
            if tokens[j].isdigit() and j == len(tokens) - 1:
                break
            val_parts.append(tokens[j])
            used[j] = True
            j += 1

        raw_val = " ".join(val_parts).strip()
        val = _parse_scalar(raw_val) if raw_val else True  # allow flags like "tac.fallback_scan:false" or "foo:" -> True

        if ns:
            ns = _canon_provider(ns)
            opts["providers"].setdefault(ns, {})
            opts["providers"][ns][key] = val
        else:
            opts["global"][key] = val

        i = j

    remaining = [t for idx, t in enumerate(tokens) if not used[idx]]
    return opts, remaining

def get_provider_options(options: Dict[str, Any], provider_key: str) -> Dict[str, Any]:
    """
    Merge global options into provider-specific overrides (provider overrides win).
    """
    g = dict(options.get("global") or {})
    p = dict((options.get("providers") or {}).get(provider_key, {}))
    g.update(p)
    return g
