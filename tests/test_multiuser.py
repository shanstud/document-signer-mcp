#!/usr/bin/env python3
"""Round-4 multi-user hosted tests.

Spins up hosted_server.py on a loopback port with a temp workdir and drives
it over HTTP (httpx with trust_env=False — the sandbox exports proxy vars
that would otherwise hijack loopback traffic):

- /get-key issues personal keys for user A and user B (endpoint tested
  directly); only the SHA-256 hash is stored; re-issuing revokes the old key
- A uploads via the portal (email + key login); A's file is invisible to
  B's list_files and B's portal; B cannot resolve A's download uuid with
  B's key (404, never the file); the owner key is unaffected
- quotas: >20 MB file error, >200 page error, 50 MB workspace error,
  60/minute rate-limit error — all human-readable
- bare output filename lands in the caller's outputs/ and its download
  link works
- a filled-then-signed PDF is flattened (fields no longer editable) and
  fill_form(flatten=true) flattens too
- tolerant anchor matching ("signature :" finds "Signature:")
- dry_run with >10 matches lists 10 and reports the total + bboxes
- path traversal out of the caller's workspace is refused

Run: .venv/bin/python tests/test_multiuser.py
"""
import asyncio
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamablehttp_client  # noqa: E402

PORT = 8944
BASE = f"http://127.0.0.1:{PORT}"
OWNER_TOKEN = "owner-token-mu"
PORTAL_PW = "portal-pw-mu"

WORK = tempfile.mkdtemp(prefix="dsigner-mu-")
FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def make_contract(path, label="Signature:"):
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path, pagesize=(612, 792))
    c.setFont("Helvetica", 13)
    c.drawString(72, 720, "Services agreement")
    c.setFont("Helvetica", 11)
    c.drawString(72, 640, "Both parties agree to the terms set out above.")
    c.drawString(72, 600, label)
    c.line(150, 598, 460, 598)
    c.save()


def make_form_pdf(path):
    """Form with a Required 'Full name' field, an 'Agree' checkbox and a
    signature label — for fill/flatten/sign tests."""
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path, pagesize=(612, 792))
    c.setFont("Helvetica", 13)
    c.drawString(72, 720, "Intake form")
    c.setFont("Helvetica", 11)
    c.drawString(72, 680, "Full name:")
    c.acroForm.textfield(name="Full name", x=150, y=668, width=300, height=20)
    c.drawString(72, 630, "I agree to the terms:")
    c.acroForm.checkbox(name="Agree", x=220, y=622, size=16, fieldFlags="")
    c.drawString(72, 560, "Signature:")
    c.line(150, 558, 460, 558)
    c.save()
    # reportlab can't set the Required flag reliably; set /Ff bit 2 via pypdf.
    from pypdf import PdfWriter
    from pypdf.generic import NameObject, NumberObject
    w = PdfWriter(clone_from=path)
    for ref in w._root_object["/AcroForm"]["/Fields"]:
        f = ref.get_object()
        if str(f.get("/T")) == "Full name":
            f[NameObject("/Ff")] = NumberObject(int(f.get("/Ff", 0) or 0) | 2)
    with open(path, "wb") as fh:
        w.write(fh)


def make_many_anchors(path, count=15):
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path, pagesize=(612, 792))
    c.setFont("Helvetica", 11)
    y = 740
    for _ in range(count):
        c.drawString(72, y, "Signature:")
        c.line(150, y - 2, 460, y - 2)
        y -= 44
    c.save()


def make_many_pages(path, count=201):
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path, pagesize=(612, 792))
    for i in range(count):
        c.setFont("Helvetica", 11)
        c.drawString(72, 720, f"Page {i + 1}")
        c.showPage()
    c.save()


def _no_proxy_factory(headers=None, timeout=None, auth=None):
    # The sandbox exports proxy variables httpx cannot parse; loopback
    # traffic must bypass them (same pattern as test_hosted_round2.py).
    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth,
                             trust_env=False)


@asynccontextmanager
async def session(token):
    async with streamablehttp_client(
            BASE + "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            httpx_client_factory=_no_proxy_factory) as (read, write, _):
        async with ClientSession(read, write) as sess:
            await sess.initialize()
            yield sess


async def call(sess, tool, **args):
    res = await sess.call_tool(tool, args)
    return "".join(getattr(c, "text", "") for c in res.content)


async def portal_client(email, key):
    """Log into the portal as a user (email + personal key)."""
    client = httpx.AsyncClient(trust_env=False, timeout=30, follow_redirects=True)
    resp = await client.post(BASE + "/files/login",
                             data={"email": email, "password": key})
    assert resp.status_code == 200 and "your documents" in resp.text, resp.status_code
    return client


async def portal_upload(client, filename, data: bytes):
    page = await client.get(BASE + "/files")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    resp = await client.post(
        BASE + "/files/upload",
        files={"file": (filename, data, "application/pdf")},
        data={"csrf": csrf})
    assert resp.status_code == 200, resp.status_code


def user_id_for(workdir, email):
    import json as _json
    with open(os.path.join(workdir, "users.json")) as f:
        for u in _json.load(f)["users"]:
            if u["email"] == email:
                return u["id"]
    raise KeyError(email)


async def main():
    workdir = os.path.join(WORK, "workdir")
    os.makedirs(workdir)
    fixtures = os.path.join(WORK, "fixtures")
    os.makedirs(fixtures)
    contract = os.path.join(fixtures, "contract.pdf")
    make_contract(contract)
    form_pdf = os.path.join(fixtures, "form.pdf")
    make_form_pdf(form_pdf)
    many_pdf = os.path.join(fixtures, "many.pdf")
    make_many_anchors(many_pdf)
    big_pages = os.path.join(fixtures, "big-pages.pdf")
    make_many_pages(big_pages)
    with open(contract, "rb") as f:
        contract_bytes = f.read()
    with open(form_pdf, "rb") as f:
        form_bytes = f.read()
    with open(many_pdf, "rb") as f:
        many_bytes = f.read()
    with open(big_pages, "rb") as f:
        big_pages_bytes = f.read()

    # Demo files live in the workdir root, like the production demo-files/.
    with open(os.path.join(workdir, "sample-contract.pdf"), "wb") as f:
        f.write(contract_bytes)

    env = dict(os.environ)
    env.update({
        "MCP_HTTP_TOKEN": OWNER_TOKEN,
        "MCP_WORKDIR": workdir,
        "PORTAL_PASSWORD": PORTAL_PW,
        "PORTAL_SECRET": "mu-secret",
        "PORTAL_COOKIE_SECURE": "0",
        "MCP_ALLOWED_HOSTS": f"127.0.0.1:{PORT}",
        "MCP_PUBLIC_BASE_URL": BASE,
        "PORT": str(PORT),
        "DS_SWEEP_INTERVAL_SECONDS": "3600",
    })
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "hosted_server.py")],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        # ---- wait for health ----
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            for _ in range(60):
                try:
                    if (await http.get(BASE + "/health")).status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            else:
                raise RuntimeError("server did not come up")

            # ---- /get-key flow ----
            page = await http.get(BASE + "/get-key")
            check("GET /get-key serves the form", page.status_code == 200
                  and 'name="email"' in page.text)

            async def issue(name, email, current_key=""):
                r = await http.post(BASE + "/get-key",
                                    data={"name": name, "email": email, "current_key": current_key})
                m = re.search(r"(dsk_[A-Za-z0-9_\-]+)", r.text)
                return r, (m.group(1) if m else None)

            r, token_a = await issue("Alice A", "alice@example.com")
            check("POST /get-key issues Alice a key", r.status_code == 200 and bool(token_a))
            check("key page is no-store", "no-store" in r.headers.get("cache-control", ""))
            r, token_b = await issue("Bob B", "bob@example.com")
            check("POST /get-key issues Bob a different key",
                  r.status_code == 200 and bool(token_b) and token_b != token_a)

            store = open(os.path.join(workdir, "users.json")).read()
            check("users.json stores no raw key",
                  token_a not in store and token_b not in store and "key_hash" in store)

            # ---- portal uploads (email + key) ----
            alice_portal = await portal_client("alice@example.com", token_a)
            await portal_upload(alice_portal, "alice-contract.pdf", contract_bytes)
            bob_portal = await portal_client("bob@example.com", token_b)
            await portal_upload(bob_portal, "bob-contract.pdf", contract_bytes)
            await portal_upload(bob_portal, "form.pdf", form_bytes)
            bob_files_page = await bob_portal.get(BASE + "/files")
            check("Bob's portal does not list Alice's file",
                  "alice-contract.pdf" not in bob_files_page.text
                  and "bob-contract.pdf" in bob_files_page.text)

            # ---- list_files isolation ----
            async with session(token_a) as sa:
                listing_a = await call(sa, "list_files")
            check("Alice's list_files shows her upload",
                  "uploads/alice-contract.pdf" in listing_a, listing_a.replace("\n", " | "))
            check("Alice's list_files hides Bob's files and the demo files",
                  "bob-contract.pdf" not in listing_a and "sample-contract" not in listing_a)
            async with session(token_b) as sb:
                listing_b = await call(sb, "list_files")
            check("Bob's list_files shows his uploads only",
                  "uploads/bob-contract.pdf" in listing_b
                  and "alice-contract.pdf" not in listing_b)

            # ---- owner unaffected ----
            async with session(OWNER_TOKEN) as so:
                listing_o = await call(so, "list_files")
            check("owner list_files still shows the demo file",
                  "sample-contract.pdf" in listing_o and "demo file" in listing_o)

            # ---- Alice signs with a BARE output name ----
            async with session(token_a) as sa:
                res = await call(sa, "sign_pdf", input_path="uploads/alice-contract.pdf",
                                 output_path="alice-signed.pdf", name="Alice A",
                                 anchor="Signature:")
            check("Alice's bare-name sign succeeded", res.startswith("Signed page 1 of 1"),
                  res.split("\n")[0])
            id_a = user_id_for(workdir, "alice@example.com")
            signed_path = os.path.join(workdir, "users", id_a, "outputs", "alice-signed.pdf")
            check("bare output landed in Alice's outputs/", os.path.isfile(signed_path))
            m = re.search(r"(http://127\.0\.0\.1:\d+/d/[0-9a-f]{32}/alice-signed\.pdf)", res)
            check("sign result carries a download URL", bool(m))
            dl_url = m.group(1)
            got = await http.get(dl_url)
            check("download link serves the file (no auth)", got.status_code == 200
                  and got.content[:4] == b"%PDF")
            got_b = await http.get(dl_url, headers={"Authorization": f"Bearer {token_b}"})
            check("Bob's key cannot resolve Alice's download uuid",
                  got_b.status_code in (404, 410) and got_b.content[:4] != b"%PDF",
                  f"status={got_b.status_code}")
            got_o = await http.get(dl_url, headers={"Authorization": f"Bearer {OWNER_TOKEN}"})
            check("owner key can resolve Alice's download link", got_o.status_code == 200)

            # ---- traversal is refused ----
            async with session(token_a) as sa:
                res = await call(sa, "sign_pdf", input_path="../../users.json",
                                 output_path="x.pdf", name="Alice A")
            check("relative traversal refused", "outside the allowed working directory" in res, res[:120])
            bob_file = os.path.join(workdir, "users",
                                    user_id_for(workdir, "bob@example.com"),
                                    "uploads", "bob-contract.pdf")
            async with session(token_a) as sa:
                res = await call(sa, "pdf_info", input_path=bob_file)
            check("Alice cannot open Bob's file by absolute path",
                  "outside the allowed working directory" in res, res[:120])

            # ---- tolerant anchor ----
            async with session(token_a) as sa:
                res = await call(sa, "sign_pdf", input_path="uploads/alice-contract.pdf",
                                 output_path="tolerant-signed.pdf", name="Alice A",
                                 anchor="signature :")
            check('tolerant anchor "signature :" signs', res.startswith("Signed page 1 of 1"),
                  res.split("\n")[0])

            # ---- dry_run with >10 matches ----
            await portal_upload(alice_portal, "many.pdf", many_bytes)
            async with session(token_a) as sa:
                res = await call(sa, "sign_pdf", input_path="uploads/many.pdf",
                                 name="Alice A", anchor="Signature:", dry_run=True)
            check("dry_run reports the total count", "15 match(es) in total" in res)
            check("dry_run lists exactly 10 matches", res.count("anchor ends at") == 10,
                  f"listed={res.count('anchor ends at')}")
            check("dry_run includes bounding boxes", "bbox=(" in res)
            check("dry_run notes the unlisted remainder", "and 5 more" in res)
            check("dry_run states the coordinate convention", "BOTTOM-LEFT" in res)

            # ---- form: required flag, fill, flatten-on-sign ----
            async with session(token_b) as sb:
                res = await call(sb, "list_form_fields", pdf_path="uploads/form.pdf")
            check("list_form_fields shows the required flag",
                  "Full name: text, required: yes" in res and "required: no" in res,
                  res.replace("\n", " | "))
            async with session(token_b) as sb:
                res = await call(sb, "fill_form", pdf_path="uploads/form.pdf",
                                 fields_json='{"Full name": "Roberta Signer", "Agree": true}')
            check("Bob's fill_form succeeded", res.startswith("Filled 2 field(s)"), res[:100])
            async with session(token_b) as sb:
                res = await call(sb, "sign_pdf", input_path="uploads/form-filled.pdf",
                                 output_path="form-signed.pdf", name="Roberta Signer",
                                 anchor="Signature:")
            check("signing a filled form reports the flattening",
                  "flattened into the page" in res, res[:220])
            id_b = user_id_for(workdir, "bob@example.com")
            out_path = os.path.join(workdir, "users", id_b, "outputs", "form-signed.pdf")
            from pypdf import PdfReader
            reader = PdfReader(out_path)
            check("signed output has no editable fields left",
                  not reader.get_fields())
            text = reader.pages[0].extract_text()
            check("flattened value is baked into the page text",
                  "Roberta Signer" in text)
            async with session(token_b) as sb:
                res = await call(sb, "fill_form", pdf_path="uploads/form.pdf",
                                 fields_json='{"Full name": "Flat Fiona"}',
                                 output_path="form-flat.pdf", flatten=True)
            check("fill_form(flatten=true) reports flattening", "no longer editable" in res,
                  res[:160])
            flat_path = os.path.join(workdir, "users", id_b, "outputs", "form-flat.pdf")
            check("fill_form(flatten=true) output has no fields",
                  not PdfReader(flat_path).get_fields())

            # ---- quotas ----
            # oversized input file (>20 MB), planted directly in Alice's uploads
            big_path = os.path.join(workdir, "users", id_a, "uploads", "big.pdf")
            with open(big_path, "wb") as f:
                f.truncate(21 * 1024 * 1024)
            async with session(token_a) as sa:
                res = await call(sa, "sign_pdf", input_path="uploads/big.pdf",
                                 output_path="big-signed.pdf", name="Alice A")
            check("oversized file -> clear 20 MB error", "20 MB per file" in res, res[:140])
            # page cap
            await portal_upload(bob_portal, "big-pages.pdf", big_pages_bytes)
            async with session(token_b) as sb:
                res = await call(sb, "sign_pdf", input_path="uploads/big-pages.pdf",
                                 output_path="bp-signed.pdf", name="Bob B")
            check("201-page document -> clear 200-page error",
                  "200 pages per operation" in res, res[:140])
            # storage cap: fresh user Dave with a planted 51 MB sparse file
            r, token_d = await issue("Dave D", "dave@example.com")
            dave_portal = await portal_client("dave@example.com", token_d)
            await portal_upload(dave_portal, "dave-contract.pdf", contract_bytes)
            id_d = user_id_for(workdir, "dave@example.com")
            with open(os.path.join(workdir, "users", id_d, "uploads", "filler.pdf"), "wb") as f:
                f.truncate(51 * 1024 * 1024)
            async with session(token_d) as sd:
                res = await call(sd, "sign_pdf", input_path="uploads/dave-contract.pdf",
                                 output_path="dave-signed.pdf", name="Dave D")
            check("full workspace -> clear 50 MB error", "50 MB limit" in res, res[:140])
            # rate limit: fresh user Carol, 61 cheap calls
            r, token_c = await issue("Carol C", "carol@example.com")
            texts = []
            async with session(token_c) as sc:
                for _ in range(62):
                    texts.append(await call(sc, "pdf_info", input_path="uploads/none.pdf"))
            check("61st call in a minute -> rate-limit error",
                  any("Rate limit reached" in t for t in texts[59:]),
                  texts[-1][:120])

            # ---- re-issue revokes the old key, workspace survives ----
            state_path = os.path.join(workdir, "users.json")
            before = open(state_path).read()
            for credential in ("", token_b):
                r, denied = await issue("Alice A", "alice@example.com", credential)
                check("unverified replacement rejected with no credential returned",
                      r.status_code == 403 and denied is None)
            check("unverified replacement leaves existing accounts unchanged",
                  open(state_path).read() == before)
            r, token_a2 = await issue("Alice A", "alice@example.com", token_a)
            check("re-issue returns a fresh key", bool(token_a2) and token_a2 != token_a)
            resp = await http.post(BASE + "/mcp", headers={"Authorization": f"Bearer {token_a}"},
                                   json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            check("old key is revoked (401)", resp.status_code == 401,
                  f"status={resp.status_code}")
            async with session(token_a2) as sa:
                listing_a2 = await call(sa, "list_files")
            check("new key sees the same workspace",
                  "uploads/alice-contract.pdf" in listing_a2)

            # ---- owner bare-name output lands in workdir/outputs ----
            demo_abs = os.path.join(workdir, "sample-contract.pdf")
            async with session(OWNER_TOKEN) as so:
                res = await call(so, "sign_pdf", input_path=demo_abs,
                                 output_path="owner-signed.pdf", name="Owner O",
                                 anchor="Signature:")
            check("owner bare-name output lands in outputs/",
                  os.path.isfile(os.path.join(workdir, "outputs", "owner-signed.pdf")),
                  res[:120])

            await alice_portal.aclose()
            await bob_portal.aclose()
            await dave_portal.aclose()
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
    if FAILURES:
        print("\nSERVER LOG TAIL:\n", "\n".join(out.splitlines()[-30:]))
        print(f"\n{len(FAILURES)} MULTI-USER TEST(S) FAILED")
        sys.exit(1)
    print("\nALL MULTI-USER TESTS PASSED")
    print("workdir:", workdir)


if __name__ == "__main__":
    asyncio.run(main())
