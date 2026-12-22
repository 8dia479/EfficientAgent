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

    def test_claude_skill_frontmatter_references_and_progressive_asset_loading(self):
        skill_dir = self.root / ".claude" / "skills" / "polish"
        (skill_dir / "references").mkdir(parents=True)
        (skill_dir / "scripts").mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: polish\n"
            "description: |\n"
            "  Review code carefully.\n"
            "  Preserve public behavior.\n"
            "allowed-tools:\n"
            "  - Read\n"
            "  - Grep\n"
            "license: MIT\n"
            "metadata:\n"
            "  owner: project-team\n"
            "---\n"
            "Use the reference when the task needs detailed style guidance.\n",
            encoding="utf-8",
        )
        reference = skill_dir / "references" / "style.md"
        reference.write_text("Reference-only detail", encoding="utf-8")
        script = skill_dir / "scripts" / "check.py"
        script.write_text("raise SystemExit('inspection only')", encoding="utf-8")
        manager = SkillManager(SkillManager.default_roots(self.root))

        metadata = next(item for item in manager.discover() if item.name == "polish")
        self.assertIn("Preserve public behavior", metadata.description)
        self.assertEqual(metadata.allowed_tools, ("Read", "Grep"))
        self.assertIn("references/style.md", metadata.references)
        self.assertIn("scripts/check.py", metadata.scripts)
        loaded = manager.load(["polish"])[0]
        self.assertNotIn("Reference-only detail", loaded.content)
        self.assertIn(
            "Scripts are for inspection only",
            manager.read_asset("polish", "scripts/check.py"),
        )
        self.assertIn(
            "Reference-only detail", manager.read_asset("polish", "references/style.md")
        )
        with self.assertRaises(ConfigurationError):
            manager.read_asset("polish", "references/../../outside.txt")

    def test_claude_skill_asset_symlink_is_rejected(self):
        skill_dir = self.root / ".claude" / "skills" / "links"
        references = skill_dir / "references"
        references.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: links\ndescription: symlink test\n---\n", encoding="utf-8"
        )
        outside = self.root / "outside.md"
        outside.write_text("not inside the skill", encoding="utf-8")
        (references / "external.md").symlink_to(outside)
        manager = SkillManager([self.root / ".claude" / "skills"])
        self.assertNotIn(
            "references/external.md", manager.assets("links")["references"]
        )
        with self.assertRaises(ConfigurationError):
            manager.read_asset("links", "references/external.md")

    def test_in_memory_registration(self):
        self.manager.register(
            "local", "Locally registered instructions", description="temporary"
        )
        self.assertIn("local", {item.name for item in self.manager.discover()})
        self.assertIn("Locally registered", self.manager.render(["local"]))


if __name__ == "__main__":
    unittest.main()
