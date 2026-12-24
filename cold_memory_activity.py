"""A log of what changed and what was asked, kept apart from the catalog so that it never delays a search."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import sqlite3
import time

KEEP = 5000
USED = "CREATE TABLE IF NOT EXISTS used (docs TEXT, version TEXT, times INTEGER, last TEXT, PRIMARY KEY (docs, version))"
COLUMNS = ("id", "at", "actor", "action", "docs", "version", "status", "detail", "ms")
SCHEMA = """CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY, at TEXT, actor TEXT, action TEXT, docs TEXT, version TEXT,
    status TEXT, detail TEXT, ms INTEGER)"""


def log_path(db_path):
    return db_path.parent / "activity.sqlite3"


def add(db_path, actor, action, docs, version, status, detail="", ms=0):
    """Record one event. Losing a log line is better than failing the work it describes."""
    try:
        with closing(sqlite3.connect(log_path(db_path), timeout=0.5)) as db, db:
            db.execute("PRAGMA synchronous = OFF")
            db.execute(SCHEMA)
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            row = db.execute("INSERT INTO event (at, actor, action, docs, version, status, detail, ms) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (now, actor, action, docs, version, status, str(detail)[:500], int(ms))).lastrowid
            db.execute("DELETE FROM event WHERE id <= ?", (row - KEEP,))
    except (OSError, sqlite3.Error):
        pass


def mark_used(db_path, sources):
    """Count one use of each (source, version)'s set of docs. Never fails the answer it describes."""
    try:
        with closing(sqlite3.connect(log_path(db_path), timeout=0.5)) as db, db:
            db.execute("PRAGMA synchronous = OFF")
            db.execute(USED)
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.executemany("INSERT INTO used VALUES (?, ?, 1, ?) ON CONFLICT DO UPDATE SET times = times + 1, last = ?",
                           [(docs, version, now, now) for docs, version in
                            sorted({(source.partition("/")[0], version) for source, version in sources})])
    except (OSError, sqlite3.Error):
        pass


def used(db_path):
    """Return {(docs, version): (times, last)} for every set an AI has had an answer from."""
    return {row[:2]: row[2:] for row in query(db_path, "SELECT docs, version, times, last FROM used")}


def summary(result):
    parts = [f"{result[key]} {key}" for key in ("added", "updated", "removed", "unchanged") if result.get(key)]
    if result.get("skipped_count"):
        parts.append(f"{result['skipped_count']} skipped")
    return ", ".join(parts) or (f"{result['files']} files" if "files" in result else "")


def record(db_path, actor, action, docs, version, work):
    """Run work, log how it went, and pass its result or error on."""
    start = time.monotonic()
    try:
        result = work()
    except BaseException as exc:
        add(db_path, actor, action, docs, version, "failed", str(exc) or type(exc).__name__,
            (time.monotonic() - start) * 1000)
        raise
    add(db_path, actor, action, docs, version, "done", summary(result), (time.monotonic() - start) * 1000)
    return result


def query(db_path, sql, *values):
    try:
        with closing(sqlite3.connect(log_path(db_path).absolute().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, values).fetchall()
    except (OSError, sqlite3.Error):
        return []


def recent(db_path, limit=100):
    """Return the latest changes; searches are only counted, in searches()."""
    rows = query(db_path, "SELECT * FROM event WHERE action <> 'search' ORDER BY id DESC LIMIT ?", limit)
    return [dict(zip(COLUMNS, row)) for row in rows]


def searches(db_path):
    """Count recent searches and list what was asked for but not found."""
    counts = dict(query(db_path, "SELECT status, count(*) FROM event WHERE action = 'search' GROUP BY status"))
    missing = query(db_path, "SELECT detail, docs, count(*), max(at) FROM event WHERE action = 'search' "
                    "AND status IN ('insufficient_evidence', 'docs_not_stored') "
                    "GROUP BY detail, docs ORDER BY count(*) DESC, max(at) DESC LIMIT 12")
    return {"total": sum(counts.values()), "found": counts.get("ok", 0) + counts.get("partial", 0),
            "missing": [dict(zip(("query", "docs", "times", "last"), row)) for row in missing]}


@contextmanager
def one_change_at_a_time(db_path, wait=False):
    with (db_path.parent / "fetch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ValueError("another change or download is running; try again when it has finished") from None
        yield
