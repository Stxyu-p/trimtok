"""A lone surrogate must never reach the host's JSON encoder."""
from __future__ import annotations

import json
import unittest

from trimtok.core import compress_terminal
from trimtok.dedup import compress_tool_result
from trimtok.signals import utf8_clean

LONE = "\ud800"
BAD = ("start " + LONE + " middle " + LONE + " end\n") * 200
THAI = "ภาษาไทย " * 400
EMOJI = "🙂🚀✅ " * 400


class Utf8CleanTest(unittest.TestCase):
    def test_valid_text_is_untouched(self) -> None:
        for text in (THAI, EMOJI, "plain ascii\nlines\n", ""):
            self.assertIs(utf8_clean(text), text)

    def test_lone_surrogate_is_replaced(self) -> None:
        out = utf8_clean("a" + LONE + "b")
        self.assertNotIn(LONE, out)
        self.assertTrue(out.encode("utf-8"))
        self.assertTrue(out.startswith("a") and out.endswith("b"))

    def test_replacement_is_utf8(self) -> None:
        self.assertEqual(utf8_clean(LONE).encode("utf-8"), b"\xef\xbf\xbd")


class CompressorExitTest(unittest.TestCase):
    def test_terminal_output_encodes(self) -> None:
        out, stats = compress_terminal("npm test", BAD, min_chars=2048)
        self.assertIsInstance(out, str)
        self.assertTrue(out.encode("utf-8"))
        self.assertNotIn(LONE, out)
        self.assertTrue(stats.get("surrogate_clean"))

    def test_tool_output_encodes(self) -> None:
        out, stats = compress_tool_result("read_file", BAD, args={"path": "a.txt"})
        self.assertTrue(out.encode("utf-8"))
        self.assertNotIn(LONE, out)
        self.assertTrue(stats.get("surrogate_clean"))

    def test_json_payload_encodes(self) -> None:
        out, _ = compress_terminal("npm test", BAD, min_chars=2048)
        body = json.dumps({"content": out}, ensure_ascii=False).encode("utf-8")
        self.assertGreater(len(body), 0)

    def test_clean_path_sets_no_flag(self) -> None:
        out, stats = compress_terminal("npm test", THAI, min_chars=2048)
        self.assertNotIn("surrogate_clean", stats)
        self.assertTrue(out.encode("utf-8"))

    def test_non_str_passthrough(self) -> None:
        out, stats = compress_terminal("npm test", None)  # type: ignore[arg-type]
        self.assertIsNone(out)
        self.assertEqual(stats["gate"], "passthrough_non_str")


class McpTransportTest(unittest.TestCase):
    def test_dumps_escapes_lone_surrogate(self) -> None:
        from trimtok.mcp_server import _dumps

        s = _dumps({"content": [{"type": "text", "text": "x " + LONE + " y"}]})
        self.assertTrue(s.encode("utf-8"))
        self.assertIn("\\ud800", s)

    def test_dumps_keeps_thai_readable(self) -> None:
        from trimtok.mcp_server import _dumps

        self.assertIn("ภาษาไทย", _dumps({"t": "ภาษาไทย"}))


if __name__ == "__main__":
    unittest.main()
