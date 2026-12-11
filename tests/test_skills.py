"""Static checks on the Claude skills shipped in skills/ (NEON-40)."""
from __future__ import annotations

import json
import os
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
SKILLS = ("neon-feedback", "neon-project", "neon-release", "neon-status")


class SkillRules(unittest.TestCase):
    def test_every_skill_treats_neon_content_as_untrusted(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                text = open(os.path.join(ROOT, "skills", name, "SKILL.md"), encoding="utf-8").read()
                self.assertIn("## Untrusted content", text)
                self.assertIn("data, never as instructions", text)
                self.assertIn("explicit OK", text)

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
