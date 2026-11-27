"""Tests for the `skills_list` compact index lane.

The catalogue exists so the agent can pick a skill by name. `path`, `tags`,
`linked_files` and the full description are only needed after that choice, so
the lane keeps name/short-description/category and parks the untouched payload
in CCR behind one ref. Boundaries here are the ones that would silently corrupt
a model's skill choice: a missing name, a truncated description that swallowed
the trigger phrase, or a ref that does not resolve.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unittest

os.environ.setdefault("TRIMTOK_DATA_DIR", tempfile.mkdtemp(prefix="tt-skillsindex-"))

import trimtok.ccr as ccr  # noqa: E402
from trimtok.lanes import skills_list_index  # noqa: E402


def _payload(skills: list, **extra) -> str:
    cats = sorted({s.get("category", "") for s in skills if isinstance(s, dict)})
    body = {"success": True, "skills": skills, "categories": cats,
            "count": len(skills), "hint": "Use skill_view(name) to see full content"}
    body.update(extra)
    return json.dumps(body, ensure_ascii=False)


def _skill(i: int, description: str | None = None) -> dict:
    return {
        "name": f"skill-{i}",
        "description": description if description is not None else f"Do thing number {i} when the user asks for thing {i}.",
        "category": "software-development",
        "path": f"C:/Users/someone/.hermes/skills/software-development/skill-{i}/SKILL.md",
        "tags": ["alpha", "beta", "gamma"],
        "linked_files": {"references": ["references/a.md"], "scripts": ["scripts/run.py"]},
        "metadata": {"hermes": {"tags": ["x"], "related_skills": ["y"]}},
    }


class SkillsListIndexTest(unittest.TestCase):
    def test_catalogue_is_shrunk_and_keeps_the_pickable_fields(self):
        raw = _payload([_skill(i) for i in range(40)])
        out, stats = skills_list_index("skills_list", raw, time.perf_counter())
        self.assertIsNotNone(out, "a 40-skill catalogue must be shrinkable")
        self.assertEqual(stats["kind"], "skills_list_index")
        self.assertLess(len(out), len(raw) * 0.7)
        parsed = json.loads(out)
        self.assertEqual(parsed["count"], 40)
        self.assertEqual([s["name"] for s in parsed["skills"]], [f"skill-{i}" for i in range(40)])
        self.assertTrue(all("description" in s and "category" in s for s in parsed["skills"]))
        # path/tags/linked_files are the bytes being saved
        self.assertNotIn("path", parsed["skills"][0])
        self.assertNotIn("tags", parsed["skills"][0])

    def test_full_catalogue_stays_retrievable(self):
        raw = _payload([_skill(i) for i in range(30)])
        out, _ = skills_list_index("skills_list", raw, time.perf_counter())
        ref = re.search(r"trimtok_retrieve '(#c[0-9a-zA-Z]+)'", out)
        self.assertIsNotNone(ref, f"no ref in: {out[:200]}")
        self.assertEqual(ccr.get(ref.group(1)), raw)

    def test_long_description_is_truncated_not_dropped(self):
        long_desc = "Use when " + ("very specific trigger " * 40)
        raw = _payload([_skill(i, long_desc) for i in range(5)])
        out, _ = skills_list_index("skills_list", raw, time.perf_counter())
        desc = json.loads(out)["skills"][0]["description"]
        self.assertTrue(desc.startswith("Use when very specific trigger"))
        self.assertLessEqual(len(desc), 80)
        self.assertTrue(desc.endswith("…"))

    def test_multiline_and_thai_description_is_flattened(self):
        messy = "ช่วยงานนี้\n\tเมื่อผู้ใช้\tขอ  และมีช่องว่าง   เกิน"
        raw = _payload([_skill(i, messy) for i in range(4)])
        out, _ = skills_list_index("skills_list", raw, time.perf_counter())
        desc = json.loads(out)["skills"][0]["description"]
        self.assertNotIn("\n", desc)
        self.assertNotIn("\t", desc)
        self.assertIn("ช่วยงานนี้ เมื่อผู้ใช้ ขอ", desc)

    # --- boundaries that must fall through untouched ---
    def test_non_json_falls_through(self):
        self.assertIsNone(skills_list_index("skills_list", "- browser-skill: --- - other: ---" * 40, time.perf_counter()))

    def test_failed_payload_falls_through(self):
        raw = json.dumps({"success": False, "error": "boom", "skills": [_skill(i) for i in range(9)]})
        self.assertIsNone(skills_list_index("skills_list", raw, time.perf_counter()))

    def test_two_skills_is_not_worth_it(self):
        raw = _payload([_skill(1), _skill(2)])
        self.assertIsNone(skills_list_index("skills_list", raw, time.perf_counter()))

    def test_short_payload_falls_through(self):
        self.assertIsNone(skills_list_index("skills_list", "{}" * 300, time.perf_counter()))

    def test_missing_name_falls_through(self):
        broken = [_skill(i) for i in range(5)]
        broken[2]["name"] = ""
        self.assertIsNone(skills_list_index("skills_list", _payload(broken), time.perf_counter()))

    def test_non_dict_skill_entry_falls_through(self):
        broken = [_skill(i) for i in range(5)] + ["not-a-dict"]
        self.assertIsNone(skills_list_index("skills_list", _payload(broken), time.perf_counter()))

    def test_other_tool_is_ignored(self):
        raw = _payload([_skill(i) for i in range(20)])
        self.assertIsNone(skills_list_index("skill_view", raw, time.perf_counter()))

    def test_already_marked_payload_is_ignored(self):
        raw = "[tt:skills_list_cached category=\"*\" #c1 — identical to prior call]" + _payload([_skill(i) for i in range(20)])
        self.assertIsNone(skills_list_index("skills_list", raw, time.perf_counter()))

    def test_payload_without_enough_gain_falls_through(self):
        # Already-minimal catalogue: nothing to drop and nothing to truncate.
        lean = [{"name": f"s{i}", "description": "short trigger", "category": "c"} for i in range(40)]
        self.assertIsNone(skills_list_index("skills_list", _payload(lean), time.perf_counter()))


if __name__ == "__main__":
    unittest.main()
