#!/usr/bin/env python3
"""Round-5b tests: sign_pdf's smarter date defaults (v1.2.1).

1. AUTO DATE ANCHOR — add_date with no date_anchor and no explicit x/y
   places the date beside an unambiguous "Date:" label on the signing
   page (a label on the signature's own line wins); ambiguity or a bad
   fit falls back to under-the-signature WITH the reason in the result
   text; explicit x/y and placements mode keep the old behaviour.
2. TIMEZONE DEFAULT CHAIN — explicit tz → DS_DEFAULT_TZ → UTC,
   verified at a day boundary and end to end.

Direct function calls against document_signer_mcp (round-5 style),
geometry checks with PyMuPDF.
Run:  .venv/bin/python tests/test_round5b.py
"""
import datetime
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import document_signer_mcp as dsm
from reportlab.pdfgen import canvas

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
WORK = tempfile.mkdtemp(prefix="dsigner-r5b-")
FAILURES = []
SAMPLE = os.path.join(ROOT, "demo-files", "sample-contract.pdf")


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


def make_pdf(path, pages_lines, pagesize=(612, 792)):
    c = canvas.Canvas(path, pagesize=pagesize)
    for lines in pages_lines:
        c.setFont("Helvetica", 12)
        for text, x, y in lines:
            c.drawString(x, y, text)
        c.showPage()
    c.save()


def search(pdf_path, needle, page_idx=0):
    import pymupdf
    doc = pymupdf.open(pdf_path)
    rects = doc[page_idx].search_for(needle)
    doc.close()
    return rects


class env:
    """Temporarily set/unset DS_DEFAULT_TZ, restoring whatever was there."""

    def __init__(self, value):
        self.value = value  # None means "unset"

    def __enter__(self):
        self.saved = os.environ.get("DS_DEFAULT_TZ")
        if self.value is None:
            os.environ.pop("DS_DEFAULT_TZ", None)
        else:
            os.environ["DS_DEFAULT_TZ"] = self.value

    def __exit__(self, *exc):
        if self.saved is None:
            os.environ.pop("DS_DEFAULT_TZ", None)
        else:
            os.environ["DS_DEFAULT_TZ"] = self.saved


# ---------------------------------------------------------------- fixtures
open_line = os.path.join(WORK, "open-line.pdf")
make_pdf(open_line, [[("Signature: ______________________________", 72, 600)]])

two_dates = os.path.join(WORK, "two-dates.pdf")
make_pdf(two_dates, [[("Signature: ____________________", 72, 600),
                      ("Date: ______________", 72, 520),
                      ("Date: ______________", 72, 440)]])

row_pref = os.path.join(WORK, "row-pref.pdf")
make_pdf(row_pref, [[("Signature: ____________________", 72, 600),
                     ("Date: ____________________", 330, 600),
                     ("Date: ____________________", 72, 440)]])

row_ambiguous = os.path.join(WORK, "row-ambiguous.pdf")
make_pdf(row_ambiguous, [[("Signature: ____________________", 72, 600),
                          ("Date: __________", 330, 600),
                          ("Date: __________", 470, 600)]])

no_fit = os.path.join(WORK, "no-fit.pdf")
make_pdf(no_fit, [[("Signature: ______________________________", 72, 600),
                   ("Date:", 545, 520)]])

two_pages = os.path.join(WORK, "two-pages.pdf")
make_pdf(two_pages, [[("Signature: ____________________", 72, 600)],
                     [("Signature: ____________________", 72, 600)]])

DATE = dsm._date_in_tz("UTC").strftime("%d %B %Y")

# ============================================ 1. timezone resolution chain
print("== _resolve_tz chain ==")
with env(None):
    check("no param, no env -> UTC", dsm._resolve_tz("") == "UTC")
    check("no param, no env -> UTC (None param)",
          dsm._resolve_tz(None) == "UTC")
with env("America/New_York"):
    check("no param, env set -> env wins",
          dsm._resolve_tz("") == "America/New_York")
    check("explicit param beats env",
          dsm._resolve_tz("Asia/Kathmandu") == "Asia/Kathmandu")
with env(""):
    check("empty env is treated as unset", dsm._resolve_tz("") == "UTC")

instant = datetime.datetime(2026, 12, 7, 4, 30,
                            tzinfo=datetime.timezone.utc)
with env("America/New_York"):
    check("boundary: 04:30Z resolves to 6 Dec via env default",
          dsm._date_in_tz(dsm._resolve_tz(""), instant)
          == datetime.date(2026, 12, 6))
with env(None):
    check("boundary: 04:30Z resolves to 7 Dec via UTC fallback",
          dsm._date_in_tz(dsm._resolve_tz(""), instant)
          == datetime.date(2026, 12, 7))

# ============================================ 2. auto date anchor: sample
print("== auto date anchor ==")
with env(None):
    out = os.path.join(WORK, "sample-auto.pdf")
    res = dsm.sign_pdf(SAMPLE, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    check("sample: result says the label was found automatically",
          'Date stamped beside "Date:"' in txt
          and "label found automatically" in txt, f"(text: {txt[:220]})")
    day = dsm._date_in_tz("UTC")
    labels = [day.strftime(fmt) for fmt in ("%d %B %Y", "%d %b %Y")]
    expected = next((label for label in labels if f"{label} (timezone UTC)" in txt), "")
    check("sample: result states date + resolved timezone", bool(expected))
    rects = search(out, expected) if expected else []
    check("sample: date sits beside 'Date:' (right of label end, same line)",
          len(rects) == 1 and rects[0].x0 > 353 and abs(rects[0].y0 - 380) < 30,
          f"(rects: {rects})")

    out = os.path.join(WORK, "sample-explicit.pdf")
    res = dsm.sign_pdf(SAMPLE, out, name="Alex Example",
                       anchor="Signature:", date_anchor="Date:")
    txt = text_of(res)
    check("explicit date_anchor is unchanged (no 'automatically')",
          'Date stamped beside "Date:"' in txt
          and "automatically" not in txt)

    res = dsm.sign_pdf(SAMPLE, name="Alex Example", anchor="Signature:",
                       add_date=True, dry_run=True)
    txt = text_of(res)
    check("dry run reports the automatic placement",
          'beside "Date:" (found automatically)' in txt,
          f"(text: {txt[-260:]})")

# ====================================== 3. fallbacks keep under-signature
print("== auto fallbacks ==")
with env(None):
    out = os.path.join(WORK, "nolabel.pdf")
    res = dsm.sign_pdf(open_line, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    check("no Date label: plain under-signature note, no auto commentary",
          txt.find(f"Date stamped under the signature: {DATE} "
                   f"(timezone UTC).") >= 0
          and "Automatic placement" not in txt, f"(text: {txt[:220]})")
    d = search(out, DATE)
    s = search(out, "Signature:")
    check("no Date label: date ink is under the signature",
          len(d) == 1 and len(s) == 1 and d[0].y0 > s[0].y0 + 10
          and d[0].x0 < s[0].x1 + 60, f"(date: {d}, sig: {s})")

    out = os.path.join(WORK, "ambig.pdf")
    res = dsm.sign_pdf(two_dates, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    check("two Date labels, none on the signature's row: fallback + reason",
          "Date stamped under the signature" in txt
          and "Automatic placement beside" in txt
          and "refusing to guess" in txt, f"(text: {txt[:320]})")
    d = search(out, DATE)
    s = search(out, "Signature:")
    check("ambiguous: date ink is under the signature",
          len(d) == 1 and d[0].y0 > s[0].y0 + 10, f"(date: {d}, sig: {s})")

    out = os.path.join(WORK, "rowambig.pdf")
    res = dsm.sign_pdf(row_ambiguous, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    check("two Date labels ON the signature's row: fallback + reason",
          "Date stamped under the signature" in txt
          and "refusing to guess" in txt, f"(text: {txt[:320]})")

    out = os.path.join(WORK, "nofit.pdf")
    res = dsm.sign_pdf(no_fit, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    check("Date label the date cannot fit beside: fallback + reason",
          "Date stamped under the signature" in txt
          and "does not fit beside" in txt, f"(text: {txt[:320]})")
    d = search(out, DATE)
    s = search(out, "Signature:")
    check("no-fit: date ink is under the signature",
          len(d) == 1 and d[0].y0 > s[0].y0 + 10, f"(date: {d}, sig: {s})")

# ====================================== 4. row preference picks the line
print("== row preference ==")
with env(None):
    out = os.path.join(WORK, "rowpref.pdf")
    res = dsm.sign_pdf(row_pref, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    check("one Date label on the row + one elsewhere: row label chosen",
          "label found automatically" in txt, f"(text: {txt[:220]})")
    labels = search(out, "Date:")
    d = search(out, DATE)
    check("the date sits beside the on-row (y=600) Date label",
          len(labels) == 2 and len(d) == 1
          and abs(d[0].y0 - labels[0].y0) < 6 and d[0].x0 > labels[0].x1,
          f"(date: {d}, labels: {labels})")

# ====================================== 5. gates: x/y and placements mode
print("== auto-placement gates ==")
with env(None):
    out = os.path.join(WORK, "xy.pdf")
    res = dsm.sign_pdf(SAMPLE, out, name="Alex Example", x=100, y=400,
                       add_date=True)
    txt = text_of(res)
    check("explicit x/y: no automatic placement",
          "Date stamped under the signature" in txt
          and "automatically" not in txt, f"(text: {txt[:220]})")
    d = search(out, DATE)
    check("explicit x/y: date ink under the placed signature, not at 'Date:'",
          len(d) == 1 and d[0].x0 < 200, f"(date: {d})")

    out = os.path.join(WORK, "placements.pdf")
    res = dsm.sign_pdf(
        two_pages, out, name="Alex Example",
        placements='[{"page": 1, "anchor": "Signature:"},'
                   ' {"page": 2, "anchor": "Signature:"}]',
        add_date=True)
    txt = text_of(res)
    check("placements mode: date stays under the signatures",
          "Date stamped under the signature" in txt
          and "automatically" not in txt, f"(text: {txt[:220]})")

# ====================================== 6. timezone chain end to end
print("== timezone chain end to end ==")
with env("America/New_York"):
    out = os.path.join(WORK, "envtz.pdf")
    res = dsm.sign_pdf(open_line, out, name="Alex Example",
                       anchor="Signature:", add_date=True)
    txt = text_of(res)
    ny_date = dsm._date_in_tz("America/New_York").strftime("%d %B %Y")
    check("env default reaches the stamp + the result text",
          f"Date stamped under the signature: {ny_date} "
          f"(timezone America/New_York)" in txt, f"(text: {txt[:220]})")
    check("the env-zone date is what's on the page",
          len(search(out, ny_date)) == 1)

    out = os.path.join(WORK, "paramtz.pdf")
    res = dsm.sign_pdf(open_line, out, name="Alex Example",
                       anchor="Signature:", add_date=True, tz="UTC")
    txt = text_of(res)
    check("explicit tz still wins over the env default",
          f"Date stamped under the signature: {DATE} (timezone UTC)" in txt,
          f"(text: {txt[:220]})")

with env("Mars/Olympus"):
    expect_error(
        "an invalid DS_DEFAULT_TZ fails clearly when a date is stamped",
        lambda: dsm.sign_pdf(open_line, os.path.join(WORK, "badtz.pdf"),
                             name="Alex Example", anchor="Signature:",
                             add_date=True),
        "Unknown timezone", "Mars/Olympus")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S):")
    for f in FAILURES:
        print(" -", f)
    sys.exit(1)
print("ALL ROUND-5B TESTS PASSED")
