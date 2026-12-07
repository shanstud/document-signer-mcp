#!/usr/bin/env python3
"""Hosted entrypoint for the Document Signer MCP server.

Same tools as document_signer_mcp.py, packaged for a public host (e.g. Render):
- MCP over streamable HTTP at /mcp on $PORT, bound to 0.0.0.0
- every /mcp request must carry Authorization: Bearer $MCP_HTTP_TOKEN
- DNS-rebinding protection stays ON, with $MCP_ALLOWED_HOSTS (comma-separated)
  added to the allowed Host values, plus loopback for health checks
- tool paths stay confined to $MCP_WORKDIR (enforced by document_signer_mcp)
- a private file portal (portal.py) at /files lets the owner upload PDFs,
  download results and delete files; uploads auto-delete after 1 hour
- tool results include a public download URL (GET /d/{uuid}/{filename},
  served from <workdir>/d/<uuid>/) so chat users get their finished file
  back; those copies expire on the same 1-hour retention as uploads
- a background task (started in the lifespan, every 5 minutes by default)
  sweeps expired uploads, download copies and generated outputs, so the
  1-hour retention holds even when no requests are coming in; an expired
  or unknown download link returns a friendly 410 page
- one extra hosted-only tool, list_files, shows what the tools can open

The stdio / Claude Desktop entrypoint (server.py) is unaffected.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TOKEN = os.environ.get("MCP_HTTP_TOKEN", "")
if not TOKEN:
    sys.exit("MCP_HTTP_TOKEN is required for hosted mode")
if not os.environ.get("PORTAL_PASSWORD") or not os.environ.get("PORTAL_SECRET"):
    sys.exit("PORTAL_PASSWORD and PORTAL_SECRET are required for hosted mode")

ALLOWED = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
if not ALLOWED:
    sys.exit("MCP_ALLOWED_HOSTS is required for hosted mode (comma-separated hostnames)")

# Tool results carry a public download URL for the finished file (served by
# the /d route below) so chat users can actually get their signed PDF back.
os.environ.setdefault("MCP_PUBLIC_BASE_URL", "https://document-signer-mcp.onrender.com")

import document_signer_mcp as dsm
import portal
from mcp.server.transport_security import TransportSecuritySettings


@dsm.mcp.tool()
def list_files() -> str:
    """List every file the PDF tools can open on this server — the bundled
    demo files plus anything the owner uploaded through the file portal —
    with the exact path to pass to pdf_info / sign_pdf / merge_pdfs /
    split_pdf, each file's size, and how long until uploads auto-delete."""
    lines = []
    workdir = os.environ.get("MCP_WORKDIR", "")
    prefix = portal.DISPLAY_PREFIX
    if workdir and os.path.isdir(workdir):
        for name in sorted(os.listdir(workdir)):
            path = os.path.join(workdir, name)
            if os.path.isfile(path):
                lines.append(f"{prefix}/{name} ({os.path.getsize(path) // 1024} KB, demo file)")
    for f in portal.list_uploads():
        left = max(0, 60 - f["age_min"])
        lines.append(f"{f['tool_path']} ({f['size'] // 1024} KB, uploaded, auto-deletes in ~{left} min)")
    return "\n".join(lines) if lines else "No files available."


dsm.mcp.settings.transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=ALLOWED + ["127.0.0.1:*", "localhost:*"],
    allowed_origins=["https://claude.ai"] + [f"https://{h}" for h in ALLOWED if ":" not in h],
)
dsm.mcp.settings.host = "0.0.0.0"
dsm.mcp.settings.port = int(os.environ.get("PORT", "10000"))

import asyncio
import re
import time

import uvicorn
from contextlib import asynccontextmanager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse
from starlette.routing import Mount, Route

mcp_app = dsm.mcp.streamable_http_app()

_EXPIRED_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — link expired</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}
.card{border:1px solid #d5dbe3;border-radius:10px;padding:1rem 1.2rem;margin:1rem 0}
a{color:#1e40af}</style></head>
<body><h1>This download link has expired</h1>
<div class="card"><p>Hosted files are deleted one hour after they are created
&mdash; ask your assistant to create the file again.</p>
<p><a href="https://shanstud.github.io/document-signer/">Document Signer home</a></p></div>
</body></html>"""


async def serve_download(request: Request):
    """GET /d/{uuid}/{filename} — public-by-unguessable-uuid download of a
    finished file the MCP tools produced. No listing, no other paths.
    A malformed uuid or a traversal attempt is a plain 404; a well-formed
    link whose file is gone (expired or never existed) gets a friendly
    410 page explaining the 1-hour retention."""
    portal.sweep_downloads()
    uid = request.path_params["uuid"]
    name = os.path.basename(request.path_params["filename"])
    if not re.fullmatch(r"[0-9a-f]{32}", uid) or not name:
        return PlainTextResponse("not found", status_code=404)
    folder = os.path.realpath(os.path.join(portal.DL_DIR, uid)) if portal.DL_DIR else ""
    path = os.path.realpath(os.path.join(folder, name)) if folder else ""
    if not folder or os.path.dirname(path) != folder:
        return PlainTextResponse("not found", status_code=404)
    if not os.path.isfile(path):
        return HTMLResponse(_EXPIRED_PAGE, status_code=410)
    return FileResponse(path, filename=name)


# --------------------------------------------------------------------------
# Retention sweep. Uploads and download copies already expire via
# portal.sweep_uploads()/sweep_downloads(), but those only ran when a
# request happened to trigger them. This background task runs the full
# sweep every DS_SWEEP_INTERVAL_SECONDS (default 300 = 5 minutes),
# independent of traffic, and also removes generated outputs: files the
# tools wrote into the workdir root that were NOT there at startup (the
# bundled demo files are in the startup snapshot and are never swept).
# --------------------------------------------------------------------------
WORKDIR = os.environ.get("MCP_WORKDIR", "")
SWEEP_INTERVAL = float(os.environ.get("DS_SWEEP_INTERVAL_SECONDS", "300"))
_startup_files: set = set()


def _snapshot_workdir() -> None:
    _startup_files.clear()
    if WORKDIR and os.path.isdir(WORKDIR):
        for name in os.listdir(WORKDIR):
            path = os.path.join(WORKDIR, name)
            if os.path.isfile(path):
                _startup_files.add(os.path.realpath(path))


def sweep_outputs() -> None:
    """Delete generated outputs in the workdir root older than the
    retention window. Files present at startup (bundled demo files) and
    anything inside subdirectories (uploads/, d/) are not touched here —
    those have their own sweeps."""
    if not WORKDIR or not os.path.isdir(WORKDIR):
        return
    cutoff = time.time() - portal.RETENTION_SECONDS
    for name in os.listdir(WORKDIR):
        path = os.path.join(WORKDIR, name)
        try:
            if (os.path.isfile(path)
                    and os.path.realpath(path) not in _startup_files
                    and os.path.getmtime(path) < cutoff):
                os.remove(path)
        except OSError:
            pass


def run_full_sweep() -> None:
    portal.sweep_uploads()  # uploads + download copies
    sweep_outputs()


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL)
        try:
            run_full_sweep()
        except Exception:
            pass  # a failed sweep must never take the server down


@asynccontextmanager
async def lifespan(app):
    _snapshot_workdir()
    run_full_sweep()  # startup pass: retention holds from the first minute
    sweep_task = asyncio.create_task(_sweep_loop())
    try:
        async with mcp_app.router.lifespan_context(app):
            yield
    finally:
        sweep_task.cancel()


class BearerGate:
    """Pure-ASGI gate: only /mcp traffic needs the bearer token."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if headers.get("authorization") != f"Bearer {TOKEN}":
                resp = PlainTextResponse("unauthorized", status_code=401)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = Starlette(routes=[
    *portal.portal_routes(),
    Route("/d/{uuid}/{filename}", serve_download, methods=["GET"]),
    Mount("/", app=mcp_app),
], lifespan=lifespan)
app.add_middleware(BearerGate)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=dsm.mcp.settings.port, log_level="info")
