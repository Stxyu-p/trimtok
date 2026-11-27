"""Offline guarantee: compaction must never need a model or a network.

The engine shipped with `llm_summary`/`prepare_ahead` on by default, so a
deterministic, local compressor quietly called Hermes's auxiliary LLM (a paid
OpenRouter lane in production) every time it compacted. These tests pin the
offline default: with the flags off, no auxiliary client is ever touched and the
deterministic structured checkpoint is what lands in the transcript.
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest

os.environ.setdefault("TRIMTOK_DATA_DIR", tempfile.mkdtemp(prefix="tt-offline-"))

from trimtok.context_engine import (  # noqa: E402
    TrimtokContextEngine,
    _estimate_messages_tokens,
)


def _session(turns: int = 40) -> list[dict]:
    msgs: list[dict] = [{"role": "system", "content": "sys"}]
    for i in range(turns):
        msgs.append({"role": "user", "content": f"fix the bug in app/lane_{i}.py please"})
        msgs.append(
            {
                "role": "assistant",
                "content": "on it",
                "tool_calls": [
                    {"id": f"c{i}", "type": "function", "function": {"name": "terminal", "arguments": '{"command":"pytest -q"}'}}
                ],
            }
        )
        body = (
            "FAILED tests/test_lane.py::test_case - AssertionError: expected 3 got 4\n" * 5
            if i % 7 == 0
            else "ok\n" * 200
        )
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "name": "terminal", "content": body})
    msgs.append({"role": "user", "content": "summarize"})
    return msgs


class _ExplodingAuxClient(types.ModuleType):
    """Stands in for agent.auxiliary_client: any use fails the test."""

    def __getattr__(self, item):
        raise AssertionError(f"offline engine touched agent.auxiliary_client.{item}")


class OfflineDefaultTest(unittest.TestCase):
    def setUp(self):
        self._saved = sys.modules.get("agent.auxiliary_client")
        sys.modules["agent.auxiliary_client"] = _ExplodingAuxClient("agent.auxiliary_client")

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("agent.auxiliary_client", None)
        else:
            sys.modules["agent.auxiliary_client"] = self._saved

    def test_no_llm_flags_exist_anymore(self):
        """The LLM knobs are gone, not merely defaulted off: there is nothing to re-enable."""
        engine = TrimtokContextEngine()
        for dead in ("enable_llm_summary", "enable_prepare_ahead", "prepare_ahead_ratio"):
            self.assertFalse(hasattr(engine, dead), f"{dead} should have been deleted")

    def test_engine_does_not_override_on_turn_complete(self):
        """No background summarizer hook: Hermes skips it entirely when it is not overridden."""
        self.assertNotIn("on_turn_complete", TrimtokContextEngine.__dict__)

    def test_compaction_runs_without_any_model(self):
        msgs = _session()
        before = _estimate_messages_tokens(msgs)
        engine = TrimtokContextEngine(context_length=8_000, threshold_percent=0.50)
        out = engine.compress(msgs, current_tokens=before)
        after = _estimate_messages_tokens(out)
        self.assertLess(after, before * 0.5, f"expected a fold, got {before} -> {after}")
        handoff = [m for m in out if m.get("_compressed_summary")]
        self.assertEqual(len(handoff), 1)
        self.assertIn("(deterministic)", handoff[0]["content"])

    def test_checkpoint_keeps_errors_and_a_retrieval_ref(self):
        msgs = _session()
        engine = TrimtokContextEngine(context_length=8_000, threshold_percent=0.50)
        out = engine.compress(msgs, current_tokens=_estimate_messages_tokens(msgs))
        content = [m for m in out if m.get("_compressed_summary")][0]["content"]
        self.assertIn("## Errors Observed", content)
        self.assertIn("AssertionError", content)
        self.assertIn("trimtok_retrieve '#", content)

if __name__ == "__main__":
    unittest.main()
