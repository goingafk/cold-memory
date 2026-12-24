"""A small password-protected web dashboard for the catalog, using only Python's standard library."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import zlib

import cold_memory
import cold_memory_activity as activity
import cold_memory_backup as backup
import cold_memory_fetch
import cold_memory_popular

PAGES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/app.css": ("app.css", "text/css")}
FOLDER = Path(__file__).resolve().parent / "dashboard"
MAX_BODY = 32 * 1024 * 1024
MAX_QUEUED = 20
MAX_PACK = 4 * 1024 ** 3
SESSION_SECONDS = 30 * 24 * 3600
RETRY_SECONDS = 6 * 3600
FAILURES = (OSError, EOFError, ValueError, sqlite3.Error, zlib.error)


class Jobs:
    """Run changes one after another in the background, and refresh sets that are due."""

    def __init__(self, db_path):
        self.db_path, self.waiting, self.shown = db_path, queue.Queue(), []
        self.guard, self.tried = threading.Lock(), {}

    def start(self):
        threading.Thread(target=self.work, daemon=True).start()
        threading.Thread(target=self.schedule, daemon=True).start()

    def add(self, action, docs, version, work):
        with self.guard:
            if len(self.shown) >= MAX_QUEUED:
                raise ValueError("too many changes are waiting; let some finish first")
            if any(job["docs"] == docs and job["version"] == version for job in self.shown):
                raise ValueError(f"a change to {docs} {version} is already waiting")
            job = {"action": action, "docs": docs, "version": version, "status": "waiting"}
            self.shown.append(job)
        self.waiting.put((job, work))

    def download(self, actor, docs, version, repo, path, ref):
        cold_memory_fetch.resolve(docs, version, repo, path, ref)
        self.add("download", docs, version, lambda: cold_memory_fetch.run(
            self.db_path, docs, version, repo, path, ref, wait=True, actor=actor))

    def change(self, action, docs, version, work):
        def locked():
            with activity.one_change_at_a_time(self.db_path, wait=True):
                activity.record(self.db_path, "dashboard", action, docs, version, work)
        self.add(action, docs, version, locked)

    def work(self):
        while True:
            job, work = self.waiting.get()
            job["status"] = "running"
            try:
                work()
            except Exception as exc:  # already in the activity log; the worker must survive
                print(f"cold-memory: {job['action']} {job['docs']}: {exc}", file=sys.stderr, flush=True)
            finally:
                with self.guard:
                    self.shown.remove(job)

    def refresh_due(self, now):
        for item in cold_memory.list_collections(self.db_path):
            key = item["name"], item["version"]
            if any((job["docs"], job["version"]) == key for job in self.shown):
                continue
            due = datetime.fromisoformat(item["imported_at"]) + timedelta(days=item["refresh_days"])
            more = item["repo"] == cold_memory_popular.REPO and cold_memory_popular.waiting(self.db_path)
            if not item["repo"] or not item["refresh_days"] or now < due and not more:
                continue
            pause = 60 if more else RETRY_SECONDS
            if time.monotonic() - self.tried.get(key, -RETRY_SECONDS) < pause:
                continue
            self.download("schedule", *key, item["repo"], item["path"], item["ref"])
            self.tried[key] = time.monotonic()

    def back_up(self, actor):
        def work():
            with activity.one_change_at_a_time(self.db_path, wait=True):
                backup.run(self.db_path, actor)
        self.add("backup", "", "", work)

    def back_up_due(self, now):
        if backup.due(self.db_path, now) and time.monotonic() - self.tried.get("backup", -RETRY_SECONDS) >= RETRY_SECONDS:
            self.back_up("schedule")
            self.tried["backup"] = time.monotonic()  # only once it is in the queue

    def schedule(self):
        while True:
            for step in (self.back_up_due, self.refresh_due):  # trouble with one must not stop the other
                try:
                    step(datetime.now(timezone.utc))
                except Exception as exc:
                    print(f"cold-memory: schedule: {exc}", file=sys.stderr, flush=True)
            time.sleep(60)


class Dashboard:
    def __init__(self, db_path, password):
        self.db_path, self.password, self.jobs = db_path, password, Jobs(db_path)
        self.sessions, self.shapes, self.login_guard = {}, {}, threading.Lock()

    def login(self, body):
        with self.login_guard:  # one guess at a time, with a pause after a wrong one
            if not hmac.compare_digest(field(body, "password").encode(), self.password.encode()):
                time.sleep(1)
                return None
        now = time.time()
        self.sessions = {token: end for token, end in self.sessions.items() if end > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION_SECONDS
        return token

    def shape(self, item):
        """Return a set's compressed size and its top-level folders, cached until the set changes."""
        key = item["name"], item["version"], item["imported_at"]
        if key not in self.shapes:
            folders = {}
            for name, size in cold_memory.list_files(self.db_path, *key[:2]):
                top = name.partition("/")[0] if "/" in name else ""
                held = folders.setdefault(top, [0, 0])
                held[0] += 1
                held[1] += size
            self.shapes = {old: value for old, value in self.shapes.items() if old[:2] != key[:2]}
            self.shapes[key] = [{"name": name, "files": files, "bytes": size} for name, (files, size) in
                                sorted(folders.items(), key=lambda entry: -entry[1][1])]
        return self.shapes[key]

    def state(self, _):
        disk = shutil.disk_usage(self.db_path.parent)
        catalog = self.db_path.stat().st_size if self.db_path.exists() else 0
        sets = cold_memory.list_collections(self.db_path)
        used = activity.used(self.db_path)
        for item in sets:
            item["folders"] = self.shape(item)
            item["used"], item["last_used"] = used.get((item["name"], item["version"]), (0, None))
        # The search index is shared, so give each set its part of the file by the size of its text.
        share = catalog / max(1, sum(folder["bytes"] for item in sets for folder in item["folders"]))
        for item in sets:
            item["folders"] = [{**folder, "bytes": round(folder["bytes"] * share)} for folder in item["folders"]]
            item["bytes"] = sum(folder["bytes"] for folder in item["folders"])
        return {"sets": sets, "jobs": [dict(job) for job in self.jobs.shown],
                "last_download": cold_memory_fetch.last_download(self.db_path),
                "known": sorted([*cold_memory_fetch.KNOWN, "popular"]), "activity": activity.recent(self.db_path),
                "searches": activity.searches(self.db_path), "backups": backup.stored(self.db_path),
                "disk": {"total": disk.total, "free": disk.free,
                         "catalog": catalog}}

    def search(self, query):
        return cold_memory.search(self.db_path, query.get("q", ""), collection=query.get("docs") or None,
                                  version=query.get("version") or None, limit=20)

    def files(self, query):
        wanted, folder = query.get("q", "").lower(), query.get("folder")
        found = [name for name, _ in cold_memory.list_files(self.db_path, query["docs"], query["version"])
                 if wanted in name.lower() and (folder is None or (name.partition("/")[0] if "/" in name else "") == folder)]
        return {"total": len(found), "files": found[:500]}

    def read(self, query):
        return cold_memory.read_lines(self.db_path, query["source"], query["version"],
                                      max(1, int(query.get("start", "1"))), 400)

    def stored(self, body):
        docs, version = field(body, "docs"), field(body, "version")
        for item in cold_memory.list_collections(self.db_path):
            if (item["name"], item["version"]) == (docs, version):
                return item
        raise ValueError(f"{docs} {version} is not stored")

    def add(self, body):
        optional = [field(body, name, "") or None for name in ("repo", "path", "ref")]
        self.jobs.download("dashboard", field(body, "docs"), field(body, "version", "") or "latest", *optional)

    def upload(self, body):
        docs, version, files = field(body, "docs"), field(body, "version", "") or "latest", body.get("files")
        cold_memory.validate_collection(docs)
        cold_memory.validate_version(version)
        if not isinstance(files, list) or not files:
            raise ValueError("choose at least one text file")
        ready = {}
        for item in files:
            name = field(item, "name").strip("/")
            if name in ready or cold_memory.BAD_NAME.search(name) or any(part in ("", ".", "..") for part in name.split("/")):
                raise ValueError(f"unusable file name: {name}")
            if not cold_memory.is_text_file(name):
                raise ValueError(f"{name} is not a supported text file")
            ready[name] = field(item, "text", limit=cold_memory.MAX_FILE_BYTES).encode("utf-8")
        self.jobs.change("upload", docs, version, lambda: cold_memory.import_collection(
            self.db_path, docs, version, sorted(ready.items()), lambda: "uploaded in the dashboard"))

    def add_pack(self, stream, length):
        if length > min(MAX_PACK, shutil.disk_usage(self.db_path.parent).free // 3):
            raise ValueError("not enough free space for that file")
        handle, name = tempfile.mkstemp(prefix=".pack-", dir=self.db_path.parent)
        path = Path(name)
        try:
            with open(handle, "wb") as target:
                while length and (block := stream.read(min(length, 1 << 20))):
                    target.write(block)
                    length -= len(block)
            if length:
                raise ValueError("the upload was cut short")
            docs, version = cold_memory.pack_label(path)

            def work():
                try:
                    return cold_memory.import_pack(self.db_path, path)
                finally:
                    path.unlink(missing_ok=True)
            self.jobs.change("upload", docs, version, work)
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def refresh(self, body):
        item = self.stored(body)
        if not item["repo"]:
            raise ValueError("this set was added from files; upload them again to update it")
        self.jobs.download("dashboard", item["name"], item["version"], item["repo"], item["path"], item["ref"])

    def remove(self, body):
        item = self.stored(body)
        self.jobs.change("remove", item["name"], item["version"], lambda: cold_memory.remove_collection(
            self.db_path, item["name"], item["version"]))

    def back_up(self, _):
        self.jobs.back_up("dashboard")

    def edit(self, body):
        item, name, version = self.stored(body), field(body, "new_docs"), field(body, "new_version")
        days = body.get("refresh_days")
        cold_memory.validate_collection(name)
        cold_memory.validate_version(version)
        if type(days) is not int or not 0 <= days <= 365:
            raise ValueError("refresh days must be a whole number from 0 to 365")
        if (name, version) != (item["name"], item["version"]) and any(
                (other["name"], other["version"]) == (name, version)
                for other in cold_memory.list_collections(self.db_path)):
            raise ValueError(f"{name} {version} already exists")
        self.jobs.change("edit", item["name"], item["version"], lambda: cold_memory.edit_collection(
            self.db_path, item["name"], item["version"], name, version, days))


def field(body, name, default=None, limit=1000):
    value = body.get(name, default) if isinstance(body, dict) else None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{name} is missing or not valid text")
    return value


READS = {"/api/state": Dashboard.state, "/api/search": Dashboard.search, "/api/files": Dashboard.files,
         "/api/read": Dashboard.read}
CHANGES = {"/api/add": Dashboard.add, "/api/upload": Dashboard.upload, "/api/refresh": Dashboard.refresh,
           "/api/remove": Dashboard.remove, "/api/edit": Dashboard.edit, "/api/backup": Dashboard.back_up}


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "cold-memory", "", 30

    def log_message(self, *_):
        pass

    def reply(self, status, body, kind="application/json", headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.common_headers(kind, len(data), headers)
        self.wfile.write(data)

    def common_headers(self, kind, length, headers=()):
        for name, value in (("Content-Type", kind if "/octet" in kind else kind + "; charset=utf-8"),
                            ("Content-Length", str(length)), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                             "connect-src 'self'; img-src data:; form-action 'self'; base-uri 'none'; "
                             "frame-ancestors 'none'"), *headers):
            self.send_header(name, value)
        self.end_headers()

    def token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "cold_memory":
                return value
        return ""

    def signed_in(self):
        return self.server.app.sessions.get(self.token(), 0) > time.time()

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in PAGES:
            name, kind = PAGES[url.path]
            return self.reply(200, (FOLDER / name).read_bytes(), kind)
        if not self.signed_in():
            return self.reply(401, {"error": "sign in first"})
        query = {name: values[0] for name, values in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            if url.path == "/api/export":
                return self.export(query)
            if url.path not in READS:
                return self.reply(404, {"error": "not found"})
            self.reply(200, READS[url.path](self.server.app, query))
        except KeyError as exc:
            self.reply(400, {"error": f"missing {exc}"})
        except FAILURES as exc:
            self.reply(400, {"error": str(exc)})

    def export(self, query):
        app = self.server.app
        item = app.stored(query)
        with tempfile.TemporaryDirectory(prefix=".export-", dir=app.db_path.parent) as folder:
            pack = Path(folder) / "pack.sqlite3"
            cold_memory.export_collection(app.db_path, item["name"], item["version"], pack)
            name = "".join(c if c.isascii() and (c.isalnum() or c in ".-") else "_"
                           for c in f"{item['name']}-{item['version']}")
            self.send_response(200)
            self.common_headers("application/octet-stream", pack.stat().st_size,
                                [("Content-Disposition", f'attachment; filename="{name}.sqlite3"')])
            with pack.open("rb") as handle:
                shutil.copyfileobj(handle, self.wfile)

    def receive_pack(self):
        self.close_connection = True
        if not self.signed_in():
            return self.reply(401, {"error": "sign in first"})
        length = self.headers.get("Content-Length", "")
        if self.headers.get_content_type() != "application/octet-stream" or not length.isdecimal():
            return self.reply(415, {"error": "expected a Cold Memory file"})
        try:
            self.server.app.add_pack(self.rfile, int(length))
            self.reply(202, {"status": "queued"})
        except FAILURES as exc:
            self.reply(400, {"error": str(exc)})

    def do_POST(self):
        if self.path == "/api/pack":  # needs a preflight across sites too, like JSON
            return self.receive_pack()
        # Browsers cannot send JSON across sites without asking first, so this also stops forged requests.
        if self.headers.get_content_type() != "application/json":
            self.close_connection = True
            return self.reply(415, {"error": "expected JSON"})
        if self.path != "/api/login" and not self.signed_in():
            self.close_connection = True
            return self.reply(401, {"error": "sign in first"})
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or int(length) > (MAX_BODY if self.path == "/api/upload" else 65536):
            self.close_connection = True
            return self.reply(413, {"error": "too large; upload at most 32 MB at a time"})
        try:
            body = json.loads(self.rfile.read(int(length)))
            if self.path == "/api/login":
                token = self.server.app.login(body)
                if not token:
                    return self.reply(401, {"error": "that password is not right"})
                return self.reply(200, {"status": "ok"}, headers=[self.cookie(token, SESSION_SECONDS)])
            if self.path == "/api/logout":
                self.server.app.sessions.pop(self.token(), None)
                return self.reply(200, {"status": "ok"}, headers=[self.cookie("", 0)])
            if self.path not in CHANGES:
                return self.reply(404, {"error": "not found"})
            CHANGES[self.path](self.server.app, body)
            self.reply(202, {"status": "queued"})
        except (*FAILURES, RecursionError) as exc:
            self.reply(400, {"error": str(exc)})

    def cookie(self, token, seconds):
        return "Set-Cookie", f"cold_memory={token}; Path=/; Max-Age={seconds}; HttpOnly; SameSite=Strict"


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # a browser closing a connection is not worth a traceback


def create(db_path, listen, port, password):
    if len(password) < 12:
        raise ValueError("the dashboard password needs at least 12 characters")
    server = Server((listen, port), Handler)
    server.app = Dashboard(db_path, password)
    return server


def serve(db_path, listen, port, password_file):
    with closing(cold_memory.open_for_import(db_path)):
        pass
    for leftover in db_path.parent.glob(".pack-*"):
        leftover.unlink()
    server = create(db_path, listen, port, password_file.read_text("utf-8").strip())
    server.app.jobs.start()
    print(f"Dashboard on http://{listen}:{port}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
