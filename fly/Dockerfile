# Fly.io image for the hosted Document Signer MCP server.
#
# Dockerfile.render cannot be reused as-is on Fly, for two reasons:
#  1. It runs as `appuser` and treats /app/demo-files (=$MCP_WORKDIR) as
#     image content. A Fly volume mounted there SHADOWS the bundled demo
#     files and starts out empty and root-owned, so appuser could not
#     create users.json / stats.json / uploads and key issuance would
#     break on first boot.
#  2. It has no seeding step to put the demo files into an empty volume.
# fly/entrypoint.sh fixes both (seed + chown, then drop to appuser).
# Everything else — base image, module list, PORT, server entrypoint —
# is identical to Dockerfile.render.
#
# LESSON (from hosting-notes.md, v1.2.2): the module COPY list names files
# explicitly. Any NEW top-level .py module must be added to the COPY line
# in BOTH Dockerfile.render and this file in the same change.
#
# Build context is the repo root (see fly.toml / DEPLOY.md).

FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt requirements-hosted.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-hosted.txt
COPY document_signer_mcp.py server.py hosted_server.py portal.py users.py stats.py oauth_stage.py ./
COPY assets ./assets
COPY demo-files ./demo-files
# Pristine copy of the demo files, kept outside the volume mount so the
# entrypoint can seed an empty volume from it.
COPY demo-files ./demo-seed
COPY fly/entrypoint.sh ./entrypoint.sh
RUN useradd --create-home appuser && chown -R appuser /app && chmod +x entrypoint.sh
ENV PORT=10000
EXPOSE 10000
# Entrypoint runs as root only to seed/chown the volume, then execs the
# server as appuser (see fly/entrypoint.sh).
ENTRYPOINT ["./entrypoint.sh"]
