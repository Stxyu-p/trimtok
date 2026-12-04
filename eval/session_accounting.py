"""Session-level accounting: trimtok's savings vs the session's token bill.

Joins Hermes state.db with trimtok's usage log by session time window.
Quota weights: 1.0 fresh / 0.1 cache-read / 5.0 output.

    python eval/session_accounting.py [--days N] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics as st
import sys
from pathlib import Path

FRESH_W, CACHE_W, OUT_W = 1.0, 0.1, 5.0
CHARS_PER_TOKEN = 4.0
JOIN_SLACK_S = 300.0  # a usage row may land just outside a session's first/last_seen


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / "AppData" / "Local" / "hermes")


def _ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)


def load_sessions(db: Path, days: int) -> list[dict]:
    cutoff = (max(r[0] for r in _ro(db).execute("select max(last_seen) from session_model_usage")) or 0) - days * 86400 if days else 0
    con = _ro(db)
    rows = con.execute(
        """select session_id, sum(api_call_count), sum(input_tokens), sum(cache_read_tokens),
                  sum(output_tokens), sum(reasoning_tokens), min(first_seen), max(last_seen)
           from session_model_usage group by session_id having max(last_seen) >= ?""",
        (cutoff,),
    ).fetchall()
    out = []
    for sid, calls, fresh, cache, outp, reason, first, last in rows:
        fresh, cache, outp, reason = (fresh or 0), (cache or 0), (outp or 0), (reason or 0)
        turns, tools = con.execute(
            """select sum(role='assistant'), sum(role='tool') from messages where session_id=?""",
            (sid,),
        ).fetchone()
        out.append({
            "session": sid[:16], "api_calls": calls or 0,
            "fresh": fresh, "cache": cache, "output": outp, "reasoning": reason,
            "turns": turns or 0, "tools": tools or 0,
            "first": first or 0.0, "last": last or 0.0,
            "quota_eq": fresh * FRESH_W + cache * CACHE_W + outp * OUT_W,
            "cache_hit": (cache / (cache + fresh)) if (cache + fresh) else 0.0,
        })
    return out


def load_usage(path: Path, days: int) -> list[dict]:
    rows: list[dict] = []
    for f in (path.with_name(path.name + ".1"), path):
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    newest = max((float(r.get("ts") or 0) for r in rows), default=0.0)
    cutoff = newest - days * 86400 if days else 0
    return [r for r in rows if float(r.get("ts") or 0) >= cutoff]


def attribute(sessions: list[dict], usage: list[dict]) -> tuple[dict, float]:
    """Time-join usage rows onto sessions. Returns ({session: chars_saved}, unattributed)."""
    saved: dict[str, float] = {}
    unattributed = 0.0
    windows = [(s["first"] - JOIN_SLACK_S, s["last"] + JOIN_SLACK_S, s["session"]) for s in sessions]
    for r in usage:
        ts = float(r.get("ts") or 0)
        n = float(r.get("saved") or 0)
        if n <= 0:
            continue
        for lo, hi, sid in windows:
            if lo <= ts <= hi:
                saved[sid] = saved.get(sid, 0.0) + n
                break
        else:
            unattributed += n
    return saved, unattributed


def pct(x: float, of: float) -> float:
    return (x / of * 100.0) if of else 0.0


def report(sessions: list[dict], saved: dict, unattributed: float, top: int) -> dict:
    fresh = sum(s["fresh"] for s in sessions)
    cache = sum(s["cache"] for s in sessions)
    outp = sum(s["output"] for s in sessions)
    quota = fresh * FRESH_W + cache * CACHE_W + outp * OUT_W
    turns = sum(s["turns"] for s in sessions)
    tools = sum(s["tools"] for s in sessions)
    hits = sorted(s["cache_hit"] for s in sessions)

    saved_chars = sum(saved.values()) + unattributed
    saved_tok = saved_chars / CHARS_PER_TOKEN
    saving = [s for s in sessions if saved.get(s["session"])]
    fresh_saving = sum(s["fresh"] for s in saving)
    ranked = sorted(sessions, key=lambda s: s["fresh"], reverse=True)[:top]
    return {
        "sessions": len(sessions),
        "api_calls": sum(s["api_calls"] for s in sessions),
        "turns": turns, "tools": tools, "tools_per_turn": (tools / turns) if turns else 0.0,
        "fresh": fresh, "cache": cache, "output": outp, "quota_eq": quota,
        "fresh_share": pct(fresh * FRESH_W, quota),
        "cache_share": pct(cache * CACHE_W, quota),
        "output_share": pct(outp * OUT_W, quota),
        "cache_hit_p10": hits[len(hits) // 10] if hits else 0.0,
        "cache_hit_p50": st.median(hits) if hits else 0.0,
        "cache_hit_p90": hits[int(len(hits) * 0.9)] if hits else 0.0,
        "trimtok_saved_chars": saved_chars,
        "trimtok_saved_tok_est": saved_tok,
        "trimtok_pct_of_bill": pct(saved_tok, quota),
        "trimtok_pct_of_fresh": pct(saved_tok, fresh),
        "sessions_with_savings": len(saving),
        "pct_of_fresh_in_saving_sessions": pct(saved_tok, fresh_saving),
        "unattributed_chars": unattributed,
        "top": [
            {"session": s["session"], "fresh": s["fresh"], "quota_eq": s["quota_eq"],
             "cache_hit": s["cache_hit"], "saved_chars": saved.get(s["session"], 0.0)}
            for s in ranked
        ],
    }


def render(r: dict) -> str:
    out = [
        "trimtok session accounting — Hermes state.db",
        f"sessions {r['sessions']}  api_calls {r['api_calls']:,}  turns {r['turns']:,}  "
        f"tool_results {r['tools']:,}  tools/turn {r['tools_per_turn']:.2f}",
        "",
        f"  BILL (quota-equivalent @ {FRESH_W:g} : {CACHE_W:g} : {OUT_W:g})",
        f"    fresh input {r['fresh']:>16,} tok  {r['fresh_share']:5.1f}%",
        f"    cache read  {r['cache']:>16,} tok  {r['cache_share']:5.1f}%",
        f"    output      {r['output']:>16,} tok  {r['output_share']:5.1f}%",
        f"    total       {r['quota_eq']:>16,.0f} eq",
        "",
        "  CACHE (per session hit rate)",
        f"    P10 {r['cache_hit_p10']*100:5.1f}%   P50 {r['cache_hit_p50']*100:5.1f}%   P90 {r['cache_hit_p90']*100:5.1f}%",
        "",
        "  TRIMTOK",
        f"    saved {r['trimtok_saved_chars']:>14,.0f} chars ≈ {r['trimtok_saved_tok_est']:>10,.0f} tok @ {CHARS_PER_TOKEN:g} c/t",
        f"    = {r['trimtok_pct_of_bill']:.3f}% of the bill   ·   {r['trimtok_pct_of_fresh']:.3f}% of fresh input",
        f"    on the {r['sessions_with_savings']} sessions it ran in: "
        f"{r['pct_of_fresh_in_saving_sessions']:.2f}% of their fresh input",
        f"    unattributed to any session: {r['unattributed_chars']:,.0f} chars",
        "",
        "  TOP SESSIONS BY FRESH INPUT",
        f"    {'session':16} {'fresh':>14} {'quota_eq':>14} {'cache':>7} {'saved':>12}",
    ]
    for s in r["top"]:
        out.append(f"    {s['session']:16} {s['fresh']:>14,} {s['quota_eq']:>14,.0f} "
                   f"{s['cache_hit']*100:6.1f}% {s['saved_chars']:>12,.0f}")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(_home() / "state.db"))
    ap.add_argument("--usage", default=str(Path.home() / ".trimtok" / "usage.jsonl"))
    ap.add_argument("--days", type=int, default=0, help="0 = everything")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    db = Path(a.db)
    if not db.is_file():
        print(f"session accounting: no state.db at {db}")
        return 1
    sessions = load_sessions(db, a.days)
    if not sessions:
        print("session accounting: no sessions with token usage yet")
        return 1
    usage = load_usage(Path(a.usage), a.days)
    saved, unattributed = attribute(sessions, usage)
    r = report(sessions, saved, unattributed, a.top)
    print(json.dumps(r, indent=2, ensure_ascii=False) if a.json else render(r))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
