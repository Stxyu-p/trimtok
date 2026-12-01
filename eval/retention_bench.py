"""Retention bench: does the fact the agent needs survive compression?

Deterministic, no model calls. For every real tool payload we pick anchor facts
that a task could depend on, compress through the real entry points, and classify
each anchor as:

  verbatim  - still visible in the compressed output (free)
  in_ref    - gone from view but recoverable from a resolvable #ref (costs a turn)
  lost      - unrecoverable (the model must re-run the tool, or it is wrong)

A lost anchor is the failure mode that makes an agent loop. A high in_ref rate is
the failure mode that makes it re-ask. Both are reported separately.

Usage:
    python eval/retention_bench.py [--db PATH] [--sessions N] [--limit N] [--json OUT]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ERR = re.compile(r"(?m)^(?:Error|error:|ERROR|Traceback|FAILED|fatal:|panic:|"
                 r"command not found|Permission denied|No such file)")
TOKEN = re.compile(r"[A-Za-z0-9_./\\-]{12,}")
REF = re.compile(r"#(?:c[0-9A-Za-z]{1,16}|[0-9a-f]{12})\b")  # CCR alias (#c1) or digest


def anchors(text: str, k: int = 3) -> list[tuple[str, str]]:
    """(kind, needle) pairs a task could hinge on."""
    lines = [ln.strip() for ln in text.split("\n") if len(ln.strip()) >= 12]
    out: list[tuple[str, str]] = []
    if not lines:
        return out
    mid = lines[len(lines) // 2]
    out.append(("mid_line", mid[:120]))
    out.append(("last_line", lines[-1][:120]))
    err = next((ln for ln in lines if ERR.match(ln)), None)
    if err:
        out.append(("error_line", err[:120]))
    toks = TOKEN.findall(mid) or TOKEN.findall(text)
    if toks:
        out.append(("identifier", toks[len(toks) // 2][:120]))
    seen, uniq = set(), []
    for kind, needle in out[:k + 1]:
        if needle not in seen:
            seen.add(needle)
            uniq.append((kind, needle))
    return uniq


def classify(needle: str, compressed: str, original: str, ccr_get) -> str:
    if needle in compressed:
        return "verbatim"
    for ref in set(REF.findall(compressed)):
        body = ccr_get(ref if ref.startswith("#") else "#" + ref)
        if body and needle in body:
            return "in_ref"
    return "lost"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(Path.home() / "AppData/Local/hermes/state.db"))
    ap.add_argument("--sessions", type=int, default=20)
    ap.add_argument("--limit", type=int, default=400, help="max payloads")
    ap.add_argument("--json", default="")
    ap.add_argument("--show-lost", type=int, default=0, help="print this many lost anchors")
    args = ap.parse_args(argv)

    os.environ["TRIMTOK_DATA_DIR"] = tempfile.mkdtemp(prefix="retention-")
    from trimtok.core import compress_terminal
    from trimtok.dedup import compress_tool_result
    from trimtok.ccr import get as ccr_get

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=5)
    cur = con.cursor()
    sessions = [r[0] for r in cur.execute(
        "select session_id from messages group by session_id order by max(timestamp) desc limit ?",
        (args.sessions,))]

    stats = {"verbatim": 0, "in_ref": 0, "lost": 0}
    by_kind: dict[str, dict[str, int]] = {}
    by_tool: dict[str, dict[str, int]] = {}
    rows_out = []
    lost_examples: list[dict] = []
    checked = 0
    for sid in sessions:
        for content, tname in cur.execute(
            """select content, tool_name from messages
               where session_id=? and role='tool' and length(content)>=2000""", (sid,)):
            if checked >= args.limit:
                break
            text = content or ""
            if not text.strip():
                continue
            checked += 1
            tool = (tname or "tool").lower()
            if tool == "terminal":
                out, st = compress_terminal("cmd", text, min_chars=0, session_id=f"rb-{checked}")
            else:
                out, st = compress_tool_result(tool, text, args=None, session_id=f"rb-{checked}",
                                               min_chars=0)
            gate = st.get("gate")
            kinds = anchors(text)
            for kind, needle in kinds:
                verdict = classify(needle, out, text, ccr_get)
                stats[verdict] += 1
                by_kind.setdefault(kind, {"verbatim": 0, "in_ref": 0, "lost": 0})[verdict] += 1
                by_tool.setdefault(tool, {"verbatim": 0, "in_ref": 0, "lost": 0})[verdict] += 1
                if verdict == "lost" and len(lost_examples) < args.show_lost:
                    lost_examples.append({"tool": tool, "gate": gate, "kind": kind,
                                          "needle": needle[:100],
                                          "before": len(text), "after": len(out)})
            rows_out.append({"tool": tool, "gate": gate, "before": len(text), "after": len(out),
                             "anchors": len(kinds)})

    total = sum(stats.values()) or 1
    print(f"payloads: {checked} | anchors: {total}")
    print(f"  verbatim {stats['verbatim']:5} ({100*stats['verbatim']/total:5.1f}%)  visible, no cost")
    print(f"  in_ref   {stats['in_ref']:5} ({100*stats['in_ref']/total:5.1f}%)  costs one retrieve turn")
    print(f"  lost     {stats['lost']:5} ({100*stats['lost']/total:5.1f}%)  unrecoverable")
    print("\nby anchor kind:")
    for kind, s in sorted(by_kind.items()):
        n = sum(s.values())
        print(f"  {kind:12} verbatim {100*s['verbatim']/n:5.1f}%  in_ref {100*s['in_ref']/n:5.1f}%  lost {100*s['lost']/n:5.1f}%  (n={n})")
    print("\nby tool (lost rate):")
    for tool, s in sorted(by_tool.items(), key=lambda kv: -sum(kv[1].values()))[:8]:
        n = sum(s.values())
        print(f"  {tool:16} n={n:5}  verbatim {100*s['verbatim']/n:5.1f}%  lost {100*s['lost']/n:5.1f}%")

    if lost_examples:
        print("\nlost anchors:")
        for ex in lost_examples:
            print(f"  {ex['tool']:10} gate={ex['gate']:18} {ex['kind']:10} "
                  f"{ex['before']:>7}->{ex['after']:<7} | {ex['needle'][:80]}")

    if args.json:
        Path(args.json).write_text(json.dumps(
            {"stats": stats, "by_kind": by_kind, "by_tool": by_tool, "payloads": checked},
            indent=1), encoding="utf-8")
        print(f"\nwrote {args.json}")
    return 0 if stats["lost"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
