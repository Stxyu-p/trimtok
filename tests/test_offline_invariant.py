"""Invariant: trimtok never calls a model.

trimtok's only differentiator is that it is deterministic and offline. A single
`from agent.auxiliary_client import call_llm` (or an openai/requests import)
re-introduces a network dependency that silently degrades the product: it once
put a 45-second timeout on the compaction critical path and shipped conversation
content to a paid external lane.

This test scans the package source. If it fails, delete the call — do not
"just default it off": a disabled flag is a loaded gun.
"""

from __future__ import annotations

import pathlib
import re
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "trimtok"

# Import statements and direct calls that would mean "a model is in the path".
FORBIDDEN = {
    "auxiliary_client": re.compile(r"auxiliary_client"),
    "call_llm": re.compile(r"\bcall_llm\s*\("),
    "model-sdk import": re.compile(
        r"^\s*(?:import|from)\s+(?:openai|anthropic|litellm|google\.generativeai|ollama|requests|httpx|aiohttp)\b",
        re.MULTILINE,
    ),
    "raw http client": re.compile(r"^\s*(?:import|from)\s+(?:http\.client|urllib\.request|socket)\b", re.MULTILINE),
}


class OfflineInvariantTest(unittest.TestCase):
    def test_package_source_has_no_model_or_network_calls(self):
        violations: list[str] = []
        for path in sorted(PACKAGE.rglob("*.py")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for label, pattern in FORBIDDEN.items():
                for match in pattern.finditer(text):
                    line_no = text[: match.start()].count("\n") + 1
                    violations.append(f"{path.relative_to(PACKAGE.parent)}:{line_no} [{label}] {match.group(0).strip()}")
        self.assertEqual(violations, [], "trimtok must stay offline; found:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
