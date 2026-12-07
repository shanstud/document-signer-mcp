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

import re

import uvicorn
from contextlib import asynccontextmanager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse
from starlette.routing import Mount, Route

mcp_app = dsm.mcp.streamable_http_app()


async def serve_download(request: Request):
    """GET /d/{uuid}/{filename} — public-by-unguessable-uuid download of a
    finished file the MCP tools produced. No listing, no other paths: a
    wrong uuid or filename is a 404. Copies expire via portal.sweep_downloads
    on the same 1-hour retention as uploads."""
    portal.sweep_downloads()
    uid = request.path_params["uuid"]
    name = os.path.basename(request.path_params["filename"])
    if not re.fullmatch(r"[0-9a-f]{32}", uid) or not name:
        return PlainTextResponse("not found", status_code=404)
    folder = os.path.realpath(os.path.join(portal.DL_DIR, uid)) if portal.DL_DIR else ""
    path = os.path.realpath(os.path.join(folder, name)) if folder else ""
    if not folder or os.path.dirname(path) != folder or not os.path.isfile(path):
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(path, filename=name)


@asynccontextmanager
async def lifespan(app):
    async with mcp_app.router.lifespan_context(app):
        yield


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
