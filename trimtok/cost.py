"""Net cost: what trimtok saved minus what it charged.

Everything in NET_TOKENS is a token number, so the arithmetic is honest:
  + saved chars / cpt                     (fresh input never sent)
  - (schema + map chars) * sessions / cpt (fixed overhead, once per session)
  - retrieved chars / cpt                 (the model pulling an original back)

Storage and CPU are not tokens; they are reported as cost lines, never subtracted.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

CPT = 4.0
DEFAULT_SCHEMA_CHARS = 5_040
DEFAULT_MAP_CHARS = 2_000


def _rows(path: Path) -> list[dict]:
    out: list[dict] = []
    for f in (path.with_name(path.name + ".1"), path):
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def _overhead_chars() -> tuple[int, int]:
    try:
        from .mcp_server import TOOLS
        schema = len(json.dumps(TOOLS, ensure_ascii=False))
    except Exception:
        schema = DEFAULT_SCHEMA_CHARS
    return schema, DEFAULT_MAP_CHARS


def _sessions_active(db: Path | None, rows: list[dict]) -> int | None:
    """Sessions whose window overlaps any usage row; None when there is no state.db."""
    if db is None or not db.is_file():
        return None
    ts = [float(r.get("ts") or 0) for r in rows if r.get("ts")]
    if not ts:
        return 0
    lo, hi = min(ts) - 300, max(ts) + 300
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            wins = con.execute(
                "select min(first_seen), max(last_seen) from session_model_usage group by session_id"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return None
    return sum(1 for a, b in wins if a and b and a <= hi and b >= lo)


def _ccr_bytes() -> int:
    try:
        from . import ccr
        db = Path(ccr.default_dir()) / "trimtok_ccr_v2.sqlite3"
        return db.stat().st_size if db.is_file() else 0
    except Exception:
        return 0


def net_report(usage_path: str | Path, db_path: str | Path | None = None,
               cpt: float = CPT, days: int = 0) -> dict:
    rows = _rows(Path(usage_path))
    if days and rows:
        newest = max(float(r.get("ts") or 0) for r in rows)
        rows = [r for r in rows if float(r.get("ts") or 0) >= newest - days * 86400]

    folds = [r for r in rows if r.get("gate") == "ok"]
    saved_chars = sum(int(r.get("saved") or 0) for r in folds)
    ms = sum(float(r.get("ms") or 0) for r in folds)
    retrieved = sum(int(r.get("chars") or 0) for r in rows if r.get("hook") == "retrieve_out")
    retrieves = sum(1 for r in rows if r.get("hook") == "retrieve")

    schema_chars, map_chars = _overhead_chars()
    overhead_chars = schema_chars + map_chars
    sessions = _sessions_active(Path(db_path) if db_path else None, rows)

    saved_tok = saved_chars / cpt
    retrieved_tok = retrieved / cpt
    overhead_tok = (overhead_chars * sessions / cpt) if sessions else 0.0
    net_tok = saved_tok - overhead_tok - retrieved_tok

    return {
        "events": len(rows), "folds": len(folds),
        "saved_chars": saved_chars, "saved_tok": saved_tok,
        "overhead_chars_per_session": overhead_chars,
        "sessions_active": sessions,
        "overhead_tok": overhead_tok,
        "retrieves": retrieves, "retrieved_chars": retrieved, "retrieved_tok": retrieved_tok,
        "net_tok": net_tok,
        "net_tok_per_active_session": (net_tok / sessions) if sessions else None,
        "cpu_seconds": ms / 1000.0,
        "ccr_bytes": _ccr_bytes(),
        "cpt": cpt,
    }


def render(r: dict) -> str:
    s = r["sessions_active"]
    out = [
        "trimtok cost — net savings after trimtok's own charges",
        f"events {r['events']:,}  folds {r['folds']:,}  cpt {r['cpt']:g}",
        "",
        "  IN NET (tokens)",
        f"    + saved            {r['saved_tok']:>14,.0f}",
        f"    - overhead         {r['overhead_tok']:>14,.0f}   "
        + (f"({r['overhead_chars_per_session']:,} chars x {s:,} sessions)" if s is not None
           else "(no state.db: not counted)"),
        f"    - retrieval        {r['retrieved_tok']:>14,.0f}   "
        + (f"({r['retrieves']:,} calls, {r['retrieved_chars']:,} chars)"
           if r["retrieved_chars"] else f"({r['retrieves']:,} calls, chars not logged)"),
        f"    = NET              {r['net_tok']:>14,.0f}",
    ]
    if s:
        out.append(f"      per active session {r['net_tok_per_active_session']:>10,.0f}")
    out += [
        "",
        "  NOT IN NET (not tokens)",
        f"    CPU    {r['cpu_seconds']:>10,.1f} s total",
        f"    storage {r['ccr_bytes'] / 1048576:>10,.1f} MB CCR",
    ]
    return "\n".join(out)
