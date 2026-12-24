from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import sqlite3
from urllib.parse import parse_qs, urlsplit

import cold_memory
import cold_memory_dashboard as dashboard
import cold_memory_fetch as fetch
import cold_memory_popular as popular
from tests.test_collections import Base

TODAY = date(2026, 12, 23)


class Wikipedia:
    """A small stand-in for the two Wikipedia services, with old pages below id 100 and new ones above."""

    def __init__(self):
        self.pages = {10: ("Old Film", 1, "An old amber film."), 11: ("Famous Person", 1, "A violet person."),
                      101: ("New Film", 1, "A film from 2026.\n\n\n== Plot ==\nA cyan robot sings.\n\n\n"
                                           "== References ==\nignored footnote"),
                      102: ("Robot Page", 1, "Only robots read this."), 12: ("Mercury", 1, "may refer to")}
        self.views = {"Old_Film": 900, "Famous_Person": 500, "New_Film": 300, "Robot_Page": 800, "Mercury": 700,
                      "Main_Page": 9999, "Special:Search": 9999, "List_of_films": 600, "New_Movie": 50}
        self.asked, self.texts = [], 0

    def __call__(self, url):
        self.asked.append(url)
        parts = urlsplit(url)
        if "pageviews" in url:
            names = [n for n in self.views if "mobile-web" not in url or n != "Robot_Page"]
            return {"items": [{"articles": [{"article": n, "views": self.views[n]} for n in names]}]}
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        if query.get("list") == "logevents":
            return {"query": {"logevents": [{"pageid": 100}]}}
        if "titles" in query:
            moved = {"New Movie": "New Film"}
            by_title = {title: page for page, (title, *_) in self.pages.items()}
            names = query["titles"].split("|")
            wanted = [moved.get(n.replace("_", " "), n.replace("_", " ")) for n in names]
            return {"query": {"normalized": [{"from": n, "to": n.replace("_", " ")} for n in names],
                              "redirects": [{"from": a, "to": b} for a, b in moved.items() if a.replace(" ", "_") in names],
                              "pages": [self.info(by_title[t]) if t in by_title else {"title": t, "missing": True}
                                        for t in dict.fromkeys(wanted)]}}
        pages = [int(value) for value in query["pageids"].split("|")]
        if "extracts" in query["prop"]:
            self.texts += 1
            page, = pages
            title, rev, text = self.pages[page]
            return {"query": {"pages": [{"pageid": page, "title": title, "extract": text,
                                         "revisions": [{"revid": rev, "timestamp": "2026-12-20T10:00:00Z"}]}]}}
        return {"query": {"pages": [self.info(p) if p in self.pages else {"pageid": p, "missing": True} for p in pages]}}

    def info(self, page):
        title, rev, _ = self.pages[page]
        extra = {"pageprops": {"disambiguation": ""}} if title == "Mercury" else {}
        return {"pageid": page, "title": title, "lastrevid": rev, "length": 5000, **extra}


class PopularTest(Base):
    def setUp(self):
        super().setUp()
        self.wiki = Wikipedia()

    def update(self, today=TODAY, **kwargs):
        return popular.fetch(self.db, "popular", "latest", ask=self.wiki, today=today, days=3, **kwargs)

    def names(self):
        return [name for name, _ in cold_memory.list_files(self.db, "popular", "latest")]

    def test_new_topics_come_first_and_junk_is_left_out(self):
        self.assertEqual(self.update(limit=2)["added"], 2)
        self.assertEqual(self.names(), ["New Film.md", "Old Film.md"])
        self.update()
        self.assertEqual(self.names(), ["Famous Person.md", "New Film.md", "Old Film.md"])

    def test_a_page_keeps_its_source_licence_dates_and_sections(self):
        self.update()
        hit = cold_memory.search(self.db, "robot that sings", collection="popular")["matches"][0]
        self.assertEqual((hit["title"], hit["source"]), ("Plot", "popular/New Film.md"))
        text = "\n".join(line["text"] for line in cold_memory.read_lines(self.db, hit["source"], "latest", 1, 50)["lines"])
        for expected in ("https://en.wikipedia.org/w/index.php?oldid=1", "CC BY-SA 4.0", "edited 2026-12-20",
                         "stored 2026-12-23"):
            self.assertIn(expected, text)
        self.assertNotIn("footnote", text)

    def test_only_changed_pages_are_downloaded_again_and_deleted_ones_go(self):
        self.update()
        self.wiki.texts = 0
        self.wiki.pages[101] = ("New Film", 2, "It won a teal award.")
        del self.wiki.pages[11]
        asked = len(self.wiki.asked)
        result = self.update(TODAY + timedelta(1))
        self.assertEqual((self.wiki.texts, result["updated"], result["removed"]), (1, 1, 1))
        self.assertEqual(sum("pageviews" in url for url in self.wiki.asked[asked:]), 2)
        self.assertEqual(self.names(), ["New Film.md", "Old Film.md"])
        self.assertEqual(len(cold_memory.search(self.db, "teal award")["matches"]), 1)

    def test_a_short_turn_stores_what_it_has_and_the_next_continues(self):
        self.assertEqual((self.update(seconds=0)["added"], popular.waiting(self.db)), (1, 2))
        board = dashboard.Jobs(self.db)
        board.refresh_due(datetime.now(timezone.utc))
        self.assertEqual([job["docs"] for job in board.shown], ["popular"])
        self.update()
        self.assertEqual((len(self.names()), popular.waiting(self.db)), (3, 0))

    def test_a_short_turn_never_drops_pages_that_are_still_there(self):
        self.update(limit=2)
        for number in (103, 104, 105):
            self.wiki.pages[number] = (f"Newer {number}", 1, "Fresh text.")
            self.wiki.views[f"Newer_{number}"] = 5000
        later = TODAY + timedelta(2)
        self.update(later, limit=2, seconds=0)
        self.assertEqual(self.names(), ["New Film.md", "Newer 103.md", "Old Film.md"])
        self.update(later, limit=2)
        self.assertEqual(self.names(), ["Newer 103.md", "Newer 104.md"])

    def test_a_page_that_took_over_a_title_is_not_replaced_by_the_old_one(self):
        self.update()
        self.wiki.pages[11] = ("Moved Person", 1, "A violet person.")
        self.wiki.pages[107] = ("Famous Person", 1, "A crimson newcomer.")
        self.wiki.pages[108] = ("Other Topic", 1, "Something else.")
        self.wiki.pages[109] = ("Third Topic", 1, "Something more.")
        self.wiki.views = {"Famous_Person": 900000, "Other_Topic": 800000, "Third_Topic": 700000}
        later = TODAY + timedelta(31)  # after the title has been looked up again
        for _ in range(2):
            self.update(later, limit=3, seconds=0)
            self.assertGreater(popular.waiting(self.db), 0)
            text = cold_memory.read_lines(self.db, "popular/Famous Person.md", "latest", 1, 20)["lines"]
            self.assertIn("A crimson newcomer.", [line["text"] for line in text])

    def test_a_topic_comes_with_the_opening_of_its_page(self):
        import cold_memory_mcp as mcp
        self.wiki.pages[112] = ("Violet Star", 1, "Violet Star (1950 - 2026) was a singer.\n\n== Career ==\nViolet Star sang on stage.")
        self.wiki.views["Violet_Star"] = 500
        self.update()
        match = mcp.find(self.db, "violet star sang on stage", "popular", None, 1)["matches"][0]
        self.assertNotIn("1950", match["section"])
        self.assertEqual(match["opening"], "Violet Star (1950 - 2026) was a singer.")
        first = mcp.find(self.db, "violet star 1950 singer", "popular", None, 1)["matches"][0]
        self.assertNotIn("opening", first)  # already in the section

    def test_two_chosen_topics_never_share_one_file(self):
        self.wiki.pages[110], self.wiki.pages[111] = ("Fire/Water", 1, "Slash topic."), ("Fire-Water", 1, "Dash topic.")
        self.wiki.views.update({"Fire/Water": 400, "Fire-Water": 300})
        self.update()
        self.assertEqual([n for n in self.names() if "Fire" in n], ["Fire-Water (111).md", "Fire-Water.md"])
        for word in ("slash topic", "dash topic"):
            self.assertEqual(len(cold_memory.search(self.db, word, collection="popular", limit=1)["matches"]), 1)

    def test_names_are_looked_up_again_and_forgotten_ones_dropped(self):
        self.wiki.views["Coming_Soon"] = 400
        self.update()
        self.wiki.pages[106] = ("Coming Soon", 1, "It is here.")
        del self.wiki.views["New_Movie"]
        self.update(TODAY + timedelta(4))
        self.assertIn("Coming Soon.md", self.names())
        with closing(sqlite3.connect(popular.state_path(self.db))) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM name WHERE name = 'New_Movie'").fetchone(), (0,))

    def test_an_error_on_the_way_keeps_everything_stored(self):
        self.update()

        def broken(url):
            raise OSError("503")
        self.wiki, good = broken, self.wiki
        with self.assertRaises(OSError):
            self.update(TODAY + timedelta(1))
        self.wiki = good
        self.assertEqual(len(self.names()), 3)

    def test_it_is_a_known_set_refreshed_every_day(self):
        self.assertEqual(fetch.resolve("popular", "latest"), (popular.REPO, "", ""))
        self.assertEqual(fetch.resolve("anything", "latest", popular.REPO, "", ""), (popular.REPO, "", ""))
        self.update()
        self.assertEqual(cold_memory.list_collections(self.db)[0]["refresh_days"], 1)
