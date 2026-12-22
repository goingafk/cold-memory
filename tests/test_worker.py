import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "cold_memory.py"
REQUEST = b'{"version":"2","query":"blue flag"}\n'


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.env = {**os.environ, "COLD_MEMORY_DATA_DIR": str(self.data)}

    def cli(self, *args, data=None):
        return subprocess.run([sys.executable, str(CLI), *args], input=data, env=self.env,
                              capture_output=True, timeout=5)

    def add(self, version, text):
        source = self.data / "source.txt"
        source.write_text(text, encoding="utf-8")
        run = self.cli("import", "--source", "demo", "--version", version, str(source))
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def worker(self, wire):
        run = self.cli("serve-stdio", data=wire)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, b"")
        return [json.loads(line) for line in run.stdout.splitlines()]

    def ask_live(self, process, request):
        process.stdin.write(request)
        process.stdin.flush()
        response = bytearray()
        while not response.endswith(b"\n"):
            self.assertTrue(select.select([process.stdout], [], [], 5)[0], "worker did not flush")
            chunk = os.read(process.stdout.fileno(), 4096)
            self.assertTrue(chunk, "worker stopped before responding")
            response.extend(chunk)
        return json.loads(response)

    def test_worker_matches_cli_for_hit_and_version_miss_after_restart(self):
        self.add("1", "amber flag\n")
        self.add("2", "blue flag\n")
        wire = REQUEST + REQUEST.replace(b'"2"', b'"1"')
        expected = [json.loads(self.cli("recall", "--version", v, "blue flag").stdout) for v in ("2", "1")]
        self.assertEqual(self.worker(wire), expected)
        self.assertEqual(self.worker(wire), expected)

    def test_worker_flushes_each_response_and_sees_new_revision(self):
        before = self.add("2", "blue flag\n")
        with subprocess.Popen([sys.executable, str(CLI), "serve-stdio"], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertEqual(self.ask_live(proc, REQUEST)["matches"][0]["revision"], before["revision"])
                after = self.add("2", "brighter blue flag\n")
                hit, = self.ask_live(proc, REQUEST)["matches"]
                self.assertEqual((hit["revision"], hit["text"]), (after["revision"], "brighter blue flag"))
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise
            self.assertEqual(proc.returncode, 0, proc.stderr.read())

    def test_bad_request_frames_do_not_stop_worker(self):
        self.add("2", "blue flag\n")
        invalid = [b'\n', b'not json\n', b'{"version":"2","query":"\xff"}\n',
                   b'[]\n', b'{"version":"2"}\n', b'{"version":2,"query":"flag"}\n',
                   b'{"version":" ","query":"flag"}\n', b'{"version":"2","query":""}\n',
                   b'{"version":"\\ud800","query":"flag"}\n',
                   b'{"version":"2","query":"flag","path":"outside"}\n',
                   b'{"version":"1","version":"2","query":"flag"}\n',
                   b'[' * 1500 + b']' * 1500 + b'\n']
        *errors, last = self.worker(b''.join(invalid) + REQUEST)
        self.assertEqual(errors, [{"status": "error", "code": "invalid_request"}] * len(invalid))
        self.assertEqual(last["status"], "ok")

    def test_oversized_frame_is_discarded_and_valid_frame_is_read(self):
        self.add("2", "blue flag\n")
        exact = b' ' * (4096 - len(REQUEST.rstrip(b'\n'))) + REQUEST
        first, error, last = self.worker(exact + b'x' * 20000 + b'\n' + REQUEST.rstrip(b'\n'))
        self.assertEqual(first, last)
        self.assertEqual(last["status"], "ok")
        self.assertEqual(error, {"status": "error", "code": "request_too_large"})
        self.assertEqual(self.worker(b'x' * 5000), [error])

    def test_absent_catalog_is_read_only_and_missing_data_directory_fails(self):
        self.assertEqual(self.worker(REQUEST), [{"status": "insufficient_evidence", "matches": []}])
        self.assertFalse((self.data / "catalog.sqlite3").exists())
        self.env["COLD_MEMORY_DATA_DIR"] = str(self.data / "missing")
        bad = self.cli("serve-stdio", data=REQUEST)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn(b"existing data directory", bad.stderr)
        self.assertEqual(bad.stdout, b"")

    def test_catalog_failure_is_structured_and_does_not_expose_path(self):
        catalog = self.data / "catalog.sqlite3"
        catalog.write_bytes(b"not sqlite")
        self.assertEqual(self.worker(REQUEST + REQUEST), [{"status": "error", "code": "recall_failed"}] * 2)
        self.assertEqual(catalog.read_bytes(), b"not sqlite")
