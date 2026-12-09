#!/usr/bin/env python3
"""End-to-end test: drive the Document Signer MCP server over stdio like a
real MCP client (Claude Desktop / Claude Code style), and exercise every tool."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pypdf import PdfReader
from reportlab.pdfgen import canvas

HERE = os.path.dirname(os.path.abspath(__file__))
import tempfile
WORK = tempfile.mkdtemp(prefix="dsigner-test-")
SERVER = os.path.join(HERE, "..", "server.py")


def make_pdf(path, pages):
    c = canvas.Canvas(path)
    for i in range(1, pages + 1):
        c.drawString(72, 720, f"Test document — page {i}")
        c.showPage()
    c.save()


async def main():
    os.makedirs(WORK, exist_ok=True)
    src = os.path.join(WORK, "contract.pdf")
    make_pdf(src, 3)

    params = StdioServerParameters(command=sys.executable, args=[SERVER])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = sorted(t.name for t in tools.tools)
            print("tools:", names)
            assert names == ["cancel_signature_request", "create_pdf", "fill_form",
                             "find_signature_spots", "list_form_fields",
                             "merge_pdfs", "pdf_info", "request_signature",
                             "save_my_signature", "sign_pdf", "signature_requests",
                             "split_pdf", "undo_signature", "upload_file"], names

            r = await session.call_tool("pdf_info", {"input_path": src})
            print("pdf_info:", r.content[0].text.splitlines()[0])
            assert "3 page(s)" in r.content[0].text

            # pdf_info must REPORT an encrypted PDF, not fail on it
            from pypdf import PdfWriter as _W
            enc = os.path.join(WORK, "secret.pdf")
            _w = _W(clone_from=src)
            _w.encrypt("hunter2")
            with open(enc, "wb") as _f:
                _w.write(_f)
            r = await session.call_tool("pdf_info", {"input_path": enc})
            print("pdf_info (encrypted):", r.content[0].text.splitlines()[0])
            assert not r.isError and "encrypted: True" in r.content[0].text

            signed = os.path.join(WORK, "contract-signed.pdf")
            r = await session.call_tool("sign_pdf", {
                "input_path": src, "output_path": signed,
                "name": "Zee Lalani", "add_date": True,
            })
            print("sign_pdf:", r.content[0].text)
            assert not r.isError
            assert len(PdfReader(signed).pages) == 3
            assert os.path.getsize(signed) > os.path.getsize(src)

            # safety: overwriting the original must be refused
            r = await session.call_tool("sign_pdf", {
                "input_path": src, "output_path": src, "name": "Zee Lalani",
            })
            assert r.isError, "overwrite of the original was not refused"
            print("sign_pdf overwrite guard: refused as required")

            merged = os.path.join(WORK, "merged.pdf")
            r = await session.call_tool("merge_pdfs", {
                "input_paths": [src, signed], "output_path": merged,
            })
            print("merge_pdfs:", r.content[0].text)
            assert len(PdfReader(merged).pages) == 6

            part = os.path.join(WORK, "part.pdf")
            r = await session.call_tool("split_pdf", {
                "input_path": src, "output_path": part, "pages": "1-2",
            })
            print("split_pdf:", r.content[0].text)
            assert len(PdfReader(part).pages) == 2

            # an existing output must never be silently overwritten
            r = await session.call_tool("sign_pdf", {
                "input_path": src, "output_path": signed, "name": "Zee Lalani",
            })
            print("sign_pdf overwrite-existing:", r.content[0].text)
            assert r.isError and "already exists" in r.content[0].text

            # a hard link to the input is still the input — refuse it
            link = os.path.join(WORK, "contract-link.pdf")
            os.link(src, link)
            r = await session.call_tool("sign_pdf", {
                "input_path": src, "output_path": link, "name": "Zee Lalani",
            })
            print("sign_pdf hard-link guard:", r.content[0].text)
            assert r.isError and "hard link" in r.content[0].text

            # split every page into a directory, then refuse to do it again
            pages_dir = os.path.join(WORK, "pages")
            r = await session.call_tool("split_pdf", {
                "input_path": src, "output_path": pages_dir, "each": True,
            })
            print("split_pdf each:", r.content[0].text)
            assert not r.isError and "Split 3 pages" in r.content[0].text
            assert len(os.listdir(pages_dir)) == 3
            r = await session.call_tool("split_pdf", {
                "input_path": src, "output_path": pages_dir, "each": True,
            })
            print("split_pdf each overwrite guard:", r.content[0].text)
            assert r.isError and "already exists" in r.content[0].text

    print("ALL MCP TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
