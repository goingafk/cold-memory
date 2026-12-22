#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin:/usr/local/sbin

mount=/srv/cold-memory
if [[ -L "$mount" ]] || ! mountpoint -q -- "$mount"; then
  printf 'cold-memory: data mount is not mounted at /srv/cold-memory\n' >&2
  exit 1
fi
export COLD_MEMORY_DATA_DIR="$mount/store"
if [[ -L "$COLD_MEMORY_DATA_DIR" || ! -d "$COLD_MEMORY_DATA_DIR" ]]; then
  printf 'cold-memory: expected a real store directory on the data mount\n' >&2
  exit 1
fi
if (( EUID == 0 )); then
  exec runuser -u cold-memory -- env -i PATH="$PATH" COLD_MEMORY_DATA_DIR="$COLD_MEMORY_DATA_DIR" \
    python3 -I /usr/local/lib/cold-memory/cold_memory.py "$@"
fi
exec python3 -I /usr/local/lib/cold-memory/cold_memory.py "$@"
