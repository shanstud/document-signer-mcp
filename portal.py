#!/usr/bin/env python3
"""File portal for the hosted Document Signer (multi-user, round 4).

Routes (mounted by hosted_server.py next to the MCP app):
  GET  /health                 open readiness check
  GET  /files                  login form, or the file manager when signed in
  POST /files/login            owner password, OR a user's email + personal key
  POST /files/logout
  POST /files/upload           PDF / PNG / JPG up to 20 MB
  GET  /files/download/{name}  download one of YOUR uploaded files
  POST /files/delete/{name}    delete one of YOUR uploaded files
  POST /files/delete-all       delete every one of YOUR uploaded files
  GET  /files/out/{name}       download one of YOUR signed / finished files
  POST /files/undo/{name}      take off a signature placed by mistake
  POST /files/requests/{id}/cancel   cancel a signing link you sent
  GET  /files/requests/{id}/file     download the signed copy of a request

The owner signs in with the portal password (env PORTAL_PASSWORD) and sees
$MCP_WORKDIR/uploads, as before. Everyone else signs in with the email and
personal key they got from /get-key (see users.py) and sees only their own
workspace folder, $MCP_WORKDIR/users/<user_id>/uploads — the same folder
their MCP tools are confined to. Sessions are HMAC-signed cookies keyed by
env PORTAL_SECRET and carry the identity ("owner" or the user id).

Uploads auto-delete RETENTION_SECONDS after upload; downloads expire at
exactly the same age at access time, independent of the sweeps.
"""
import base64, hashlib, hmac, html, os, time
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

import users as users_mod

WORKDIR = os.environ.get("MCP_WORKDIR", "")
UPLOAD_DIR = os.path.join(WORKDIR, "uploads") if WORKDIR else ""
# Public download copies written by the MCP tools (see _public_download_url
# in document_signer_mcp.py): owner copies at <workdir>/d/<uuid>/<filename>,
# user copies at <workdir>/users/<user_id>/d/<uuid>/<filename>; both served
# at /d/... and recorded in <workdir>/downloads.json.
DL_DIR = os.path.join(WORKDIR, "d") if WORKDIR else ""
PORTAL_PASSWORD = os.environ.get("PORTAL_PASSWORD", "")
PORTAL_SECRET = os.environ.get("PORTAL_SECRET", "")
RETENTION_SECONDS = 3600
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg"}
COOKIE_NAME = "ds_portal"
COOKIE_SECURE = os.environ.get("PORTAL_COOKIE_SECURE", "1") != "0"
# Path prefix the MCP tools see, relative to the server's working directory
DISPLAY_PREFIX = os.path.relpath(WORKDIR, os.getcwd()) if WORKDIR else ""


def _sign(value: str) -> str:
    return hmac.new(PORTAL_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()


def _make_session(kind: str, identity: str) -> str:
    payload = f"{kind}:{identity}:{int(time.time()) + 12 * 3600}"  # 12h sessions
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + _sign(payload)


def _session_info(cookie: str | None) -> tuple[str, str] | None:
    """(kind, identity) for a valid session cookie, else None.
    kind is "owner" (identity "owner") or "user" (identity = user id)."""
    if not cookie or "." not in cookie:
        return None
    try:
        b64, sig = cookie.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(b64.encode()).decode()
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    parts = payload.split(":")
    if len(parts) != 3:
        return None
    kind, identity, expiry = parts
    try:
        if int(expiry) <= int(time.time()):
            return None
    except ValueError:
        return None
    if kind == "owner" and identity == "owner":
        return ("owner", "owner")
    if kind == "user" and identity.startswith("u_"):
        return ("user", identity)
    return None


def _csrf_token(cookie: str) -> str:
    return _sign("csrf:" + cookie)


def _authed(request: Request) -> bool:
    return _session_info(request.cookies.get(COOKIE_NAME, "")) is not None


def _check_csrf(request: Request, form) -> bool:
    cookie = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(form.get("csrf", ""), _csrf_token(cookie))


def _dir_for(request: Request) -> str:
    """The uploads folder this session may see: the owner's shared portal
    uploads, or the signed-in user's own workspace uploads."""
    info = _session_info(request.cookies.get(COOKIE_NAME, ""))
    if info and info[0] == "user":
        return os.path.join(users_mod.ensure_user_dirs(info[1]), "uploads")
    return UPLOAD_DIR


def _prefix_for(request: Request) -> str:
    """How file paths are shown for use in Claude: owner paths carry the
    workdir display prefix; user paths are workspace-relative."""
    info = _session_info(request.cookies.get(COOKIE_NAME, ""))
    if info and info[0] == "user":
        return "uploads/"
    return f"{DISPLAY_PREFIX}/uploads/"


def _outputs_for(request: Request) -> str:
    """The finished-files folder (signed copies, created PDFs) this session
    may see: the owner's outputs/, or the signed-in user's own."""
    info = _session_info(request.cookies.get(COOKIE_NAME, ""))
    if info and info[0] == "user":
        return os.path.join(users_mod.ensure_user_dirs(info[1]), "outputs")
    return os.path.join(WORKDIR, "outputs") if WORKDIR else ""


class _as_session:
    """Run Document Signer helpers as the signed-in person (same workspace
    and same request ownership as their Claude connector)."""

    def __init__(self, request: Request):
        self.info = _session_info(request.cookies.get(COOKIE_NAME, ""))

    def __enter__(self):
        import document_signer_mcp as dsm
        self.dsm = dsm
        if self.info and self.info[0] == "user":
            root = users_mod.ensure_user_dirs(self.info[1])
            self.tok = dsm.set_user_context(self.info[1], root, root)
        else:
            self.tok = dsm.set_user_context("owner", "", WORKDIR)
        return dsm

    def __exit__(self, *exc):
        self.dsm.reset_user_context(self.tok)
        return False


def _output_abspath(dirpath: str, name: str) -> str | None:
    """A finished file by its exact name — only names actually in the
    folder, never a path."""
    if not dirpath or not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    try:
        if name not in os.listdir(dirpath):
            return None
    except OSError:
        return None
    path = os.path.join(dirpath, name)
    return path if os.path.isfile(path) else None


def _flash(request: Request) -> str:
    msg = request.query_params.get("m", "")
    return (f'<p class="ok">{html.escape(msg[:300])}</p>' if msg else "")


def _sweep_dir(path: str, cutoff: float) -> None:
    if not path or not os.path.isdir(path):
        return
    for name in os.listdir(path):
        fpath = os.path.join(path, name)
        try:
            if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff:
                os.remove(fpath)
        except OSError:
            pass


def _sweep_uuid_dir(base: str, cutoff: float) -> None:
    """Delete download copies under <base>/<uuid>/ once every file in the
    uuid folder is older than the retention window."""
    if not base or not os.path.isdir(base):
        return
    for uid in os.listdir(base):
        dpath = os.path.join(base, uid)
        if not os.path.isdir(dpath):
            continue
        try:
            files = [os.path.join(dpath, n) for n in os.listdir(dpath)
                     if os.path.isfile(os.path.join(dpath, n))]
            if all(os.path.getmtime(f) < cutoff for f in files):
                for f in files:
                    os.remove(f)
                os.rmdir(dpath)
        except OSError:
            pass


def sweep_downloads() -> None:
    """Delete expired public download copies — the owner's <workdir>/d tree
    (per-user d/ trees are swept by sweep_user_workspaces)."""
    _sweep_uuid_dir(DL_DIR, time.time() - RETENTION_SECONDS)


def sweep_uploads() -> None:
    """Delete owner uploads older than the retention window."""
    sweep_downloads()
    _sweep_dir(UPLOAD_DIR, time.time() - RETENTION_SECONDS)


def sweep_user_workspaces() -> None:
    """Delete expired files from every user's workspace (uploads, outputs
    and download copies) and from the owner's outputs/ folder — everything
    on the hosted service lives for one hour."""
    if not WORKDIR:
        return
    cutoff = time.time() - RETENTION_SECONDS
    _sweep_dir(os.path.join(WORKDIR, "outputs"), cutoff)
    base = os.path.join(WORKDIR, "users")
    if not os.path.isdir(base):
        return
    for user_id in os.listdir(base):
        root = os.path.join(base, user_id)
        if not os.path.isdir(root):
            continue
        _sweep_dir(os.path.join(root, "uploads"), cutoff)
        _sweep_dir(os.path.join(root, "outputs"), cutoff)
        _sweep_uuid_dir(os.path.join(root, "d"), cutoff)


def list_uploads(dirpath: str | None = None, tool_prefix: str | None = None) -> list[dict]:
    """Files in an uploads folder, oldest-listing format shared by the
    portal page and the owner's list_files. Defaults to the owner's."""
    sweep_uploads()
    dirpath = UPLOAD_DIR if dirpath is None else dirpath
    tool_prefix = f"{DISPLAY_PREFIX}/uploads/" if tool_prefix is None else tool_prefix
    out = []
    if dirpath and os.path.isdir(dirpath):
        for name in sorted(os.listdir(dirpath)):
            path = os.path.join(dirpath, name)
            if os.path.isfile(path):
                out.append({
                    "name": name,
                    "size": os.path.getsize(path),
                    "age_min": max(0, int((time.time() - os.path.getmtime(path)) / 60)),
                    "tool_path": f"{tool_prefix}{name}",
                })
    return out


def _safe_name(raw: str) -> str | None:
    name = os.path.basename(raw or "").strip()
    name = "".join(c for c in name if c.isalnum() or c in "._- ").replace(" ", "_")
    if not name or name.startswith("."):
        return None
    if os.path.splitext(name)[1].lower() not in ALLOWED_EXT:
        return None
    return name


def _unique_path(dirpath: str, name: str) -> str:
    base, ext = os.path.splitext(name)
    candidate, n = name, 2
    while os.path.exists(os.path.join(dirpath, candidate)):
        candidate = f"{base}-{n}{ext}"
        n += 1
    return os.path.join(dirpath, candidate)


_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — Files</title>
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}}
h1{{font-size:1.3rem}} .card{{border:1px solid #d5dbe3;border-radius:10px;padding:1rem;margin:1rem 0}}
table{{width:100%;border-collapse:collapse}} td,th{{padding:.4rem;border-bottom:1px solid #e5e9ee;text-align:left;font-size:.92rem}}
code{{background:#f0f2f5;padding:.1rem .3rem;border-radius:4px}} button{{cursor:pointer}}
.note{{font-size:.85rem;color:#68707c}} .err{{color:#b3261e}}
.ok{{background:#eef7f1;color:#14351f;border-radius:8px;padding:.6rem .8rem}}
h2{{font-size:1.05rem;margin:.2rem 0 .6rem}} .tag{{font-size:.78rem;padding:.1rem .45rem;border-radius:20px;background:#eef1f5}}
.tag.signed{{background:#e3f4ea;color:#14532d}} .tag.declined{{background:#fde8e7;color:#8c1d18}}
.tag.waiting{{background:#fff4dc;color:#7a4b00}} td form{{display:inline}}</style></head>
<body><h1>Document Signer — your documents</h1>{body}</body></html>"""


def _login_page(error: str = "", email: str = "") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    # Keep the email the person typed, so a wrong key doesn't mean retyping it.
    email_value = html.escape(email, quote=True)
    body = f"""{err}<div class="card"><form method="post" action="/files/login">
    <label>Your email<br><input type="email" name="email" value="{email_value}"
    autocomplete="email" style="width:100%;padding:.5rem;margin:.4rem 0"></label>
    <label>Your personal key<br><input type="password" name="password" required
    autocomplete="current-password" style="width:100%;padding:.5rem;margin:.4rem 0"></label>
    <button type="submit" style="padding:.5rem 1rem">Sign in</button></form>
    <p class="note">Use the email and free personal key you got from
    <a href="/get-key">the key page</a>. No key yet? It takes a minute to get one.
    Owner: just enter the portal password in the key box.</p></div>"""
    return HTMLResponse(_PAGE.format(body=body))


async def files_page(request: Request) -> HTMLResponse:
    if not _authed(request):
        return _login_page()
    csrf = _csrf_token(request.cookies.get(COOKIE_NAME, ""))
    rows = ""
    for f in list_uploads(_dir_for(request), _prefix_for(request)):
        rows += (f"<tr><td>{html.escape(f['name'])}<br><code>{html.escape(f['tool_path'])}</code></td>"
                 f"<td>{f['size'] // 1024} KB<br>{f['age_min']} min ago</td>"
                 f"<td><a href=\"/files/download/{html.escape(f['name'])}\">Download</a> "
                 f"<form method=\"post\" action=\"/files/delete/{html.escape(f['name'])}\" style=\"display:inline\">"
                 f"<input type=\"hidden\" name=\"csrf\" value=\"{csrf}\"><button type=\"submit\">Delete</button></form></td></tr>")
    if not rows:
        rows = '<tr><td colspan="3">No uploaded files right now.</td></tr>'
    session = _session_info(request.cookies.get(COOKIE_NAME, ""))
    stats_link = ""
    if session and session[0] == "owner":
        stats_link = ('<div class="card"><p class="note">Owner: '
                      '<a href="/stats">activation stats</a> '
                      '(counts only, no document data).</p></div>')
    outdir = _outputs_for(request)
    orows = ""
    with _as_session(request) as dsm:
        outs = []
        if outdir and os.path.isdir(outdir):
            for name in os.listdir(outdir):
                path = os.path.join(outdir, name)
                if os.path.isfile(path) and not name.startswith("."):
                    outs.append((os.path.getmtime(path), name, path))
        for mtime, name, path in sorted(outs, reverse=True):
            q = quote(name)
            undo = ""
            if name.lower().endswith(".pdf") and dsm.can_undo(path):
                undo = (f'<form method="post" action="/files/undo/{q}" '
                        f'onsubmit="return confirm(\'Take the signature off {html.escape(name, quote=True)}? '
                        f'You get back the copy from before it was signed.\')">'
                        f'<input type="hidden" name="csrf" value="{csrf}">'
                        f'<button type="submit">Undo signature</button></form>')
            age = max(0, int((time.time() - mtime) / 60))
            orows += (f"<tr><td>{html.escape(name)}</td><td>{age} min ago</td>"
                      f'<td><a href="/files/out/{q}">Download</a> {undo}</td></tr>')
        reqs = dsm.my_requests()
    if not orows:
        orows = '<tr><td colspan="3">Nothing yet. Files you sign or create appear here.</td></tr>'
    rrows = ""
    for r in reqs:
        rid = html.escape(r["id"])
        if r["status"] == "signed":
            state = '<span class="tag signed">Signed</span>'
            who = html.escape(r["signed_name"] or r["signer"])
            act = (f'<a href="/files/requests/{rid}/file">Download signed copy</a>'
                   if r["signed_file"] else "")
        elif r["status"] == "declined":
            state = '<span class="tag declined">Declined</span>'
            who = html.escape(r["declined_name"] or r["signer"])
            note = (f'<br><span class="note">“{html.escape(r["decline_reason"])}”</span>'
                    if r["decline_reason"] else "")
            who += note
            act = '<span class="note">Fix it and send a new request.</span>'
        else:
            state = '<span class="tag waiting">Waiting</span>'
            who = html.escape(r["signer"])
            act = (f'<form method="post" action="/files/requests/{rid}/cancel" '
                   f'onsubmit="return confirm(\'Cancel this link? It stops working right away.\')">'
                   f'<input type="hidden" name="csrf" value="{csrf}">'
                   f'<button type="submit">Cancel link</button></form>'
                   f'<br><span class="note">expires in about {r["hours_left"]} h</span>')
        rrows += (f"<tr><td>{html.escape(r['document'])}<br>{state}</td>"
                  f"<td>{who}</td><td>{act}</td></tr>")
    if not rrows:
        rrows = '<tr><td colspan="3">No signing links right now.</td></tr>'
    body = f"""{_flash(request)}
    <div class="card"><h2>Sent for signing</h2>
    <table><tr><th>Document</th><th>Signer</th><th></th></tr>{rrows}</table>
    <p class="note">Links last 72 hours. Once someone has signed, their signature can't be removed —
    cancel and send a fresh copy instead.</p></div>
    <div class="card"><h2>Your signed and created files</h2>
    <table><tr><th>File</th><th>Made</th><th></th></tr>{orows}</table>
    <p class="note">Signed the wrong line? <b>Undo signature</b> gives you back the copy from
    before (works for an hour, while that copy is kept). Files are deleted after 1 hour.</p></div>
    <div class="card"><h2>Upload</h2><form method="post" action="/files/upload" enctype="multipart/form-data">
    <input type="hidden" name="csrf" value="{csrf}">
    <label>Upload a PDF or signature image (max 20 MB)<br>
    <input type="file" name="file" accept=".pdf,.png,.jpg,.jpeg" required style="margin:.4rem 0"></label>
    <button type="submit" style="padding:.5rem 1rem">Upload</button></form>
    <p class="note">Uploaded files are deleted automatically after 1 hour. In Claude, use the grey path shown for each file.</p></div>
    <div class="card"><h2>Uploaded files</h2><table><tr><th>File</th><th>Size / age</th><th></th></tr>{rows}</table>
    <form method="post" action="/files/delete-all" style="margin-top:.6rem">
    <input type="hidden" name="csrf" value="{csrf}"><button type="submit">Delete all files</button></form></div>
    {stats_link}
    <form method="post" action="/files/logout"><button type="submit">Sign out</button></form>"""
    return HTMLResponse(_PAGE.format(body=body))


def _is_owner_password(secret: str) -> bool:
    """True when `secret` is the portal password. Compared as bytes so a
    non-ASCII entry can never raise, and with both sides trimmed so a stray
    space from copy-paste (or in the Fly secret) does not lock the owner out."""
    owner = PORTAL_PASSWORD.strip()
    return bool(owner and secret) and hmac.compare_digest(secret.encode(), owner.encode())


async def login(request: Request):
    form = await request.form()
    email = (form.get("email", "") or "").strip()
    # Trim the key / password too: a space picked up when pasting is the
    # most common reason a correct key is refused.
    secret = (form.get("password", "") or "").strip()
    kind = identity = None
    # The owner password works whether or not something was typed in the
    # email box, so the owner can't be refused just for filling in an email.
    if _is_owner_password(secret):
        kind, identity = "owner", "owner"
    elif email:
        user = users_mod.verify_email_key(email, secret)
        if user:
            kind, identity = "user", user["id"]
    if kind:
        resp = RedirectResponse("/files", status_code=303)
        resp.set_cookie(COOKIE_NAME, _make_session(kind, identity), max_age=12 * 3600,
                        httponly=True, samesite="lax", secure=COOKIE_SECURE)
        return resp
    # Say what to try next instead of one generic message.
    if not email and not PORTAL_PASSWORD.strip():
        error = ("Owner sign-in isn't set up on this server. Sign in with your email "
                 "and your personal key from the key page.")
    elif not email:
        error = ("That isn't the portal password. If you aren't the owner, enter your "
                 "email and your personal key instead.")
    else:
        error = ("That email and key don't match. Check that you're using the key "
                 "for this email, or get a new key from the key page.")
    return _login_page(error, email)


async def logout(request: Request):
    resp = RedirectResponse("/files", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


async def upload(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    file = form.get("file")
    if file is None or not getattr(file, "filename", ""):
        return RedirectResponse("/files", status_code=303)
    name = _safe_name(file.filename)
    if not name:
        return PlainTextResponse(
            "Only .pdf, .png, .jpg or .jpeg files are accepted.", status_code=400)
    dirpath = _dir_for(request)
    os.makedirs(dirpath, exist_ok=True)
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        return PlainTextResponse("File is over the 20 MB limit.", status_code=400)
    with open(_unique_path(dirpath, name), "wb") as fh:
        fh.write(data)
    return RedirectResponse("/files", status_code=303)


def _upload_abspath(dirpath: str, name: str) -> str | None:
    safe = _safe_name(name)
    if not safe or not dirpath:
        return None
    path = os.path.realpath(os.path.join(dirpath, safe))
    if os.path.dirname(path) != os.path.realpath(dirpath):
        return None
    return path if os.path.isfile(path) else None


_EXPIRED_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — file expired</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}
.card{border:1px solid #d5dbe3;border-radius:10px;padding:1rem 1.2rem;margin:1rem 0}
a{color:#1e40af}</style></head>
<body><h1>This file has expired</h1>
<div class="card"><p>Uploaded files are deleted one hour after upload &mdash;
this one is past that hour, so it can no longer be downloaded.</p>
<p><a href="/files">Back to your files</a></p></div>
</body></html>"""


async def download(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    path = _upload_abspath(_dir_for(request), request.path_params["name"])
    if not path:
        return PlainTextResponse("not found", status_code=404)
    if time.time() - os.path.getmtime(path) > RETENTION_SECONDS:
        # Access expires at exactly 60 minutes from upload, independent of
        # the sweep: the file may still be on disk, but it is already dead.
        return HTMLResponse(_EXPIRED_PAGE, status_code=410)
    return FileResponse(path, filename=os.path.basename(path))


async def delete_one(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    path = _upload_abspath(_dir_for(request), request.path_params["name"])
    if path:
        os.remove(path)
    return RedirectResponse("/files", status_code=303)


async def delete_all(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    dirpath = _dir_for(request)
    if dirpath and os.path.isdir(dirpath):
        for name in os.listdir(dirpath):
            try:
                os.remove(os.path.join(dirpath, name))
            except OSError:
                pass
    return RedirectResponse("/files", status_code=303)


async def download_output(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    path = _output_abspath(_outputs_for(request), request.path_params["name"])
    if not path:
        return PlainTextResponse("not found", status_code=404)
    if time.time() - os.path.getmtime(path) > RETENTION_SECONDS:
        return HTMLResponse(_EXPIRED_PAGE, status_code=410)
    return FileResponse(path, filename=os.path.basename(path))


async def undo_output(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    path = _output_abspath(_outputs_for(request), request.path_params["name"])
    if not path:
        return RedirectResponse("/files?m=" + quote("That file is gone (files last an hour)."),
                                status_code=303)
    with _as_session(request) as dsm:
        try:
            dsm._internal_call(dsm.undo_signature, path)
            msg = (f"Signature taken off: {os.path.basename(path)} was deleted and the "
                   f"copy from before it was signed is back in your list.")
        except ValueError as e:
            msg = str(e)
        msg = dsm._scrub(msg)  # while still signed in as them: no server paths
    return RedirectResponse("/files?m=" + quote(msg[:280]), status_code=303)


async def cancel_request(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    with _as_session(request) as dsm:
        msg = dsm.cancel_request_by_id(request.path_params["rid"])
    return RedirectResponse("/files?m=" + quote(msg[:280]), status_code=303)


async def request_file(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    with _as_session(request) as dsm:
        rows = [r for r in dsm.my_requests() if r["id"] == request.path_params["rid"]]
    if not rows or not rows[0]["signed_file"]:
        return PlainTextResponse("not found", status_code=404)
    path = rows[0]["signed_file"]
    resp = FileResponse(path, filename=os.path.basename(path), media_type="application/pdf")
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def health(request: Request):
    return PlainTextResponse("ok")


def portal_routes() -> list:
    return [
        Route("/health", health, methods=["GET"]),
        Route("/files", files_page, methods=["GET"]),
        Route("/files/login", login, methods=["POST"]),
        Route("/files/logout", logout, methods=["POST"]),
        Route("/files/upload", upload, methods=["POST"]),
        Route("/files/download/{name}", download, methods=["GET"]),
        Route("/files/delete/{name}", delete_one, methods=["POST"]),
        Route("/files/delete-all", delete_all, methods=["POST"]),
        Route("/files/out/{name}", download_output, methods=["GET"]),
        Route("/files/undo/{name}", undo_output, methods=["POST"]),
        Route("/files/requests/{rid}/cancel", cancel_request, methods=["POST"]),
        Route("/files/requests/{rid}/file", request_file, methods=["GET"]),
    ]
