#!/usr/bin/env python3
"""Saved signatures, signature requests and the signing page.

- save_my_signature stores a name / initials / timezone / image; sign_pdf
  uses it when no name or image is given; forget deletes it; the profile
  survives the hourly sweep
- hosted signing adds the signing-summary page by default; local does not
- request_signature checks the placement first, makes a private link,
  refuses outside hosted mode, and caps open requests
- the /sign page shows who asked and the document; signing needs the agree
  box; the signed copy (with summary page) comes back via
  signature_requests to the requester only; the link is single-use and
  expires; expired requests are swept
- a signer can draw their signature instead of typing it: the drawing is
  checked (real PNG, size, some ink), cleaned, placed, named on the summary
  page, and not kept afterwards
- the key page and landing page render the new setup

Run: .venv/bin/python tests/test_signing_flow.py
"""
import base64
import html
import json
import os
import re
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

WORK = tempfile.mkdtemp(prefix="dsigner-flow-")
os.environ.update({
    "MCP_WORKDIR": WORK, "MCP_HTTP_TOKEN": "owner-token-flow",
    "PORTAL_PASSWORD": "pw", "PORTAL_SECRET": "secret", "PORTAL_COOKIE_SECURE": "0",
    "MCP_ALLOWED_HOSTS": "testserver", "MCP_PUBLIC_BASE_URL": "https://example.test",
    "DS_RATE_LIMIT_PER_MIN": "1000",
})

import hosted_server as hs  # noqa: E402
import document_signer_mcp as ds  # noqa: E402
import users  # noqa: E402
from pypdf import PdfReader  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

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


DOC = """# Consent

1. **Payment.** $24,000 to Kudos and Ko Inc.

Kudos and Ko Inc.

By: ______________________________

Date: ____________________

Sam Partner

Signature: ______________________________

Date: ____________________
"""


def WORK_ROOT_OF(user):
    return users.ensure_user_dirs(user["id"])


def as_user(user_id):
    root = users.ensure_user_dirs(user_id)
    return ds.set_user_context(user_id, root, root), root


def main():
    client = TestClient(hs.app)
    alice, alice_token = users.issue_key("Alice Owner", "alice@example.com")
    bob, _ = users.issue_key("Bob Other", "bob@example.com")

    # ---------------- saved signature ----------------
    tok, root = as_user(alice["id"])
    try:
        check("nothing saved yet", "No signature saved" in ds.save_my_signature())
        ds.create_pdf(DOC, "first.pdf")
        first = text_of(ds.sign_pdf("outputs/first.pdf", "", anchor="By:", page="1"))
        check("with nothing saved, signs as the name on the key and says so",
              'Signed as "Alice Owner"' in first and "save my signature" in first, first[-160:])
        check("output_path can be left empty (first-signed.pdf)",
              os.path.isfile(os.path.join(root, "outputs", "first-signed.pdf")))
        check("a signature image outside the workspace is refused",
              refused(ds.sign_pdf, "outputs/first.pdf", "z.pdf", anchor="By:", page="1",
                      signature_image=os.path.join(ROOT, "demo-files", "signature.png"),
                      contains="outside"))
        r = ds.save_my_signature(name="Alice  Owner", initials="A O", timezone="America/New_York")
        check("save_my_signature saves name, initials, timezone",
              'typed name "Alice Owner"' in r and 'initials "AO"' in r and "America/New_York" in r, r)
        check("unknown timezone is refused", refused(ds.save_my_signature, timezone="Mars/Base"))
        ds.create_pdf(DOC, "consent.pdf")
        res = text_of(ds.sign_pdf("outputs/consent.pdf", "mine.pdf", anchor="By:", page="1",
                                  add_date=True))
        signed = os.path.join(root, "outputs", "mine.pdf")
        check("sign_pdf uses the saved name", os.path.isfile(signed), res[:90])
        check("date goes on the Date: line just below the signature",
              'beside "Date:"' in res, res[res.find("Date"):][:90])
        pages = len(PdfReader(signed).pages)
        check("hosted signing adds the signing-summary page by default",
              pages == 2 and "summary" in res.lower(), f"pages={pages}")
        check("summary page names the saved signer",
              "Alice Owner" in PdfReader(signed).pages[-1].extract_text())
        no_summary = text_of(ds.sign_pdf("outputs/consent.pdf", "nosum.pdf", anchor="By:",
                                         page="1", add_summary_page=False))
        check("add_summary_page=false still turns it off",
              len(PdfReader(os.path.join(root, "outputs", "nosum.pdf")).pages) == 1, no_summary[:60])
        # a handwritten image wins over the typed name
        png = os.path.join(root, "uploads", "sig.png")
        with open(os.path.join(ROOT, "demo-files", "signature.png"), "rb") as src, open(png, "wb") as dst:
            dst.write(src.read())
        r = ds.save_my_signature(signature_image="uploads/sig.png")
        check("signature image saved into the profile", "handwritten signature image" in r, r)
        os.remove(png)  # the upload expiring must not lose the saved image
        res = text_of(ds.sign_pdf("outputs/consent.pdf", "img.pdf", anchor="By:", page="1"))
        check("saved image is used after the upload is gone",
              os.path.isfile(os.path.join(root, "outputs", "img.pdf")), res[:80])
        hs.portal.RETENTION_SECONDS, keep = -1, hs.portal.RETENTION_SECONDS
        hs.run_full_sweep()
        hs.portal.RETENTION_SECONDS = keep
        check("profile survives the hourly sweep", "Alice Owner" in ds.save_my_signature())
        check("forget deletes the saved signature",
              "deleted" in ds.save_my_signature(forget=True)
              and "No signature saved" in ds.save_my_signature())
        ds.save_my_signature(name="Alice Owner")
        # the test sweep above cleared outputs/: make the signed copy again
        ds.create_pdf(DOC, "consent.pdf")
        ds.sign_pdf("outputs/consent.pdf", "mine.pdf", anchor="By:", page="1", add_date=True)

        # ---------------- request_signature ----------------
        check("request_signature checks the placement first",
              refused(ds.request_signature, "outputs/mine.pdf", "Sam Partner",
                      anchor="Nowhere label:", page="1"))
        ds.create_pdf(DOC + "\nWitness\n\nSignature: ____________________\n", "two.pdf")
        check("a repeated label is refused with a clear way to choose",
              refused(ds.request_signature, "outputs/two.pdf", "Sam Partner", anchor="Signature:",
                      page="1", contains="anchor_index"))
        out = ds.request_signature("outputs/mine.pdf", "Sam Partner", anchor="Signature:",
                                   page="1", message="Hi Sam, here's the consent.")
        m = re.search(r"https://example\.test/sign/([0-9a-f]{64})", out)
        check("request_signature returns a private link", bool(m), out[:120])
        check("result includes a ready-to-send message", "Hi Sam, please sign mine.pdf" in out, out[:200])
        token = m.group(1)
        check("only a hash of the link token is stored on disk",
              not os.path.isdir(os.path.join(WORK, "requests", token))
              and bool(ds.request_dir_for_token(token)))
        check("status shows waiting", "waiting for Sam Partner" in ds.signature_requests())
    finally:
        ds.reset_user_context(tok)

    # Bob can't see Alice's request
    tok, _ = as_user(bob["id"])
    try:
        check("another user doesn't see the request",
              "No open signature requests" in ds.signature_requests())
    finally:
        ds.reset_user_context(tok)

    # ---------------- the signing page ----------------
    page = client.get(f"/sign/{token}")
    text = html.unescape(page.text)
    check("signing page opens without an account", page.status_code == 200)
    check("page says who asked and for which document",
          "Alice Owner" in text and "mine.pdf" in text, "")
    check("page shows the message", "Hi Sam, here's the consent." in text)
    check("page previews the document", "data:image/png;base64," in page.text)
    check("page says where the signature goes", "Your signature goes beside" in text and "Signature:" in text)
    check("preview is cached", os.path.isfile(os.path.join(ds.request_dir_for_token(token), "preview", "0.png")))
    check("name is pre-filled", 'value="Sam Partner"' in page.text)
    check("page is not cached or framed",
          "no-store" in page.headers.get("cache-control", "")
          and page.headers.get("x-frame-options") == "DENY")
    check("font for the live preview is served", client.get("/sign-font.ttf").status_code == 200)
    r = client.post(f"/sign/{token}", data={"name": "Sam Partner", "tz": "America/Chicago"})
    check("signing without ticking agree is refused",
          "tick the box" in html.unescape(r.text) and r.status_code == 200)
    r = client.post(f"/sign/{token}", data={"name": "S", "agree": "1", "tz": "UTC"})
    check("a one-letter name is refused", "full name" in html.unescape(r.text))
    r = client.post(f"/sign/{token}", data={"name": "Sam  Partner", "agree": "1",
                                            "tz": "America/Chicago"})
    done = html.unescape(r.text)
    check("signing succeeds and thanks the signer", "Signed. Thank you, Sam Partner!" in done)
    check("signer gets a download link", "Download your signed copy" in done)
    again = client.post(f"/sign/{token}", data={"name": "Mallory", "agree": "1", "tz": "UTC"})
    check("the link can't be used to sign twice",
          "This document is signed" in html.unescape(again.text) and "Mallory" not in again.text)
    check("signer sees an 'All done' heading right after signing", "All done ✓" in done)
    dl = client.get(f"/sign/{token}/file")
    check("signer can download the signed copy from the page",
          dl.status_code == 200 and dl.content.startswith(b"%PDF"))
    check("downloading makes no extra copies on the server",
          not os.path.isdir(os.path.join(WORK, "d")) or not os.listdir(os.path.join(WORK, "d")))

    folder = ds.request_dir_for_token(token)
    signed_pdf = ds.request_files(folder, ds.load_request(folder))[1]
    check("signed copy is named after the document and signer",
          os.path.basename(signed_pdf) == "mine-signed-by-Sam-Partner.pdf", signed_pdf)
    reader = PdfReader(signed_pdf)
    check("signed copy has the requester's and the signer's pages + summary",
          len(reader.pages) == 3, f"pages={len(reader.pages)}")
    summary = reader.pages[-1].extract_text()
    check("summary page names the signer and the real document",
          "Sam Partner" in summary and "mine.pdf" in summary)

    tok, _ = as_user(alice["id"])
    try:
        status = ds.signature_requests()
        check("requester sees it signed with a download link",
              "signed by Sam Partner" in status and "https://example.test/d/" in status, status[:140])
    finally:
        ds.reset_user_context(tok)

    # ---------------- two people submitting at once ----------------
    tok, _ = as_user(alice["id"])
    try:
        out2 = ds.request_signature("outputs/mine.pdf", "Pat Two", anchor="Signature:", page="1")
    finally:
        ds.reset_user_context(tok)
    token2 = re.search(r"/sign/([0-9a-f]{64})", out2).group(1)
    folder2 = ds.request_dir_for_token(token2)
    import threading
    results = []

    def submit(name):
        try:
            results.append(ds.complete_request(folder2, name, "UTC").get("signed_name"))
        except ValueError as e:
            results.append("refused: " + str(e))

    threads = [threading.Thread(target=submit, args=(n,)) for n in ("First Person", "Second Person")]
    for t_ in threads:
        t_.start()
    for t_ in threads:
        t_.join()
    final = ds.load_request(folder2)
    check("only one of two simultaneous signers signs",
          final.get("status") == "signed" and sum(1 for r in results if r == final["signed_name"]) >= 1
          and len({r for r in results if not r.startswith("refused")}) == 1, str(results))

    # ---------------- several lines, each with its own Date line ----------------
    tok, _ = as_user(alice["id"])
    try:
        two_doc = ("# Two lines\n\nAs Member\n\nSignature: ______________________________\n\n"
                   "Date: ____________________\n\nAs Manager\n\n"
                   "Signature: ______________________________\n\nDate: ____________________\n")
        ds.create_pdf(two_doc, "twolines.pdf")
        res = text_of(ds.sign_pdf("outputs/twolines.pdf", "twolines-signed.pdf", name="Pat Two",
                                  placements=json.dumps([{"page": 1, "anchor": "Signature:", "anchor_index": 1},
                                                         {"page": 1, "anchor": "Signature:", "anchor_index": 2}]),
                                  add_date=True, tz="UTC", add_summary_page=False))
        check("with several lines, each date goes beside its own Date: line",
              'beside "Date:"' in res, res[-200:])
        import pymupdf
        with pymupdf.open(os.path.join(WORK_ROOT_OF(alice), "outputs", "twolines-signed.pdf")) as d2:
            pg = d2[0]
            dates = pg.search_for(time.strftime("%B", time.gmtime()))
            labels = pg.search_for("Date:")
            beside = sum(1 for lab in labels for d in dates
                         if abs(d.y1 - lab.y1) < 4 and d.x0 > lab.x1)
            check("both Date: lines got a date", beside == 2, f"dates={len(dates)} beside={beside}")
    finally:
        ds.reset_user_context(tok)

    # ---------------- a drawn signature ----------------
    import io
    from PIL import Image, ImageDraw

    def png_bytes(img):
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()

    def data_url(raw):
        return "data:image/png;base64," + base64.b64encode(raw).decode()

    sig_img = Image.new("RGBA", (700, 170), (0, 0, 0, 0))
    pen = ImageDraw.Draw(sig_img)
    pen.line([(60, 120), (140, 50), (210, 125), (300, 60), (390, 118), (520, 70), (620, 110)],
             fill=(15, 31, 56, 255), width=5)
    good = png_bytes(sig_img)
    blank = png_bytes(Image.new("RGBA", (700, 170), (0, 0, 0, 0)))
    dot_img = Image.new("RGBA", (700, 170), (0, 0, 0, 0))
    ImageDraw.Draw(dot_img).ellipse((300, 80, 304, 84), fill=(15, 31, 56, 255))
    dot = png_bytes(dot_img)

    tok, _ = as_user(alice["id"])
    try:
        out3 = ds.request_signature("outputs/mine.pdf", "Dana Drawer", anchor="Signature:", page="1")
    finally:
        ds.reset_user_context(tok)
    token3 = re.search(r"/sign/([0-9a-f]{64})", out3).group(1)
    page = client.get(f"/sign/{token3}")
    check("signing page offers Type and Draw",
          'id="td"' in page.text and ">Draw<" in page.text and "<canvas" in page.text
          and "touch-action:none" in page.text)
    base_form = {"name": "Dana Drawer", "agree": "1", "tz": "America/New_York"}
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": "data:image/gif;base64,R0lGOD"})
    check("a drawing that isn't a PNG is refused", "draw again" in html.unescape(r.text))
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": "data:image/png;base64,@@@not-b64"})
    check("broken base64 is refused", "draw again" in html.unescape(r.text))
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": data_url(b"not a png at all")})
    check("bytes that aren't a PNG are refused", "draw again" in html.unescape(r.text))
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": data_url(blank)})
    check("an empty drawing is refused", "draw your signature" in html.unescape(r.text).lower())
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": data_url(dot)})
    check("a dot is refused as too small", "too small" in html.unescape(r.text))
    huge = "data:image/png;base64," + "A" * (800 * 1024)
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": huge})
    check("an oversized post is refused", "too large" in html.unescape(r.text))
    check("nothing was signed by the refused attempts",
          ds.load_request(ds.request_dir_for_token(token3)).get("status") != "signed")
    r = client.post(f"/sign/{token3}", data={**base_form, "drawn": data_url(good)})
    check("signing with a drawing succeeds", "Signed. Thank you, Dana Drawer!" in html.unescape(r.text))
    folder3 = ds.request_dir_for_token(token3)
    rec3 = ds.load_request(folder3)
    check("request records that the signature was drawn", rec3.get("signature_kind") == "drawn")
    check("the drawing is not kept on the server",
          not os.path.exists(os.path.join(folder3, "drawn-signature.png")))
    signed3 = ds.request_files(folder3, rec3)[1]
    reader3 = PdfReader(signed3)
    summary3 = reader3.pages[-1].extract_text()
    check("summary page names the signer and says the signature was drawn",
          "Dana Drawer" in summary3 and "drawn" in summary3, summary3[:200])
    import pymupdf
    with pymupdf.open(signed3) as d3:
        check("the drawn signature is placed on the page as an image",
              len(d3[0].get_images()) >= 1)
    check("the typed-name font text is not used for a drawn signature",
          "Dana Drawer" not in reader3.pages[0].extract_text())

    # ---------------- undo a signature, cancel a link, signature blocks ----------------
    cap_keep, ds.MAX_OPEN_REQUESTS = ds.MAX_OPEN_REQUESTS, 100  # this part makes many requests
    tok, root_a = as_user(alice["id"])
    try:
        block_doc = ("# Blocks\n\n" + "Filler paragraph that takes up room on the page. " * 60 + "\n\n"
                     "**Pat One**, Member\n\nSignature: ______________________________\n\n"
                     "Date: ____________________\n\n**Pat Two**, Manager\n\n"
                     "Signature: ______________________________\n\nDate: ____________________\n")
        ds.create_pdf(block_doc * 2, "blocks.pdf")
        import pymupdf
        with pymupdf.open(os.path.join(root_a, "outputs", "blocks.pdf")) as bd:
            ok_blocks = True
            for pg in bd:
                t = [ln for ln in pg.get_text().splitlines() if ln.strip()]
                if t and (t[0].startswith("Signature:") or t[0].startswith("Date:")):
                    ok_blocks = False
            check("a page never starts with a signature or date line cut off from its name",
                  ok_blocks)
        ds.create_pdf(DOC, "undo.pdf")
        ds.sign_pdf("outputs/undo.pdf", "undo-wrong.pdf", name="Alice Owner",
                    anchor="Signature:", page="1", add_summary_page=False)
        r = ds.undo_signature("outputs/undo-wrong.pdf")
        check("undo takes the signature off by going back to the earlier copy",
              "Signature removed" in r and "undo.pdf" in r
              and not os.path.exists(os.path.join(root_a, "outputs", "undo-wrong.pdf"))
              and os.path.isfile(os.path.join(root_a, "outputs", "undo.pdf")), r[:160])
        ds.sign_pdf("outputs/undo.pdf", "step-a.pdf", name="Alice Owner", anchor="By:", page="1",
                    add_summary_page=False)
        ds.sign_pdf("outputs/step-a.pdf", "step-b.pdf", name="Alice Owner",
                    anchor="Signature:", page="1", add_summary_page=False)
        r = ds.undo_signature("outputs/step-b.pdf")
        check("undo goes back one signing at a time", "step-a.pdf" in r, r[:120])
        check("undo on a file that wasn't signed here explains itself",
              refused(ds.undo_signature, "outputs/undo.pdf", contains="no earlier copy"))
        os.remove(os.path.join(root_a, "outputs", "undo.pdf"))
        r_before = ds.sign_pdf("outputs/step-a.pdf", "step-c.pdf", name="Alice Owner",
                               anchor="Signature:", page="1", add_summary_page=False)
        os.remove(os.path.join(root_a, "outputs", "step-a.pdf"))
        check("undo when the earlier copy is gone says so and deletes nothing",
              refused(ds.undo_signature, "outputs/step-c.pdf", contains="already been deleted")
              and os.path.isfile(os.path.join(root_a, "outputs", "step-c.pdf")))
        ds.create_pdf(DOC, "cancelme.pdf")
        out_c = ds.request_signature("outputs/cancelme.pdf", "Casey Wrong", anchor="Signature:", page="1")
        token_c = re.search(r"/sign/([0-9a-f]{64})", out_c).group(1)
        check("cancel needs to know which request", refused(ds.cancel_signature_request))
        r = ds.cancel_signature_request(signer_name="casey")
        check("cancel stops the link and deletes the request",
              "Cancelled" in r and not ds.request_dir_for_token(token_c), r)
        gone = client.get(f"/sign/{token_c}")
        check("a cancelled link says it may have been cancelled",
              gone.status_code == 404 and "cancelled" in html.unescape(gone.text))
        check("cancelling a signed request is refused politely",
              "already signed" in ds.cancel_signature_request(signer_name="Sam Partner"))
        two_c = ds.request_signature("outputs/mine.pdf", "Jo Twice", anchor="Signature:", page="1")
        ds.request_signature("outputs/mine.pdf", "Jo Twice", anchor="Signature:", page="1")
        check("two matching waiting requests: nothing is cancelled, both are listed",
              refused(ds.cancel_signature_request, signer_name="Jo Twice", contains="2 waiting"))
        r = ds.cancel_signature_request(signer_name="Jo Twice", all_matching=True)
        check("all_matching cancels every waiting match", r.startswith("Cancelled 2 signing links"), r)
    finally:
        ds.reset_user_context(tok)
    tok, _ = as_user(bob["id"])
    try:
        check("another user can't cancel your request",
              "No open signature request" in ds.cancel_signature_request(signer_name="Sam Partner"))
    finally:
        ds.reset_user_context(tok)
    tok, _ = as_user(alice["id"])
    try:
        multi = ds.request_signature(
            "outputs/twolines.pdf", "Pat Two",
            placements=json.dumps([{"page": 1, "anchor": "Signature:", "anchor_index": 1},
                                   {"page": 1, "anchor": "Signature:", "anchor_index": 2}]))
    finally:
        ds.reset_user_context(tok)
    mpage = html.unescape(client.get("/sign/" + re.search(r"/sign/([0-9a-f]{64})", multi).group(1)).text)
    ds.MAX_OPEN_REQUESTS = cap_keep
    check("the signing page counts repeated lines instead of repeating itself",
          "(2 places)" in mpage and mpage.count("Your signature goes beside") == 1
          and " and beside" not in mpage,
          re.findall(r"Your signature goes[^.]*", mpage)[:1])

    # ---------------- bad and expired links ----------------
    check("unknown link gets a friendly page",
          client.get("/sign/" + "0" * 64).status_code == 404)
    data = ds.load_request(folder)
    data["expires"] = time.time() - 1
    ds.save_request(folder, data)
    check("expired link gets a friendly page", client.get(f"/sign/{token}").status_code == 410)
    hs.run_full_sweep()
    check("expired requests are swept", not os.path.isdir(folder))

    # ---------------- limits and local mode ----------------
    tok, root = as_user(alice["id"])
    try:
        made = 0
        for _ in range(ds.MAX_OPEN_REQUESTS):
            try:
                ds.request_signature("outputs/consent.pdf", "Sam", anchor="Signature:", page="1")
            except ValueError:
                break  # earlier parts of this test left some requests open
            made += 1
        check("open requests are capped",
              refused(ds.request_signature, "outputs/consent.pdf", "Sam", anchor="Signature:",
                      page="1", contains="waiting to be signed"), f"made={made}")
    finally:
        ds.reset_user_context(tok)
    saved = os.environ.pop("MCP_PUBLIC_BASE_URL")
    check("request_signature explains it needs the hosted connector",
          refused(ds.request_signature, os.path.join(WORK, "x.pdf"), "Sam", contains="hosted"))
    os.environ["MCP_PUBLIC_BASE_URL"] = saved

    # ---------------- setup pages ----------------
    page = client.get("/get-key")
    check("key form renders", page.status_code == 200 and 'name="email"' in page.text)
    r = client.post("/get-key", data={"name": "Carol Customer", "email": "carol@example.com"})
    t = html.unescape(r.text)
    check("key page shows the key and three steps",
          re.search(r"dsk_[A-Za-z0-9_\-]+", r.text) and "Copy your key" in t
          and "Add it to Claude" in t and "Try it" in t)
    check("Add to Claude button is prefilled",
          "modal=add-custom-connector" in r.text and "connectorUrl=https%3A%2F%2Fexample.test%2Fmcp" in r.text)
    check("key page greets by first name and stays uncached",
          "You're in, Carol!" in t and "no-store" in r.headers.get("cache-control", ""))
    home = client.get("/")
    check("landing page leads to the key", home.status_code == 200 and 'href="/get-key"' in home.text)

    if FAILURES:
        print(f"\n{len(FAILURES)} SIGNING-FLOW TEST(S) FAILED")
        sys.exit(1)
    print("\nALL SIGNING-FLOW TESTS PASSED")


if __name__ == "__main__":
    main()
