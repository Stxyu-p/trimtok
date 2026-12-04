"""The codebase map must respect a wall-clock cap and still return a usable map."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from trimtok.codemap import build_codebase_map


def _tree(root: Path, n: int) -> None:
    for i in range(n):
        d = root / f"pkg{i % 12}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"mod{i}.py").write_text(
            f"import os\n\nclass C{i}:\n    def m(self):\n        return {i}\n", encoding="utf-8")


class CodemapDeadlineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _tree(self.root, 240)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_tripped_deadline_still_returns_a_map(self) -> None:
        t0 = time.perf_counter()
        out = build_codebase_map(root=self.root, budget_chars=1500, max_ms=1)
        elapsed = time.perf_counter() - t0
        self.assertTrue(out, "a tripped deadline must still emit the minimum scan")
        self.assertLess(elapsed, 2.0)

    def test_no_deadline_is_unchanged(self) -> None:
        out = build_codebase_map(root=self.root, budget_chars=1500)
        self.assertTrue(out)
        self.assertIn("pkg", out)

    def test_budget_still_wins(self) -> None:
        out = build_codebase_map(root=self.root, budget_chars=400, max_ms=0)
        self.assertLessEqual(len(out), 400 + 200)


if __name__ == "__main__":
    unittest.main()
