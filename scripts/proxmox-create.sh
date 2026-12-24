#!/usr/bin/env bash
# Create a Debian 13 container for Cold Memory on a Proxmox VE host, or update an existing one.
set -Eeuo pipefail

usage() {
  cat <<'EOF'
Run as root in the Proxmox host shell:
  bash proxmox-create.sh                 ask for settings, show a summary, then create
  bash proxmox-create.sh --yes           no questions; use defaults and the variables below
  bash proxmox-create.sh --update CTID   update an existing container, keeping its data
  bash proxmox-create.sh --update CTID --dashboard   also turn on the web dashboard

Defaults can be set with environment variables:
  CM_CTID       container ID              (next free ID)
  CM_STORAGE    pool for both volumes     (the only pool; required with --yes if there are several)
  CM_DATA_GIB   data volume size in GiB   (8; use 186 for just under 200 GB)
  CM_CORES      CPU cores                 (1)
  CM_MEMORY     memory in MiB             (512)
  CM_BRIDGE     network bridge            (the bridge this host uses for its own network)
  CM_IP         dhcp or IPv4/prefix       (dhcp)
  CM_GATEWAY    IPv4 gateway for a static address
  CM_DASHBOARD  web dashboard, yes or no  (yes)
  CM_REF        full Cold Memory commit   (the commit pinned in this script)
EOF
}

# Pinned so that the code installed as root cannot change under a reviewed copy of this script.
default_ref=2f68ecec8ef20c8dba1f5c3b679bf2ab1a8a3880
root_gib=4
mount=/srv/cold-memory
source_dir=/opt/cold-memory-src
work=
created=

fail() { printf 'cold-memory: %s\n' "$1" >&2; exit 1; }
say() { printf '==> %s\n' "$1"; }
finish() {
  local code=$?
  [[ -z "$work" ]] || rm -rf -- "$work"
  if (( code )) && [[ -n "$created" ]]; then
    printf '\nContainer %s was left in place for inspection. Nothing else was changed.\n' "$created" >&2
    printf 'To delete it and its data: pct stop %s; pct destroy %s\n' "$created" "$created" >&2
  fi
}
trap finish EXIT

assume_yes=0
update_id=
dashboard=
while (( $# )); do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --yes) assume_yes=1 ;;
    --dashboard) dashboard=yes ;;
    --update) [[ "${2:-}" =~ ^[1-9][0-9]{2,8}$ ]] || fail '--update needs a container ID'; update_id=$2; shift ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

ask() { # variable, question, default
  local answer=
  if (( ! assume_yes )); then
    read -rp "$2${3:+ [$3]}: " answer || fail 'cancelled; nothing was changed'
  fi
  printf -v "$1" '%s' "${answer:-$3}"
}
confirm() {
  local answer=
  (( ! assume_yes )) || return 0
  read -rp "$1 [y/N]: " answer || true
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]] || fail 'cancelled; nothing was changed'
}
number() { # value, minimum, maximum, name
  [[ "$1" =~ ^[1-9][0-9]{0,8}$ ]] && (( $1 >= $2 && $1 <= $3 )) || fail "invalid $4: $1 (expected $2 to $3)"
}
in_ct() { pct exec "$ctid" -- "$@" </dev/null; }

download() {
  work=$(mktemp -d)
  say "Downloading Cold Memory ${ref:0:12}"
  curl -fsSL --proto '=https' --retry 2 -o "$work/source.tar.gz" \
    "https://github.com/goingafk/cold-memory/archive/$ref.tar.gz" || fail 'download failed'
  tar -tzf "$work/source.tar.gz" >"$work/files" || fail 'the download is not a valid archive'
  grep -q '/scripts/install-ct\.sh$' "$work/files" || fail 'the download has no container installer'
}
deploy() {
  say 'Installing Cold Memory in the container'
  pct push "$ctid" "$work/source.tar.gz" /root/cold-memory-source.tar.gz
  in_ct rm -rf -- "$source_dir"
  in_ct install -d -m 0755 "$source_dir"
  in_ct tar -xzf /root/cold-memory-source.tar.gz -C "$source_dir" --strip-components=1 --no-same-owner
  in_ct rm -f -- /root/cold-memory-source.tar.gz
  in_ct bash "$source_dir/scripts/install-ct.sh" --install-deps

  say 'Checking import and recall on the data volume'
  # A throwaway catalog beside the real one, so the demo text never enters the real catalog.
  in_ct runuser -u cold-memory -- bash -euc '
    export COLD_MEMORY_DATA_DIR=$(mktemp -d "$1/store/.check.XXXXXX")
    trap '\''rm -rf -- "$COLD_MEMORY_DATA_DIR"'\'' EXIT
    cli=/usr/local/lib/cold-memory/cold_memory.py
    python3 -I "$cli" import --source check --version 2 "$2/demo/workspace-v2.txt" >/dev/null
    python3 -I "$cli" recall --version 2 "blue flag" | grep -q "Use the new blue zone flag"
  ' check "$mount" "$source_dir" || fail 'the installed CLI did not pass its recall check'
}

enable_dashboard() {
  [[ "$dashboard" == yes ]] || return 0
  say 'Turning on the dashboard'
  in_ct /usr/local/sbin/cold-memory-dashboard
}

(( EUID == 0 )) || fail 'run as root on the Proxmox host'
for tool in pveversion pct pvesm pveam pvesh; do
  command -v "$tool" >/dev/null || fail "$tool not found; run on the Proxmox host"
done
command -v curl >/dev/null || fail 'curl is required'
[[ "$(dpkg --print-architecture)" == amd64 ]] || fail 'only amd64 Proxmox hosts are supported'
ref=${CM_REF:-$default_ref}
[[ "$ref" =~ ^[0-9a-f]{40}$ ]] || fail 'CM_REF must be a full 40-character commit'

if [[ -n "$update_id" ]]; then
  ctid=$update_id
  [[ "$(pct status "$ctid")" == 'status: running' ]] || fail "container $ctid is not running"
  in_ct test -x /usr/local/bin/cold-memory || fail "Cold Memory is not installed in container $ctid"
  confirm "Update Cold Memory in container $ctid to ${ref:0:12}, keeping its data?"
  download
  deploy
  enable_dashboard
  say "Container $ctid updated"
  exit 0
fi

pools=$(pvesm status --content rootdir | awk 'NR > 1 && $3 == "active" {print $1, $6}')
[[ -n "$pools" ]] || fail 'no active storage accepts containers'
template_pools=$(pvesm status --content vztmpl | awk 'NR > 1 && $3 == "active" {print $1}')
[[ -n "$template_pools" ]] || fail 'no active storage accepts container templates'
if grep -qx local <<<"$template_pools"; then template_pool=local; else template_pool=${template_pools%%$'\n'*}; fi

storage_default=${CM_STORAGE:-}
if [[ -z "$storage_default" && "$pools" != *$'\n'* ]]; then storage_default=${pools%% *}; fi
# Prefer the bridge that carries the host's own default route; otherwise the first one that is not a firewall helper.
bridge_default=${CM_BRIDGE:-}
if [[ -z "$bridge_default" ]]; then
  bridges=$(ip -o link show type bridge | awk -F': ' '$2 !~ /^fwbr/ {sub(/@.*/, "", $2); print $2}')
  route_dev=$(ip -4 route show default | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
  if [[ "$route_dev" =~ ^vmbr[0-9]+$ ]] || grep -qxF -- "$route_dev" <<<"$bridges"; then
    bridge_default=$route_dev
  else
    bridge_default=${bridges%%$'\n'*}
  fi
fi
echo "Host: $(hostname)"
echo 'Container storage:'
awk '{printf "  %-20s %d GiB free\n", $1, $2 / 1048576}' <<<"$pools"

ask ctid 'Container ID' "${CM_CTID:-$(pvesh get /cluster/nextid)}"
number "$ctid" 100 999999999 'container ID'
pvesh get /cluster/nextid --vmid "$ctid" >/dev/null 2>&1 || fail "ID $ctid is already in use"
ask storage 'Storage pool' "$storage_default"
[[ -n "$storage" ]] || fail 'several storage pools found; choose one or set CM_STORAGE'
free_kib=$(awk -v name="$storage" '$1 == name {print $2}' <<<"$pools")
[[ -n "$free_kib" ]] || fail "$storage is not an active container storage"
ask data_gib 'Data volume in GiB (186 is just under 200 GB)' "${CM_DATA_GIB:-8}"
number "$data_gib" 1 100000 'data size'
(( (data_gib + root_gib) * 1048576 <= free_kib )) ||
  fail "$storage has only $((free_kib / 1048576)) GiB free; $((data_gib + root_gib)) GiB needed"
ask cores 'CPU cores' "${CM_CORES:-1}"
number "$cores" 1 512 'core count'
ask memory 'Memory in MiB' "${CM_MEMORY:-512}"
number "$memory" 256 1048576 'memory size'
ask bridge 'Network bridge' "$bridge_default"
[[ "$bridge" =~ ^[A-Za-z][A-Za-z0-9_.-]{0,14}$ ]] || fail "invalid bridge: $bridge"
ip link show dev "$bridge" >/dev/null 2>&1 || fail "bridge $bridge does not exist on this host"
ask address 'IPv4 address (dhcp, or address/prefix)' "${CM_IP:-dhcp}"
net="name=eth0,bridge=$bridge,ip=$address"
if [[ "$address" != dhcp ]]; then
  ipv4='([0-9]{1,3}\.){3}[0-9]{1,3}'
  [[ "$address" =~ ^$ipv4/[0-9]{1,2}$ ]] || fail "invalid address: $address (example: 192.168.1.50/24)"
  ask gateway 'IPv4 gateway' "${CM_GATEWAY:-}"
  [[ "$gateway" =~ ^$ipv4$ ]] || fail "invalid gateway: $gateway"
  net+=",gw=$gateway"
fi

ask dashboard 'Web dashboard on port 8080, protected by a password (yes or no)' "${dashboard:-${CM_DASHBOARD:-yes}}"
[[ "$dashboard" =~ ^(yes|no)$ ]] || fail "answer yes or no for the dashboard, not $dashboard"

cat <<EOF

About to create on $(hostname):
  Container   $ctid (cold-memory), unprivileged Debian 13, starts at boot
  Storage     $storage: $root_gib GiB system + $data_gib GiB data at $mount, $((free_kib / 1048576)) GiB free now
  Resources   $cores core(s), $memory MiB memory
  Network     $bridge, $address
  Dashboard   $dashboard
  Version     $ref
EOF
confirm 'Create it?'

download
say 'Finding the Debian 13 template'
pveam update >/dev/null
template=$(pveam available --section system | awk '$2 ~ /^debian-13-standard_.*_amd64\.tar\./ {print $2}' | sort -V | tail -n 1)
[[ -n "$template" ]] || fail 'Proxmox lists no Debian 13 template'
volume="$template_pool:vztmpl/$template"
templates=$(pveam list "$template_pool")
grep -qF -- "$volume" <<<"$templates" || pveam download "$template_pool" "$template"

say "Creating container $ctid"
# nesting: Debian 13's systemd needs it in an unprivileged container. backup=1: include the data in vzdump.
pct create "$ctid" "$volume" --hostname cold-memory --ostype debian --unprivileged 1 --features nesting=1 \
  --cores "$cores" --memory "$memory" --swap 256 --rootfs "$storage:$root_gib" \
  --mp0 "$storage:$data_gib,mp=$mount,backup=1" --net0 "$net" --onboot 1 --tags cold-memory
created=$ctid
pct start "$ctid"

say 'Waiting for the container network'
for (( try = 1; ; try++ )); do
  if in_ct getent hosts deb.debian.org >/dev/null 2>&1; then break; fi
  (( try < 30 )) || fail 'the container has no working network or DNS'
  sleep 2
done
deploy
enable_dashboard

cat <<EOF

Cold Memory is ready in container $ctid.
  Open a shell   pct enter $ctid
  Use it         cold-memory --help
  Dashboard      pct exec $ctid -- /usr/local/sbin/cold-memory-dashboard   (shows address and password)
  Update it      bash proxmox-create.sh --update $ctid
EOF
