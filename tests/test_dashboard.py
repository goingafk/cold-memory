from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
import json
import sqlite3
import threading
import time
from unittest import mock

from tests.test_collections import Base, cold_memory
import cold_memory_activity as activity
import cold_memory_dashboard as dashboard
import cold_memory_fetch

PASSWORD = "correct horse battery"


class DashboardTest(Base):
    def setUp(self):
        super().setUp()
        self.write("guide/a.md", "Start\nThe amber switch\n")
        self.write("b.md", "blue\n")
        self.server = dashboard.create(self.db, "127.0.0.1", 0, PASSWORD)
        self.app = self.server.app
        threading.Thread(target=self.app.jobs.work, daemon=True).start()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = ""

    def ask(self, method, path, body=None, status=200, kind="application/json"):
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(link.close)
        data = None if body is None else body if isinstance(body, bytes) else json.dumps(body)
        link.request(method, path, data, {"Cookie": self.cookie, **({"Content-Type": kind} if data else {})})
        reply = link.getresponse()
        raw = reply.read()
        self.assertEqual(reply.status, status, raw[:300])
        self.headers = reply.headers
        return json.loads(raw) if reply.headers.get_content_type() == "application/json" else raw

    def sign_in(self):
        self.ask("POST", "/api/login", {"password": PASSWORD})
        self.cookie = self.headers["Set-Cookie"].split(";")[0]

    def settle(self):
        end = time.monotonic() + 10
        while self.app.jobs.shown:
            self.assertLess(time.monotonic(), end, "job did not finish")
            time.sleep(0.01)
        return self.ask("GET", "/api/state")

    def test_everything_except_the_page_needs_the_password(self):
        self.assertIn(b"<title>Cold Memory", self.ask("GET", "/"))
        for path in (*dashboard.READS, "/api/export"):
            self.ask("GET", path, status=401)
        for path in dashboard.CHANGES:
            self.ask("POST", path, {}, status=401)
        with mock.patch.object(dashboard.time, "sleep"):
            self.ask("POST", "/api/login", {"password": "wrong"}, status=401)
        self.sign_in()
        self.assertRegex(self.headers["Set-Cookie"], "HttpOnly; SameSite=Strict")
        self.ask("GET", "/api/state")
        self.ask("POST", "/api/logout", {})
        self.ask("GET", "/api/state", status=401)

    def test_requests_a_web_page_could_forge_are_refused(self):
        self.sign_in()
        self.ask("POST", "/api/remove", b'{"docs":"kit","version":"1"}', status=415, kind="text/plain")
        self.ask("GET", "/../cold_memory.py", status=404)

    def test_state_shows_sets_folders_and_activity(self):
        self.import_docs("1")
        self.sign_in()
        state = self.ask("GET", "/api/state")
        kit, = state["sets"]
        self.assertEqual((kit["files"], {f["name"]: f["files"] for f in kit["folders"]}), (2, {"guide": 1, "": 1}))
        event, = state["activity"]
        self.assertEqual((event["actor"], event["action"], event["detail"]), ("command line", "import", "2 added"))

    def test_upload_browse_search_edit_export_and_remove(self):
        self.sign_in()
        self.ask("POST", "/api/upload", {"docs": "notes", "version": "1", "files": [
            {"name": "home/router.md", "text": "Router\nThe violet cable goes in port two\n"}]}, status=202)
        self.assertEqual(self.settle()["sets"][0]["name"], "notes")
        self.assertEqual(self.ask("GET", "/api/files?docs=notes&version=1")["files"], ["home/router.md"])
        self.assertEqual(self.ask("GET", "/api/search?q=violet%20cable")["matches"][0]["line"], 2)
        self.assertEqual(self.ask("GET", "/api/read?source=notes/home/router.md&version=1")["lines"][0]["text"], "Router")
        self.assertTrue(self.ask("GET", "/api/export?docs=notes&version=1").startswith(b"SQLite format 3"))
        self.ask("POST", "/api/edit", {"docs": "notes", "version": "1", "new_docs": "house", "new_version": "2",
                                       "refresh_days": 3}, status=202)
        renamed, = self.settle()["sets"]
        self.assertEqual((renamed["name"], renamed["version"], renamed["refresh_days"]), ("house", "2", 0))
        self.assertEqual(self.ask("GET", "/api/search?q=violet")["matches"][0]["source"], "house/home/router.md")
        self.ask("POST", "/api/remove", {"docs": "house", "version": "2"}, status=202)
        state = self.settle()
        self.assertEqual((state["sets"], self.ask("GET", "/api/search?q=violet")["matches"]), ([], []))
        self.assertEqual([e["action"] for e in state["activity"]], ["remove", "edit", "upload"])
        self.assertEqual({p.name.split(".sqlite3")[0] for p in self.data.iterdir()},
                         {"catalog", "activity", "fetch.lock"})

    def test_a_full_queue_only_delays_the_daily_backup(self):
        import cold_memory_dashboard as dashboard
        from datetime import datetime, timezone
        self.import_docs("1")
        jobs, now = dashboard.Jobs(self.db), datetime.now(timezone.utc)
        jobs.shown = [{"docs": str(n), "version": "1"} for n in range(dashboard.MAX_QUEUED)]
        with self.assertRaisesRegex(ValueError, "too many"):
            jobs.back_up_due(now)
        jobs.shown = []
        jobs.back_up_due(now)
        self.assertEqual([job["action"] for job in jobs.shown], ["backup"])

    def test_one_waiting_refresh_does_not_hold_up_the_others(self):
        import cold_memory_dashboard as dashboard
        from datetime import datetime, timedelta, timezone
        for name in ("aa", "bb"):
            cold_memory.import_collection(self.db, name, "1", [("a.md", b"amber\n")], lambda: "x", ("owner/" + name, "", "main"))
        jobs = dashboard.Jobs(self.db)
        jobs.download("dashboard", "aa", "1", "owner/aa", "", "main")
        jobs.refresh_due(datetime.now(timezone.utc) + timedelta(days=30))
        self.assertEqual([job["docs"] for job in jobs.shown], ["aa", "bb"])

    def test_backups_can_be_made_and_are_listed(self):
        self.import_docs("1")
        self.ask("POST", "/api/backup", {}, status=401)
        self.sign_in()
        self.ask("POST", "/api/backup", {}, status=202)
        state = self.settle()
        self.assertEqual((len(state["backups"]), state["activity"][0]["action"]), (1, "backup"))

    def test_a_downloaded_copy_can_be_added_back(self):
        self.import_docs("1")
        self.sign_in()
        pack = self.ask("GET", "/api/export?docs=kit&version=1")
        self.ask("POST", "/api/remove", {"docs": "kit", "version": "1"}, status=202)
        self.settle()
        self.ask("POST", "/api/pack", pack, status=202, kind="application/octet-stream")
        state = self.settle()
        self.assertEqual([(s["name"], s["files"]) for s in state["sets"]], [("kit", 2)])
        self.assertEqual(state["activity"][0]["action"], "upload")
        self.ask("POST", "/api/pack", b"junk" * 500, status=400, kind="application/octet-stream")
        self.ask("POST", "/api/pack", pack, status=415, kind="text/plain")
        self.cookie = ""
        self.ask("POST", "/api/pack", pack, status=401, kind="application/octet-stream")
        self.assertEqual([p.name for p in self.data.iterdir() if "pack" in p.name], [])

    def test_renaming_onto_another_set_is_refused(self):
        self.import_docs("1")
        self.import_docs("2")
        self.sign_in()
        body = {"docs": "kit", "version": "1", "new_docs": "kit", "new_version": "2", "refresh_days": 0}
        self.assertIn("already exists", self.ask("POST", "/api/edit", body, status=400)["error"])
        with self.assertRaisesRegex(ValueError, "already exists"):
            cold_memory.edit_collection(self.db, "kit", "1", "kit", "2", 0)

    def test_bad_uploads_are_refused(self):
        self.sign_in()
        for files in ([], [{"name": "../x.md", "text": "a"}], [{"name": "x.exe", "text": "a"}], [{"name": "x.md"}], "x"):
            with self.subTest(files=files):
                self.ask("POST", "/api/upload", {"docs": "n", "version": "1", "files": files}, status=400)
        self.ask("POST", "/api/upload", {"docs": "a/b", "version": "1", "files": [{"name": "x.md", "text": "a"}]},
                 status=400)

    def store_remote(self):
        cold_memory.import_collection(self.db, "kit", "1", [("a.md", b"amber\n")], lambda: "origin",
                                      ("owner/kit", "docs", "main"))

    def test_due_sets_refresh_on_schedule_and_failures_are_logged(self):
        self.store_remote()
        now = datetime.now(timezone.utc)
        with mock.patch.object(cold_memory_fetch, "open_url", side_effect=AssertionError):
            self.app.jobs.refresh_due(now + timedelta(days=6))
            self.assertEqual(self.app.jobs.shown, [])
        calls = []

        def fail(db_path, *args):
            calls.append(args)
            raise OSError("no internet")

        with mock.patch.object(cold_memory_fetch, "fetch", side_effect=fail), \
                mock.patch.object(dashboard.sys, "stderr"):
            self.app.jobs.refresh_due(now + timedelta(days=8))
            self.sign_in()
            state = self.settle()
            self.app.jobs.refresh_due(now + timedelta(days=8))
            self.settle()
        self.assertEqual(calls, [("kit", "1", "owner/kit", "docs", "main")])
        event = state["activity"][0]
        self.assertEqual((event["actor"], event["action"], event["status"], event["detail"]),
                         ("schedule", "refresh", "failed", "no internet"))
        self.assertEqual(state["sets"][0]["files"], 1)

    def test_a_download_refused_for_low_space_is_reported(self):
        self.sign_in()
        with mock.patch.object(cold_memory_fetch, "MIN_FREE_BYTES", 1 << 62), \
                mock.patch.object(dashboard.sys, "stderr"):
            self.ask("POST", "/api/add", {"docs": "python", "version": "3.12"}, status=202)
            state = self.settle()
        self.assertEqual((state["activity"][0]["status"], state["last_download"]["status"]), ("failed", "failed"))
        self.assertIn("2 GiB free", state["activity"][0]["detail"])

    def test_documents_imported_one_at_a_time_are_shown(self):
        self.cli("import", "--source", "python/pathlib", "--version", "3.12", self.docs / "b.md")
        self.cli("import", "--source", "loose", "--version", "1", self.docs / "b.md")
        found, = cold_memory.list_collections(self.db)
        self.assertEqual((found["name"], found["version"], found["files"]), ("python", "3.12", 1))

    def test_upgrade_shows_documents_stored_before_sets_existed(self):
        self.cli("import", "--source", "python/pathlib", "--version", "3.12", self.docs / "b.md")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE collection")
            db.execute("DROP TABLE section")
            db.execute("PRAGMA user_version = 2")
        self.assertEqual(self.cli("upgrade"), {"status": "upgraded"})
        self.assertEqual([item["name"] for item in cold_memory.list_collections(self.db)], ["python"])
        self.assertEqual(len(self.recall("3.12", "blue")), 1)

    def test_refresh_setting_survives_a_refresh(self):
        self.store_remote()
        cold_memory.edit_collection(self.db, "kit", "1", "kit", "1", 30)
        self.store_remote()
        self.assertEqual(cold_memory.list_collections(self.db)[0]["refresh_days"], 30)

    def test_searches_by_an_ai_are_counted_and_misses_listed(self):
        import cold_memory_mcp
        self.import_docs("1")
        for query in ("amber switch", "zebra", "zebra"):
            cold_memory_mcp.search_docs(self.db, query)
        found = activity.searches(self.db)
        self.assertEqual((found["total"], found["found"]), (3, 1))
        self.assertEqual([(m["query"], m["times"]) for m in found["missing"]], [("zebra", 2)])
