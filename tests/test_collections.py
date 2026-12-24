from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "cold_memory.py"
sys.path.insert(0, str(ROOT))
import cold_memory  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data, self.docs = self.root / "data", self.root / "docs"
        self.data.mkdir()
        self.docs.mkdir()
        self.db = self.data / "catalog.sqlite3"
        self.env = {**os.environ, "COLD_MEMORY_DATA_DIR": str(self.data)}

    def write(self, name, text):
        path = self.docs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())

    def cli(self, *args, ok=True, data=None):
        run = subprocess.run([sys.executable, str(CLI), *map(str, args)], env=self.env, input=data,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode == 0, ok, run.stderr or run.stdout)
        return json.loads(run.stdout) if ok else run.stderr

    def import_docs(self, version="1", **kwargs):
        return self.cli("import-dir", "--source", "kit", "--version", version, self.docs, **kwargs)

    def recall(self, version, query):
        return self.cli("recall", "--version", version, query)["matches"]


class ImportDirTest(Base):
    def test_imports_nested_text_and_reports_each_skipped_file(self):
        self.write("guide/start.md", "Intro\nThe amber switch\n")
        self.write("api.rst", "The violet switch\n")
        self.write("logo.png", b"\x89PNG")
        self.write("latin.txt", b"caf\xe9 switch\n")
        self.write("empty.md", "\n")
        self.write(".git/notes.md", "hidden switch\n")
        os.symlink(self.docs / "api.rst", self.docs / "link.rst")
        result = self.import_docs()
        self.assertEqual((result["added"], result["updated"], result["removed"]), (2, 0, 0))
        self.assertEqual({item["file"]: item["reason"] for item in result["skipped"]},
                         {"latin.txt": "not UTF-8 text", "empty.md": "no text"})
        hit, = self.recall("1", "amber switch")
        self.assertEqual((hit["source"], hit["line"]), ("kit/guide/start.md", 2))
        self.assertEqual(self.recall("1", "hidden"), [])

    def test_rerun_updates_removes_and_skips_unchanged_for_one_version_only(self):
        self.write("a.md", "amber\n")
        self.write("b.md", "blue\n")
        self.write("c.md", "cyan\n")
        self.import_docs("1")
        self.import_docs("2")
        self.write("a.md", "violet\n")
        (self.docs / "b.md").unlink()
        result = self.import_docs("2")
        self.assertEqual([result[k] for k in ("added", "updated", "unchanged", "removed")], [0, 1, 1, 1])
        self.assertEqual(self.recall("2", "amber") + self.recall("2", "blue"), [])
        self.assertEqual(len(self.recall("1", "amber") + self.recall("1", "blue")), 2)

    def test_folder_without_usable_text_leaves_the_collection_alone(self):
        self.write("a.md", "amber\n")
        self.import_docs()
        (self.docs / "a.md").unlink()
        self.assertIn("no usable text", self.import_docs(ok=False))
        self.assertEqual(len(self.recall("1", "amber")), 1)

    def test_similar_collection_names_do_not_affect_each_other(self):
        self.write("a.md", "amber\n")
        self.cli("import-dir", "--source", "kit_x", "--version", "1", self.docs)
        self.cli("import-dir", "--source", "kitax", "--version", "1", self.docs)
        self.write("b.md", "blue\n")
        (self.docs / "a.md").unlink()
        self.cli("import-dir", "--source", "kit_x", "--version", "1", self.docs)
        self.assertEqual([m["source"] for m in self.recall("1", "amber")], ["kitax/a.md"])

    def test_file_over_one_mebibyte_keeps_original_line_numbers(self):
        self.write("big.txt", "filler text here\n" * 80000 + "needle amber\n")
        self.import_docs()
        self.assertEqual(self.recall("1", "needle")[0]["line"], 80001)

    def test_other_text_file_types_can_be_included(self):
        self.write("Actor.h", "/** Event when play begins. */\nvirtual void BeginPlay();\n")
        self.write("a.md", "amber\n")
        self.assertEqual(self.import_docs()["added"], 1)
        self.cli("import-dir", "--source", "kit", "--version", "1", "--include", ".h", self.docs)
        self.assertEqual(self.recall("1", "BeginPlay")[0]["source"], "kit/Actor.h")
        self.assertIn("such as .h", self.cli("import-dir", "--source", "kit", "--version", "1", "--include", "*",
                                             self.docs, ok=False))

    def test_html_is_reduced_to_its_readable_text(self):
        self.write("page.html", "<html><head><title>Kit</title><style>p{color:amber}</style></head><body>"
                   "<nav>menu amber</nav><h1>Actors</h1><p>Spawn &amp; <b>destroy</b> actors</p>"
                   "<script>var amber</script><pre>one\n  two</pre></body></html>")
        self.import_docs()
        self.assertEqual(self.recall("1", "destroy")[0]["text"], "Spawn & destroy actors")
        self.assertEqual(self.recall("1", "two")[0]["text"], "  two")
        self.assertEqual(self.recall("1", "amber"), [])


class SearchTest(Base):
    def setUp(self):
        super().setUp()
        self.write("a.md", "Start\nThe amber switch opens the gate\nMore\n")
        self.import_docs("1")
        self.cli("import-dir", "--source", "other", "--version", "9", self.docs)

    def test_search_can_span_everything_or_one_collection(self):
        found = cold_memory.search(self.db, "amber switch")
        self.assertEqual({m["source"] for m in found["matches"]}, {"kit/a.md", "other/a.md"})
        found = cold_memory.search(self.db, "amber switch", collection="kit", version="1")
        self.assertEqual((found["status"], [m["source"] for m in found["matches"]]), ("ok", ["kit/a.md"]))
        self.assertEqual(cold_memory.search(self.db, "amber", collection="ki")["matches"], [])

    def test_search_labels_a_loose_match_as_partial(self):
        found = cold_memory.search(self.db, "how does the amber lever open", collection="kit")
        self.assertEqual((found["status"], found["matches"][0]["line"]), ("partial", 2))
        self.assertEqual(cold_memory.search(self.db, "the zebra")["status"], "insufficient_evidence")

    def test_read_returns_surrounding_lines(self):
        page = cold_memory.read_lines(self.db, "kit/a.md", "1", 2, 5)
        self.assertEqual([(line["line"], line["text"]) for line in page["lines"]],
                         [(2, "The amber switch opens the gate"), (3, "More"), (4, "")])
        self.assertEqual(cold_memory.read_lines(self.db, "kit/none.md", "1", 1, 5)["status"],
                         "insufficient_evidence")

    def test_list_reports_each_collection_with_size_and_age(self):
        kit, other = self.cli("list")["collections"]
        self.assertEqual((kit["name"], kit["version"], kit["files"], other["name"]), ("kit", "1", 1, "other"))
        self.assertRegex(kit["imported_at"], r"^\d{4}-\d\d-\d\dT")

    def test_export_writes_a_portable_catalog_with_only_the_chosen_docs(self):
        pack = self.root / "pack.sqlite3"
        self.assertEqual(self.cli("export", "--source", "kit", pack)["files"], 1)
        self.assertEqual({m["source"] for m in cold_memory.search(pack, "amber")["matches"]}, {"kit/a.md"})
        self.assertIn("already exists", self.cli("export", "--source", "kit", pack, ok=False))
        self.assertIn("nothing to export", self.cli("export", "--source", "nope", self.root / "x", ok=False))
        self.assertFalse((self.root / "x").exists())


class SectionTest(Base):
    GUIDE = ("# Widgets\n\nIntro text.\n\n## Saving results\n\nUse a store.\nIt remembers every answer.\n\n"
             "## Removing things\n\nCall drop.\n")

    def setUp(self):
        super().setUp()
        self.write("guide.md", self.GUIDE)
        self.write("other.md", "# Other\n\nA store is a shop.\n\n## Opening times\n\nThe store opens at nine.\n")
        self.import_docs()

    def find(self, query, **kwargs):
        return cold_memory.search(self.db, query, collection="kit", **kwargs)

    def test_words_spread_over_a_section_find_it_and_return_all_of_it(self):
        found = self.find("how do I save an answer in the store")
        best = found["matches"][0]
        self.assertEqual((found["status"], best["source"], best["title"]), ("ok", "kit/guide.md", "Saving results"))
        self.assertEqual((best["start"], best["end"]), (5, 8))
        self.assertEqual(best["section"], "## Saving results\n\nUse a store.\nIt remembers every answer.")
        self.assertIn(best["line"], range(5, 9))
        self.assertEqual(best["text"], self.GUIDE.split("\n")[best["line"] - 1])

    def test_text_before_the_first_heading_carries_the_page_title(self):
        self.write("intro.mdx", "---\nid: 'x'\ntitle: 'Row rules'\n---\n\nKeep strangers out.\n\n## Next\n\nMore.\n")
        self.write("plain.md", "Turquoise first.\n\n# Real title\n\nMore.\n")
        self.import_docs()
        self.assertEqual(self.find("strangers")["matches"][0]["title"], "Row rules")
        self.assertEqual(self.find("turquoise")["matches"][0]["title"], "Real title")

    def test_a_search_sees_one_moment_even_while_docs_are_removed(self):
        from unittest import mock
        real = cold_memory.with_section

        def remove_first(db, match, **kwargs):
            if cold_memory.holds(self.db, "kit"):
                cold_memory.remove_collection(self.db, "kit", "1")
            return real(db, match, **kwargs)
        with mock.patch.object(cold_memory, "with_section", remove_first):
            self.assertEqual(self.find("saving answers")["matches"][0]["title"], "Saving results")
        self.assertEqual(self.find("saving answers")["matches"], [])

    def test_a_heading_with_nothing_under_it_is_never_the_answer(self):
        self.write("a.md", "# Kit\n\nIntro.\n\n## Amber\n\n### Early\n\nThe amber lamp was lit in May.\n\n## Amber lamp\n")
        self.write("b.rst", "Kit\n===\n\nCyan\n----\n\nFirst\n~~~~~\n\nThe cyan lamp was lit in June.\n")
        self.import_docs()
        for query, answer in (("amber", "in May"), ("when was the amber lamp", "in May"), ("when was cyan", "in June")):
            with self.subTest(query=query):
                self.assertIn(answer, self.find(query)["matches"][0]["section"])
        self.write("a.md", "# Kit\n\nPlain.\n")
        self.import_docs()
        self.assertNotIn("kit/a.md", [match["source"] for match in self.find("amber")["matches"]])

    def test_a_declaration_with_nothing_under_it_keeps_its_own_section(self):
        self.write("api.rst", ".. function:: amber(x)\n\n.. function:: cyan(y)\n")
        self.import_docs()
        self.assertEqual(self.find("amber")["matches"][0]["title"], "amber(x)")

    def test_a_heading_equal_to_the_file_name_keeps_its_own_title(self):
        self.write("notes.md", "# Overview\n\nFirst.\n\n## notes.md\n\nMagenta here.\n")
        self.import_docs()
        self.assertEqual(self.find("magenta")["matches"][0]["title"], "notes.md")

    def test_a_large_file_of_tiny_lines_is_skipped(self):
        self.write("tiny.md", "# ab\n" * 400_000)
        self.write("small.md", "x\n" * 400_000)  # under 1 MiB, as import allows
        result = self.import_docs()
        self.assertEqual(result["skipped"], [{"file": "tiny.md", "reason": "too many lines"}])
        self.assertEqual(self.find("x")["matches"][0]["source"], "kit/small.md")

    def test_a_web_page_with_endless_blocks_is_skipped(self):
        self.write("big.html", "<p>x" * (cold_memory.MAX_FILE_LINES + 1))
        self.assertEqual(self.import_docs()["skipped"], [{"file": "big.html", "reason": "too many lines"}])

    def test_each_page_appears_once(self):
        sources = [match["source"] for match in self.find("store")["matches"]]
        self.assertEqual(sorted(sources), ["kit/guide.md", "kit/other.md"])

    def test_changed_and_removed_pages_leave_no_sections_behind(self):
        # The newest document's number is used again, so a leftover would cite the wrong page.
        self.write("other.md", "# Other\n\nNothing here.\n")
        self.import_docs()
        self.assertEqual(self.find("opening nine")["matches"], [])
        self.cli("remove", "--source", "kit", "--version", "1")
        self.assertEqual(self.find("store")["matches"], [])

    def test_a_catalog_from_the_previous_format_gains_sections(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE IF EXISTS section")
            db.execute("PRAGMA user_version = 3")
        self.assertEqual(self.cli("upgrade"), {"status": "upgraded"})
        self.assertEqual(self.find("saving answers")["matches"][0]["title"], "Saving results")


class PackTest(Base):
    def setUp(self):
        super().setUp()
        self.write("a.md", "Start\nThe amber switch\n")
        self.import_docs("1")
        self.pack = self.root / "pack.sqlite3"
        self.cli("export", "--source", "kit", self.pack)
        self.other = self.root / "other"
        self.other.mkdir()
        self.env["COLD_MEMORY_DATA_DIR"] = str(self.other)

    def change_pack(self, sql, *values):
        with closing(sqlite3.connect(self.pack)) as db, db:
            db.execute(sql, values)

    def test_a_pack_replaces_the_same_set_and_leaves_others_alone(self):
        self.write("b.md", "old blue\n")
        self.import_docs("1")
        self.import_docs("2")
        self.assertEqual(self.cli("import-pack", self.pack)["files"], 1)
        self.assertEqual(self.recall("1", "blue"), [])
        self.assertEqual(len(self.recall("2", "blue")), 1)
        hit, = self.recall("1", "amber")
        self.assertEqual((hit["source"], hit["line"]), ("kit/a.md", 2))
        self.assertRegex(hit["revision"], "^[0-9a-f]{64}$")

    def test_a_pack_from_the_previous_format_still_imports(self):
        self.change_pack("DROP TABLE section")
        self.change_pack("PRAGMA user_version = 3")
        self.cli("import-pack", self.pack)
        self.assertEqual(cold_memory.search(self.other / "catalog.sqlite3", "amber switches")["status"], "ok")

    def test_damaged_or_foreign_files_change_nothing(self):
        self.import_docs("1")
        self.change_pack("UPDATE document SET source = 'elsewhere/a.md'")
        self.assertIn("nothing to import", self.cli("import-pack", self.pack, ok=False))
        self.change_pack("UPDATE document SET source = 'kit/a.md', body = ?", zlib.compress(b"x" * (9 << 20)))
        self.assertIn("kit/a.md", self.cli("import-pack", self.pack, ok=False))
        self.pack.write_bytes(b"not a database, just some text that is long enough" * 40)
        self.assertIn("cold-memory:", self.cli("import-pack", self.pack, ok=False))
        self.assertEqual(len(self.recall("1", "amber")), 1)

    def test_a_pack_with_an_empty_set_changes_nothing(self):
        self.cli("import-dir", "--source", "extra", "--version", "1", self.docs)
        self.change_pack("INSERT INTO collection SELECT 'extra', version, origin, imported_at, repo, path, ref, refresh_days "
                         "FROM collection")
        self.assertIn("nothing to import", self.cli("import-pack", self.pack, ok=False))
        self.assertEqual(self.recall("1", "amber")[0]["source"], "extra/a.md")

    def test_every_file_that_can_be_stored_can_be_moved(self):
        (self.root / "long.txt").write_text("x\n" * 500_001)
        self.cli("import", "--source", "kit/long.txt", "--version", "1", self.root / "long.txt")
        moved = self.root / "moved.sqlite3"
        self.cli("export", "--source", "kit", moved)
        self.assertEqual(self.cli("import-pack", moved)["files"], 1)

    def test_text_in_place_of_packed_bytes_is_refused_before_it_is_read(self):
        from unittest import mock
        self.change_pack("UPDATE document SET body = 'a' || char(0) || hex(zeroblob(10000000))")
        with mock.patch.object(cold_memory, "unpacked", side_effect=AssertionError("it was read")):
            with self.assertRaisesRegex(ValueError, "damaged"):
                cold_memory.import_pack(self.other / "catalog.sqlite3", self.pack)

    def test_a_pack_with_odd_names_dates_or_huge_text_is_refused(self):
        self.change_pack("UPDATE document SET source = 'kit/a' || char(0) || 'b.md'")
        self.assertIn("damaged", self.cli("import-pack", self.pack, ok=False))
        self.change_pack("UPDATE document SET source = 'kit/a.md', body = zeroblob(20000000)")
        self.assertIn("damaged", self.cli("import-pack", self.pack, ok=False))
        self.change_pack("UPDATE document SET body = ?", zlib.compress(b"amber"))
        self.change_pack("UPDATE collection SET imported_at = '2026-01-01T00:00:00'")
        self.assertIn("damaged", self.cli("import-pack", self.pack, ok=False))

    def test_a_pack_cannot_point_refreshes_somewhere_unsafe(self):
        self.change_pack("UPDATE collection SET repo = 'http://10.0.0.1/x', refresh_days = 1")
        self.cli("import-pack", self.pack)
        stored, = cold_memory.list_collections(self.other / "catalog.sqlite3")
        self.assertEqual((stored["repo"], stored["refresh_days"]), (None, 0))


class FetchTest(Base):
    def archive(self, files, commit="c" * 40):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": commit}) as tar:
            for name, body in files.items():
                info = tarfile.TarInfo("repo-main/" + name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        out.seek(0)
        return out

    def test_fetch_stores_the_whole_docs_folder_with_its_origin(self):
        import cold_memory_fetch as fetch
        urls = []

        def opener(url):
            urls.append(url)
            return self.archive({"docs/a.md": b"amber\n", "docs/sub/b.md": b"blue\n", "src/c.md": b"cyan\n"})

        result = fetch.fetch(self.db, "kit", "2", repo="owner/kit", path="docs", ref="main", opener=opener)
        self.assertEqual(urls, ["https://codeload.github.com/owner/kit/tar.gz/main"])
        self.assertEqual(result["added"], 2)
        listed, = cold_memory.list_collections(self.db)
        self.assertEqual(listed["origin"], "https://github.com/owner/kit/tree/" + "c" * 40 + "/docs")
        self.assertEqual(cold_memory.search(self.db, "cyan")["matches"], [])

    def test_an_unchanged_repository_is_not_downloaded_again(self):
        import cold_memory_fetch as fetch
        big = {"docs/a.md": b"amber\n", "docs/z.txt": "\n".join(os.urandom(40).hex() for _ in range(15000)).encode()}
        reads = []

        class Counted(io.BytesIO):
            def read(self, size=-1):
                data = super().read(size)
                reads.append(len(data))
                return data

        def get(commit, **changed):
            reads.clear()
            return fetch.fetch(self.db, "kit", "1", repo="owner/kit", path="docs", ref="main",
                               opener=lambda url: Counted(self.archive({**big, **changed}, commit).read()))

        get("a" * 40)
        full = sum(reads)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE collection SET imported_at = '2020-01-01T00:00:00+00:00', refresh_days = 30")
        result = get("a" * 40)
        self.assertEqual((result["added"], result["updated"], result["unchanged"]), (0, 0, 2))
        self.assertLess(sum(reads), full / 10)
        stored, = cold_memory.list_collections(self.db)
        self.assertEqual((stored["imported_at"] > "2026", stored["refresh_days"]), (True, 30))
        self.assertEqual(get("b" * 40, **{"docs/a.md": b"violet\n"})["updated"], 1)
        self.assertEqual(len(cold_memory.search(self.db, "violet")["matches"]), 1)

    def test_a_download_leaves_room_for_a_backup(self):
        import cold_memory_fetch as fetch
        from unittest import mock
        self.write("a.md", "amber\n")
        self.import_docs()
        with mock.patch.object(fetch.shutil, "disk_usage", return_value=mock.Mock(free=3 * 1024 ** 3)), \
                mock.patch.object(fetch, "catalog_bytes", return_value=5 * 1024 ** 3):
            with self.assertRaisesRegex(ValueError, "room for a backup"):
                fetch.run(self.db, "kit", "1", repo="owner/kit")

    def test_fetch_accepts_only_plain_github_names(self):
        import cold_memory_fetch as fetch
        for bad in ({"repo": "http://10.0.0.1/x"}, {"repo": "a/b/c"}, {"repo": "a/.."}, {"path": "../etc"},
                    {"ref": "main?x"}, {"ref": "a/../b"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fetch.fetch(self.db, "kit", "1", **{"repo": "owner/kit", **bad}, opener=self.fail)

    def test_known_docs_need_no_repository_and_unreal_explains_the_local_route(self):
        import cold_memory_fetch as fetch
        self.assertEqual(fetch.resolve("python", "3.12")[:2], ("python/cpython", "3.12"))
        self.assertEqual(fetch.resolve("flutter", "latest")[1], "main")
        with self.assertRaisesRegex(ValueError, "linked to Epic"):
            fetch.resolve("unreal", "5.6")
        with self.assertRaisesRegex(ValueError, "repo"):
            fetch.resolve("mystery", "latest")

    def test_failed_download_keeps_the_previous_docs(self):
        import cold_memory_fetch as fetch
        good = lambda url: self.archive({"a.md": b"amber\n"})
        fetch.fetch(self.db, "kit", "1", repo="owner/kit", opener=good)
        broken = io.BytesIO(self.archive({"a.md": os.urandom(50000)}, "d" * 40).read()[:20000])
        with self.assertRaises((OSError, EOFError, tarfile.TarError, ValueError)):
            fetch.fetch(self.db, "kit", "1", repo="owner/kit", opener=lambda url: broken)
        self.assertEqual(len(cold_memory.search(self.db, "amber")["matches"]), 1)


class McpTest(Base):
    def talk(self, *messages):
        run = subprocess.run([sys.executable, "-I", str(CLI), "serve-mcp"], env=self.env, timeout=30, text=True,
                             input="".join(json.dumps(m) + "\n" for m in messages), capture_output=True)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return [json.loads(line) for line in run.stdout.splitlines()]

    def call(self, tool, **arguments):
        reply, = self.talk({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": tool, "arguments": arguments}})
        return reply["result"]

    def test_handshake_lists_tools_and_ignores_notifications(self):
        hello, tools, unknown = self.talk(
            {"jsonrpc": "2.0", "id": 0, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "nope"})
        self.assertEqual(hello["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({t["name"] for t in tools["result"]["tools"]},
                         {"search_docs", "read_docs", "list_docs", "add_docs"})
        self.assertEqual(unknown["error"]["code"], -32601)

    def test_search_then_read(self):
        self.write("a.md", "Start\nThe amber switch\n")
        self.import_docs("1")
        found = json.loads(self.call("search_docs", query="amber switch", docs="kit")["content"][0]["text"])
        self.assertEqual((found["status"], found["matches"][0]["line"]), ("ok", 2))
        page = json.loads(self.call("read_docs", source="kit/a.md", version="1")["content"][0]["text"])
        self.assertEqual(page["lines"][0]["text"], "Start")

    def test_docs_an_ai_used_are_remembered_per_set_and_version(self):
        import cold_memory_activity as activity
        self.write("a.md", "Start\nThe amber switch\n")
        self.import_docs("1")
        self.import_docs("2")
        self.assertEqual(activity.used(self.db), {})
        self.call("search_docs", query="amber switch", version="2")
        self.call("read_docs", source="kit/a.md", version="2")
        self.call("search_docs", query="nothing like it")
        (key, (times, last)), = activity.used(self.db).items()
        self.assertEqual((key, times), (("kit", "2"), 2))
        self.assertRegex(last, r"^\d{4}-")

    def test_docs_removed_during_a_search_are_reported_as_not_stored(self):
        import cold_memory_mcp as mcp
        from unittest import mock
        self.write("a.md", "amber\n")
        self.import_docs()
        real = cold_memory.search

        def remove_first(*args, **kwargs):
            cold_memory.remove_collection(self.db, "kit", "1")
            return real(*args, **kwargs)
        with mock.patch.object(cold_memory, "search", remove_first):
            self.assertEqual(mcp.find(self.db, "amber", "kit", None, 5)["status"], "docs_not_stored")

    def test_miss_names_the_docs_that_are_stored(self):
        found = json.loads(self.call("search_docs", query="amber", docs="unreal")["content"][0]["text"])
        self.assertEqual(found["status"], "docs_not_stored")

    def test_bad_arguments_are_a_tool_error_and_the_server_survives(self):
        bad, good = self.talk(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_docs", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertTrue(bad["result"]["isError"])
        self.assertEqual(good["result"], {})

    def test_add_docs_reports_a_refused_download(self):
        result = self.call("add_docs", docs="unreal", version="5.6")
        self.assertTrue(result["isError"])
        self.assertIn("linked to Epic", result["content"][0]["text"])
