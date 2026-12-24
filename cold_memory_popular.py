"""Keep the topics people look up most, newest first, from Wikipedia's public reading figures.

Which pages are read is CC0 data. The text is CC BY-SA 4.0, so every stored page names its source and licence.
"""

from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import zlib

import cold_memory
import cold_memory_web

REPO = "wikipedia:popular"
AGENT = "cold-memory (https://github.com/goingafk/cold-memory)"
LIMIT = 10_000
DAYS = 365
# Pages created from this date on are taken first: a model is least likely to know them.
SINCE = "2025-01-01"
TURN_SECONDS = 240
SETTLED = timedelta(days=7)
# Names are looked up again, because pages move and missing ones get written.
RECHECK, RECHECK_MISSING = timedelta(days=30), timedelta(days=3)
READS = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia"
API = "https://en.wikipedia.org/w/api.php"
NOT_A_TOPIC = re.compile(r"(?:Special|Wikipedia|Portal|File|Help|Category|Template|User|Talk|User_talk|Wikipedia_talk|"
                         r"Draft|Module|MediaWiki|WP):|(?:Lists?_of_|Deaths_in_)|(?:Main_Page|-|[Uu]ndefined)$")
LAST_PART = re.compile(r"\n== *(?:References|Notes|Citations|Sources|See also|External links|Further reading|"
                       r"Bibliography) *==\n.*?(?=\n== *[^=]|\Z)", re.DOTALL)
SCHEMA = """
    CREATE TABLE IF NOT EXISTS day (at TEXT PRIMARY KEY, reads BLOB);
    CREATE TABLE IF NOT EXISTS name (name TEXT PRIMARY KEY, page INTEGER, checked TEXT);
    CREATE TABLE IF NOT EXISTS page (id INTEGER PRIMARY KEY, title TEXT, held INTEGER, fetched TEXT, file TEXT, body BLOB);
    CREATE TABLE IF NOT EXISTS fact (name TEXT PRIMARY KEY, value)
"""


def get(url):
    """Return one JSON answer, or None if there is none. Slows down when asked to."""
    for attempt in range(6):
        try:
            request = Request(url, headers={"User-Agent": AGENT})
            with urlopen(request, timeout=60, context=cold_memory_web.tls()) as reply:
                found = json.loads(reply.read(32 << 20))
            if "error" not in found:
                return found
            problem, wait = found["error"].get("code", "error"), 5
        except HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code != 429 and exc.code < 500:
                raise
            problem, wait = exc.code, int(exc.headers.get("Retry-After") or 5) if \
                (exc.headers.get("Retry-After") or "5").isdecimal() else 5
        except (OSError, ValueError) as exc:
            problem, wait = exc, 5
        time.sleep(min(60, wait) * (attempt + 1))
    raise OSError(f"Wikipedia did not answer ({problem}); nothing was changed")


def api(ask, **values):
    found = ask(f"{API}?{urlencode({'action': 'query', 'format': 'json', 'formatversion': 2, 'maxlag': 5, **values})}")
    return found["query"]


def groups(items, size=50):
    items = list(items)
    return (items[start:start + size] for start in range(0, len(items), size))


def state_path(db_path):
    return db_path.parent / "popular.sqlite3"


def read_days(db, ask, today, days):
    """Fetch the daily most-read lists that are missing, and drop the ones that are too old."""
    wanted = [(today - timedelta(back)).isoformat() for back in range(1, days + 1)]
    stored = {at for at, in db.execute("SELECT at FROM day")}
    for at in wanted:
        if at in stored:
            continue
        both = [ask(f"{READS}/{access}/{at.replace('-', '/')}") for access in ("all-access", "mobile-web")]
        if not all(both):
            continue  # not published yet; tried again next time
        full, mobile = ([[a["article"], a["views"]] for a in found["items"][0]["articles"]
                         if not NOT_A_TOPIC.match(a["article"])] for found in both)
        packed = zlib.compress(json.dumps([full, [name for name, _ in mobile]]).encode("utf-8"))
        with db:
            db.execute("INSERT INTO day VALUES (?, ?)", (at, packed))
    with db:
        db.execute("DELETE FROM day WHERE at < ?", (wanted[-1],))


def count_reads(db):
    """Return views by name. Names no phone reader opens, or seen on one day only, are mostly automated traffic."""
    views, seen, phones = Counter(), Counter(), set()
    for packed, in db.execute("SELECT reads FROM day"):
        full, mobile = json.loads(zlib.decompress(packed))
        phones.update(mobile)
        for name, count in full:
            views[name] += count
            seen[name] += 1
    return {name: count for name, count in views.items() if name in phones and seen[name] > 1}


def find_pages(db, ask, names, today):
    """Look up which page each new name leads to; 0 means none that can be used."""
    with db:
        db.executemany("DELETE FROM name WHERE name = ?",
                       [row for row in db.execute("SELECT name FROM name").fetchall() if row[0] not in names])
    known = {name for name, in db.execute("SELECT name FROM name WHERE checked > CASE WHEN page THEN ? ELSE ? END",
                                          ((today - RECHECK).isoformat(), (today - RECHECK_MISSING).isoformat()))}
    for some in groups(sorted(names - known)):
        found = api(ask, prop="info|pageprops", ppprop="disambiguation", redirects=1, titles="|".join(some))
        steps = {step["from"]: step["to"] for kind in ("normalized", "redirects") for step in found.get(kind, ())}
        pages = {page["title"]: page["pageid"] for page in found.get("pages", ())
                 if "pageid" in page and "disambiguation" not in page.get("pageprops", {})}
        with db:
            for name in some:
                title = steps.get(name, name.replace("_", " "))
                db.execute("INSERT OR REPLACE INTO name VALUES (?, ?, ?)",
                           (name, pages.get(steps.get(title, title), 0), today.isoformat()))


def first_new_page(db, ask):
    """Page numbers only go up, so one number separates new pages from old ones."""
    kept = db.execute("SELECT value FROM fact WHERE name = ?", ("since " + SINCE,)).fetchone()
    if kept:
        return kept[0]
    found = api(ask, list="logevents", letype="create", lenamespace=0, ledir="newer", lelimit=50,
                lestart=SINCE + "T00:00:00Z")
    numbers = sorted(event["pageid"] for event in found["logevents"] if event.get("pageid"))
    with db:
        db.execute("INSERT INTO fact VALUES (?, ?)", ("since " + SINCE, numbers[len(numbers) // 2]))
    return numbers[len(numbers) // 2]


def choose(db, ask, limit, today):
    """Return page numbers in the order they matter: new pages by views, then the rest by views."""
    views = count_reads(db)
    find_pages(db, ask, views.keys(), today)
    totals = Counter()
    for name, page in db.execute("SELECT name, page FROM name WHERE page > 0"):
        totals[page] += views.get(name, 0)
    border = first_new_page(db, ask)
    ranked = sorted((page for page in totals if totals[page]), key=lambda page: (page < border, -totals[page], page))
    return ranked[:limit]


def to_text(page, today):
    revision = page["revisions"][0]
    text = LAST_PART.sub("", "\n" + page.get("extract", "")).strip()
    text = re.sub(r"^(={2,6}) *(.+?) *\1$", lambda found: "#" * len(found[1]) + " " + found[2], text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return (f"# {page['title']}\n\nSource: https://en.wikipedia.org/w/index.php?oldid={revision['revid']}\n"
            f"By Wikipedia contributors, CC BY-SA 4.0. Last edited {revision['timestamp'][:10]}, stored {today}.\n\n{text}\n")


def refresh_pages(db, ask, chosen, today, seconds):
    """Download new and changed pages until the time is up, at least one. Return how many still wait."""
    current = {}
    for some in groups(chosen):
        for page in api(ask, prop="info", pageids="|".join(map(str, some)))["pages"]:
            if "missing" not in page:
                current[page["pageid"]] = page["lastrevid"]
    held = {row[0]: row[1:] for row in db.execute("SELECT id, held, fetched FROM page")}
    recent = set()
    for packed, in db.execute("SELECT reads FROM day ORDER BY at DESC LIMIT 2").fetchall():
        recent.update(name for name, _ in json.loads(zlib.decompress(packed))[0])
    busy = {page for name, page in db.execute("SELECT name, page FROM name") if name in recent}

    def stale(page):
        if page not in held:
            return True
        revision, fetched = held[page]
        # A page being read a lot today is kept fresh daily; the others weekly.
        return revision != current[page] and (page in busy or date.fromisoformat(fetched) + SETTLED <= today)

    with db:
        wanted = set(chosen)
        gone = [(page,) for page in held if page in wanted and page not in current]
        db.executemany("DELETE FROM page WHERE id = ?", gone)
    todo = [page for page in chosen if page in current and stale(page)]
    end = time.monotonic() + seconds
    for done, number in enumerate(todo):
        if done and time.monotonic() > end:
            return len(todo) - done
        page = next(iter(api(ask, prop="extracts|revisions", explaintext=1, rvprop="ids|timestamp", pageids=number)["pages"]))
        if "missing" in page or not page.get("revisions"):
            continue
        file = re.sub(r"[/\x00-\x1f]", "-", page["title"])[:150] + ".md"
        with db:
            db.execute("INSERT OR REPLACE INTO page VALUES (?, ?, ?, ?, ?, ?)",
                       (number, page["title"], page["revisions"][0]["revid"], today.isoformat(), file,
                        zlib.compress(to_text(page, today).encode("utf-8"), 9)))
    return 0


def waiting(db_path):
    """Return how many chosen pages are still to be downloaded."""
    if not state_path(db_path).exists():
        return 0
    try:
        with closing(sqlite3.connect(state_path(db_path).absolute().as_uri() + "?mode=ro", uri=True)) as db:
            found = db.execute("SELECT value FROM fact WHERE name = 'waiting'").fetchone()
    except sqlite3.Error:
        return 0
    return found[0] if found else 0


def fetch(db_path, docs, version, ask=get, today=None, limit=LIMIT, days=DAYS, seconds=TURN_SECONDS):
    today = today or datetime.now(timezone.utc).date()
    with closing(sqlite3.connect(state_path(db_path))) as db:
        db.executescript(SCHEMA)
        read_days(db, ask, today, days)
        chosen = choose(db, ask, limit, today)
        left = refresh_pages(db, ask, chosen, today, seconds)

        kept = set(chosen)
        # Pages that fell off the list stay until everything that replaces them is here.
        older = [page for page, in db.execute("SELECT id FROM page").fetchall() if page not in kept]
        if not left:
            with db:
                db.executemany("DELETE FROM page WHERE id = ?", [(page,) for page in older])
            older = []

        def files():
            taken = set()  # a page may have taken over the title of an older one
            for page in [*chosen, *older]:
                row = db.execute("SELECT file, body FROM page WHERE id = ?", (page,)).fetchone()
                file = row and row[0]
                if file in taken and page in kept:  # two topics whose titles differ only in a slash
                    file = f"{file.removesuffix('.md')} ({page}).md"
                if row and file not in taken:
                    taken.add(file)
                    yield file, zlib.decompress(row[1])

        result = cold_memory.import_collection(db_path, docs, version, files(), lambda: "https://en.wikipedia.org/",
                                               (REPO, "", ""), every=1)
        with db:
            db.execute("INSERT OR REPLACE INTO fact VALUES ('waiting', ?)", (left,))
    return {**result, "waiting": left}
