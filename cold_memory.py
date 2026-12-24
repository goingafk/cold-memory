#!/usr/bin/env python3
"""Offline, version-scoped lexical recall for the deployment pilot."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
from itertools import groupby
import importlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import zlib

MAX_SOURCE_BYTES = 1024 * 1024
MAX_LINE_CHARS = 1000
# Folder and repository imports meet long one-line paragraphs and generated references.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_FILE_LINE_CHARS = 10_000
MAX_FILE_LINES = 250_000  # for files over 1 MiB, to index them within a small container's memory
BAD_NAME = re.compile(r"[\x00-\x1f\x7f]")
# How often the dashboard downloads a set again, unless changed there. 0 means never.
REFRESH_DAYS = 7
MAX_COLLECTION_BYTES = 2 * 1024 ** 3
TEXT_SUFFIXES = {".txt", ".md", ".mdx", ".markdown", ".rst", ".adoc"}
HTML_SUFFIXES = {".html", ".htm"}
MAX_QUERY_CHARS = 250
MAX_REQUEST_BYTES = 4096
# Each document's text is stored once, compressed. The search index holds no copy of
# it: an index row is the document number followed by LINE_BITS bits of line number.
# A section row uses its first line. Removing a row needs the exact text it was made from,
# so a change to split_sections needs a new FORMAT.
FORMAT = 4
OLDEST_PACK = 3
LINE_BITS = 21
SCHEMA = (
    """CREATE TABLE document (
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, version TEXT NOT NULL,
        revision TEXT NOT NULL, body BLOB NOT NULL, UNIQUE (source, version))""",
    "CREATE TABLE declaration (symbol TEXT, id INTEGER, PRIMARY KEY (symbol, id)) WITHOUT ROWID",
    "CREATE VIRTUAL TABLE evidence USING fts5(text, content='')",
)
SECTIONS = "CREATE VIRTUAL TABLE section USING fts5(page, title, text, content='', tokenize='porter unicode61')"
MAX_SECTION_LINES = 80
MAX_OPENING = 1000
MARKED_HEADING = re.compile(r"(?:#{1,6}|={1,6})\s+(\S.*)")
UNDERLINE = re.compile(r"([=\-~^\"*#+`:.'])\1{2,}\s*")
FENCE = re.compile(r"\s*(```|~~~)")
FRONT_TITLE = re.compile(r"title:\s*(\S.*)")
DIRECTIVE = re.compile(r"\.\. (?:py:)?(?:function|class|method|classmethod|staticmethod|module|attribute|data|"
                       r"decorator|exception)::\s*(\S.*)")
COLLECTIONS = """CREATE TABLE collection (
    name TEXT, version TEXT, origin TEXT NOT NULL, imported_at TEXT NOT NULL,
    repo TEXT, path TEXT, ref TEXT, refresh_days INTEGER NOT NULL,
    PRIMARY KEY (name, version)) WITHOUT ROWID"""
COLLECTION_NAME = r"[A-Za-z0-9][\w.-]{0,79}"
# Left out of a loose search, where one shared word is enough to match a line.
COMMON_WORDS = set("a an and are as at be by can do does for from how i in is it my of on or should "
                   "that the this to use what when where which why with you".split())
API_DIRECTIVE = re.compile(r"^\.\. (?:py:)?(?:function|method|classmethod|staticmethod):: +([\w.]+)\(")
QUERY_SYMBOL = re.compile(r"\s*([\w]+(?:\.[\w]+)*)")
GLOB_FORMS = {"glob": "glob", "globbing": "glob", "rglob": "rglob", "rglobbing": "rglob"}
GLOB_FILLER = {"how", "do", "i", "can", "to", "when", "a", "the", "files", "file"}
CASE_ALIAS = re.compile(r"\b(?:ignor(?:e|ing) case|case insensitiv(?:e|ely))\b")
# Compute the cross-version declarations once. A correlated subquery over the
# virtual FTS table can re-scan all matching versions for every candidate row.
# CROSS JOIN keeps the index scan outermost. Text is fetched for the final rows only.
RECALL_SQL = f"""
    WITH declarations AS MATERIALIZED (
        SELECT evidence.rowid AS id, source FROM evidence
        CROSS JOIN document ON document.id = evidence.rowid >> {LINE_BITS}
        WHERE evidence MATCH :match
          AND evidence.rowid IN (SELECT id FROM declaration WHERE symbol = :symbol)
    ), best AS MATERIALIZED (
        SELECT evidence.rowid AS id, evidence.rowid IN (SELECT id FROM declarations) AS api, rank AS score
        FROM evidence CROSS JOIN document ON document.id = evidence.rowid >> {LINE_BITS}
        WHERE evidence MATCH :match AND (:version IS NULL OR version = :version)
          AND (:name IS NULL OR source = :name OR (source >= :name || '/' AND source < :name || '0'))
          AND (evidence.rowid IN (SELECT id FROM declarations)
               OR (:prose AND source NOT IN (SELECT source FROM declarations)))
        ORDER BY api DESC, score, source, evidence.rowid LIMIT :limit
    )
    SELECT source, version, revision, best.id & {(1 << LINE_BITS) - 1} AS line, body
    FROM best CROSS JOIN document ON document.id = best.id >> {LINE_BITS}
    ORDER BY api DESC, score, source, line
"""


def catalog_format(db):
    """Return the catalog's format number, or 0 for a new, empty database."""
    found, = db.execute("PRAGMA user_version").fetchone()
    if found > FORMAT:
        raise ValueError("catalog was written by a newer Cold Memory")
    if not found and db.execute("SELECT 1 FROM sqlite_master WHERE name = 'evidence'").fetchone():
        return 1
    return found


def index_rows(document, lines):
    return [(document << LINE_BITS | number, text) for number, text in lines]


def split_sections(source, body):
    """Return the page's title and its sections as (first line, title, text), in order."""
    name = source.split("/", 1)[-1]
    lines, found, page = body.split("\n"), [], None
    start, title, fenced = 1, None, False
    after = 0  # the line below the latest heading, while nothing but headings has been seen in this section

    def close(end):
        first, last = start, end
        while first <= last and not lines[first - 1].strip():
            first += 1
        while last >= first and not lines[last - 1].strip():
            last -= 1
        if first <= last:
            found.append((first, title, "\n".join(lines[first - 1:last])))

    def bare(end):
        return after and not any(line.strip() for line in lines[after - 1:end])

    for number, line in enumerate(lines, 1):
        heading, begins, declares = None, number, False
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            above = lines[number - 2].strip() if number > 1 else ""
            if match := MARKED_HEADING.fullmatch(line):
                heading = match[1]
            elif match := DIRECTIVE.fullmatch(line):
                heading, declares = match[1], True
            elif number < 8 and (match := FRONT_TITLE.fullmatch(line)):
                heading = match[1].strip(" '\"")
            elif UNDERLINE.fullmatch(line) and above and not UNDERLINE.fullmatch(above) \
                    and len(line.strip()) >= len(above) * 0.8:
                heading, begins = above, number - 1
        if heading or number - start >= MAX_SECTION_LINES:
            # A heading directly above another one says nothing alone, so it opens the next one's section.
            if not (heading and number - start < MAX_SECTION_LINES and bare(begins - 1)):
                close(begins - 1)
                start = begins
            after = number + 1 if heading and not declares else 0
            if heading:
                title = heading.strip()[:300]
                page = page or title
    if found and bare(len(lines)):  # headings at the very end belong to the section before them
        start, title, _ = found.pop()
    close(len(lines))
    found = [(first, title or page or name, text) for first, title, text in found]
    return f"{page or ''} {re.sub(r'[/_.-]+', ' ', name)}".strip(), found


def section_rows(document, source, body):
    page, found = split_sections(source, body)
    return [(document << LINE_BITS | start, page, title, text) for start, title, text in found]


def declared_symbols(rows):
    return [(match[1].rsplit(".", 1)[-1].lower(), row)
            for row, text in rows if (match := API_DIRECTIVE.match(text))]


def numbered_lines(body):
    return [(number, text) for number, text in enumerate(body.split("\n"), 1) if text.strip()]


def add_document(db, source, version, revision, body):
    packed = zlib.compress(body.encode("utf-8"), 9)
    document = db.execute("INSERT INTO document (source, version, revision, body) VALUES (?, ?, ?, ?)",
                          (source, version, revision, packed)).lastrowid
    rows = index_rows(document, numbered_lines(body))
    db.executemany("INSERT INTO evidence (rowid, text) VALUES (?, ?)", rows)
    db.executemany("INSERT INTO declaration VALUES (?, ?)", declared_symbols(rows))
    db.executemany("INSERT INTO section (rowid, page, title, text) VALUES (?, ?, ?, ?)",
                   section_rows(document, source, body))


def remove_document(db, source, version):
    found = db.execute("SELECT id, body FROM document WHERE source = ? AND version = ?",
                       (source, version)).fetchone()
    if not found:
        return
    body = zlib.decompress(found[1]).decode("utf-8")
    rows = index_rows(found[0], numbered_lines(body))
    # An index without its own copy of the text needs that text to remove an entry.
    db.executemany("INSERT INTO evidence (evidence, rowid, text) VALUES ('delete', ?, ?)", rows)
    db.executemany("DELETE FROM declaration WHERE symbol = ? AND id = ?", declared_symbols(rows))
    db.executemany("INSERT INTO section (section, rowid, page, title, text) VALUES ('delete', ?, ?, ?, ?)",
                   section_rows(found[0], source, body))
    db.execute("DELETE FROM document WHERE id = ?", (found[0],))


def show_as_set(db, source, version):
    """Give a document imported on its own, such as python/pathlib, a place in the list of docs."""
    name, slash, _ = source.partition("/")
    if slash and re.fullmatch(COLLECTION_NAME, name):
        db.execute("INSERT OR IGNORE INTO collection VALUES (?, ?, 'files imported one at a time', ?, NULL, NULL, NULL, 0)",
                   (name, version, datetime.now(timezone.utc).isoformat(timespec="seconds")))


def upgrade(db):
    """Create the current format, or convert an older catalog. Return whether one was converted."""
    if catalog_format(db) == FORMAT:
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        found = catalog_format(db)
        if found == FORMAT:
            return False
        if found == 1:
            db.execute("ALTER TABLE evidence RENAME TO evidence_v1")
        for statement in SCHEMA if found < 2 else ():
            db.execute(statement)
        db.execute(SECTIONS)
        if found < 3:
            db.execute(COLLECTIONS)
        if found in (2, 3):
            for document, in db.execute("SELECT id FROM document").fetchall():
                source, packed = db.execute("SELECT source, body FROM document WHERE id = ?", (document,)).fetchone()
                db.executemany("INSERT INTO section (rowid, page, title, text) VALUES (?, ?, ?, ?)",
                               section_rows(document, source, zlib.decompress(packed).decode("utf-8")))
        if found == 1:
            old = db.execute("SELECT source, version, revision, line, text FROM evidence_v1 "
                             "ORDER BY source, version, line")
            for (source, version, revision), group in groupby(old, key=lambda row: row[:3]):
                texts = {row[3]: row[4] for row in group}
                body = "\n".join(texts.get(number, "") for number in range(1, max(texts) + 1))
                add_document(db, source, version, revision, body)
            db.execute("DROP TABLE evidence_v1")
        for source, version in db.execute("SELECT source, version FROM document").fetchall() if found < 3 else ():
            show_as_set(db, source, version)
        db.execute(f"PRAGMA user_version = {FORMAT}")
    if found == 1:
        db.execute("VACUUM")
    return found > 0


def import_source(db_path, source, version, path):
    with path.open("rb") as handle:
        blob = handle.read(MAX_SOURCE_BYTES + 1)
    if len(blob) > MAX_SOURCE_BYTES:
        raise ValueError("source exceeds 1 MiB")
    # Citations follow physical LF/CRLF lines, not Unicode's paragraph boundaries.
    body = "\n".join(text.removesuffix("\r") for text in blob.decode("utf-8-sig").split("\n"))
    lines = numbered_lines(body)
    if not lines or any(len(text) > MAX_LINE_CHARS for _, text in lines):
        raise ValueError("source needs nonempty lines of at most 1000 characters")
    revision = sha256(blob).hexdigest()
    with closing(open_for_import(db_path)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            remove_document(db, source, version)
            add_document(db, source, version, revision, body)
            show_as_set(db, source, version)
    return {"status": "imported", "revision": revision, "lines": len(lines)}


class ReadableText(HTMLParser):
    """Reduce a documentation page to its visible text, one line per block."""
    SKIP = {"script", "style", "nav", "head", "footer", "svg"}
    BLOCK = {"p", "div", "section", "article", "li", "ul", "ol", "dl", "dt", "dd", "table", "tr", "br", "hr",
             "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "main", "header"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.line, self.skipping, self.pre = [], "", [], 0
        self.prefix, self.main, self.main_lines = "", 0, []

    def end_line(self):
        text = self.line if self.pre else " ".join(self.line.split())
        if text.strip():
            self.keep(self.prefix + text)
        self.line = ""

    def keep(self, text):
        if len(self.lines) >= MAX_FILE_LINES:
            raise ValueError("too many lines")
        self.lines.append(text)
        if self.main:
            self.main_lines.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping.append(tag)
        elif tag in self.BLOCK:
            self.end_line()
            self.main += tag == "main"
            if re.fullmatch("h[1-6]", tag):
                self.prefix = "#" * int(tag[1]) + " "
            if tag == "pre":
                self.keep("```")
                self.pre += 1
        elif tag in ("td", "th"):
            self.line += " "

    def handle_endtag(self, tag):
        if tag in self.skipping:
            del self.skipping[self.skipping.index(tag):]
        elif tag in self.BLOCK:
            self.end_line()
            self.prefix = ""
            if tag == "pre" and self.pre:
                self.pre -= 1
                self.keep("```")
            self.main = max(0, self.main - (tag == "main"))

    def handle_data(self, data):
        if self.skipping:
            return
        if not self.pre:
            self.line += data
            return
        *complete, last = data.split("\n")
        for text in complete:
            self.line += text
            self.end_line()
        self.line += last


def readable(name, blob):
    """Return a file's text for storage, or raise ValueError with the reason to skip it."""
    if len(blob) > MAX_FILE_BYTES:
        raise ValueError("over 8 MiB")
    try:
        body = blob.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("not UTF-8 text") from None
    if len(blob) > MAX_SOURCE_BYTES and body.count("\n") > MAX_FILE_LINES:
        raise ValueError("too many lines")
    if Path(name).suffix.lower() in HTML_SUFFIXES:
        page = ReadableText()
        page.feed(body)
        page.close()
        page.end_line()
        # A page that marks its main part gives only that, without menus and sidebars.
        body = "\n".join(page.main_lines or page.lines)
    body = "\n".join(line.removesuffix("\r") for line in body.split("\n"))
    lines = numbered_lines(body)
    if not lines:
        raise ValueError("no text")
    if max(len(text) for _, text in lines) > MAX_FILE_LINE_CHARS:
        raise ValueError("a line is over 10,000 characters")
    return body


def is_text_file(name, include=()):
    return Path(name).suffix.lower() in {*TEXT_SUFFIXES, *HTML_SUFFIXES, *include}


def folder_files(folder, include=()):
    """Yield (relative name, bytes) for text files, without hidden files or symbolic links."""
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder")
    include = {suffix.lower() for suffix in include}
    if not all(re.fullmatch(r"\.[a-z0-9]{1,20}", suffix) for suffix in include):
        raise ValueError("file types to include look like endings, such as .h")
    for parent, folders, names in os.walk(folder):
        folders[:] = sorted(name for name in folders if not name.startswith("."))
        for name in sorted(names):
            path = Path(parent, name)
            if not name.startswith(".") and is_text_file(name, include) and not path.is_symlink():
                with path.open("rb") as handle:
                    yield path.relative_to(folder).as_posix(), handle.read(MAX_FILE_BYTES + 1)


def open_for_import(db_path):
    db = sqlite3.connect(db_path)
    try:
        upgrade(db)
        # Readers keep the previous contents while a long import is running.
        db.execute("PRAGMA journal_mode = WAL")
    except BaseException:
        db.close()
        raise
    return db


def validate_collection(name):
    if not re.fullmatch(COLLECTION_NAME, name):
        raise ValueError("a docs name needs 1-80 letters, digits, dots, dashes or underscores")


def in_collection(name):
    return "(source >= ? AND source < ?)", (name + "/", name + "0")


def import_collection(db_path, name, version, files, origin, remote=(None, None, None), every=REFRESH_DAYS,
                      partial=False):
    """Make name/version match files exactly, in one transaction. origin is called at the end.

    remote is the repository, folder and ref to refresh from, if there is one.
    """
    validate_collection(name)
    validate_version(version)
    counts, skipped, total = dict.fromkeys(("added", "updated", "unchanged", "removed"), 0), [], 0
    where, bounds = in_collection(name)
    with closing(open_for_import(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        stale = dict(db.execute(f"SELECT source, revision FROM document WHERE {where} AND version = ?",
                                (*bounds, version)))
        seen = set()
        for file, blob in files:
            source = f"{name}/{file}"
            try:
                if len(source) > 400 or BAD_NAME.search(source):
                    raise ValueError("path over 400 characters, or with control characters")
                body = readable(file, blob)
            except ValueError as exc:
                skipped.append({"file": file, "reason": str(exc)})
                continue
            total += len(body)
            if total > MAX_COLLECTION_BYTES:
                raise ValueError("docs hold over 2 GiB of text; import a smaller folder")
            seen.add(source)
            revision, known = sha256(blob).hexdigest(), stale.get(source)
            if known == revision:
                counts["unchanged"] += 1
                continue
            if known:
                remove_document(db, source, version)
            add_document(db, source, version, revision, body)
            counts["updated" if known else "added"] += 1
        if not seen:
            raise ValueError("no usable text files found; nothing was changed")
        for source in () if partial else stale.keys() - seen:
            remove_document(db, source, version)
            counts["removed"] += 1
        kept = db.execute("SELECT refresh_days FROM collection WHERE name = ? AND version = ? AND repo IS NOT NULL",
                          (name, version)).fetchone()
        days = (kept[0] if kept else every) if remote[0] else 0
        db.execute("INSERT OR REPLACE INTO collection VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (name, version, origin(), datetime.now(timezone.utc).isoformat(timespec="seconds"), *remote, days))
    return {"status": "imported", "docs": name, "version": version, **counts,
            "skipped_count": len(skipped), "skipped": skipped[:50]}


def confirm_collection(db_path, name, version, origin, remote):
    """If this exact origin is already stored, note that it is still current and return its counts."""
    if not db_path.exists():
        return None
    where, bounds = in_collection(name)
    with closing(open_for_import(db_path)) as db, db:
        found = db.execute("UPDATE collection SET imported_at = ? WHERE name = ? AND version = ? AND origin = ? "
                           "AND repo = ? AND path = ? AND ref = ?",
                           (datetime.now(timezone.utc).isoformat(timespec="seconds"), name, version, origin, *remote)).rowcount
        files, = db.execute(f"SELECT count(*) FROM document WHERE {where} AND version = ?", (*bounds, version)).fetchone()
    if not found or not files:
        return None
    return {"status": "imported", "docs": name, "version": version, "added": 0, "updated": 0, "unchanged": files,
            "removed": 0, "skipped_count": 0, "skipped": []}


def list_collections(db_path):
    if not db_path.exists():
        return []
    with closing(open_for_reading(db_path)) as db:
        if not catalog_format(db):
            return []
        found = db.execute("SELECT name, version, origin, imported_at, repo, path, ref, refresh_days "
                           "FROM collection").fetchall()
        where = in_collection("")[0]
        return [{"name": name, "version": version, "origin": origin, "imported_at": when,
                 "repo": repo, "path": path, "ref": ref, "refresh_days": days,
                 "files": db.execute(f"SELECT count(*) FROM document WHERE {where} AND version = ?",
                                     (*in_collection(name)[1], version)).fetchone()[0]}
                for name, version, origin, when, repo, path, ref, days in found]


def remove_collection(db_path, name, version):
    where, bounds = in_collection(name)
    with closing(open_for_import(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        sources = db.execute(f"SELECT source FROM document WHERE {where} AND version = ?", (*bounds, version)).fetchall()
        known = db.execute("DELETE FROM collection WHERE name = ? AND version = ?", (name, version)).rowcount
        if not sources and not known:
            raise ValueError(f"{name} {version} is not stored")
        for source, in sources:
            remove_document(db, source, version)
    return {"status": "removed", "docs": name, "version": version, "files": len(sources)}


def edit_collection(db_path, name, version, new_name, new_version, refresh_days):
    """Rename a set of docs, change its version label or its refresh interval. The text is untouched."""
    validate_collection(new_name)
    validate_version(new_version)
    if type(refresh_days) is not int or not 0 <= refresh_days <= 365:
        raise ValueError("refresh days must be a whole number from 0 to 365")
    where, bounds = in_collection(name)
    with closing(open_for_import(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM collection WHERE name = ? AND version = ?", (name, version)).fetchone():
            raise ValueError(f"{name} {version} is not stored")
        if (new_name, new_version) != (name, version):
            other, limits = in_collection(new_name)
            if db.execute("SELECT 1 FROM collection WHERE name = ? AND version = ?", (new_name, new_version)).fetchone() \
                    or db.execute(f"SELECT 1 FROM document WHERE {other} AND version = ? LIMIT 1",
                                  (*limits, new_version)).fetchone():
                raise ValueError(f"{new_name} {new_version} already exists")
            db.execute(f"UPDATE document SET source = ? || substr(source, ?), version = ? WHERE {where} AND version = ?",
                       (new_name, len(name) + 1, new_version, *bounds, version))
        db.execute("UPDATE collection SET name = ?, version = ?, refresh_days = CASE WHEN repo IS NULL THEN 0 ELSE ? END "
                   "WHERE name = ? AND version = ?", (new_name, new_version, refresh_days, name, version))
    return {"status": "saved", "docs": new_name, "version": new_version}


def list_files(db_path, name, version):
    """Return (path inside the docs, compressed size) for every file of a set."""
    if not db_path.exists():
        return []
    where, bounds = in_collection(name)
    with closing(open_for_reading(db_path)) as db:
        if not catalog_format(db):
            return []
        return [(source[len(name) + 1:], size) for source, size in db.execute(
            f"SELECT source, length(body) FROM document WHERE {where} AND version = ? ORDER BY source",
            (*bounds, version))]


def export_collection(db_path, name, version, target):
    """Copy one set of docs into a new catalog file that works on its own."""
    if target.exists():
        raise ValueError(f"{target} already exists")
    where, bounds = in_collection(name)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        with closing(open_for_reading(db_path)) as db, closing(sqlite3.connect(partial)) as pack:
            upgrade(pack)
            files = 0
            with pack:
                for source, held, revision, body in db.execute(
                        f"SELECT source, version, revision, body FROM document WHERE {where} "
                        "AND (? IS NULL OR version = ?)", (*bounds, version, version)):
                    add_document(pack, source, held, revision, zlib.decompress(body).decode("utf-8"))
                    files += 1
                pack.executemany("INSERT INTO collection VALUES (?, ?, ?, ?, ?, ?, ?, ?)", db.execute(
                    "SELECT * FROM collection WHERE name = ? AND (? IS NULL OR version = ?)",
                    (name, version, version)).fetchall())
            if not files:
                raise ValueError("nothing to export")
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)
    return {"status": "exported", "files": files, "bytes": target.stat().st_size}


def pack_label(path):
    """Return the name and version a pack should be listed under, or raise if it is not a pack."""
    try:
        with closing(open_for_reading(path, OLDEST_PACK)) as pack:
            held = pack.execute("SELECT name, version FROM collection").fetchall() if catalog_format(pack) else []
    except sqlite3.Error as exc:
        raise ValueError(f"this is not a current Cold Memory file: {exc}") from exc
    if not held:
        raise ValueError("this file holds no docs")
    for name, version in held:
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError("this file is damaged")
        validate_collection(name)
        validate_version(version)
    return held[0] if len(held) == 1 else (f"{len(held)} sets", "from a file")


def unpacked(source, revision, packed):
    """Return a pack's stored text, trusting nothing about it."""
    if not isinstance(packed, bytes) or not re.fullmatch("[0-9a-f]{64}", str(revision)):
        raise ValueError(f"{source} is damaged")
    reader = zlib.decompressobj()
    blob = reader.decompress(packed, MAX_FILE_BYTES + 1)
    if not reader.eof or len(blob) > MAX_FILE_BYTES:
        raise ValueError(f"{source} is damaged or over 8 MiB")
    return readable("stored.txt", blob)


def import_pack(db_path, path):
    """Copy every set of docs in a pack, replacing sets with the same name and version, in one transaction."""
    pack_label(path)
    files = total = 0
    with closing(open_for_reading(path, OLDEST_PACK)) as pack, closing(open_for_import(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for name, version, origin, when, repo, folder, ref, days in pack.execute("SELECT * FROM collection").fetchall():
            where, bounds = in_collection(name)
            for source, in db.execute(f"SELECT source FROM document WHERE {where} AND version = ?",
                                      (*bounds, version)).fetchall():
                remove_document(db, source, version)
            before = files
            huge = pack.execute(f"SELECT 1 FROM document WHERE {where} AND version = ? "
                                "AND (typeof(body) <> 'blob' OR length(body) > ?)",
                                (*bounds, version, MAX_FILE_BYTES + (1 << 16))).fetchone()
            if huge:  # checked without reading it
                raise ValueError("this file is damaged")
            for source, revision, packed in pack.execute(
                    f"SELECT source, revision, body FROM document WHERE {where} AND version = ?", (*bounds, version)):
                if not isinstance(source, str) or len(source) > 400 or BAD_NAME.search(source):
                    raise ValueError("this file is damaged")
                body = unpacked(source, revision, packed)
                total += len(body)
                if total > MAX_COLLECTION_BYTES:
                    raise ValueError("this file holds over 2 GiB of text")
                add_document(db, source, version, revision, body)
                files += 1
            if files == before:
                raise ValueError(f"nothing to import; the file holds no documents for {name} {version}")
            try:
                sibling("cold_memory_fetch").resolve(name, version, repo or "", folder, ref)
                remote = (repo, folder, ref, days if type(days) is int and 0 <= days <= 365 else REFRESH_DAYS)
                if not repo:
                    remote = (None, None, None, 0)
            except (TypeError, ValueError):
                remote = (None, None, None, 0)
            if not isinstance(when, str) or not datetime.fromisoformat(when).tzinfo:
                raise ValueError("this file is damaged")
            db.execute("INSERT OR REPLACE INTO collection VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (name, version, str(origin)[:500], when, *remote))
    return {"status": "imported", "files": files}


def recall_rows(db, version, terms, symbol, *, prose=True, name=None, limit=3, loose=False):
    # Quote literal tokens so punctuation cannot change MATCH syntax.
    match = (" OR " if loose else " AND ").join(f'"{term}"' for term in terms)
    found = db.execute(RECALL_SQL, {"match": match, "version": version, "symbol": symbol, "prose": prose,
                                    "name": name, "limit": limit})
    return [{"source": source, "version": version, "revision": revision, "line": line,
             "text": zlib.decompress(body).decode("utf-8").split("\n")[line - 1]}
            for source, version, revision, line, body in found]


def glob_case_alias(terms):
    words = [word.lower() for word in terms]
    globs = {GLOB_FORMS[word] for word in words if word in GLOB_FORMS}
    phrase = " ".join(words)
    if len(globs) != 1 or not CASE_ALIAS.search(phrase):
        return None
    symbol, = globs
    expanded = ["path" if word == "paths" else GLOB_FORMS.get(word, word)
                for word in CASE_ALIAS.sub("case sensitive", phrase).split() if word not in GLOB_FILLER]
    return symbol, list(dict.fromkeys(expanded))


def open_for_reading(db_path, oldest=FORMAT):
    db = sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        if 0 < catalog_format(db) < oldest:
            raise sqlite3.DatabaseError("catalog uses an older format; run cold-memory upgrade")
    except BaseException:
        db.close()
        raise
    return db


def exact_rows(db, version, query, name, limit):
    """Find lines holding every word, preferring the declaration of a name at the start of the query."""
    terms, initial = re.findall(r"[^\W_]+", query), QUERY_SYMBOL.match(query)
    symbol = initial[1].rsplit(".", 1)[-1].lower() if initial else ""
    rows = recall_rows(db, version, terms, symbol, name=name, limit=limit)
    alias = glob_case_alias(terms) if not rows else None
    if alias:
        symbol, expanded = alias
        rows = recall_rows(db, version, expanded, symbol, prose=False, name=name, limit=limit)
    return rows


def recall(db_path, version, query, *, name=None, limit=3):
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("query exceeds 250 characters")
    terms = re.findall(r"[^\W_]+", query)
    if not terms or len(terms) > 16:
        raise ValueError("query needs 1–16 words")
    rows = []
    if db_path.exists():
        with closing(open_for_reading(db_path)) as db:
            rows = exact_rows(db, version, query, name, limit) if catalog_format(db) else []
    return {"status": "ok" if rows else "insufficient_evidence",
            "matches": rows}


SECTION_SQL = f"""
    WITH best AS MATERIALIZED (
        SELECT section.rowid AS id, bm25(section, 3, 4, 1) AS score
        FROM section CROSS JOIN document ON document.id = section.rowid >> {LINE_BITS}
        WHERE section MATCH :match AND (:version IS NULL OR version = :version)
          AND (:name IS NULL OR source = :name OR (source >= :name || '/' AND source < :name || '0'))
        ORDER BY score, section.rowid LIMIT :limit
    )
    SELECT source, version, revision, best.id, best.id & {(1 << LINE_BITS) - 1}
    FROM best CROSS JOIN document ON document.id = best.id >> {LINE_BITS} ORDER BY score, best.id
"""


def with_section(db, match, line=None, start=None, words=()):
    """Add the section around a line to a match, or pick the best line of the section at start."""
    packed, = db.execute("SELECT body FROM document WHERE source = ? AND version = ?",
                         (match["source"], match["version"])).fetchone()
    body = zlib.decompress(packed).decode("utf-8")
    first, title, text = [row for row in split_sections(match["source"], body)[1] if row[0] <= (line or start)][-1]
    lines = text.split("\n")
    if not line:
        # A word's first letters stand in for its other endings.
        stems = {word.lower()[:max(4, len(word) - 3)] for word in words}
        line = first + max(range(len(lines)), key=lambda at: sum(stem in lines[at].lower() for stem in stems))
    found = {**match, "line": line, "text": body.split("\n")[line - 1], "title": title,
             "start": first, "end": first + len(lines) - 1, "section": text}
    if match["source"].startswith("popular/"):
        # An encyclopedia states the main facts first: dates, winners, who someone was.
        opening = body.split("\n\n", 2)[-1].split("\n## ", 1)[0].strip()[:MAX_OPENING]
        if opening and opening not in text:
            found["opening"] = opening
    return found


def search(db_path, query, *, collection=None, version=None, limit=5):
    """Find the best section of each page: status ok needs every word, partial only some of them."""
    terms = re.findall(r"[^\W_]+", query)[:16]
    words = [term for term in terms if term.lower() not in COMMON_WORDS]
    if not words or not db_path.exists():
        return {"status": "insufficient_evidence", "matches": []}
    names = re.findall(r"\w+(?:[._]+\w+)+|\b[A-Za-z][a-z0-9]+[A-Z]\w*", query)
    pages, exact = {}, []
    with closing(open_for_reading(db_path)) as db:
        if not catalog_format(db):
            return {"status": "insufficient_evidence", "matches": []}
        db.execute("BEGIN")  # one moment in time, even while docs are being replaced
        if names or len(words) == 1 or glob_case_alias(terms):
            exact = exact_rows(db, version, " ".join(words) if len(terms) == 16 else query, collection, limit * 4)
        for match in exact:
            key = match["source"], match["version"]
            if key not in pages and len(pages) < limit:
                pages[key] = with_section(db, match, line=match["line"])
        complete = bool(pages)
        scope = {"version": version, "name": collection}
        found = db.execute(SECTION_SQL, {**scope, "match": " OR ".join(f'"{word}"' for word in words),
                                         "limit": limit * 8}).fetchall()
        for source, held, revision, row, start in found:
            if (source, held) in pages or len(pages) == limit:
                continue
            if not pages:
                # A dotted or joined name must appear as written, not as scattered words.
                every = " AND ".join(f'"{word}"' for word in dict.fromkeys([*words, *names]))
                complete = bool(db.execute("SELECT 1 FROM section WHERE section MATCH ? AND rowid = ?",
                                           (every, row)).fetchone())
            pages[source, held] = with_section(db, {"source": source, "version": held, "revision": revision},
                                               start=start, words=words)
    return {"status": "ok" if complete else "partial" if pages else "insufficient_evidence",
            "matches": list(pages.values())}


def holds(db_path, name):
    if not db_path.exists():
        return False
    where, bounds = in_collection(name)
    with closing(open_for_reading(db_path)) as db:
        return bool(catalog_format(db) and db.execute(
            f"SELECT 1 FROM document WHERE source = ? OR {where} LIMIT 1", (name, *bounds)).fetchone())


def read_lines(db_path, source, version, start, count):
    found = None
    if db_path.exists():
        with closing(open_for_reading(db_path)) as db:
            found = catalog_format(db) and db.execute(
                "SELECT revision, body FROM document WHERE source = ? AND version = ?", (source, version)).fetchone()
    if not found:
        return {"status": "insufficient_evidence", "lines": []}
    lines = zlib.decompress(found[1]).decode("utf-8").split("\n")
    return {"status": "ok", "source": source, "version": version, "revision": found[0], "total_lines": len(lines),
            "lines": [{"line": number, "text": text}
                      for number, text in enumerate(lines[start - 1:start - 1 + count], start)]}


def validate_version(version):
    if not isinstance(version, str) or not version.strip() or len(version) > 120:
        raise ValueError("version needs 1–120 characters")


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate request fields")
    return obj


def serve_stdio(db_path):
    """Serve bounded UTF-8 JSON lines in order; no listener and no writes."""
    stream = sys.stdin.buffer
    while frame := stream.readline(MAX_REQUEST_BYTES + 1):
        if len(frame) > MAX_REQUEST_BYTES and not frame.endswith(b"\n"):
            # Drain this line in bounded chunks so its tail isn't a new request.
            while frame and not frame.endswith(b"\n"):
                frame = stream.readline(MAX_REQUEST_BYTES + 1)
            response = {"status": "error", "code": "request_too_large"}
        else:
            try:
                request = json.loads(frame.decode("utf-8"), object_pairs_hook=unique_object)
                if not isinstance(request, dict) or request.keys() != {"version", "query"}:
                    raise ValueError("expected version and query")
                version, query = request["version"], request["query"]
                validate_version(version)
                if not isinstance(query, str):
                    raise ValueError("query must be text")
                # Reject escaped lone surrogates admitted by the JSON decoder.
                version.encode("utf-8")
                query.encode("utf-8")
                if not db_path.parent.is_dir():
                    raise OSError("data directory disappeared")
                response = recall(db_path, version, query)
            except (ValueError, RecursionError):
                response = {"status": "error", "code": "invalid_request"}
            except (OSError, sqlite3.Error, zlib.error):
                response = {"status": "error", "code": "recall_failed"}
        print(json.dumps(response), flush=True)


def sibling(module):
    # Python's isolated mode leaves this file's folder off the import path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    return importlib.import_module(module)


def change(db_path, action, docs, version, work):
    """Run a change from the command line: never together with another change or a restore, and logged."""
    activity = sibling("cold_memory_activity")
    with activity.one_change_at_a_time(db_path):
        return activity.record(db_path, "command line", action, docs, version, work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("import", help="replace a version of a local UTF-8 text source")
    register.add_argument("--source", required=True)
    register.add_argument("--version", required=True)
    register.add_argument("path", type=Path)
    search = commands.add_parser("recall", help="return cited literal evidence, not a generated answer")
    search.add_argument("--version", required=True)
    search.add_argument("query")
    folder = commands.add_parser("import-dir", help="make a named set of docs match a local folder")
    folder.add_argument("--source", required=True, help="name for the docs, such as python")
    folder.add_argument("--version", required=True)
    folder.add_argument("--include", action="append", default=[], metavar=".EXT",
                        help="also read this type of text file, such as .h; can be repeated")
    folder.add_argument("path", type=Path)
    fetch = commands.add_parser("fetch", help="download a complete set of docs from GitHub or a website (uses the internet)")
    fetch.add_argument("docs", help="a known name such as python, or any name together with --repo")
    fetch.add_argument("--version", default="latest")
    fetch.add_argument("--repo", help="GitHub owner/name, or the https:// address of a docs website")
    fetch.add_argument("--path", help="docs folder inside the repository")
    fetch.add_argument("--ref", help="branch, tag or commit")
    pack = commands.add_parser("export", help="write a set of docs to a new, self-contained catalog file")
    pack.add_argument("--source", required=True)
    pack.add_argument("--version")
    pack.add_argument("path", type=Path)
    unpack = commands.add_parser("import-pack", help="add the docs from a file written by export")
    unpack.add_argument("path", type=Path)
    remove = commands.add_parser("remove", help="delete a stored set of docs")
    remove.add_argument("--source", required=True)
    remove.add_argument("--version", required=True)
    board = commands.add_parser("serve-dashboard", help="serve the web dashboard, protected by a password file")
    board.add_argument("--listen", default="127.0.0.1")
    board.add_argument("--port", type=int, default=8080)
    board.add_argument("--password-file", type=Path, required=True)
    commands.add_parser("backup", help="save a checked copy of the catalog beside it")
    commands.add_parser("backups", help="list the saved copies, newest first")
    undo = commands.add_parser("restore", help="replace the catalog with a saved copy; the current one is saved first")
    undo.add_argument("name", nargs="?", help="a name from backups; the newest if left out")
    commands.add_parser("list", help="list the stored sets of docs")
    commands.add_parser("serve-mcp", help="serve AI tools over MCP on standard input and output")
    commands.add_parser("upgrade", help="convert a catalog written by an older version")
    commands.add_parser("serve-stdio", help="serve read-only recall over local JSON lines")
    args = parser.parse_args()
    root = os.environ.get("COLD_MEMORY_DATA_DIR")
    try:
        if not root or not Path(root).is_dir():
            raise ValueError("COLD_MEMORY_DATA_DIR must point to an existing data directory")
        db_path = Path(root).absolute() / "catalog.sqlite3"
        if args.command == "serve-stdio":
            serve_stdio(db_path)
            return
        if args.command == "upgrade":
            converted = False
            if db_path.exists():
                with closing(sqlite3.connect(db_path)) as db:
                    converted = upgrade(db)
            print(json.dumps({"status": "upgraded" if converted else "current"}))
            return
        if args.command == "serve-mcp":
            sibling("cold_memory_mcp").serve(db_path)
            return
        if args.command == "serve-dashboard":
            sibling("cold_memory_dashboard").serve(db_path, args.listen, args.port, args.password_file)
            return
        if args.command in ("backup", "backups", "restore"):
            saved, activity = sibling("cold_memory_backup"), sibling("cold_memory_activity")
            if args.command == "backups":
                output = {"backups": saved.stored(db_path)}
            else:
                with activity.one_change_at_a_time(db_path):
                    output = saved.run(db_path, "command line") if args.command == "backup" else activity.record(
                        db_path, "command line", "restore", "", "", lambda: saved.restore(db_path, args.name))
            print(json.dumps(output))
            return
        if args.command == "list":
            print(json.dumps({"collections": list_collections(db_path)}, ensure_ascii=False))
            return
        if args.command == "import-pack":
            print(json.dumps(change(db_path, "import", *pack_label(args.path), lambda: import_pack(db_path, args.path))))
            return
        if args.version is not None:
            validate_version(args.version)
        if args.command == "import-dir":
            output = change(
                db_path, "import", args.source, args.version,
                lambda: import_collection(db_path, args.source, args.version, folder_files(args.path, args.include),
                                          lambda: str(args.path.absolute())))
        elif args.command == "remove":
            output = change(
                db_path, "remove", args.source, args.version,
                lambda: remove_collection(db_path, args.source, args.version))
        elif args.command == "fetch":
            output = sibling("cold_memory_fetch").run(db_path, args.docs, args.version, args.repo, args.path, args.ref)
        elif args.command == "export":
            output = export_collection(db_path, args.source, args.version, args.path)
        elif args.command == "import":
            if not args.source.strip() or len(args.source) > 200:
                raise ValueError("source needs 1–200 characters")
            with sibling("cold_memory_activity").one_change_at_a_time(db_path):
                output = import_source(db_path, args.source, args.version, args.path)
        else:
            output = recall(db_path, args.version, args.query)
    except (OSError, EOFError, ValueError, sqlite3.Error, zlib.error) as exc:
        parser.exit(1, f"cold-memory: {exc}\n")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    os.umask(0o077)
    main()
