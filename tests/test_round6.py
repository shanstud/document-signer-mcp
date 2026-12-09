#!/usr/bin/env python3
"""Round-6 tests: Connectors Directory readiness (v1.3.0).

1. TOOL TITLES + ANNOTATIONS — every tool carries a human-readable
   title and the behaviour hints, and the hints are TRUE to the code:
   the read-only tools (pdf_info, find_signature_spots,
   list_form_fields, and hosted-only list_files) only read — nothing
   is written anywhere; the write tools (sign_pdf, fill_form,
   merge_pdfs, split_pdf) create NEW files, never modify inputs and
   refuse to overwrite, so destructiveHint is false; no tool talks to
   an external service, so openWorldHint is false throughout.
   Verified over the wire (stdio tools/list), not just in-process.
2. BUNDLE GAPS — mcpb/manifest.json declares icon.png and a
   privacy_policies array; mcpb/icon.png is a real 512x512 PNG;
   mcpb/src/server.py stays byte-identical to document_signer_mcp.py.
3. VERSION — 1.3.0 in server.json (+ OCI tag), both pyprojects and
   the bundle manifest.

Run:  .venv/bin/python tests/test_round6.py
"""
import asyncio
import json
import os
import struct
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
SERVER = os.path.join(ROOT, "server.py")
FAILURES = []

READ = dict(readOnlyHint=True, destructiveHint=False,
            idempotentHint=True, openWorldHint=False)
WRITE = dict(readOnlyHint=False, destructiveHint=False,
             idempotentHint=False, openWorldHint=False)
DESTRUCTIVE = dict(readOnlyHint=False, destructiveHint=True,
                   idempotentHint=False, openWorldHint=False)
EXPECTED = {
    "pdf_info": ("PDF info", READ),
    "find_signature_spots": ("Find signature spots", READ),
    "list_form_fields": ("List form fields", READ),
    "sign_pdf": ("Sign PDF", WRITE),
    "fill_form": ("Fill form", WRITE),
    "merge_pdfs": ("Merge PDFs", WRITE),
    "split_pdf": ("Split PDF", WRITE),
    "upload_file": ("Upload file", WRITE),
    "create_pdf": ("Create PDF", WRITE),
    "save_my_signature": ("Save my signature", WRITE),
    "request_signature": ("Request a signature", WRITE),
    "signature_requests": ("Signature requests", READ),
    "undo_signature": ("Undo signature", DESTRUCTIVE),
    "cancel_signature_request": ("Cancel a signature request", DESTRUCTIVE),
}


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def check_tool(tool, title, hints):
    name = tool.name
    check(f"{name}: tool title", tool.title == title, f"(got {tool.title!r})")
    ann = tool.annotations
    check(f"{name}: annotations present", ann is not None)
    if ann is None:
        return
    check(f"{name}: annotation title", ann.title == title,
          f"(got {ann.title!r})")
    for field, want in hints.items():
        got = getattr(ann, field)
        check(f"{name}: {field} is {want}", got is want, f"(got {got!r})")


async def stdio_main():
    params = StdioServerParameters(command=sys.executable, args=[SERVER])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            by_name = {t.name: t for t in tools.tools}
            check("stdio exposes exactly the 7 core tools",
                  sorted(by_name) == sorted(EXPECTED),
                  f"(got {sorted(by_name)})")
            for name, (title, hints) in EXPECTED.items():
                if name in by_name:
                    check_tool(by_name[name], title, hints)


def hosted_list_files_check():
    """list_files is registered by hosted_server.py; inspect it in a
    subprocess with the hosted env set, the way the hosted suites run."""
    code = (
        "import json, document_signer_mcp as dsm, hosted_server\n"
        "t = dsm.mcp._tool_manager._tools['list_files']\n"
        "a = t.annotations\n"
        "print(json.dumps({'title': t.title, 'ann_title': a.title,\n"
        "  'readOnlyHint': a.readOnlyHint, 'destructiveHint': a.destructiveHint,\n"
        "  'idempotentHint': a.idempotentHint, 'openWorldHint': a.openWorldHint}))\n"
    )
    env = dict(os.environ)
    env.update({
        "MCP_HTTP_TOKEN": "round6-test-token",
        "PORTAL_PASSWORD": "round6-test-password",
        "PORTAL_SECRET": "round6-test-secret",
        "MCP_ALLOWED_HOSTS": "localhost",
        "MCP_WORKDIR": "/tmp",
        "PYTHONPATH": ROOT,
    })
    proc = subprocess.run([sys.executable, "-c", code], env=env,
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        check("hosted list_files inspectable", False,
              f"(subprocess failed: {proc.stderr.strip()[-200:]})")
        return
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    title, hints = "List files", READ
    check("list_files: tool title", got["title"] == title,
          f"(got {got['title']!r})")
    check("list_files: annotation title", got["ann_title"] == title,
          f"(got {got['ann_title']!r})")
    for field, want in hints.items():
        check(f"list_files: {field} is {want}", got[field] is want,
              f"(got {got[field]!r})")


def main():
    print("== tool titles + annotations over stdio ==")
    asyncio.run(stdio_main())
    print("== hosted-only list_files ==")
    hosted_list_files_check()

    print("== bundle gaps ==")
    mani = json.load(open(os.path.join(ROOT, "mcpb", "manifest.json")))
    check("manifest icon field", mani.get("icon") == "icon.png",
          f"(got {mani.get('icon')!r})")
    check("manifest privacy_policies",
          mani.get("privacy_policies")
          == ["https://shanstud.github.io/document-signer/privacy/"],
          f"(got {mani.get('privacy_policies')!r})")
    icon_path = os.path.join(ROOT, "mcpb", "icon.png")
    check("mcpb/icon.png exists", os.path.isfile(icon_path))
    if os.path.isfile(icon_path):
        data = open(icon_path, "rb").read()
        check("icon.png is a PNG", data[:8] == b"\x89PNG\r\n\x1a\n")
        w, h = struct.unpack(">II", data[16:24])
        check("icon.png is 512x512", (w, h) == (512, 512), f"(got {w}x{h})")
    with open(os.path.join(ROOT, "document_signer_mcp.py"), "rb") as f:
        main_src = f.read()
    with open(os.path.join(ROOT, "mcpb", "src", "server.py"), "rb") as f:
        bundle_src = f.read()
    check("mcpb/src/server.py byte-identical to document_signer_mcp.py",
          main_src == bundle_src)

    print("== version 1.3.0 ==")
    sj = json.load(open(os.path.join(ROOT, "server.json")))
    check("server.json is 1.3.0", sj["version"] == "1.3.0")
    check("server.json OCI tag is 1.3.0",
          "document-signer-mcp:1.3.0" in json.dumps(sj))
    for rel in ("pyproject.toml", "mcpb/pyproject.toml"):
        text = open(os.path.join(ROOT, rel)).read()
        check(f"{rel} is 1.3.0", 'version = "1.3.0"' in text)
    check("mcpb manifest is 1.3.0", mani["version"] == "1.3.0")

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURE(S):", *FAILURES, sep="\n  ")
        sys.exit(1)
    print("ALL ROUND-6 CHECKS PASSED")


if __name__ == "__main__":
    main()
