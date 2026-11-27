"""Regression tests for oversized tool payloads parked in the protected tail.

`protect_last_n` is a message COUNT. One giant tool result in the last few
messages used to be protected in full, which left every tier with nothing to do:
`compress()` returned the transcript unchanged, Hermes logged "Compression made
no progress", and the session died at the context limit. These tests pin the
token-budget escape hatch (`_oversized_tail_tool_start`).
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest

os.environ.setdefault("TRIMTOK_DATA_DIR", tempfile.mkdtemp(prefix="tt-emergency-"))

import trimtok.ccr as ccr  # noqa: E402
from trimtok.context_engine import (  # noqa: E402
    TrimtokContextEngine,
    _estimate_messages_tokens,
)

GIANT = "NOISE LINE OUTPUT\n" * 111_111  # ~2.0M chars, ~500k tokens


def _session(giant_at_end: bool = True, tail_user: str | None = None) -> list[dict]:
    msgs: list[dict] = [{"role": "system", "content": "S" * 4_000}]
    for i in range(60):
        if i % 4 == 0:
            msgs.append({"role": "user", "content": f"question {i}: " + "context " * 200})
        elif i % 4 == 1:
            msgs.append(
                {
                    "role": "assistant",
                    "content": "thinking " * 300,
                    "tool_calls": [
                        {"id": f"c{i}", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
                    ],
                }
            )
        else:
            msgs.append(
                {"role": "tool", "tool_call_id": f"c{i}", "name": "terminal", "content": f"[tt:terminal hidden=850 #c2{i}]"}
            )
    giant = {"role": "tool", "tool_call_id": "giant", "name": "terminal", "content": GIANT}
    msgs.append(giant)
    if not giant_at_end:
        msgs.append({"role": "assistant", "content": "read the giant output", "tool_calls": [
            {"id": "after", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
        ]})
        msgs.append({"role": "tool", "tool_call_id": "after", "name": "terminal", "content": "ok"})
    if tail_user:
        msgs.append({"role": "user", "content": tail_user})
    return msgs


def _engine() -> TrimtokContextEngine:
    return TrimtokContextEngine(context_length=1_000_000, threshold_percent=0.50)


class OversizedTailTest(unittest.TestCase):
    def test_giant_tool_result_at_end_is_stashed_not_protected(self):
        msgs = _session()
        before = _estimate_messages_tokens(msgs)
        out = _engine().compress(msgs, current_tokens=before)
        after = _estimate_messages_tokens(out)
        self.assertLess(after, before * 0.25, f"expected deep shrink, got {before} -> {after}")

    def test_giant_stub_keeps_a_retrievable_ref(self):
        msgs = _session()
        out = _engine().compress(msgs, current_tokens=_estimate_messages_tokens(msgs))
        stub = [m for m in out if m.get("role") == "tool"][-1]["content"]
        self.assertIn("[tt:stashed", stub)
        match = re.search(r"#(c[0-9A-Za-z]+)", stub)
        self.assertIsNotNone(match, f"stub carries no ref: {stub[:120]}")
        self.assertEqual(ccr.get(match.group(1)), GIANT)

    def test_giant_not_at_the_end_still_stashed(self):
        msgs = _session(giant_at_end=False)
        before = _estimate_messages_tokens(msgs)
        out = _engine().compress(msgs, current_tokens=before)
        self.assertLess(_estimate_messages_tokens(out), before * 0.25)

    def test_live_user_request_is_never_emergency_stashed(self):
        request = "latest instruction from the user " * 300
        msgs = _session(tail_user=request)
        out = _engine().compress(msgs, current_tokens=_estimate_messages_tokens(msgs))
        last_user = [m for m in out if m.get("role") == "user"][-1]["content"]
        self.assertEqual(last_user, request)

    def test_small_tail_is_still_protected_without_emergency(self):
        """No giant payload -> the count-based tail protection is untouched."""
        msgs = _session(giant_at_end=False)
        msgs = [m for m in msgs if "NOISE LINE OUTPUT" not in str(m.get("content", ""))]
        msgs.append({"role": "tool", "tool_call_id": "small", "name": "terminal", "content": "small result\n" * 40})
        tail = [dict(m) for m in msgs[-6:]]
        out = _engine().compress(msgs, current_tokens=_estimate_messages_tokens(msgs))
        self.assertEqual([m.get("content") for m in out[-6:]], [m.get("content") for m in tail])


class NoProgressDiagnosticsTest(unittest.TestCase):
    def test_no_progress_records_why(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        engine = _engine()
        out = engine.compress(msgs, current_tokens=100)
        self.assertEqual(out, msgs)
        diag = engine.last_compaction_diagnostics
        self.assertIsNotNone(diag)
        self.assertEqual(diag["reason"], "no_progress")
        self.assertEqual(diag["messages"], 3)
        self.assertIn("tier2_state", diag)
        self.assertIn("tier1_window", diag)

    def test_diagnostics_cleared_after_success(self):
        engine = _engine()
        engine.compress([{"role": "user", "content": "hi"}], current_tokens=10)
        self.assertIsNotNone(engine.last_compaction_diagnostics)
        msgs = _session()
        engine.compress(msgs, current_tokens=_estimate_messages_tokens(msgs))
        self.assertIsNone(engine.last_compaction_diagnostics)


if __name__ == "__main__":
    unittest.main()
