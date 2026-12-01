"""trimtok core: deterministic terminal-output compression. Never raises."""

from __future__ import annotations

import hashlib
import pathlib
import re
import threading
import time
from collections import OrderedDict
from functools import lru_cache
from typing import Any

# rapidfuzz is a declared dependency; difflib fallback.
try:
    from rapidfuzz.distance import Levenshtein as _Levenshtein
    _FUZZY_AVAILABLE = True
except Exception:
    _Levenshtein = None
    _FUZZY_AVAILABLE = False


def _resolve_version() -> str:
    pyproject = pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml"
    if pyproject.is_file():
        m = re.search(
            r'^version\s*=\s*["\']([^"\']+)["\']',
            pyproject.read_text(encoding="utf-8", errors="ignore"),
            re.M,
        )
        if m:
            return m.group(1).strip()
    try:
        from importlib.metadata import version as _pkg_version
        return _pkg_version("trimtok")
    except Exception:
        return "0.0.0"


VERSION = _resolve_version()

# Dead-Range incompressibility cache: skip heavy transforms on repeated reverts
_DEAD_RANGES: OrderedDict[str, dict] = OrderedDict()
_MAX_DEAD_RANGES = 256
_dead_lock = threading.Lock()


def _record_dead_range(key: str, stats: dict) -> None:
    with _dead_lock:
        if len(_DEAD_RANGES) >= _MAX_DEAD_RANGES:
            _DEAD_RANGES.popitem(last=False)
        _DEAD_RANGES[key] = dict(stats)


def _get_dead_range(key: str) -> dict | None:
    with _dead_lock:
        res = _DEAD_RANGES.get(key)
        if res is not None:
            _DEAD_RANGES.move_to_end(key)
            return dict(res)
        return None

try:
    from . import delta_engine
    from .signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_FOLD as LEGEND,
        SENTINEL_RE,
        has_marker_head,
        SLOT_RE as _SLOT_RE,
        Deadline,
        estimate_tokens,
        fast_json_loads,
        is_exempt,
        is_important,
        _VALUE_LINE_RE,
        strip_ansi,
        adaptive_terminal_head,
        score_anchor_preservation,
    )
    from .pruners import prune_traceback, prune_unified_diff, collapse_success_output, prune_test_runner, group_search_hits
    from .ccr import put as _ccr_put
except (ImportError, ValueError):
    from trimtok import delta_engine
    from trimtok.signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_FOLD as LEGEND,
        SENTINEL_RE,
        has_marker_head,
        SLOT_RE as _SLOT_RE,
        Deadline,
        estimate_tokens,
        fast_json_loads,
        is_exempt,
        is_important,
        _VALUE_LINE_RE,
        strip_ansi,
        adaptive_terminal_head,
        score_anchor_preservation,
    )
    from trimtok.pruners import prune_traceback, prune_unified_diff, collapse_success_output, prune_test_runner, group_search_hits
    from trimtok.ccr import put as _ccr_put

try:
    from .filters import try_command_filter
except Exception:
    try:
        from trimtok.filters import try_command_filter
    except Exception:
        def try_command_filter(c, o):  # type: ignore
            return None

_TS_PREFIX_RE = re.compile(
    r"^\[?\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?\]?\s*"
)
_PID_PREFIX_RE = re.compile(r"^\[\d+\]\s*|^pid[=:]\s*\d+\s*", re.I)
_PROGRESS_RE = re.compile(
    r"^\s*(?:[⠁⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◓◑◒]|[-/\\|]\s*(?:$|\d+%)|(?:\d{1,3}%|\[\s*\d+/\d+\]))"
)
_NOISE_LINE_RE = re.compile(
    r"(?i)^\s*(?:npm notice\b|[^\n]{0,200}\bdeprecated\b|"
    r"[^\n]{0,120}\baudit\b[^\n]{0,80}\bvulnerabilities?\s*\([^\n]{0,80}\)|"
    r"[^\n]{0,120}\bup to date\b|[^\n]{0,120}\balready (?:satisfied|installed)\b|"
    r"Collecting\s+|Downloading\s+|Using cached\s+)"
)
_HEAD_KEEP = 2
_TAIL_KEEP = 2


@lru_cache(maxsize=8192)
def _normalize_line(line: str) -> str:
    line = _TS_PREFIX_RE.sub("", line)
    line = _PID_PREFIX_RE.sub("", line)
    return line.strip()


@lru_cache(maxsize=8192)
def _template_key(line: str) -> str:
    """Template key with volatile slots normalized; '' = not groupable."""
    norm = _normalize_line(line)
    if len(norm) < 20:
        return ""
    # Distinct port/config values must not share a template key.
    if _VALUE_LINE_RE.search(line or ""):
        return ""
    key = _SLOT_RE.sub("{}", norm)
    if len(key) < 20:
        return ""
    return key


def _fold_templates(
    flagged: list[tuple[str, bool]],
    deadline: Any | None = None,
) -> tuple[list[tuple[str, bool]], int, int]:
    """Fold scattered same-template runs, keeping the first of each group."""
    groups: dict[str, list[int]] = {}
    for idx, (line, important) in enumerate(flagged):
        if deadline is not None and (idx & 511) == 0:
            deadline.check()
        if important or is_exempt(line):
            continue
        key = _template_key(line)
        if key:
            groups.setdefault(key, []).append(idx)
    big = {k: v for k, v in groups.items() if len(v) >= 3}
    if not big:
        return flagged, 0, 0
    first_of = {}
    for key, members in big.items():
        first_of[members[0]] = (key, len(members))
    in_big = set()
    for members in big.values():
        in_big.update(members[1:])
    out: list[tuple[str, bool]] = []
    hidden = 0
    for idx, (line, important) in enumerate(flagged):
        if idx in in_big:
            hidden += 1
            continue
        out.append((line, important))
        if idx in first_of:
            _, count = first_of[idx]
            out.append((f"[template ×{count - 1}]", False))
    return out, hidden, len(big)


_SESSION_ID_RE = re.compile(r"\[local-[0-9a-f]{16,}\]", re.I)


@lru_cache(maxsize=8192)
def _fault_sig(line: str) -> str:
    """Fault-line identity, ignoring only timestamps and session ids.

    Digits stay in: stripping them merged `attempt 2/3` with `attempt 3/3`.
    """
    key = _SESSION_ID_RE.sub("[SESSION]", _normalize_line(line))
    return key if len(key) >= 20 else ""


def _fold_fault_sigs(
    flagged: list[tuple[str, bool]],
    deadline: Any | None = None,
    min_group: int = 3,
) -> tuple[list[tuple[str, bool]], int]:
    """Fold fault lines that repeat with only timestamp/session id changed.

    `_fold_templates` skips important lines, so a looped traceback kept every
    copy. First and last stay inline, the middle becomes `[template xN]`.
    """
    groups: dict[str, list[int]] = {}
    for idx, (line, important) in enumerate(flagged):
        if deadline is not None and (idx & 511) == 0:
            deadline.check()
        if not important or not line.strip():
            continue
        key = _fault_sig(line)
        if key:
            groups.setdefault(key, []).append(idx)
    big = {k: v for k, v in groups.items() if len(v) >= min_group}
    if not big:
        return flagged, 0
    hide: set[int] = set()
    marker_at: dict[int, int] = {}
    for members in big.values():
        hide.update(members[1:-1])
        marker_at[members[-1]] = len(members) - 2
    out: list[tuple[str, bool]] = []
    hidden = 0
    for idx, item in enumerate(flagged):
        if idx in hide:
            hidden += 1
            continue
        out.append(item)
        if idx in marker_at:
            out.append((f"[template ×{marker_at[idx]}]", False))
    return out, hidden


def detect_kind(text: str) -> str:
    """Cheap content-type router inspecting head and tail for late failure summaries."""
    sample = text[:4000] if len(text) <= 8000 else (text[:4000] + "\n" + text[-4000:])
    if "diff --git" in sample or re.search(r"^@@ -\d+", sample, re.M):
        return "diff"
    if re.search(r"(?m)^(FAIL|ERROR|ok|PASSED|FAILED|Traceback|  File |panic:|thread '.*' panicked)", sample):
        return "log"
    if re.search(r"(?m)^(?:[A-Za-z]:[/\\])?(?!\d{1,2}:\d{2}:\d{2})[^:\n]{1,120}:\d+:", text[:4000]):
        return "search"
    try:
        stripped = text.strip()
        if len(stripped) >= 2 and (
            (stripped[0] == "{" and stripped[-1] == "}") or
            (stripped[0] == "[" and stripped[-1] == "]")
        ):
            if len(stripped) <= 65536:
                fast_json_loads(stripped)
            return "json"
    except Exception:
        pass
    return "text"


def _classify(lines: list[str]) -> list[tuple[str, bool]]:
    """Single pass importance flags: classify once, reuse across stages."""
    return [(line, is_important(line)) for line in lines]


def _fold_repeats(
    flagged: list[tuple[str, bool]],
    deadline: Any | None = None,
) -> tuple[list[tuple[str, bool]], int]:
    """Fold adjacent normalized-duplicate runs. Returns ((line, important), hidden)."""
    out: list[tuple[str, bool]] = []
    hidden = 0
    i = 0
    n = len(flagged)
    while i < n:
        if deadline is not None and (i & 511) == 0:
            deadline.check()
        line, important = flagged[i]
        if important or is_exempt(line):
            out.append((line, important))
            i += 1
            continue
        norm = _normalize_line(line)
        j = i + 1
        # Fuzzy template match (>=0.85) on short lines only: O(n^2) guard.
        _short_norm = len(norm) < 200
        _do_fuzzy = _FUZZY_AVAILABLE and _short_norm
        while j < n and not flagged[j][1] and not is_exempt(flagged[j][0]):
            if deadline is not None and (j & 511) == 0:
                deadline.check()
            other_norm = _normalize_line(flagged[j][0])
            if other_norm == norm:
                j += 1
                continue
            if not _short_norm or len(other_norm) >= 200:
                break
            if _do_fuzzy:
                sim = _Levenshtein.normalized_similarity(norm, other_norm)
            else:
                import difflib
                sim = difflib.SequenceMatcher(None, norm, other_norm).ratio()
            if sim < 0.85:
                break
            j += 1
        run = j - i
        if run >= 3:
            out.append((flagged[i][0], False))
            out.append((f"[repeated {run - 1}x]", False))
            hidden += run - 1
        else:
            out.extend((flagged[k][0], False) for k in range(i, j))
        i = j
    return out, hidden


def _blob_stub(output: str) -> tuple[str, str] | None:
    """Pointer stub for one giant line (base64/JSON blob), else None.

    A 50KB single-line payload has nothing to fold and no lines to head/tail
    sample, so the old paths shipped it raw. The stub keeps the first and last
    slice for shape plus a #ref that restores the whole thing.
    """
    lines = output.splitlines() or [output]
    if len(lines) > 4 or max(len(ln) for ln in lines) < 2000:
        return None
    try:
        ref = _ccr_put(output)
    except Exception:
        return None
    if not ref:
        return None
    stub = (
        f"{output[:300].rstrip()}\n"
        f"[tt:pointer_large {ref} {len(output):,} chars on {len(lines)} line(s) "
        f"-> trimtok_retrieve {ref}]\n"
        f"{output[-300:].lstrip()}"
    )
    return stub, ref


def _window(
    flagged: list[tuple[str, bool]],
    budget: int,
) -> tuple[list[str], int]:
    """Balanced HEAD/TAIL window with forced error lines. Returns (lines, dropped)."""
    lines = [ln for ln, _ in flagged]
    n = len(lines)
    if n <= budget:
        return lines, 0
    forced_set = {i for i, (_, imp) in enumerate(flagged) if imp}

    # Summaries and failure stats live at the tail.
    head_count = max(_HEAD_KEEP, min(budget // 4, 30))
    tail_count = max(_TAIL_KEEP, min(budget // 3, 40))

    head_indices = set(range(min(head_count, n)))
    tail_indices = set(range(max(0, n - tail_count), n))

    keep_set = forced_set | head_indices | tail_indices
    if len(keep_set) > budget:
        essential = forced_set | {0, max(0, n - 1)}
        if len(essential) <= budget:
            keep_set = set(essential)
            rem = budget - len(keep_set)
            if rem > 0:
                # Prioritize tail (summaries/exit stats) then head within exact budget
                tail_fill = sorted(tail_indices - keep_set, reverse=True)[:rem]
                keep_set.update(tail_fill)
                rem = budget - len(keep_set)
            if rem > 0:
                head_fill = sorted(head_indices - keep_set)[:rem]
                keep_set.update(head_fill)
        else:
            # Fault-dense: sample faults evenly and always keep the tail.
            faults = sorted(forced_set)
            tail_n = min(max(_TAIL_KEEP, budget // 4), len(faults))
            head_n = max(1, budget - tail_n)
            step = max(1, len(faults) // head_n)
            keep_set = set(faults[::step][:head_n]) | set(faults[-tail_n:]) | {0, max(0, n - 1)}
    else:
        rem = budget - len(keep_set)
        if rem > 0:
            for i in range(n):
                if i not in keep_set:
                    keep_set.add(i)
                    rem -= 1
                    if rem == 0:
                        break

    keep = sorted(keep_set)
    out: list[str] = []
    dropped = 0
    prev = -1
    for idx in keep:
        if idx > prev + 1:
            gap = idx - prev - 1
            out.append(f"[... {gap} lines omitted ...]")
            dropped += gap
        out.append(lines[idx])
        prev = idx
    return out, dropped


# Budgets by command verb
_CMD_BUDGETS: tuple[tuple[str, int], ...] = (
    ("diff", 200),
    ("log", 200),
    ("test", 200),
    ("pytest", 200),
    ("grep", 80),
    ("rg", 80),
    ("ls", 60),
    ("git log", 60),
    ("git status", 40),
)


def _budget_for(command: str, kind: str, default: int) -> int:
    cmd = (command or "").lower()
    tokens = re.split(r"[^a-z0-9]+", cmd)
    words = {t for t in tokens if t}
    for verb, budget in _CMD_BUDGETS:
        parts = verb.split()
        if len(parts) == 2 and parts[0] in words and parts[1] in words:
            return budget
    for verb, budget in _CMD_BUDGETS:
        if " " not in verb and verb in words:
            return budget
    if kind in ("diff", "log"):
        return 200
    return default


def _revert_reason(omitted_total: int) -> str:
    """Why a transform was thrown away: nothing folded, or the header ate the gain."""
    return "header_cost" if omitted_total else "no_fold"


def _command_lanes(command: str, output: str, exit_code: int, t0: float) -> tuple[str, dict] | None:
    """Package-manager / known-command shortcuts: a 1-line factsheet beats the log."""
    if not command or len(output) < 256:
        return None
    clean_success = collapse_success_output(command, output, exit_code)
    if clean_success != output and len(clean_success) < len(output):
        tb = estimate_tokens(output)
        ta = estimate_tokens(clean_success)
        if ta < tb:
            return clean_success, {
                "gate": "ok", "kind": "success_collapse", "digest": "",
                "before_chars": len(output), "after_chars": len(clean_success),
                "saved_chars": len(output) - len(clean_success),
                "est_tokens_before": tb, "est_tokens_after": ta,
                "hidden_lines": output.count("\n"), "dropped_lines": 0,
                "ms": (time.perf_counter() - t0) * 1000,
            }
    if exit_code != 0:
        return None
    filtered = try_command_filter(command, output)
    if filtered is None or len(filtered) >= len(output):
        return None
    _ref = _ccr_put(output)
    if not _ref:
        return None
    ref_clean = _ref.lstrip("#")
    final_filtered = f"{filtered} #{ref_clean}"
    if len(final_filtered) >= len(output):
        return None
    tb = estimate_tokens(output)
    ta = estimate_tokens(final_filtered)
    if ta >= tb:
        return None
    return final_filtered, {
        "gate": "ok", "kind": "cmd_filter", "digest": ref_clean,
        "before_chars": len(output), "after_chars": len(final_filtered),
        "saved_chars": len(output) - len(final_filtered),
        "est_tokens_before": tb, "est_tokens_after": ta,
        "hidden_lines": output.count("\n"), "dropped_lines": 0,
        "ms": (time.perf_counter() - t0) * 1000,
    }


def _tier0_small(output: str, deadline: Any | None, t0: float) -> tuple[str, dict]:
    """512..min_chars: ship the cleaned text with no header (tier 0)."""
    if len(output) >= 512 and not has_marker_head(output):
        try:
            kind_small = detect_kind(output)
            clean = strip_ansi(output)
            if kind_small != "diff":
                # Diff context lines carry a leading space; hygiene would strip it.
                try:
                    from .dedup import hygiene
                except (ImportError, ValueError):
                    from trimtok.dedup import hygiene
                clean, _ = hygiene(clean.rstrip())
            folded_small, hidden_small = _fold_repeats(_classify(clean.split("\n")), deadline)
            if hidden_small >= 3:
                # Repeated lines: fold them and mark the omission.
                digest_s = hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()[:12]
                body_s = "\n".join(ln for ln, _ in folded_small)
                head_s = adaptive_terminal_head(
                    kind_small, hidden_small, digest_s, len(output),
                    len(output) - len(body_s), LEGEND, force_tier=1)
                cand_s = "\n".join(head_s + [body_s]) if head_s else body_s
                tb, ta = estimate_tokens(output), estimate_tokens(cand_s)
                if len(cand_s) + 40 <= len(output) and ta < tb:
                    return cand_s, {
                        "gate": "ok", "kind": kind_small, "digest": digest_s,
                        "before_chars": len(output), "after_chars": len(cand_s),
                        "saved_chars": len(output) - len(cand_s),
                        "est_tokens_before": tb, "est_tokens_after": ta,
                        "hidden_lines": hidden_small, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
            if len(clean) < len(output):
                tb, ta = estimate_tokens(output), estimate_tokens(clean)
                if ta < tb:
                    return clean, {
                        "gate": "ok", "kind": kind_small, "lossless_tier0": True,
                        "before_chars": len(output), "after_chars": len(clean),
                        "saved_chars": len(output) - len(clean),
                        "est_tokens_before": tb, "est_tokens_after": ta,
                        "hidden_lines": 0, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
        except Exception:
            pass
    return output, {"gate": "passthrough_small", "reason": "below_min_chars", "ms": 0.0}


_WIDE_LINE_MIN = 500
_WIDE_LINE_HEAD = 220
_WIDE_LINE_TAIL = 100
_WIDE_LINE_MIN_OMIT = 160


def _fold_wide_lines(
    text: str,
    kind: str,
    digest: str,
    deadline: Any | None = None,
) -> tuple[str, int]:
    """Fold oversized single lines in 5+ line non-JSON/diff outputs while keeping head/tail + #ref."""
    if not digest or kind in ("diff", "json") or len(text) < 2048:
        return text, 0
    lines = text.split("\n")
    # Leave 1-4 line giant blobs (>=8KB) to the dedicated pointer_large tier.
    if len(lines) <= 4 and len(text) >= 8192:
        return text, 0
    folded_chars = 0
    out: list[str] = []
    for idx, ln in enumerate(lines):
        if deadline is not None and (idx & 255) == 0:
            deadline.check()
        if (
            len(ln) < _WIDE_LINE_MIN
            or ln.startswith(("[tt:", "[@#", _KEEP_PREFIX))
        ):
            out.append(ln)
            continue
        mid = ln[_WIDE_LINE_HEAD:-_WIDE_LINE_TAIL]
        if len(mid) < _WIDE_LINE_MIN_OMIT:
            out.append(ln)
            continue
        # Never hide a fault signal that occurs inside the omitted middle slice.
        if is_important(ln) and is_important(mid):
            out.append(ln)
            continue
        stub = f"{ln[:_WIDE_LINE_HEAD]} [... {len(mid)} chars in #{digest} ...] {ln[-_WIDE_LINE_TAIL:]}"
        if len(stub) < len(ln):
            out.append(stub)
            folded_chars += len(ln) - len(stub)
        else:
            out.append(ln)
    if folded_chars <= 0:
        return text, 0
    return "\n".join(out), folded_chars


def _fold_pipeline(
    text: str, kind: str, budget: int, deadline: Any | None, digest: str = ""
) -> tuple[list[str], int, int, list[tuple[str, bool]], int]:
    """Prune, fold and window one payload. Returns (windowed, hidden, dropped, flagged, budget)."""
    if kind == "diff":
        text = prune_unified_diff(text, budget=0)
    text = prune_traceback(text)
    text, test_hidden = prune_test_runner(text)
    search_hidden = 0
    if kind == "search":
        grouped, s_saved = group_search_hits(text, owner=digest or None, deadline=deadline)
        if s_saved > 0:
            search_hidden = max(0, text.count("\n") - grouped.count("\n"))
            text = grouped
    text, _wide_saved = _fold_wide_lines(text, kind, digest, deadline)
    flagged_all = _classify(text.split("\n"))
    folded, hidden = _fold_repeats(flagged_all, deadline)
    folded, t_hidden, _t_groups = _fold_templates(folded, deadline)
    hidden += t_hidden + test_hidden + search_hidden
    if kind == "diff":
        # A dropped + or - line is a silently wrong patch: force all of them.
        folded = [(ln, True) if ln.startswith(("+", "-", "@")) else (ln, imp)
                  for ln, imp in folded]
        budget = max(budget, sum(1 for _, imp in folded if imp) + _HEAD_KEEP + _TAIL_KEEP)
    kept = [
        (ln, imp) for ln, imp in folded
        if imp
        or (kind == "diff" and (ln.startswith(("+", "-", "@", "diff ", "index ", "---", "+++")) or ln.startswith(" ")))
        or (not _PROGRESS_RE.match(ln) and not _NOISE_LINE_RE.match(ln))
    ]
    hidden += len(folded) - len(kept)
    windowed, dropped = _window(kept, budget)
    # Fold after the window: before it, markers ate budget slots (49K -> 58K).
    windowed_f, f_hidden = _fold_fault_sigs(
        [(ln, is_important(ln)) for ln in windowed], deadline)
    if f_hidden:
        windowed = [ln for ln, _ in windowed_f]
        hidden += f_hidden
    return windowed, hidden, dropped, flagged_all, budget


def compress_terminal(
    command: str,
    output: str,
    *,
    min_chars: int = 2048,
    max_lines: int = 120,
    now: float | None = None,
    session_id: str = "",
    delta_enabled: bool = False,
    delta_threshold: float = 0.65,
    deadline: Any | None = None,
    pressure: float = 0.0,
    exit_code: int = 0,
    level: str = "",
    policy_enabled: bool = True,
) -> tuple[str, dict]:
    """Compress one terminal output. Returns (new_output, stats).

    stats keys: kind, before_chars, after_chars, saved_chars, hidden_lines,
    dropped_lines, gate (ok|passthrough_small|passthrough_sentinel|
    passthrough_single|reverted_quality|reverted_gate), ms.
    Never raises.
    """
    t0 = time.perf_counter()
    try:
        if not isinstance(output, str):
            return output, {"gate": "passthrough_non_str", "ms": 0.0}

        # Dead-Range incompressibility cache: skip heavy transforms on repeated reverts.
        # The lookup is deferred until after the delta lane: an identical repeat is
        # exactly what a delta describes best, yet a cached revert used to ship the
        # whole payload again instead of a two-line "nothing changed".
        # Secrets stay verbatim; the budget follows context pressure.
        if policy_enabled:
            try:
                from .policy import budget_for as _budget_for_level, classify as _classify_policy
                _pol = _classify_policy(output, tool="", path="", pressure=pressure,
                                        toon_ok=True, allow_secret_scan=True)
                if not _pol.compress:
                    return output, {"gate": "passthrough_policy", "reason": _pol.reason,
                                    "policy": _pol.reason, "ms": 0.0}
                _lvl = level or _pol.level
                if _lvl != "normal":
                    max_lines = _budget_for_level(_lvl, max_lines)
                    level = _lvl
            except Exception:
                pass
        if deadline is not None and len(output) > 100_000:
            # Scale only an unexpired deadline (never resurrect an already-expired guard).
            _remain = max(0.0, (getattr(deadline, "deadline", 0.0) - time.monotonic()) * 1000.0)
            _base = getattr(deadline, "budget_ms", 200.0)
            _scaled = _base + (len(output) - 100_000) / 1200.0
            if _remain > 0.0 and _scaled > _remain:
                deadline = Deadline(min(_base * 3.0, max(_scaled, _remain)))
        if session_id and command:
            # A command that rewrites files invalidates that path's cached body.
            try:
                from .dedup import invalidate_shell_mutations
            except (ImportError, ValueError):
                from trimtok.dedup import invalidate_shell_mutations
            try:
                invalidate_shell_mutations(command, session_id)
            except Exception:
                pass
        _lane = _command_lanes(command, output, exit_code, t0)
        if _lane is not None:
            return _lane
        if len(output) < min_chars:
            return _tier0_small(output, deadline, t0)
        if has_marker_head(output):
            return output, {"gate": "passthrough_sentinel", "reason": "sentinel", "ms": 0.0}
        if deadline is not None:
            deadline.check()
        kind = detect_kind(output)
        budget = _budget_for(command, kind, max_lines)
        text = strip_ansi(output)

        fast_hash = hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()[:16]
        digest = fast_hash[:12]
        cache_key = f"{fast_hash}:{budget}:{exit_code}:{level}"
        pending_dead = _get_dead_range(cache_key)

        if delta_enabled:
            _delta = delta_engine.try_delta(
                session_id, command, text,
                threshold=delta_threshold, deadline=deadline,
            )
            if _delta is not None and len(_delta) < len(output):
                tb_d, ta_d = estimate_tokens(output), estimate_tokens(_delta)
                if ta_d < tb_d:
                    return _delta, {
                        "gate": "ok", "kind": kind, "delta": True,
                        "before_chars": len(output), "after_chars": len(_delta),
                        "saved_chars": len(output) - len(_delta),
                        "est_tokens_before": tb_d,
                        "est_tokens_after": ta_d,
                        "digest": digest,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
        if pending_dead is not None:
            pending_dead["ms"] = (time.perf_counter() - t0) * 1000
            pending_dead["cached_dead_range"] = True
            return output, pending_dead
        windowed, hidden, dropped, flagged_all, budget = _fold_pipeline(
            text, kind, budget, deadline, digest=digest)
        if kind in ("text", "log") and hidden + dropped == 0:
            # Nothing foldable as one blob: try per-section head/tail for the
            # `echo "=== a ===" && ...` idiom (47 no_fold reverts in 4 days).
            try:
                from .pruners import fold_sections
            except (ImportError, ValueError):
                from trimtok.pruners import fold_sections  # type: ignore
            sectioned = fold_sections(text)
            if sectioned is not None:
                windowed, hidden, dropped = sectioned
                flagged_all = _classify(text.split("\n"))
                budget = len(windowed)
        try:
            _ccr_put(output)
        except Exception:
            pass
        # Announce faults the window dropped: multiset count, not substring search.
        fault_counts: dict[str, int] = {}
        for _ln, _imp in flagged_all:
            if _imp and _ln and not _ln.startswith(_KEEP_PREFIX):
                fault_counts[_ln] = fault_counts.get(_ln, 0) + 1
        for _ln in windowed:
            if fault_counts.get(_ln):
                fault_counts[_ln] -= 1
        n_missing_faults = sum(fault_counts.values())

        # Critical-line recovery backstop: re-append omitted fault lines up to cap
        recovered_lines: list[str] = []
        if n_missing_faults > 0:
            rec_cap = 20
            missing_lines: list[str] = []
            for _ln, _cnt in fault_counts.items():
                if _cnt > 0:
                    missing_lines.extend([_ln] * _cnt)
            recovered_lines = missing_lines[:rec_cap]

        unrecovered_faults = n_missing_faults - len(recovered_lines)
        omitted_total = max(0, hidden + dropped - len(recovered_lines))
        gross_saved = len(output) - sum(len(x) + 1 for x in windowed)
        tokens_before = estimate_tokens(output)
        head = adaptive_terminal_head(kind, omitted_total, digest, len(output), gross_saved, LEGEND,
                                      errors_hidden=unrecovered_faults)

        if recovered_lines:
            cand_body = list(windowed)
            rec_note = f"[tt: {len(recovered_lines)} flagged line(s) recovered]"
            if unrecovered_faults > 0:
                rec_note += f" ({unrecovered_faults} more in #{digest})"
            cand_body.append(rec_note)
            cand_body.extend(recovered_lines)
            cand_output = "\n".join(head + cand_body) if head else "\n".join(cand_body)
            cand_tok = estimate_tokens(cand_output)
            if len(cand_output) < len(output) and cand_tok < tokens_before:
                body_lines = cand_body
                new_output = cand_output
                tokens_after = cand_tok
            else:
                recovered_lines = []
                unrecovered_faults = n_missing_faults
                omitted_total = hidden + dropped
                head = adaptive_terminal_head(kind, omitted_total, digest, len(output), gross_saved, LEGEND,
                                              errors_hidden=unrecovered_faults)
                body_lines = list(windowed)
                new_output = "\n".join(head + body_lines) if head else "\n".join(body_lines)
                tokens_after = estimate_tokens(new_output)
        else:
            body_lines = list(windowed)
            new_output = "\n".join(head + body_lines) if head else "\n".join(body_lines)
            tokens_after = estimate_tokens(new_output)
        if len(new_output) >= len(output) or tokens_after >= tokens_before:
            # Rescue: nano header, then lossless strip, before giving up.
            if omitted_total > 0:
                nano = adaptive_terminal_head(
                    kind, omitted_total, digest, len(output), gross_saved, LEGEND, force_tier=1,
                    errors_hidden=n_missing_faults)
                nano_out = "\n".join(nano + windowed) if nano else "\n".join(windowed)
                nano_tok = estimate_tokens(nano_out)
                if len(nano_out) < len(output) and nano_tok < tokens_before:
                    new_output, tokens_after = nano_out, nano_tok
            if len(new_output) >= len(output) or tokens_after >= tokens_before:
                clean_only = strip_ansi(output).rstrip()
                clean_tok = estimate_tokens(clean_only)
                if len(clean_only) + 12 <= len(output) and clean_tok < tokens_before:
                    return clean_only, {
                        "gate": "ok", "kind": kind, "lossless_tier0": True,
                        "before_chars": len(output), "after_chars": len(clean_only),
                        "saved_chars": len(output) - len(clean_only),
                        "est_tokens_before": tokens_before, "est_tokens_after": clean_tok,
                        "hidden_lines": 0, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
                # Nothing foldable: a giant single-line blob still ships as a
                # pointer instead of raw (the #ref restores all of it).
                if len(output) >= 8192:
                    stubbed = _blob_stub(output)
                    if stubbed:
                        stub, ref = stubbed
                        stub_tok = estimate_tokens(stub)
                        if len(stub) + 40 <= len(output) and stub_tok < tokens_before:
                            return stub, {
                                "gate": "ok", "kind": "pointer_large", "digest": ref,
                                "reason": "blob_pointer",
                                "before_chars": len(output), "after_chars": len(stub),
                                "saved_chars": len(output) - len(stub),
                                "est_tokens_before": tokens_before, "est_tokens_after": stub_tok,
                                "hidden_lines": 0, "dropped_lines": 0,
                                "ms": (time.perf_counter() - t0) * 1000,
                            }
                # Nothing won: record why, and the digest so the payload can
                # be replayed from CCR instead of only counted.
                rev_st = {
                    "gate": "reverted_gate", "kind": kind,
                    "reason": _revert_reason(omitted_total),
                    "digest": digest,
                    "omitted_lines": omitted_total, "gross_saved": gross_saved,
                    "before_chars": len(output), "after_chars": len(output),
                    "saved_chars": 0, "ms": (time.perf_counter() - t0) * 1000,
                }
                if cache_key:
                    _record_dead_range(cache_key, rev_st)
                return output, rev_st
        if unrecovered_faults:
            # Partial output keeps the saving; the #ref restores the rest.
            if not new_output:
                rev_st = {
                    "gate": "reverted_quality", "kind": kind, "digest": digest,
                    "before_chars": len(output), "after_chars": len(output),
                    "saved_chars": 0, "missing_errors": unrecovered_faults,
                    "ms": (time.perf_counter() - t0) * 1000,
                }
                if cache_key:
                    _record_dead_range(cache_key, rev_st)
                return output, rev_st
            return new_output, {
                "gate": "ok", "kind": kind, "digest": digest,
                "before_chars": len(output), "after_chars": len(new_output),
                "saved_chars": len(output) - len(new_output),
                "est_tokens_before": tokens_before,
                "est_tokens_after": tokens_after,
                "hidden_lines": hidden, "dropped_lines": dropped,
                "partial": True, "omitted_errors": unrecovered_faults,
                "recovered_errors": len(recovered_lines),
                "ms": (time.perf_counter() - t0) * 1000,
            }
        saved_chars = len(output) - len(new_output)
        if (
            saved_chars >= 0.80 * len(output)
            and kind not in ("log", "repeat")
            and len(output) < 50_000
        ):
            # Below 50KB only: above it the revert never fires.
            anchor_score = score_anchor_preservation(output, new_output)
            if anchor_score < 0.70:
                rev_st = {
                    "gate": "reverted_gate", "kind": kind, "reason": "low_anchor_preservation",
                    "digest": digest,
                    "before_chars": len(output), "after_chars": len(output),
                    "saved_chars": 0, "anchor_score": anchor_score, "ms": (time.perf_counter() - t0) * 1000,
                }
                if cache_key:
                    _record_dead_range(cache_key, rev_st)
                return output, rev_st
        ret_st = {
            "gate": "ok", "kind": kind, "digest": digest,
            "before_chars": len(output), "after_chars": len(new_output),
            "saved_chars": saved_chars,
            "est_tokens_before": tokens_before,
            "est_tokens_after": tokens_after,
            "hidden_lines": hidden, "dropped_lines": dropped,
            "ms": (time.perf_counter() - t0) * 1000,
        }
        if recovered_lines:
            ret_st["recovered_errors"] = len(recovered_lines)
        return new_output, ret_st
    except TimeoutError:
        # Budget died mid-fold: stash in CCR, ship head+tail.
        try:
            if len(output) >= 20_000:
                _ref = _ccr_put(output)
                lines = output.splitlines()
                n_total = len(lines)
                if _ref and n_total > 80:
                    kept_head = lines[:30]
                    kept_tail = lines[-30:]
                    omitted = n_total - 60
                    ref_clean = _ref.lstrip("#")
                    ref_tag = f" #{ref_clean}"
                    stub = (
                        "\n".join(kept_head)
                        + f"\n[tt:timeout_bounded{ref_tag} ({omitted} lines omitted under deadline) -> trimtok_retrieve]\n"
                        + "\n".join(kept_tail)
                    )
                    return stub, {
                        "gate": "ok", "kind": "timeout_bounded", "digest": ref_clean,
                        "degraded": "deadline", "before_chars": len(output),
                        "after_chars": len(stub), "saved_chars": len(output) - len(stub),
                        "hidden_lines": omitted, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
            clean = strip_ansi(output).rstrip()
            if len(clean) + 12 <= len(output):
                return clean, {
                    "gate": "ok", "kind": detect_kind(output), "lossless_tier0": True,
                    "degraded": "deadline",
                    "before_chars": len(output), "after_chars": len(clean),
                    "saved_chars": len(output) - len(clean),
                    "est_tokens_before": 0, "est_tokens_after": 0,
                    "ms": (time.perf_counter() - t0) * 1000,
                }
        except Exception:
            pass
        return output, {"gate": "passthrough_timeout", "reason": "deadline", "ms": (time.perf_counter() - t0) * 1000}
    except Exception as _e:
        return output, {"gate": "passthrough_exception", "reason": f"{type(_e).__name__}: {_e}"[:200],
                        "ms": (time.perf_counter() - t0) * 1000}
