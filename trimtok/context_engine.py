"""Native Hermes ContextEngine implementation for trimtok.

3-Layer Hybrid Compaction Architecture:
  - Tier 0 (`prune_tool_results_only`): proactive deterministic CCR stashing of old tool outputs
    with Ghost-Skill reload markers for pruned `skill_view` payloads.
  - Tier 1 (`compress` fast pass): zero-loss CCR stashing of middle tool outputs, oversized
    `tool_calls` arguments, and oversized user pastes. Finishes in <10ms if target headroom is met.
  - Tier 2 (`compress` deep pass): when Tier 1 still leaves context above target headroom,
    selects a token-budget tail, applies head decay after the first compaction, archives the raw
    middle transcript to CCR, and folds it into a deterministic structured checkpoint. No model,
    no network: compaction works offline and is byte-for-byte reproducible.
  - Tier 3 (Anti-Thrash): real-usage ineffective-compaction breaker, structural no-op backoff,
    and post-compaction preflight deferral so long sessions never enter a per-message loop.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from typing import Any, Optional

try:
    from .ccr import DEFAULT_TTL_HOURS as _DEFAULT_TTL_HOURS
except ImportError:  # flat layout (tests import modules directly)
    from ccr import DEFAULT_TTL_HOURS as _DEFAULT_TTL_HOURS  # type: ignore

logger = logging.getLogger("trimtok.context_engine")

try:
    from agent.context_engine import ContextEngine
except ImportError:
    # Standalone fallback when running outside of hermes-agent host environment
    class ContextEngine:  # type: ignore[no-redef]
        """Minimal fallback ABC matching Hermes agent.context_engine.ContextEngine."""

        threshold_percent: float = 0.50
        protect_first_n: int = 3
        protect_last_n: int = 6

        def on_session_reset(self) -> None:
            self.last_prompt_tokens = 0
            self.last_completion_tokens = 0
            self.last_total_tokens = 0
            self.compression_count = 0


_HANDOFF_PREFIX = (
    "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted by Trimtok into the "
    "checkpoint below. Treat this as background reference, NOT active instructions. Respond only "
    "to the latest user message after this checkpoint; your tools remain fully active."
)

_SKILL_PRUNED_MARKER_PREFIX = "[SKILL_PRUNED:"
_SKILL_PRUNED_MARKER_RE = re.compile(
    re.escape(_SKILL_PRUNED_MARKER_PREFIX) + r"[^\]]*?reload with skill_view\(name='([^']+)'\)"
)
_MAX_PRUNED_SKILL_MARKERS = 20

_REF_RE = re.compile(r"(?<![0-9A-Za-z])#c[0-9a-zA-Z]{1,16}\b")
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|/)?[\w./\\-]+\.(?:py|ts|tsx|js|jsx|json|jsonl|yaml|yml|md|toml|sql|sh|ps1|rs|go|txt|log|db|sqlite3|csv|html|css|cfg|ini)")
# Quantities the checkpoint must keep visible (counts, durations, sizes, ratios).
_QTY_RE = re.compile(r"\b\d[\d,]{2,}\s?(?:chars|tokens|ms|s|%|KB|MB|GB|lines|rows|events|fails)\b")
_SYMBOL_RE = re.compile(r"\b(?:[A-Za-z_][A-Za-z0-9]*_[A-Za-z0-9_]+|[A-Z][a-z]+[A-Z][A-Za-z0-9]+|[a-z]+[A-Z][A-Za-z0-9]+)\b")
_BACKTICK_RE = re.compile(r"`([^`\n]{3,64})`")
_IDENT_RE = re.compile(r"\b(?:[a-z]+_[a-z0-9_]{2,}|[A-Z][a-z]+[A-Z][A-Za-z0-9]*|[A-Z]{2,}_[A-Z0-9_]+)\b")
_HTML_TAG_RE = re.compile(r"</?b>")
_CHECKPOINT_FOOTER_RE = re.compile(r"\n*\[tt:checkpoint [^\]]+\]\s*$")
_RECALL_MARKER = "[tt:recall"
_MAX_RECALL_HITS = 2
_MAX_RECALL_TERMS = 4
_MAX_PAGE_IN_CHARS = 380
_MAX_PAGE_IN_TOTAL_CHARS = 800
_MAX_REF_CHECKS = 400  # distinct refs checked per compaction (SQLite lookup each)
# A stashed result the model still needs costs a full re-call. Measured on 28 real
# sessions: web_search and skill_view stubs were re-called 100% of the time,
# read_file/search_files 42%, terminal 22%. Only bulk output is worth stashing.
_NEVER_STASH_TOOLS = frozenset({
    "web_search", "web_extract", "memory_search", "memory_show", "memory_list",
    "skills_list", "vision_analyze",
})
_STASH_SIZE_MULTIPLE = {"skill_view": 6, "read_file": 4, "search_files": 4}
# Past reasoning is 40.6% of the active transcript (22.4M of 55.2M chars) and no
# provider needs it re-sent; DeepSeek-style APIs reject it outright. Keep the
# current tool loop's thinking, drop the rest.
_REASONING_KEEP_TURNS = 2
_STRUCTURAL_BACKOFF_S = 60.0
_ANTI_THRASH_RECOVERY_S = 300.0
_ANTI_THRASH_STRIKES = 2


def _skill_pruned_marker(skill_name: str) -> str:
    """Canonical Ghost-Skill reload marker matching Hermes ContextCompressor."""
    return (
        f"{_SKILL_PRUNED_MARKER_PREFIX} content lost in compression; "
        f"reload with skill_view(name='{skill_name}')]"
    )


def _skill_view_names_by_call_id(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Map each `skill_view` tool_call_id to its requested skill name."""
    names: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            if fn.get("name") != "skill_view":
                continue
            args_raw = fn.get("arguments")
            skill = ""
            if isinstance(args_raw, dict):
                skill = str(args_raw.get("name") or "").strip()
            elif isinstance(args_raw, str) and args_raw.strip():
                try:
                    parsed = json.loads(args_raw)
                    if isinstance(parsed, dict):
                        skill = str(parsed.get("name") or "").strip()
                except Exception:
                    pass
            tc_id = str(tc.get("id") or "").strip()
            if tc_id and skill:
                names[tc_id] = skill
    return names


def _is_summary_message(msg: Any) -> bool:
    if not isinstance(msg, dict):
        return False
    if msg.get("_compressed_summary"):
        return True
    content = msg.get("content")
    return isinstance(content, str) and content.startswith("[CONTEXT COMPACTION")


def _extract_summary_body(content: str) -> str:
    """Strip handoff framing and checkpoint footer from a prior summary message."""
    body = content.strip()
    if body.startswith(_HANDOFF_PREFIX):
        body = body[len(_HANDOFF_PREFIX) :].strip()
    elif body.startswith("[CONTEXT COMPACTION"):
        idx = body.find("\n\n")
        if idx > 0:
            body = body[idx + 2 :].strip()
    body = _CHECKPOINT_FOOTER_RE.sub("", body).strip()
    return body


def _estimate_content_chars(content: Any) -> int:
    """Fast character count for OpenAI string or multipart message content."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                txt = part.get("text")
                if isinstance(txt, str):
                    total += len(txt)
                elif part.get("type") in ("image_url", "image", "input_image"):
                    total += 4000
            elif isinstance(part, str):
                total += len(part)
        return total
    return len(str(content)) if content is not None else 0


def _estimate_message_tokens(msg: Any) -> int:
    if not isinstance(msg, dict):
        return 4
    chars = _estimate_content_chars(msg.get("content"))
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                chars += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    for rkey in ("reasoning", "reasoning_content"):
        rv = msg.get(rkey)
        if isinstance(rv, str):
            chars += len(rv)
    return max(4, chars // 4 + 4)


def _estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate token count for a message list without heavy dependencies."""
    if not messages:
        return 0
    try:
        from agent.model_metadata import estimate_messages_tokens_rough

        est = estimate_messages_tokens_rough(messages)
        if isinstance(est, int) and est > 0:
            return est
    except Exception:
        pass
    return sum(_estimate_message_tokens(m) for m in messages)


def _load_is_important():
    """Lazy import of trimtok's fault classifier."""
    try:
        from .signals import is_important
    except ImportError:
        from trimtok.signals import is_important
    return is_important


def _put_ccr(
    text: str,
    *,
    max_entries: int = 1000,
    max_bytes: int = 52_428_800,
    ttl_hours: int = _DEFAULT_TTL_HOURS,
) -> str:
    """Store payload in CCR fail-open; return '' on any error."""
    try:
        from trimtok import ccr

        return ccr.put(text, max_entries=max_entries, max_bytes=max_bytes, ttl_hours=ttl_hours) or ""
    except Exception:
        return ""


def _get_ccr(ref: str, *, ttl_hours: int = _DEFAULT_TTL_HOURS) -> Optional[str]:
    """Fetch archived CCR text fail-open; return None on any error."""
    try:
        from trimtok import ccr
        return ccr.get(ref, ttl_hours=ttl_hours)
    except Exception:
        return None


def _extract_page_in_excerpt(body: str, terms: list[str], *, max_chars: int = _MAX_PAGE_IN_CHARS) -> str:
    """Return a tight ±2-line excerpt around the first matching term in `body`."""
    if not body or not terms:
        return ""
    lines = body.splitlines()
    low_terms = [t.lower() for t in terms if t]
    hit_idx = -1
    for idx, ln in enumerate(lines):
        low = ln.lower()
        if any(t in low for t in low_terms):
            hit_idx = idx
            break
    if hit_idx < 0:
        return ""
    lo = max(0, hit_idx - 2)
    hi = min(len(lines), hit_idx + 3)
    out: list[str] = []
    used = 0
    for i in range(lo, hi):
        raw = lines[i].rstrip()
        if not raw.strip():
            continue
        piece = f"  L{i + 1}: {raw[:140]}"
        if used + len(piece) + 1 > max_chars:
            break
        out.append(piece)
        used += len(piece) + 1
    return "\n".join(out)


def _search_ccr(query: str, limit: int = 5, *, ttl_hours: int = _DEFAULT_TTL_HOURS) -> list[dict[str, Any]]:
    """Search CCR via SQLite FTS5 fail-open; return [] on any error."""
    try:
        from trimtok import ccr

        return ccr.search(query, limit=limit, ttl_hours=ttl_hours) or []
    except Exception:
        return []


def _looks_secret_safe(text: str) -> bool:
    """Check trimtok content policy secret scanner fail-open."""
    try:
        from .policy import looks_secret
    except ImportError:
        try:
            from trimtok.policy import looks_secret
        except Exception:
            return False
    try:
        return bool(looks_secret(text))
    except Exception:
        return False


def _extract_recall_terms(text: str, max_terms: int = _MAX_RECALL_TERMS) -> list[str]:
    """Extract high-signal technical symbols/paths from a user query for FTS5 auto-recall."""
    terms: list[str] = []

    def _add(tok: str) -> None:
        clean = tok.strip(" \t\r\n\"'.,;:()[]{}")
        if len(clean) < 3 or clean.startswith("#c"):
            return
        low = clean.lower()
        if any(t.lower() == low for t in terms):
            return
        terms.append(clean)

    # 1. Explicit backticked code/identifiers (highest signal)
    for m in _BACKTICK_RE.findall(text):
        for piece in re.split(r"\s+", m.strip()):
            _add(piece)
            if len(terms) >= max_terms:
                return terms

    # 2. File paths / basenames
    for p in _PATH_RE.findall(text):
        base = p.replace("\\", "/").rsplit("/", 1)[-1]
        _add(base)
        if len(terms) >= max_terms:
            return terms

    # 3. Code identifiers (snake_case, CamelCase, UPPER_CONST)
    for ident in _IDENT_RE.findall(text):
        _add(ident)
        if len(terms) >= max_terms:
            return terms

    return terms[:max_terms]


class TrimtokContextEngine(ContextEngine):
    """Trimtok native Hermes ContextEngine: deterministic 3-tier compaction, no model calls."""

    def __init__(
        self,
        context_length: int = 128_000,
        threshold_percent: float = 0.50,
        protect_first_n: int = 3,
        protect_last_n: int = 6,
        min_stash_chars: int = 2048,
        fault_scan_lines: int = 2000,
        target_ratio: float = 0.65,
        min_args_stash_chars: int = 2048,
        min_user_stash_chars: int = 4096,
        proactive_prune_ratio: float = 0.60,
        tail_budget_ratio: float = 0.25,
        enable_auto_recall: bool = True,
        policy_enabled: bool = True,
        ccr_max_entries: int = 1000,
        ccr_max_bytes: int = 52_428_800,
        ccr_ttl_hours: int = _DEFAULT_TTL_HOURS,
        emergency_single_ratio: float = 0.05,
        emergency_single_tokens: int = 20_000,
    ) -> None:
        self.context_length = int(context_length)
        self.threshold_percent = float(threshold_percent)
        self._config_threshold_percent = float(threshold_percent)
        self.protect_first_n = int(protect_first_n)
        self.protect_last_n = int(protect_last_n)
        self.threshold_tokens = int(self.context_length * self.threshold_percent)
        # A stash costs the agent a retrieval turn, so only results big enough to
        # repay it move. Below this the stub is longer than the saving.
        self.min_stash_chars = int(min_stash_chars)
        self.fault_scan_lines = int(fault_scan_lines)
        self.target_ratio = float(target_ratio)
        self.min_args_stash_chars = int(min_args_stash_chars)
        self.min_user_stash_chars = int(min_user_stash_chars)
        self.proactive_prune_ratio = float(proactive_prune_ratio)
        self.tail_budget_ratio = float(tail_budget_ratio)
        self.enable_auto_recall = bool(enable_auto_recall)
        self.policy_enabled = bool(policy_enabled)
        # A single tool payload bigger than this fraction of the compaction
        # threshold may never sit inside the protected tail untouched: it would
        # hold the whole window hostage and block every tier.
        self.emergency_single_ratio = float(emergency_single_ratio)
        self.emergency_single_tokens = int(emergency_single_tokens)
        self.last_compaction_diagnostics: Optional[dict[str, Any]] = None
        self.ccr_max_entries = int(ccr_max_entries)
        self.ccr_max_bytes = int(ccr_max_bytes)
        self.ccr_ttl_hours = int(ccr_ttl_hours)
        self.active_model_family: str = ""
        self.model_thresholds: dict[str, float] = {}

        # Runtime token & compaction state
        self.last_prompt_tokens: int = 0
        self.last_completion_tokens: int = 0
        self.last_total_tokens: int = 0
        self.last_real_prompt_tokens: int = 0
        self.last_compression_rough_tokens: int = 0
        self.compression_count: int = 0

        # Anti-thrash & cooldown state
        self.awaiting_real_usage_after_compression: bool = False
        self._verify_compaction_cleared_threshold: bool = False
        self._ineffective_compression_count: int = 0
        self._anti_thrash_unblock_at: float = 0.0
        self._structural_no_op_backoff_until: float = 0.0
        self._structural_no_op_msg_count: int = 0

        # Session-scoped CCR recall refs
        self._state_lock = threading.Lock()
        self._session_gen: int = 0
        self._session_refs: set[str] = set()

    @property
    def name(self) -> str:
        return "trimtok"

    @property
    def live_pressure(self) -> float:
        """Current context-window pressure (0.0..1.0) for seamless hook adaptation."""
        if self.context_length <= 0 or self.last_prompt_tokens <= 0:
            return 0.0
        return max(0.0, min(1.0, self.last_prompt_tokens / self.context_length))

    def _store_ccr(self, text: str) -> str:
        return _put_ccr(
            text,
            max_entries=self.ccr_max_entries,
            max_bytes=self.ccr_max_bytes,
            ttl_hours=self.ccr_ttl_hours,
        )

    def update_from_response(self, usage: dict[str, Any]) -> None:
        if not isinstance(usage, dict):
            return
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        comp_tok = int(usage.get("completion_tokens") or 0)
        total_tok = int(usage.get("total_tokens") or 0)
        if comp_tok > 0:
            self.last_completion_tokens = comp_tok
        if total_tok > 0:
            self.last_total_tokens = total_tok
        # Ignore usage-less/zero-prompt responses so anti-thrash verification isn't cleared blindly
        if prompt_tok <= 0:
            return
        self.last_prompt_tokens = prompt_tok
        self.last_real_prompt_tokens = prompt_tok
        if self.threshold_tokens > 0 and self.last_prompt_tokens < self.threshold_tokens:
            self._ineffective_compression_count = 0
            self._anti_thrash_unblock_at = 0.0
        if self._verify_compaction_cleared_threshold and self.threshold_tokens > 0:
            if self.last_prompt_tokens >= self.threshold_tokens:
                self._ineffective_compression_count += 1
                if self._ineffective_compression_count >= _ANTI_THRASH_STRIKES:
                    self._anti_thrash_unblock_at = time.monotonic() + _ANTI_THRASH_RECOVERY_S
                logger.warning(
                    "Trimtok compaction did not clear threshold: %d >= %d (strikes=%d)",
                    self.last_prompt_tokens,
                    self.threshold_tokens,
                    self._ineffective_compression_count,
                )
            else:
                self._ineffective_compression_count = 0
                self._anti_thrash_unblock_at = 0.0

        self._verify_compaction_cleared_threshold = False
        self.awaiting_real_usage_after_compression = False

    def should_compress_info(self, prompt_tokens: Optional[int] = None) -> tuple[bool, Optional[str]]:
        """Return (should_compress, block_reason) with anti-thrash and backoff guards."""
        tokens = prompt_tokens if prompt_tokens is not None else self.last_prompt_tokens
        if self.threshold_tokens <= 0 or tokens < self.threshold_tokens:
            return False, None

        now_mono = time.monotonic()
        if self._structural_no_op_backoff_until > now_mono:
            rem = self._structural_no_op_backoff_until - now_mono
            return False, f"structural_backoff:{rem:.0f}"

        if self._ineffective_compression_count >= _ANTI_THRASH_STRIKES:
            if self._anti_thrash_unblock_at and now_mono >= self._anti_thrash_unblock_at:
                # Allow one probe after recovery window instead of blocking permanently
                self._ineffective_compression_count = _ANTI_THRASH_STRIKES - 1
                self._anti_thrash_unblock_at = 0.0
                return True, None
            return False, "ineffective"

        return True, None

    def should_compress(self, prompt_tokens: Optional[int] = None) -> bool:
        return self.should_compress_info(prompt_tokens)[0]

    def should_defer_preflight_to_real_usage(self, rough_tokens: int) -> bool:
        """Avoid re-compacting on a stale rough estimate right after a compaction pass."""
        if self.threshold_tokens <= 0 or rough_tokens < self.threshold_tokens:
            return False
        return self.awaiting_real_usage_after_compression

    def lift_structural_backoff_if_grown(self, msg_count: int) -> None:
        """Re-arm compaction once new messages have been appended after a structural no-op."""
        if self._structural_no_op_backoff_until > 0.0 and msg_count > self._structural_no_op_msg_count:
            self._structural_no_op_backoff_until = 0.0
            self._structural_no_op_msg_count = 0

    def on_session_reset(self) -> None:
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.last_real_prompt_tokens = 0
        self.last_compression_rough_tokens = 0
        self.compression_count = 0
        self.awaiting_real_usage_after_compression = False
        self._verify_compaction_cleared_threshold = False
        self._ineffective_compression_count = 0
        self._anti_thrash_unblock_at = 0.0
        self._structural_no_op_backoff_until = 0.0
        self._structural_no_op_msg_count = 0
        self._session_gen += 1
        self._session_refs.clear()

    def update_model(
        self,
        model: str,
        context_length: int,
        base_url: str = "",
        api_key: str = "",
        provider: str = "",
        api_mode: str = "",
        **kwargs: Any,
    ) -> None:
        self.context_length = int(context_length)
        if model:
            try:
                from .policy import model_family_of
            except ImportError:
                from trimtok.policy import model_family_of
            self.active_model_family = model_family_of(model) or ""
        base_pct = getattr(self, "_config_threshold_percent", self.threshold_percent)
        resolved_pct = base_pct
        try:
            from agent.context_compressor import resolve_model_threshold

            resolved_pct = resolve_model_threshold(
                model, getattr(self, "model_thresholds", {}), base_pct, provider
            )
        except Exception:
            if self.model_thresholds and model:
                low = model.lower()
                matches = [(k, v) for k, v in self.model_thresholds.items() if k.lower() in low]
                if matches:
                    matches.sort(key=lambda kv: len(kv[0]), reverse=True)
                    resolved_pct = float(matches[0][1])
        self.threshold_percent = float(resolved_pct)
        self.threshold_tokens = int(self.context_length * self.threshold_percent)

    # ------------------------------------------------------------------
    # Per-Request CCR FTS5 Auto-Hinting (`select_context`, cache-safe)
    # ------------------------------------------------------------------

    def _record_session_ref(self, ref: str, *, gen: Optional[int] = None) -> None:
        if not ref:
            return
        norm = ref if ref.startswith("#") else f"#{ref}"
        with self._state_lock:
            if gen is not None and gen != self._session_gen:
                return
            self._session_refs.add(norm)

    def _collect_session_refs(self, request_messages: list[dict[str, Any]]) -> set[str]:
        """Union of refs stashed by this engine and any Trimtok CCR refs in the request."""
        with self._state_lock:
            refs = set(self._session_refs)
        for msg in request_messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str) and ("[tt:" in content or "[@#c" in content):
                refs.update(_REF_RE.findall(content))
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    args_str = str((tc.get("function") or {}).get("arguments") or "")
                    if "tt_stashed_ref" in args_str:
                        refs.update(_REF_RE.findall(args_str))
        return refs

    def select_context(
        self,
        request_messages: list[dict[str, Any]],
        *,
        conversation_messages: Optional[list[dict[str, Any]]] = None,
        incoming_message: Optional[dict[str, Any]] = None,
        budget_tokens: int = 0,
    ) -> Optional[list[dict[str, Any]]]:
        """Inject a prompt-cache-safe 1-3 line CCR recall hint onto the trailing user turn.

        Returns None (byte-identical no-op) unless:
          1. This session has stashed/archived CCR refs,
          2. The trailing message in `request_messages` is a plain-text user turn (never mid-tool-loop,
             so the cached prefix before the latest user turn stays 100% intact), and
          3. High-signal technical terms in the user turn match session-scoped CCR entries via FTS5.
        """
        if not self.enable_auto_recall or not request_messages:
            return None

        last_msg = request_messages[-1]
        if not isinstance(last_msg, dict) or last_msg.get("role") != "user":
            return None
        user_text = last_msg.get("content")
        if (
            not isinstance(user_text, str)
            or len(user_text.strip()) < 8
            or _RECALL_MARKER in user_text
            or user_text.lstrip().startswith(_HANDOFF_PREFIX)
        ):
            return None

        session_refs = self._collect_session_refs(request_messages)
        if not session_refs:
            return None

        query_source = user_text
        if isinstance(incoming_message, dict) and isinstance(incoming_message.get("content"), str):
            query_source = incoming_message["content"]
        terms = _extract_recall_terms(query_source)
        if not terms:
            return None

        already_cited = set(_REF_RE.findall(user_text))
        # Aggregate per-term FTS5 hits (ccr.search ANDs multi-word queries, so per-term avoids 0-hit traps)
        scores: dict[str, list[Any]] = {}
        for term in terms:
            for hit in _search_ccr(term, limit=4, ttl_hours=self.ccr_ttl_hours):
                alias = str(hit.get("alias") or "")
                if not alias or alias not in session_refs or alias in already_cited:
                    continue
                raw_snip = _HTML_TAG_RE.sub("", str(hit.get("snippet") or ""))
                clean_snip = " ".join(raw_snip.split())[:80]
                rank = float(hit.get("rank") or 0.0)
                if alias not in scores:
                    scores[alias] = [1, rank, clean_snip]
                else:
                    scores[alias][0] += 1
                    scores[alias][1] = min(scores[alias][1], rank)

        if not scores:
            return None

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1][0], kv[1][1]))[:_MAX_RECALL_HITS]
        lines = [
            f"{_RECALL_MARKER} auto-hydrated excerpts from compacted session context (full text via trimtok_retrieve):"
        ]
        budget_left = _MAX_PAGE_IN_TOTAL_CHARS
        for alias, (_hits, _rank, snip) in ranked:
            excerpt = ""
            if budget_left >= 80:
                body = _get_ccr(alias, ttl_hours=self.ccr_ttl_hours)
                if body:
                    excerpt = _extract_page_in_excerpt(
                        body, terms, max_chars=min(_MAX_PAGE_IN_CHARS, budget_left)
                    )
            if excerpt:
                lines.append(f"- {alias}:\n{excerpt}")
                budget_left -= len(excerpt)
            elif snip:
                lines.append(f"- {alias}: {snip}")
            else:
                lines.append(f"- {alias}")
        lines[-1] += "]"

        out = list(request_messages)
        out[-1] = {**last_msg, "content": user_text + "\n\n" + "\n".join(lines)}
        return out

    # ------------------------------------------------------------------
    # Tier 0: Proactive deterministic tool-result prune (no LLM)
    # ------------------------------------------------------------------

    def prune_tool_results_only(
        self,
        messages: list[dict[str, Any]],
        current_tokens: Optional[int] = None,
        *,
        cold_cache: bool = False,
        turn_start: Optional[int] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Deterministically stash old fault-free tool results before full compaction."""
        if not messages:
            return messages, 0

        if not cold_cache:
            trigger = int(self.threshold_tokens * self.proactive_prune_ratio)
            if trigger <= 0 or current_tokens is None or current_tokens < trigger:
                return messages, 0

        head_boundary, tail_boundary = self._safe_boundaries(messages)
        if isinstance(turn_start, int) and 0 <= turn_start < len(messages):
            tail_boundary = min(tail_boundary, turn_start)
            tail_boundary = self._align_tail_boundary(messages, head_boundary, tail_boundary)
        if head_boundary >= tail_boundary:
            return messages, 0

        skill_names = _skill_view_names_by_call_id(messages)
        out: list[dict[str, Any]] = []
        pruned = 0
        reclaimed_chars = 0
        for i, msg in enumerate(messages):
            if head_boundary <= i < tail_boundary and msg.get("role") == "tool":
                content = msg.get("content", "")
                if self._should_stash(content):
                    stub = self._stash_tool_content(msg, content, skill_names=skill_names)
                    if stub is not None and len(stub) < len(content):
                        reclaimed_chars += len(content) - len(stub)
                        out.append({**msg, "content": stub})
                        pruned += 1
                        continue
            out.append(msg.copy())

        # Avoid busting a warm prompt cache for negligible savings
        if pruned == 0 or (not cold_cache and reclaimed_chars < self.min_stash_chars):
            return messages, 0
        return out, pruned

    # ------------------------------------------------------------------
    # Tier 1 + Tier 2: Full Hybrid Compaction
    # ------------------------------------------------------------------

    def compress(
        self,
        messages: list[dict[str, Any]],
        current_tokens: Optional[int] = None,
        focus_topic: Optional[str] = None,
        force: bool = False,
        memory_context: str = "",
    ) -> list[dict[str, Any]]:
        """Compact conversation history using 2-tier escalation (deterministic stash -> deterministic checkpoint)."""
        if not messages:
            return []

        messages, reasoning_dropped = self._drop_old_reasoning(messages)

        if force:
            self._structural_no_op_backoff_until = 0.0
            self._structural_no_op_msg_count = 0

        head_boundary, tail_boundary = self._safe_boundaries(messages)
        skill_names = _skill_view_names_by_call_id(messages)
        # A giant tool payload sitting in the protected tail must not be able to
        # freeze compaction (see `_oversized_tail_tool_start`).
        force_stash_from = self._oversized_tail_tool_start(messages, tail_boundary)

        # --- Tier 1: Deterministic zero-loss CCR stashing (skip if Tier 1 window is empty; still allow Tier 2!) ---
        if head_boundary < tail_boundary or force_stash_from < len(messages):
            tier1_msgs, tier1_changes = self._tier1_stash(
                messages,
                head_boundary,
                tail_boundary,
                skill_names=skill_names,
                force_stash_from=force_stash_from,
            )
        else:
            tier1_msgs, tier1_changes = messages, 0
        before_tokens = _estimate_messages_tokens(messages)
        after_tier1_tokens = _estimate_messages_tokens(tier1_msgs) if tier1_changes else before_tokens

        target_tokens = int(self.threshold_tokens * self.target_ratio) if self.threshold_tokens > 0 else 0
        # Account for system prompt / schema overhead if caller provided a larger current_tokens
        overhead = max(0, (current_tokens or 0) - before_tokens)
        effective_after_tier1 = after_tier1_tokens + overhead

        t2_head, t2_tail = self._tier2_boundaries(tier1_msgs)
        needs_tier2 = (
            (t2_tail - t2_head) >= 4
            and target_tokens > 0
            and (
                (current_tokens is not None and effective_after_tier1 >= target_tokens)
                or after_tier1_tokens >= target_tokens
                or (force and tier1_changes == 0)
            )
        )

        final_msgs = tier1_msgs
        compacted = tier1_changes > 0 or reasoning_dropped > 0
        tier2_msgs: Optional[list[dict[str, Any]]] = None
        tier2_state = "not_needed"

        # --- Tier 2: Deterministic deep compaction (structured checkpoint + CCR archive) ---
        if needs_tier2:
            tier2_msgs = self._tier2_compact_middle(
                tier1_msgs,
                head_boundary=t2_head,
                tail_boundary=t2_tail,
                skill_names=skill_names,
                focus_topic=focus_topic,
                memory_context=memory_context,
            )
            if tier2_msgs is not None:
                after_tier2_tokens = _estimate_messages_tokens(tier2_msgs)
                if after_tier2_tokens < after_tier1_tokens:
                    final_msgs = tier2_msgs
                    compacted = True
                    tier2_state = "applied"
                else:
                    tier2_state = "not_smaller"
            else:
                tier2_state = "returned_none"

        if not compacted:
            self._arm_structural_backoff(len(messages))
            self.last_compaction_diagnostics = {
                "reason": "no_progress",
                "messages": len(messages),
                "tokens_messages": before_tokens,
                "current_tokens": current_tokens,
                "threshold_tokens": self.threshold_tokens,
                "target_tokens": target_tokens,
                "tier1_window": [head_boundary, tail_boundary],
                "tier1_emergency_from": force_stash_from if force_stash_from < len(messages) else None,
                "tier1_changes": tier1_changes,
                "tier2_needed": bool(needs_tier2),
                "tier2_window": [t2_head, t2_tail],
                "tier2_state": tier2_state,
                "reasoning_dropped_chars": reasoning_dropped,
            }
            logger.info(
                "trimtok compaction produced no change: %s",
                json.dumps(self.last_compaction_diagnostics, ensure_ascii=False),
            )
            return messages

        self.last_compaction_diagnostics = None

        final_msgs = self._annotate_dead_refs(final_msgs)
        self.compression_count += 1
        self.last_compression_rough_tokens = _estimate_messages_tokens(final_msgs) + overhead
        self.awaiting_real_usage_after_compression = True
        self._verify_compaction_cleared_threshold = True
        self._structural_no_op_backoff_until = 0.0
        self._structural_no_op_msg_count = 0
        return final_msgs

    def _annotate_dead_refs(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Tag refs whose CCR original is gone, so the agent stops chasing ghosts.

        A stub outlives its original by weeks; measured 30 of 2,534 refs in active
        messages still resolved. Without this the model spends a turn on
        trimtok_retrieve and gets "not found or expired".
        """
        refs: set[str] = set()
        with self._state_lock:
            alive = set(self._session_refs)
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") == "user":
                continue  # never rewrite the user's own words
            content = msg.get("content")
            if not isinstance(content, str) or "#" not in content:
                continue
            for ref in _REF_RE.findall(content):
                if ref not in alive:
                    refs.add(ref)
            if len(refs) >= _MAX_REF_CHECKS:
                break
        if not refs:
            return messages
        try:
            from trimtok import ccr
        except ImportError:
            return messages
        dead: set[str] = set()
        for ref in refs:
            try:
                if ccr.get(ref, ttl_hours=self.ccr_ttl_hours) is None:
                    dead.add(ref)
            except Exception:
                return messages  # store unavailable: leave history untouched
        if not dead:
            return messages
        out: list[dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            if (
                not isinstance(content, str)
                or msg.get("role") == "user"
                or "#" not in content
            ):
                out.append(msg)
                continue
            new = content
            for ref in dead:
                new = new.replace(ref, f"{ref}(expired)")
            out.append({**msg, "content": new} if new != content else msg)
        return out

    def _drop_old_reasoning(
        self, messages: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], int]:
        """Drop reasoning from all but the last `_REASONING_KEEP_TURNS` assistant turns.

        Measured: 40.6% of active transcript chars are the model's own past thinking.
        Conclusions live in assistant content and tool results, so the chain is dead
        weight on every re-send; the current tool loop keeps its own reasoning.
        """
        idx = [
            i for i, m in enumerate(messages)
            if isinstance(m, dict)
            and m.get("role") == "assistant"
            and (m.get("reasoning") or m.get("reasoning_content"))
        ]
        if len(idx) <= _REASONING_KEEP_TURNS:
            return messages, 0
        drop = set(idx[: -_REASONING_KEEP_TURNS])
        out: list[dict[str, Any]] = []
        dropped = 0
        for i, m in enumerate(messages):
            if i in drop:
                dropped += len(m.get("reasoning") or "") + len(m.get("reasoning_content") or "")
                out.append({k: v for k, v in m.items() if k not in ("reasoning", "reasoning_content")})
            else:
                out.append(m)
        return out, dropped

    def _arm_structural_backoff(self, msg_count: int) -> None:
        self._structural_no_op_msg_count = msg_count
        self._structural_no_op_backoff_until = time.monotonic() + _STRUCTURAL_BACKOFF_S

    def _effective_protect_first_n(self, messages: list[dict[str, Any]]) -> int:
        """Decay head protection to 0 after the first compaction so opening turns don't fossilize."""
        if self.compression_count >= 1:
            return 0
        if messages and self.protect_first_n > 0:
            start = 1 if messages[0].get("role") == "system" else 0
            probe_end = min(len(messages), start + self.protect_first_n + 2)
            if any(_is_summary_message(m) for m in messages[start:probe_end]):
                return 0
        return self.protect_first_n

    def _safe_boundaries(self, messages: list[dict[str, Any]]) -> tuple[int, int]:
        """Compute (head_boundary, tail_boundary) for in-place Tier 1 stashing."""
        has_system = bool(messages) and messages[0].get("role") == "system"
        head_boundary = (1 if has_system else 0) + self.protect_first_n
        tail_boundary = max(head_boundary, len(messages) - self.protect_last_n)
        return head_boundary, tail_boundary

    def _tier2_boundaries(self, messages: list[dict[str, Any]]) -> tuple[int, int]:
        """Compute (head, tail) for Tier 2 folding using head decay and a token-budget tail."""
        has_system = bool(messages) and messages[0].get("role") == "system"
        head_raw = (1 if has_system else 0) + self._effective_protect_first_n(messages)
        tail_raw = self._find_token_budget_tail(messages, head_raw)
        return self._align_deletion_boundaries(messages, head_raw, tail_raw)

    def _find_token_budget_tail(self, messages: list[dict[str, Any]], head_boundary: int) -> int:
        """Select recent tail by token budget while always preserving the latest real user turn."""
        n = len(messages)
        if n <= head_boundary:
            return head_boundary

        if self.threshold_tokens <= 0:
            return max(head_boundary, n - self.protect_last_n)

        budget = int(self.threshold_tokens * self.tail_budget_ratio)
        if self.threshold_tokens >= 16_000:
            budget = max(4_000, min(32_000, budget))
        else:
            budget = max(512, budget)

        # Anchor: always keep the newest real (non-summary) user turn in the tail
        last_real_user = -1
        for i in range(n - 1, head_boundary - 1, -1):
            if messages[i].get("role") == "user" and not _is_summary_message(messages[i]):
                last_real_user = i
                break

        acc_tokens = 0
        cut = n
        for i in range(n - 1, head_boundary - 1, -1):
            msg_tokens = _estimate_message_tokens(messages[i])
            if cut < n and acc_tokens + msg_tokens > budget:
                # Guarantee at least the latest real user turn (or protect_last_n if no user turn)
                if last_real_user >= 0 and i >= last_real_user:
                    pass
                else:
                    break
            acc_tokens += msg_tokens
            cut = i

        # Ensure we keep at least 2 recent messages when possible
        min_tail_start = max(head_boundary, n - max(2, min(self.protect_last_n, 4)))
        if cut > min_tail_start and acc_tokens < budget:
            cut = min_tail_start
        return max(head_boundary, cut)

    @staticmethod
    def _align_deletion_boundaries(
        messages: list[dict[str, Any]], head_boundary: int, tail_boundary: int
    ) -> tuple[int, int]:
        """Align (head, tail) for Tier 2 message folding without orphaning tool_calls/tool pairs."""
        h = head_boundary
        while h < tail_boundary and messages[h].get("role") == "tool":
            h += 1
        t = tail_boundary
        while t > h and t < len(messages) and messages[t].get("role") == "tool":
            t -= 1
            if t > h and messages[t].get("role") == "assistant" and messages[t].get("tool_calls"):
                break
        return h, t

    @staticmethod
    def _align_tail_boundary(messages: list[dict[str, Any]], head_boundary: int, tail_boundary: int) -> int:
        """Ensure tail never starts with an orphaned tool result message."""
        while tail_boundary > head_boundary and tail_boundary < len(messages) and messages[tail_boundary].get("role") == "tool":
            tail_boundary -= 1
        return tail_boundary

    def _tier1_stash(
        self,
        messages: list[dict[str, Any]],
        head_boundary: int,
        tail_boundary: int,
        *,
        skill_names: Optional[dict[str, str]] = None,
        session_gen: Optional[int] = None,
        force_stash_from: Optional[int] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Deterministic CCR stashing for middle tool outputs, oversized tool_calls args, and user pastes.

        `force_stash_from` extends the stashable window into the protected tail for
        oversized tool payloads only (see `_oversized_tail_tool_start`). User
        messages are never stashed there: the live request must stay readable.
        """
        snames = skill_names if skill_names is not None else _skill_view_names_by_call_id(messages)
        out: list[dict[str, Any]] = []
        changes = 0
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                out.append(msg)
                continue
            in_window = head_boundary <= i < tail_boundary
            emergency = force_stash_from is not None and i >= force_stash_from
            if in_window or emergency:
                role = msg.get("role")
                if role == "tool":
                    content = msg.get("content", "")
                    if self._should_stash(content):
                        stub = self._stash_tool_content(
                            msg, content, skill_names=snames, session_gen=session_gen
                        )
                        if stub is not None and len(stub) < len(content):
                            out.append({**msg, "content": stub})
                            changes += 1
                            continue
                elif role == "assistant" and isinstance(msg.get("tool_calls"), list):
                    stashed_msg, n_args = self._stash_tool_call_args(msg, session_gen=session_gen)
                    if n_args > 0:
                        out.append(stashed_msg)
                        changes += n_args
                        continue
                elif role == "user" and in_window:
                    content = msg.get("content", "")
                    if self._should_stash_user(content):
                        stub = self._stash_user_content(content, session_gen=session_gen)
                        if stub is not None and len(stub) < len(content):
                            out.append({**msg, "content": stub})
                            changes += 1
                            continue
            out.append(msg.copy())
        return out, changes

    def _oversized_tail_tool_start(self, messages: list[dict[str, Any]], tail_boundary: int) -> int:
        """First tail index holding a tool payload too big to stay protected.

        `protect_last_n` is a message COUNT, so one giant tool result parked in the
        last few messages is protected in full and blocks every tier: Tier 1 has
        nothing to stash, Tier 2 cannot fold past it, `compress()` returns the
        transcript unchanged, the host logs "no progress", and the session dies at
        the context limit. Protection is a token budget, not a count.
        """
        if self.threshold_tokens <= 0:
            return len(messages)
        limit = max(self.emergency_single_tokens, int(self.threshold_tokens * self.emergency_single_ratio))
        for i in range(max(tail_boundary, 0), len(messages)):
            msg = messages[i]
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            if _estimate_message_tokens(msg) >= limit:
                return i
        return len(messages)

    def _stash_tool_content(
        self,
        msg: dict[str, Any],
        content: str,
        *,
        skill_names: Optional[dict[str, str]] = None,
        session_gen: Optional[int] = None,
    ) -> Optional[str]:
        tool_name = str(msg.get("name") or msg.get("tool_name") or "").strip()
        tool = tool_name.lower()
        if tool in _NEVER_STASH_TOOLS:
            return None
        multiple = _STASH_SIZE_MULTIPLE.get(tool, 1)
        if multiple > 1 and len(content) < self.min_stash_chars * multiple:
            return None
        ref = self._store_ccr(content)
        if not ref:
            return None
        self._record_session_ref(ref, gen=session_gen)
        lines = content.count("\n") + 1
        label = f"{tool_name} result" if tool_name else "tool result"
        preview = self._preview_line(content)
        stub = f"[tt:stashed {label} ({lines} lines, {len(content):,} chars) · trimtok_retrieve '{ref}']"
        if preview:
            stub += f"\nPreview: {preview}"
        tc_id = str(msg.get("tool_call_id") or "").strip()
        skill_name = (skill_names or {}).get(tc_id)
        if skill_name:
            stub += f"\n{_skill_pruned_marker(skill_name)}"
        return stub

    def _stash_tool_call_args(
        self, msg: dict[str, Any], *, session_gen: Optional[int] = None
    ) -> tuple[dict[str, Any], int]:
        """Stash oversized JSON tool_calls arguments (e.g. write_file/patch) to CCR as valid JSON stubs."""
        raw_tcs = msg.get("tool_calls") or []
        new_tcs: list[Any] = []
        stashed = 0
        for tc in raw_tcs:
            if not isinstance(tc, dict):
                new_tcs.append(tc)
                continue
            fn = tc.get("function")
            if isinstance(fn, dict):
                args_str = fn.get("arguments")
                if (
                    isinstance(args_str, str)
                    and len(args_str) >= self.min_args_stash_chars
                    and '"tt_stashed_ref"' not in args_str
                    and not (self.policy_enabled and _looks_secret_safe(args_str))
                ):
                    ref = self._store_ccr(args_str)
                    if ref:
                        fn_name = str(fn.get("name") or "tool")
                        stub_args = json.dumps(
                            {
                                "tt_stashed_ref": ref,
                                "tool": fn_name,
                                "chars": len(args_str),
                                "hint": self._preview_line(args_str, max_chars=80),
                                "retrieve": f"trimtok_retrieve '{ref}'",
                            },
                            ensure_ascii=False,
                        )
                        if len(stub_args) < len(args_str):
                            self._record_session_ref(ref, gen=session_gen)
                            tc_copy = dict(tc)
                            tc_copy["function"] = {**fn, "arguments": stub_args}
                            new_tcs.append(tc_copy)
                            stashed += 1
                            continue
            new_tcs.append(copy.deepcopy(tc))
        if stashed == 0:
            return msg, 0
        return {**msg, "tool_calls": new_tcs}, stashed

    def _should_stash_user(self, content: Any) -> bool:
        if not isinstance(content, str) or len(content) < self.min_user_stash_chars:
            return False
        if "[tt:stashed" in content or "[tt:checkpoint" in content or content.startswith("[CONTEXT COMPACTION"):
            return False
        if self.policy_enabled and _looks_secret_safe(content):
            return False
        return True

    def _stash_user_content(
        self, content: str, *, session_gen: Optional[int] = None
    ) -> Optional[str]:
        ref = self._store_ccr(content)
        if not ref:
            return None
        self._record_session_ref(ref, gen=session_gen)
        lines = content.count("\n") + 1
        head = content[:360].rstrip()
        tail = content[-180:].lstrip()
        return (
            f"{head}\n...\n{tail}\n"
            f"[tt:stashed user payload ({lines} lines, {len(content):,} chars) · trimtok_retrieve '{ref}']"
        )

    def _tier2_compact_middle(
        self,
        messages: list[dict[str, Any]],
        *,
        head_boundary: int,
        tail_boundary: int,
        skill_names: Optional[dict[str, str]] = None,
        focus_topic: Optional[str] = None,
        memory_context: str = "",
    ) -> Optional[list[dict[str, Any]]]:
        """Fold middle turns into a deterministic structured checkpoint + CCR ref."""
        h, t = self._align_deletion_boundaries(messages, head_boundary, tail_boundary)
        if h >= t:
            return None
        head = [m.copy() for m in messages[:h]]
        middle = messages[h:t]
        tail = [m.copy() for m in messages[t:]]
        if not middle:
            return None

        handoff_msg = self._build_handoff_message(
            middle,
            skill_names=skill_names,
            focus_topic=focus_topic,
            memory_context=memory_context,
        )
        if handoff_msg is None:
            return None
        return head + [handoff_msg] + tail

    def _build_handoff_message(
        self,
        middle: list[dict[str, Any]],
        *,
        skill_names: Optional[dict[str, str]] = None,
        focus_topic: Optional[str] = None,
        memory_context: str = "",
        session_gen: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Build the rolling/fresh handoff checkpoint message with CCR archive ref and Ghost-Skill markers."""
        if not middle:
            return None

        prior_summaries: list[str] = []
        new_turns: list[dict[str, Any]] = []
        for msg in middle:
            if _is_summary_message(msg):
                body = _extract_summary_body(str(msg.get("content") or ""))
                if body:
                    prior_summaries.append(body)
            else:
                new_turns.append(msg)

        serialized_middle = self._serialize_turns(middle)
        archive_ref = ""
        if not (self.policy_enabled and _looks_secret_safe(serialized_middle)):
            archive_ref = self._store_ccr(serialized_middle)
            self._record_session_ref(archive_ref, gen=session_gen)

        prior_summary = "\n\n---\n\n".join(prior_summaries) if prior_summaries else ""
        turns_to_summarize = new_turns if prior_summary else middle

        summary_body = self._build_deterministic_checkpoint(
            turns_to_summarize,
            prior_summary=prior_summary,
            focus_topic=focus_topic,
        )
        method = "deterministic"

        pruned_skills = self._collect_pruned_skills(middle, skill_names=skill_names)
        if pruned_skills:
            markers = "\n".join(f"- {_skill_pruned_marker(s)}" for s in pruned_skills)
            summary_body += f"\n\n## Pruned Skills\n{markers}"

        footer = f"[tt:checkpoint {len(middle)} messages compacted ({method})"
        if archive_ref:
            footer += f" · full history: trimtok_retrieve '{archive_ref}'"
        footer += "]"

        handoff_content = f"{_HANDOFF_PREFIX}\n\n{summary_body}\n\n{footer}"
        return {
            "role": "user",
            "content": handoff_content,
            "_compressed_summary": True,
        }

    @staticmethod
    def _collect_pruned_skills(
        middle: list[dict[str, Any]],
        *,
        skill_names: Optional[dict[str, str]] = None,
    ) -> list[str]:
        """Collect unique skill names whose instructions were dropped/pruned in `middle`."""
        snames = skill_names or {}
        found: list[str] = []
        for msg in middle:
            if msg.get("role") == "tool":
                tc_id = str(msg.get("tool_call_id") or "").strip()
                sname = snames.get(tc_id)
                if sname and sname not in found:
                    found.append(sname)
            content = msg.get("content")
            if isinstance(content, str) and _SKILL_PRUNED_MARKER_PREFIX in content:
                for m in _SKILL_PRUNED_MARKER_RE.findall(content):
                    if m and m not in found:
                        found.append(m)
            if len(found) >= _MAX_PRUNED_SKILL_MARKERS:
                break
        return found[:_MAX_PRUNED_SKILL_MARKERS]

    def _build_deterministic_checkpoint(
        self,
        middle: list[dict[str, Any]],
        *,
        prior_summary: str = "",
        focus_topic: Optional[str] = None,
    ) -> str:
        """Zero-LLM structured checkpoint extracting goals, conclusions, tools/files, symbols, errors, and #refs."""
        is_important = _load_is_important()
        user_goals: list[str] = []
        assistant_notes: list[str] = []
        tools_used: list[str] = []
        fault_lines: list[str] = []
        refs_seen: list[str] = []
        # Recency + frequency counters: key -> [weighted_hits, last_msg_idx]
        path_scores: dict[str, list[int]] = {}
        qty_scores: dict[str, list[int]] = {}
        sym_scores: dict[str, list[int]] = {}

        def _bump(store: dict[str, list[int]], key: str, msg_idx: int, weight: int = 1) -> None:
            entry = store.get(key)
            if entry is None:
                store[key] = [weight, msg_idx]
            else:
                entry[0] += weight
                entry[1] = msg_idx

        def _append_latest(items: list[str], value: str) -> None:
            if not value:
                return
            if value in items:
                items.remove(value)
            items.append(value)

        def _harvest_anchors(text: str, msg_idx: int, *, weight: int = 1) -> None:
            sample = text if len(text) <= 12_000 else (text[:6_000] + "\n" + text[-6_000:])
            for p in _PATH_RE.findall(sample):
                if len(p) <= 140:
                    _bump(path_scores, p, msg_idx, weight=weight)
            for q in _QTY_RE.findall(sample):
                clean_q = q.strip()
                if clean_q:
                    _bump(qty_scores, clean_q, msg_idx, weight=weight)
            for sym in _SYMBOL_RE.findall(sample):
                if 12 <= len(sym) <= 64:
                    _bump(sym_scores, sym, msg_idx, weight=weight)

        total_msgs = max(len(middle), 1)
        for msg_idx, msg in enumerate(middle):
            role = msg.get("role")
            content = msg.get("content")
            text = content if isinstance(content, str) else ""

            for ref in _REF_RE.findall(text):
                _append_latest(refs_seen, ref)

            if role == "user" and text.strip():
                snippet = self._preview_line(text, max_chars=160)
                _append_latest(user_goals, snippet)
                _harvest_anchors(text, msg_idx, weight=3)
            elif role == "assistant":
                if text.strip():
                    snippet = self._preview_line(text, max_chars=160)
                    _append_latest(assistant_notes, snippet)
                    _harvest_anchors(text, msg_idx, weight=2)
                for tc in msg.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        fn = tc.get("function") or {}
                        tname = str(fn.get("name") or "").strip()
                        if tname:
                            _append_latest(tools_used, tname)
                        args_str = str(fn.get("arguments") or "")
                        for p in _PATH_RE.findall(args_str):
                            if len(p) <= 140:
                                _bump(path_scores, p, msg_idx, weight=3)
                        for ref in _REF_RE.findall(args_str):
                            _append_latest(refs_seen, ref)
            elif role == "tool" and text:
                for idx, ln in enumerate(text.splitlines()):
                    if idx >= 400:
                        break
                    if is_important(ln):
                        clean = " ".join(ln.strip().split())[:160]
                        _append_latest(fault_lines, clean)
                _harvest_anchors(text, msg_idx, weight=1)

        def _rank_top(store: dict[str, list[int]], limit: int) -> list[str]:
            # Balance recurrence (weighted hits) with recency (last_msg_idx / total_msgs).
            ranked = sorted(
                store.items(),
                key=lambda kv: (kv[1][0] * 2.0 + (kv[1][1] / total_msgs) * 3.0, kv[1][1]),
                reverse=True,
            )
            return [k for k, _ in ranked[:limit]]

        user_goals = user_goals[-40:]
        assistant_notes = assistant_notes[-40:]
        tools_used = tools_used[-16:]
        fault_lines = fault_lines[-40:]
        refs_seen = refs_seen[-20:]
        paths_seen = _rank_top(path_scores, 48)
        key_values = _rank_top(qty_scores, 24)
        key_symbols = _rank_top(sym_scores, 48)

        sections: list[str] = []
        if focus_topic:
            sections.append(f"## Focus\n- {focus_topic}")
        if prior_summary:
            # Preserve bounded carry-forward of prior checkpoint when rolling deterministically
            sections.append("## Prior Checkpoint\n" + prior_summary[:1200].strip())
        if user_goals:
            sections.append("## User Requests\n" + "\n".join(f"- {g}" for g in user_goals))
        if assistant_notes:
            sections.append("## Progress & Decisions\n" + "\n".join(f"- {n}" for n in assistant_notes))
        if tools_used or paths_seen:
            bits = []
            if tools_used:
                bits.append(f"- Tools: {', '.join(tools_used)}")
            if paths_seen:
                bits.append(f"- Files: {', '.join(paths_seen)}")
            sections.append("## Workspace Activity\n" + "\n".join(bits))
        if key_symbols:
            sections.append("## Key Symbols\n- " + ", ".join(key_symbols))
        if fault_lines:
            sections.append("## Errors Observed\n" + "\n".join(f"- {f}" for f in fault_lines))
        if key_values:
            sections.append("## Key Values\n" + "\n".join(f"- {v}" for v in key_values))
        if refs_seen:
            sections.append("## Retrievable CCR Refs\n- " + ", ".join(refs_seen))
        return "\n\n".join(sections) if sections else "## Summary\n- Earlier conversation turns compacted."

    @staticmethod
    def _serialize_turns(messages: list[dict[str, Any]]) -> str:
        """Render message dicts into a clean readable transcript for CCR archival and summarization."""
        blocks: list[str] = []
        for idx, msg in enumerate(messages, 1):
            role = str(msg.get("role") or "unknown").upper()
            name = msg.get("name") or msg.get("tool_name")
            header = f"[{idx}] {role}" + (f" ({name})" if name else "")
            parts = [header]
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                parts.append(content.strip())
            elif isinstance(content, list):
                text_bits = [str(p.get("text")) for p in content if isinstance(p, dict) and p.get("text")]
                if text_bits:
                    parts.append("\n".join(text_bits))
            tcs = msg.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                tc_lines = []
                for tc in tcs:
                    if isinstance(tc, dict):
                        fn = tc.get("function") or {}
                        tc_lines.append(f"  -> {fn.get('name', 'tool')}({str(fn.get('arguments', ''))[:400]})")
                if tc_lines:
                    parts.append("\n".join(tc_lines))
            blocks.append("\n".join(parts))
        return "\n\n---\n\n".join(blocks)

    @staticmethod
    def _preview_line(content: str, max_chars: int = 80) -> str:
        """Extract a compact first-line hint so the agent knows what #ref contains."""
        for raw_ln in content.splitlines()[:8]:
            s = " ".join(raw_ln.strip().split())
            if not s or s.startswith("[tt:legend]"):
                continue
            if len(s) > max_chars:
                return s[: max_chars - 3] + "..."
            return s
        return ""

    def _should_stash(self, content: Any) -> bool:
        """Only a large, already-stashed-free, fault-free tool result is worth a round trip.

        A result the agent is debugging (a traceback it just caused) must stay
        readable: stashing it hides the one line it needs and costs a retrieval.
        """
        if not isinstance(content, str) or len(content) < self.min_stash_chars:
            return False
        if content.startswith("[tt:stashed"):
            return False
        if self.policy_enabled and _looks_secret_safe(content):
            return False
        is_important = _load_is_important()
        for idx, line in enumerate(content.splitlines()):
            if idx >= self.fault_scan_lines:
                return True
            if is_important(line):
                return False
        return True

    def clone_for_agent(self) -> TrimtokContextEngine:
        """Create an isolated engine instance for an agent/subagent."""
        cloned = TrimtokContextEngine(
            context_length=self.context_length,
            threshold_percent=self.threshold_percent,
            protect_first_n=self.protect_first_n,
            protect_last_n=self.protect_last_n,
            min_stash_chars=self.min_stash_chars,
            fault_scan_lines=self.fault_scan_lines,
            target_ratio=self.target_ratio,
            min_args_stash_chars=self.min_args_stash_chars,
            min_user_stash_chars=self.min_user_stash_chars,
            proactive_prune_ratio=self.proactive_prune_ratio,
            tail_budget_ratio=self.tail_budget_ratio,
            enable_auto_recall=self.enable_auto_recall,
            policy_enabled=self.policy_enabled,
            ccr_max_entries=self.ccr_max_entries,
            ccr_max_bytes=self.ccr_max_bytes,
            ccr_ttl_hours=self.ccr_ttl_hours,
        )
        cloned._config_threshold_percent = self._config_threshold_percent
        cloned.active_model_family = self.active_model_family
        cloned.model_thresholds = dict(self.model_thresholds)
        cloned.threshold_tokens = self.threshold_tokens
        cloned.last_prompt_tokens = self.last_prompt_tokens
        cloned.last_completion_tokens = self.last_completion_tokens
        cloned.last_total_tokens = self.last_total_tokens
        cloned.last_real_prompt_tokens = self.last_real_prompt_tokens
        with self._state_lock:
            cloned._session_refs = set(self._session_refs)
        return cloned
