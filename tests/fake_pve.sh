#!/usr/bin/env bash
# Stand-in for the Proxmox host tools, for tests only. Symlink it as pct, pvesm, etc.
# "pct exec" and "pct push" act on the current disposable Docker guest, so the real installer runs.
set -euo pipefail
tool=${0##*/}
printf '%s %s\n' "$tool" "$*" >>"$FAKE_LOG"
case "$tool $*" in
  pveversion*) echo 'pve-manager/9.1.1/fake (running kernel: fake)' ;;
  dpkg*) echo "${FAKE_ARCH:-amd64}" ;;
  sleep*) ;;
  'ip -4 route show default') echo "default via 192.168.1.1 dev ${FAKE_ROUTE_DEV:-vmbr1} proto kernel onlink" ;;
  'ip -o link show type bridge')
    echo '5: fwbr101i0: <BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state UP'
    echo '6: vmbr0: <BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state UP'
    echo '7: vmbr1: <BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state UP' ;;
  'ip link show dev vmbr0'|'ip link show dev vmbr1') ;;
  'ip link show dev '*) exit 1 ;;
  'pvesh get /cluster/nextid --vmid 100') echo 'VM 100 already exists' >&2; exit 2 ;;
  'pvesh get /cluster/nextid --vmid '*) echo "${!#}" ;;
  'pvesh get /cluster/nextid') echo 120 ;;
  'pvesm status --content rootdir')
    echo 'Name             Type     Status           Total            Used       Available        %'
    echo 'local-lvm     lvmthin     active       104857600        20971520        83886080   20.00%'
    [[ -n "${FAKE_ONE_POOL:-}" ]] ||
      echo 'tank          zfspool     active      1048576000       104857600       943718400   10.00%'
    echo 'offline           nfs   inactive               0               0               0    0.00%' ;;
  'pvesm status --content vztmpl')
    echo 'Name             Type     Status           Total            Used       Available        %'
    echo 'local             dir     active       104857600        20971520        83886080   20.00%' ;;
  'pveam update') ;;
  'pveam available --section system')
    echo 'system          debian-12-standard_12.12-1_amd64.tar.zst'
    echo 'system          debian-13-standard_13.1-2_amd64.tar.zst'
    echo 'system          debian-13-standard_13.10-1_amd64.tar.zst' ;;
  'pveam list local') echo 'NAME                                                         SIZE' ;;
  'pveam download '*) ;;
  curl*)
    out=
    while (( $# )); do [[ "$1" != -o ]] || out=$2; shift; done
    mkdir -p /tmp/fake-src/cold-memory-ref
    cp -R /src/cold_memory*.py /src/dashboard /src/scripts /src/demo /tmp/fake-src/cold-memory-ref/
    tar -czf "$out" -C /tmp/fake-src cold-memory-ref ;;
  'pct create '*|'pct start '*) ;;
  'pct status '*) echo 'status: running' ;;
  'pct exec '*' -- getent hosts '*) [[ -z "${FAKE_NO_NET:-}" ]] ;;
  'pct exec '*)
    [[ -z "${FAKE_INSTALL_FAIL:-}" || "$*" != *install-ct.sh* ]] || exit 1
    shift 3
    exec env PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "$@" ;;
  'pct push '*) cp -- "$3" "$4" ;;
  *) echo "unexpected call: $tool $*" >&2; exit 97 ;;
esac
