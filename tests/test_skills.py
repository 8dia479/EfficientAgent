from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nexuscode.errors import ConfigurationError
from nexuscode.skills import SkillManager


class SkillManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        skills = self.root / ".agents" / "skills"
        (skills / "base").mkdir(parents=True)
        (skills / "review").mkdir(parents=True)
        (skills / "unused").mkdir(parents=True)
        (skills / "base" / "SKILL.md").write_text(
            "---\nname: base\ndescription: shared base\nversion: 1\n---\nBase instructions.\n",
            encoding="utf-8",
        )
        (skills / "review" / "SKILL.md").write_text(
            "---\nname: review\ndescription: review code\ndependencies: [base]\npermissions: [read]\n---\nReview instructions.\n",
            encoding="utf-8",
        )
        (skills / "unused" / "SKILL.md").write_text(
            "Not loaded unless selected.", encoding="utf-8"
        )
        self.manager = SkillManager([skills])

    def tearDown(self):
        self.temp.cleanup()

    def test_discovery_reads_metadata_and_load_is_selective_with_dependencies(self):
        found = {item.name: item for item in self.manager.discover()}
        self.assertEqual(found["review"].dependencies, ("base",))
        selected = self.manager.load(["review"])
        self.assertEqual([item.metadata.name for item in selected], ["base", "review"])
        rendered = self.manager.render(["review"])
        self.assertIn("Base instructions", rendered)
        self.assertIn("Review instructions", rendered)
        self.assertNotIn("Not loaded", rendered)

    def test_missing_skill_fails_closed(self):
        with self.assertRaises(ConfigurationError):
            self.manager.load(["does-not-exist"])

    def test_in_memory_registration(self):
        self.manager.register(
            "local", "Locally registered instructions", description="temporary"
        )
        self.assertIn("local", {item.name for item in self.manager.discover()})
        self.assertIn("Locally registered", self.manager.render(["local"]))


if __name__ == "__main__":
    unittest.main()
