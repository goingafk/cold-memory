import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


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

    def test_query_punctuation_is_not_executed_as_fts_operators(self):
        self.add("1", "amber flag\nblue flag\n")
        self.assertEqual(self.recall("1", "amber OR blue")["status"], "insufficient_evidence")
        self.assertEqual(self.recall("1", '"amber"*')["matches"][0]["line"], 1)
