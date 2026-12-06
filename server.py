#!/usr/bin/env python3
"""Backwards-compatible entry point — the server lives in document_signer_mcp.py.

Existing configs that point at server.py keep working:
    python3 server.py            # stdio
    python3 server.py --http     # streamable HTTP
"""
from document_signer_mcp import main

if __name__ == "__main__":
    main()
