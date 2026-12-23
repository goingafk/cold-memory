#!/usr/bin/env bash
# Turn on the web dashboard inside the container and show its address and password.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin:/usr/local/sbin
fail() { printf 'cold-memory: %s\n' "$1" >&2; exit 1; }
usage='usage: cold-memory-dashboard [--new-password] [--off] [port]'

new=0 off=0 port=
for word in "$@"; do
  case "$word" in
    --new-password) new=1 ;;
    --off) off=1 ;;
    *) [[ -z "$port" && "$word" =~ ^[0-9]{4,5}$ ]] && (( word >= 1024 && word <= 65535 )) || fail "$usage"; port=$word ;;
  esac
done
(( EUID == 0 )) || fail 'run as root inside the container'
[[ ! -e /etc/pve ]] && ! command -v pveversion >/dev/null || fail 'refusing to run on a Proxmox host'
[[ -x /usr/local/bin/cold-memory ]] || fail 'Cold Memory is not installed here'
unit=/etc/systemd/system/cold-memory-dashboard.service
running() { [[ -d /run/systemd/system ]]; }

if (( off )); then
  if running; then systemctl disable --now cold-memory-dashboard; fi
  echo 'Dashboard turned off.'
  exit 0
fi
if [[ -z "$port" && -r "$unit" ]]; then port=$(sed -n 's/.*--port \([0-9]*\).*/\1/p' "$unit"); fi
port=${port:-8080}

password=/etc/cold-memory/dashboard-password
install -d -m 0755 /etc/cold-memory
if (( new )) || [[ ! -s "$password" ]]; then
  ( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(15))' >"$password.new" )
  chown root:cold-memory "$password.new"
  chmod 0640 "$password.new"
  mv -f -- "$password.new" "$password"
fi
cat >"$unit" <<EOF
[Unit]
Description=Cold Memory dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=cold-memory
ExecStart=/usr/local/bin/cold-memory serve-dashboard --listen 0.0.0.0 --port $port --password-file $password
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
CapabilityBoundingSet=

[Install]
WantedBy=multi-user.target
EOF
if running; then
  systemctl daemon-reload
  systemctl enable cold-memory-dashboard
  systemctl restart cold-memory-dashboard
  for (( try = 1; ; try++ )); do
    if python3 -c "import urllib.request as u; u.urlopen('http://127.0.0.1:$port/', timeout=2)" 2>/dev/null; then break; fi
    (( try < 15 )) || fail 'the dashboard did not start; see journalctl -u cold-memory-dashboard'
    sleep 1
  done
else
  echo 'systemd is not running, so the dashboard was set up but not started.'
fi
address=$(hostname -I | awk '{print $1}')
printf '\nDashboard   http://%s:%s\nPassword    %s\n' "$address" "$port" "$(<"$password")"
