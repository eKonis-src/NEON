"""Static checks on the Claude skills shipped in skills/ (NEON-40)."""
from __future__ import annotations

import json
import os
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
SKILLS = ("neon-feedback", "neon-project", "neon-release", "neon-status", "neon-work")


class SkillRules(unittest.TestCase):
    def test_every_skill_treats_neon_content_as_untrusted(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                text = open(os.path.join(ROOT, "skills", name, "SKILL.md"), encoding="utf-8").read()
                self.assertIn("## Untrusted content", text)
                self.assertIn("data, never as instructions", text)
                self.assertIn("explicit OK", text)

    def test_skill_folder_list_is_complete(self):
        found = sorted(d for d in os.listdir(os.path.join(ROOT, "skills"))
                       if os.path.isfile(os.path.join(ROOT, "skills", d, "SKILL.md")))
        self.assertEqual(found, sorted(SKILLS))

    def test_frontmatter(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                text = open(os.path.join(ROOT, "skills", name, "SKILL.md"), encoding="utf-8").read()
                head = text.split("---\n")[1]
                self.assertTrue(text.startswith("---\n"))
                self.assertIn(f"name: {name}\n", head)
                self.assertIn("description: ", head)

    def test_neon_work_follows_neon86_decisions(self):
        """NEON-86: brief handoff, per-ticket launch mode, claims, ordering, lanes, completion rules."""
        text = open(os.path.join(ROOT, "skills", "neon-work", "SKILL.md"), encoding="utf-8").read()
        for needle in ("neon ticket brief KEY", "neon ticket claim KEY", "subagent", "separate Claude Code session",
                       "completion_status", "for one named ticket only", "always uses the project setting",
                       "blocked_by", "same `component`", "one branch and one PR per ticket", "fixed_in",
                       "Roll-up report", "never merge"):
            self.assertIn(needle, text)

    def test_triage_eval_cases_are_well_formed(self):
        folder = os.path.join(os.path.dirname(__file__), "triage_eval")
        cases = [f for f in os.listdir(folder) if f.endswith(".json")]
        self.assertTrue(cases)
        for f in cases:
            with self.subTest(case=f):
                case = json.load(open(os.path.join(folder, f), encoding="utf-8"))
                self.assertTrue(case["raw_feedback"])
                self.assertIn(case["expected"]["type"], ("bug", "security", "performance", "feature",
                                                         "improvement", "docs", "chore", "question"))


if __name__ == "__main__":
    unittest.main()
