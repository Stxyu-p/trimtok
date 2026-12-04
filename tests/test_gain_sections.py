"""`trimtok gain` must show its own cost, binary invariants, and a sensitivity band."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from trimtok.report import gain_summary


def _row(**kw):
    base = {"ts": 1_800_000_000.0, "hook": "terminal", "gate": "ok", "shape": "repeat",
            "cmd": "git status", "version": "9.9.9"}
    base.update(kw)
    return base


class GainSectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "usage.jsonl"
        rows = [
            _row(before=100_000, after=20_000, saved=80_000),
            _row(before=50_000, after=10_000, saved=40_000),
            # >= the 100k host cap: counted as spill risk
            _row(before=200_000, after=120_000, saved=80_000),
            # surrogate sanitiser fired
            _row(before=10_000, after=2_000, saved=8_000, surrogate_clean=True),
        ]
        self.path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_overhead_and_payback(self) -> None:
        out = gain_summary(self.path)
        self.assertIn("fixed overhead", out)
        self.assertIn("mcp schemas", out)
        self.assertIn("breaks even after", out)

    def test_invariants(self) -> None:
        out = gain_summary(self.path)
        self.assertIn("invariants:", out)
        self.assertIn("spill risk", out)
        self.assertIn("surrogate cleans: 1", out)

    def test_sensitivity_band(self) -> None:
        out = gain_summary(self.path)
        self.assertIn("sensitivity", out)
        for cpt in ("3 c/t", "3.5 c/t", "4 c/t"):
            self.assertIn(cpt, out)
        # lower chars-per-token must report more tokens for the same savings
        line = next(l for l in out.splitlines() if "3 c/t" in l)
        toks = [int(part.split("=")[1].split("tok")[0].replace(",", "").strip())
                for part in line.split("·")]
        self.assertGreater(toks[0], toks[-1])

    def test_no_usage_is_still_graceful(self) -> None:
        empty = Path(self.tmp.name) / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        self.assertIn("no usage logged", gain_summary(empty))


class TelemetryFlagTest(unittest.TestCase):
    """The `surrogate cleans` counter is only real if the flag is actually logged."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "usage.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_flag_reaches_usage_rows(self) -> None:
        from unittest.mock import patch

        import trimtok

        stats = {"gate": "ok", "kind": "text", "surrogate_clean": True}
        with patch.object(trimtok, "_usage_path", return_value=self.path):
            trimtok._usage_terminal("npm test", "x" * 100, stats, None)
            trimtok._usage_tool("read_file", "x" * 100, stats, None)

        rows = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r.get("surrogate_clean") is True for r in rows))

    def test_flag_absent_when_clean(self) -> None:
        from unittest.mock import patch

        import trimtok

        with patch.object(trimtok, "_usage_path", return_value=self.path):
            trimtok._usage_terminal("npm test", "x" * 100, {"gate": "ok"}, None)

        row = json.loads(self.path.read_text(encoding="utf-8").strip())
        self.assertFalse(row.get("surrogate_clean"))


if __name__ == "__main__":
    unittest.main()
