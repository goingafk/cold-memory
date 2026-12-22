#!/usr/bin/env python3
"""Offline, version-scoped lexical recall for the deployment pilot."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

MAX_SOURCE_BYTES = 1024 * 1024
MAX_LINE_CHARS = 1000
MAX_QUERY_CHARS = 250
MAX_REQUEST_BYTES = 4096
SCHEMA = """CREATE VIRTUAL TABLE IF NOT EXISTS evidence USING fts5(
    source UNINDEXED, version UNINDEXED, revision UNINDEXED, line UNINDEXED, text
)"""


def import_source(db_path, source, version, path):
    with path.open("rb") as handle:
        blob = handle.read(MAX_SOURCE_BYTES + 1)
    if len(blob) > MAX_SOURCE_BYTES:
        raise ValueError("source exceeds 1 MiB")
    # Citations follow physical LF/CRLF lines, not Unicode's paragraph boundaries.
    physical_lines = blob.decode("utf-8-sig").split("\n")
    lines = [(number, text.removesuffix("\r"))
             for number, text in enumerate(physical_lines, 1) if text.strip()]
    if not lines or any(len(text) > MAX_LINE_CHARS for _, text in lines):
        raise ValueError("source needs nonempty lines of at most 1000 characters")
    revision = sha256(blob).hexdigest()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(SCHEMA)
        db.execute("DELETE FROM evidence WHERE source = ? AND version = ?", (source, version))
        db.executemany(
            "INSERT INTO evidence VALUES (?, ?, ?, ?, ?)",
            ((source, version, revision, number, text) for number, text in lines),
        )
    return {"status": "imported", "revision": revision, "lines": len(lines)}


def recall(db_path, version, query):
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("query exceeds 250 characters")
    terms = re.findall(r"[^\W_]+", query)
    if not terms or len(terms) > 16:
        raise ValueError("query needs 1–16 words")
    # Quote literal terms so operators and punctuation cannot alter MATCH syntax.
    match = " AND ".join(f'"{term}"' for term in terms)
    rows = []
    if db_path.exists():
        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """SELECT source, version, revision, line, text FROM evidence
                   WHERE evidence MATCH ? AND version = ? ORDER BY rank, source, line LIMIT 3""",
                (match, version),
            ).fetchall()
    return {"status": "ok" if rows else "insufficient_evidence",
            "matches": [dict(row) for row in rows]}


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
            except (OSError, sqlite3.Error):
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
        validate_version(args.version)
        if args.command == "import":
            if not args.source.strip() or len(args.source) > 200:
                raise ValueError("source needs 1–200 characters")
            output = import_source(db_path, args.source, args.version, args.path)
        else:
            output = recall(db_path, args.version, args.query)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"cold-memory: {exc}\n")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    os.umask(0o077)
    main()
