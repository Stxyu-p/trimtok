"""Engine bench: does compaction keep what the task needs?

The hook lanes were measured by `retention_bench.py` (per payload). This one
measures the CONTEXT ENGINE, which replaces the middle of a transcript with a
checkpoint. For every anchor that lives in the compacted region we ask:

  tail        - still visible in a retained message (free)
  checkpoint  - summarised into the checkpoint text (visible, but rewritten)
  ref         - recoverable from a resolvable #ref (costs one retrieve)
  lost        - gone

Anchors are the things a later turn tends to need: file paths, long identifiers,
quantities, error lines, and the first line of user messages.

Usage:
    python eval/engine_bench.py [--sessions N] [--limit N] [--json OUT]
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

PATH_RE = re.compile(r"[A-Za-z]:[\\/][\w./\\-]{6,}|(?:\./|\.\./)?[\w-]+/[\w./-]{6,}\.\w{1,5}")
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{11,}\b")
QTY = re.compile(r"\b\d[\d,]{2,}\s?(?:chars|tokens|ms|s|%|KB|MB|GB|lines|rows)\b")
ERR = re.compile(r"(?m)^(?:Error|error:|ERROR|Traceback|FAILED|fatal:|panic:)[^\n]{0,120}")
REF = re.compile(r"#(?:c[0-9A-Za-z]{1,16}|[0-9a-f]{12})\b")


def anchors_from(text: str, role: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for kind, rx in (("path", PATH_RE), ("qty", QTY), ("error", ERR)):
        for m in list(rx.finditer(text))[:2]:
            out.append((kind, m.group(0).strip()[:120]))
    for m in list(IDENT.finditer(text))[:2]:
        out.append(("ident", m.group(0)[:120]))
    if role == "user":
        first = next((ln.strip() for ln in text.split("\n") if len(ln.strip()) > 20), "")
        if first:
            out.append(("user_line", first[:100]))
    seen, uniq = set(), []
    for kind, needle in out:
        if needle and needle not in seen:
            seen.add(needle)
            uniq.append((kind, needle))
    return uniq


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(Path.home() / "AppData/Local/hermes/state.db"))
    ap.add_argument("--sessions", type=int, default=8)
    ap.add_argument("--limit", type=int, default=6, help="max sessions measured")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    os.environ["TRIMTOK_DATA_DIR"] = tempfile.mkdtemp(prefix="engine-bench-")
    from trimtok.context_engine import TrimtokContextEngine, _estimate_messages_tokens
    from trimtok.ccr import get as ccr_get

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=5)
    cur = con.cursor()
    sessions = [r[0] for r in cur.execute(
        "select session_id from messages group by session_id order by max(timestamp) desc limit ?",
        (args.sessions,))]

    stats = {"tail": 0, "checkpoint": 0, "ref": 0, "lost": 0}
    by_kind: dict[str, dict[str, int]] = {}
    rows = []
    measured = 0
    for sid in sessions:
        if measured >= args.limit:
            break
        msgs = []
        for role, content, reason, rcontent, tname, tcid, tcalls, uid in cur.execute(
            """select role, content, reasoning, reasoning_content, tool_name, tool_call_id,
                      tool_calls, message_uid
               from messages where session_id=? and message_uid is not null order by id""", (sid,)):
            d = {"role": role, "content": content or ""}
            if reason:
                d["reasoning"] = reason
            if rcontent:
                d["reasoning_content"] = rcontent
            if tname:
                d["name"] = tname
            if tcid:
                d["tool_call_id"] = tcid
            if tcalls:
                try:
                    d["tool_calls"] = json.loads(tcalls)
                except Exception:
                    pass
            msgs.append(d)
        if len(msgs) < 40:
            continue
        measured += 1
        before = _estimate_messages_tokens(msgs)
        eng = TrimtokContextEngine(context_length=256_000, threshold_percent=0.50)
        out = eng.compress(msgs, current_tokens=before, force=False)
        after = _estimate_messages_tokens(out)
        if after >= before:
            rows.append({"session": sid[:16], "before": before, "after": after, "skipped": True})
            continue

        tail_text = "\n".join(str(m.get("content") or "") for m in out if not m.get("_compressed_summary"))
        checkpoint = "\n".join(str(m.get("content") or "") for m in out if m.get("_compressed_summary"))
        kept_text = tail_text + "\n" + checkpoint
        ref_bodies = []
        for ref in set(REF.findall(kept_text)):
            body = ccr_get(ref)
            if body:
                ref_bodies.append(body)
        ref_text = "\n".join(ref_bodies)

        # Anchors from every message; where they land is the verdict, so there is
        # no need to guess which messages the engine kept by identity.
        seen_anchors: set[str] = set()
        for msg in msgs:
            role = msg.get("role") or ""
            if role not in ("user", "tool", "assistant"):
                continue
            for kind, needle in anchors_from(str(msg.get("content") or ""), role):
                if needle in seen_anchors:
                    continue
                seen_anchors.add(needle)
                if needle in tail_text:
                    verdict = "tail"
                elif needle in checkpoint:
                    verdict = "checkpoint"
                elif needle in ref_text:
                    verdict = "ref"
                else:
                    verdict = "lost"
                stats[verdict] += 1
                by_kind.setdefault(kind, {"tail": 0, "checkpoint": 0, "ref": 0, "lost": 0})[verdict] += 1
        rows.append({"session": sid[:16], "before": before, "after": after,
                     "pct": round(100 * (1 - after / before), 1)})

    total = sum(stats.values()) or 1
    print(f"sessions measured: {measured}")
    print(f"  kept      {stats['tail'] + stats['checkpoint']:5} "
          f"({100*(stats['tail']+stats['checkpoint'])/total:5.1f}%)  visible after compaction")
    print(f"    in tail {stats['tail']:5} ({100*stats['tail']/total:5.1f}%)  verbatim")
    print(f"    in ckpt {stats['checkpoint']:5} ({100*stats['checkpoint']/total:5.1f}%)  summarised")
    print(f"  in ref    {stats['ref']:5} ({100*stats['ref']/total:5.1f}%)  costs one retrieve")
    print(f"  lost      {stats['lost']:5} ({100*stats['lost']/total:5.1f}%)  unrecoverable")
    print("\nby anchor kind:")
    for kind, s in sorted(by_kind.items()):
        n = sum(s.values()) or 1
        print(f"  {kind:10} n={n:4}  tail {100*s['tail']/n:5.1f}%  ckpt {100*s['checkpoint']/n:5.1f}%  "
              f"ref {100*s['ref']/n:5.1f}%  lost {100*s['lost']/n:5.1f}%")
    print("\nper session:")
    for r in rows:
        if r.get("skipped"):
            print(f"  {r['session']} skipped (no progress)")
        else:
            print(f"  {r['session']} {r['before']:>9,} -> {r['after']:>8,} ({r['pct']:5.1f}%)")
    if args.json:
        Path(args.json).write_text(json.dumps(
            {"stats": stats, "by_kind": by_kind, "sessions": rows}, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
