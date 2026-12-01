"""Guards for eval/retention_bench.py: the three-way anchor verdict."""

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _load():
    path = ROOT / "eval" / "retention_bench.py"
    spec = importlib.util.spec_from_file_location("retention_bench", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rb = _load()


def test_anchors_are_deterministic_and_include_error_line():
    text = "\n".join([f"2026-12-01 INFO step {i} handled job_{i}_abcdef" for i in range(20)])
    text += "\nERROR: boom at /var/log/worker_9931.sock"
    a1 = rb.anchors(text)
    a2 = rb.anchors(text)
    assert a1 == a2
    needles = [n for _, n in a1]
    assert any("ERROR: boom" in n for n in needles)
    assert any("step 10" in n for n in needles)  # mid line
    assert len(needles) == len(set(needles))


def test_verdict_verbatim_when_visible():
    assert rb.classify("needle-123", "x needle-123 y", "orig", lambda r: None) == "verbatim"


def test_verdict_in_ref_when_recoverable():
    store = {"#cABC": "the original body with needle-123 inside"}
    got = rb.classify("needle-123", "[tt:tool saved=9 #cABC]", "orig", lambda r: store.get(r))
    assert got == "in_ref"


def test_verdict_lost_when_ref_does_not_resolve():
    got = rb.classify("needle-123", "[tt:tool saved=9 #cABC]", "orig", lambda r: None)
    assert got == "lost"


def test_verdict_lost_when_nothing_kept():
    assert rb.classify("needle-123", "nothing here", "orig", lambda r: None) == "lost"
