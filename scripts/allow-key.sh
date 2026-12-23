#!/usr/bin/env bash
# Let one SSH key use Cold Memory's AI tools, and nothing else. Run as root inside the container.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin:/usr/local/sbin
fail() { printf 'cold-memory: %s\n' "$1" >&2; exit 1; }

(( $# == 1 )) || fail "usage: cold-memory-allow-key 'ssh-ed25519 AAAA... name'"
(( EUID == 0 )) || fail 'run as root inside the container'
[[ ! -e /etc/pve ]] && ! command -v pveversion >/dev/null || fail 'refusing to change SSH on a Proxmox host'
[[ -x /usr/local/bin/cold-memory ]] || fail 'Cold Memory is not installed here'
[[ "$1" =~ ^ssh-ed25519\ ([A-Za-z0-9+/]+=*)(\ [A-Za-z0-9@._-]+)?$ ]] || fail 'expected one ssh-ed25519 public key'
key=${BASH_REMATCH[1]}

if ! command -v sshd >/dev/null; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssh-server
fi
ssh-keygen -l -f /dev/stdin <<<"$1" >/dev/null || fail 'that is not a valid public key'
# Root can only run commands fixed in authorized_keys; there is no shell or password login.
install -d -m 0755 /etc/ssh/sshd_config.d /run/sshd
printf 'PermitRootLogin forced-commands-only\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' \
  >/etc/ssh/sshd_config.d/00-cold-memory.conf
sshd -t
install -d -m 0700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 0600 /root/.ssh/authorized_keys
grep -qF -- "$key" /root/.ssh/authorized_keys ||
  printf 'restrict,command="/usr/local/bin/cold-memory serve-mcp" %s\n' "$1" >>/root/.ssh/authorized_keys
if [[ -d /run/systemd/system ]]; then
  systemctl enable ssh
  systemctl restart ssh
fi
printf 'Key allowed. Container address: %s\n' "$(hostname -I)"
ssh-keygen -l -f /etc/ssh/ssh_host_ed25519_key.pub
