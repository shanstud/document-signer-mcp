#!/usr/bin/env python3
"""Round-2 tests: anchor ambiguity / anchor_index / offsets / dry_run /
placements, and the AcroForm tools (list_form_fields / fill_form).

Direct function calls against document_signer_mcp (the same style the
round-1 anchor tests used), plus rendered-pixel checks with pdftoppm + PIL.
Run:  .venv/bin/python tests/test_round2.py
"""
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import document_signer_mcp as dsm
from pypdf import PdfReader
from reportlab.pdfgen import canvas

WORK = tempfile.mkdtemp(prefix="dsigner-r2-")
FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def text_of(res):
    """sign_pdf returns plain text, or [text, preview Image] since round 5
    (a PNG preview of the first signed page rides along when a renderer is
    available). Extract the text part for assertions."""
    if isinstance(res, list):
        return res[0]
    return res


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


# ---------------------------------------------------------------- fixtures
def make_two_signature_pdf(path):
    """One page, two identical 'Signature:' lines (baselines y=600, y=500)."""
    c = canvas.Canvas(path, pagesize=(612, 792))
    c.setFont("Helvetica", 12)
    c.drawString(72, 640, "Services agreement — please sign both lines.")
    c.drawString(72, 600, "Signature: ______________________________")
    c.drawString(72, 550, "First party")
    c.drawString(72, 500, "Signature: ______________________________")
    c.drawString(72, 450, "Second party")
    c.save()


def make_form_pdf(path):
    c = canvas.Canvas(path, pagesize=(612, 792))
    c.setFont("Helvetica", 13)
    c.drawString(72, 720, "Intake form")
    c.setFont("Helvetica", 11)
    c.drawString(72, 680, "Full name:")
    c.acroForm.textfield(name="Full name", x=150, y=668, width=300, height=20)
    c.drawString(72, 630, "Address:")
    c.acroForm.textfield(name="Address", x=150, y=618, width=300, height=20)
    c.drawString(72, 580, "Start date:")
    c.acroForm.textfield(name="Start date", x=150, y=568, width=160, height=20)
    c.drawString(72, 530, "I agree to the terms:")
    c.acroForm.checkbox(name="Agree", x=220, y=522, size=16, fieldFlags="")
    c.save()


def navy_ink_near(pdf_path, baseline_y, dpi=100):
    """True if the rendered page has navy-blue (signature-coloured) pixels
    in the band around the given PDF baseline, right of x=140pt. The page's
    own text/lines are black, so navy ink means the stamp landed there."""
    prefix = os.path.join(WORK, "render")
    subprocess.run(["pdftoppm", "-png", "-r", str(dpi), "-f", "1", "-l", "1",
                    pdf_path, prefix], check=True, capture_output=True)
    from PIL import Image
    img = Image.open(prefix + "-1.png").convert("RGB")
    scale = dpi / 72.0
    page_h = 792
    y_img = int((page_h - baseline_y) * scale)
    x0 = int(150 * scale)
    found = 0
    for yy in range(max(0, y_img - 26), min(img.height, y_img + 10)):
        for xx in range(x0, img.width):
            r, g, b = img.getpixel((xx, yy))
            if b > r + 25 and b > 60 and r < 90:
                found += 1
    return found > 40


# ------------------------------------------------------------------- tests
two_sig = os.path.join(WORK, "two-sig.pdf")
make_two_signature_pdf(two_sig)

# 1. Ambiguity: two matches, no anchor_index -> error, nothing written
out = os.path.join(WORK, "ambig.pdf")
msg = expect_error(
    "ambiguity error lists both matches",
    lambda: dsm.sign_pdf(two_sig, out, name="Alex Example", anchor="Signature:"),
    "matches 2 times", "#1", "#2", "anchor_index")
check("ambiguity wrote no file", not os.path.exists(out))

# 2. dry_run: full report, no file
out = os.path.join(WORK, "dry.pdf")
rep = dsm.sign_pdf(two_sig, out, name="Alex Example", anchor="Signature:",
                   dry_run=True)
print("--- dry_run report (ambiguous) ---\n" + rep)
check("dry_run reports 2 matches", "2 match(es)" in rep)
check("dry_run flags ambiguity", "AMBIGUOUS" in rep)
check("dry_run reports page size", "612 x 792" in rep)
check("dry_run wrote no file", not os.path.exists(out))

rep2 = dsm.sign_pdf(two_sig, "", name="Alex Example", anchor="Signature:",
                    anchor_index=2, dry_run=True)
print("--- dry_run report (index=2) ---\n" + rep2)
check("dry_run index=2 chooses #2", "chosen #2" in rep2)

# offsets show up in the dry-run origin
rep_base = dsm.sign_pdf(two_sig, "", name="Alex Example", anchor="Signature:",
                        anchor_index=1, dry_run=True)
rep_off = dsm.sign_pdf(two_sig, "", name="Alex Example", anchor="Signature:",
                       anchor_index=1, offset_x=40, offset_y=10, dry_run=True)
import re
ox = lambda r: tuple(map(float, re.search(r"origin x=(-?[\d.]+), y=(-?[\d.]+)", r).groups()))
check("offsets shift the origin by exactly (+40, +10)",
      (ox(rep_off)[0] - ox(rep_base)[0], ox(rep_off)[1] - ox(rep_base)[1]) == (40.0, 10.0),
      f"base={ox(rep_base)} off={ox(rep_off)}")

# 3. anchor_index=2 signs the SECOND line only
out2 = os.path.join(WORK, "signed-second.pdf")
res = text_of(dsm.sign_pdf(two_sig, out2, name="Alex Example", anchor="Signature:",
                   anchor_index=2))
print("sign index=2:", res)
check("index=2 output exists", os.path.isfile(out2))
check("index=2 ink on second line", navy_ink_near(out2, 500))
check("index=2 no ink on first line", not navy_ink_near(out2, 600))

# 4. anchor_index out of range -> error
expect_error("anchor_index out of range errors",
             lambda: dsm.sign_pdf(two_sig, os.path.join(WORK, "oor.pdf"),
                                  name="Alex Example", anchor="Signature:",
                                  anchor_index=3),
             "out of range")

# 5. zero matches -> existing clear error, no file
out5 = os.path.join(WORK, "zero.pdf")
expect_error("zero-match anchor errors clearly",
             lambda: dsm.sign_pdf(two_sig, out5, name="Alex Example",
                                  anchor="Witness:"),
             'Anchor text "Witness:" was not found')
check("zero-match wrote no file", not os.path.exists(out5))

# 6. placements: both lines in ONE call
out6 = os.path.join(WORK, "signed-both.pdf")
res = text_of(dsm.sign_pdf(two_sig, out6, name="Alex Example", placements=json.dumps([
    {"page": 1, "anchor": "Signature:", "anchor_index": 1},
    {"page": 1, "anchor": "Signature:", "anchor_index": 2},
])))
print("placements:", res)
check("placements output exists", os.path.isfile(out6))
check("placements ink on first line", navy_ink_near(out6, 600))
check("placements ink on second line", navy_ink_near(out6, 500))

# 7. placements item without anchor_index on ambiguous anchor -> error
expect_error("placements ambiguity errors per item",
             lambda: dsm.sign_pdf(two_sig, os.path.join(WORK, "pambig.pdf"),
                                  name="Alex Example",
                                  placements=json.dumps(
                                      [{"page": 1, "anchor": "Signature:"}])),
             "matches 2 times")

# 8. corner mode still works (round-1 behaviour)
out8 = os.path.join(WORK, "corner.pdf")
res = text_of(dsm.sign_pdf(two_sig, out8, name="Alex Example"))
check("corner mode still signs", os.path.isfile(out8) and "Signed page 1 of 1" in res)

# ------------------------------------------------------------- form tools
form = os.path.join(WORK, "form.pdf")
make_form_pdf(form)

listing = dsm.list_form_fields(form)
print("--- list_form_fields ---\n" + listing)
for needle in ("Full name", "Address", "Start date", "Agree", "text", "checkbox"):
    check(f"list_form_fields mentions {needle!r}", needle in listing)

filled = os.path.join(WORK, "form-filled.pdf")
res = dsm.fill_form(form, json.dumps({
    "Full name": "Alex Example",
    "Address": "1 Main Street",
    "Start date": "2027-01-15",
    "Agree": True,
}), filled)
print("fill_form:", res)
check("fill_form output exists", os.path.isfile(filled))

got = PdfReader(filled).get_fields()
check("filled Full name", got["Full name"].get("/V") == "Alex Example",
      f"(got {got['Full name'].get('/V')!r})")
check("filled Address", got["Address"].get("/V") == "1 Main Street")
check("filled Start date", got["Start date"].get("/V") == "2027-01-15")
agree_v = got["Agree"].get("/V")
check("checkbox Agree is ON", agree_v not in (None, "/Off", ""),
      f"(got {agree_v!r})")

# default output path derivation (fresh copy so the derived name is unused)
form2 = os.path.join(WORK, "form2.pdf")
make_form_pdf(form2)
res = dsm.fill_form(form2, json.dumps({"Full name": "Sam Sample"}))
check("default output path is <name>-filled.pdf",
      os.path.isfile(os.path.join(WORK, "form2-filled.pdf")) and "form2-filled.pdf" in res)

# unknown field -> error listing the real fields, nothing written
out9 = os.path.join(WORK, "unknown.pdf")
expect_error("unknown field errors and lists real fields",
             lambda: dsm.fill_form(form, json.dumps({"Nickname": "Al"}), out9),
             "Unknown field name(s): Nickname", "Full name", "Agree")
check("unknown-field wrote no file", not os.path.exists(out9))

# flat PDF -> honest report / error
flat = dsm.list_form_fields(two_sig)
check("flat PDF reported as having no fields", "no fillable form fields" in flat)
expect_error("fill_form on flat PDF errors",
             lambda: dsm.fill_form(two_sig, json.dumps({"Full name": "Al"}),
                                   os.path.join(WORK, "flat.pdf")),
             "no fillable form fields")

print()
if FAILURES:
    print("FAILURES:", FAILURES)
    sys.exit(1)
print("ALL ROUND-2 TOOL TESTS PASSED")
print("workdir:", WORK)
