from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
import sqlite3
from unittest import mock

import cold_memory
import cold_memory_activity as activity
import cold_memory_backup as backup
from tests.test_collections import Base


class BackupTest(Base):
    def setUp(self):
        super().setUp()
        self.write("a.md", "amber\n")
        self.import_docs()
        self.folder = self.data / "backups"

    def hits(self, word):
        return len(cold_memory.search(self.db, word)["matches"])

    def change(self, text):
        self.write("a.md", text)
        self.import_docs()

    def test_restore_brings_back_wiped_docs(self):
        made = self.cli("backup")
        self.assertEqual((made["status"], oct((self.folder / made["name"]).stat().st_mode & 0o777)), ("saved", "0o600"))
        for path in self.data.glob("catalog.sqlite3*"):
            path.unlink()
        self.assertEqual(self.cli("restore")["restored"], made["name"])
        self.assertEqual(self.hits("amber"), 1)

    def test_a_backup_taken_while_a_reader_and_writer_are_open_is_complete(self):
        with closing(sqlite3.connect(self.db)) as writer, closing(cold_memory.open_for_reading(self.db)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM document").fetchall()
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("DELETE FROM document")
            made = self.cli("backup")
            writer.rollback()
        with closing(sqlite3.connect(self.folder / made["name"])) as saved:
            self.assertEqual(saved.execute("SELECT count(*) FROM document").fetchone(), (1,))

    def test_restore_can_be_undone_and_named(self):
        first = self.cli("backup")["name"]
        self.change("violet\n")
        undo = self.cli("restore", first)["undo"]
        self.assertEqual((self.hits("amber"), self.hits("violet")), (1, 0))
        self.cli("restore", undo)
        self.assertEqual((self.hits("amber"), self.hits("violet")), (0, 1))

    def test_restore_refuses_damaged_or_outside_files_and_changes_nothing(self):
        name = self.cli("backup")["name"]
        path = self.folder / name
        path.chmod(0o600)
        blob = bytearray(path.read_bytes())
        blob[4096:20480] = os.urandom(16384)
        path.write_bytes(blob)
        self.assertIn("damaged", self.cli("restore", name, ok=False))
        self.assertIn("no backup named", self.cli("restore", "../catalog.sqlite3", ok=False))
        self.assertEqual(self.hits("amber"), 1)

    def test_restore_replaces_a_damaged_catalog_and_sets_it_aside(self):
        self.cli("backup")
        for path in self.data.glob("catalog.sqlite3-*"):
            path.unlink()
        self.db.write_bytes(b"not a database at all, but long enough to be read as one" * 100)
        self.cli("restore")
        self.assertEqual(self.hits("amber"), 1)
        self.assertEqual(len(list(self.data.glob("catalog.damaged-*"))), 1)

    def test_only_the_newest_copies_are_kept_and_an_unchanged_catalog_is_skipped(self):
        names = []
        for number in range(backup.KEEP + 2):
            self.change(f"word{number}\n")
            names.append(self.cli("backup")["name"])
        self.assertEqual([item["name"] for item in backup.stored(self.db)], names[:-backup.KEEP - 1:-1])
        self.assertEqual(self.cli("backup")["status"], "unchanged")

    def test_too_little_space_is_refused_and_logged(self):
        with mock.patch.object(backup.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            with self.assertRaisesRegex(ValueError, "free space"):
                backup.run(self.db, "schedule")
        self.assertEqual([(e["action"], e["status"]) for e in activity.recent(self.db)][0], ("backup", "failed"))
        self.assertEqual(list(self.data.rglob("*.partial")), [])

    def test_the_schedule_makes_one_copy_a_day(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(backup.due(self.db, now))
        self.cli("backup")
        self.assertFalse(backup.due(self.db, now + timedelta(hours=23)))
        self.assertFalse(backup.due(self.db, now + timedelta(hours=25)))  # nothing changed
        self.change("violet\n")
        self.assertFalse(backup.due(self.db, now + timedelta(hours=1)))
        self.assertTrue(backup.due(self.db, now + timedelta(hours=25)))
