from __future__ import annotations

import os
from typing import List, Dict, Any, Optional

import psycopg
from psycopg.rows import dict_row

# Optional fuzzy scoring
try:
    from rapidfuzz import fuzz
except Exception:
    fuzz = None

# Optional DSN from config.py
try:
    from config import DATABASE_URL as CONFIG_DB
except Exception:
    CONFIG_DB = "postgresql://snow:fringlemercel@black:5432/streamrec"


def resolve_db_dsn(override_dsn: Optional[str] = None) -> str:
    """
    Resolve Postgres DSN from:
      - explicit override (if given)
      - $DATABASE_URL
      - config.DATABASE_URL
    """
    dsn = override_dsn or os.environ.get("DATABASE_URL") or CONFIG_DB
    if not isinstance(dsn, str) or not dsn.strip():
        raise RuntimeError(
            "No database DSN provided. Set $DATABASE_URL or config.DATABASE_URL."
        )
    return dsn.strip()


def has_extension(conn, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname=%s)", (name,))
        row = cur.fetchone()
        return bool(row[0]) if row else False


def choose_fts_fn(conn) -> str:
    """
    Prefer websearch_to_tsquery if available, else fall back to plainto_tsquery.
    """
    with conn.cursor() as cur:
        try:
            cur.execute("SELECT websearch_to_tsquery('english', 'test')")
            cur.fetchone()
            return "websearch_to_tsquery"
        except Exception:
            return "plainto_tsquery"


def score_line(text: str, q: str, mode: str) -> float:
    """
    Python-side scoring, same idea as original CLI:
      - phrase: substring match only
      - fuzzy: rapidfuzz.partial_ratio only
      - mixed: phrase + fuzzy
    """
    tl = (text or "").lower()
    ql = (q or "").lower()

    # phrase part
    if mode in ("phrase", "mixed"):
        if ql and ql in tl:
            return 100.0 * (len(ql) / max(len(tl), len(ql)))
        if mode == "phrase":
            return 0.0

    # fuzzy part
    if mode in ("fuzzy", "mixed"):
        if fuzz is None:
            return 0.0
        return float(fuzz.partial_ratio(ql, tl))

    return 0.0


def fmt_ts(t: float | None) -> str:
    if t is None:
        return "--:--.--"
    t = max(0.0, float(t))
    m = int(t // 60)
    s = int(t % 60)
    cs = int(round((t - int(t)) * 100))
    if cs == 100:
        s += 1
        cs = 0
    return f"{m:02d}:{s:02d}.{cs:02d}"


def fetch_music(
    conn,
    q: str,
    like: str,
    limit: int,
    mode: str,
    alias: Optional[str],
    path_like: Optional[str],
) -> List[Dict[str, Any]]:
    use_trgm = has_extension(conn, "pg_trgm")
    fts_fn = choose_fts_fn(conn)

    where = [
        f"(to_tsvector('english', l.text) @@ {fts_fn}('english', %(q)s) "
        f"OR l.text ILIKE %(like)s"
        + (" OR l.text %% %(q)s" if use_trgm else "")
        + ")"
    ]
    if alias:
        where.append("a.original_stream_alias = %(alias)s")
    if path_like:
        where.append("a.file_path ILIKE %(path_like)s")

    sql = f"""
    SELECT
      l.music_transcription_id AS mt_id,
      l.line_index,
      l.start_time,
      l.text,
      mt.segment_id,
      a.original_stream_alias AS alias,
      a.file_path,
      COALESCE(ts_rank_cd(to_tsvector('english', l.text), {fts_fn}('english', %(q)s)), 0.0) AS rank
      {", similarity(l.text, %(q)s) AS sim" if use_trgm else ", 0.0 AS sim"}
    FROM segment_music_lyric_lines l
    JOIN segment_music_transcriptions mt ON mt.id = l.music_transcription_id
    JOIN audio_segments a ON a.segment_id = mt.segment_id
    WHERE {" AND ".join(where)}
    ORDER BY rank DESC, sim DESC, l.id DESC
    LIMIT %(limit)s
    """

    params: Dict[str, Any] = {"q": q, "like": like, "limit": limit}
    if alias:
        params["alias"] = alias
    if path_like:
        params["path_like"] = path_like

    out: List[Dict[str, Any]] = []
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        for r in cur.fetchall():
            sc = score_line(r["text"], q, mode)
            out.append(
                {
                    "type": "music",
                    "segment_id": r["segment_id"],
                    "alias": r["alias"],
                    "file_path": r["file_path"],
                    "line": r["text"],
                    "start_time": float(r["start_time"]),
                    "ts": fmt_ts(r["start_time"]),
                    "rank": float(r["rank"]),
                    "score": round(sc, 1),
                }
            )
    return out


def fetch_speech(
    conn,
    q: str,
    like: str,
    limit: int,
    mode: str,
    alias: Optional[str],
    path_like: Optional[str],
) -> List[Dict[str, Any]]:
    use_trgm = has_extension(conn, "pg_trgm")
    fts_fn = choose_fts_fn(conn)

    where = [
        f"(to_tsvector('english', st.plain_text) @@ {fts_fn}('english', %(q)s) "
        f"OR st.plain_text ILIKE %(like)s"
        + (" OR st.plain_text %% %(q)s" if use_trgm else "")
        + ")"
    ]
    if alias:
        where.append("a.original_stream_alias = %(alias)s")
    if path_like:
        where.append("a.file_path ILIKE %(path_like)s")

    sql = f"""
    SELECT
      st.id AS st_id,
      st.segment_id,
      a.original_stream_alias AS alias,
      a.file_path,
      st.plain_text AS text,
      COALESCE(ts_rank_cd(to_tsvector('english', st.plain_text), {fts_fn}('english', %(q)s)), 0.0) AS rank
      {", similarity(st.plain_text, %(q)s) AS sim" if use_trgm else ", 0.0 AS sim"}
    FROM segment_speech_transcriptions st
    JOIN audio_segments a ON a.segment_id = st.segment_id
    WHERE {" AND ".join(where)}
    ORDER BY st.id DESC
    LIMIT %(limit)s
    """

    params: Dict[str, Any] = {"q": q, "like": like, "limit": limit}
    if alias:
        params["alias"] = alias
    if path_like:
        params["path_like"] = path_like

    out: List[Dict[str, Any]] = []
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        for r in cur.fetchall():
            sc = score_line(r["text"], q, mode)
            txt = r["text"] or ""
            snippet = txt[:220] + ("..." if len(txt) > 220 else "")
            out.append(
                {
                    "type": "speech",
                    "segment_id": r["segment_id"],
                    "alias": r["alias"],
                    "file_path": r["file_path"],
                    "line": snippet,
                    "ts": None,
                    "rank": float(r["rank"]),
                    "score": round(sc, 1),
                }
            )
    return out


def search_media(
    query: str,
    *,
    search_type: str = "both",    # "music" | "speech" | "both"
    mode: str = "mixed",          # "mixed" | "phrase" | "fuzzy"
    min_score: float = 0.0,
    limit: int = 50,
    alias: Optional[str] = None,
    path_like: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Main entrypoint for the bot.

    Returns a list of dict rows compatible with the fetch_* outputs above.
    """
    dsn = resolve_db_dsn(None)
    like = f"%{query}%"

    results: List[Dict[str, Any]] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        st = (search_type or "both").lower()
        if st == "music":
            results.extend(fetch_music(conn, query, like, limit, mode, alias, path_like))
        elif st == "speech":
            results.extend(fetch_speech(conn, query, like, limit, mode, alias, path_like))
        else:
            half = max(1, limit // 2)
            results.extend(fetch_music(conn, query, like, half, mode, alias, path_like))
            remaining = max(0, limit - len(results))
            if remaining > 0:
                results.extend(fetch_speech(conn, query, like, remaining, mode, alias, path_like))

    # Final sort and score filter (same as original script)
    results.sort(key=lambda r: (-(r.get("score", 0.0)), -(r.get("rank", 0.0))))
    if min_score > 0.0:
        results = [r for r in results if r.get("score", 0.0) >= min_score]
    return results[:limit]
