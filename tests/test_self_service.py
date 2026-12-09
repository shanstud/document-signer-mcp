#!/usr/bin/env python3
"""Self-service on the website, no Claude needed.

- the person asked to sign can decline (with a note); the link then stops
  working, signing is refused, and the sender sees it with the note
- the sender's page (/files) lists their signing links with status, a
  Cancel button for waiting ones and a download for signed ones
- it lists their signed / created files with Download, and Undo signature
  for a file signed by mistake (gives back the copy from before)
- everything is per person: another user sees and can touch none of it;
  every change needs the page's CSRF token

Run: .venv/bin/python tests/test_self_service.py
"""
import html
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

WORK = tempfile.mkdtemp(prefix="dsigner-self-")
os.environ.update({
    "MCP_WORKDIR": WORK, "MCP_HTTP_TOKEN": "owner-token-self",
    "PORTAL_PASSWORD": "pw", "PORTAL_SECRET": "secret", "PORTAL_COOKIE_SECURE": "0",
    "MCP_ALLOWED_HOSTS": "testserver", "MCP_PUBLIC_BASE_URL": "https://example.test",
    "DS_RATE_LIMIT_PER_MIN": "1000",
})

import hosted_server as hs  # noqa: E402
import document_signer_mcp as ds  # noqa: E402
import users  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


DOC = """# Consent

1. **Payment.** $24,000.

**Alice Owner**, Member

By: ______________________________

Date: ____________________

**Sam Partner**, Member

Signature: ______________________________

Date: ____________________
"""


def as_user(user):
    root = users.ensure_user_dirs(user["id"])
    return ds.set_user_context(user["id"], root, root), root


def login(client, email, key):
    client.cookies.clear()
    r = client.post("/files/login", data={"email": email, "password": key})
    return r


def csrf_of(page_text):
    m = re.search(r'name="csrf" value="([0-9a-f]+)"', page_text)
    return m.group(1) if m else ""


def main():
    alice, alice_key = users.issue_key("Alice Owner", "alice@example.com")
    bob, bob_key = users.issue_key("Bob Other", "bob@example.com")
    client = TestClient(hs.app)

    tok, root = as_user(alice)
    try:
        ds.create_pdf(DOC, "consent.pdf")
        ds.sign_pdf("outputs/consent.pdf", "consent-signed.pdf", name="Alice Owner",
                    anchor="By:", page="1", add_summary_page=False)
        ds.sign_pdf("outputs/consent.pdf", "oops.pdf", name="Alice Owner",
                    anchor="Signature:", page="1", add_summary_page=False)
        out1 = ds.request_signature("outputs/consent-signed.pdf", "Sam Partner",
                                    anchor="Signature:", page="1")
        out2 = ds.request_signature("outputs/consent-signed.pdf", "Dee Clines",
                                    anchor="Signature:", page="1")
        out3 = ds.request_signature("outputs/consent-signed.pdf", "Cay Cancel",
                                    anchor="Signature:", page="1")
    finally:
        ds.reset_user_context(tok)
    check("the request result points the sender to the website",
          "https://example.test/files" in out1)
    t1, t2, t3 = (re.search(r"/sign/([0-9a-f]{64})", o).group(1) for o in (out1, out2, out3))

    # ---------------- the signer declines ----------------
    page = client.get(f"/sign/{t2}")
    check("signing page offers Decline", "Decline to sign" in page.text and f"/sign/{t2}/decline" in page.text)
    r = client.post(f"/sign/{t2}/decline", data={"name": "Dee Clines",
                                                 "reason": "Wrong amount in point 1"})
    t = html.unescape(r.text)
    check("declining shows a clear page", "You declined to sign" in t and "Wrong amount in point 1" in t)
    r = client.post(f"/sign/{t2}", data={"name": "Dee Clines", "agree": "1", "tz": "UTC"})
    check("a declined link can't be signed afterwards",
          "You declined to sign" in html.unescape(r.text)
          and ds.load_request(ds.request_dir_for_token(t2))["status"] == "declined")
    folder2 = ds.request_dir_for_token(t2)
    check("declining via the helper twice changes nothing",
          ds.decline_request(folder2, "X", "Y")["decline_reason"] == "Wrong amount in point 1")
    tok, _ = as_user(alice)
    try:
        st = ds.signature_requests()
        check("the sender sees the decline and the note in Claude",
              "declined by Dee Clines" in st and "Wrong amount in point 1" in st, st)
        check("cancel on a declined request explains it",
              "already declined" in ds.cancel_signature_request(signer_name="Dee"))
    finally:
        ds.reset_user_context(tok)
    client.post(f"/sign/{t1}", data={"name": "Sam Partner", "agree": "1", "tz": "UTC"})

    # ---------------- the sender's page ----------------
    r = login(client, "alice@example.com", alice_key)
    page = client.get("/files")
    t = html.unescape(page.text)
    csrf = csrf_of(page.text)
    check("the page lists the signing links with their status",
          "Sent for signing" in t and "Signed" in t and "Declined" in t and "Waiting" in t
          and "Cay Cancel" in t and "Wrong amount in point 1" in t)
    check("the page lists signed and created files",
          "consent-signed.pdf" in t and "oops.pdf" in t and "consent.pdf" in t)
    check("Undo is offered on signed files but not on the unsigned original",
          "/files/undo/oops.pdf" in page.text and "/files/undo/consent.pdf\"" not in page.text)
    dl = client.get("/files/out/oops.pdf")
    check("a signed file downloads", dl.status_code == 200 and dl.content.startswith(b"%PDF"))
    check("a path instead of a name is refused", client.get("/files/out/..%2Fusers.json").status_code == 404)

    sid = ds.load_request(ds.request_dir_for_token(t1))["id"]
    got = client.get(f"/files/requests/{sid}/file")
    check("the signed copy of a request downloads", got.status_code == 200 and got.content.startswith(b"%PDF"))

    r = client.post("/files/undo/oops.pdf", data={"csrf": "wrong"})
    check("undo without the page's token is refused", r.status_code == 403
          and os.path.isfile(os.path.join(root, "outputs", "oops.pdf")))
    r = client.post("/files/undo/oops.pdf", data={"csrf": csrf})
    t = html.unescape(r.text)
    check("Undo signature takes it off and says so",
          "Signature taken off" in t and not os.path.exists(os.path.join(root, "outputs", "oops.pdf"))
          and os.path.isfile(os.path.join(root, "outputs", "consent.pdf")), t[:200])
    check("no server folders in the message", WORK not in r.text)

    cid = ds.load_request(ds.request_dir_for_token(t3))["id"]
    r = client.post(f"/files/requests/{cid}/cancel", data={"csrf": csrf})
    check("Cancel link stops the link",
          "Cancelled the link" in html.unescape(r.text) and not ds.request_dir_for_token(t3))
    check("the cancelled link says so to the signer",
          "cancelled" in html.unescape(client.get(f"/sign/{t3}").text))
    r = client.post(f"/files/requests/{sid}/cancel", data={"csrf": csrf})
    check("a signed request can't be cancelled from the page",
          "Already signed" in html.unescape(r.text) and ds.request_dir_for_token(t1))

    # ---------------- another person sees and touches none of it ----------------
    login(client, "bob@example.com", bob_key)
    page = client.get("/files")
    t = html.unescape(page.text)
    bcsrf = csrf_of(page.text)
    check("another user's page shows none of it",
          "consent-signed.pdf" not in t and "Sam Partner" not in t and "No signing links" in t)
    check("another user can't download your file",
          client.get("/files/out/consent-signed.pdf").status_code == 404)
    check("another user can't download your signed request",
          client.get(f"/files/requests/{sid}/file").status_code == 404)
    r = client.post(f"/files/requests/{sid}/cancel", data={"csrf": bcsrf})
    check("another user can't cancel your request",
          "wasn't found" in html.unescape(r.text) and ds.request_dir_for_token(t1))
    r = client.post("/files/undo/consent-signed.pdf", data={"csrf": bcsrf})
    check("another user can't undo your signature",
          os.path.isfile(os.path.join(root, "outputs", "consent-signed.pdf")))
    client.cookies.clear()
    check("signed out: the page asks to sign in", "Sign in" in client.get("/files").text)

    if FAILURES:
        print(f"\n{len(FAILURES)} SELF-SERVICE TEST(S) FAILED")
        sys.exit(1)
    print("\nALL SELF-SERVICE TESTS PASSED")


if __name__ == "__main__":
    main()
