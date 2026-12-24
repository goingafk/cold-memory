"""Safe copies of the catalog, kept beside it, and the way back from one."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
import re
import shutil
import sqlite3

import cold_memory
import cold_memory_activity as activity

KEEP = 3
EVERY = timedelta(hours=24)
NAME = re.compile(r"catalog-\d{8}T\d{12}Z\.sqlite3")


def folder(db_path):
    return db_path.parent / "backups"


def stored(db_path):
    """Return the finished copies, newest first."""
    if not folder(db_path).is_dir():
        return []
    found = sorted((path for path in folder(db_path).iterdir() if NAME.fullmatch(path.name)), reverse=True)
    return [{"name": path.name, "bytes": path.stat().st_size,
             "at": datetime.strptime(path.name[8:-9], "%Y%m%dT%H%M%S%f").replace(tzinfo=timezone.utc)
             .isoformat(timespec="seconds")} for path in found]


def stamp(db_path):
    """Return a value that changes with every write to the catalog."""
    return max(path.stat().st_mtime_ns for path in
               (db_path, db_path.with_name(db_path.name + "-wal")) if path.exists() and path.stat().st_size)


def unchanged(db_path):
    copies = stored(db_path)
    return bool(copies) and (folder(db_path) / copies[0]["name"]).stat().st_mtime_ns == stamp(db_path)


def check(path):
    """Raise ValueError unless path is a complete catalog this version can use."""
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            healthy = db.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
            healthy = healthy and cold_memory.catalog_format(db) > 0
    except sqlite3.Error:
        healthy = False
    if not healthy:
        raise ValueError(f"{path.name} is damaged")


def copy(source, target):
    with closing(sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)) as old, \
            closing(sqlite3.connect(target)) as new:
        old.backup(new)


def save(db_path, keep=KEEP):
    if not db_path.exists():
        raise ValueError("there is no catalog to back up yet")
    if unchanged(db_path):
        return {"status": "unchanged", "name": stored(db_path)[0]["name"]}
    size = sum(path.stat().st_size for path in db_path.parent.glob(db_path.name + "*"))
    if shutil.disk_usage(db_path.parent).free < size * 1.2 + (64 << 20):
        raise ValueError("not enough free space for a backup")
    folder(db_path).mkdir(mode=0o700, exist_ok=True)
    seen = stamp(db_path)
    name = f"catalog-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}Z.sqlite3"
    partial = folder(db_path) / (name + ".partial")
    try:
        copy(db_path, partial)
        check(partial)
        partial.chmod(0o600)
        os.utime(partial, ns=(seen, seen))
        partial.rename(folder(db_path) / name)
    finally:
        for left in folder(db_path).glob(name + ".partial*"):
            left.unlink()
    for old in stored(db_path)[keep:]:
        (folder(db_path) / old["name"]).unlink()
    return {"status": "saved", "name": name, "bytes": (folder(db_path) / name).stat().st_size}


def run(db_path, actor):
    return activity.record(db_path, actor, "backup", "", "", lambda: save(db_path))


def due(db_path, now):
    if not db_path.exists() or unchanged(db_path):
        return False
    copies = stored(db_path)
    return not copies or now - datetime.fromisoformat(copies[0]["at"]) >= EVERY


def restore(db_path, name=None):
    """Put a copy back in one transaction, after saving what is there now."""
    copies = [item["name"] for item in stored(db_path)]
    if not copies:
        raise ValueError("there are no backups yet")
    name = name or copies[0]
    if name not in copies:
        raise ValueError(f"no backup named {name}")
    check(folder(db_path) / name)
    undo = None
    if db_path.exists():
        try:
            check(db_path)
        except ValueError:
            mark = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
            for path in db_path.parent.glob(db_path.name + "*"):
                path.rename(path.with_name(path.name.replace("catalog.", f"catalog.damaged-{mark}.", 1)))
        else:
            undo = save(db_path, KEEP + 1)["name"]  # one extra, so the copy being restored is not pruned
    copy(folder(db_path) / name, db_path)
    db_path.chmod(0o600)
    with closing(cold_memory.open_for_import(db_path)):
        pass
    return {"status": "restored", "restored": name, "undo": undo}
