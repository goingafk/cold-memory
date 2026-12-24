"""Download complete documentation sets, from GitHub or a docs website."""

from contextlib import closing
import json
import os
import re
import shutil
import ssl
import tarfile
from pathlib import Path
from urllib.request import Request, urlopen

import cold_memory
import cold_memory_activity as activity
import cold_memory_popular
import cold_memory_web

# name: (repository, docs folder, ref for "latest", whether a version is also a branch name)
KNOWN = {
    "python": ("python/cpython", "Doc", "main", True),
    "flutter": ("flutter/website", "sites/docs/src/content", "main", False),
    "supabase": ("supabase/supabase", "apps/docs/content", "master", False),
    "proxmox": ("proxmox/pve-docs", "", "master", False),
    "godot": ("godotengine/godot-docs", "", "master", True),
    "dart": ("dart-lang/site-www", "src/content", "main", False),
    "react": ("reactjs/react.dev", "src/content", "main", False),
    "react-native": ("facebook/react-native-website", "docs", "main", False),
    "nextjs": ("vercel/next.js", "docs", "canary", False),
    "typescript": ("microsoft/TypeScript-Website", "packages/documentation/copy/en", "v2", False),
    "nodejs": ("nodejs/node", "doc/api", "main", False),
    "astro": ("withastro/docs", "src/content/docs/en", "main", False),
    "vue": ("vuejs/docs", "src", "main", False),
    "svelte": ("sveltejs/svelte", "documentation/docs", "main", False),
    "tailwind": ("tailwindlabs/tailwindcss.com", "src/docs", "main", False),
    "django": ("django/django", "docs", "main", False),
    "fastapi": ("fastapi/fastapi", "docs/en/docs", "master", False),
    "rust-book": ("rust-lang/book", "src", "main", False),
    "git": ("git/git", "Documentation", "master", False),
    "docker": ("docker/docs", "content", "main", False),
    "kubernetes": ("kubernetes/website", "content/en/docs", "main", False),
    "cloudflare": ("cloudflare/cloudflare-docs", "src/content/docs", "production", False),
    "home-assistant": ("home-assistant/home-assistant.io", "source", "current", False),
    "ollama": ("ollama/ollama", "docs", "main", False),
    "flutterfire": ("firebase/flutterfire", "docs", "main", False),
    "mdn": ("mdn/content", "files/en-us", "main", False),
}
LOCAL_ONLY = {
    "unreal": "Unreal's source is on GitHub only for accounts linked to Epic, so it cannot be fetched from here. On a "
              "computer with access, import the engine's headers with cold-memory import-dir --include .h, then export "
              "them and add the file in the dashboard",
}
MIN_FREE_BYTES = 2 * 1024 ** 3
SAFE_PATH = re.compile(r"[A-Za-z0-9_][\w.-]*(?:/[\w.-]+)*")


def resolve(docs, version, repo=None, path=None, ref=None):
    """Return (repository, ref, folder), accepting only plain GitHub names."""
    cold_memory.validate_collection(docs)
    cold_memory.validate_version(version)
    if repo == cold_memory_popular.REPO or not repo and docs == "popular":
        return cold_memory_popular.REPO, "", ""
    if repo and "://" in repo:
        if path or ref:
            raise ValueError("a website takes no path or ref; give the address of the docs folder itself")
        return cold_memory_web.validate(repo), "", ""
    if not repo:
        if docs in LOCAL_ONLY:
            raise ValueError(LOCAL_ONLY[docs])
        if docs not in KNOWN:
            raise ValueError(f"{docs} is not a known set of docs; give its GitHub repo as owner/name, "
                             f"and the docs folder as path. Known: {', '.join(sorted(KNOWN))}")
        repo, folder, latest, branches = KNOWN[docs]
        if version != "latest" and not branches and not ref:
            raise ValueError(f"{docs} docs are published for the latest version only; use version latest, or give a ref")
        path = folder if path is None else path
        ref = ref or (latest if version == "latest" else version)
    ref, path = ref or "HEAD", (path or "").strip("/")
    if not re.fullmatch(r"[A-Za-z0-9][\w-]*/[\w.-]+", repo) or repo.endswith(("/.", "/..")):
        raise ValueError("repo must look like owner/name")
    for value in filter(None, (ref, path)):
        if not SAFE_PATH.fullmatch(value) or ".." in value:
            raise ValueError(f"unsupported ref or path: {value}")
    return repo, ref, path


def open_url(url):
    context = ssl.create_default_context()
    system = Path("/etc/ssl/cert.pem")
    if not context.get_ca_certs() and system.exists():  # python.org builds on macOS ship without certificates
        context.load_verify_locations(system)
    return urlopen(Request(url, headers={"User-Agent": "cold-memory"}), timeout=60, context=context)


def archive_files(archive, folder):
    """Yield text files under folder from a streamed archive; nothing is unpacked to disk."""
    prefix = folder + "/" if folder else ""
    for member in archive:
        name = member.name.partition("/")[2]
        if not member.isfile() or not name.startswith(prefix):
            continue
        name = name[len(prefix):]
        if cold_memory.is_text_file(name) and not any(part.startswith(".") for part in name.split("/")):
            yield name, archive.extractfile(member).read(cold_memory.MAX_FILE_BYTES + 1)


def fetch(db_path, docs, version, repo=None, path=None, ref=None, opener=open_url):
    repo, ref, folder = resolve(docs, version, repo, path, ref)
    if repo == cold_memory_popular.REPO:
        return cold_memory_popular.fetch(db_path, docs, version)
    if "://" in repo:
        return cold_memory_web.fetch(db_path, docs, version, repo)
    try:
        with closing(opener(f"https://codeload.github.com/{repo}/tar.gz/{ref}")) as response, \
                tarfile.open(fileobj=response, mode="r|gz") as archive:
            def origin():
                commit = archive.pax_headers.get("comment", ref)
                return f"https://github.com/{repo}/tree/{commit}" + (f"/{folder}" if folder else "")

            remote = (repo, folder, ref)
            # GitHub names the commit in the first bytes, so an unchanged set needs no more than those.
            if re.fullmatch("[0-9a-f]{40}", archive.pax_headers.get("comment", "")):
                current = cold_memory.confirm_collection(db_path, docs, version, origin(), remote)
                if current:
                    return current
            return cold_memory.import_collection(db_path, docs, version, archive_files(archive, folder), origin, remote)
    except tarfile.TarError as exc:
        raise OSError(f"the download was incomplete or damaged: {exc}") from exc


def catalog_bytes(db_path):
    return sum(path.stat().st_size for path in db_path.parent.glob(db_path.name + "*"))


def status_path(db_path):
    return db_path.parent / "fetch-status.json"


def last_download(db_path):
    """Return the latest download's state, noticing one that died without reporting."""
    try:
        state = json.loads(status_path(db_path).read_text("utf-8"))
        if state["status"] == "downloading":
            try:
                with activity.one_change_at_a_time(db_path):
                    state["status"] = "interrupted"
            except ValueError:
                pass
        return state
    except (OSError, ValueError, KeyError):
        return None


def run(db_path, docs, version, repo=None, path=None, ref=None, wait=False, actor=None):
    """Fetch, one download at a time, recording the state for other processes."""
    resolve(docs, version, repo, path, ref)

    def download():
        free = shutil.disk_usage(db_path.parent).free
        if free < MIN_FREE_BYTES:
            raise ValueError("less than 2 GiB free on the data volume; nothing was downloaded")
        if free < catalog_bytes(db_path) * 1.2 + MIN_FREE_BYTES:
            raise ValueError("the data volume would have no room for a backup of the docs; nothing was downloaded")
        return fetch(db_path, docs, version, repo, path, ref)

    def record(status, **detail):
        target = status_path(db_path)
        partial = target.with_suffix(".partial")
        partial.write_text(json.dumps({"docs": docs, "version": version, "status": status, **detail}), "utf-8")
        partial.replace(target)

    actor = actor or os.environ.get("COLD_MEMORY_ACTOR") or "command line"
    with activity.one_change_at_a_time(db_path, wait):
        stored = {(item["name"], item["version"]) for item in cold_memory.list_collections(db_path)}
        action = "refresh" if (docs, version) in stored else "add"
        record("downloading")
        try:
            result = activity.record(db_path, actor, action, docs, version, download)
        except BaseException as exc:
            record("failed", error=str(exc) or type(exc).__name__)
            raise
        record("done", files=result["added"] + result["updated"] + result["unchanged"])
        return result
