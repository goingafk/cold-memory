"""Store documentation from a public website: its own text file for AIs if it has one, else a small, polite crawl."""

from collections import deque
from html.parser import HTMLParser
import http.client
import ipaddress
from itertools import islice
import queue
import re
import socket
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import cold_memory

AGENT = "cold-memory"
MAX_PAGES = 2000
MAX_BYTES = 40 * 1024 * 1024  # held in memory, and the container may have only 512 MiB
MAX_SECONDS = 1800
REQUEST_SECONDS = 120
PAUSE = 0.2
TRIES = 3
SKIP_FILES = re.compile(r"\.(?!html?$)(?:[a-z][a-z0-9]{0,4}|7z)$", re.IGNORECASE)
PAGE_FILE = re.compile(r"\.(?:[xs]?html?|php|aspx?|jsp|cfm|md|txt)$", re.IGNORECASE)


def tls():
    context = ssl.create_default_context()
    system = Path("/etc/ssl/cert.pem")
    if not context.get_ca_certs() and system.exists():  # python.org builds on macOS ship without certificates
        context.load_verify_locations(system)
    return context


def validate(url):
    """Return the address of a public docs site in plain form, or raise ValueError."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443) or len(url) > 500:
        raise ValueError("a docs site needs a plain https:// address")
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]", host):
        raise ValueError("a docs site needs a public host name, not an IP address or a local name")
    path = unquote(parts.path or "/")
    if "\\" in path or any(part in (".", "..") for part in path.split("/")):
        raise ValueError("the address contains hidden parent folders")
    return urlunsplit(("https", host, quote(path, safe="/:@!$&'()*+,;=~-._"), "", ""))


class PublicConnection(http.client.HTTPSConnection):
    """Connects only to public addresses, checked on the very address used, so a name cannot switch in between."""

    late = False

    def connect(self):
        found = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        addresses = [entry[4][0] for entry in found]
        for address in addresses:
            ip = ipaddress.ip_address(address)
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if not ip.is_global or ip.is_multicast or getattr(ip, "is_site_local", False):
                raise ValueError(f"{self.host} is not a public address")
        addresses = addresses[:4]
        for number, address in enumerate(addresses):
            if self.late:
                raise OSError("took too long")
            try:
                plain = socket.create_connection((address, self.port), self.timeout)
                break
            except OSError:
                if number == len(addresses) - 1:
                    raise
        self.sock = self._context.wrap_socket(plain, server_hostname=self.host, do_handshake_on_connect=False)
        if self.late:  # checked after the socket is visible, so the caller or this thread always closes it
            raise OSError("took too long")
        self.sock.do_handshake()


def get(url, limit):
    """Return (status, headers, up to limit bytes) for one address, without following redirects.

    The work runs in its own thread, because neither a stalled name lookup nor a server that sends
    one byte at a time is stopped by a socket's timeout.
    """
    parts = urlsplit(url)
    link, wires, answer = PublicConnection(parts.hostname, 443, timeout=30, context=tls()), [], queue.SimpleQueue()

    def work():
        try:
            link.connect()
            wires.append(link.sock)
            link.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                         headers={"User-Agent": AGENT, "Accept": "text/html,text/plain,text/markdown"})
            reply = link.getresponse()
            answer.put((reply.status, {name.lower(): value for name, value in reply.getheaders()}, reply.read(limit)))
        except BaseException as exc:
            answer.put(exc)
        finally:
            link.close()

    threading.Thread(target=work, daemon=True).start()
    try:
        found = answer.get(timeout=REQUEST_SECONDS)
    except queue.Empty:
        link.late = True
        for sock in filter(None, (link.sock, *wires)):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        raise OSError(f"{url} took too long") from None
    if isinstance(found, (http.client.HTTPException, OSError)):
        raise OSError(f"{url}: {found or type(found).__name__}") from found
    if isinstance(found, BaseException):
        raise found
    return found


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.found += [value for name, value in attrs if name == "href" and value]


def split_pages(text):
    """Yield (name, bytes) pages from one long text file, split at its top-level headings as they are found."""
    used = {}

    def page(start, end):
        body = text[start:end].strip("\n")
        first = body.lstrip()[:200].partition("\n")[0]
        slug = re.sub(r"[^a-z0-9]+", "-", first.lstrip("# ").lower()).strip("-")[:80] or "page"
        used[slug] = used.get(slug, 0) + 1
        return f"{slug if used[slug] == 1 else f'{slug}-{used[slug]}'}.md", body.encode("utf-8")

    start, at, fenced = 0, 0, False
    while at < len(text):
        end = text.find("\n", at)
        end = len(text) if end < 0 else end
        if text.startswith(("```", "~~~"), at) or text[at:at + 1].isspace() and cold_memory.FENCE.match(text, at, end):
            fenced = not fenced
        elif text.startswith("# ", at) and not fenced and text[start:at].strip():
            yield page(start, at)
            start = at
        at = end + 1
    yield page(start, len(text))


class Crawl:
    def __init__(self, url, get, pause, max_pages):
        self.url, self.get, self.pause, self.max_pages = url, get, pause, max_pages
        self.host, path = urlsplit(url).netloc, urlsplit(url).path
        folder, _, last = path.rpartition("/")
        # /docs and /docs/v3.0 mean those folders, not everything beside them; /docs/page.html means /docs/.
        self.scope = folder + "/" if not last or PAGE_FILE.search(last) else path + "/"
        self.limited, self.robots, self.deadline = False, RobotFileParser(), time.monotonic() + MAX_SECONDS

    def ask(self, url, limit=cold_memory.MAX_FILE_BYTES + 1):
        """Fetch one address, trying again after a passing error. Return (status, headers, body)."""
        for attempt in range(TRIES):
            time.sleep(self.pause * (1 + 10 * attempt))
            try:
                status, headers, body = self.get(url, limit)
            except OSError as exc:
                problem = f"{url}: {exc}"
                continue
            if status != 429 and status < 500:
                return status, headers, body
            problem = f"{url} answered {status}"
        raise OSError(f"{problem}; nothing was changed")

    def allowed(self, url):
        return self.robots.can_fetch(AGENT, url)

    def read_rules(self):
        url = f"https://{self.host}/robots.txt"
        for _ in range(5):
            status, headers, body = self.ask(url, 512 * 1024)
            if status not in (301, 302, 303, 307, 308):
                break
            moved = urljoin(url, headers.get("location", ""))
            url, query = validate(moved), quote(urlsplit(moved).query, safe="=&%/:@!$'()*+,;~-._?")
            url += f"?{query}" if query else ""
            if urlsplit(url).netloc != self.host:
                raise ValueError("the site's robots.txt is on another site; use the address it points to")
        else:
            raise ValueError("the site's robots.txt could not be read")
        self.robots.parse(body.decode("utf-8", "replace").splitlines() if status == 200 else [])
        if not self.allowed(self.url):
            raise ValueError("the site's robots.txt does not allow this")
        self.pause = max(self.pause, min(float(self.robots.crawl_delay(AGENT) or 0), 10))

    def text_file(self):
        url = f"https://{self.host}{self.scope}llms-full.txt"
        if not self.allowed(url):
            return None
        status, headers, body = self.ask(url, MAX_BYTES + 1)
        text = body.decode("utf-8", "replace") if status == 200 and len(body) <= MAX_BYTES else ""
        if "html" in headers.get("content-type", "") or text.lstrip()[:1] in ("", "<"):
            return None
        pages = list(islice(split_pages(text), self.max_pages + 1))
        self.limited = len(pages) > self.max_pages
        return pages[:self.max_pages]

    def inside(self, base, link):
        """Return the plain address of a link that belongs to these docs, or None."""
        try:
            parts = urlsplit(urljoin(base, link.strip()))
            url = validate(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
        except ValueError:
            return None
        path = urlsplit(url).path
        keep = urlsplit(url).netloc == self.host and (path + "/").startswith(self.scope) and not SKIP_FILES.search(path)
        return url if keep and self.allowed(url) else None

    def pages(self):
        waiting, seen, names, total = deque([self.url]), {self.url}, set(), 0
        while waiting:
            if len(names) >= self.max_pages or total > MAX_BYTES or time.monotonic() > self.deadline:
                self.limited = True
                return
            url = waiting.popleft()
            status, headers, body = self.ask(url)
            links = Links()
            if status in (301, 302, 303, 307, 308):
                links.found = [headers.get("location", "")]
            elif status == 200 and "html" in headers.get("content-type", ""):
                links.feed(body.decode("utf-8", "replace"))
                path = unquote(urlsplit(url).path).strip("/")
                name = re.sub(r"\.html?$", "", path + "/index" if url.endswith("/") and path else path or "index") + ".html"
                if name not in names and ".." not in name:
                    names.add(name)
                    total += len(body)
                    yield name, body
            for link in links.found:
                target = self.inside(url, link)
                if target and target not in seen:
                    seen.add(target)
                    waiting.append(target)


def fetch(db_path, docs, version, url, get=get, pause=PAUSE, max_pages=MAX_PAGES):
    url = validate(url)
    crawl = Crawl(url, get, pause, max_pages)
    crawl.read_rules()
    # Everything is downloaded first, so a slow site never holds the catalog's write lock.
    files = crawl.text_file() or list(crawl.pages())
    result = cold_memory.import_collection(db_path, docs, version, files, lambda: url, (url, "", ""),
                                           partial=crawl.limited)
    return {**result, "limited": crawl.limited}
