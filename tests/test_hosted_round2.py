#!/usr/bin/env python3
"""Round-2 hosted tests: background retention sweep (independent of
requests), generated-output sweep, the friendly 410 download-expiry page,
and the new tools working end-to-end over real HTTP MCP.

Starts hosted_server.py as a subprocess against a temp workdir.
Run:  .venv/bin/python tests/test_hosted_round2.py
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

PORT = 8942
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "r2-test-token"
WORK = tempfile.mkdtemp(prefix="dsigner-hosted-r2-")
OLD = time.time() - 2 * 3600  # 2 hours ago
FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def plant(path, age_seconds):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"%PDF-1.4 planted\n")
    t = time.time() - age_seconds
    os.utime(path, (t, t))


def http_get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_health(proc, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with {proc.returncode}")
        try:
            status, _ = http_get(BASE + "/health")
            if status == 200:
                return
        except Exception:
            pass
        time.sleep(0.4)
    raise RuntimeError("server did not become healthy")


async def mcp_calls():
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    def no_env_proxy_factory(headers=None, timeout=None, auth=None):
        # The sandbox exports proxy variables httpx cannot parse; the test
        # server is on loopback, so build the client without env lookups.
        return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth,
                                 trust_env=False, follow_redirects=True)

    results = {}
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with streamablehttp_client(BASE + "/mcp", headers=headers,
                                      httpx_client_factory=no_env_proxy_factory) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            results["tools"] = sorted(t.name for t in tools.tools)

            # Absolute paths inside the workdir (a real client would take
            # these from list_files, which returns workdir-prefixed paths).
            r = await session.call_tool("sign_pdf", {
                "input_path": os.path.join(WORK, "sample-contract.pdf"),
                "output_path": os.path.join(WORK, "signed-r2.pdf"),
                "name": "Alex Example",
                "anchor": "Signature:",
            })
            results["sign_text"] = r.content[0].text
            results["sign_error"] = r.isError

            r = await session.call_tool("list_form_fields",
                                        {"pdf_path": os.path.join(WORK, "intake-form.pdf")})
            results["fields_text"] = r.content[0].text

            r = await session.call_tool("fill_form", {
                "pdf_path": os.path.join(WORK, "intake-form.pdf"),
                "fields_json": json.dumps({"Full name": "Alex Example",
                                           "Agree": True}),
                "output_path": os.path.join(WORK, "intake-filled.pdf"),
            })
            results["fill_text"] = r.content[0].text
            results["fill_error"] = r.isError
    return results


def main():
    # ---- workdir: demo files + a form fixture + planted uploads/downloads
    shutil.copy(os.path.join(ROOT, "demo-files", "sample-contract.pdf"),
                os.path.join(WORK, "sample-contract.pdf"))
    shutil.copy(os.path.join(ROOT, "demo-files", "signature.png"),
                os.path.join(WORK, "signature.png"))
    # form fixture (built inline — importing test_round2 would run its tests)
    from reportlab.pdfgen import canvas
    form_path = os.path.join(WORK, "intake-form.pdf")
    c = canvas.Canvas(form_path, pagesize=(612, 792))
    c.setFont("Helvetica", 11)
    c.drawString(72, 680, "Full name:")
    c.acroForm.textfield(name="Full name", x=150, y=668, width=300, height=20)
    c.drawString(72, 630, "I agree:")
    c.acroForm.checkbox(name="Agree", x=150, y=622, size=16, fieldFlags="")
    c.save()

    plant(os.path.join(WORK, "uploads", "old-upload.pdf"), 2 * 3600)
    plant(os.path.join(WORK, "uploads", "fresh-upload.pdf"), 60)
    uid_old = "a" * 32
    plant(os.path.join(WORK, "d", uid_old, "old-result.pdf"), 2 * 3600)

    env = dict(os.environ)
    env.update({
        "MCP_HTTP_TOKEN": TOKEN,
        "PORTAL_PASSWORD": "r2-portal-pw",
        "PORTAL_SECRET": "r2-portal-secret",
        "MCP_ALLOWED_HOSTS": "127.0.0.1",
        "MCP_WORKDIR": WORK,
        "PORT": str(PORT),
        "PORTAL_COOKIE_SECURE": "0",
        "DS_SWEEP_INTERVAL_SECONDS": "2",
        "MCP_PUBLIC_BASE_URL": BASE,
    })
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "hosted_server.py")],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        wait_health(proc)

        # ---- startup sweep (no portal/download requests were made) ----
        check("startup sweep removed old upload",
              not os.path.exists(os.path.join(WORK, "uploads", "old-upload.pdf")))
        check("startup sweep kept fresh upload",
              os.path.exists(os.path.join(WORK, "uploads", "fresh-upload.pdf")))
        check("startup sweep removed old download copy",
              not os.path.exists(os.path.join(WORK, "d", uid_old, "old-result.pdf")))
        check("demo files survive the sweep",
              os.path.exists(os.path.join(WORK, "sample-contract.pdf"))
              and os.path.exists(os.path.join(WORK, "signature.png")))

        # ---- background sweep: plant an old generated output AFTER startup
        gen = os.path.join(WORK, "signed-earlier.pdf")
        plant(gen, 2 * 3600)
        deadline = time.time() + 15
        while time.time() < deadline and os.path.exists(gen):
            time.sleep(0.5)
        check("background sweep removed old generated output (no requests)",
              not os.path.exists(gen))
        check("demo files still survive after background sweeps",
              os.path.exists(os.path.join(WORK, "sample-contract.pdf")))

        # ---- /d/ expiry behaviour ----
        status, body = http_get(BASE + "/d/" + "b" * 32 + "/gone.pdf")
        text = body.decode("utf-8", "replace")
        check("unknown uuid -> HTTP 410", status == 410, f"(got {status})")
        check("410 page carries the expiry message",
              "This download link has expired" in text
              and "ask your assistant to create the file again" in text)
        status, _ = http_get(BASE + "/d/not-a-uuid/gone.pdf")
        check("malformed uuid -> HTTP 404", status == 404, f"(got {status})")

        # ---- auth gate still closed ----
        status, _ = http_get(BASE + "/mcp")
        check("/mcp without token -> 401", status == 401, f"(got {status})")

        # ---- tools over real HTTP MCP ----
        results = asyncio.run(mcp_calls())
        print("tools over HTTP:", results["tools"])
        check("HTTP tool list includes the form tools",
              "fill_form" in results["tools"]
              and "list_form_fields" in results["tools"])
        print("sign over HTTP:", results["sign_text"])
        check("HTTP anchor sign succeeded", not results["sign_error"])
        url = None
        for line in results["sign_text"].splitlines():
            if "/d/" in line:
                url = line.rsplit(" ", 1)[-1].strip()
        check("HTTP sign returned a download URL", bool(url), f"(url={url})")
        if url:
            status, body = http_get(url)
            check("download URL serves the signed PDF",
                  status == 200 and body[:5] == b"%PDF-",
                  f"(status {status}, {len(body)} bytes)")

        print("list_form_fields over HTTP:", results["fields_text"])
        check("HTTP field listing names the fields",
              "Full name" in results["fields_text"]
              and "Agree" in results["fields_text"])
        print("fill over HTTP:", results["fill_text"])
        check("HTTP fill_form succeeded", not results["fill_error"])
        furl = None
        for line in results["fill_text"].splitlines():
            if "/d/" in line:
                furl = line.rsplit(" ", 1)[-1].strip()
        if furl:
            status, body = http_get(furl)
            tmp = os.path.join(WORK, "fetched-filled.pdf")
            with open(tmp, "wb") as f:
                f.write(body)
            from pypdf import PdfReader
            got = PdfReader(tmp).get_fields()
            check("fetched filled PDF carries the values",
                  status == 200
                  and got["Full name"].get("/V") == "Alex Example"
                  and got["Agree"].get("/V") not in (None, "/Off"),
                  f"(status {status})")
        else:
            check("HTTP fill returned a download URL", False)
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        tail = "\n".join(out.splitlines()[-5:])
        print("--- server log tail ---\n" + tail)

    print()
    if FAILURES:
        print("FAILURES:", FAILURES)
        sys.exit(1)
    print("ALL HOSTED ROUND-2 TESTS PASSED")
    print("workdir:", WORK)


if __name__ == "__main__":
    main()
