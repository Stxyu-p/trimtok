"""`trimtok cost` must charge trimtok for its own overhead and retrieval."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from trimtok.cost import net_report, render

OVERHEAD = 7_040  # schema + map chars


def _write(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _fold(ts: int, saved: int) -> dict:
    return {"ts": ts, "hook": "terminal", "gate": "ok", "saved": saved, "ms": 4.0}


class CostTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.usage = self.dir / "usage.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _db(self, sessions: int) -> Path:
        db = self.dir / "state.db"
        con = sqlite3.connect(db)
        con.execute("create table session_model_usage (session_id text, first_seen real, last_seen real)")
        for i in range(sessions):
            con.execute("insert into session_model_usage values (?,?,?)", (f"s{i}", 1_800_000_000.0, 1_800_000_600.0))
        con.commit()
        con.close()
        return db

    def test_overhead_is_subtracted_per_session(self) -> None:
        _write(self.usage, [_fold(1_800_000_100, 40_000)])
        r = net_report(self.usage, db_path=self._db(2), cpt=4.0)
        self.assertEqual(r["sessions_active"], 2)
        self.assertAlmostEqual(r["saved_tok"], 10_000)
        self.assertAlmostEqual(r["overhead_tok"], OVERHEAD * 2 / 4.0)
        self.assertAlmostEqual(r["net_tok"], 10_000 - OVERHEAD * 2 / 4.0)

    def test_retrieval_is_subtracted(self) -> None:
        _write(self.usage, [
            _fold(1_800_000_100, 8_000),
            {"ts": 1_800_000_110, "hook": "retrieve", "hit": True},
            {"ts": 1_800_000_111, "hook": "retrieve_out", "chars": 4_000},
        ])
        r = net_report(self.usage, db_path=self._db(1), cpt=4.0)
        self.assertEqual(r["retrieves"], 1)
        self.assertAlmostEqual(r["retrieved_tok"], 1_000)
        self.assertAlmostEqual(r["net_tok"], 2_000 - OVERHEAD / 4.0 - 1_000)

    def test_net_can_be_negative(self) -> None:
        _write(self.usage, [_fold(1_800_000_100, 400)])
        r = net_report(self.usage, db_path=self._db(1), cpt=4.0)
        self.assertLess(r["net_tok"], 0)

    def test_without_state_db_overhead_is_not_invented(self) -> None:
        _write(self.usage, [_fold(1_800_000_100, 8_000)])
        r = net_report(self.usage, db_path=None, cpt=4.0)
        self.assertIsNone(r["sessions_active"])
        self.assertEqual(r["overhead_tok"], 0.0)
        self.assertAlmostEqual(r["net_tok"], 2_000)
        self.assertIn("no state.db", render(r))

    def test_render_shows_net_and_non_token_costs(self) -> None:
        _write(self.usage, [_fold(1_800_000_100, 8_000)])
        out = render(net_report(self.usage, db_path=self._db(1), cpt=4.0))
        self.assertIn("= NET", out)
        self.assertIn("NOT IN NET", out)
        self.assertIn("CPU", out)


if __name__ == "__main__":
    unittest.main()
