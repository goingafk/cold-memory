#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin:/usr/local/sbin

usage() {
  printf 'Usage: bash scripts/install-ct.sh [--install-deps]\nRun as root inside a Debian CT with a dedicated mount at /srv/cold-memory.\n'
}
fail() { printf 'cold-memory: %s\n' "$1" >&2; exit 1; }

install_deps=0
case "${1:-}" in
  '') ;;
  --help|-h) usage; exit 0 ;;
  --install-deps) install_deps=1 ;;
  *) usage >&2; exit 2 ;;
esac
(( $# <= 1 )) || { usage >&2; exit 2; }
(( EUID == 0 )) || fail 'run as root inside the CT'
[[ ! -e /etc/pve ]] && ! command -v pveversion >/dev/null || fail 'refusing to install on a Proxmox host'
grep -qx 'ID=debian' /etc/os-release || fail 'this installer targets Debian guests'
mount=/srv/cold-memory
[[ ! -L "$mount" ]] && mountpoint -q -- "$mount" || fail 'data mount is not mounted at /srv/cold-memory'
[[ ! -L "$mount/store" ]] || fail 'data store may not be a symlink'

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
for file in cold_memory{,_activity,_backup,_dashboard,_fetch,_mcp,_popular,_web}.py dashboard/{index.html,app.js,app.css} \
  scripts/{ct-launch,allow-key,dashboard}.sh; do
  [[ -r "$repo/$file" ]] || fail 'run from a complete source checkout'
done

if ! command -v python3 >/dev/null; then
  (( install_deps )) || fail 'python3 missing; re-run with --install-deps to install the Debian package'
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3
fi
if (( install_deps )) && [[ ! -e /etc/ssl/certs/ca-certificates.crt ]]; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates
fi
python3 -I -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE test USING fts5(text)")'
getent passwd cold-memory >/dev/null || useradd --system --user-group --no-create-home \
  --home-dir /nonexistent --shell /usr/sbin/nologin cold-memory
IFS=: read -r _ _ account_uid _ _ account_home account_shell < <(getent passwd cold-memory)
[[ "$account_uid" =~ ^[1-9][0-9]*$ && "$account_home" == /nonexistent && "$account_shell" == /usr/sbin/nologin ]] ||
  fail 'existing cold-memory account does not match the dedicated non-login account'
install -d -m 0700 -o cold-memory -g cold-memory -- "$mount/store"
runuser -u cold-memory -- test -w "$mount/store" || fail 'service account cannot write the data mount'
for catalog in "$mount/store/catalog.sqlite3"{,-journal,-wal,-shm}; do
  [[ ! -L "$catalog" ]] || fail 'catalog files may not be symlinks'
  [[ ! -e "$catalog" ]] || {
    [[ -f "$catalog" ]] && runuser -u cold-memory -- test -r "$catalog" &&
      runuser -u cold-memory -- test -w "$catalog" ||
      fail 'service account cannot access the existing catalog; verify its ownership and permissions'
  }
done
install -d -m 0755 /usr/local/lib/cold-memory /usr/local/bin
install -m 0644 -- "$repo"/cold_memory{,_activity,_backup,_dashboard,_fetch,_mcp,_popular,_web}.py /usr/local/lib/cold-memory/
install -d -m 0755 /usr/local/lib/cold-memory/dashboard
install -m 0644 -- "$repo"/dashboard/{index.html,app.js,app.css} /usr/local/lib/cold-memory/dashboard/
install -m 0755 -- "$repo/scripts/ct-launch.sh" /usr/local/bin/cold-memory
install -d -m 0755 /usr/local/sbin
install -m 0755 -- "$repo/scripts/allow-key.sh" /usr/local/sbin/cold-memory-allow-key
install -m 0755 -- "$repo/scripts/dashboard.sh" /usr/local/sbin/cold-memory-dashboard
cold-memory --help >/dev/null
# Convert a catalog from an older version. Does nothing if there is none, or it is current.
cold-memory upgrade >/dev/null
if [[ -d /run/systemd/system ]] && systemctl is-enabled --quiet cold-memory-dashboard 2>/dev/null; then
  systemctl restart cold-memory-dashboard
fi
printf 'Cold Memory installed. Run cold-memory --help. Data: /srv/cold-memory/store.\n'
