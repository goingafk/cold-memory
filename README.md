# Cold Memory

A local library of complete documentation sets that any AI can search without the internet. Every result carries its source, version and line number. Searching never uses the network; downloading docs is a separate command. No model is needed, and the web dashboard is optional. This is a packaging and lexical-recall pilot, not the EIKC compiler, immutable archive, or a benchmark result. Keep the original source files separately; the catalog stores a compressed copy of the text for citations, with line endings normalised, not a backup of the originals.

## Complete docs, offline

```bash
cold-memory fetch python --version 3.12      # downloads the whole set from GitHub, once
cold-memory fetch kit --repo owner/kit --path docs
cold-memory import-dir --source notes --version latest /path/to/folder
cold-memory list
cold-memory export --source python python-pack.sqlite3
```

- `fetch` knows `flutter`, `godot`, `proxmox`, `python` and `supabase`; anything else needs its GitHub repository. Running it again refreshes the set. It contacts only `codeload.github.com` and unpacks nothing to disk.
- `import-dir` reads `.txt`, `.md`, `.mdx`, `.markdown`, `.rst`, `.adoc` and `.html` files in every subfolder. HTML is reduced to its visible text, so its line numbers refer to that text. Hidden files and symbolic links are ignored; files it cannot use are reported.
- Both make the stored set match the source exactly in one transaction: changed files are updated and missing ones removed. A failure keeps the previous set. Documents stored with `import` under the same name and version (`python/...`) count as part of the set.
- `export` writes a self-contained catalog holding only the chosen docs. Add it to another Cold Memory with `import-pack FILE`, or in the dashboard under "A Cold Memory file".
- `import-dir --include .h` also reads another type of text file; repeat it for more types.
- Unreal Engine's source is on GitHub only for accounts linked to Epic, so `fetch` cannot download it. Clone it yourself, import the public headers with `--include .h`, and keep the result private: Epic's licence applies. The HTML archives in `Engine/Documentation/Builds` can be out of date: the ones shipped with 5.9 describe 5.2 and 5.3.
- Downloaded docs keep their own licences. Check them before sharing an export.

## Dashboard

A web page to see what is stored, add, edit, refresh, download and remove docs, and follow what happened. Each set is drawn as an ice core: taller holds more, and each layer is a folder.

```bash
pct exec CTID -- /usr/local/sbin/cold-memory-dashboard                  # turn on, or show the address and password
pct exec CTID -- /usr/local/sbin/cold-memory-dashboard --new-password
pct exec CTID -- /usr/local/sbin/cold-memory-dashboard --off
```

- Downloaded docs are refreshed every 7 days while the dashboard is running, and popular topics every day. Change or stop this for each set. An unchanged GitHub repository is noticed after a few kilobytes.
- The catalog is backed up once a day if it changed, and the newest three copies are kept.
- The activity list shows changes made by you, by an AI and by the schedule. It also lists what AIs searched for and did not find. Search text is kept in `activity.sqlite3` on the data volume, limited to the latest 5,000 events.
- The page needs a password, but the connection is plain HTTP. Use it on a network you trust, or through a VPN or an HTTPS proxy. Do not forward its port to the internet.
- Anywhere else, run `cold-memory serve-dashboard --password-file FILE`. It listens on `127.0.0.1:8080` unless told otherwise.

## Connect an AI (MCP)

`cold-memory serve-mcp` offers four tools over standard input and output: `search_docs`, `read_docs`, `list_docs` and `add_docs`. The first three work offline. `add_docs` lets the AI download a missing set; downloads longer than 40 seconds continue in the background. Any MCP client that can start a local command can use it:

```json
{"mcpServers": {"cold-memory": {"command": "ssh", "args": ["-i", "/path/to/key", "-o", "BatchMode=yes", "root@CONTAINER"]}}}
```

For a container, allow an SSH key first. That key can only start the AI tools: no shell, other commands or forwarding.

```bash
pct exec CTID -- /usr/local/sbin/cold-memory-allow-key 'ssh-ed25519 AAAA... name'
```

Search finds the best section of each page and returns it with its heading and line numbers. It matches words, ignoring their endings; it does not understand meaning. `partial` means the best section holds only some of the words. On 80 questions written before this search was built, the right page came first for 31 of the 56 answerable ones and was in the top five for 43; matching single lines gave 17 and 35. That is a small test by the author, not a benchmark.

## What it can store

- **Ready-made sets** from GitHub, such as `python`, `flutter`, `react`, `docker` and `mdn`: `cold-memory fetch NAME`. Any other public repository: `--repo owner/name --path docs`.
- **Docs websites**: `cold-memory fetch NAME --repo https://docs.example.com/`. It uses the site's `llms-full.txt` if there is one. Otherwise it reads up to 2,000 pages below that address, slowly, and obeys `robots.txt`. It connects only to public addresses, never to your own network. Pages that need JavaScript to show their text cannot be read.
- **Popular topics**: `cold-memory fetch popular`. About 10,000 of the most-read English Wikipedia topics of the past year. Pages created since January 2025 come first, because a model is least likely to know them. It downloads in turns of a few minutes; the dashboard continues until it is complete. Each page names its source, licence (CC BY-SA 4.0) and dates. Tables and infoboxes are not included, and live facts such as weather or scores belong on the web.
- **Your own files**: `import-dir`, or the dashboard.

## Backups

```bash
cold-memory backup          # a checked copy, in store/backups
cold-memory backups         # list them
cold-memory restore [NAME]  # the newest if no name is given; the current catalog is saved first
```

These copies share a disk with the catalog, so they do not protect against losing that disk. Include the container in `vzdump` backups to another machine as well.

## Choose an install path

| Path | Where it runs | Recommended use |
| --- | --- | --- |
| Proxmox script | The Proxmox VE host shell | Creates the container and data volume, then installs the CLI |
| Native Debian CT | An existing unprivileged Proxmox CT | Dedicated homelab data volume without nested Docker |
| Docker Compose | An existing Docker host or a Linux VM | Reproducible image and local testing |

### Proxmox script

In the Proxmox host shell, as root (amd64 hosts):

```bash
curl -fsSLO https://raw.githubusercontent.com/goingafk/cold-memory/main/scripts/proxmox-create.sh
less proxmox-create.sh
bash proxmox-create.sh
```

It asks for the container ID, storage pool, data size, CPU, memory and network, then shows a summary. Nothing is created until you confirm. It then downloads the Debian 13 template if needed, creates an unprivileged container with a separate data volume at `/srv/cold-memory`, installs a pinned Cold Memory commit and checks an import and recall. The data volume defaults to 8 GiB; 186 GiB is just under 200 GB. It is included in `vzdump` backups. If a step fails after creation, the container is left in place and the script prints how to remove it.

`bash proxmox-create.sh --update CTID` reinstalls the CLI and keeps the catalog. `--yes` skips the questions; `--help` lists the settings. Creation, install and a reboot have been checked on a real Proxmox host; the other paths, including `--update`, are tested against fake Proxmox commands.

### Native Proxmox CT

1. Create a **new unprivileged Debian CT**. Add a dedicated, Proxmox-managed storage mount at **`/srv/cold-memory`**. Size it after inspecting the backing pool. For an upper bound of 200 decimal GB, 186 GiB is just below the limit if the storage UI only takes whole GiB. Verify the actual allocation and free bytes; the installer does not allocate, resize or set a quota. A shared/thin pool also needs its own headroom.
2. Bring a **reviewed Git checkout or source archive** into the guest. For a private GitHub repo, use your existing authenticated client or transfer the source; no GitHub credentials are needed inside the guest. Then, **inside the CT**, in the source directory:

```bash
bash scripts/install-ct.sh
```

If Python is absent, re-run with `--install-deps` to get Debian's Python from its package repositories. The script refuses to run on the Proxmox host or without the dedicated mount. It installs the CLI in `/usr/local`, creates a local service account, and does not start a daemon or listener. SSH access is off until you run `cold-memory-allow-key`, and the dashboard until you run `cold-memory-dashboard`. The Proxmox script offers to turn the dashboard on. Run these demo commands as guest root from a checkout readable by the service account (for example `/opt/cold-memory-src`, not under `/root`):

```bash
cold-memory import --source workspace --version 1 "$PWD/demo/workspace-v1.txt"
cold-memory import --source workspace --version 2 "$PWD/demo/workspace-v2.txt"
cold-memory recall --version 2 'blue flag'
cold-memory recall --version 1 'blue flag'
```

The first recall returns v2, line 2; the second returns `insufficient_evidence`. Catalog state lives in `/srv/cold-memory/store`. Re-run the installer from a reviewed revision to replace the CLI without replacing the catalog. The installer also runs `cold-memory upgrade`, which converts a catalog written by an older version. The conversion happens in one transaction, so a failure leaves the old catalog in place, but it temporarily needs free space for a second copy. Older versions cannot read a converted catalog: take a backup first if you may need to go back. Outside the installer, run `cold-memory upgrade` yourself; the next import also does it.

Keep an off-volume copy of your original inputs and make a consistent copy of the catalog while imports are stopped. A mount is not a backup.

### Docker Compose

From the checkout, for a disposable local demo on a non-root Docker account:

```bash
export COLD_MEMORY_DATA_DIR="$(mktemp -d)"
export COLD_MEMORY_UID="$(id -u)" COLD_MEMORY_GID="$(id -g)"
docker compose build
docker compose run --rm -T cold-memory import --source workspace --version 1 /input/workspace-v1.txt
docker compose run --rm -T cold-memory import --source workspace --version 2 /input/workspace-v2.txt
docker compose run --rm -T cold-memory recall --version 2 'blue flag'
```

For a persistent setup, point `COLD_MEMORY_DATA_DIR` to a pre-created **subdirectory on** the intended mount or quota-controlled dataset. The directory should exist only when that volume is mounted. The container user must be able to write that directory; the default UID/GID is `10001:10001`. Set `COLD_MEMORY_IMPORT_DIR` to a readable directory of approved sources if you want to use anything other than `demo/`. Both mounts must already exist and the import mount is read-only. The image build may pull a base image; runtime networking is disabled and no ports are published. The 200 GB limit, if wanted, belongs to the backing storage, not Compose.

## Storage use

Text is stored once per document, compressed, and the search index refers to it by document and line. Measured on a Mac with one-file imports; results depend on the text:

| Text | Original | Catalog, first format | Catalog now |
| --- | ---: | ---: | ---: |
| 1,198 Python source files | 20.0 MB | 121.2 MB (6.0x) | not measured again |
| 751 Python source files | 12.1 MB | not measured | 19.2 MB (1.6x) |
| 512 Python documentation pages | 11.3 MB | not measured | 19.5 MB (1.7x) |

The section index added in format 4 costs about 0.6 times the size of the text. Up to three backups need the same space again each, so plan for about seven times the text if you keep them on the same volume.

## Installer pattern

The Proxmox Community Scripts entry points for Caddy and Docker set guest defaults and hand container creation to a shared builder; the Caddy application setup runs separately inside the guest.[1][2][3] Cold Memory follows that separation: guest creation and storage are owned by Proxmox; a reviewed, rerunnable script owns only the app install. Proxmox documents storage-backed volumes separately from bind mounts and notes that `vzdump` does not back up the contents of bind mounts.[4] `scripts/proxmox-create.sh` is the host side and calls Proxmox's own `pct`, `pvesm`, `pveam` and `pvesh`. It does not execute Community Scripts, it installs a pinned commit, and it asks which pool to use when there is more than one.

Reference searches that start with an exact API name can prefer top-level reStructuredText declarations (`.. function::`, `.. method::`, and related Python directives) over recipe text. Import a versioned document under the same source ID across versions so the lookup can distinguish a missing declaration from an example. The narrow plain-language fallback for case-insensitive globbing can find the documented `case_sensitive` parameter; this is not general semantic search. Every hit still returns the literal line from the requested version.

## Local worker (optional)

Use `serve-stdio` when a local client wants to run many lookups without starting Python each time. It opens no network listener. In the checkout, point `COLD_MEMORY_DATA_DIR` at an existing writable directory for the demo import:

```bash
export COLD_MEMORY_DATA_DIR="$(mktemp -d)"
python3 cold_memory.py import --source workspace --version 2 demo/workspace-v2.txt
printf '%s\n' '{"version":"2","query":"blue flag"}' '{"version":"1","query":"blue flag"}' \
  | python3 cold_memory.py serve-stdio
```

Each input is a UTF-8 JSON object with exactly two string fields, `version` and `query`. Send one per line (up to 4,096 bytes excluding the newline). Each response is flushed immediately and arrives in order. Successful lookups use the same `status` and `matches` fields as `recall`, including `insufficient_evidence` for a miss. Errors use `{"status":"error","code":"invalid_request"}`, `request_too_large`, or `recall_failed`; malformed requests do not stop the worker. Closing stdin stops it. It does not import, generate answers, search the web, or implement per-user permissions; run it only for a trusted local client with access to that catalog.

For a native CT install, the equivalent command is `cold-memory serve-stdio`. For Compose, pipe the same requests into `docker compose run --rm -T cold-memory serve-stdio` with your existing mounts. Restart the worker if you replace the data mount.

## Verification

A native run requires Python with SQLite 3.35 or newer and FTS5 enabled. The Docker and Debian installer smoke tests exercise the supported runtime paths.

```bash
python3 -m unittest discover -s tests -t . -v
python3 tests/deploy_smoke.py
```

The smoke suite builds the Docker image, tests persistence across new containers, and runs the native installer twice in a disposable Debian-based Docker guest with an explicit mount. It separately checks `--install-deps` on a fresh Debian 13 image; that check needs access to the Debian package repositories. The Proxmox host script runs against fake Proxmox commands, with the real installer behind them. On a real Proxmox host, container creation and the data mount after a reboot have been checked once. Backup, restore and a full data volume still need their own acceptance pass.

## Licence

Copyright 2026 Arham Shikdar. Cold Memory is licensed under the [Apache License, Version 2.0](LICENSE). Third-party dependencies and external source material retain their own licence terms.

## Sources

[1] https://github.com/community-scripts/ProxmoxVE/blob/main/ct/caddy.sh — Community Scripts: Caddy host entry point
[2] https://github.com/community-scripts/ProxmoxVE/blob/main/install/caddy-install.sh — Community Scripts: Caddy in-guest installer
[3] https://github.com/community-scripts/ProxmoxVE/blob/main/ct/docker.sh — Community Scripts: Docker host entry point
[4] https://pve.proxmox.com/pve-docs/chapter-pct.html — Proxmox Container Toolkit
