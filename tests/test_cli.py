import argparse
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load_cli():
    spec = importlib.util.spec_from_file_location("cold_memory_probe", ROOT / "cold_memory.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


class RecallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.env = {**os.environ, "COLD_MEMORY_DATA_DIR": str(self.data)}

    def run_cli(self, *args, success=True):
        run = subprocess.run(
            [sys.executable, str(ROOT / "cold_memory.py"), *args],
            env=self.env, capture_output=True, text=True, timeout=5,
        )
        if success:
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)
        self.assertNotEqual(run.returncode, 0, run.stdout)
        return run

    def add(self, version, contents, source="demo"):
        path = self.data / "source.txt"
        path.write_text(contents, encoding="utf-8")
        return self.run_cli("import", "--source", source, "--version", version, str(path))

    def recall(self, version, query):
        return self.run_cli("recall", "--version", version, query)

    def test_recall_returns_only_requested_version_with_evidence(self):
        self.add("1", "Setting the zone\nUse the legacy amber zone flag.\n")
        receipt = self.add("2", "Setting the zone\nUse the new blue zone flag.\n")
        result = self.recall("2", "blue flag")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["matches"], [{
            "source": "demo", "version": "2", "line": 2,
            "text": "Use the new blue zone flag.", "revision": receipt["revision"],
        }])
        self.assertEqual(self.recall("1", "blue flag"), {"status": "insufficient_evidence", "matches": []})

    def test_reimport_atomically_replaces_only_the_selected_revision(self):
        self.add("1", "amber flag\n")
        self.add("2", "blue flag\n")
        updated = self.add("2", "updated violet flag\n")
        self.assertEqual(self.recall("2", "blue")["status"], "insufficient_evidence")
        self.assertEqual(self.recall("1", "amber")["status"], "ok")
        self.assertEqual(self.recall("2", "violet")["matches"][0]["revision"], updated["revision"])

    def test_citations_count_physical_lines_with_crlf_and_embedded_form_feed(self):
        self.add("1", "\ufefftitle\fcontinued\r\n  blue flag \r\n")
        match, = self.recall("1", "blue flag")["matches"]
        self.assertEqual(match["line"], 2)
        self.assertEqual(match["text"], "  blue flag ")
        first, = self.recall("1", "title")["matches"]
        self.assertEqual(first["text"], "title\fcontinued")

    def test_bad_import_leaves_previous_evidence_available(self):
        self.add("1", "amber flag\n")
        path = self.data / "oversized.txt"
        path.write_bytes(b"a" * (1024 * 1024 + 1))
        run = self.run_cli("import", "--source", "demo", "--version", "1", str(path), success=False)
        self.assertIn("source exceeds", run.stderr)
        self.assertEqual(self.recall("1", "amber")["status"], "ok")

    def test_missing_catalog_returns_no_evidence_without_creating_it(self):
        self.assertEqual(self.recall("1", "amber"), {"status": "insufficient_evidence", "matches": []})
        self.assertFalse((self.data / "catalog.sqlite3").exists())

    def test_missing_data_directory_does_not_create_a_fallback(self):
        self.env["COLD_MEMORY_DATA_DIR"] = str(self.data / "missing")
        run = self.run_cli("recall", "--version", "1", "amber", success=False)
        self.assertIn("existing data directory", run.stderr)
        self.assertFalse((self.data / "missing").exists())

    def test_versioned_api_lookup_does_not_treat_recipe_as_a_declaration(self):
        self.add("1", "Recipes\n   def chunks(iterable, n):\n", source="iterators")
        receipt = self.add("2", "APIs\n.. function:: chunks(iterable, n)\n", source="iterators")
        self.assertEqual(self.recall("1", "chunks iterable"),
                         {"status": "insufficient_evidence", "matches": []})
        match, = self.recall("2", "chunks iterable")["matches"]
        self.assertEqual(match, {"source": "iterators", "version": "2", "line": 2,
                                 "text": ".. function:: chunks(iterable, n)",
                                 "revision": receipt["revision"]})
        self.add("1", "chunks iterable example\n", source="notes")
        self.assertEqual([m["source"] for m in self.recall("1", "chunks iterable")["matches"]], ["notes"])

    def test_plain_english_case_insensitive_glob_finds_the_versioned_parameter(self):
        self.add("1", ".. method:: Path.glob(pattern)\n", source="paths")
        doc = ".. method:: Path.glob(pattern, *, case_sensitive=None)\n"
        receipt = self.add("2", doc, source="paths")
        for question in ("how do I ignore case when globbing paths", "case-insensitive globbing"):
            with self.subTest(question=question):
                result = self.recall("2", question)
                self.assertEqual(result["status"], "ok", result)
                hit, = result["matches"]
                self.assertEqual((hit["line"], hit["text"], hit["revision"]),
                                 (1, doc.rstrip("\n"), receipt["revision"]))
                self.assertEqual(self.recall("1", question)["status"], "insufficient_evidence")
        self.assertEqual(self.recall("2", "case-insensitive sorting")["status"], "insufficient_evidence")
        self.assertEqual(self.recall("2", "ignore case when globbing files by timezone")["status"],
                         "insufficient_evidence")

    def test_common_query_work_grows_linearly_with_matches(self):
        cli = load_cli()

        def steps(lines):
            text = "the file has common text\n" * lines + ".. function:: the(file)\n" * (lines // 5)
            for version in ("1", "2", "3"):
                self.add(version, text, source="manual")
            count = 0

            def tick():
                nonlocal count
                count += 1

            with closing(sqlite3.connect(self.data / "catalog.sqlite3")) as db:
                db.set_progress_handler(tick, 100)
                self.assertEqual(len(cli.recall_rows(db, "1", ["the", "file"], "the")), 3)
            return count

        small, large = steps(250), steps(1000)
        # Four times the matches: a per-row rescan would cost about sixteen times as much.
        self.assertLess(large, small * 6)

    def test_catalog_stays_under_twice_the_size_of_the_text(self):
        path = Path(argparse.__file__)
        self.run_cli("import", "--source", "python/standard-library/argparse", "--version", "3", str(path))
        size = (self.data / "catalog.sqlite3").stat().st_size
        self.assertLess(size, 2 * path.stat().st_size)

    def old_catalog(self):
        with closing(sqlite3.connect(self.data / "catalog.sqlite3")) as db, db:
            db.execute("CREATE VIRTUAL TABLE evidence USING fts5("
                       "source UNINDEXED, version UNINDEXED, revision UNINDEXED, line UNINDEXED, text)")
            db.executemany("INSERT INTO evidence VALUES (?, ?, ?, ?, ?)", [
                ("paths", "1", "a" * 64, 3, "amber flag"),
                ("paths", "2", "b" * 64, 2, "  blue flag "),
                ("paths", "2", "b" * 64, 7, ".. function:: chunks(iterable, n)"),
                ("paths", "1", "a" * 64, 9, "chunks iterable recipe"),
            ])

    def test_upgrade_keeps_citations_from_the_old_format(self):
        self.old_catalog()
        self.assertEqual(self.run_cli("upgrade"), {"status": "upgraded"})
        self.assertEqual(self.recall("2", "blue flag")["matches"], [
            {"source": "paths", "version": "2", "revision": "b" * 64, "line": 2, "text": "  blue flag "}])
        self.assertEqual(self.recall("2", "chunks iterable")["matches"][0]["line"], 7)
        self.assertEqual(self.recall("1", "chunks iterable")["status"], "insufficient_evidence")
        self.assertEqual(self.run_cli("upgrade"), {"status": "current"})

    def test_failed_upgrade_leaves_the_old_catalog_as_it_was(self):
        self.old_catalog()
        cli, calls = load_cli(), []
        real = cli.add_document

        def fail_on_second(*args):
            calls.append(args)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk full")
            real(*args)

        cli.add_document = fail_on_second
        with closing(sqlite3.connect(self.data / "catalog.sqlite3")) as db:
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk full"):
                cli.upgrade(db)
            self.assertEqual(cli.catalog_format(db), 1)
            self.assertEqual(db.execute("SELECT count(*) FROM evidence").fetchone(), (4,))
        self.assertEqual(self.run_cli("upgrade"), {"status": "upgraded"})

    def test_import_upgrades_the_old_format_first(self):
        self.old_catalog()
        self.add("3", "violet flag\n", source="paths")
        self.assertEqual(self.recall("1", "amber")["matches"][0]["line"], 3)
        self.assertEqual(self.recall("3", "violet")["status"], "ok")

    def test_recall_asks_for_an_upgrade_and_does_not_write(self):
        self.old_catalog()
        before = (self.data / "catalog.sqlite3").read_bytes()
        run = self.run_cli("recall", "--version", "1", "amber", success=False)
        self.assertIn("run cold-memory upgrade", run.stderr)
        self.assertEqual((self.data / "catalog.sqlite3").read_bytes(), before)

    def test_newer_catalog_format_is_refused_unchanged(self):
        with closing(sqlite3.connect(self.data / "catalog.sqlite3")) as db:
            db.execute("PRAGMA user_version = 99")
        for args in (("upgrade",), ("recall", "--version", "1", "amber")):
            self.assertIn("newer", self.run_cli(*args, success=False).stderr)

    def test_upgrade_without_a_catalog_does_not_create_one(self):
        self.assertEqual(self.run_cli("upgrade"), {"status": "current"})
        self.assertFalse((self.data / "catalog.sqlite3").exists())

    def test_damaged_stored_text_is_an_error_not_a_citation(self):
        self.add("1", "amber flag\n")
        with closing(sqlite3.connect(self.data / "catalog.sqlite3")) as db, db:
            db.execute("UPDATE document SET body = x'00'")
        self.assertIn("cold-memory:", self.run_cli("recall", "--version", "1", "amber", success=False).stderr)
        self.assertNotIn("Traceback", self.run_cli("recall", "--version", "1", "amber", success=False).stderr)

    def test_query_punctuation_is_not_executed_as_fts_operators(self):
        self.add("1", "amber flag\nblue flag\n")
        self.assertEqual(self.recall("1", "amber OR blue")["status"], "insufficient_evidence")
        self.assertEqual(self.recall("1", '"amber"*')["matches"][0]["line"], 1)
