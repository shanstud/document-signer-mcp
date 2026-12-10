"""Exercise the isolated OAuth candidate through its HTTP MCP endpoint."""
import json
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
BASE = "https://signer-stage.example.test"
ISSUER = "https://identity.example.test/"
CLIENT = "claude-staging-test"
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def run(work):
    os.environ.update(
        MCP_HTTP_TOKEN="unused-owner-fixture", PORTAL_PASSWORD="test-portal-only",
        PORTAL_SECRET="test-session-only", MCP_ALLOWED_HOSTS="signer-stage.example.test",
        MCP_WORKDIR=work, MCP_PUBLIC_BASE_URL=BASE, DS_OAUTH_STAGE="1",
        DS_OAUTH_ISSUER=ISSUER, DS_OAUTH_CLIENT_ID=CLIENT,
    )
    import hosted_server as hs
    from oauth_stage import SCOPE, StageOAuth
    from pypdf import PdfReader

    try:
        StageOAuth.from_env("https://mcp.documentsigner.online", work)
    except ValueError:
        pass
    else:
        raise AssertionError("Staging mode must refuse the production origin")

    ks = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(PRIVATE.public_key()))
    key = jwt.PyJWK({**ks, "kid": "test-key", "alg": "RS256"})
    hs.OAUTH_STAGE._jwks.get_signing_keys = lambda: [key]

    def token(sub="google-oauth2|test-a", **updates):
        now = int(time.time())
        body = dict(iss=ISSUER, sub=sub, aud=BASE + "/mcp", azp=CLIENT,
                    scope=SCOPE, iat=now-1, exp=now+60, email="same@example.test")
        return jwt.encode({**body, **updates}, PRIVATE, algorithm="RS256",
                          headers={"kid": "test-key"})

    def rpc(http, method, args=None, bearer=None):
        hdrs = {"Accept": "application/json, text/event-stream"}
        if bearer:
            hdrs["Authorization"] = "Bearer " + bearer
        return http.post("/mcp", headers=hdrs,
                         json={"jsonrpc": "2.0", "id": 1, "method": method,
                               "params": args or {}})

    def payload(resp):
        assert resp.status_code == 200, (resp.status_code, resp.text)
        if resp.headers.get("content-type", "").startswith("application/json"):
            return resp.json()["result"]
        return json.loads(next(l[6:] for l in resp.text.splitlines()
                               if l.startswith("data: ")))["result"]

    def tool(http, bearer, tool_name, **args):
        return payload(rpc(http, "tools/call", {"name": tool_name, "arguments": args}, bearer))

    def messages(result):
        return " ".join(x.get("text", "") for x in result.get("content", []))

    def initialize(http, bearer=None):
        return rpc(http, "initialize", {"protocolVersion": "2025-03-26",
                   "capabilities": {}, "clientInfo": {"name": "staging-test", "version": "1"}},
                   bearer)

    with TestClient(hs.app, base_url=BASE) as http:
        challenge = initialize(http)
        assert challenge.status_code == 401
        assert BASE + "/.well-known/oauth-protected-resource/mcp" in challenge.headers["www-authenticate"]
        discovery = http.get("/.well-known/oauth-protected-resource/mcp").json()
        assert discovery["authorization_servers"] == [ISSUER]
        assert discovery["resource"] == BASE + "/mcp"
        assert discovery == http.get("/.well-known/oauth-protected-resource").json()
        assert http.post("/get-key").status_code in (404, 405)

        for wrong in [
            "unused-owner-fixture", token(exp=int(time.time())-20), token(aud=ISSUER),
            token(scope="openid"), token(azp="some-other-client"), token(iss=BASE + "/"),
            token(sub="test@clients", gty="client-credentials"),
        ]:
            assert initialize(http, wrong).status_code == 401

        a, b = token(), token(sub="google-oauth2|test-b")
        assert "serverInfo" in payload(initialize(http, a))
        annotations = {t["name"]: t["annotations"]
                       for t in payload(rpc(http, "tools/list", {}, a))["tools"]}
        assert all("readOnlyHint" in value and "destructiveHint" in value
                   for value in annotations.values())
        assert all(annotations[t]["destructiveHint"] for t in
                   ("undo_signature", "cancel_signature_request"))

        for bearer, file in [(a, "a.pdf"), (b, "b.pdf")]:
            result = tool(http, bearer, "create_pdf", output_path=file,
                          text="# Sample\n\nFor test only\n\nSignature: ____________________\n\nDate: ____________")
            assert not result.get("isError"), messages(result)

        def list_for(bearer):
            return messages(tool(http, bearer, "list_files"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert all("a.pdf" in s and "b.pdf" not in s for s in pool.map(list_for, [a]*4))
            assert all("b.pdf" in s and "a.pdf" not in s for s in pool.map(list_for, [b]*4))
            fa, fb = pool.submit(list_for, a), pool.submit(list_for, b)
            assert "b.pdf" not in fa.result() and "a.pdf" not in fb.result()
        assert "a.pdf" in list_for(token(email="changed@example.test"))
        assert tool(http, b, "pdf_info", input_path="outputs/a.pdf").get("isError")

        signed = tool(http, a, "sign_pdf", input_path="outputs/a.pdf",
                      output_path="signed.pdf", name="Jamie Example",
                      page="1", anchor="Signature:", add_summary_page=False)
        assert not signed.get("isError"), messages(signed)
        link = re.search(r"https://signer-stage\.example\.test/d/[^\s)]+", messages(signed)).group()
        assert http.get(link, headers={"Authorization": "Bearer " + b}).status_code == 404
        assert http.get(link, headers={"Authorization": "Bearer " + a}).content.startswith(b"%PDF")
        assert http.get(link).content.startswith(b"%PDF")  # existing capability-link behavior
        reg_path = Path(work) / "downloads.json"
        reg = json.loads(reg_path.read_text())
        for item in reg.values():
            item["created"] -= 3601
        reg_path.write_text(json.dumps(reg))
        assert http.get(link).status_code == 410

        users = json.loads((Path(work) / "users.json").read_text())["users"]
        assert len(users) == 2
        assert not any({"email", "name", "key_hash", "sub"} & set(u) for u in users)
        p = next(Path(work).glob("users/*/outputs/signed.pdf"))
        assert len(PdfReader(p).pages) == 1

    print("PASS: OAuth challenge, token checks, tool annotations, isolation, signing, download and expiry")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="doc-signer-oauth-stage-") as work:
        run(work)
