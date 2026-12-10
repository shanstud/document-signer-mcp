#!/usr/bin/env python3
"""Round-5 tests: the anchor long-name fit (shrink-or-fail, never
overprint), date_anchor + tz, the preview image, find_signature_spots,
initials, the signing-summary page, honest download copy, the homepage
layout changes, and the 1.2.0 version bump (version assertions updated to 1.2.1 in round 5b).

Direct function calls against document_signer_mcp (round-2 style), pixel
checks rendered with PyMuPDF, plus one stdio pass to prove the preview
image crosses the wire as MCP image content.
Run:  .venv/bin/python tests/test_round5.py
"""
import asyncio
import datetime
import hashlib
import io
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import document_signer_mcp as dsm
from pypdf import PdfReader
from reportlab.pdfgen import canvas

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="dsigner-r5-")
FAILURES = []
SAMPLE = os.path.join(ROOT, "demo-files", "sample-contract.pdf")
SITE = os.path.normpath(os.path.join(ROOT, "..", "document-signer-work"))

LONG_NAME = "Maximilian Featherstonehaugh-Worthington"


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def expect_error(label, fn, *needles):
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - we assert on the message
        msg = str(e)
        ok = all(n in msg for n in needles)
        check(label, ok, "" if ok else f"(message was: {msg[:300]})")
        return msg
    check(label, False, "(no error raised)")
    return ""


def text_of(res):
    return res[0] if isinstance(res, list) else res


# ------------------------------------------------------------ pixel helpers
def render_page(pdf_path, page_idx=0, dpi=150):
    import pymupdf
    from PIL import Image
    doc = pymupdf.open(pdf_path)
    pix = doc[page_idx].get_pixmap(dpi=dpi)
    img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
    doc.close()
    return img


def navy_count(img, page_h, x0, x1, y_base, dpi=150, up=44, down=12):
    """Navy (signature-coloured) pixels in the band around a PDF baseline,
    between x0 and x1 PDF points. The documents' own text is black, so
    navy means signature ink."""
    scale = dpi / 72.0
    row = int((page_h - y_base) * scale)
    n = 0
    for yy in range(max(0, row - up), min(img.height, row + down)):
        for xx in range(int(x0 * scale), min(img.width, int(x1 * scale))):
            r, g, b = img.getpixel((xx, yy))
            if b > r + 25 and b > 60 and r < 90:
                n += 1
    return n


def navy_in_box(img, page_w, page_h, x0, x1, y0, y1, dpi=150):
    """Navy pixels inside a PDF-space box (x0..x1, y0..y1 from bottom-left)."""
    scale = dpi / 72.0
    n = 0
    for yy in range(int((page_h - y1) * scale), int((page_h - y0) * scale)):
        for xx in range(int(x0 * scale), int(x1 * scale)):
            r, g, b = img.getpixel((xx, yy))
            if b > r + 25 and b > 60 and r < 90:
                n += 1
    return n


# ---------------------------------------------------------------- fixtures
def make_pdf(path, pages_lines, pagesize=(612, 792)):
    c = canvas.Canvas(path, pagesize=pagesize)
    for lines in pages_lines:
        c.setFont("Helvetica", 12)
        for text, x, y in lines:
            c.drawString(x, y, text)
        c.showPage()
    c.save()


open_line = os.path.join(WORK, "open-line.pdf")
make_pdf(open_line, [[("Signature: ______________________________", 72, 600)]])

two_dates = os.path.join(WORK, "two-dates.pdf")
make_pdf(two_dates, [[("Signature: ____________________", 72, 600),
                      ("Date: ______________", 72, 520),
                      ("Date: ______________", 72, 440)]])

multi_label = os.path.join(WORK, "multi-label.pdf")
make_pdf(multi_label, [
    [("Sign here: ____________________", 72, 640),
     ("Initials: __________", 72, 560)],
    [("Name: ____________________", 72, 640),
     ("Signature: ____________________", 72, 560),
     ("Date: __________", 72, 480)],
])

blank = os.path.join(WORK, "blank.pdf")
make_pdf(blank, [[("A perfectly ordinary paragraph.", 72, 640)]])

three_pages = os.path.join(WORK, "three-pages.pdf")
make_pdf(three_pages, [[("Page one body text.", 72, 640)],
                       [("Page two body text.", 72, 640)],
                       [("Page three body text.", 72, 640)]])

SAMPLE_H = 841.89
SAMPLE_LINE_Y = 456.0  # the sample contract's Signature:/Date: baseline

# ============================================================ 1. anchor fit
print("== anchor fit: long names shrink or fail, never overprint ==")
out = os.path.join(WORK, "long-refused.pdf")
expect_error(
    "long name beside 'Signature:' (Date: follows) fails cleanly",
    lambda: dsm.sign_pdf(SAMPLE, out, name=LONG_NAME, anchor="Signature:"),
    "does not fit", "Nothing was signed")
check("long-name refusal wrote no file", not os.path.exists(out))

out = os.path.join(WORK, "panel.pdf")
res = dsm.sign_pdf(SAMPLE, out, name="Panel Reviewer", anchor="Signature:")
check("Panel Reviewer signs beside the label", os.path.isfile(out))
img = render_page(out)
check("Panel Reviewer ink beside the label",
      navy_count(img, SAMPLE_H, 124, 320, SAMPLE_LINE_Y) > 200)
check("Panel Reviewer ink does NOT reach the Date: field",
      navy_count(img, SAMPLE_H, 325, 595, SAMPLE_LINE_Y) == 0)

rep = dsm.sign_pdf(SAMPLE, "", name="Panel Reviewer", anchor="Signature:",
                   dry_run=True)
m = re.search(r"chosen #1 -> signature origin .*size (\d+) x", rep)
check("dry_run reports the fitted box width", m is not None)
check("fitted width respects the 180 pt cap",
      m is not None and int(m.group(1)) <= 180, f"(box={m.group(1) if m else '?'})")
mf = re.search(r"typed font ([\d.]+) pt", rep)
check("dry_run reports a shrunk font for Panel Reviewer",
      mf is not None and float(mf.group(1)) < 36, f"(font={mf.group(1) if mf else '?'})")

rep = dsm.sign_pdf(SAMPLE, "", name="Alex Example", anchor="Signature:",
                   dry_run=True)
mf = re.search(r"typed font ([\d.]+) pt", rep)
check("a normal name is unchanged (full-size font)",
      mf is not None and float(mf.group(1)) == 36.0)

out = os.path.join(WORK, "open-shrunk.pdf")
res = dsm.sign_pdf(open_line, out, name="Alexandria Featherstone",
                   anchor="Signature:")
check("long-ish name on an open line signs (shrunk)", os.path.isfile(out))
rep = dsm.sign_pdf(open_line, "", name="Alexandria Featherstone",
                   anchor="Signature:", dry_run=True)
m = re.search(r"size (\d+) x", rep)
check("open-line fitted width also respects the 180 pt cap",
      m is not None and int(m.group(1)) <= 180)

out = os.path.join(WORK, "corner-long.pdf")
res = dsm.sign_pdf(open_line, out, name=LONG_NAME)  # corner mode
check("the long name still signs in corner mode (shrunk to the page)",
      os.path.isfile(out))
img = render_page(out)
check("corner-mode long name leaves ink on the page",
      navy_in_box(img, 612, 792, 300, 564, 30, 110) > 100)

out = os.path.join(WORK, "xy-refused.pdf")
expect_error(
    "x/y mode: long name at x=500 on a 612-wide page fails cleanly",
    lambda: dsm.sign_pdf(open_line, out, name=LONG_NAME, x=500, y=400),
    "does not fit")
check("x/y refusal wrote no file", not os.path.exists(out))

# ====================================================== 2. date_anchor + tz
print("== date_anchor + tz ==")
instant = datetime.datetime(2026, 12, 7, 4, 30,
                            tzinfo=datetime.timezone.utc)
check("tz conversion: 04:30Z is still 6 Dec in New York",
      dsm._date_in_tz("America/New_York", instant) == datetime.date(2026, 12, 6))
check("tz conversion: 04:30Z is 7 Dec in UTC",
      dsm._date_in_tz("UTC", instant) == datetime.date(2026, 12, 7))
check("tz conversion: 18:30Z is 8 Dec in Kathmandu (+5:45)",
      dsm._date_in_tz("Asia/Kathmandu",
                      datetime.datetime(2026, 12, 7, 18, 30,
                                        tzinfo=datetime.timezone.utc))
      == datetime.date(2026, 12, 8))
expect_error("an unknown timezone name errors clearly",
             lambda: dsm._tzinfo("Mars/Olympus"), "Unknown timezone")

out = os.path.join(WORK, "dated.pdf")
res = dsm.sign_pdf(SAMPLE, out, name="Alex Example", anchor="Signature:",
                   date_anchor="Date:", tz="America/New_York")
txt = text_of(res)
day = dsm._date_in_tz("America/New_York")
labels = [day.strftime(fmt) for fmt in ("%d %B %Y", "%d %b %Y")]
expected = next((label for label in labels if f"{label} (timezone America/New_York)" in txt), "")
check("result states the date and the timezone", bool(expected), f"(text: {txt[:200]})")
check("result says the date went beside the label",
      'Date stamped beside "Date:"' in txt)
import pymupdf
doc = pymupdf.open(out)
page_text = doc[0].get_text()
check("the stamped date is on the page", bool(expected) and expected in page_text)
rects = doc[0].search_for(expected) if expected else []
check("the date sits beside 'Date:' (right of the label, same line)",
      len(rects) == 1 and rects[0].x0 > 353 and abs(rects[0].y0 - 380) < 30,
      f"(rects: {rects})")
doc.close()

expect_error(
    "date_anchor with two matches refuses to guess",
    lambda: dsm.sign_pdf(two_dates, os.path.join(WORK, "td.pdf"),
                         name="Alex Example", anchor="Signature:",
                         date_anchor="Date:"),
    "refusing to guess", "date_anchor_index")
out = os.path.join(WORK, "td2.pdf")
res = dsm.sign_pdf(two_dates, out, name="Alex Example", anchor="Signature:",
                   date_anchor="Date:", date_anchor_index=2)
check("date_anchor_index=2 signs", os.path.isfile(out))
expect_error(
    "a missing date label errors cleanly",
    lambda: dsm.sign_pdf(open_line, os.path.join(WORK, "md.pdf"),
                         name="Alex Example", anchor="Signature:",
                         date_anchor="Date:"),
    'Date label "Date:" was not found')

out = os.path.join(WORK, "under-date.pdf")
res = dsm.sign_pdf(open_line, out, name="Alex Example", anchor="Signature:",
                   add_date=True, tz="UTC")
txt = text_of(res)
expected_utc = dsm._date_in_tz("UTC").strftime("%d %B %Y")
check("under-signature date also states date + timezone",
      f"Date stamped under the signature: {expected_utc} (timezone UTC)" in txt)

# ========================================================= 3. preview image
print("== preview image ==")
out = os.path.join(WORK, "preview.pdf")
res = dsm.sign_pdf(SAMPLE, out, name="Alex Example", anchor="Signature:")
check("sign_pdf returns [text, Image] when a renderer is available",
      isinstance(res, list) and len(res) == 2)
if isinstance(res, list) and len(res) == 2:
    from mcp.server.fastmcp import Image as McpImage
    check("second element is an MCP Image", isinstance(res[1], McpImage))
    data = res[1].data
    check("preview is a PNG", data[:8] == b"\x89PNG\r\n\x1a\n")
    from PIL import Image as PilImage
    pimg = PilImage.open(io.BytesIO(data))
    check("preview dimensions are plausible (A4 at ~150 DPI)",
          abs(pimg.width - 1240) <= 4 and abs(pimg.height - 1754) <= 4,
          f"({pimg.width}x{pimg.height})")
    unsigned = render_page(SAMPLE)
    diff = 0
    scale = 150 / 72.0
    row = int((SAMPLE_H - SAMPLE_LINE_Y) * scale)
    for yy in range(row - 40, row + 12):
        for xx in range(int(124 * scale), int(320 * scale)):
            if pimg.getpixel((xx, yy)) != unsigned.getpixel((xx, yy)):
                diff += 1
    check("preview differs from the unsigned page in the signature region",
          diff > 500, f"(diff px: {diff})")


async def stdio_preview():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    src = os.path.join(WORK, "stdio-src.pdf")
    make_pdf(src, [[("Signature: ____________________", 72, 600)]])
    outp = os.path.join(WORK, "stdio-signed.pdf")
    params = StdioServerParameters(
        command=sys.executable, args=[os.path.join(ROOT, "server.py")])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = sorted(t.name for t in tools.tools)
            check("stdio server now exposes 14 tools",
                  names == ["cancel_signature_request", "create_pdf", "fill_form",
                            "find_signature_spots",
                            "list_form_fields", "merge_pdfs", "pdf_info",
                            "request_signature", "save_my_signature", "sign_pdf",
                            "signature_requests", "split_pdf", "undo_signature",
                            "upload_file"],
                  f"({names})")
            r1 = await session.call_tool(
                "sign_pdf", {"input_path": src, "output_path": outp,
                             "name": "Alex Example", "anchor": "Signature:"})
            kinds = [c.type for c in r1.content]
            check("stdio sign result carries text + image content",
                  kinds == ["text", "image"], f"({kinds})")
            if len(r1.content) > 1:
                check("stdio image content is a PNG",
                      r1.content[1].mimeType == "image/png")


asyncio.run(stdio_preview())

# ==================================================== 4. find_signature_spots
print("== find_signature_spots ==")
rep = dsm.find_signature_spots(SAMPLE)
check("sample contract spots found",
      all(s in rep for s in ('"Signature"', '"Date:"', '"Name:"', "Page 1")))
check("spots carry bounding boxes", "bbox=(" in rep)
rep = dsm.find_signature_spots(multi_label)
check("multi-label PDF: page 1 spots",
      "Page 1" in rep and '"Sign here"' in rep and '"Initials"' in rep)
check("multi-label PDF: page 2 spots",
      "Page 2" in rep and '"Signature"' in rep and '"Name:"' in rep
      and '"Date:"' in rep)
check("spots header counts all spots", rep.startswith("multi-label.pdf: 5 "))
rep = dsm.find_signature_spots(blank)
check("a label-free PDF is honestly reported",
      "no candidate signing spots found" in rep)

# ================================================================ 5. initials
print("== initials ==")
out = os.path.join(WORK, "initialled.pdf")
res = dsm.sign_pdf(three_pages, out, name="Alex Example", page="last",
                   position="top-left", initials="ZL")
txt = text_of(res)
check("result names the initialled pages", "page(s) 1, 2" in txt)
imgs = [render_page(out, i) for i in range(3)]
check("initials ink on page 1 bottom-right",
      navy_in_box(imgs[0], 612, 792, 430, 576, 24, 70) > 30)
check("initials ink on page 2 bottom-right",
      navy_in_box(imgs[1], 612, 792, 430, 576, 24, 70) > 30)
check("NO initials on the last page",
      navy_in_box(imgs[2], 612, 792, 430, 576, 24, 70) == 0)

out = os.path.join(WORK, "initialled-1p.pdf")
res = dsm.sign_pdf(SAMPLE, out, name="Alex Example", anchor="Signature:",
                   initials="AE")
img = render_page(out)
check("a 1-page PDF gets initials on its only page",
      navy_in_box(img, 595, 842, 420, 560, 24, 70) > 30)

# ============================================================ 6. summary page
print("== summary page ==")
out = os.path.join(WORK, "summarised.pdf")
res = dsm.sign_pdf(SAMPLE, out, name="Alex Example", anchor="Signature:",
                   tz="America/New_York", add_summary_page=True)
r = PdfReader(out)
check("summary page appended (1 -> 2 pages)", len(r.pages) == 2)
stext = r.pages[1].extract_text()
check("summary names the signer", "Alex Example" in stext)
check("summary carries the timestamp with timezone",
      "America/New_York" in stext and "Signed at:" in stext)
check("summary carries the honesty label",
      "visual signature placement record, not a certified digital signature"
      in stext)
hashes = re.findall(r"[0-9a-f]{64}", stext)
check("summary carries two SHA-256 hashes", len(hashes) == 2)
orig_hash = hashlib.sha256(open(SAMPLE, "rb").read()).hexdigest()
check("original hash matches recomputation",
      len(hashes) == 2 and hashes[0] == orig_hash)
ref = os.path.join(WORK, "summarised-ref.pdf")
dsm.sign_pdf(SAMPLE, ref, name="Alex Example", anchor="Signature:",
             tz="America/New_York")
ref_hash = hashlib.sha256(open(ref, "rb").read()).hexdigest()
check("signed hash matches the identical sign without a summary page",
      len(hashes) == 2 and hashes[1] == ref_hash)

# ================================================ 7. copy + site (static)
print("== honest copy / privacy page / homepage layout ==")
def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()

readme = read("README.md")
check("README states the bearer-link truth",
      "anyone who has that link can open it" in readme)
check("README no longer claims nobody can download your files",
      "nobody else can list, open or download" not in readme)
check("README links Privacy & terms",
      "https://shanstud.github.io/document-signer/privacy/" in readme)

hosted_src = read("hosted_server.py")
check("get-key page states the bearer-link truth",
      "can be opened by anyone\n    who has the link" in hosted_src
      or "can be opened by anyone who has the link" in hosted_src)
check("get-key page explains the email use + links privacy",
      "used only to issue and administer" in hosted_src
      and "document-signer/privacy/" in hosted_src)

if os.path.isdir(SITE):
    def sread(rel):
        with open(os.path.join(SITE, rel), encoding="utf-8") as f:
            return f.read()

    mcp_page = sread("mcp/index.html")
    check("/mcp/ page states the bearer-link truth",
          "anyone who has that link can open it" in mcp_page)
    check("/mcp/ page dropped the false claim",
          "Nobody else can see or download your files" not in mcp_page)

    home = sread("index.html")
    check("homepage no longer displays the usage counter",
          "usageLine" not in home and "usageVisits" not in home)
    check("homepage still counts visits privately",
          'hit("visits")' in home)
    check("demo video now sits above the dropzone (under the hero)",
          home.index('<video class="demo-video"') < home.index('id="dropzone"'))
    check("demo video moved out of its old spot (before the steps)",
          home.index('<video class="demo-video"') < home.index('class="how"'))

    priv = sread("privacy/index.html")
    for needle in ("never sold", "automatically deleted one hour",
                   "anyone who has that link can open it",
                   "not a certified digital signature",
                   "github.com/shanstud/document-signer/issues",
                   "collect", "nothing"):
        check(f"privacy page covers {needle!r}", needle.lower() in priv.lower())
    for page in ("index.html", "mcp/index.html", "compare/index.html",
                 "sign-pdf/index.html", "merge-pdf/index.html",
                 "split-pdf/index.html", "compress-pdf/index.html"):
        check(f"{page} footer links Privacy & terms",
              "privacy/" in sread(page) and "Privacy &amp; terms" in sread(page))
    smap = sread("sitemap.xml")
    check("sitemap lists /privacy/", "document-signer/privacy/" in smap)
else:
    print("SKIP - website working copy not found next to the mcp repo")

# ================================================================ 8. versions
print("== version consistency ==")
release_version = json.loads(read("server.json"))["version"]
check("server.json specifies a release version",
      bool(re.fullmatch(r"\d+\.\d+\.\d+", release_version)))
for rel in ("pyproject.toml", "mcpb/pyproject.toml"):
    check(f"{rel} matches server.json", f'version = "{release_version}"' in read(rel))
    check(f"{rel} depends on pymupdf", "pymupdf==2.2" in read(rel))
mani = json.loads(read("mcpb/manifest.json"))
check("mcpb manifest version matches server.json", mani["version"] == release_version)
check("mcpb manifest lists find_signature_spots",
      "find_signature_spots" in [t["name"] for t in mani["tools"]])
check("requirements pin pymupdf", "pymupdf==2.2" in read("requirements.txt"))

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S):")
    for f in FAILURES:
        print(" -", f)
    sys.exit(1)
print("ALL ROUND-5 CHECKS PASSED")
