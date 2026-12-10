#!/usr/bin/env python3
"""Hosted users never see the server's folders in a tool result or error.

Every tool is called as a hosted user; the results and error messages must
show short paths ("outputs/x.pdf") and never the workdir. The owner and
local mode keep full paths.

Run: .venv/bin/python tests/test_hosted_paths.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

WORK = tempfile.mkdtemp(prefix="dsigner-paths-")
os.environ["MCP_WORKDIR"] = WORK
os.environ["MCP_PUBLIC_BASE_URL"] = "https://example.test"
os.environ["DS_RATE_LIMIT_PER_MIN"] = "1000"

import document_signer_mcp as ds  # noqa: E402

FAILURES = []


def check(label, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", label, extra)
    if not cond:
        FAILURES.append(label)


def text_of(result):
    return result[0] if isinstance(result, list) else result


def err_of(fn, *a, **k):
    try:
        fn(*a, **k)
    except ValueError as e:
        return str(e)
    return ""


DOC = "# Test\n\nBody text.\n\nSignature: ____________________\n\nDate: ____________\n"


def main():
    user_ws = os.path.join(WORK, "users", "u_paths")
    os.makedirs(user_ws)
    tok = ds.set_user_context("u_paths", user_ws, user_ws)
    seen = []
    try:
        seen.append(ds.create_pdf(DOC, "a.pdf"))
        seen.append(ds.pdf_info("outputs/a.pdf"))
        seen.append(ds.find_signature_spots("outputs/a.pdf"))
        seen.append(text_of(ds.sign_pdf("outputs/a.pdf", "a-signed.pdf", name="Pat Example",
                                        anchor="Signature:", page="1")))
        seen.append(text_of(ds.sign_pdf("outputs/a.pdf", "", name="Pat Example",
                                        anchor="Signature:", page="1", dry_run=True)))
        seen.append(ds.merge_pdfs(["outputs/a.pdf", "outputs/a-signed.pdf"], "both.pdf"))
        seen.append(ds.split_pdf("outputs/both.pdf", "p1.pdf", pages="1"))
        seen.append(ds.list_form_fields("outputs/a.pdf"))
        seen.append(ds.save_my_signature(name="Pat Example"))
        seen.append(ds.request_signature("outputs/a-signed.pdf", "Sam", anchor="Signature:",
                                         page="1"))
        seen.append(ds.signature_requests())
        errors = [
            err_of(ds.pdf_info, "outputs/missing.pdf"),
            err_of(ds.sign_pdf, "outputs/missing.pdf", "x.pdf", name="Pat"),
            err_of(ds.create_pdf, DOC, "a.pdf"),
            err_of(ds.merge_pdfs, ["outputs/a.pdf"], "outputs/a.pdf"),
            err_of(ds.sign_pdf, "/etc/passwd", "x.pdf", name="Pat"),
            err_of(ds.fill_form, "outputs/missing.pdf", json.dumps({"a": "b"})),
        ]
    finally:
        ds.reset_user_context(tok)

    for i, msg in enumerate(seen):
        check(f"result {i + 1} shows no server folders", WORK not in msg, msg[:100])
    for i, msg in enumerate(errors):
        check(f"error {i + 1} shows no server folders", msg and WORK not in msg, msg[:100])
    check("results use short workspace paths", "outputs/a-signed.pdf" in seen[3], seen[3][:120])

    # The owner keeps full paths (useful for administering the server).
    tok = ds.set_user_context("owner", "", WORK)
    try:
        out = text_of(ds.sign_pdf(os.path.join(user_ws, "outputs", "a.pdf"),
                                  os.path.join(WORK, "owner.pdf"), name="Owner",
                                  anchor="Signature:", page="1"))
        check("owner still sees full paths", WORK in out, out[:100])
    finally:
        ds.reset_user_context(tok)

    # Owner's MCP_WORKDIR is demo-files/, but the hosted process runs one
    # level above it. Chaining create -> inspect -> sign must accept the
    # exact key returned by create_pdf and the documented outputs/ alias.
    tok = ds.set_user_context("owner", "", WORK)
    try:
        created = ds.create_pdf(DOC, "owner-handoff.pdf")
        check("owner create returns a reusable workspace key",
              created.startswith("Created outputs/owner-handoff.pdf "), created[:120])
        try:
            info = ds.pdf_info("outputs/owner-handoff.pdf")
            spots = ds.find_signature_spots("outputs/owner-handoff.pdf")
            signed = text_of(ds.sign_pdf("outputs/owner-handoff.pdf",
                                         "outputs/owner-handoff-signed.pdf",
                                         name="Owner Test", anchor="Signature:", page="1",
                                         add_summary_page=False))
            check("owner short path chains through inspect, find and sign",
                  "page(s)" in info and "Signature" in spots and "Signed" in signed)
            check("explicit output is placed under owner's workdir",
                  os.path.isfile(os.path.join(WORK, "outputs", "owner-handoff-signed.pdf")))
            check("owner signing result uses only the short workspace key",
                  "-> outputs/owner-handoff-signed.pdf " in signed and WORK not in signed,
                  signed.splitlines()[0])
            check("owner can inspect the exact returned signing key",
                  "1 page(s)" in ds.pdf_info(signed.split("-> ", 1)[1].split(" (", 1)[0]))
            os.makedirs(os.path.join(WORK, "outputs", "nested"))
            multiple = text_of(ds.sign_pdf(
                os.path.join(WORK, "outputs", "owner-handoff.pdf"),
                os.path.join(WORK, "outputs", "nested", "owner-placements.pdf"),
                name="Owner Test", placements=json.dumps([{"page": 1, "anchor": "Signature:"}]),
                add_summary_page=False))
            check("owner multi-placement result preserves a reusable nested key",
                  "-> outputs/nested/owner-placements.pdf " in multiple and WORK not in multiple
                  and "1 page(s)" in ds.pdf_info("outputs/nested/owner-placements.pdf"),
                  multiple.splitlines()[0])
        except ValueError as e:
            check("owner short path chains through inspect, find and sign", False, str(e))
    finally:
        ds.reset_user_context(tok)

    if FAILURES:
        print(f"\n{len(FAILURES)} HOSTED-PATH TEST(S) FAILED")
        sys.exit(1)
    print("\nALL HOSTED-PATH TESTS PASSED")


if __name__ == "__main__":
    main()
