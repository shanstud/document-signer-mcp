#!/usr/bin/env python3
"""Hosted entrypoint for the Document Signer MCP server.

Same tools as document_signer_mcp.py, packaged for a public host (e.g. Render):
- streamable HTTP on $PORT, bound to 0.0.0.0
- every request must carry Authorization: Bearer $MCP_HTTP_TOKEN
- DNS-rebinding protection stays ON, with $MCP_ALLOWED_HOSTS (comma-separated)
  added to the allowed Host values, plus loopback for health checks
- tool paths stay confined to $MCP_WORKDIR (enforced by document_signer_mcp)

The stdio / Claude Desktop entrypoint (server.py) is unaffected.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TOKEN = os.environ.get("MCP_HTTP_TOKEN", "")
if not TOKEN:
    sys.exit("MCP_HTTP_TOKEN is required for hosted mode")

ALLOWED = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
if not ALLOWED:
    sys.exit("MCP_ALLOWED_HOSTS is required for hosted mode (comma-separated hostnames)")

import document_signer_mcp as dsm
from mcp.server.transport_security import TransportSecuritySettings

dsm.mcp.settings.transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=ALLOWED + ["127.0.0.1:*", "localhost:*"],
    allowed_origins=["https://claude.ai"] + [f"https://{h}" for h in ALLOWED if ":" not in h],
)
dsm.mcp.settings.host = "0.0.0.0"
dsm.mcp.settings.port = int(os.environ.get("PORT", "10000"))

import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse

app = dsm.mcp.streamable_http_app()

class BearerGate(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return PlainTextResponse("unauthorized", status_code=401)
        return await call_next(request)

app.add_middleware(BearerGate)
uvicorn.run(app, host="0.0.0.0", port=dsm.mcp.settings.port, log_level="info")
