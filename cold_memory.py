#!/usr/bin/env python3
"""Offline, version-scoped lexical recall for the deployment pilot."""

import argparse
from contextlib import closing
from hashlib import sha256
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import zlib

MAX_SOURCE_BYTES = 1024 * 1024
MAX_LINE_CHARS = 1000
MAX_QUERY_CHARS = 250
MAX_REQUEST_BYTES = 4096
# Each document's text is stored once, compressed. The search index holds no copy of
# it: an index row is the document number followed by LINE_BITS bits of line number.
FORMAT = 2
LINE_BITS = 21
SCHEMA = (
    """CREATE TABLE document (
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, version TEXT NOT NULL,
        revision TEXT NOT NULL, body BLOB NOT NULL, UNIQUE (source, version))""",
    "CREATE TABLE declaration (symbol TEXT, id INTEGER, PRIMARY KEY (symbol, id)) WITHOUT ROWID",
    "CREATE VIRTUAL TABLE evidence USING fts5(text, content='')",
)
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
        WHERE evidence MATCH :match AND version = :version
          AND (evidence.rowid IN (SELECT id FROM declarations)
               OR (:prose AND source NOT IN (SELECT source FROM declarations)))
        ORDER BY api DESC, score, source, evidence.rowid LIMIT 3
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


def remove_document(db, source, version):
    found = db.execute("SELECT id, body FROM document WHERE source = ? AND version = ?",
                       (source, version)).fetchone()
    if not found:
        return
    rows = index_rows(found[0], numbered_lines(zlib.decompress(found[1]).decode("utf-8")))
    # An index without its own copy of the text needs that text to remove an entry.
    db.executemany("INSERT INTO evidence (evidence, rowid, text) VALUES ('delete', ?, ?)", rows)
    db.executemany("DELETE FROM declaration WHERE symbol = ? AND id = ?", declared_symbols(rows))
    db.execute("DELETE FROM document WHERE id = ?", (found[0],))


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
        for statement in SCHEMA:
            db.execute(statement)
        if found == 1:
            old = db.execute("SELECT source, version, revision, line, text FROM evidence_v1 "
                             "ORDER BY source, version, line")
            for (source, version, revision), group in groupby(old, key=lambda row: row[:3]):
                texts = {row[3]: row[4] for row in group}
                body = "\n".join(texts.get(number, "") for number in range(1, max(texts) + 1))
                add_document(db, source, version, revision, body)
            db.execute("DROP TABLE evidence_v1")
        db.execute(f"PRAGMA user_version = {FORMAT}")
    if found == 1:
        db.execute("VACUUM")
    return found == 1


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
    with closing(sqlite3.connect(db_path)) as db:
        upgrade(db)
        with db:
            db.execute("BEGIN IMMEDIATE")
            remove_document(db, source, version)
            add_document(db, source, version, revision, body)
    return {"status": "imported", "revision": revision, "lines": len(lines)}


def recall_rows(db, version, terms, symbol, *, prose=True):
    # Quote literal tokens so punctuation cannot change MATCH syntax.
    match = " AND ".join(f'"{term}"' for term in terms)
    found = db.execute(RECALL_SQL, {"match": match, "version": version, "symbol": symbol, "prose": prose})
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


def recall(db_path, version, query):
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("query exceeds 250 characters")
    terms = re.findall(r"[^\W_]+", query)
    if not terms or len(terms) > 16:
        raise ValueError("query needs 1–16 words")
    initial = QUERY_SYMBOL.match(query)
    symbol = initial[1].rsplit(".", 1)[-1].lower() if initial else ""
    rows = []
    if db_path.exists():
        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            found = catalog_format(db)
            if found == 1:
                raise sqlite3.DatabaseError("catalog uses an older format; run cold-memory upgrade")
            if not found:
                return {"status": "insufficient_evidence", "matches": []}
            rows = recall_rows(db, version, terms, symbol)
            alias = glob_case_alias(terms) if not rows else None
            if alias:
                symbol, expanded = alias
                rows = recall_rows(db, version, expanded, symbol, prose=False)
    return {"status": "ok" if rows else "insufficient_evidence",
            "matches": rows}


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
        validate_version(args.version)
        if args.command == "import":
            if not args.source.strip() or len(args.source) > 200:
                raise ValueError("source needs 1–200 characters")
            output = import_source(db_path, args.source, args.version, args.path)
        else:
            output = recall(db_path, args.version, args.query)
    except (OSError, ValueError, sqlite3.Error, zlib.error) as exc:
        parser.exit(1, f"cold-memory: {exc}\n")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    os.umask(0o077)
    main()
