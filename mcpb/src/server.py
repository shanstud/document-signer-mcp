#!/usr/bin/env python3
"""Document Signer MCP server — sign, fill forms, merge and split PDFs as a connector.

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
  MCP_PUBLIC_BASE_URL  if set, sign/merge/split results also carry a public
                   download URL ({base}/d/<uuid>/<filename>) for the finished
                   file; hosted_server.py serves those and expires the copies
                   after 1 hour, alongside portal uploads

Requires: pip install -r requirements.txt
"""
import argparse
import datetime
import io
import math
import os
import shutil
import sys
import uuid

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


def _char_width(ch: str, font_dict, font_size: float) -> float:
    """Width of one character in unscaled text units (before the text
    matrix's own scale): font /Widths first, reportlab metrics for the
    standard fonts second, a half-em guess last."""
    try:
        widths = font_dict["/Widths"]
        first = int(font_dict["/FirstChar"])
        idx = ord(ch) - first
        if 0 <= idx < len(widths):
            return float(widths[idx]) / 1000.0 * font_size
    except Exception:
        pass
    try:
        from reportlab.pdfbase import pdfmetrics
        base = str(font_dict.get("/BaseFont", "")).lstrip("/")
        if "+" in base:  # subset prefix, e.g. ABCDEF+Helvetica-Bold
            base = base.split("+", 1)[1]
        if base in pdfmetrics.getRegisteredFontNames() or base in (
                "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique",
                "Times-Roman", "Times-Bold", "Times-Italic", "Times-BoldItalic",
                "Courier", "Courier-Bold", "Courier-Oblique", "Courier-BoldOblique"):
            return pdfmetrics.stringWidth(ch, base, font_size)
    except Exception:
        pass
    return font_size * 0.5


def _find_anchor_matches(page, anchor: str):
    """Locate every occurrence of `anchor` text on a PDF page using pypdf
    text extraction with positions. Returns a list of matches in reading
    order (top line first, left to right within a line). Each match is a
    dict: end_x / baseline_y in page user-space points (the point
    immediately after the anchor text, on its baseline) and line, the full
    text of the line the match sits on. Empty list when the anchor does
    not appear on the page."""
    segments = []

    def visitor(text, cm, tm, font_dict, font_size):
        if not text:
            return
        # Combine the text matrix with the current transformation matrix.
        a = tm[0] * cm[0] + tm[1] * cm[2]
        b = tm[0] * cm[1] + tm[1] * cm[3]
        e = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        f = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        xscale = math.hypot(a, b) or 1.0
        segments.append({"text": text, "x": e, "y": f, "xscale": xscale,
                         "font_dict": font_dict, "font_size": font_size})

    page.extract_text(visitor_text=visitor)
    if not segments:
        return []

    # Group segments into lines by baseline y, then order each line by x.
    segments.sort(key=lambda s: (-s["y"], s["x"]))
    lines = []
    for seg in segments:
        if lines and abs(seg["y"] - lines[-1][0]["y"]) <= 2.0:
            lines[-1].append(seg)
        else:
            lines.append([seg])

    matches = []
    for line in lines:
        line.sort(key=lambda s: s["x"])
        chars = []  # (char, x_start, x_end)
        for seg in line:
            x = seg["x"]
            for ch in seg["text"]:
                w = _char_width(ch, seg["font_dict"], seg["font_size"]) * seg["xscale"]
                chars.append((ch, x, x + w))
                x += w
        text = "".join(c[0] for c in chars)
        for haystack, needle in ((text, anchor), (text.lower(), anchor.lower())):
            found = []
            start = 0
            while True:
                idx = haystack.find(needle, start)
                if idx < 0:
                    break
                end = idx + len(needle) - 1
                found.append({"end_x": chars[end][2],
                              "baseline_y": line[0]["y"],
                              "line": text.strip()})
                start = idx + 1
            if found:
                matches.extend(found)
                break
    return matches


def _find_anchor(page, anchor: str):
    """First anchor match only, as (end_x, baseline_y) — see
    _find_anchor_matches for the all-matches version."""
    found = _find_anchor_matches(page, anchor)
    if not found:
        return None
    return found[0]["end_x"], found[0]["baseline_y"]


def _public_download_url(output_path: str):
    """When MCP_PUBLIC_BASE_URL is set (hosted mode), copy the output into
    <workdir>/d/<uuid>/ and return its public download URL, so a chat client
    can hand the finished file back to the user. The portal's sweep expires
    these copies on the same 1-hour retention as uploads. Returns None when
    no public base URL is configured (local/stdio mode)."""
    base = os.environ.get("MCP_PUBLIC_BASE_URL", "").rstrip("/")
    if not base:
        return None
    try:
        src = os.path.realpath(output_path)
        root = os.path.realpath(_WORKDIR) if _WORKDIR else os.path.dirname(src)
        uid = uuid.uuid4().hex
        dest_dir = os.path.join(root, "d", uid)
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src, os.path.join(dest_dir, os.path.basename(src)))
        return f"{base}/d/{uid}/{os.path.basename(src)}"
    except OSError:
        return None


def _with_download(result: str, output_paths) -> str:
    if isinstance(output_paths, str):
        output_paths = [output_paths]
    urls = [u for u in (_public_download_url(p) for p in output_paths) if u]
    if not urls:
        return result
    if len(urls) == 1:
        return result + f"\nDownload the finished file here: {urls[0]}"
    listing = "\n".join(f"  {u}" for u in urls)
    return result + f"\nDownload the finished files here:\n{listing}"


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


def _sig_geometry(name: str, signature_image: str, width: float, anchor_mode: bool):
    """(w, h) in points of the signature stamp. Anchor mode caps the width
    at 180 pts and sizes a typed name to its rendered text; corner mode
    honours `width` (widening for a long typed name if needed)."""
    from reportlab.pdfbase import pdfmetrics

    w = float(width)
    if anchor_mode:
        w = min(w, 180.0)
    if signature_image:
        from PIL import Image
        if not os.path.isfile(signature_image):
            raise ValueError(f"Signature image not found: {signature_image}")
        with Image.open(signature_image) as im:
            iw, ih = im.size
        return w, w * ih / iw
    font_size = 28
    text_w = pdfmetrics.stringWidth(name, "Times-Italic", font_size)
    w = text_w + 8 if anchor_mode else max(w, text_w + 8)
    return w, font_size * 1.3


def _overlay_page(page_w: float, page_h: float, name: str, signature_image: str,
                  px: float, py: float, w: float, h: float, add_date: bool):
    """A one-page PDF holding just the signature stamp at (px, py)."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import HexColor

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h))
    if signature_image:
        c.drawImage(signature_image, px, py, width=w, height=h, mask="auto",
                    preserveAspectRatio=True)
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
    return PdfReader(buf).pages[0]


@mcp.tool()
def sign_pdf(input_path: str, output_path: str = "", name: str = "", signature_image: str = "",
             page: str = "last", position: str = "bottom-right", width: float = 180,
             add_date: bool = False, x: float = -1, y: float = -1, anchor: str = "",
             anchor_index: int = 0, offset_x: float = 0, offset_y: float = 0,
             dry_run: bool = False, placements: str = "") -> str:
    """Place a signature on a PDF and write the signed copy to output_path.

    IMPORTANT — before calling this tool you must have confirmed with the user:
    (1) the exact document, (2) who is signing, and (3) where the signature
    goes. Never sign on assumption. The original file is never overwritten.

    Signature source — give exactly one of:
      name:            a typed signature (the signer's name, rendered in italic)
      signature_image: path to a PNG/JPG image of a handwritten signature

    Placement:
      anchor:   PREFERRED when the page has a signature label. Give the label
                text exactly as printed on the page, e.g. anchor="Signature:" —
                the signature is placed immediately to the right of that text,
                on the same line, sized to fit beside it (width capped at
                180 pts). If the anchor text is not found on the chosen page
                the tool errors and signs nothing, so a signature is never
                silently misplaced. When anchor is given it wins over
                `position` (explicit x/y still override).
      anchor_index: when the anchor text appears MORE THAN ONCE on the page,
                the tool refuses to guess and errors, listing every match.
                Pass anchor_index (1-based, in reading order) to choose which
                occurrence to sign beside.
      offset_x / offset_y: fine adjustment in points applied to an anchor
                placement (positive x moves right, positive y moves up).
      page:     1-based page number or "last" (default "last")
      position: bottom-right | bottom-left | top-right | top-left
      width:    signature width in PDF points (default 180)
      x, y:     explicit position in points from the bottom-left corner;
                leave at -1 to use `position`
      add_date: also stamp today's date under the signature
      dry_run:  when true, write NOTHING — return a report of where the
                signature would go (anchor matches with page, coordinates,
                occurrence count and page size) so placement can be checked
                before anything is signed. output_path may be left empty.
      placements: optional JSON list for signing several places in ONE call,
                e.g. [{"page": 1, "anchor": "Signature:", "anchor_index": 1},
                {"page": 2, "anchor": "Signature:", "anchor_index": 1}].
                Each item takes page / anchor / anchor_index / offset_x /
                offset_y; the same name or signature_image is used for all.
                The ambiguity rule applies per item. When placements is
                given, the single-placement parameters are ignored.

    This places a visual signature, like signing a printed page. It is NOT a
    certified digital signature and provides no identity verification or audit
    trail — say so if the user's situation may require one. Note: if the PDF
    already carries a certified digital signature, modifying it will
    invalidate that signature — warn the user before proceeding."""
    import json as _json

    if bool(name) == bool(signature_image):
        raise ValueError("Give exactly one of `name` or `signature_image`.")
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {input_path}")
    _within_workdir(input_path)
    reader = _open_reader(input_path)
    n = len(reader.pages)

    # ---- Build the job list: one job per signature to place ----
    jobs = []
    if placements:
        try:
            items = _json.loads(placements)
        except Exception:
            raise ValueError('placements must be a JSON list like '
                             '[{"page": 1, "anchor": "Signature:", "anchor_index": 1}]')
        if not isinstance(items, list) or not items:
            raise ValueError("placements must be a non-empty JSON list.")
        for i, it in enumerate(items, 1):
            if not isinstance(it, dict) or not it.get("anchor"):
                raise ValueError(f'placements item {i} must be an object with an '
                                 f'"anchor" — placements are anchor-based.')
            p = it.get("page", "last")
            pidx = n - 1 if p == "last" else int(p) - 1
            if not 0 <= pidx < n:
                raise ValueError(f"placements item {i}: page {p} is out of range — "
                                 f"the PDF has {n} page(s).")
            jobs.append({"page_idx": pidx, "anchor": str(it["anchor"]),
                         "anchor_index": int(it.get("anchor_index", 0) or 0),
                         "offset_x": float(it.get("offset_x", 0) or 0),
                         "offset_y": float(it.get("offset_y", 0) or 0),
                         "corner": False})
    else:
        page_idx = n - 1 if page == "last" else int(page) - 1
        if not 0 <= page_idx < n:
            raise ValueError(f"Page {page} is out of range — the PDF has {n} page(s).")
        jobs.append({"page_idx": page_idx, "anchor": anchor,
                     "anchor_index": int(anchor_index or 0),
                     "offset_x": float(offset_x or 0), "offset_y": float(offset_y or 0),
                     "corner": not anchor})

    # ---- Resolve every job to a concrete stamp position ----
    for job in jobs:
        pg = reader.pages[job["page_idx"]]
        raw_w, raw_h = float(pg.mediabox.width), float(pg.mediabox.height)
        if job["corner"]:
            page_w, page_h = raw_w, raw_h
            if pg.rotation % 180 == 90:
                # A 90/270-degree rotated page displays with width and height
                # swapped; place against the displayed size.
                page_w, page_h = page_h, page_w
            w, h = _sig_geometry(name, signature_image, width, False)
            margin = 48
            positions = {
                "bottom-right": (page_w - margin - w, margin),
                "bottom-left": (margin, margin),
                "top-right": (page_w - margin - w, page_h - margin - h),
                "top-left": (margin, page_h - margin - h),
            }
            if position not in positions:
                raise ValueError(f"position must be one of {sorted(positions)}")
            px, py = positions[position]
        else:
            # Anchor coordinates are in the page's own (unrotated) user
            # space, so the overlay is built at the true mediabox size.
            page_w, page_h = raw_w, raw_h
            matches = _find_anchor_matches(pg, job["anchor"])
            job["matches"] = matches
            if not matches:
                raise ValueError(
                    f'Anchor text "{job["anchor"]}" was not found on page '
                    f'{job["page_idx"] + 1} — nothing was signed. Check the exact '
                    f"wording on the page (use pdf_info / read the page text), or "
                    f"place by position or x/y instead.")
            if len(matches) > 1 and not job["anchor_index"] and not dry_run:
                listing = "\n".join(
                    f'  #{i}: page {job["page_idx"] + 1}, anchor ends at '
                    f'x={m["end_x"]:.0f}, baseline y={m["baseline_y"]:.0f} — '
                    f'line: "{m["line"][:80]}"'
                    for i, m in enumerate(matches, 1))
                raise ValueError(
                    f'Anchor text "{job["anchor"]}" matches {len(matches)} times on '
                    f'page {job["page_idx"] + 1} — refusing to guess which one to '
                    f'sign beside. Matches:\n{listing}\nRe-run with anchor_index '
                    f'(1-{len(matches)}) to choose one, or dry_run=true to inspect.')
            if job["anchor_index"] and not 1 <= job["anchor_index"] <= len(matches):
                raise ValueError(
                    f'anchor_index={job["anchor_index"]} is out of range — '
                    f'"{job["anchor"]}" matches {len(matches)} time(s) on page '
                    f'{job["page_idx"] + 1}.')
            chosen = matches[(job["anchor_index"] or 1) - 1]
            job["chosen_no"] = (job["anchor_index"] or 1)
            w, h = _sig_geometry(name, signature_image, width, True)
            if signature_image:
                # Ink sits on the anchor's line: just right of the label, with
                # the image's lower portion crossing the baseline like real ink.
                px = chosen["end_x"] + 6
                py = chosen["baseline_y"] - h * 0.18
            else:
                px = chosen["end_x"] + 2
                py = chosen["baseline_y"] - 8  # drawString baseline (py + 8) = anchor baseline
            px += job["offset_x"]
            py += job["offset_y"]
        if x >= 0:
            px = float(x)
        if y >= 0:
            py = float(y)
        # Keep the signature fully on the page, whatever was requested.
        w = min(w, page_w)
        h = min(h, page_h)
        px = min(max(px, 0.0), page_w - w)
        py = min(max(py, 0.0), page_h - h)
        job.update(px=px, py=py, w=w, h=h, page_w=page_w, page_h=page_h)

    if dry_run:
        src_desc = (f"signature image {os.path.basename(signature_image)}"
                    if signature_image else f'typed name "{name}"')
        lines = [f"Dry run for {os.path.basename(input_path)} — nothing was signed "
                 f"and no file was written.",
                 f"Document: {n} page(s). Signature source: {src_desc}."]
        for job in jobs:
            lines.append(f"Page {job['page_idx'] + 1} "
                         f"({job['page_w']:.0f} x {job['page_h']:.0f} pts):")
            if job["corner"]:
                lines.append(f"  corner placement ({position}) -> signature origin "
                             f"x={job['px']:.0f}, y={job['py']:.0f}, size "
                             f"{job['w']:.0f} x {job['h']:.0f} pts")
            else:
                matches = job["matches"]
                lines.append(f'  anchor "{job["anchor"]}": {len(matches)} match(es)')
                for i, m in enumerate(matches, 1):
                    lines.append(f"    #{i}: anchor ends at x={m['end_x']:.0f}, "
                                 f"baseline y={m['baseline_y']:.0f} — "
                                 f"line: \"{m['line'][:80]}\"")
                if len(matches) > 1 and not job["anchor_index"]:
                    lines.append("  AMBIGUOUS — pass anchor_index to choose one; a "
                                 "real (non-dry) run would refuse to guess.")
                else:
                    lines.append(f"  chosen #{job['chosen_no']} -> signature origin "
                                 f"x={job['px']:.0f}, y={job['py']:.0f}, size "
                                 f"{job['w']:.0f} x {job['h']:.0f} pts (offsets "
                                 f"{job['offset_x']:+.0f}/{job['offset_y']:+.0f} applied)")
        return "\n".join(lines)

    if not output_path:
        raise ValueError("output_path is required (unless dry_run=true).")
    _check_new_output(input_path, output_path)

    writer = PdfWriter(clone_from=input_path)
    for job in jobs:
        overlay = _overlay_page(job["page_w"], job["page_h"], name, signature_image,
                                job["px"], job["py"], job["w"], job["h"], add_date)
        writer.pages[job["page_idx"]].merge_page(overlay)
    with open(output_path, "wb") as f:
        writer.write(f)

    if placements:
        parts = [f"Signed {len(jobs)} placement(s) in {os.path.basename(input_path)} "
                 f"-> {output_path} (visual signature only — not a certified "
                 f"digital signature)"]
        for job in jobs:
            parts.append(f'  page {job["page_idx"] + 1}: beside "{job["anchor"]}" '
                         f'(occurrence {job["chosen_no"]} of {len(job["matches"])}) '
                         f'at x={job["px"]:.0f}, y={job["py"]:.0f}')
        return _with_download("\n".join(parts), output_path)
    job = jobs[0]
    msg = (f"Signed page {job['page_idx'] + 1} of {n} -> {output_path} "
           f"(visual signature only — not a certified digital signature)")
    if job["anchor"]:
        msg += (f' — placed beside "{job["anchor"]}" (occurrence {job["chosen_no"]} '
                f'of {len(job["matches"])}) at x={job["px"]:.0f}, y={job["py"]:.0f}')
    return _with_download(msg, output_path)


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
    return _with_download(
        f"Merged {len(input_paths)} PDFs ({total} pages) -> {output_path}", output_path)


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
        return _with_download(f"Split {total} pages -> {output_path}/", targets)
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
    return _with_download(f"Extracted pages {pages} -> {output_path}", output_path)


def _field_type_name(field) -> str:
    """Friendly name for an AcroForm field's /FT type."""
    ft = str(field.get("/FT", ""))
    if ft == "/Tx":
        return "text"
    if ft == "/Ch":
        return "choice (dropdown/list)"
    if ft == "/Sig":
        return "signature"
    if ft == "/Btn":
        ff = int(field.get("/Ff", 0) or 0)
        if ff & 65536:  # Pushbutton bit
            return "push button"
        if ff & 32768:  # Radio bit
            return "radio button"
        return "checkbox"
    return ft.lstrip("/") or "unknown"


def _field_value_str(value) -> str:
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def _checkbox_on_state(reader: PdfReader, field_name: str) -> str:
    """The 'on' appearance state of a checkbox/radio field (usually "/Yes"),
    read from its widget annotations; "/Yes" when it can't be determined."""
    try:
        for page in reader.pages:
            for ref in page.get("/Annots", []) or []:
                widget = ref.get_object()
                node, name = widget, None
                while node is not None:
                    if node.get("/T"):
                        name = str(node["/T"])
                        break
                    node = node.get("/Parent")
                if name != field_name:
                    continue
                normal = (widget.get("/AP") or {}).get("/N")
                if normal is not None and hasattr(normal, "keys"):
                    on = [str(k) for k in normal.keys() if str(k) != "/Off"]
                    if on:
                        return on[0]
    except Exception:
        pass
    return "/Yes"


@mcp.tool()
def list_form_fields(pdf_path: str) -> str:
    """List the fillable form fields (standard AcroForm) in a PDF: each
    field's name, type (text / checkbox / radio button / choice) and current
    value. Use this before fill_form so field names are exact. A PDF with no
    AcroForm fields — a flat document or a scan — is reported as such; those
    cannot be filled by fill_form (sign_pdf can still stamp on them)."""
    if not os.path.isfile(pdf_path):
        raise ValueError(f"Input file not found: {pdf_path}")
    _within_workdir(pdf_path)
    reader = _open_reader(pdf_path)
    fields = reader.get_fields() or {}
    base = os.path.basename(pdf_path)
    if not fields:
        return (f"{base}: no fillable form fields found — this PDF has no "
                f"standard AcroForm fields (it may be a flat document or a "
                f"scanned image), so fill_form cannot fill it.")
    lines = [f"{base}: {len(fields)} form field(s)"]
    for fname, field in fields.items():
        lines.append(f"  {fname}: {_field_type_name(field)}, current value: "
                     f"{_field_value_str(field.get('/V'))}")
    return "\n".join(lines)


@mcp.tool()
def fill_form(pdf_path: str, fields_json: str, output_path: str = "") -> str:
    """Fill a PDF's form fields (standard AcroForm) and write the filled copy.

    fields_json: a JSON object mapping field names to values, e.g.
      {"Full name": "Alex Example", "Address": "1 Main St", "Agree": true}
    Text fields take strings; checkbox fields take true/false (or their
    on-state name as a string, e.g. "/Yes"); choice fields take the option
    string. Run list_form_fields first — an unknown field name is an error
    that lists the real fields, and nothing is written.

    output_path: where to write the filled PDF. Defaults to the input name
    with "-filled" added, next to the input. The original is never
    overwritten, and an existing output file is never overwritten either."""
    import json as _json

    try:
        values = _json.loads(fields_json)
    except Exception:
        raise ValueError('fields_json must be a JSON object like '
                         '{"Full name": "Alex Example", "Agree": true}')
    if not isinstance(values, dict) or not values:
        raise ValueError("fields_json must be a non-empty JSON object of "
                         "field name -> value.")
    if not os.path.isfile(pdf_path):
        raise ValueError(f"Input file not found: {pdf_path}")
    _within_workdir(pdf_path)
    reader = _open_reader(pdf_path)
    fields = reader.get_fields() or {}
    if not fields:
        raise ValueError(f"{os.path.basename(pdf_path)} has no fillable form "
                         f"fields — nothing to fill.")
    unknown = [k for k in values if k not in fields]
    if unknown:
        raise ValueError(f"Unknown field name(s): {', '.join(map(str, unknown))}. "
                         f"This PDF's fields are: {', '.join(sorted(fields))}. "
                         f"Nothing was written.")
    if not output_path:
        root, ext = os.path.splitext(pdf_path)
        output_path = root + "-filled" + (ext or ".pdf")
    _check_new_output(pdf_path, output_path)

    converted = {}
    for key, val in values.items():
        if isinstance(val, bool):
            if str(fields[key].get("/FT", "")) == "/Btn":
                converted[key] = _checkbox_on_state(reader, key) if val else "/Off"
            else:
                converted[key] = "true" if val else "false"
        else:
            converted[key] = str(val)

    writer = PdfWriter(clone_from=pdf_path)
    for page in writer.pages:
        writer.update_page_form_field_values(page, converted)
    writer.set_need_appearances_writer(True)
    with open(output_path, "wb") as f:
        writer.write(f)
    summary = ", ".join(f"{k} = {values[k]!r}" for k in values)
    return _with_download(
        f"Filled {len(converted)} field(s) in {os.path.basename(pdf_path)} "
        f"-> {output_path} ({summary})", output_path)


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
