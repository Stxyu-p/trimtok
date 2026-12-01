"""Guards added after the 27 Nov - 1 Dec production telemetry review.

- net-gain floor: a fold that saves <150 chars ships the original untouched
- prose keep floor: a skeleton that keeps <25% of a doc is not a summary
- sectioned fold: mixed `=== a ===` output folds per section, faults preserved
- TOON legend: full once per session, compact after
"""

import os
import sys
import tempfile
import random
import string
from pathlib import Path as _Path

_OWN_TMP_DIR = tempfile.mkdtemp(prefix="trimtok-test-floor-") if "TRIMTOK_DATA_DIR" not in os.environ else None
if _OWN_TMP_DIR:
    os.environ["TRIMTOK_DATA_DIR"] = _OWN_TMP_DIR

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trimtok import _finalize
from trimtok.pruners import fold_sections, fold_text_structure
from trimtok.dedup import _toon_legend
from trimtok.signals import LEGEND_TOON


def test_small_gain_ships_original():
    stats = {"gate": "ok", "saved_chars": 40, "before_chars": 1000, "after_chars": 960}
    assert _finalize("x" * 1000, "x" * 960, stats, None, {}) is None
    assert stats["gate"] == "reverted_gate" and stats["reason"] == "no_gain"
    assert stats["after_chars"] == 1000


def test_big_gain_still_ships(monkeypatch):
    monkeypatch.setenv("TRIMTOK_DATA_DIR", _OWN_TMP_DIR or os.environ["TRIMTOK_DATA_DIR"])
    stats = {"gate": "ok", "saved_chars": 400, "before_chars": 1000, "after_chars": 600}
    out = _finalize("y" * 1000, "y" * 600, stats, None, {})
    assert out is not None and len(out) < 1000
    assert stats["gate"] == "ok"


def test_lossless_tier0_skips_floor():
    stats = {"gate": "ok", "lossless_tier0": True, "saved_chars": 5,
             "before_chars": 900, "after_chars": 895}
    assert _finalize("z" * 900, "z" * 895, stats, None, {}) is not None


def test_prose_fold_refuses_table_of_contents():
    # One giant prose run, no headings: keeping 2 lines would be a deletion.
    body = " ".join("word%d" % i for i in range(1800))
    doc = "\n".join(body[i:i + 70] for i in range(0, len(body), 70))
    assert len(doc) > 9000
    out, saved = fold_text_structure(doc, ref="#r")
    assert out == doc and saved == 0


def test_prose_fold_keeps_structured_doc():
    sections = []
    for i in range(12):
        body = "\n".join(f"detail {i}-{j} " + "filler text here" * 3 for j in range(20))
        sections.append(f"## Section {i}\n{body}")
    doc = "\n\n".join(sections)
    out, saved = fold_text_structure(doc, ref="#r")
    assert saved > 0 and len(out) >= int(0.15 * len(doc))


def test_jsonl_fold_is_exempt_from_keep_floor():
    # Data-shaped payloads: shape sampling is the summary, so a hard cut stands.
    rows = [f'{i}|{{"ts": {1792932070 + i}, "hook": "terminal", "gate": "ok", "n": {i}}}'
            for i in range(300)]
    text = "\n".join(rows)
    out, saved = fold_text_structure(text, ref="#r")
    assert saved > 0
    assert len(out) < int(0.15 * len(text))


def _random_lines(n, seed=7):
    rnd = random.Random(seed)
    alphabet = string.ascii_lowercase + "  .,;:/_"
    return ["".join(rnd.choice(alphabet) for _ in range(40)).strip() for _ in range(n)]


def test_sections_fold_middle_and_keep_faults():
    lines = ["=== help ==="] + _random_lines(40)
    lines += ["=== config ==="] + _random_lines(30, seed=8)
    lines += ["=== run ==="] + _random_lines(20, seed=9)
    lines += ["ERROR: boom in step 7", "=== end ==="]
    text = "\n".join(lines)
    folded = fold_sections(text)
    assert folded is not None
    out, hidden, omitted = folded
    assert omitted > 0 and hidden == 0
    joined = "\n".join(out)
    assert "ERROR: boom in step 7" in joined
    assert len(joined) < len(text)
    assert len(joined) >= int(0.20 * len(text))


def test_sections_need_two_headers():
    assert fold_sections("\n".join(_random_lines(60))) is None


def test_toon_legend_shrinks_after_first_table():
    first = _toon_legend("legend-test-session")
    second = _toon_legend("legend-test-session")
    assert first == LEGEND_TOON
    assert second != LEGEND_TOON and second.startswith("[tt:legend]")
    assert len(second) < len(first)
