"""HEAD_TAIL must start folding where the host stops inlining, not at 100_000."""
from __future__ import annotations

import os
import random
import string
import unittest

from trimtok import dedup
from trimtok.dedup import _fold_headtail, host_result_chars, set_host_result_chars

ENV = dedup._HT_MIN_CHARS_ENV
# Per-result caps Hermes resolves from the model's context window.
CAP_65K = 39_321
CAP_128K = 76_800
CAP_LARGE = 100_000  # 100_001 spills


def _doc(n_chars: int, width: int = 48, seed: int = 7) -> str:
    """Deterministic non-repeating doc, >70 lines, exactly n_chars long.

    Random letters (not rotated words) so no template/shingle group forms upstream
    and the payload actually reaches the HEAD_TAIL stage.
    """
    rnd = random.Random(seed)
    alphabet = string.ascii_lowercase + " "
    lines: list[str] = []
    total = 0
    while total < n_chars:
        lines.append("".join(rnd.choices(alphabet, k=width)))
        total += width + 1
    text = "\n".join(lines)
    if len(text) < n_chars:
        text += "z" * (n_chars - len(text))
    return text[:n_chars]


class HostResultCharsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = os.environ.get(ENV)
        os.environ.pop(ENV, None)
        set_host_result_chars(None)

    def tearDown(self) -> None:
        set_host_result_chars(None)
        if self._env is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = self._env

    def test_default_when_unset(self) -> None:
        self.assertEqual(host_result_chars(), CAP_LARGE)

    def test_env_overrides_default(self) -> None:
        for cap in (CAP_65K, CAP_128K, 100_001):
            os.environ[ENV] = str(cap)
            self.assertEqual(host_result_chars(), cap)

    def test_setter_beats_env(self) -> None:
        os.environ[ENV] = str(CAP_65K)
        set_host_result_chars(CAP_128K)
        self.assertEqual(host_result_chars(), CAP_128K)
        set_host_result_chars(None)
        self.assertEqual(host_result_chars(), CAP_65K)

    def test_junk_env_falls_back(self) -> None:
        for junk in ("", "abc", "0", "-5", "1e6", " "):
            os.environ[ENV] = junk
            self.assertEqual(host_result_chars(), CAP_LARGE, junk)

    def test_junk_setter_falls_back(self) -> None:
        for junk in (0, -1, "x", None):  # type: ignore[list-item]
            set_host_result_chars(junk)
            self.assertEqual(host_result_chars(), CAP_LARGE, junk)


class HeadTailBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = os.environ.get(ENV)
        set_host_result_chars(None)

    def tearDown(self) -> None:
        set_host_result_chars(None)
        if self._env is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = self._env

    def _assert_folds_at(self, cap: int) -> None:
        set_host_result_chars(cap)
        under = _doc(cap - 1)
        out, saved = _fold_headtail(under)
        self.assertEqual(saved, 0, f"{cap - 1} chars is under the {cap} cap")
        self.assertEqual(out, under)

        at = _doc(cap)
        out, saved = _fold_headtail(at)
        self.assertGreater(saved, 0, f"{cap} chars must fold")
        self.assertIn("lines in CCR", out)
        self.assertLess(len(out), cap, "folded result must fit inside the host cap")
        self.assertTrue(out.startswith(at.split("\n")[0]), "head line kept")
        self.assertTrue(out.endswith(at.split("\n")[-1]), "tail line kept")

    def test_boundary_39321(self) -> None:
        self._assert_folds_at(CAP_65K)

    def test_boundary_76800(self) -> None:
        self._assert_folds_at(CAP_128K)

    def test_boundary_100000(self) -> None:
        self._assert_folds_at(CAP_LARGE)

    def test_boundary_100001_spill_point_folds(self) -> None:
        set_host_result_chars(CAP_LARGE)
        at = _doc(100_001)
        out, saved = _fold_headtail(at)
        self.assertGreater(saved, 0)
        self.assertLess(len(out), CAP_LARGE)

    def test_env_drives_the_fold(self) -> None:
        os.environ[ENV] = str(CAP_65K)
        at = _doc(CAP_65K)
        self.assertGreater(_fold_headtail(at)[1], 0)
        # same payload, host that inlines 100k: must stay untouched
        os.environ[ENV] = str(CAP_LARGE)
        self.assertEqual(_fold_headtail(at)[1], 0)

    def test_marker_guard_still_wins(self) -> None:
        set_host_result_chars(CAP_65K)
        text = "[tt:legend] already folded\n" + _doc(CAP_65K)
        self.assertEqual(_fold_headtail(text)[1], 0)

    def test_too_few_lines_never_folds(self) -> None:
        set_host_result_chars(CAP_65K)
        text = "\n".join(["x" * 60_000] * 3)
        self.assertEqual(_fold_headtail(text)[1], 0)


class HotPathTest(unittest.TestCase):
    """The threshold must reach the real compress path, not just the helper."""

    def setUp(self) -> None:
        self._env = os.environ.get(ENV)
        set_host_result_chars(None)

    def tearDown(self) -> None:
        set_host_result_chars(None)
        if self._env is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = self._env

    def test_compress_tool_result_honours_host_cap(self) -> None:
        from trimtok.dedup import clear_session, compress_tool_result

        doc = _doc(CAP_65K + 500)
        set_host_result_chars(CAP_65K)
        clear_session("hostcap")
        out, stats = compress_tool_result("search_files", doc, session_id="hostcap")
        self.assertEqual(stats["gate"], "ok")
        self.assertIn("[tt:headtail ", out)
        self.assertLess(len(out), CAP_65K)


class PluginWiringTest(unittest.TestCase):
    """The plugin must feed the host cap into dedup, not leave it at the default."""

    def setUp(self) -> None:
        dedup.set_host_result_chars(None)

    def tearDown(self) -> None:
        dedup.set_host_result_chars(None)

    @staticmethod
    def _ctx(**settings):
        class Ctx:
            def get_config(self, key, default=None):
                return settings.get(key, default)
        return Ctx()

    def test_explicit_setting_wins(self) -> None:
        import trimtok

        trimtok._apply_host_budget(self._ctx(host_result_chars=CAP_65K))
        self.assertEqual(host_result_chars(), CAP_65K)

    def test_zero_setting_falls_back(self) -> None:
        import trimtok

        trimtok._apply_host_budget(self._ctx(host_result_chars=0))
        self.assertGreaterEqual(host_result_chars(), 8_000)

    def test_no_ctx_still_resolves(self) -> None:
        import trimtok

        trimtok._apply_host_budget(None)
        self.assertGreaterEqual(host_result_chars(), 8_000)


if __name__ == "__main__":
    unittest.main()
