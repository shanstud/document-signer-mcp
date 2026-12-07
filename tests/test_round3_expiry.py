#!/usr/bin/env python3
"""Round-3 hosted test: download ACCESS expires at exactly 60 minutes,
independent of the retention sweep.

The background sweep runs every 5 minutes in production, so a copy
created at T can physically survive until ~T+65min. Access must not:
both the public /d/{uuid}/{filename} route and the portal's own
/files/download/{name} route must refuse (friendly 410) once the file
is older than RETENTION_SECONDS, even while it is still on disk.

To isolate access-expiry from sweeping, this test runs the server with
DS_SWEEP_INTERVAL_SECONDS=3600 (background sweep effectively off) and
plants files AFTER startup (so the startup sweep can't remove them).

Run:  .venv/bin/python tests/test_round3_expiry.py
"""
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

import tempfile

PORT = 8943
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "r3-test-token"
PORTAL_PW = "r3-portal-pw"
WORK = tempfile.mkdtemp(prefix="dsigner-hosted-r3-")
FAILURES = []
PAYLOAD = b"%PDF-1.4 round3 planted payload\n"


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def plant(path, age_seconds):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(PAYLOAD)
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


def portal_cookie():
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    body = urllib.parse.urlencode({"password": PORTAL_PW})
    conn.request("POST", "/files/login", body=body,
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    resp = conn.getresponse()
    resp.read()
    set_cookie = resp.getheader("Set-Cookie") or ""
    conn.close()
    if resp.status != 303 or "ds_portal=" not in set_cookie:
        raise RuntimeError(f"portal login failed: {resp.status} {set_cookie!r}")
    return set_cookie.split(";", 1)[0]


def main():
    env = dict(os.environ)
    env.update({
        "MCP_HTTP_TOKEN": TOKEN,
        "PORTAL_PASSWORD": PORTAL_PW,
        "PORTAL_SECRET": "r3-portal-secret",
        "MCP_ALLOWED_HOSTS": "127.0.0.1",
        "MCP_WORKDIR": WORK,
        "PORT": str(PORT),
        "PORTAL_COOKIE_SECURE": "0",
        "DS_SWEEP_INTERVAL_SECONDS": "3600",  # background sweep off: access must expire on its own
        "MCP_PUBLIC_BASE_URL": BASE,
    })
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "hosted_server.py")],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        wait_health(proc)

        # ---- plant AFTER startup so no sweep can have removed them ----
        uid_old, uid_new = "c" * 32, "d" * 32
        old_dl = os.path.join(WORK, "d", uid_old, "old-result.pdf")
        new_dl = os.path.join(WORK, "d", uid_new, "fresh-result.pdf")
        plant(old_dl, 61 * 60)   # 61 minutes old
        plant(new_dl, 10 * 60)   # 10 minutes old

        # ---- /d/ route: 61-minute-old copy -> 410, file still on disk ----
        status, body = http_get(f"{BASE}/d/{uid_old}/old-result.pdf")
        check("61-min-old /d/ copy -> HTTP 410", status == 410, f"(got {status})")
        check("410 page carries the expiry message",
              "This download link has expired" in body.decode("utf-8", "replace"))
        check("61-min-old /d/ copy still exists on disk after the 410",
              os.path.isfile(old_dl))

        # ---- /d/ route: 10-minute-old copy -> 200, exact bytes ----
        status, body = http_get(f"{BASE}/d/{uid_new}/fresh-result.pdf")
        check("10-min-old /d/ copy -> HTTP 200 with the planted bytes",
              status == 200 and body == PAYLOAD,
              f"(status {status}, {len(body)} bytes)")

        # ---- portal download route: same access-expiry rule ----
        old_up = os.path.join(WORK, "uploads", "old-upload.pdf")
        new_up = os.path.join(WORK, "uploads", "fresh-upload.pdf")
        plant(old_up, 61 * 60)
        plant(new_up, 5 * 60)
        cookie = portal_cookie()  # login itself performs no sweep

        status, body = http_get(f"{BASE}/files/download/old-upload.pdf",
                                headers={"Cookie": cookie})
        check("61-min-old portal upload -> HTTP 410", status == 410,
              f"(got {status})")
        check("portal 410 page says the file has expired",
              "This file has expired" in body.decode("utf-8", "replace"))
        check("61-min-old portal upload still exists on disk after the 410",
              os.path.isfile(old_up))

        status, body = http_get(f"{BASE}/files/download/fresh-upload.pdf",
                                headers={"Cookie": cookie})
        check("5-min-old portal upload -> HTTP 200 with the planted bytes",
              status == 200 and body == PAYLOAD,
              f"(status {status}, {len(body)} bytes)")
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
    print("ALL ROUND-3 EXPIRY TESTS PASSED")
    print("workdir:", WORK)


if __name__ == "__main__":
    main()
