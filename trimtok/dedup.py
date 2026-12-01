"""trimtok tool-result compression: span fold, hygiene, AST skeleton. Never raises."""

from __future__ import annotations

import difflib
import hashlib
import json as _json
import os
import re
from collections import OrderedDict
import threading
import time
from typing import Any

try:
    from .signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_TOON as _TOON_LEGEND,
        SENTINEL_RE,
        has_marker_head,
        SLOT_RE as _SLOT_RE,
        adaptive_tool_head,
        estimate_bpe_gain,
        estimate_tokens,
        fast_json_loads,
        headtail_head,
        is_exempt,
        is_important,
        _VALUE_LINE_RE,
        masked,
        seen_line,
        seen_lines,
        shingle_head,
        template_head,
        tok_pair as _tok_pair,
        tool_head,
    )
    from .pruners import fold_text_structure, group_search_hits, skeletonize_code, smart_skeletonize_code
    from .toon_codec import fold_json_to_toon
    from .ccr import put as _ccr_put
    from .strategies.lossless_min import minify_lossless
    from . import lanes
except ImportError:
    from signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_TOON as _TOON_LEGEND,
        SENTINEL_RE,
        has_marker_head,
        SLOT_RE as _SLOT_RE,
        adaptive_tool_head,
        estimate_bpe_gain,
        estimate_tokens,
        fast_json_loads,
        headtail_head,
        is_exempt,
        is_important,
        _VALUE_LINE_RE,
        masked,
        seen_line,
        seen_lines,
        shingle_head,
        template_head,
        tok_pair as _tok_pair,
        tool_head,
    )
    from pruners import fold_text_structure, group_search_hits, skeletonize_code, smart_skeletonize_code
    from toon_codec import fold_json_to_toon
    from ccr import put as _ccr_put
    from strategies.lossless_min import minify_lossless
    import lanes  # type: ignore

_WEB_TOOLS = lanes.WEB_TOOLS


def _compress_envelope_inner(text: str) -> str:
    """Compress the payload inside a JSON wrapper with the terminal pipeline.

    Imported lazily: ``core`` imports this module at load time, so the cycle is
    only safe at call time. Any failure returns the input unchanged, which makes
    the envelope fold a no-op instead of a data-loss path.
    """
    try:
        from .core import compress_terminal
    except Exception:
        try:
            from core import compress_terminal
        except Exception:
            return text
    try:
        folded, _stats = compress_terminal("envelope-inner", text,
                                           session_id="envelope", max_lines=60)
        return folded if isinstance(folded, str) else text
    except Exception:
        return text


_MIN_SPAN_LINES = 5
_MIN_SPAN_CHARS = 200
_MIN_LINE_CHARS = 40  # single repeated lines at/above this fold individually
_MAX_SPANS = 200  # per-session corpus count cap (FIFO by insertion)
_MAX_SPAN_CHARS = 2 * 1024 * 1024  # retained source characters per session
_MAX_INDEXED_LINES = 20_000  # bound duplicate-line lookup keys per session

_WS_TRAIL_RE = re.compile(r"[ \t]+(?=\n|$)")
_BLANK_RUN_RE = re.compile(r"\n{3,}")
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
_SESS_RE = re.compile(r"\b20\d{6}_\d{6}_[0-9a-f]{4,}\b")
_TS_LONG_RE = re.compile(
    r"\b\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}(:\d{2})?\b"
)
_TS_SHORT_RE = re.compile(r"(?<![\d:])\d{1,2}:\d{2}:\d{2}(?![\d:])")

_MAX_SESSIONS = 64
_SEEN: OrderedDict[str, dict] = OrderedDict()
_SEEN_LOCK = threading.RLock()


def _seen(session_id: str) -> dict:
    key = session_id or "default"
    with _SEEN_LOCK:
        entry = _SEEN.get(key)
        if entry is None:
            while len(_SEEN) >= _MAX_SESSIONS:
                _SEEN.popitem(last=False)
            entry = {
                "spans": [], "span_chars": 0, "lines": {}, "raw": set(), "turns": {}, "hotspots": {}
            }
            _SEEN[key] = entry
        else:
            _SEEN.move_to_end(key)
        if "span_chars" not in entry:
            entry["span_chars"] = sum(len(text) for _, text in entry["spans"])
        if "turns" not in entry:
            entry["turns"] = {}
        if "hotspots" not in entry:
            entry["hotspots"] = {}
        return entry


_TOON_LEGEND_SHORT = (
    "[tt:legend] TOON: \"@prefix(A)=base\" shared path, \"@rows[N]{f}:\" + N rows, "
    "\"|\" cells (quoted = literal)."
)


def _toon_legend(session_id: str) -> str:
    """Full TOON legend once per session, compact self-sufficient form after."""
    if not session_id:
        return _TOON_LEGEND
    with _SEEN_LOCK:
        seen = _seen(session_id)
        if seen.get("toon_legend"):
            return _TOON_LEGEND_SHORT
        seen["toon_legend"] = True
    return _TOON_LEGEND


_MASK_KEEP_TURNS = 2
_MASK_MIN_CHARS = 2000
_MASK_SUMMARY_LINES = 3


def note_turn(text: str, digest: str, session_id: str = "", turn_id: str = "") -> None:
    """Record a stored block's turn membership (mask clock)."""
    if not turn_id:
        return
    try:
        with _SEEN_LOCK:
            turns = _seen(session_id)["turns"]
            bucket = turns.get(turn_id)
            if bucket is None:
                bucket = {"hashes": [], "masked": False}
                turns[turn_id] = bucket
            if digest not in bucket["hashes"]:
                bucket["hashes"].append(digest)
    except Exception:
        pass


def expire_old_turns(
    session_id: str = "", keep_turns: int = _MASK_KEEP_TURNS
) -> int:
    """Drop fold-index entries (spans + lines) older than keep_turns turns."""
    try:
        with _SEEN_LOCK:
            seen = _seen(session_id)
            turns = seen.get("turns", {})
            ids = list(turns.keys())
            # A read -> search -> terminal -> read loop must still recognise the file.
            file_keep = max(keep_turns * 4, _FILE_KEEP_TURNS)
            stale_file_hashes: set[str] = set()
            if len(ids) > file_keep:
                for tid in ids[: len(ids) - file_keep]:
                    stale_file_hashes.update(turns.get(tid, {}).get("hashes", []))
            if len(ids) <= keep_turns:
                return 0
            old_ids = ids[: len(ids) - keep_turns]
            doomed: set[str] = set()
            for tid in old_ids:
                doomed.update(turns.get(tid, {}).get("hashes", []))
                del turns[tid]
            if not doomed:
                return len(old_ids)
            kept_spans = []
            removed_chars = 0
            for span_hash, span_text in seen["spans"]:
                if span_hash in doomed:
                    removed_chars += len(span_text)
                else:
                    kept_spans.append((span_hash, span_text))
            seen["spans"] = kept_spans
            seen["span_chars"] = max(0, seen["span_chars"] - removed_chars)
            for line, owner in list(seen["lines"].items()):
                if owner in doomed:
                    del seen["lines"][line]
            # An expired body is no longer in the agent's context.
            for fmeta in seen.get("files", {}).values():
                if isinstance(fmeta, dict) and fmeta.get("digest") in stale_file_hashes:
                    fmeta["expired"] = True
            return len(old_ids)
    except Exception:
        return 0


def mask_summary(text: str, digest: str, saved_chars: int) -> str:
    """Placeholder for a masked old block. Model re-fetches via retrieve."""
    first = ""
    try:
        for ln in text.split("\n")[:_MASK_SUMMARY_LINES]:
            s = ln.strip()
            if s:
                first = s[:120]
                break
    except Exception:
        pass
    head = masked(saved_chars, digest)
    return head + (f"\nStarts with: {first}" if first else "")


def _drop_indexed_lines(seen: dict, owner: str) -> None:
    """Remove duplicate-line keys owned by an evicted span."""
    for line, line_owner in list(seen["lines"].items()):
        if line_owner == owner:
            del seen["lines"][line]


def _index_long_line(seen: dict, line: str, owner: str) -> None:
    """Add a unique long line while the per-session lookup budget allows."""
    if len(line) < _MIN_LINE_CHARS or line.startswith("[tt:"):
        return
    lines = seen["lines"]
    if len(lines) < _MAX_INDEXED_LINES:
        lines.setdefault(line, owner)


def hygiene(text: str) -> tuple[str, int]:
    """Trailing-ws strip + blank-run collapse. Returns (text, saved)."""
    new = text
    if text.endswith((" ", "\t")) or " \n" in text or "\t\n" in text:
        new = _WS_TRAIL_RE.sub("", new)
    if "\n\n\n" in new:
        new = _BLANK_RUN_RE.sub("\n\n", new)
    return new, len(text) - len(new)


def normalize_volatile(text: str) -> tuple[str, int]:
    """UUID/session-id/timestamp -> stable placeholders (cache-friendly)."""
    new = text
    if "-" in new:
        new = _UUID_RE.sub("<UUID>", new)
    if "20" in new and "_" in new:
        new = _SESS_RE.sub("<SESS>", new)
    if "-" in new or "/" in new:
        new = _TS_LONG_RE.sub("<TS>", new)
    if ":" in new:
        new = _TS_SHORT_RE.sub("<TS>", new)
    return new, len(text) - len(new)


def fold_spans(
    text: str,
    session_id: str = "",
    *,
    min_lines: int = _MIN_SPAN_LINES,
    min_chars: int = _MIN_SPAN_CHARS,
    owner: str | None = None,
    deadline: Any | None = None,
) -> tuple[str, list[tuple[str, str]], int]:
    """Replace verbatim runs seen in earlier tool results with pointers."""
    with _SEEN_LOCK:
        seen = _seen(session_id)
        corpus = list(seen["spans"])
        line_owner = dict(seen["lines"])
    lines = text.split("\n")
    if not corpus:
        return text, [], 0
    by_first: dict[str, list[int]] = {}
    for idx, (h, span) in enumerate(corpus):
        fl = span.split("\n", 1)[0]
        by_first.setdefault(fl, []).append(idx)
    out: list[str] = []
    folded_chars = 0
    i = 0
    n = len(lines)
    while i < n:
        if deadline is not None and (i & 255) == 0:
            deadline.check()
        line = lines[i]
        # Prefer multi-line span folding before single-line pointers so a 10-line
        # verbatim block collapses to 1 pointer instead of 10 single-line stubs.
        best: tuple[int, int, str] | None = None
        if (
            not line.startswith("[tt:")
            and not line.startswith(_KEEP_PREFIX)
            and not is_exempt(line)
            and not is_important(line)
        ):
            for idx in by_first.get(line, ()):
                h, span = corpus[idx]
                slines = span.split("\n")
                m = 0
                while i + m < n and m < len(slines) and lines[i + m] == slines[m]:
                    cur_ln = lines[i + m]
                    if (
                        cur_ln.startswith("[tt:")
                        or cur_ln.startswith(_KEEP_PREFIX)
                        or is_exempt(cur_ln)
                        or is_important(cur_ln)
                    ):
                        break
                    m += 1
                if m >= min_lines:
                    seg = "\n".join(lines[i:i + m])
                    if len(seg) >= min_chars and (best is None or m > best[0]):
                        best = (m, idx, h)
        if best:
            m, _, _h = best
            seg = "\n".join(lines[i:i + m])
            ptr = seen_lines(m, owner or _h)
            out.append(ptr)
            folded_chars += len(seg) - len(ptr)
            i += m
            continue
        if (
            line_owner.get(line) is not None
            and len(line) >= _MIN_LINE_CHARS
            and not line.startswith("[tt:")
            and not line.startswith(_KEEP_PREFIX)
            and not is_exempt(line)
            and not is_important(line)
        ):
            ptr = seen_line(owner or line_owner[line])
            out.append(ptr)
            folded_chars += len(line) - len(ptr)
            i += 1
            continue
        folded_line, extra = _fold_inner(line, line_owner, owner)
        out.append(folded_line)
        folded_chars += extra
        i += 1
    if folded_chars == 0 and out:
        corpus_long = [ln for ln in line_owner if len(ln.split()) >= _SHINGLE_MIN_WORDS][-512:]
        if corpus_long:
            out, sh_saved = _fold_shingles(out, corpus_long, owner, deadline)
            folded_chars += sh_saved
    return "\n".join(out), [], folded_chars


def _fold_intra_repeats(text: str, deadline: Any | None = None) -> tuple[str, int]:
    """Fold adjacent duplicate line runs inside one first-seen document."""
    lines = text.split("\n")
    if len(lines) < 4:
        return text, 0
    out: list[str] = []
    saved = 0
    i = 0
    n = len(lines)
    while i < n:
        if deadline is not None and (i & 511) == 0:
            deadline.check()
        line = lines[i]
        key = line.strip()
        if (
            not key
            or len(key) < _MIN_LINE_CHARS
            or line.startswith("[tt:")
            or line.startswith(_KEEP_PREFIX)
        ):
            out.append(line)
            i += 1
            continue
        j = i + 1
        while j < n and lines[j].strip() == key:
            j += 1
        run = j - i
        if run >= 3:
            out.append(line)
            marker = f"[repeated {run - 1}x]"
            out.append(marker)
            saved += sum(len(lines[k]) for k in range(i + 1, j)) - len(marker)
        else:
            out.extend(lines[i:j])
        i = j
    if not saved:
        return text, 0
    return "\n".join(out), saved


_MAX_TEMPLATE_LINE = 4096


def _intra_template_key(line: str) -> str:
    norm = line.strip()
    if len(norm) < 20:
        return ""
    # Distinct port/config values must not collapse into one template key.
    if _VALUE_LINE_RE.search(line or ""):
        return ""
    key = _SLOT_RE.sub("{}", norm)
    if len(key) < 20:
        return ""
    if "{}" not in key:
        return ""
    return key


def _fold_intra_templates(
    text: str, owner: str | None = None, deadline: Any | None = None
) -> tuple[str, int]:
    lines = text.split("\n")
    groups: dict[str, list[int]] = {}
    for idx, line in enumerate(lines):
        if deadline is not None and (idx & 511) == 0:
            deadline.check()
        if (
            not line.strip()
            # A huge single line is data: 30+ regexes over it cost 465ms.
            or len(line) > _MAX_TEMPLATE_LINE
            or line.startswith("[tt:")
            or line.startswith(_KEEP_PREFIX)
            or is_exempt(line)
            or is_important(line)
        ):
            continue
        key = _intra_template_key(line)
        if key:
            groups.setdefault(key, []).append(idx)
    big = {k: v for k, v in groups.items() if len(v) >= 3}
    if not big:
        return text, 0
    first_of = {}
    for key, members in big.items():
        first_of[members[0]] = (key, len(members))
    in_big = set()
    for members in big.values():
        in_big.update(members[1:])
    out: list[str] = []
    saved = 0
    for idx, line in enumerate(lines):
        if idx in in_big:
            saved += len(line)
            continue
        out.append(line)
        if idx in first_of:
            _, count = first_of[idx]
            marker = template_head(count - 1, owner or "")
            out.append(marker)
            saved -= len(marker)
    if saved <= 0:
        return text, 0
    return "\n".join(out), saved


_HT_MIN_CHARS = 100_000
_HT_HEAD_LINES = 30
_HT_TAIL_LINES = 30


def _fold_headtail(text: str) -> tuple[str, int]:
    """HEAD_TAIL stub for large non-repetitive docs."""
    if len(text) < _HT_MIN_CHARS or "[tt:" in text[:2000]:
        return text, 0
    lines = text.split("\n")
    if len(lines) <= _HT_HEAD_LINES + _HT_TAIL_LINES + 10:
        return text, 0
    head = lines[:_HT_HEAD_LINES]
    tail = lines[-_HT_TAIL_LINES:]
    omitted = len(lines) - len(head) - len(tail)
    stub = f"[... {omitted} lines in CCR ...]"
    new_text = "\n".join(head + [stub] + tail)
    saved = len(text) - len(new_text)
    if saved <= 0:
        return text, 0
    return new_text, saved


def _shingles(line: str) -> frozenset:
    words = line.strip().split()
    if len(words) < 4:
        return frozenset()
    return frozenset(tuple(words[i:i + 3]) for i in range(len(words) - 2))


def _jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


_SHINGLE_MIN_JACCARD = 0.8
_SHINGLE_MIN_WORDS = 6


def _fold_shingles(
    lines: list[str],
    corpus_lines: list[str],
    owner: str | None,
    deadline: Any | None = None,
) -> tuple[list[str], int]:
    """Fold near-duplicate lines (Jaccard>=0.8) against prior corpus lines."""
    if not corpus_lines:
        return lines, 0
    prints: list[dict] = []
    for cl in corpus_lines:
        if len(cl.split()) >= _SHINGLE_MIN_WORDS and not cl.startswith("[tt:"):
            prints.append((cl, _shingles(cl)))
    if not prints:
        return lines, 0
    min_len = len(shingle_head(1, "0" * 12))
    out: list[str] = []
    saved = 0
    for li, line in enumerate(lines):
        if deadline is not None and (li & 255) == 0:
            deadline.check()
        if (
            len(line) <= min_len
            or line.startswith("[tt:")
            or line.startswith(_KEEP_PREFIX)
            or is_exempt(line)
            or is_important(line)
        ):
            out.append(line)
            continue
        fp = _shingles(line)
        hit = False
        for cl, cfp in prints:
            if cl == line:
                continue
            if _jaccard(fp, cfp) >= _SHINGLE_MIN_JACCARD:
                out.append(shingle_head(1, owner or ""))
                saved += max(0, len(line) - len(out[-1]))
                hit = True
                break
        if not hit:
            out.append(line)
    return out, saved


def _fold_inner(
    line: str, line_owner: dict[str, str], owner: str | None = None
) -> tuple[str, int]:
    """Fold indexed inner lines inside one JSON envelope line."""
    if len(line) < 500 or line.lstrip()[:1] not in "{[":
        return line, 0
    try:
        data = fast_json_loads(line)
    except Exception:
        return line, 0
    saved = 0

    def _walk(o: object) -> object:
        nonlocal saved
        if isinstance(o, dict):
            return {k: _walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [_walk(v) for v in o]
        if isinstance(o, str) and "\n" in o:
            parts = o.split("\n")
            kept = 0
            for idx, ln in enumerate(parts):
                if (
                    line_owner.get(ln) is not None
                    and len(ln) >= _MIN_LINE_CHARS
                    and not ln.startswith("[tt:")
                    and not ln.startswith(_KEEP_PREFIX)
                    and not is_exempt(ln)
                    and not is_important(ln)
                ):
                    ptr = seen_line(owner or line_owner[ln])
                    saved += len(ln) - len(ptr)
                    parts[idx] = ptr
                    kept += 1
            if kept:
                return "\n".join(parts)
        return o

    try:
        new_data = _walk(data)
        if not saved:
            return line, 0
        return _json.dumps(new_data, separators=(",", ":"), ensure_ascii=False), saved
    except Exception:
        return line, 0


def _index_json_inners(seen: dict, text: str, key: str) -> None:
    """Index lines inside JSON string fields."""
    import json as _json

    def _walk(o: object) -> None:
        if isinstance(o, dict):
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)
        elif isinstance(o, str):
            for ln in o.split("\n"):
                _index_long_line(seen, ln, key)

    if text.lstrip()[:1] in "{[":
        try:
            _walk(fast_json_loads(text))
            return
        except Exception:
            pass
        try:
            obj, _ = _json.JSONDecoder().raw_decode(text.strip())
            _walk(obj)
            return
        except Exception:
            pass
    for ln in text.split("\n"):
        s = ln.strip()
        if len(s) > 200 and s[:1] in "{[":
            try:
                _walk(fast_json_loads(s))
            except Exception:
                continue


def remember(text: str, session_id: str = "", owner: str | None = None) -> str:
    """Index content for future folding within bounded per-session budgets."""
    if not isinstance(text, str):
        return owner or ""
    key = owner or hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    if len(text) > _MAX_SPAN_CHARS:
        return key
    with _SEEN_LOCK:
        seen = _seen(session_id)
        corpus = seen["spans"]
        if any(eh == key for eh, _ in corpus):
            return key
        while corpus and (
            len(corpus) >= _MAX_SPANS
            or seen["span_chars"] + len(text) > _MAX_SPAN_CHARS
        ):
            old_hash, old_text = corpus.pop(0)
            seen["span_chars"] = max(0, seen["span_chars"] - len(old_text))
            _drop_indexed_lines(seen, old_hash)
        corpus.append((key, text))
        seen["span_chars"] += len(text)
        for ln in text.split("\n"):
            _index_long_line(seen, ln, key)
        _index_json_inners(seen, text, key)
    return key


def clear_session(session_id: str = "") -> None:
    with _SEEN_LOCK:
        _SEEN.pop(session_id or "default", None)


def mask_old_turns(
    session_id: str = "",
    current_turn: str = "",
    *,
    keep_turns: int = _MASK_KEEP_TURNS,
    store: dict[str, str] | None = None,
) -> dict[str, str]:
    """Replace stored originals older than keep_turns with placeholders."""
    out: dict[str, str] = {}
    try:
        with _SEEN_LOCK:
            seen = _seen(session_id)
            turns = seen.get("turns", {})
            ids = list(turns.keys())
            if current_turn in ids:
                cutoff = ids.index(current_turn) - keep_turns
                old_ids = ids[: cutoff + 1] if cutoff >= 0 else []
            else:
                old_ids = ids[:-keep_turns] if len(ids) > keep_turns else []
            for tid in old_ids:
                bucket = turns.get(tid, {})
                if bucket.get("masked"):
                    continue
                for digest in bucket.get("hashes", []):
                    original = (store or {}).get(digest, "")
                    if not original or len(original) < _MASK_MIN_CHARS:
                        continue
                    out[digest] = mask_summary(original, digest, len(original))
                bucket["masked"] = True
    except Exception:
        pass
    return out


def minify_json(text: str) -> tuple[str, int]:
    """Lossless JSON minify (whole-doc only, never partial). Returns (text, saved)."""
    try:
        import json as _json

        stripped = text.strip()
        if not stripped or stripped[0] not in "{[":
            return text, 0
        try:
            data = fast_json_loads(stripped)
            tail = ""
        except Exception:
            try:
                data, idx = _json.JSONDecoder().raw_decode(stripped)
            except Exception:
                return text, 0
            tail = stripped[idx:]
            if len(tail) > 4096 or not tail.strip():
                return text, 0
            if "{" in tail or "[" in tail:
                return text, 0
        mini = _json.dumps(data, separators=(",", ":"), ensure_ascii=False) + tail
        if len(mini) < len(text):
            return mini, len(text) - len(mini)
        return text, 0
    except Exception:
        return text, 0


_MICRO_MIN_CHARS = 512
_COLD_READ_SKELETON_MIN_CHARS = 12_000  # legacy fallback threshold for unknown formats
_CODE_SKELETON_MIN_CHARS = 4_096        # code files >= 4KB with oversized functions get safe AST skeletonization
_NON_CODE_MIN_CHARS = 2_000             # non-code docs/configs have no patch line offset constraints
_CODE_EXTS = frozenset({
    "py", "ts", "js", "jsx", "tsx", "go", "rs", "java", "c", "cpp", "h", "hpp", "cs", "rb", "php", "swift", "kt", "scala"
})
# Prose only: folding code would break patch-by-offset.
_TEXT_STRUCT_EXTS = frozenset({
    "md", "markdown", "rst", "txt", "yaml", "yml", "toml", "ini", "cfg", "jsonl", "log", "csv",
})
_READ_DELTA_CONTEXT_LINES = 12          # real lines shown +/- 12 around an edited region
_MAX_FILE_CACHE = 64                    # per-session cached file bodies (memory bound)
_MUTATING_TOOLS = frozenset({
    "patch", "edit_file", "write_file", "replace_in_file",
    "multi_edit", "apply_patch", "create_file", "str_replace_editor",
    "skill_manage", "write_to_file", "replace_file_content",
})
# Hermes exposes a second read tool with the same payload shape.
_READ_FILE_TOOLS = frozenset({
    "read_file", "read_file_extra", "view_file", "get_file",
})
_DEFAULT_LIMIT_FLOOR = 500   # Hermes default limit=2000; an explicit slice <500 is targeted
_FILE_KEEP_TURNS = 8         # file bodies stay relevant far longer than 2 tool steps
_NUMBERED_LINE_RE = re.compile(r"^(\s*(\d+)\|)(.*)$")
_LOCKFILE_NAMES = frozenset({
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "cargo.lock",
    "poetry.lock", "pipfile.lock", "composer.lock", "gemfile.lock", "flake.lock",
})
_LOCKFILE_MIN_CHARS = 4096

# Shell commands that can change files on disk -> the cached file body is stale.
_MUTATING_SHELL_RE = re.compile(
    r"(?i)(?:\bgit\s+(?:checkout|reset|restore|switch|clean|stash\s+(?:pop|apply|drop))\b"
    r"|\bsed\s+-i\b|\btruncate\b|\btee\b|\b(?:cp|mv|rm)\s+-\w|\bcat\b[^|;]*>)"
)


def invalidate_shell_mutations(command: str, session_id: str = "") -> int:
    """Drop cached file bodies when a shell command may have changed files.

    Conservative by design: the whole per-session file cache is dropped, so the
    next read is a cold verbatim read.  That is a small token cost, never a
    correctness risk.
    """
    if not command or not _MUTATING_SHELL_RE.search(command):
        return 0
    try:
        with _SEEN_LOCK:
            seen = _seen(session_id or "default")
            files = seen.get("files") or {}
            n = len(files)
            if n:
                seen["files"] = {}
            return n
    except Exception:
        return 0


def _try_merged_toon(text: str) -> str | None:
    """Try merged-schema JSON array: unify all schemas into one TOON table with
    null-filled missing fields. Returns compressed string or None."""
    if len(text) > 65536 or not text.lstrip().startswith("["):
        return None
    try:
        from .toon_codec import toon_decode, strict_eq, encode
        value = _json.loads(text)
        if not isinstance(value, list) or len(value) < 3 or not all(isinstance(r, dict) for r in value):
            return None
        for row in value:
            if "__tt_row__" in row:
                return None
        schemas = set(frozenset(r.keys()) for r in value)
        if len(schemas) < 2:
            return None  # uniform — handled by fold_json_to_toon
        all_keys = list(dict.fromkeys(k for r in value for k in r.keys()))
        if len(all_keys) > 64:
            return None  # Schema too sparse, merged table would be mostly nulls
        tagged = []
        for i, row in enumerate(value):
            merged = {"__tt_row__": i}
            for k in all_keys:
                merged[k] = row.get(k)
            tagged.append(merged)
        toon = encode(tagged)
        if toon is None or len(toon) >= len(text):
            return None
        # Verify round-trip: reconstruct original by stripping filled-in nulls
        decoded = toon_decode(toon)
        if not isinstance(decoded, list) or len(decoded) != len(tagged):
            return None
        restored = [None] * len(value)
        for rec in decoded:
            idx = rec.pop("__tt_row__", None)
            if not isinstance(idx, int) or idx < 0 or idx >= len(restored) or restored[idx] is not None:
                return None
            orig_keys = set(value[idx].keys())
            cleaned = {}
            for k, v in rec.items():
                if v is None and k not in orig_keys:
                    continue
                cleaned[k] = v
            restored[idx] = cleaned
        if not strict_eq(restored, value):
            return None
        ref = _ccr_put(text)
        if not ref:
            return None
        candidate = f"[tt:json_toon_merged rows={len(value)} schemas={len(schemas)}]\n" + toon
        return f"[@{ref}]\n" + candidate
    except Exception:
        return None

def _try_mixed_schema_toon(text: str) -> str | None:
    """Try mixed-schema JSON array bucketing. Returns compressed string or None."""
    if len(text) > 65536 or not text.lstrip().startswith("["):
        return None
    try:
        from .toon_codec import toon_decode, strict_eq
        value = _json.loads(text)
        if not isinstance(value, list) or len(value) < 3 or not all(isinstance(r, dict) for r in value):
            return None
        shapes: dict = {}
        for index, row in enumerate(value):
            if "__tt_row__" in row:
                return None
            shapes.setdefault(tuple(sorted(row)), []).append((index, row))
        if len(shapes) < 2:
            return None  # uniform — handled by fold_json_to_toon
        blocks: list[str] = []
        restored: list = [None] * len(value)
        for bucket, indexed_rows in enumerate(shapes.values(), 1):
            tagged = [{"__tt_row__": index, **row} for index, row in indexed_rows]
            raw_bucket = _json.dumps(tagged, ensure_ascii=False, separators=(",", ":"))
            table = fold_json_to_toon(raw_bucket)
            parsed = toon_decode(table) if table != raw_bucket else _json.loads(raw_bucket)
            if not strict_eq(parsed, tagged):
                return None
            for row in parsed:
                index = row.pop("__tt_row__", None)
                if not isinstance(index, int) or index < 0 or index >= len(restored) or restored[index] is not None:
                    return None
                restored[index] = row
            blocks.append(f"##bucket {bucket} rows={len(indexed_rows)}\n" + (table if table != raw_bucket else raw_bucket))
        if not strict_eq(restored, value):
            return None
        candidate = "\n".join(["[tt:json_toon_buckets]", _TOON_LEGEND, *blocks])
        # CCR store
        ref = _ccr_put(text)
        if not ref:
            return None
        return f"[@{ref}]\n" + candidate.replace("[tt:json_toon_buckets]", f"[tt:json_toon_buckets rows={len(value)} groups={len(shapes)}; restore order by __tt_row__]", 1)
    except Exception:
        return None
def _extract_file_args(args: Any) -> tuple[str, int | None, int | None]:
    """Extract normalized (file_path, offset, limit) from tool arguments."""
    if isinstance(args, str) and args.strip().startswith("{"):
        try:
            args = fast_json_loads(args)
        except Exception:
            return "", None, None
    if not isinstance(args, dict):
        return "", None, None
    raw_path = (
        args.get("path")
        or args.get("file_path")
        or args.get("target_file")
        or args.get("filename")
        or ""
    )
    norm_path = os.path.normcase(os.path.normpath(str(raw_path).strip())) if raw_path else ""
    offset = args.get("offset") or args.get("start_line")
    limit = args.get("limit") or args.get("num_lines") or args.get("end_line")
    try:
        offset_i = int(offset) if offset is not None else None
    except Exception:
        offset_i = None
    try:
        limit_i = int(limit) if limit is not None else None
    except Exception:
        limit_i = None
    return norm_path, offset_i, limit_i


def _unwrap_numbered_lines(
    text: str,
) -> tuple[str, list[str] | None, list[int] | None, list[str], list[str]]:
    """Unwrap Hermes `LINE|CONTENT` output into (raw_body, prefixes, line_nos, headers, footers).

    Hermes' read_file returns every line prefixed with its own line number
    ("42|    return total"). That prefix breaks ast.parse(), breaks the outline
    detector and makes every re-read look like a full-file change, so the 3-tier
    engine has to look at the raw source and re-attach the original numbers.
    Raw (unnumbered) payloads are returned untouched.
    """
    lines = text.split("\n")
    if len(lines) < 4:
        return text, None, None, [], []
    sample = [ln for ln in lines[:12] if ln.strip()]
    matches = sum(1 for ln in sample if _NUMBERED_LINE_RE.match(ln))
    if matches < max(2, len(sample) // 2):
        return text, None, None, [], []
    first_idx = -1
    last_idx = -1
    for i, ln in enumerate(lines):
        if _NUMBERED_LINE_RE.match(ln):
            if first_idx == -1:
                first_idx = i
            last_idx = i
    if first_idx == -1 or last_idx - first_idx < 3:
        return text, None, None, [], []
    headers = lines[:first_idx]
    footers = lines[last_idx + 1:]
    prefixes: list[str] = []
    line_nos: list[int] = []
    raw_lines: list[str] = []
    for i in range(first_idx, last_idx + 1):
        m = _NUMBERED_LINE_RE.match(lines[i])
        if m:
            prefixes.append(m.group(1))
            line_nos.append(int(m.group(2)))
            raw_lines.append(m.group(3))
        else:
            prev_no = line_nos[-1] if line_nos else 1
            prefixes.append("")
            line_nos.append(prev_no)
            raw_lines.append(lines[i])
    return "\n".join(raw_lines), prefixes, line_nos, headers, footers


def _is_targeted_slice(
    offset: int | None,
    limit: int | None,
    first_line_no: int,
    n_lines: int,
) -> bool:
    """Is this a targeted line-range slice (must stay verbatim) or a full read?

    Hermes always fills `offset=1, limit=2000` on a full read, so the mere
    presence of those args says nothing. A read is targeted only when it starts
    inside the file or when the caller deliberately capped a small window.
    """
    if offset is not None and offset > 1:
        return True
    if first_line_no > 1:
        return True
    if limit is not None and limit < _DEFAULT_LIMIT_FLOOR and n_lines >= limit:
        return True
    return False


def _build_file_outline(text: str, line_nos: list[int] | None = None, max_items: int = 35) -> str:
    """Fast O(N) structural outline (classes/functions with real file line numbers)."""
    items: list[str] = []
    raw_lines = text.split("\n")
    for idx, line in enumerate(raw_lines):
        ln_no = line_nos[idx] if (line_nos and idx < len(line_nos)) else (idx + 1)
        s = line.lstrip()
        if s.startswith(("def ", "async def ", "class ", "interface ", "func ", "fn ", "pub fn ", "export function ")):
            sig = s.split("{")[0].strip()
            if sig.endswith(":"):
                sig = sig[:-1].strip()
            items.append(f"  L{ln_no}: {sig[:90]}")
            if len(items) >= max_items:
                items.append("  ...")
                break
    return "\n".join(items) if items else f"  (total {len(raw_lines)} lines)"


def _build_read_delta(
    prev_text: str,
    cur_text: str,
    cur_ref: str,
    prev_ref: str,
    *,
    cur_prefixes: list[str] | None = None,
    cur_line_nos: list[int] | None = None,
    ctx_lines: int = _READ_DELTA_CONTEXT_LINES,
) -> tuple[str, int]:
    """Build a line-numbered contextual diff view of a modified file.

    `prev_text` / `cur_text` are the UNPREFIXED sources; the original Hermes
    `LINE|` prefixes are re-attached to the emitted lines so the agent can still
    patch by real line number.
    """
    prev_lines = prev_text.split("\n")
    cur_lines = cur_text.split("\n")
    matcher = difflib.SequenceMatcher(None, prev_lines, cur_lines, autojunk=False)
    changed_cur_indices: list[int] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            changed_cur_indices.extend(range(j1, max(j1 + 1, j2)))

    if not changed_cur_indices:
        return cur_text, 0

    total = len(cur_lines)
    intervals: list[tuple[int, int]] = []
    for idx in changed_cur_indices:
        s = max(0, idx - ctx_lines)
        e = min(total, idx + ctx_lines + 1)
        if intervals and s <= intervals[-1][1]:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], e))
        else:
            intervals.append((s, e))

    chunks = [
        f"[tt:file_delta #{cur_ref} vs #{prev_ref} | {total}L total, showing modified hunks +/-{ctx_lines}L]"
    ]
    prev_end = 0
    for s, e in intervals:
        if s > prev_end:
            l_start = cur_line_nos[prev_end] if (cur_line_nos and prev_end < len(cur_line_nos)) else (prev_end + 1)
            l_end = cur_line_nos[s - 1] if (cur_line_nos and s - 1 < len(cur_line_nos)) else s
            chunks.append(f"[... L{l_start}-L{l_end} ({s - prev_end} unchanged lines in #{cur_ref}) ...]")
        for ln_idx in range(s, e):
            prefix = cur_prefixes[ln_idx] if (cur_prefixes and ln_idx < len(cur_prefixes)) else f"{ln_idx + 1}|"
            chunks.append(f"{prefix}{cur_lines[ln_idx]}")
        prev_end = e
    if prev_end < total:
        l_start = cur_line_nos[prev_end] if (cur_line_nos and prev_end < len(cur_line_nos)) else (prev_end + 1)
        l_end = cur_line_nos[total - 1] if (cur_line_nos and total - 1 < len(cur_line_nos)) else total
        chunks.append(f"[... L{l_start}-L{l_end} ({total - prev_end} unchanged lines in #{cur_ref}) ...]")

    delta_str = "\n".join(chunks)
    orig_approx_len = len(cur_text) + (len(cur_lines) * 5 if cur_prefixes else 0)
    saved = orig_approx_len - len(delta_str)
    if saved <= 120:
        return cur_text, 0
    return delta_str, saved


def _handle_read_file_v42(
    result: str,
    session_id: str,
    args: Any,
    min_chars: int,
    t0: float,
    deadline: Any | None = None,
    level: str = "normal",
    toon_enabled: bool = True,
) -> tuple[str, dict]:
    """Stateful read_file handler: numbered `LINE|` prefixes map 1:1 to patch targets."""
    bail_reason = "below_skeleton_min"
    json_envelope = None
    file_body = result
    if result.lstrip().startswith("{"):
        try:
            parsed = fast_json_loads(result)
            if isinstance(parsed, dict) and "content" in parsed and isinstance(parsed["content"], str):
                json_envelope = parsed
                file_body = parsed["content"]
        except Exception:
            pass

    def _pack(s: str) -> str:
        if json_envelope is not None:
            try:
                return _json.dumps(dict(json_envelope, content=s))
            except Exception:
                pass
        return s

    norm_path, offset, limit = _extract_file_args(args)
    digest = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:12]

    # Files > 512 KB skip line-indexing (`remember`), full unwrap, and multi-second AST parsing.
    _READ_FILE_MAX_AST_CHARS = 524_288
    if len(result) > _READ_FILE_MAX_AST_CHARS:
        _lg_ref = _ccr_put(result)
        if _lg_ref:
            _ref_tag = _lg_ref.lstrip("#")
            n_lines_est = file_body.count("\n") + 1
            head_chunk = file_body[:16384].splitlines()[:35]
            tail_chunk = file_body[-16384:].splitlines()[-25:] if n_lines_est > 65 else []
            omitted_l = max(0, n_lines_est - len(head_chunk) - len(tail_chunk))
            marker = (
                f"[tt:file_large #{_ref_tag} path=\"{norm_path or 'file'}\" "
                f"({n_lines_est}L, {len(result):,} chars — exceeds 512KB AST cap, {omitted_l}L omitted) "
                f"-> trimtok_retrieve \"#{_ref_tag}\" or read_file(offset=..., limit=...)]"
            )
            stub = "\n".join(head_chunk + [marker] + tail_chunk)
            final_stub = _pack(stub)
            tb, ta = _tok_pair(result, final_stub)
            if len(final_stub) < len(result) and ta < tb:
                with _SEEN_LOCK:
                    fc = _seen(session_id).setdefault("files", {})
                    ck = norm_path or f"__anon_{digest}"
                    fc[ck] = {
                        "digest": digest, "text": "", "raw_body": "",
                        "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": True,
                    }
                return final_stub, {
                    "gate": "ok",
                    "kind": "file_large_pointer",
                    "digest": _ref_tag,
                    "before_chars": len(result),
                    "after_chars": len(final_stub),
                    "saved_chars": len(result) - len(final_stub),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "ms": (time.perf_counter() - t0) * 1000,
                }

    raw_body, prefixes, line_nos, headers, footers = _unwrap_numbered_lines(file_body)
    clean_text, _ = hygiene(raw_body)
    remember(clean_text, session_id, owner=digest)

    fname = os.path.basename(norm_path).lower() if norm_path else ""
    if (fname in _LOCKFILE_NAMES or fname.endswith(".lock")) and len(result) >= _LOCKFILE_MIN_CHARS:
        _lk_ref = _ccr_put(result)
        if _lk_ref:
            lines = file_body.splitlines()
            head_lines = lines[:8]
            tail_lines = lines[-4:] if len(lines) > 12 else []
            body_preview = "\n".join(head_lines + [f"  [... {len(lines) - len(head_lines) - len(tail_lines)} lines collapsed ...]"] + tail_lines)
            stub = (
                f"[@#{_lk_ref.lstrip('#')}]\n"
                f"[tt:lockfile path=\"{norm_path}\" "
                f"({len(lines)}L, {len(result)} chars) — machine-generated lockfile collapsed -> trimtok_retrieve \"#{_lk_ref.lstrip('#')}\"]\n"
                f"{body_preview}"
            )
            final_stub = _pack(stub)
            tb, ta = _tok_pair(result, final_stub)
            if len(final_stub) < len(result) and ta < tb:
                return final_stub, {
                    "gate": "ok",
                    "kind": "lockfile",
                    "digest": _lk_ref.lstrip("#"),
                    "before_chars": len(result),
                    "after_chars": len(final_stub),
                    "saved_chars": len(result) - len(final_stub),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "fold_saved": len(result) - len(final_stub),
                    "ms": (time.perf_counter() - t0) * 1000,
                }

    first_line_no = line_nos[0] if line_nos else (offset if offset and offset > 0 else 1)
    n_lines = len(line_nos) if line_nos else (raw_body.count("\n") + 1)
    is_slice = _is_targeted_slice(offset, limit, first_line_no, n_lines)
    is_small = len(result) < min_chars

    with _SEEN_LOCK:
        seen = _seen(session_id)
        file_cache: dict[str, dict] = seen.setdefault("files", {})
        slice_tag = f"::L{first_line_no}+{n_lines}" if is_slice else ""
        cache_key = f"{norm_path}{slice_tag}" if norm_path else f"__anon_{digest}"
        prev_entry = file_cache.get(cache_key)

        # Case A: the same file is read again with identical content.
        if (
            prev_entry is not None
            and prev_entry.get("digest") == digest
            and not prev_entry.get("expired", False)
        ):
            # Anti-poisoning: never answer a stub with another stub.
            if prev_entry.get("skeleton_only") or prev_entry.get("stub_hits", 0) >= 1:
                prev_entry["skeleton_only"] = False
                prev_entry["stub_hits"] = 0
                return result, {
                    "gate": "passthrough_reference", "digest": digest,
                    "reason": "anti_poison",
                    "ms": (time.perf_counter() - t0) * 1000,
                }
            prev_entry["reads"] = prev_entry.get("reads", 1) + 1
            prev_entry["stub_hits"] = prev_entry.get("stub_hits", 0) + 1
            _ref = _ccr_put(result)
            _ref_tag = _ref.lstrip("#") if _ref else digest
            outline = _build_file_outline(raw_body, line_nos=line_nos)
            stub = (
                f"[tt:file_unchanged #{_ref_tag} path=\"{norm_path or 'file'}\" "
                f"({len(result)} chars, {n_lines}L) — identical to prior read in active context]\n"
                f"Outline (read_file offset/limit for exact lines):\n"
                f"{outline}"
            )
            final_stub = _pack(stub)
            tb, ta = _tok_pair(result, final_stub)
            if len(final_stub) < len(result) and ta < tb:
                return final_stub, {
                    "gate": "ok",
                    "kind": "file_cache_hit",
                    "digest": _ref_tag,
                    "before_chars": len(result),
                    "after_chars": len(final_stub),
                    "saved_chars": len(result) - len(final_stub),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "fold_saved": len(result) - len(final_stub),
                    "ms": (time.perf_counter() - t0) * 1000,
                }
            # Minimal pointer fallback: outline overhead can exceed savings on small files.
            minimal_stub = _pack(
                f"[tt:file_unchanged #{_ref_tag} path=\"{norm_path or 'file'}\" "
                f"({len(result)} chars, {n_lines}L)]"
            )
            tb2, ta2 = _tok_pair(result, minimal_stub)
            if len(minimal_stub) < len(result) and ta2 < tb2:
                return minimal_stub, {
                    "gate": "ok",
                    "kind": "file_cache_hit",
                    "digest": _ref_tag,
                    "before_chars": len(result),
                    "after_chars": len(minimal_stub),
                    "saved_chars": len(result) - len(minimal_stub),
                    "est_tokens_before": tb2,
                    "est_tokens_after": ta2,
                    "fold_saved": len(result) - len(minimal_stub),
                    "ms": (time.perf_counter() - t0) * 1000,
                }

        # Rule 0: cold targeted slices or small files pass through verbatim on first read.
        if is_small or is_slice:
            if len(file_cache) >= _MAX_FILE_CACHE:
                for _old_key in list(file_cache.keys())[: len(file_cache) - _MAX_FILE_CACHE + 1]:
                    file_cache.pop(_old_key, None)
            file_cache[cache_key] = {
                "digest": digest, "text": result, "raw_body": raw_body,
                "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": False,
            }
            try:
                _ccr_put(result)
            except Exception:
                pass
            return result, {
                "gate": "passthrough_reference", "digest": digest,
                "reason": "small" if is_small else "targeted_slice",
                "ms": (time.perf_counter() - t0) * 1000,
            }

        # Case B: the file was modified since the last read -> contextual delta.
        if norm_path and prev_entry is not None and prev_entry.get("digest") != digest:
            prev_raw = prev_entry.get("raw_body") or ""
            prev_full = prev_entry.get("text", prev_raw)
            prev_digest = prev_entry.get("digest", "")
            # SequenceMatcher is O(n*m) on lines -- skip the delta for big files.
            if prev_raw and n_lines <= 1500:
                # #prev_ref ships in the header, so store the body now.
                prev_ref = prev_digest
                try:
                    stored = _ccr_put(prev_full)
                    if stored:
                        prev_ref = stored.lstrip("#")
                except Exception:
                    pass
                delta_view, _ = _build_read_delta(
                    prev_raw, raw_body, digest, prev_ref,
                    cur_prefixes=prefixes, cur_line_nos=line_nos,
                )
                d_packed = _pack(delta_view)
                d_saved = len(result) - len(d_packed)
                file_cache[cache_key] = {
                    "digest": digest, "text": result, "raw_body": raw_body,
                    "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": False,
                }
                if d_saved > 120:
                    tb, ta = _tok_pair(result, d_packed)
                    if ta < tb:
                        return d_packed, {
                            "gate": "ok",
                            "kind": "file_delta",
                            "digest": digest,
                            "before_chars": len(result),
                            "after_chars": len(d_packed),
                            "saved_chars": d_saved,
                            "est_tokens_before": tb,
                            "est_tokens_after": ta,
                            "fold_saved": d_saved,
                            "ms": (time.perf_counter() - t0) * 1000,
                        }

        # Record the state of this read (first read or a read we did not fold).
        if len(file_cache) >= _MAX_FILE_CACHE:
            for _old_key in list(file_cache.keys())[: len(file_cache) - _MAX_FILE_CACHE + 1]:
                file_cache.pop(_old_key, None)
        file_cache[cache_key] = {
            "digest": digest, "text": result, "raw_body": raw_body,
            "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": False,
        }

        # Case C: cold large file -> AST skeleton. Fail open on a spent budget.
        budget_left = True
        if deadline is not None:
            try:
                deadline.check()
            except Exception:
                budget_left = False
                bail_reason = "skeleton_budget"
        _ext = (norm_path or "").rsplit(".", 1)[-1].lower() if "." in (norm_path or "") else ""
        if _ext in _TEXT_STRUCT_EXTS:
            min_skel = _NON_CODE_MIN_CHARS
        elif _ext in _CODE_EXTS:
            min_skel = _CODE_SKELETON_MIN_CHARS
        else:
            min_skel = _COLD_READ_SKELETON_MIN_CHARS
        if budget_left and (len(result) >= min_skel or len(raw_body) >= min_skel):
            # Store the body before the marker ships, else it is a dead pointer.
            _sk_ref = _ccr_put(result)
            if not _sk_ref:
                return result, {
                    "gate": "passthrough_reference", "digest": digest,
                    "reason": "ccr_unavailable",
                    "ms": (time.perf_counter() - t0) * 1000,
                }
            # For 4KB-12KB band, protect single-turn comprehension by keeping helpers <=15L
            _is_mid_band = len(raw_body) < _COLD_READ_SKELETON_MIN_CHARS
            skel_body_lines = 15 if _is_mid_band else 8
            try:
                from .policy import fold_min_lines as _fold_min
                _policy_min = _fold_min(level)
                skel_body_lines = (
                    max(15, _policy_min)
                    if (_is_mid_band and level != "aggressive")
                    else _policy_min
                )
            except Exception:
                pass
            focus_lines = None
            if norm_path:
                with _SEEN_LOCK:
                    h_dict = _seen(session_id).get("hotspots", {})
                    if norm_path in h_dict:
                        focus_lines = h_dict[norm_path]
                    else:
                        for hp, lns in h_dict.items():
                            if (
                                norm_path.endswith(hp)
                                or hp.endswith(norm_path)
                                or norm_path.endswith(os.path.normpath(hp))
                            ):
                                focus_lines = lns
                                break
            sk_body, sk_saved, fn_count = smart_skeletonize_code(
                raw_body, ref=f"#{_sk_ref.lstrip('#')}", line_prefixes=prefixes, line_nos=line_nos,
                min_body_lines=skel_body_lines,
                focus_lines=focus_lines,
                deadline=deadline,
            )
            if focus_lines and not (sk_saved > 200 and fn_count > 0):
                # A hotspot range that spans most of the file preserves every body
                # it touches, so the focused skeleton saves nothing. A plain
                # skeleton is strictly better than shipping the file verbatim.
                sk_body, sk_saved, fn_count = smart_skeletonize_code(
                    raw_body, ref=f"#{_sk_ref.lstrip('#')}", line_prefixes=prefixes,
                    line_nos=line_nos, min_body_lines=skel_body_lines,
                    deadline=deadline,
                )
            sk_kind = "file_skeleton"
            _ext = (norm_path or "").rsplit(".", 1)[-1].lower() if "." in (norm_path or "") else ""
            if not (sk_saved > 200 and fn_count > 0):
                try:
                    from .ts_skeleton import skeletonize_code_full
                    sk_cand, sk_cand_saved, sk_cand_count = skeletonize_code_full(
                        raw_body, filename=norm_path, ref=f"#{_sk_ref.lstrip('#')}",
                        line_prefixes=prefixes, line_nos=line_nos,
                        min_body_lines=skel_body_lines,
                        focus_lines=focus_lines,
                        deadline=deadline,
                    )
                    if sk_cand_saved > 200 and sk_cand_count > 0:
                        sk_body = sk_cand
                        sk_saved = sk_cand_saved
                        fn_count = sk_cand_count
                except TimeoutError:
                    raise
                except Exception:
                    pass
            if not (sk_saved > 200 and fn_count > 0) and _ext in _TEXT_STRUCT_EXTS:
                # Non-Python: the AST lane has nothing to say, so fold prose.
                sk_body, sk_saved = fold_text_structure(
                    raw_body, ref=f"#{_sk_ref.lstrip('#')}", line_prefixes=prefixes, line_nos=line_nos,
                )
                fn_count = 1 if sk_saved > 200 else 0
                sk_kind = "file_structure"
            if sk_saved > 200 and fn_count > 0:
                rebuilt = "\n".join(headers + [sk_body] + footers) if (headers or footers) else sk_body
                actual_saved = len(result) - len(rebuilt)
                # The header counts folded lines so the reader knows it is incomplete.
                sk_lines_hidden = max(0, len(raw_body.split("\n")) - len(sk_body.split("\n")))
                head = adaptive_tool_head(max(actual_saved, sk_saved), digest, len(result),
                                          hidden_lines=sk_lines_hidden, hidden_kind="folded",
                                          is_lossless_only=False)
                candidate = _pack(f"{head}\n{rebuilt}" if head else rebuilt)
                tb, ta = _tok_pair(result, candidate)
                if len(candidate) < len(result) and ta < tb:
                    file_cache[cache_key]["skeleton_only"] = True
                    return candidate, {
                        "gate": "ok",
                        "kind": sk_kind,
                        "digest": digest,
                        "before_chars": len(result),
                        "after_chars": len(candidate),
                        "saved_chars": len(result) - len(candidate),
                        "est_tokens_before": tb,
                        "est_tokens_after": ta,
                        "skeleton_saved": len(result) - len(candidate),
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
            else:
                bail_reason = "skeleton_no_gain"

    # JSON: TOON for arrays, minify for objects, both round-trip verified.
    if _ext in ("json",) or (raw_body.lstrip()[:1] in "{[" and _ext in ("json", "jsonl", "")):
        _jbody = raw_body.strip()
        if len(_jbody) >= 512:
            _jcand, _jkind = None, ""
            if toon_enabled:
                try:
                    from .toon_codec import fold_json_to_toon as _fold_toon
                    _t = _fold_toon(_jbody)
                    if _t != _jbody and len(_t) < len(_jbody):
                        _jcand, _jkind = _t, "file_toon"
                except Exception:
                    pass
            if _jcand is None:
                try:
                    from .json_envelope import fold_envelope_array as _fold_env
                    _e = _fold_env(_jbody)
                    if _e is not None and len(_e[0]) < len(_jbody):
                        _jcand, _jkind = _e[0], "file_envelope"
                except Exception:
                    pass
            if _jcand is None:
                try:
                    _m, _msaved = minify_json(_jbody)
                    if _msaved >= 40 and len(_m) < len(_jbody):
                        _jcand, _jkind = _m, "file_json_min"
                except Exception:
                    pass
            if _jcand is not None:
                _jout = _jcand
                # Output is not byte-identical: ship a #ref or stay verbatim.
                _jref = _ccr_put(result)
                if not _jref:
                    _jcand = None
                else:
                    _jhead = adaptive_tool_head(
                        len(result) - len(_jout), _jref.lstrip("#"), len(result),
                        is_lossless_only=False,
                    )
                    _jcand_full = _pack(f"{_jhead}\n{_jout}" if _jhead else _jout)
                    _tb, _ta = _tok_pair(result, _jcand_full)
                    if len(_jcand_full) < len(result) and _ta < _tb:
                        with _SEEN_LOCK:
                            fc_j = _seen(session_id).setdefault("files", {})
                            if cache_key in fc_j:
                                fc_j[cache_key]["skeleton_only"] = True
                        return _jcand_full, {
                            "gate": "ok",
                            "kind": _jkind,
                            "digest": _jref.lstrip("#"),
                            "before_chars": len(result),
                            "after_chars": len(_jcand_full),
                            "saved_chars": len(result) - len(_jcand_full),
                            "est_tokens_before": _tb,
                            "est_tokens_after": _ta,
                            "toon_saved": len(result) - len(_jcand_full) if _jkind in ("file_toon", "file_envelope") else 0,
                            "toon_used": _jkind in ("file_toon", "file_envelope"),
                            "toon_kind": _jkind,
                            "minify_saved": len(result) - len(_jcand_full) if _jkind == "file_json_min" else 0,
                            "ms": (time.perf_counter() - t0) * 1000,
                        }

    # Cold first read of a file under _COLD_READ_SKELETON_MIN_CHARS:
    # If not a targeted slice, try safe cosmetic cleanup (clean license/banners)
    if not _is_targeted_slice(offset, limit, first_line_no, n_lines):
        _min_res, _min_stats = minify_lossless(result)
        if _min_stats.get("saved_chars", 0) >= 40 and len(_min_res) < len(result) and not has_marker_head(result):
            tb, ta = _tok_pair(result, _min_res)
            if ta < tb:
                return _min_res, {
                    "gate": "ok",
                    "kind": "file_clean",
                    "digest": digest,
                    "before_chars": len(result),
                    "after_chars": len(_min_res),
                    "saved_chars": len(result) - len(_min_res),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "ms": (time.perf_counter() - t0) * 1000,
                }

    return result, {
        "gate": "passthrough_reference", "digest": digest,
        "reason": bail_reason,
        "ms": (time.perf_counter() - t0) * 1000,
    }


def micro_minify_tool(result: str, session_id: str, t0: float) -> tuple[str, dict]:
    """Zero-risk fast lane for 512..2047 char tool outputs (Tier 0 headerless).

    Deliberately avoids estimate_tokens(): that is a real BPE pass (~0.19 ms per
    1.6 KB) and this lane's whole point is to be near-free on every tool result
    (plan target p95 < 0.25 ms). hygiene/minify_json only remove characters, so a
    char-based estimate is both safe and honest here.
    """
    digest = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:12]
    # Diff context lines carry a leading space; hygiene would strip it.
    if "diff --git" in result[:512] or "\n@@ -" in result[:512]:
        text, h_saved = result, 0
    else:
        text, h_saved = hygiene(result)
    t_saved = 0
    s_strip = text.strip()
    if s_strip.startswith(("{", "[")) and s_strip.endswith(("}", "]")):
        try:
            cand = fold_json_to_toon(text)
            if cand != text and len(cand) < len(text):
                t_saved = len(text) - len(cand)
                text = cand
        except Exception:
            pass
    if t_saved == 0:
        text, m_saved = minify_json(text)
    else:
        m_saved = 0
    total_saved = len(result) - len(text)
    if total_saved >= 4 and len(text) < len(result):
        remember(text, session_id, owner=digest)
        return text, {
            "gate": "ok",
            "digest": digest,
            "kind": "json_toon" if t_saved > 0 else "micro_min",
            "lossless_tier0": True,  # nothing semantic was removed -> no CCR write needed
            "before_chars": len(result),
            "after_chars": len(text),
            "saved_chars": total_saved,
            "est_tokens_before": len(result) // 4,
            "est_tokens_after": len(text) // 4,
            "hygiene_saved": h_saved,
            "minify_saved": m_saved,
            "toon_saved": t_saved,
            "toon_used": t_saved > 0,
            "ms": (time.perf_counter() - t0) * 1000,
        }
    return result, {"gate": "passthrough_small", "reason": "micro_no_gain",
                     "ms": (time.perf_counter() - t0) * 1000}


def _terminal_envelope(text: str) -> tuple[str, dict] | None:
    """Split {"output": str, "exit_code": N, ...} into (inner_text, envelope).

    The host hands terminal results over as a JSON envelope, so without this the
    JSON lane minifies one long line and the terminal lane never runs.
    """
    if not text or len(text) < 512:
        return None
    head = text.lstrip()
    if not head.startswith("{"):
        return None
    try:
        obj = _json.loads(head)
    except Exception:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("output"), str):
        return None
    if "exit_code" not in obj and "error" not in obj:
        return None
    return obj["output"], obj


def record_hotspots(session_id: str, text: str, exit_code: int = 0) -> None:
    """Capture failing traceback file:line coordinates into the session hotspot buffer."""
    try:
        from .signals import extract_traceback_hotspots, is_important
    except ImportError:
        from signals import extract_traceback_hotspots, is_important  # type: ignore
    try:
        if not text or not isinstance(text, str):
            return
        if exit_code != 0 or any(is_important(ln) for ln in text.splitlines()[:50]):
            spots = extract_traceback_hotspots(text)
            if spots:
                with _SEEN_LOCK:
                    h_dict = _seen(session_id).setdefault("hotspots", {})
                    for p, lns in spots.items():
                        h_dict[p] = lns
                    while len(h_dict) > 10:
                        h_dict.pop(next(iter(h_dict)), None)
    except Exception:
        pass


def compress_tool_result(
    tool_name: str,
    result: str,
    *,
    args: Any = None,
    session_id: str = "",
    min_chars: int = 2048,
    toon_enabled: bool = True,
    deadline: Any | None = None,
    pressure: float = 0.0,
    level: str = "",
    policy_enabled: bool = True,
    delta_enabled: bool = False,
    delta_threshold: float = 0.65,
    max_lines: int = 120,
) -> tuple[str, dict]:
    """Full v2+v4 pipeline on one tool result (scoped search + TOON + AST code skeletonizer). Never raises."""
    t0 = time.perf_counter()
    try:
        if not isinstance(result, str):
            return result, {"gate": "passthrough_non_str", "ms": 0.0}
        if has_marker_head(result):
            return result, {"gate": "passthrough_sentinel", "reason": "sentinel", "ms": 0.0}
        # Keep the body: invalidate/mark mutated files BEFORE policy short-circuit
        # so write/edit calls always reset cached stub state.
        if tool_name in _MUTATING_TOOLS:
            try:
                mut_path, _, _ = _extract_file_args(args)
                if mut_path:
                    with _SEEN_LOCK:
                        f_entry = _seen(session_id or "default").setdefault("files", {}).get(mut_path)
                        if isinstance(f_entry, dict):
                            f_entry["mutated"] = True
                            f_entry["stub_hits"] = 0
            except Exception:
                pass
        # Secrets and edit payloads stay byte-exact at any size.
        if policy_enabled:
            try:
                from .policy import classify as _classify_policy
                _path = ""
                try:
                    _p, _, _ = _extract_file_args(args)
                    _path = _p or ""
                except Exception:
                    pass
                _pol = _classify_policy(result, tool=tool_name, path=_path,
                                        pressure=pressure, toon_ok=toon_enabled)
                if not _pol.compress:
                    return result, {"gate": "passthrough_policy", "reason": _pol.reason,
                                    "policy": _pol.reason, "ms": 0.0}
                if level not in ("", "normal"):
                    _pol = type(_pol)(verbatim=False, level=level, toon_ok=_pol.toon_ok)
                level = level or _pol.level
                if not _pol.toon_ok:
                    toon_enabled = False
            except Exception:
                pass
        if tool_name in _READ_FILE_TOOLS:
            return _handle_read_file_v42(result, session_id, args, min_chars, t0, deadline, level, toon_enabled)
        # Unwrap the {"output": ...} envelope so the terminal lane sees the text.
        if tool_name == "terminal":
            env = _terminal_envelope(result)
            inner_text = result
            envelope = None
            _code = 0
            if env is not None:
                inner_text, envelope = env
                try:
                    _code = int(envelope.get("exit_code") or 0)
                except (TypeError, ValueError):
                    _code = 0
            elif result.lstrip().startswith("{"):
                try:
                    _parsed = _json.loads(result)
                    if isinstance(_parsed, dict) and isinstance(_parsed.get("output"), str):
                        inner_text = _parsed["output"]
                        _code = int(_parsed.get("exit_code") or 0)
                except Exception:
                    pass

            record_hotspots(session_id, inner_text, _code)

            if env is not None and envelope is not None:
                if has_marker_head(inner_text):
                    return result, {"gate": "passthrough_sentinel", "reason": "sentinel", "ms": 0.0}
                command = ""
                if isinstance(args, dict):
                    command = str(args.get("command") or args.get("cmd") or "")
                try:
                    from .core import compress_terminal
                    new_inner, inner_stats = compress_terminal(
                        command, inner_text, min_chars=min_chars, max_lines=max_lines,
                        session_id=session_id, delta_enabled=delta_enabled,
                        delta_threshold=delta_threshold, deadline=deadline,
                        level=level, pressure=pressure, exit_code=_code,
                    )
                except Exception:
                    new_inner, inner_stats = inner_text, {"gate": "error"}
                if inner_stats.get("gate") == "ok" and len(new_inner) < len(inner_text):
                    packed = _json.dumps({**envelope, "output": new_inner}, ensure_ascii=False)
                    if len(packed) < len(result):
                        return (
                            packed,
                            {
                                **inner_stats,
                                "before_chars": len(result),
                                "after_chars": len(packed),
                                "saved_chars": len(result) - len(packed),
                                "kind": inner_stats.get("kind", "terminal_envelope"),
                            },
                        )
                # Do not fall through to generic JSON minification when the
                # terminal pipeline already decided passthrough or reverted.
                return result, {
                    **inner_stats,
                    "before_chars": len(result),
                    "after_chars": len(result),
                    "saved_chars": 0,
                    "kind": inner_stats.get("kind", "terminal_envelope"),
                }
        lane = lanes.web_intake(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.web_search_fold(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.skill_cache(tool_name, args, result, session_id, min_chars, t0)
        if lane is not None:
            return lane
        lane = lanes.skills_list_cache(tool_name, args, result, session_id, t0)
        if lane is not None:
            return lane
        lane = lanes.skills_list_index(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.search_files_prefix(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.session_search_fold(tool_name, result, min_chars, t0)
        if lane is not None:
            return lane
        if len(result) < min_chars:
            if len(result) >= _MICRO_MIN_CHARS:
                return micro_minify_tool(result, session_id, t0)
            return result, {"gate": "passthrough_small", "reason": "below_min_chars", "ms": 0.0}
        _rh = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:12]
        # Store the original in CCR so retrieve(hash="#digest") resolves.
        try:
            _ccr_put(result)
        except Exception:
            pass
        seen_state = _seen(session_id or "default")
        failed_hashes = seen_state.setdefault("failed_raw", set())
        # Only a previously reverted hash without a span may be skipped.
        if _rh in failed_hashes and not any(h == _rh for h, _ in seen_state["spans"]):
            return result, {"gate": "passthrough_repeat", "ms": 0.0}
        if deadline is not None:
            deadline.check()
        text, h_saved = hygiene(result)
        text, v_saved = normalize_volatile(text)
        text, m_saved = minify_json(text)
        grouped, ss_saved = group_search_hits(text, owner=_rh, deadline=deadline)
        t_saved = 0
        toon_used = False
        toon_kind = ""
        f_saved = 0
        i_saved = 0
        dt_saved = 0
        if ss_saved > 0:
            folded = grouped
        else:
            folded, _, f_saved = fold_spans(text, session_id, owner=_rh, deadline=deadline)
        if ss_saved == 0 and f_saved == 0:
            folded, i_saved = _fold_intra_repeats(folded, deadline)
        if ss_saved == 0 and i_saved == 0:
            folded, dt_saved = _fold_intra_templates(folded, owner=_rh, deadline=deadline)
        
        ht_saved = 0
        ht_head = ht_tail = ht_omitted = 0
        sk_saved = 0
        sk_lines_hidden = 0
        if ss_saved == 0 and f_saved == 0 and i_saved == 0 and dt_saved == 0:
            # AST Code Skeletonizer check
            if len(folded) >= 2048 and (tool_name in ("view_file", "cat", "get_file") or "\ndef " in folded or "\nclass " in folded or "\nfunction " in folded or "\nfunc " in folded or "\nfn " in folded or "\npublic class " in folded):
                try:
                    sk_cand = None
                    try:
                        from .ts_skeleton import skeletonize_code_multilang
                        sk_cand = skeletonize_code_multilang(folded)
                    except Exception:
                        pass
                    if sk_cand is None or len(sk_cand) >= len(folded):
                        try:
                            sk_cand = skeletonize_code(folded)
                        except Exception:
                            sk_cand = folded
                    if sk_cand is not None and len(sk_cand) < len(folded):
                        sk_lines_hidden = max(0, len(folded.split("\n")) - len(sk_cand.split("\n")))
                        sk_saved = len(folded) - len(sk_cand)
                        folded = sk_cand
                except Exception:
                    pass

            # HEAD_TAIL check if not skeletonized
            if sk_saved == 0:
                stubbed, ht_saved = _fold_headtail(folded)
                if ht_saved > 0:
                    folded = stubbed
                    ht_lines = folded.split("\n")
                    ht_head = min(_HT_HEAD_LINES, len(ht_lines))
                    ht_tail = min(_HT_TAIL_LINES, max(0, len(ht_lines) - ht_head - 1))
                    ht_omitted = max(0, len(text.split("\n")) - ht_head - ht_tail)

        remember(text, session_id, owner=_rh)
        if toon_enabled:
            _legend = _toon_legend(session_id)
            try:
                # Merged-schema JSON arrays: unify all schemas into one TOON table.
                _merged = _try_merged_toon(folded)
                if _merged is not None and len(_merged) < len(folded):
                    _cand = _legend + "\n" + _merged if "[tt:legend]" not in _merged else _merged
                    if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                        t_saved = len(folded) - len(_cand)
                        folded = _cand
                        toon_used = True
                        toon_kind = "json_toon_merged"
            except Exception:
                pass
            if not toon_used:
                try:
                    # Mixed-schema JSON arrays: bucket by schema, tag rows, fold each.
                    _mixed = _try_mixed_schema_toon(folded)
                    if _mixed is not None and len(_mixed) < len(folded):
                        _cand = _legend + "\n" + _mixed if "[tt:legend]" not in _mixed else _mixed
                        if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                            t_saved = len(folded) - len(_cand)
                            folded = _cand
                            toon_used = True
                            toon_kind = "json_toon_buckets"
                except Exception:
                    pass
            if not toon_used:
                try:
                    _cand = fold_json_to_toon(folded)
                    if _cand != folded:
                        _cand = _legend + "\n" + _cand
                        if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                            t_saved = len(folded) - len(_cand)
                            folded = _cand
                            toon_used = True
                            toon_kind = "json_toon"
                except Exception:
                    pass
            if not toon_used:
                # Wrapper objects: {"output": <terminal text>} and
                # {"items": [{...}]} that a flat TOON table cannot reach.
                # Search/session wrappers have structured row arrays that should
                # become TOON tables before single-string terminal fallback runs.
                try:
                    from .json_envelope import fold_envelope_array, fold_envelope_text
                    if tool_name in ("web_search", "session_search"):
                        _env = fold_envelope_array(folded)
                        if _env is None:
                            _env = fold_envelope_text(folded, _compress_envelope_inner)
                    elif tool_name == "web_extract":
                        _env = fold_envelope_array(folded)
                    else:
                        _env = fold_envelope_text(folded, _compress_envelope_inner)
                        if _env is None:
                            _env = fold_envelope_array(folded)
                    if _env is not None:
                        _cand, _env_meta = _env
                        if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                            t_saved = len(folded) - len(_cand)
                            folded = _cand
                            toon_used = True
                            toon_kind = "json_envelope"
                except Exception:
                    pass
        if len(folded) >= len(result):
            failed_hashes.add(_rh)
            return result, {
                "gate": "reverted_gate", "before_chars": len(result),
                "digest": _rh, "reason": "no_gain_fold",
                "ms": (time.perf_counter() - t0) * 1000,
            }
        digest = _rh
        is_lossless_only = (
            v_saved == 0 and ss_saved == 0 and f_saved == 0 and i_saved == 0
            and dt_saved == 0 and ht_saved == 0 and sk_saved == 0 and not toon_used
        )
        if ht_saved > 0:
            head = headtail_head(ht_head, ht_tail, ht_omitted, digest)
        else:
            head = adaptive_tool_head(
                len(result) - len(folded), digest, len(result),
                is_lossless_only=is_lossless_only,
                hidden_lines=sk_lines_hidden, hidden_kind="folded",
            )
        new_result = f"{head}\n{folded}" if head else folded
        tok_before = estimate_tokens(result)
        tok_after = estimate_tokens(new_result)
        if len(new_result) >= len(result) or tok_after >= tok_before:
            # Header costs more than it saves: try the nano header first.
            if not is_lossless_only and ht_saved == 0:
                nano_head = adaptive_tool_head(
                    len(result) - len(folded), digest, len(result), force_tier=1,
                    hidden_lines=sk_lines_hidden, hidden_kind="folded",
                )
                nano_cand = f"{nano_head}\n{folded}" if nano_head else folded
                nano_tok = estimate_tokens(nano_cand)
                if len(nano_cand) < len(result) and nano_tok < tok_before:
                    new_result, tok_after = nano_cand, nano_tok
            if len(new_result) >= len(result) or tok_after >= tok_before:
                failed_hashes.add(_rh)
                return result, {
                    "gate": "reverted_gate", "before_chars": len(result),
                    "digest": _rh, "reason": "header_cost",
                    "ms": (time.perf_counter() - t0) * 1000,
                }
        _stage_saved = {
            "skeleton": sk_saved, "search": ss_saved, "fold": f_saved,
            "template": dt_saved, "toon": t_saved, "intra": i_saved,
            "headtail": ht_saved, "minify": m_saved, "hygiene": h_saved,
            "volatile": v_saved,
        }
        _top = max(_stage_saved, key=lambda k: _stage_saved[k])
        return new_result, {
            "gate": "ok", "digest": digest,
            # Name the winning stage: an unnamed kind made this lane (24% of all
            # tokens) unattributable in telemetry, readable only from 9 counters.
            "kind": f"tool_{_top}" if _stage_saved[_top] > 0 else "tool_shave",
            "lossless_tier0": bool(is_lossless_only and not head),
            "before_chars": len(result), "after_chars": len(new_result),
            "saved_chars": len(result) - len(new_result),
            "est_tokens_before": tok_before,
            "est_tokens_after": tok_after,
            "hygiene_saved": h_saved, "volatile_saved": v_saved,
            "minify_saved": m_saved, "toon_saved": t_saved,
            "toon_used": toon_used,
            "toon_kind": toon_kind if toon_used else "",
            "fold_saved": f_saved, "intra_saved": i_saved,
            "intra_template_saved": dt_saved,
            "search_saved": ss_saved,
            "headtail_saved": ht_saved,
            "skeleton_saved": sk_saved,
            "ms": (time.perf_counter() - t0) * 1000,
        }
    except TimeoutError:
        return result, {"gate": "passthrough_timeout", "reason": "deadline",
                        "ms": (time.perf_counter() - t0) * 1000}
    except Exception as _e:
        # Surface the cause: a swallowed error here disables all compression.
        return result, {"gate": "passthrough_exception",
                        "error": f"{type(_e).__name__}: {_e}"[:300],
                        "ms": (time.perf_counter() - t0) * 1000}
