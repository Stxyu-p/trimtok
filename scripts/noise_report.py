"""Honest noise + behaviour scoreboard for trimtok on real Hermes data.

Three populations, never mixed:
  1. NOISE inventory (state.db)  - how much noise exists, by class
  2. BEHAVIOUR (state.db)        - repeated calls, re-calls after a stub, errors
  3. TRIMTOK (usage.jsonl)       - gates, savings, per-version cohort

Metric polarity: savings come from `saved` only (`sum(saved)/sum(before)`).
`after` is written only for rewritten rows, so `1 - after/before` scores every
passthrough as 100% saved. Never use it.

Usage:
    python scripts/noise_report.py [--db PATH] [--home PATH] [--sessions N]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

WORD = re.compile(r"\w+", re.UNICODE)
SLOT = re.compile(r"<TS>|<UUID>|(?<!\d)\d+(?:\.\d+)?")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROGRESS = re.compile(r"(?m)^\s*(?:[\u2801-\u28ff]|\d+%|\[\s*\d+/\d+\])")
INSTALL_NOISE = re.compile(
    r"(?m)^\s*(?:npm notice|.*packages are looking for funding|.*already satisfied|"
    r".*Downloading .*|.*Using cached .*|.*Collecting .*|.*Requirement already satisfied)")
STRICT_ERR = re.compile(
    r"(?m)^(?:Error|error:|ERROR|Traceback|FAILED|fatal:|panic:|bash: |"
    r"command not found|Permission denied|No such file)")
STUB = re.compile(r"\[tt:stashed ([\w_]+) result")
MARKED = re.compile(r"\[tt:|#c[0-9A-Za-z]{2,}\]")

# Live emitted kind strings grouped into ~10 conceptual mechanisms. Historical
# kind strings from earlier versions live in HISTORICAL_KIND_MECHANISM so old
# usage.jsonl rows still group without being flagged as "dormant" live paths.
KIND_MECHANISM = {
    # JSON -> TOON table (lossless, decodable)
    "json_toon": "toon", "tool_toon": "toon", "file_toon": "toon",
    "json_toon_merged": "toon", "json_envelope": "toon", "file_envelope": "toon",
    # cosmetic whitespace / banner strip
    "micro_min": "minify", "tool_minify": "minify", "file_json_min": "minify",
    # identical re-read -> pointer
    "file_cache_hit": "cache_hit", "skill_cache_hit": "cache_hit",
    "skills_list_cache_hit": "cache_hit",
    # too big to inline -> pointer + ref
    "pointer_large": "pointer", "file_large_pointer": "pointer",
    "timeout_bounded": "pointer",
    # grouped search hits
    "search": "search", "tool_search": "search", "search_files_prefix": "search",
    # repeated-line / list folding
    "tool_fold": "fold", "web_search_folded": "fold", "session_search_folded": "fold",
    # prose structure / code AST
    "file_structure": "structure", "file_skeleton": "skeleton",
    # lane-specific shaving (skills, web intake)
    "skill_clean": "shave", "skills_list_index": "shave", "web_intake": "shave",
    # command-family shortcuts
    "cmd_filter": "filter", "lockfile": "filter",
}

HISTORICAL_KIND_MECHANISM = {
    "json_toon_buckets": "toon",
    "file_clean": "minify",
    "file_delta": "delta",
    "skill_shaved": "shave",
    "success_collapse": "filter",
    "terminal_envelope": "?",
    "tool_volatile": "volatile",
}


def kind_mechanism(kind: str) -> str:
    return KIND_MECHANISM.get(kind or "", HISTORICAL_KIND_MECHANISM.get(kind or "", kind or "?"))


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(WORD.findall(a.lower())), set(WORD.findall(b.lower()))
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def _connect(db: Path) -> sqlite3.Connection:
    # ?immutable=1 is wrong here: Hermes writes the file live and SQLite then
    # reports "database disk image is malformed". Read-only + timeout is safe.
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)


def _tool_key(name: str, raw: str) -> tuple:
    try:
        a = json.loads(raw or "{}")
    except Exception:
        return (name, (raw or "")[:120])
    if not isinstance(a, dict):
        return (name, str(a)[:120])
    keep = {k: a[k] for k in ("path", "file_path", "command", "cmd", "query",
                              "pattern", "name", "offset", "limit", "url") if k in a}
    return (name, json.dumps(keep, sort_keys=True, ensure_ascii=False)[:200])


def noise_inventory(cur: sqlite3.Cursor, sessions: list[str]) -> dict:
    """Chars per noise class over the selected sessions."""
    out = collections.Counter()
    counts = collections.Counter()
    for sid in sessions:
        rows = cur.execute("""select role, content, reasoning, reasoning_content
            from messages where session_id=? and message_uid is not null""", (sid,)).fetchall()
        for role, content, reasoning, rcontent in rows:
            c = content or ""
            out["reasoning"] += len(reasoning or "") + len(rcontent or "")
            if role == "tool":
                out["tool"] += len(c)
                counts["tool"] += 1
                if STRICT_ERR.search(c[:1500]):
                    counts["tool_errors"] += 1
                if len(c.strip()) < 120:
                    counts["tiny_results"] += 1
                out["ansi"] += sum(len(m.group(0)) for m in ANSI.finditer(c))
                out["progress"] += sum(len(m.group(0)) for m in PROGRESS.finditer(c))
                out["install_noise"] += sum(len(m.group(0)) for m in INSTALL_NOISE.finditer(c))
                # JSON payloads carry their noise as indentation + repeated keys.
                s = c.strip()
                if s[:1] in "{[":
                    try:
                        json.loads(s)
                    except Exception:
                        pass
                    else:
                        out["json_ws"] += len(s) - len(s.replace("\n", "").replace("  ", ""))
                        keys = re.findall(r'"([^"]{1,40})"\s*:', s)
                        kc = collections.Counter(keys)
                        out["json_keys"] += sum((n - 1) * (len(k) + 4) for k, n in kc.items() if n > 1)
                lines = [ln for ln in c.split("\n") if ln.strip()]
                if len(lines) >= 5:
                    exact = collections.Counter(lines)
                    out["dup_lines"] += sum((n - 1) * (len(ln) + 1) for ln, n in exact.items() if n > 1)
                    tmpl = collections.Counter(SLOT.sub("{}", ln.strip()) for ln in lines)
                    avg = sum(len(ln) for ln in lines) / len(lines)
                    out["template_lines"] += int(sum((n - 1) * avg for n in tmpl.values() if n > 1))
            elif role == "assistant":
                out["assistant"] += len(c)
    return {"chars": out, "counts": counts}


def behaviour(cur: sqlite3.Cursor, sessions: list[str]) -> dict:
    """Repeated calls, and whether a stub precedes a re-call."""
    stat = collections.Counter()
    per_tool = collections.defaultdict(collections.Counter)
    stubs_by_tool = collections.Counter()
    near_dup = 0
    for sid in sessions:
        rows = cur.execute("""select role, content, tool_calls, tool_name, tool_call_id
            from messages where session_id=? and message_uid is not null order by id""", (sid,)).fetchall()
        results, calls, prev_asst = {}, [], None
        for role, content, tcalls, tname, tcid in rows:
            c = content or ""
            if role == "tool" and tcid:
                results[tcid] = (c, tname)
            elif role == "assistant":
                if prev_asst is not None and len(c) > 200 and _jaccard(prev_asst, c) > 0.70:
                    near_dup += 1
                prev_asst = c
                if tcalls:
                    try:
                        for tc in json.loads(tcalls) or []:
                            fn = tc.get("function") or {}
                            calls.append((_tool_key(fn.get("name"), fn.get("arguments")), tc.get("id"),
                                          fn.get("name")))
                    except Exception:
                        pass
        if not calls:
            continue
        counts = collections.Counter(k for k, _, _ in calls)
        stat["calls"] += len(calls)
        stat["repeats"] += sum(n - 1 for n in counts.values() if n > 1)
        seen = set()
        for key, cid, name in calls:
            if key in seen:
                continue
            seen.add(key)
            body, tool = results.get(cid, ("", name))
            kind = "stub" if STUB.search(body[:200]) else ("marked" if MARKED.search(body[:400]) else "plain")
            stat[f"first_{kind}"] += 1
            if kind == "stub":
                stubs_by_tool[tool] += 1
            if counts[key] > 1:
                stat[f"repeat_after_{kind}"] += 1
                per_tool[tool][kind] += 1
    return {"stat": stat, "per_tool": per_tool, "stubs_by_tool": stubs_by_tool,
            "near_dup": near_dup}


def trimtok_usage(home: Path) -> dict:
    rows = []
    for name in ("usage.jsonl.1", "usage.jsonl"):
        p = home / name
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    comp = [r for r in rows if r.get("hook") in ("tool", "terminal")]
    before = sum(int(r.get("before") or 0) for r in comp)
    saved = sum(int(r.get("saved") or 0) for r in comp)
    per_version = collections.defaultdict(lambda: [0, 0])
    per_kind = collections.defaultdict(lambda: [0, 0])
    per_toon_kind = collections.defaultdict(lambda: [0, 0])
    for r in comp:
        b = int(r.get("before") or 0)
        s = int(r.get("saved") or 0)
        v = per_version[r.get("version") or "?"]
        v[0] += b
        v[1] += s
        k = per_kind[r.get("kind") or "?"]
        k[0] += b
        k[1] += s
        tk_name = r.get("toon_kind")
        if tk_name:
            tk = per_toon_kind[tk_name]
            tk[0] += b
            tk[1] += s
    return {"events": len(comp), "before": before, "saved": saved,
            "per_version": dict(per_version), "per_kind": dict(per_kind),
            "per_toon_kind": dict(per_toon_kind)}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(Path.home() / "AppData/Local/hermes/state.db"))
    ap.add_argument("--home", default=str(Path.home() / ".trimtok"))
    ap.add_argument("--sessions", type=int, default=30)
    args = ap.parse_args(argv)

    db = Path(args.db)
    if not db.exists():
        print(f"state.db not found: {db}")
        return 1
    con = _connect(db)
    cur = con.cursor()
    sessions = [r[0] for r in cur.execute(
        "select session_id from messages group by session_id order by max(timestamp) desc limit ?",
        (args.sessions,))]

    inv = noise_inventory(cur, sessions)
    beh = behaviour(cur, sessions)
    use = trimtok_usage(Path(args.home))

    chars = inv["chars"]
    counts = inv["counts"]
    tool = max(chars["tool"], 1)
    mechanical = (chars["dup_lines"] + chars["template_lines"] + chars["install_noise"]
                  + chars["json_ws"] + chars["json_keys"])
    text_total = max(chars["tool"] + chars["reasoning"] + chars["assistant"], 1)

    print(f"sessions: {len(sessions)}  tool results: {counts['tool']:,}")
    print("\n== 1. NOISE INVENTORY ==")
    print(f"  reasoning        {chars['reasoning']:>12,} chars  ({100*chars['reasoning']/text_total:5.1f}% of all text)")
    print(f"  tool output      {chars['tool']:>12,} chars")
    print(f"  assistant text   {chars['assistant']:>12,} chars")
    print(f"  mechanical noise {int(mechanical):>12,} chars  ({100*mechanical/tool:5.1f}% of tool output)")
    print(f"    duplicate lines{int(chars['dup_lines']):>12,}")
    print(f"    template lines {int(chars['template_lines']):>12,}")
    print(f"    install noise  {int(chars['install_noise']):>12,}")
    print(f"    json indent    {int(chars['json_ws']):>12,}")
    print(f"    json keys      {int(chars['json_keys']):>12,}")
    print(f"  ansi/progress    {int(chars['ansi'] + chars['progress']):>12,} chars  ({100*(chars['ansi']+chars['progress'])/tool:5.2f}%)")
    print(f"  tool errors      {counts['tool_errors']:>12,}  ({100*counts['tool_errors']/max(counts['tool'],1):.2f}%)")
    print(f"  tiny results     {counts['tiny_results']:>12,}  ({100*counts['tiny_results']/max(counts['tool'],1):.1f}%)")

    st = beh["stat"]
    print("\n== 2. BEHAVIOUR ==")
    print(f"  tool calls       {st['calls']:>12,}")
    print(f"  exact repeats    {st['repeats']:>12,}  ({100*st['repeats']/max(st['calls'],1):.1f}%)")
    for kind in ("stub", "marked", "plain"):
        n = st[f"first_{kind}"]
        r = st[f"repeat_after_{kind}"]
        if n:
            print(f"  re-called after {kind:6} {r:>6} / {n:<6} = {100*r/n:5.1f}%")
    print(f"  near-dup assistant replies (jaccard>0.7): {beh['near_dup']}")
    if beh["stubs_by_tool"]:
        print("  stubs by tool:      " + ", ".join(
            f"{k}={v}" for k, v in beh["stubs_by_tool"].most_common(5)))
    if beh["per_tool"]:
        rec = collections.Counter()
        for tname, kinds in beh["per_tool"].items():
            rec[tname] = kinds.get("stub", 0)
        print("  re-calls after a stub, by tool: " + ", ".join(
            f"{k}={v}" for k, v in rec.most_common(5) if v))

    print("\n== 3. TRIMTOK ==")
    print(f"  compress events  {use['events']:>12,}")
    if use["before"]:
        print(f"  chars saved      {use['saved']:>12,} of {use['before']:,} ({100*use['saved']/use['before']:.2f}%)")
    for v, (b, s) in sorted(use["per_version"].items()):
        if b:
            print(f"    v{v:<10} {s:>10,} / {b:<12,} = {100*s/b:5.2f}%")

    fam = collections.defaultdict(lambda: [0, 0, set()])
    for kind, (b, s) in use["per_kind"].items():
        f = fam[kind_mechanism(kind)]
        f[0] += b
        f[1] += s
        f[2].add(kind)
    print("\n== 4. MECHANISMS (kind grouped by concept) ==")
    for mech, (b, s, kinds) in sorted(fam.items(), key=lambda kv: -kv[1][0]):
        label = ",".join(sorted(kinds))[:44]
        print(f"  {mech:10} {s:>10,} / {b:<12,} = {100*s/max(b,1):5.2f}%  [{label}]")
        if mech == "toon" and use.get("per_toon_kind"):
            tk_parts = [
                f"{tk}={s2:,}/{b2:,} ({100*s2/max(b2,1):.1f}%)"
                for tk, (b2, s2) in sorted(use["per_toon_kind"].items(), key=lambda kv: -kv[1][1])
            ]
            print("    toon_kind: " + ", ".join(tk_parts))
    known = set(KIND_MECHANISM)
    seen = set(use["per_kind"]) | set(use.get("per_toon_kind", {}))
    dormant = sorted(known - seen)
    if dormant:
        print(f"  dormant ({len(dormant)}): " + ", ".join(dormant))

    print("\n== VERDICT LINES ==")
    print(f"  noise ceiling (mechanical)  {100*mechanical/tool:5.1f}% of tool output")
    print(f"  claimed savings (trimtok)   {100*use['saved']/max(use['before'],1):5.1f}% of tool output")
    print(f"  reasoning share of context  {100*chars['reasoning']/text_total:5.1f}%")
    stub_n = st["first_stub"]
    if stub_n:
        print(f"  stubs re-called             {100*st['repeat_after_stub']/stub_n:5.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
