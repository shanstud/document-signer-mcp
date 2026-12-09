#!/usr/bin/env python3
"""Portal sign-in should be forgiving about the mistakes people actually make.

- the owner password works even if something was typed in the email box
- spaces pasted around the key or the owner password are ignored
- a user with email + key still signs in
- each failure says what to try next, and the typed email is kept
- with no PORTAL_PASSWORD set, the page says owner sign-in isn't set up

Run: .venv/bin/python tests/test_portal_login.py
"""
import html
import importlib
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def make_client(portal_password):
    """Fresh users/portal modules bound to a temp workdir and the given
    owner password, plus a TestClient over the portal routes."""
    workdir = tempfile.mkdtemp(prefix="dsigner-login-")
    os.environ["MCP_WORKDIR"] = workdir
    os.environ["PORTAL_PASSWORD"] = portal_password
    os.environ["PORTAL_SECRET"] = "test-secret"
    os.environ["PORTAL_COOKIE_SECURE"] = "0"
    import users
    import portal
    importlib.reload(users)
    importlib.reload(portal)
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    app = Starlette(routes=portal.portal_routes())
    return TestClient(app), users


def signed_in(resp):
    return resp.status_code == 200 and "Sign out" in resp.text


def main():
    client, users = make_client("owner-pw")
    _, key = users.issue_key("Alice", "alice@example.com")

    r = client.post("/files/login", data={"email": "", "password": "owner-pw"})
    check("owner signs in with no email", signed_in(r))
    client.cookies.clear()

    r = client.post("/files/login", data={"email": "zee@example.com", "password": "owner-pw"})
    check("owner signs in even with an email typed", signed_in(r))
    client.cookies.clear()

    r = client.post("/files/login", data={"email": "", "password": "  owner-pw \n"})
    check("owner password with pasted spaces still works", signed_in(r))
    client.cookies.clear()

    r = client.post("/files/login", data={"email": "alice@example.com", "password": key})
    check("user signs in with email + key", signed_in(r))
    client.cookies.clear()

    r = client.post("/files/login", data={"email": " Alice@Example.com ", "password": f" {key} "})
    check("user key with pasted spaces and email case still works", signed_in(r))
    client.cookies.clear()

    r = client.post("/files/login", data={"email": "alice@example.com", "password": "wrong"})
    check("wrong key is refused", not signed_in(r))
    check("wrong key says the email and key don't match", "email and key don" in html.unescape(r.text))
    check("typed email is kept after a failed sign-in", 'value="alice@example.com"' in html.unescape(r.text))

    r = client.post("/files/login", data={"email": "", "password": "wrong"})
    check("wrong owner password is refused", not signed_in(r))
    check("wrong owner password points users to email + key",
          "isn't the portal password" in html.unescape(r.text))

    r = client.post("/files/login", data={"email": "bob@example.com", "password": "owner-pw "})
    check("owner password beats an unknown email", signed_in(r))
    client.cookies.clear()

    # A server without an owner password: the owner gets a clear message.
    client2, _ = make_client("")
    r = client2.post("/files/login", data={"email": "", "password": "anything"})
    check("no PORTAL_PASSWORD: owner sign-in refused", not signed_in(r))
    check("no PORTAL_PASSWORD: page says owner sign-in isn't set up",
          "Owner sign-in isn't set up" in html.unescape(r.text))

    if FAILURES:
        print(f"\n{len(FAILURES)} PORTAL LOGIN TEST(S) FAILED")
        sys.exit(1)
    print("\nALL PORTAL LOGIN TESTS PASSED")


if __name__ == "__main__":
    main()
