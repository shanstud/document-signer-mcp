#!/usr/bin/env python3
"""Document Signer MCP server — sign, merge and split PDFs as a connector.

The connector version of Document Signer (https://shanstud.github.io/document-signer/).
Every tool runs locally against files on the machine running this server —
nothing is uploaded to Document Signer or any third party.

Transports:
  stdio (default)        for Claude Desktop, Claude Code, Cursor, VS Code, Muse
  streamable HTTP        for remote connectors (e.g. ChatGPT) once hosted:
      python3 server.py --http            # path /mcp on $PORT (default 8000);
                                          # loopback-only unless MCP_HTTP_TOKEN is set

Environment:
  MCP_HTTP_TOKEN   bearer token required on every HTTP request when set;
                   without it, HTTP mode refuses to bind beyond localhost
  MCP_HTTP_HOST    bind host for HTTP mode (default 127.0.0.1, or 0.0.0.0 with a token)
  MCP_WORKDIR      if set, every tool path must resolve inside this directory

Requires: pip install -r requirements.txt
"""
import argparse
import datetime
import io
import os
import sys

from mcp.server.fastmcp import FastMCP
from mcp.types import Icon
from pypdf import PdfReader, PdfWriter

mcp = FastMCP(
    "document-signer",
    website_url="https://shanstud.github.io/document-signer/",
    icons=[
        Icon(
            src="https://shanstud.github.io/document-signer/icon-512.png",
            mimeType="image/png",
            sizes=["512x512"],
        )
    ],
)


_WORKDIR = os.environ.get("MCP_WORKDIR", "")


def _within_workdir(path: str) -> None:
    if not _WORKDIR:
        return
    root = os.path.realpath(_WORKDIR)
    if os.path.commonpath([os.path.realpath(path), root]) != root:
        raise ValueError(f"Path is outside the allowed working directory ({root}): {path}")


def _check_new_output(input_path: str, output_path: str) -> None:
    """The output must be a genuinely new file: never the input (by path or by
    hard link), and never an existing file that would be silently overwritten."""
    _within_workdir(output_path)
    if os.path.realpath(input_path) == os.path.realpath(output_path):
        raise ValueError("Output must differ from the input — the original is never overwritten.")
    if os.path.exists(output_path):
        if os.path.isfile(output_path) and os.path.samefile(input_path, output_path):
            raise ValueError("Output is the same file as the input (hard link) — "
                             "the original is never overwritten.")
        raise ValueError(f"Output file already exists and will not be overwritten: "
                         f"{output_path} — pick a new output name.")


def _check_paths(input_path: str, output_path: str) -> None:
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {input_path}")
    _within_workdir(input_path)
    _check_new_output(input_path, output_path)


def _open_reader(path: str) -> PdfReader:
    reader = PdfReader(path)
    if reader.is_encrypted:
        raise ValueError(f"{path} is password-protected — decrypt it first; encrypted PDFs are not supported.")
    return reader


@mcp.tool()
def pdf_info(input_path: str) -> str:
    """Report a PDF's page count, encryption status and page sizes.

    Use this before signing or splitting so placement and page choices are
    based on the real document."""
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {input_path}")
    reader = PdfReader(input_path)
    if reader.is_encrypted:
        return (f"{os.path.basename(input_path)}: encrypted: True — the file is "
                f"password-protected, so page details cannot be read and the other "
                f"tools cannot process it until it is decrypted.")
    lines = [f"{os.path.basename(input_path)}: {len(reader.pages)} page(s), encrypted: {reader.is_encrypted}"]
    for i, page in enumerate(reader.pages, 1):
        lines.append(f"  page {i}: {float(page.mediabox.width):.0f} x {float(page.mediabox.height):.0f} pts")
    return "\n".join(lines)


@mcp.tool()
def sign_pdf(input_path: str, output_path: str, name: str = "", signature_image: str = "",
             page: str = "last", position: str = "bottom-right", width: float = 180,
             add_date: bool = False, x: float = -1, y: float = -1) -> str:
    """Place a signature on a PDF and write the signed copy to output_path.

    IMPORTANT — before calling this tool you must have confirmed with the user:
    (1) the exact document, (2) who is signing, and (3) where the signature
    goes. Never sign on assumption. The original file is never overwritten.

    Signature source — give exactly one of:
      name:            a typed signature (the signer's name, rendered in italic)
      signature_image: path to a PNG/JPG image of a handwritten signature

    Placement:
      page:     1-based page number or "last" (default "last")
      position: bottom-right | bottom-left | top-right | top-left
      width:    signature width in PDF points (default 180)
      x, y:     explicit position in points from the bottom-left corner;
                leave at -1 to use `position`
      add_date: also stamp today's date under the signature

    This places a visual signature, like signing a printed page. It is NOT a
    certified digital signature and provides no identity verification or audit
    trail — say so if the user's situation may require one. Note: if the PDF
    already carries a certified digital signature, modifying it will
    invalidate that signature — warn the user before proceeding."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import HexColor
    from reportlab.pdfbase import pdfmetrics

    if bool(name) == bool(signature_image):
        raise ValueError("Give exactly one of `name` or `signature_image`.")
    _check_paths(input_path, output_path)
    reader = _open_reader(input_path)
    n = len(reader.pages)
    page_idx = n - 1 if page == "last" else int(page) - 1
    if not 0 <= page_idx < n:
        raise ValueError(f"Page {page} is out of range — the PDF has {n} page(s).")

    pg = reader.pages[page_idx]
    page_w, page_h = float(pg.mediabox.width), float(pg.mediabox.height)
    if pg.rotation % 180 == 90:
        # A 90/270-degree rotated page displays with width and height swapped;
        # place against the displayed size.
        page_w, page_h = page_h, page_w

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h))
    margin = 48
    w = float(width)
    if signature_image:
        from PIL import Image
        if not os.path.isfile(signature_image):
            raise ValueError(f"Signature image not found: {signature_image}")
        with Image.open(signature_image) as im:
            iw, ih = im.size
        h = w * ih / iw
    else:
        font_name, font_size = "Times-Italic", 28
        text_w = pdfmetrics.stringWidth(name, font_name, font_size)
        w = max(w, text_w + 8)
        h = font_size * 1.3

    positions = {
        "bottom-right": (page_w - margin - w, margin),
        "bottom-left": (margin, margin),
        "top-right": (page_w - margin - w, page_h - margin - h),
        "top-left": (margin, page_h - margin - h),
    }
    if position not in positions:
        raise ValueError(f"position must be one of {sorted(positions)}")
    px, py = positions[position]
    if x >= 0:
        px = float(x)
    if y >= 0:
        py = float(y)
    # Keep the signature fully on the page, whatever was requested.
    w = min(w, page_w)
    h = min(h, page_h)
    px = min(max(px, 0.0), page_w - w)
    py = min(max(py, 0.0), page_h - h)

    if signature_image:
        c.drawImage(signature_image, px, py, width=w, height=h, mask="auto", preserveAspectRatio=True)
    else:
        c.setFillColor(HexColor("#14213d"))
        c.setFont("Times-Italic", 28)
        c.drawString(px + 4, py + 8, name)
    if add_date:
        c.setFillColor(HexColor("#333333"))
        c.setFont("Helvetica", 10)
        c.drawString(px + 4, py - 14, datetime.date.today().strftime("%d %B %Y"))
    c.save()
    buf.seek(0)

    overlay = PdfReader(buf).pages[0]
    writer = PdfWriter(clone_from=input_path)
    writer.pages[page_idx].merge_page(overlay)
    with open(output_path, "wb") as f:
        writer.write(f)
    return (f"Signed page {page_idx + 1} of {n} -> {output_path} "
            f"(visual signature only — not a certified digital signature)")


@mcp.tool()
def merge_pdfs(input_paths: list[str], output_path: str) -> str:
    """Combine several PDFs into one file, in the order given."""
    if len(input_paths) < 2:
        raise ValueError("Give at least two input PDFs to merge.")
    for p in input_paths:
        _check_paths(p, output_path)
    writer = PdfWriter()
    total = 0
    for p in input_paths:
        reader = _open_reader(p)
        for page in reader.pages:
            writer.add_page(page)
            total += 1
    with open(output_path, "wb") as f:
        writer.write(f)
    return f"Merged {len(input_paths)} PDFs ({total} pages) -> {output_path}"


@mcp.tool()
def split_pdf(input_path: str, output_path: str, pages: str = "", each: bool = False) -> str:
    """Extract pages from a PDF.

    pages: ranges like "1-3,5" (1-based). Or set each=True to save every page
    as its own PDF — then output_path is a directory."""
    if each:
        if not os.path.isfile(input_path):
            raise ValueError(f"Input file not found: {input_path}")
        _within_workdir(input_path)
        _within_workdir(output_path)
    else:
        _check_paths(input_path, output_path)
    reader = _open_reader(input_path)
    total = len(reader.pages)
    if each:
        base = os.path.splitext(os.path.basename(input_path))[0]
        targets = [os.path.join(output_path, f"{base}-page-{i}.pdf")
                   for i in range(1, total + 1)]
        for target in targets:
            _check_new_output(input_path, target)
        os.makedirs(output_path, exist_ok=True)
        for target, page in zip(targets, reader.pages):
            w = PdfWriter()
            w.add_page(page)
            with open(target, "wb") as f:
                w.write(f)
        return f"Split {total} pages -> {output_path}/"
    if not pages:
        raise ValueError('Give pages like "1-3,5", or set each=True.')
    idx = []
    for part in pages.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            idx.extend(range(int(a), int(b) + 1))
        else:
            idx.append(int(part))
    bad = [p for p in idx if not 1 <= p <= total]
    if bad:
        raise ValueError(f"Page(s) out of range: {bad} — the PDF has {total} page(s).")
    writer = PdfWriter()
    for p in idx:
        writer.add_page(reader.pages[p - 1])
    with open(output_path, "wb") as f:
        writer.write(f)
    return f"Extracted pages {pages} -> {output_path}"


def main():
    ap = argparse.ArgumentParser(description="Document Signer MCP server")
    ap.add_argument("--http", action="store_true",
                    help="serve over streamable HTTP (for remote connectors) instead of stdio")
    args = ap.parse_args()
    if args.http:
        port = int(os.environ.get("PORT", "8000"))
        token = os.environ.get("MCP_HTTP_TOKEN", "")
        host = os.environ.get("MCP_HTTP_HOST", "")
        if token:
            host = host or "0.0.0.0"
            import uvicorn
            from starlette.middleware.base import BaseHTTPMiddleware
            from starlette.responses import JSONResponse

            class _Auth(BaseHTTPMiddleware):
                async def dispatch(self, request, call_next):
                    if request.headers.get("authorization") != f"Bearer {token}":
                        return JSONResponse({"error": "unauthorized"}, status_code=401)
                    return await call_next(request)

            app = mcp.streamable_http_app()
            app.add_middleware(_Auth)
            uvicorn.run(app, host=host, port=port)
        else:
            host = host or "127.0.0.1"
            if host not in ("127.0.0.1", "localhost", "::1"):
                raise SystemExit(
                    f"Refusing to bind {host} without MCP_HTTP_TOKEN — set a token "
                    "before exposing this server beyond this machine.")
            print("HTTP mode without MCP_HTTP_TOKEN — bound to this machine only "
                  "(loopback). Set MCP_HTTP_TOKEN to expose it.", file=sys.stderr)
            mcp.settings.host = host
            mcp.settings.port = port
            mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
