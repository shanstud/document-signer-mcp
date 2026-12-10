#!/usr/bin/env python3
"""Growth-instrumentation tests (panel growth-plan condition 1).

Spins up hosted_server.py on a loopback port with a temp workdir and
proves the activation measurement end to end:

- issuing a key for a NEW email increments stats.json keys_issued_total;
  issuing for a second email increments again; RE-issuing for the same
  email does not double-count
- a user's first tool call sets first_tool_call_at once (a second call
  does not move it) and records the current ISO week in active_weeks
- a FAILED sign/fill sets nothing; a successful sign sets
  first_successful_sign_at and a successful fill sets
  first_successful_fill_at (and a repeat success does not move them)
- the owner-only /stats readout shows the right counts, including the
  "active in 2 or more separate weeks" derivation; anonymous visitors
  and regular user sessions are refused (403)
- hosted signing counts complete PDFs, including recipient submissions;
  failed, previewed, repeated-request, and owner signing do not count
- weekly active accounts are unique within the current UTC ISO week
- privacy: stats.json holds ONLY aggregate counters; users.json gains only the
  four activation fields — no filename, signer name or form value from
  any document ever lands in either file

Run: .venv/bin/python tests/test_stats.py
"""
import asyncio
import datetime
import json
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

PORT = 8947
BASE = f"http://127.0.0.1:{PORT}"
OWNER_TOKEN = "owner-token-st"
PORTAL_PW = "portal-pw-st"

WORK = tempfile.mkdtemp(prefix="dsigner-st-")
FAILURES = []

SIGN_NAME = "Carol Signername"          # deliberately != the account name
FILL_VALUE = "ZZZ Fill Value 12345"     # must never appear in any store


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
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path, pagesize=(612, 792))
    c.setFont("Helvetica", 13)
    c.drawString(72, 720, "Intake form")
    c.setFont("Helvetica", 11)
    c.drawString(72, 680, "Full name:")
    c.acroForm.textfield(name="Full name", x=150, y=668, width=300, height=20)
    c.drawString(72, 560, "Signature:")
    c.line(150, 558, 460, 558)
    c.save()


def _no_proxy_factory(headers=None, timeout=None, auth=None):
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


def load_users(workdir):
    with open(os.path.join(workdir, "users.json")) as f:
        return json.load(f)["users"]


def user_for(workdir, email):
    for u in load_users(workdir):
        if u["email"] == email:
            return u
    raise KeyError(email)


def load_stats(workdir):
    path = os.path.join(workdir, "stats.json")
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        return json.load(f)


def stat_value(page_text, label):
    m = re.search(re.escape(label) +
                  r'</td><td class="n"><strong>(\d+)</strong>', page_text)
    return int(m.group(1)) if m else None


def week_key_now():
    iso = datetime.datetime.now(datetime.timezone.utc).isocalendar()
    return f"{iso[0]:04d}-W{iso[1]:02d}"


async def main():
    workdir = os.path.join(WORK, "workdir")
    os.makedirs(workdir)
    fixtures = os.path.join(WORK, "fixtures")
    os.makedirs(fixtures)
    contract = os.path.join(fixtures, "contract.pdf")
    make_contract(contract)
    form_pdf = os.path.join(fixtures, "form.pdf")
    make_form_pdf(form_pdf)
    with open(contract, "rb") as f:
        contract_bytes = f.read()
    with open(form_pdf, "rb") as f:
        form_bytes = f.read()
    with open(os.path.join(workdir, "sample-contract.pdf"), "wb") as f:
        f.write(contract_bytes)

    env = dict(os.environ)
    env.update({
        "MCP_HTTP_TOKEN": OWNER_TOKEN,
        "MCP_WORKDIR": workdir,
        "PORTAL_PASSWORD": PORTAL_PW,
        "PORTAL_SECRET": "st-secret",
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

            # ---- /stats is owner-only ----
            r = await http.get(BASE + "/stats")
            check("GET /stats anonymous -> 403", r.status_code == 403,
                  f"status={r.status_code}")

            # ---- key issuance counting ----
            async def issue(name, email, current_key=""):
                r = await http.post(BASE + "/get-key",
                                    data={"name": name, "email": email, "current_key": current_key})
                m = re.search(r"(dsk_[A-Za-z0-9_\-]+)", r.text)
                return r, (m.group(1) if m else None)

            r, token_c = await issue("Carol C", "carol@example.com")
            check("Carol issued a key", r.status_code == 200 and bool(token_c))
            st = load_stats(workdir)
            check("stats.json created with keys_issued_total == 1",
                  st == {"keys_issued_total": 1}, f"got {st}")
            r, token_d = await issue("Dave D", "dave@example.com")
            check("Dave issued a key", r.status_code == 200 and bool(token_d))
            check("second new email -> keys_issued_total == 2",
                  load_stats(workdir) == {"keys_issued_total": 2})
            r, token_c2 = await issue("Carol C", "carol@example.com", token_c)
            check("re-issue gives Carol a fresh key",
                  r.status_code == 200 and bool(token_c2) and token_c2 != token_c)
            check("re-issue does NOT double-count",
                  load_stats(workdir) == {"keys_issued_total": 2})
            token_c = token_c2

            # ---- Carol uploads + first tool call ----
            carol_portal = await portal_client("carol@example.com", token_c)
            await portal_upload(carol_portal, "carol-contract.pdf", contract_bytes)
            await portal_upload(carol_portal, "carol-form.pdf", form_bytes)

            dave = user_for(workdir, "dave@example.com")
            check("Dave has no activation fields yet",
                  "first_tool_call_at" not in dave)

            async with session(token_c) as sc:
                res = await call(sc, "pdf_info",
                                 input_path="uploads/carol-contract.pdf")
            check("Carol's pdf_info succeeded", "carol-contract.pdf" in res,
                  res[:100])
            carol = user_for(workdir, "carol@example.com")
            t_call = carol.get("first_tool_call_at")
            check("first tool call set first_tool_call_at",
                  isinstance(t_call, float) and t_call > 0, f"got {t_call}")
            check("current ISO week recorded in active_weeks",
                  carol.get("active_weeks") == [week_key_now()],
                  f"got {carol.get('active_weeks')}")

            async with session(token_c) as sc:
                await call(sc, "pdf_info", input_path="uploads/carol-contract.pdf")
            carol = user_for(workdir, "carol@example.com")
            check("second tool call does NOT move first_tool_call_at",
                  carol.get("first_tool_call_at") == t_call)
            check("active_weeks still has exactly one entry",
                  carol.get("active_weeks") == [week_key_now()])

            # ---- failed sign / fill set nothing ----
            async with session(token_c) as sc:
                res = await call(sc, "sign_pdf",
                                 input_path="uploads/no-such-file.pdf",
                                 output_path="nope.pdf", name=SIGN_NAME,
                                 anchor="Signature:")
            check("signing a missing file failed",
                  "Signed page" not in res, res[:100])
            async with session(token_c) as sc:
                res = await call(sc, "fill_form",
                                 pdf_path="uploads/carol-form.pdf",
                                 fields_json='{"No Such Field": "x"}')
            check("filling an unknown field failed",
                  "Unknown field name" in res, res[:120])
            carol = user_for(workdir, "carol@example.com")
            check("failed sign did NOT set first_successful_sign_at",
                  "first_successful_sign_at" not in carol)
            check("failed fill did NOT set first_successful_fill_at",
                  "first_successful_fill_at" not in carol)

            check("failed signing/filling do not count a signed document",
                  load_stats(workdir).get("documents_signed_total", 0) == 0)

            # ---- successful sign / fill set their timestamps once ----
            async with session(token_c) as sc:
                res = await call(sc, "sign_pdf",
                                 input_path="uploads/carol-contract.pdf",
                                 output_path="carol-signed.pdf",
                                 name=SIGN_NAME, anchor="Signature:")
            check("Carol's sign succeeded", res.startswith("Signed page 1 of 1"),
                  res.split("\n")[0])
            carol = user_for(workdir, "carol@example.com")
            t_sign = carol.get("first_successful_sign_at")
            check("successful sign set first_successful_sign_at",
                  isinstance(t_sign, float) and t_sign >= t_call,
                  f"got {t_sign}")

            async with session(token_c) as sc:
                res = await call(sc, "fill_form",
                                 pdf_path="uploads/carol-form.pdf",
                                 fields_json=json.dumps(
                                     {"Full name": FILL_VALUE}),
                                 output_path="carol-filled.pdf")
            check("Carol's fill succeeded", res.startswith("Filled 1 field(s)"),
                  res[:100])
            carol = user_for(workdir, "carol@example.com")
            t_fill = carol.get("first_successful_fill_at")
            check("successful fill set first_successful_fill_at",
                  isinstance(t_fill, float) and t_fill >= t_call,
                  f"got {t_fill}")

            async with session(token_c) as sc:
                res = await call(sc, "sign_pdf",
                                 input_path="uploads/carol-contract.pdf",
                                 output_path="carol-signed-2.pdf",
                                 name=SIGN_NAME, anchor="Signature:")
            check("Carol's second sign succeeded",
                  res.startswith("Signed page 1 of 1"))
            carol = user_for(workdir, "carol@example.com")
            check("second sign does NOT move first_successful_sign_at",
                  carol.get("first_successful_sign_at") == t_sign)

            check("two successful signs, including repeat account, count twice",
                  load_stats(workdir).get("documents_signed_total") == 2)

            async with session(token_c) as sc:
                out = await call(sc, "request_signature",
                                 input_path="uploads/carol-contract.pdf",
                                 signer_name="Test Recipient", anchor="Signature:")
            token = re.search(r"/sign/([0-9a-f]{64})", out).group(1)
            check("creating request does not add a signing",
                  load_stats(workdir).get("documents_signed_total") == 2)
            response = await http.post(BASE + "/sign/" + token, data={"name": "S", "agree": "1"})
            check("invalid recipient submission does not add a signing",
                  "done=1" not in response.headers.get("location", "")
                  and load_stats(workdir).get("documents_signed_total") == 2)
            response = await http.post(BASE + "/sign/" + token,
                                       data={"name": "Test Recipient", "agree": "1", "tz": "UTC"})
            check("successful recipient submission adds one signing",
                  "done=1" in response.headers.get("location", "")
                  and load_stats(workdir).get("documents_signed_total") == 3)
            await http.post(BASE + "/sign/" + token,
                            data={"name": "Test Recipient", "agree": "1", "tz": "UTC"})
            check("resubmitting an already signed request does not count again",
                  load_stats(workdir).get("documents_signed_total") == 3)

            # ---- owner activity creates no user record ----
            async with session(OWNER_TOKEN) as so:
                await call(so, "list_files")
                owner_result = await call(so, "sign_pdf", input_path=os.path.join(workdir, "sample-contract.pdf"),
                                          output_path="owner-signed.pdf", name="Test Owner",
                                          anchor="Signature:")
            check("owner sign succeeds without adding a count",
                  "Signed page" in owner_result
                  and load_stats(workdir).get("documents_signed_total") == 3, owner_result[:100])
            check("still exactly 2 accounts after owner activity",
                  len(load_users(workdir)) == 2)

            # ---- /stats readout as the owner ----
            owner_client = httpx.AsyncClient(
                trust_env=False, timeout=30, follow_redirects=True)
            resp = await owner_client.post(BASE + "/files/login",
                                           data={"password": PORTAL_PW})
            check("owner portal login works", "your documents" in resp.text)
            r = await owner_client.get(BASE + "/stats")
            check("GET /stats as owner -> 200", r.status_code == 200,
                  f"status={r.status_code}")
            page = r.text
            check("stats: keys issued == 2",
                  stat_value(page, "Personal keys issued") == 2)
            check("stats: active accounts for this week == 1",
                  stat_value(page, "Active accounts this week (UTC)") == 1)
            check("stats: document successes == 3",
                  stat_value(page, "Documents signed since counting began") == 3)
            check("stats: accounts == 2",
                  stat_value(page, "Accounts on file") == 2)
            check("stats: keys with a tool call == 1",
                  stat_value(page, "Keys with at least one tool call") == 1)
            check("stats: keys with a successful signing == 1",
                  stat_value(page,
                             "Keys with at least one successful signing") == 1)
            check("stats: keys with a successful form fill == 1",
                  stat_value(page,
                             "Keys with at least one successful form fill") == 1)
            check("stats: keys active in 2+ weeks == 0",
                  stat_value(page,
                             "Keys active in 2 or more separate weeks") == 0)

            # ---- a regular user's session is refused ----
            r = await carol_portal.get(BASE + "/stats")
            check("GET /stats as a user -> 403", r.status_code == 403,
                  f"status={r.status_code}")

            # ---- 2+ weeks derivation (plant a second, older week) ----
            users = load_users(workdir)
            for u in users:
                if u["email"] == "carol@example.com":
                    u["active_weeks"] = sorted(
                        set(u.get("active_weeks", [])) | {"2020-W01"})
                else:
                    u["active_weeks"] = ["2020-W01"]
            with open(os.path.join(workdir, "users.json"), "w") as f:
                json.dump({"users": users}, f)
            r = await owner_client.get(BASE + "/stats")
            check("stats: keys active in 2+ weeks == 1 after planting",
                  stat_value(r.text,
                             "Keys active in 2 or more separate weeks") == 1)

            check("older-only activity does not count in the current week",
                  stat_value(r.text, "Active accounts this week (UTC)") == 1)

            # ---- privacy: nothing about documents in either store ----
            with open(os.path.join(workdir, "users.json")) as f:
                users_text = f.read()
            with open(os.path.join(workdir, "stats.json")) as f:
                stats_text = f.read()
            for secret in (SIGN_NAME, FILL_VALUE, "carol-contract.pdf",
                           "carol-form.pdf", "carol-signed", "carol-filled",
                           "Full name", "Test Recipient", token):
                check(f"stores contain no trace of {secret!r}",
                      secret not in users_text and secret not in stats_text)
            check("stats.json holds ONLY integer aggregate counters",
                  load_stats(workdir) == {"keys_issued_total": 2, "documents_signed_total": 3})
            carol = user_for(workdir, "carol@example.com")
            allowed = {"id", "name", "email", "key_hash", "created",
                       "key_created", "first_tool_call_at",
                       "first_successful_sign_at", "first_successful_fill_at",
                       "active_weeks"}
            check("Carol's record has only the expected fields",
                  set(carol.keys()) <= allowed,
                  f"extra: {set(carol.keys()) - allowed}")
            check("active_weeks entries are week buckets only",
                  all(re.fullmatch(r"\d{4}-W\d{2}", w)
                      for w in carol.get("active_weeks", [])))

    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        if FAILURES:
            print("\n---- server output (tail) ----")
            print("\n".join(out.splitlines()[-30:]))

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURE(S):", *FAILURES, sep="\n  ")
        sys.exit(1)
    print("ALL STATS CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
