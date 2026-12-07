#!/bin/sh
# Fly.io entrypoint for the hosted Document Signer MCP server.
#
# The persistent volume (ds_data, see fly.toml) is mounted at $MCP_WORKDIR
# (/app/demo-files). On first boot it is empty and root-owned, while the
# server runs as appuser and must write users.json, stats.json,
# downloads.json, uploads/, outputs/, d/ and users/ into it. So, as root:
#   1. seed the bundled demo files from /app/demo-seed if they are missing
#      (the volume shadows the image's own demo-files copy);
#   2. hand the whole workdir to appuser;
#   3. exec the server as appuser — the same process, port and env
#      contract as the Render image (Dockerfile.render).
set -e

WORKDIR="${MCP_WORKDIR:-/app/demo-files}"
mkdir -p "$WORKDIR"

for f in sample-contract.pdf signature.png; do
  if [ ! -f "$WORKDIR/$f" ] && [ -f "/app/demo-seed/$f" ]; then
    cp "/app/demo-seed/$f" "$WORKDIR/$f"
  fi
done

chown -R appuser:appuser "$WORKDIR"

if command -v runuser >/dev/null 2>&1; then
  exec runuser -u appuser -- python hosted_server.py
elif command -v su >/dev/null 2>&1; then
  exec su appuser -c "exec python hosted_server.py"
else
  echo "entrypoint: no runuser/su available, running server as root" >&2
  exec python hosted_server.py
fi
