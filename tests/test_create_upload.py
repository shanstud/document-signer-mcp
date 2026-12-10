#!/usr/bin/env python3
"""create_pdf and upload_file: getting a document in without the portal.

- create_pdf turns drafted text into a PDF whose signature labels are real
  anchors, and sign_pdf can sign it straight away
- upload_file takes a whole file in one call, or in parts, and lands it in
  uploads/; a wrong SHA-256, a fake PDF, bad base64, a missing part 1, a bad
  extension and an existing file name are all refused with nothing kept
- in hosted user mode both stay inside the user's own workspace

Run: .venv/bin/python tests/test_create_upload.py
"""
import base64
import hashlib
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

WORK = tempfile.mkdtemp(prefix="dsigner-cu-")
os.environ["MCP_WORKDIR"] = WORK

import document_signer_mcp as ds  # noqa: E402

FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def refused(fn, *args, contains="", **kwargs):
    try:
        fn(*args, **kwargs)
    except ValueError as e:
        return contains.lower() in str(e).lower()
    return False


def text_of(result):
    return result[0] if isinstance(result, list) else result


CONSENT = """# ZL Square LLC - Written Consent

We, being all of the Members and both Managers, agree as follows:

1. **Payment.** The Company will pay Kudos and Ko Inc. $24,000.
2. **Nothing else changes.** Ownership stays 50% / 50%.

## Signatures

Kudos and Ko Inc., Member (50%)

By: ______________________________

Date: ____________________

Zeeshan Lalani, Member (50%)

Signature: ______________________________

Date: ____________________
"""


def main():
    os.chdir(WORK)

    # ---- create_pdf ----
    out = os.path.join(WORK, "consent.pdf")
    res = ds.create_pdf(CONSENT, out, title="Consent")
    check("create_pdf writes the PDF", os.path.isfile(out), res[:80])
    from pypdf import PdfReader
    page_text = PdfReader(out).pages[0].extract_text()
    check("headings, list and bold text are in the PDF",
          "Written Consent" in page_text and "Payment." in page_text and "$24,000" in page_text)
    spots = ds.find_signature_spots(out)
    check("signature labels are found as anchors", "By:" in spots or "Signature" in spots, spots[:120])
    check("create_pdf refuses to overwrite", refused(ds.create_pdf, CONSENT, out, contains="already exists"))
    check("create_pdf refuses empty text", refused(ds.create_pdf, "  ", "x.pdf", contains="empty"))
    signed = os.path.join(WORK, "consent-signed.pdf")
    r = text_of(ds.sign_pdf(out, signed, name="Zeeshan Wazir Ali Lalani", anchor="By:", page="1"))
    check("sign_pdf signs a created PDF by its anchor", os.path.isfile(signed), r[:100])

    # ---- upload_file: one call ----
    data = open(out, "rb").read()
    b64 = base64.b64encode(data).decode()
    digest = hashlib.sha256(data).hexdigest()
    r = ds.upload_file("one.pdf", b64, sha256=digest)
    dest = os.path.join(WORK, "uploads", "one.pdf")
    check("single-call upload lands in uploads/", os.path.isfile(dest), r[:100])
    check("uploaded bytes are identical", open(dest, "rb").read() == data)
    check("upload result reports the page count", "page" in r)

    # ---- upload_file: in parts ----
    cut = (len(b64) // 3) // 4 * 4  # parts split on 4-character boundaries
    a, b, c = b64[:cut], b64[cut:2 * cut], b64[2 * cut:]
    ds.upload_file("parts.pdf", a, part=1, last=False)
    ds.upload_file("parts.pdf", b, part=2, last=False)
    ds.upload_file("parts.pdf", c, part=3, last=True, sha256=digest)
    dest2 = os.path.join(WORK, "uploads", "parts.pdf")
    check("multi-part upload reassembles the file", open(dest2, "rb").read() == data)
    check("no .part file left behind", not os.path.exists(dest2 + ".part"))

    # ---- upload_file: parts must arrive in order ----
    ds.upload_file("order.pdf", a, part=1, last=False)
    check("a skipped part is refused", refused(ds.upload_file, "order.pdf", c, part=3,
                                               contains="expected part 2"))
    ds.upload_file("order.pdf", b, part=2, last=False)
    dup = ds.upload_file("order.pdf", b, part=2, last=False)
    check("a retried part is not added twice", "already received" in dup, dup)
    ds.upload_file("order.pdf", c, part=3, last=True, sha256=digest)
    check("in-order parts after a retry give the exact file",
          open(os.path.join(WORK, "uploads", "order.pdf"), "rb").read() == data)
    check("an oversized upload is refused before decoding",
          refused(ds.upload_file, "big.pdf", "A" * (28 * 1024 * 1024), contains="20 MB"))

    # ---- create_pdf: lists and characters ----
    lists = ds.create_pdf("- apple\n- pear\n\n1. one\n\n2. two\n\n3. three\n",
                          os.path.join(WORK, "lists.pdf"))
    txt = PdfReader(os.path.join(WORK, "lists.pdf")).pages[0].extract_text()
    check("bullet lists render", "apple" in txt and "pear" in txt, lists[:60])
    # PDF extraction can put a newline between the list marker and its text.
    normalized = " ".join(txt.split())
    check("numbering continues across blank lines", "1. one 2. two 3. three" in normalized, txt)
    check("characters the PDF can't show are refused clearly",
          refused(ds.create_pdf, "Łukasz 王", os.path.join(WORK, "u.pdf"), contains="can't show"))

    # ---- upload_file: refusals ----
    check("wrong sha256 is refused", refused(ds.upload_file, "bad.pdf", b64, sha256="0" * 64,
                                              contains="damaged"))
    check("nothing kept after a wrong sha256",
          not os.path.exists(os.path.join(WORK, "uploads", "bad.pdf"))
          and not os.path.exists(os.path.join(WORK, "uploads", "bad.pdf.part")))
    fake = base64.b64encode(b"hello, not a pdf").decode()
    check("a fake PDF is refused", refused(ds.upload_file, "fake.pdf", fake, contains="doesn't look like"))
    check("invalid base64 is refused", refused(ds.upload_file, "x.pdf", "@@@not base64@@@",
                                                contains="not valid base64"))
    check("part 2 without part 1 is refused", refused(ds.upload_file, "lonely.pdf", b64, part=2,
                                                       contains="start again"))
    check("a .exe name is refused", refused(ds.upload_file, "run.exe", b64, contains=".pdf"))
    check("an existing name is never overwritten", refused(ds.upload_file, "one.pdf", b64,
                                                            contains="already exists"))
    check("path tricks in the name stay inside uploads/",
          "uploads" in ds.upload_file("../../escape.pdf", b64)
          and os.path.isfile(os.path.join(WORK, "uploads", "escape.pdf")))

    # ---- hosted user mode: own workspace only ----
    user_ws = os.path.join(WORK, "users", "u_test")
    os.makedirs(user_ws)
    tokens = ds.set_user_context("u_test", user_ws, user_ws)
    try:
        r = ds.upload_file("mine.pdf", b64, sha256=digest)
        check("hosted upload lands in the user's workspace",
              os.path.isfile(os.path.join(user_ws, "uploads", "mine.pdf")), r[:80])
        check("hosted upload reports a relative path, not a server path",
              "uploads/mine.pdf" in r and WORK not in r)
        r = ds.create_pdf(CONSENT, "made.pdf")
        check("hosted create_pdf lands in the user's outputs/",
              os.path.isfile(os.path.join(user_ws, "outputs", "made.pdf")), r[:80])
    finally:
        ds.reset_user_context(tokens)

    if FAILURES:
        print(f"\n{len(FAILURES)} CREATE/UPLOAD TEST(S) FAILED")
        sys.exit(1)
    print("\nALL CREATE/UPLOAD TESTS PASSED")


if __name__ == "__main__":
    main()
