from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from efficientagent.changes import ChangeJournal, ChangeJournalError


class ChangeJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal = ChangeJournal(self.root, max_snapshot_bytes=32)

    def tearDown(self):
        self.temp.cleanup()

    def test_empty_read_does_not_create_private_state(self):
        self.assertEqual(self.journal.list(), ())
        self.assertFalse((self.root / ".efficientagent").exists())
        with self.assertRaisesRegex(ChangeJournalError, "not found"):
            self.journal.get("a" * 32)
        self.assertFalse((self.root / ".efficientagent").exists())

    def test_prepare_persists_bounded_private_before_image_and_status(self):
        entry = self.journal.prepare(
            operation="edit_file",
            path="src/example.py",
            before_exists=True,
            before_data=b"before",
            after_exists=True,
            after_data=b"after",
            before_identity={"device": 1, "inode": 2},
        )
        self.assertEqual(self.journal.backup(entry), b"before")
        saved = self.journal.get(entry["id"])
        self.assertEqual(saved["status"], "prepared")
        self.assertEqual(saved["before_identity"], {"device": 1, "inode": 2})
        updated = self.journal.update_status(entry, "applied")
        self.assertEqual(updated["status"], "applied")
        self.assertEqual(self.journal.get(entry["id"])["status"], "applied")
        self.assertEqual(len(self.journal.list(limit=1)), 1)
        if os.name == "posix":
            state = self.root / ".efficientagent"
            changes = state / "changes"
            backup = changes / f"{entry['id']}.before"
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(changes.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_oversized_preimage_and_bad_paths_are_rejected(self):
        with self.assertRaisesRegex(ChangeJournalError, "change-history limit"):
            self.journal.prepare(
                operation="edit_file",
                path="a.txt",
                before_exists=True,
                before_data=b"x" * 33,
                after_exists=True,
                after_data=b"y",
            )
        for path in ("../outside", "/absolute/path", ".", "a\\b", "a//b"):
            with self.subTest(path=path), self.assertRaises(ChangeJournalError):
                self.journal.prepare(
                    operation="write_file",
                    path=path,
                    before_exists=False,
                    before_data=None,
                    after_exists=True,
                    after_data=b"content",
                )
        self.assertFalse((self.root / ".efficientagent").exists())

    def test_backup_checksum_and_metadata_tampering_are_rejected(self):
        entry = self.journal.prepare(
            operation="delete_file",
            path="secret.txt",
            before_exists=True,
            before_data=b"safe bytes",
            after_exists=False,
            after_data=None,
        )
        backup_path = (
            self.root / ".efficientagent" / "changes" / f"{entry['id']}.before"
        )
        backup_path.write_bytes(b"tampered")
        with self.assertRaisesRegex(ChangeJournalError, "checksum"):
            self.journal.backup(entry)

        metadata_path = (
            self.root / ".efficientagent" / "changes" / f"{entry['id']}.json"
        )
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["path"] = "../outside"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        with self.assertRaisesRegex(ChangeJournalError, "invalid"):
            self.journal.get(entry["id"])
        self.assertEqual(self.journal.list(), ())

    def test_symlinked_private_state_is_never_followed(self):
        outside = self.root.parent / f"{self.root.name}-outside"
        outside.mkdir()
        try:
            (self.root / ".efficientagent").symlink_to(
                outside, target_is_directory=True
            )
            with self.assertRaisesRegex(ChangeJournalError, "must not be a symlink"):
                self.journal.prepare(
                    operation="write_file",
                    path="new.txt",
                    before_exists=False,
                    before_data=None,
                    after_exists=True,
                    after_data=b"content",
                )
            with self.assertRaisesRegex(ChangeJournalError, "must not be a symlink"):
                self.journal.list()
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            (self.root / ".efficientagent").unlink(missing_ok=True)
            outside.rmdir()


if __name__ == "__main__":
    unittest.main()
