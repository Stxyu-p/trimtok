"""trimtok signals: unified marker shapes, polarity rules, deadline guards, and BPE token estimators."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from functools import lru_cache, wraps
from typing import Any

# Optional accelerators (tiktoken loaded lazily to avoid ~350ms import cost)
_TOKENIZER: Any = None
_TOKENIZER_TRIED = False


def _get_tokenizer() -> Any:
    global _TOKENIZER, _TOKENIZER_TRIED
    if not _TOKENIZER_TRIED:
        _TOKENIZER_TRIED = True
        try:
            import tiktoken
            _TOKENIZER = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TOKENIZER = None
    return _TOKENIZER


_MSGSPEC_AVAILABLE = False
try:
    import msgspec
    _MSGSPEC_AVAILABLE = True
except Exception:
    pass


# ---------------------------------------------------------------------------
# 1. BPE Token Estimator & Fast JSON
# ---------------------------------------------------------------------------
_SAMPLE_CHARS = 8192
_SAMPLE_THRESHOLD = 65536
_BPE_PAT = re.compile(
    r"'s|'t|'re|'ve|'m|'ll|'d| ?\w+| ?\d+| ?[^\s\w\d]+|\s+(?!\S)|\s+"
)


def digest(text: str) -> str:
    """Content-addressed 12-hex key, shared by every module."""
    try:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    except Exception:
        return ""


def fast_json_loads(data: str | bytes) -> Any:
    """Fastest available JSON deserializer (msgspec > stdlib json)."""
    if _MSGSPEC_AVAILABLE:
        try:
            raw = data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8")
            return msgspec.json.decode(raw)
        except Exception:
            pass
    if isinstance(data, bytes):
        return json.loads(data.decode("utf-8", "replace"))
    return json.loads(data)


def estimate_bpe_tokens(text: str) -> int:
    """Approximate or exact BPE token count. Never raises; 0 for non-str/empty."""
    try:
        if not text or not isinstance(text, str):
            return 0
        tok = _get_tokenizer()
        if tok is not None:
            if len(text) > _SAMPLE_THRESHOLD:
                sample = text[:_SAMPLE_CHARS]
                count = len(tok.encode_ordinary(sample))
                return max(1, int(len(text) * (count / _SAMPLE_CHARS)))
            return len(tok.encode_ordinary(text))
        if len(text) > _SAMPLE_THRESHOLD:
            sample = text[:_SAMPLE_CHARS]
            ratio = len(_BPE_PAT.findall(sample)) / _SAMPLE_CHARS
            return max(1, int(len(text) * ratio))
        return len(_BPE_PAT.findall(text))
    except Exception:
        return 0


def estimate_tokens(text: str) -> int:
    """Standard token estimator interface."""
    return estimate_bpe_tokens(text)


def estimate_bpe_gain(before: str, after: str) -> int:
    """Token gain of a fold (before - after); >0 means the fold is worth it."""
    return estimate_bpe_tokens(before) - estimate_bpe_tokens(after)


def tok_pair(orig: str, cand: str) -> tuple[int, int]:
    """Token counts for the BPE non-inflation gate.

    A real BPE pass costs ~0.5 ms per KB, which dominates a file read. When the
    candidate is clearly shorter (<90% of the original) the char ratio already
    proves the token count dropped, so the expensive pass is only used for the
    near-equal case where it actually matters.
    """
    if len(cand) < len(orig) * 0.9:
        return len(orig) // 4, len(cand) // 4
    return estimate_tokens(orig), estimate_tokens(cand)


# ---------------------------------------------------------------------------
# 2. Polarity & Error Detection
# ---------------------------------------------------------------------------
_ERROR_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:error(?:s)?|exception|traceback|fail(?:ed|ures?|s)?|panic(?:ked)?|fatal|critical|"
    r"warn(?:ing|ings)?|denied|refused|timeout|seg(?:fault|mentation\s+fault)|"
    r"sig(?:segv|abrt|bus|kill|term)|undefined\s+reference|killed|"
    r"assert(?:ion)?(?:error|ion|\s+failed)?|oom(?:killed)?|npm\s+err!|epipe|"
    r"exit\s+(?:code|status)\s+[1-9]\d*|out\s+of\s+memory|"
    r"status(?:_code)?[=:\s]+5\d{2}(?![0-9])|"
    r"http[/\d.\s]*5\d{2}(?![0-9])|bad\s+gateway|"
    r"ข้อผิดพลาด|ผิดพลาด|ล้มเหลว|ขัดข้อง)"
    r"(?![A-Za-z0-9_])"
    r"|\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b"
    r"|\b[A-Za-z_][A-Za-z0-9_]*(?:Fault|Panic|Alert):"
    r"|(?<![A-Za-z0-9_])(?:CRITICAL|FATAL|ERROR|FAIL|FAILED|FAULT|PANIC)_[A-Za-z0-9_]{2,}:"
    r"|\[(?:CRITICAL|FATAL|ERROR|FAIL|FAILED|FAULT|PANIC)_[A-Za-z0-9_]+\]"
    r"|no such file|cannot stat|unable to locate|cannot (?:open|access)"
    r"|(?<![A-Za-z0-9_])err_[a-z0-9_]{2,}"
    r"|\b(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+\S+(?:\s+HTTP/[\d.]+)?\"?\s+5\d{2}(?![0-9])"
    r"|^\s*(?:File |  at |Caused by:|\d+:\s+0x[0-9a-fA-F]+)",
    re.I,
)

_ERROR_HINTS = (
    "error", "exception", "traceback", "fail", "panic", "fatal", "critical",
    "warn", "denied", "refused", "timeout", "segfault", "segmentation", "fault",
    "assert", "oom", "epipe", "exit code", "exit status", "out of memory",
    "oomkilled", "npm err!", "bad gateway", "undefined reference", "killed", "sigsegv", "sigabrt",
    "sigbus", "sigkill", "sigterm", "alert",
    "no such file", "cannot stat", "unable to locate", "cannot open", "cannot access", "err_",
    "ผิดพลาด", "ล้มเหลว", "ขัดข้อง", "ข้อผิดพลาด",
    "file ", "caused by:",
)

# Loose hints ("status", "http", "sig", "memory") sent ~every info log line into
# the 614-char _ERROR_RE (~42us/line, 1.3s on a 20K-line dump). These three are
# the same checks with their literal prefix asserted first: the prefilter stays a
# strict superset of _ERROR_RE, so nothing is dropped and the precise regex still
# decides.
_STATUS5_RE = re.compile(r"status(?:_code)?[=:\s]+5\d{2}(?![0-9])", re.I)
_HTTP5_RE = re.compile(r"http[/\d.\s]*5\d{2}(?![0-9])", re.I)
_HTTP_REQ5_RE = re.compile(r"\b(?:get|post|put|delete|patch|head|options)\s+\S+(?:\s+http/[\d.]+)?\"?\s+5\d{2}(?!\d)")
_HEX_FRAME_RE = re.compile(r"\d+:\s+0x[0-9a-fA-F]+")
_WS_COLLAPSE_RE = re.compile(r"\s+")


def looks_suspicious(low: str) -> bool:
    """Cheap reject-before-expensive-regex prefilter (never rejects a real fault)."""
    # Check JS/Java indented stack frames BEFORE collapsing whitespace
    if "  at " in low or "\tat " in low:
        return True
    if "\t" in low or "  " in low:
        low = _WS_COLLAPSE_RE.sub(" ", low)
    for h in _ERROR_HINTS:
        if h in low:
            return True
    if "status" in low and _STATUS5_RE.search(low):
        return True
    if "http" in low and _HTTP5_RE.search(low):
        return True
    if " 5" in low and _HTTP_REQ5_RE.search(low):
        return True
    if "0x" in low and _HEX_FRAME_RE.search(low):
        return True
    return False


_CACHEABLE_MAX_CHARS = 240
_FAULT_CACHE_SIZE = 16384

# A line whose own verdict is "passed" is not a fault, even when the *test name*
# mentions one ("PASS log-keeps-error", "test_x ... ok"). Without this guard the
# delta lane printed "STILL FAILING / ACTIVE ERRORS (12)" for a fully green run,
# so the agent reported failures that never happened and re-ran passing tests.
# A hard failure token on the same line still wins ("PASS ... FAILED to write").
_PASS_VERDICT_RE = re.compile(
    r"^\s*(?:(?:PASS|PASSED)\b|\[OK\]|\[PASS\]|[✓✔](?:\s|$))"
    r"|^\s*(?:OK|ok)\s*$"
    r"|^ok\s+\S+\s+[\d.]+s\s*$"
    r"|\.\.\.\s+(?:ok|PASSED|skipped|SKIPPED)\s*$"
)
_HARD_FAIL_RE = re.compile(r"(?:FAILED|FAIL:|ERROR:|Traceback|panic:|AssertionError)")

# Negated / concept phrases that mention fault words but are NOT faults
# ("no error", "0 warnings", "error-handling policy"). Stripped before the real
# check so a benign mention does not lock a line as important, which would
# defeat compression on ordinary info logs (F1). A real error signal on the
# same line is untouched, so genuine errors are still detected.
_BENIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:no\s+(?:error|errors|warning|warnings|warn|warns|failure|failures|fail|fails|"
    r"exception|exceptions|fault|faults|panic|panics|assertion|assertions|"
    r"issue|issues|problem|problems|crash|crashes)"
    r"|(?:0|zero)\s+(?:error|errors|warning|warnings|warn|warns|failure|failures|"
    r"exception|exceptions|issue|issues|problem|problems)"
    r"|without\s+(?:error|errors|warning|warnings|warn|warns|failure|failures)"
    r"|error[- ](?:handling|policy|recovery|detection|reporting|checking|"
    r"tracking|summary|count|counts|free|bound|bounds|tolerant|correction))",
    re.I,
)


def _compute_fault(line: str) -> bool:
    if not line:
        return False
    if not looks_suspicious(line.lower()):
        return False
    # A reported pass is not a fault, whatever its test name contains.
    if _PASS_VERDICT_RE.search(line) and not _HARD_FAIL_RE.search(line):
        return False
    # Strip negated/concept phrases first so "no error" / "error-handling"
    # do not falsely lock a benign line as a fault (F1).
    probe = _BENIGN_RE.sub(" ", line)
    return bool(_ERROR_RE.search(probe))


_cached_fault = lru_cache(maxsize=_FAULT_CACHE_SIZE)(_compute_fault)


def is_fault_line(line: str) -> bool:
    if not line:
        return False
    if len(line) <= _CACHEABLE_MAX_CHARS:
        return _cached_fault(line)
    return _compute_fault(line)


# ---------------------------------------------------------------------------
# 3. Markers & Sentinels
# ---------------------------------------------------------------------------
SENTINEL_RE = re.compile(
    r"\[(?:@#[0-9A-Za-z]+(?:x\d+)?\]"
    r"|tt:(?:legend\]|[a-z_]+\b[^\]]*(?:retrieve:[0-9a-f]+|#[0-9A-Za-z]+)))"
)

KEEP_PREFIX = "TRIMTOK_KEEP:"


def has_marker_head(text: str) -> bool:
    """True when the text *is* trimtok output: a marker on its first line.

    An unanchored search let any payload that merely quotes a marker (a README,
    trimtok's own source, a test echoing one) bypass compression forever.
    """
    if not text:
        return False
    head = text.lstrip()[:200].split("\n", 1)[0]
    return bool(SENTINEL_RE.search(head))


def has_persisted_stubs(text: str) -> bool:
    """True when text contains concrete persisted trimtok stubs anywhere."""
    try:
        from .guard import has_persisted_stubs as _guard_has_stubs
        return _guard_has_stubs(text)
    except ImportError:
        try:
            from guard import has_persisted_stubs as _guard_has_stubs  # type: ignore
            return _guard_has_stubs(text)
        except Exception:
            return False
    except Exception:
        return False

SLOT_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|<TAG>|<UUID>|<SESS>|<TS>|\b\d{1,2}:\d{2}:\d{2}\b"
    r"|(?<!\d)\d+",
    re.I,
)

LEGEND_FOLD = "[tt:legend] Fold markers: [repeated Nx], [@#ref] (xN = N lines). Full originals in CCR via trimtok_retrieve."
LEGEND_TOON = (
    "[tt:legend] TOON table (lossless): \"@prefix(A)=base\" = shared path "
    "shorthand; \"@rows[N]{f1,f2}:\" header, then N rows, cells split by \"|\" "
    "(quoted = literal)."
)
LEGEND_DELTA = (
    "[tt:legend] Delta vs previous run of the same command: + added, "
    "- resolved/removed, ! still failing; refs = full snapshots via trimtok_retrieve."
)


def is_important(line: str) -> bool:
    """True when a line contains an error, exception, or failure indicator."""
    if not line:
        return False
    if line.startswith(KEEP_PREFIX):
        return True
    return is_fault_line(line)


def delta_head(cmd: str, sim: float, added: int, removed: int, still: int, cur_ref: str, prev_ref: str) -> str:
    sim_pct = int(round(sim * 100)) if sim <= 1.0 else int(sim)
    return (
        f'[tt:delta cmd="{cmd[:60].replace(chr(34), chr(39))}" sim={sim_pct}% '
        f"+#{added} -#{removed} !#{still} {cur_ref} {prev_ref}]"
    )


def terminal_head(kind: str, hidden: int, ref: str) -> str:
    return f"[tt:terminal kind={kind} hidden={hidden} #{ref}]"


def tool_head(saved: int, ref: str) -> str:
    return f"[tt:tool kind=result saved={saved} #{ref}]"


def adaptive_terminal_head(
    kind: str,
    omitted_lines: int,
    digest: str,
    raw_len: int,
    gross_saved_chars: int,
    legend: str = LEGEND_FOLD,
    *,
    force_tier: int | None = None,
    errors_hidden: int = 0,
) -> list[str]:
    """Header lines scaled by saving, not payload size.

    Tier 0 none, tier 1 nano (~18c), tier 2 compact (~60c), tier 3 full (~165c).
    """
    if omitted_lines <= 0 and force_tier is None:
        return []
    ref = digest if digest.startswith("#") else f"#{digest}"
    tier = force_tier
    if tier is None:
        # Driven by the saving: a 10 KB payload that saved 100 chars must not
        # carry a 165-char header.
        if gross_saved_chars < 240:
            tier = 1
        elif gross_saved_chars < 450:
            tier = 2
        else:
            tier = 3

    if tier <= 0:
        return []
    if errors_hidden:
        # Never let the reader miss a dropped error line: the count needs at least
        # the compact tag, even when the saving would only pay for the nano one.
        tier = max(tier, 2)
        tag = f" errors_hidden={errors_hidden}"
    else:
        tag = ""
    if tier == 1:
        return [f"[tt:{ref} -{omitted_lines}L{tag}]"]
    if tier == 2:
        return [f"[tt:{kind} -{omitted_lines}L {ref} | retrieve(hash=\"{ref}\", section=\"errors|diff|tail\"){tag}]"]
    full = terminal_head(kind, omitted_lines, digest.lstrip("#"))
    if tag:
        full = full[:-1] + tag + "]" if full.endswith("]") else full + tag
    return [full, legend]


def adaptive_tool_head(
    saved_chars: int,
    digest: str,
    raw_len: int,
    *,
    is_lossless_only: bool = False,
    force_tier: int | None = None,
    hidden_lines: int = 0,
    hidden_kind: str = "",
) -> str:
    """Return tool header scaled to payload size and lossiness (Tier 0..3).

    Tier 0: nothing was removed (lossless-only result) -> "" (no header)
    Tier 1: 1-line nano tag (~18 chars)
    Tier 2: 1-line compact tag with a retrieve() hint (~60 chars)
    Tier 3: full tool_head with kind/saved/ref (~45 chars)
    """
    if is_lossless_only and force_tier is None:
        return ""
    ref = digest if digest.startswith("#") else f"#{digest}"
    tier = force_tier
    if tier is None:
        # Saving-driven, like adaptive_terminal_head: a small saving must not
        # carry a header bigger than the saving.
        if saved_chars < 240:
            tier = 1
        elif saved_chars < 450:
            tier = 2
        else:
            tier = 3

    if tier <= 0:
        return ""
    # A fold with no visible announcement is silent data removal: the reader of
    # the header must see how many lines are missing and how to get them back.
    # (file_skeleton/file_structure lanes emit in-body [tt:body]/[tt:prose]
    # markers; the header must say "N lines folded" for them to be trusted.)
    hidden_tag = ""
    if hidden_lines > 0:
        verb = hidden_kind or "lines"
        if tier == 1:
            hidden_tag = f" {verb}=+{hidden_lines}L"
        else:
            hidden_tag = f" [{verb}={hidden_lines}L -> trimtok_retrieve]"
    if tier == 1:
        return f"[tt:{ref} -{saved_chars}c{hidden_tag}]"                       # ~18 chars
    if tier == 2:
        head = tool_head(saved_chars, digest.lstrip("#"))
        return head + hidden_tag if not hidden_tag else head[:-1] + hidden_tag + "]"
    return f"[tt:tool kind=result saved={saved_chars} {ref}{hidden_tag} | retrieve(hash=\"{ref}\")]"


def seen_lines(count: int, ref: str) -> str:
    return f"[@#{ref}x{count}]"


def seen_line(ref: str) -> str:
    return f"[@#{ref}]"


def masked(chars: int, ref: str) -> str:
    return f"[tt:masked chars={chars} #{ref}]"


def template_head(count: int, ref: str) -> str:
    return f"[tt:template lines={count} #{ref}]"


def shingle_head(count: int, ref: str) -> str:
    return f"[tt:shingle #{ref}]"


def headtail_head(kept_head: int, kept_tail: int, omitted: int, ref: str) -> str:
    return f"[tt:headtail omitted={omitted} #{ref}]"


_EXEMPT_RE = re.compile(
    r"(?i)port\s+\d{2,5}|(?<!\d):\d{2,5}\b|[0-9a-f]{7,40}|"
    r"\b\d{3,}\s+(errors|lines|files|rows|tests|passed|failed)\b"
)


_VALUE_LINE_RE = re.compile(
    # Only a bare assignment (`PORT=8080`) is a config value that must not share a
    # template key. The old `=\s*\d+` matched anywhere, so every access-log line
    # (`status=200 user=42 ...`) was vetoed too: measured on 149 real payloads the
    # lane saved 30,235 chars with it and 64,744 without, same yield as deleting it.
    r"(?i)port\s+\d{2,5}|^\s*[A-Za-z_][\w.]*\s*=\s*\d+\s*$",
)


def is_exempt(line: str) -> bool:
    try:
        if (line or "").startswith("TRIMTOK_KEEP:"):
            return True
        return bool(_EXEMPT_RE.search(line or ""))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 4. Guard & ANSI Utilities
# ---------------------------------------------------------------------------
VERBATIM_TOOLS = frozenset({"read_file", "write_to_file", "replace_file_content", "ask_question"})
# Read tools whose payload is a numbered file body: the stateful file engine
# handles them, so they are NOT verbatim-only.
_READ_FILE_LIKE = frozenset({"read_file", "read_file_extra", "view_file", "get_file"})

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][AB0]")


def strip_ansi(text: str) -> str:
    if "\x1b" not in text and "\x9b" not in text:
        return text
    return _ANSI_RE.sub("", text)


class Deadline:
    """Monotonic deadline guard with configurable budget."""

    def __init__(self, budget_ms: float = 50.0) -> None:
        self.budget_ms = max(1.0, budget_ms)
        self.deadline = time.monotonic() + (self.budget_ms / 1000.0)

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise TimeoutError(f"Trimtok deadline exceeded ({self.budget_ms:.1f}ms)")


_ANCHOR_RE = re.compile(
    r"[\w\-\./]+\.[a-zA-Z0-9_]+:\d+"
    r"|\b[A-Za-z]+(?:Error|Exception)\b"
    r"|\b(?:FAILED|PASSED|ERROR:)\b"
    r"|\btest_[a-zA-Z0-9_]+\b"
)

def score_anchor_preservation(original: str, candidate: str) -> float:
    # Navigation anchors (file:line, test names, errors) must survive compression
    # Cheap prefilter: skip regex scan when no anchor-looking substring exists.
    if ":" not in original and not any(
        h in original for h in ("Error", "Exception", "FAILED", "PASSED", "ERROR:", "test_")
    ):
        return 1.0
    orig_anchors = set(_ANCHOR_RE.findall(original))
    if not orig_anchors:
        return 1.0
    cand_anchors = set(_ANCHOR_RE.findall(candidate))
    return len(orig_anchors & cand_anchors) / len(orig_anchors)


import threading as _threading
from collections import OrderedDict as _OrderedDict

_THRASH_LOCK = _threading.Lock()
_THRASH_STATE: _OrderedDict[str, dict[str, Any]] = _OrderedDict()
_MAX_THRASH_SESSIONS = 128

def reset_thrash_tracker() -> None:
    with _THRASH_LOCK:
        _THRASH_STATE.clear()

def check_command_thrash(session_id: str, cmd: str, output: str, exit_code: int) -> str | None:
    with _THRASH_LOCK:
        if exit_code == 0 or not cmd:
            _THRASH_STATE.pop(session_id, None)
            return None
        state = _THRASH_STATE.get(session_id)
        if state and state.get("last_cmd") == cmd:
            state["streak"] = state.get("streak", 1) + 1
            _THRASH_STATE.move_to_end(session_id)
        else:
            state = {"last_cmd": cmd, "streak": 1}
            _THRASH_STATE[session_id] = state
            while len(_THRASH_STATE) > _MAX_THRASH_SESSIONS:
                _THRASH_STATE.popitem(last=False)
        if state["streak"] >= 3:
            return f"[tt:loop_warning streak={state['streak']} hint=\"'{cmd}' failed {state['streak']} times; inspect root cause instead of re-running\"]"
        return None


_SOURCE_CODE_EXTS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp",
    ".java", ".kt", ".swift", ".cs", ".rb", ".php", ".scala"
})

_HOTSPOT_PY_RE = re.compile(r'File "([^"]+)", line (\d+)')
_HOTSPOT_GENERIC_RE = re.compile(
    r'(?:^|[\s\(\[\'"])((?:[a-zA-Z]:[\\/]|/|[a-zA-Z0-9_\-\.]+)[a-zA-Z0-9_\-\./\\]+\.([a-zA-Z0-9_]+)):(\d+)(?::\d+)?'
)


def extract_traceback_hotspots(text: str, max_files: int = 5) -> dict[str, list[int]]:
    """Extract (file_path, line_no) failure hotspots from traceback/compiler output.

    Pure stdlib, sub-millisecond regex scanner. Returns mapping of normalized
    path -> sorted list of line numbers, bounded by `max_files`.
    """
    if not text or not isinstance(text, str):
        return {}
    # Cheap prefilter: if no line numbers or file markers exist, skip scanning
    if "line " not in text and ":" not in text:
        return {}

    found: dict[str, set[int]] = {}

    # Pass 1: Python-style File "path", line N
    for m in _HOTSPOT_PY_RE.finditer(text):
        p, ln = m.group(1).strip(), m.group(2)
        _, ext = os.path.splitext(p)
        if ext.lower() in _SOURCE_CODE_EXTS:
            norm_p = os.path.normcase(os.path.normpath(p))
            try:
                found.setdefault(norm_p, set()).add(int(ln))
            except (ValueError, TypeError):
                pass
            if len(found) >= max_files:
                break

    # Pass 2: Compiler/pytest-style path.ext:line[:col]
    if len(found) < max_files:
        for m in _HOTSPOT_GENERIC_RE.finditer(text):
            p, ext, ln = m.group(1).strip(), "." + m.group(2).lower(), m.group(3)
            if ext in _SOURCE_CODE_EXTS:
                norm_p = os.path.normcase(os.path.normpath(p))
                try:
                    found.setdefault(norm_p, set()).add(int(ln))
                except (ValueError, TypeError):
                    pass
                if len(found) >= max_files:
                    break

    return {p: sorted(lines)[:10] for p, lines in list(found.items())[:max_files]}





_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def utf8_clean(text: str) -> str:
    """Strip lone surrogates so the text is always UTF-8 encodable."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        # D800-DFFF in a str is always unpaired; one U+FFFD each.
        return _LONE_SURROGATE.sub("\ufffd", text)


def utf8_safe_returns(fn):
    """Wrap a compressor so every string it returns is UTF-8 encodable."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        result = fn(*args, **kwargs)
        if isinstance(result, str):
            return utf8_clean(result)
        if isinstance(result, tuple) and result and isinstance(result[0], str):
            cleaned = utf8_clean(result[0])
            if cleaned is not result[0] and len(result) > 1 and isinstance(result[1], dict):
                result[1]["surrogate_clean"] = True
            return (cleaned,) + result[1:]
        return result

    return wrapper
