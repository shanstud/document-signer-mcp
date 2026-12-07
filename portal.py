#!/usr/bin/env python3
"""Private file portal for the hosted Document Signer (single owner).

Routes (mounted by hosted_server.py next to the MCP app):
  GET  /health                 open readiness check
  GET  /files                  login form, or the file manager when signed in
  POST /files/login            password -> signed session cookie
  POST /files/logout
  POST /files/upload           PDF / PNG / JPG up to 20 MB
  GET  /files/download/{name}  download one uploaded file
  POST /files/delete/{name}    delete one uploaded file
  POST /files/delete-all       delete every uploaded file

Uploads live in $MCP_WORKDIR/uploads so the MCP tools can reach them.
Files auto-delete RETENTION_SECONDS after upload. The portal password is
separate from the MCP bearer token (env PORTAL_PASSWORD); sessions are
HMAC-signed cookies keyed by env PORTAL_SECRET.
"""
import base64, hashlib, hmac, html, os, time

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

WORKDIR = os.environ.get("MCP_WORKDIR", "")
UPLOAD_DIR = os.path.join(WORKDIR, "uploads") if WORKDIR else ""
# Public download copies written by the MCP tools (see _public_download_url
# in document_signer_mcp.py): <workdir>/d/<uuid>/<filename>, served at /d/...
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


def _make_session() -> str:
    payload = str(int(time.time()) + 12 * 3600)  # 12h sessions
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + _sign(payload)


def _session_valid(cookie: str | None) -> bool:
    if not cookie or "." not in cookie:
        return False
    try:
        b64, sig = cookie.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(b64.encode()).decode()
    except Exception:
        return False
    if not hmac.compare_digest(sig, _sign(payload)):
        return False
    return int(payload) > int(time.time())


def _csrf_token(cookie: str) -> str:
    return _sign("csrf:" + cookie)


def _authed(request: Request) -> bool:
    return _session_valid(request.cookies.get(COOKIE_NAME, ""))


def _check_csrf(request: Request, form) -> bool:
    cookie = request.cookies.get(COOKIE_NAME, "")
    return hmac.compare_digest(form.get("csrf", ""), _csrf_token(cookie))


def sweep_downloads() -> None:
    """Delete public download copies (<workdir>/d/<uuid>/...) once every file
    in the uuid folder is older than the retention window — the same 1-hour
    expiry uploads get. Empty uuid folders are removed too."""
    if not DL_DIR or not os.path.isdir(DL_DIR):
        return
    cutoff = time.time() - RETENTION_SECONDS
    for uid in os.listdir(DL_DIR):
        dpath = os.path.join(DL_DIR, uid)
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


def sweep_uploads() -> None:
    """Delete uploads older than the retention window."""
    sweep_downloads()
    if not UPLOAD_DIR or not os.path.isdir(UPLOAD_DIR):
        return
    cutoff = time.time() - RETENTION_SECONDS
    for name in os.listdir(UPLOAD_DIR):
        path = os.path.join(UPLOAD_DIR, name)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def list_uploads() -> list[dict]:
    sweep_uploads()
    out = []
    if UPLOAD_DIR and os.path.isdir(UPLOAD_DIR):
        for name in sorted(os.listdir(UPLOAD_DIR)):
            path = os.path.join(UPLOAD_DIR, name)
            if os.path.isfile(path):
                out.append({
                    "name": name,
                    "size": os.path.getsize(path),
                    "age_min": max(0, int((time.time() - os.path.getmtime(path)) / 60)),
                    "tool_path": f"{DISPLAY_PREFIX}/uploads/{name}",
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


def _unique_path(name: str) -> str:
    base, ext = os.path.splitext(name)
    candidate, n = name, 2
    while os.path.exists(os.path.join(UPLOAD_DIR, candidate)):
        candidate = f"{base}-{n}{ext}"
        n += 1
    return os.path.join(UPLOAD_DIR, candidate)


_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — Files</title>
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}}
h1{{font-size:1.3rem}} .card{{border:1px solid #d5dbe3;border-radius:10px;padding:1rem;margin:1rem 0}}
table{{width:100%;border-collapse:collapse}} td,th{{padding:.4rem;border-bottom:1px solid #e5e9ee;text-align:left;font-size:.92rem}}
code{{background:#f0f2f5;padding:.1rem .3rem;border-radius:4px}} button{{cursor:pointer}}
.note{{font-size:.85rem;color:#68707c}} .err{{color:#b3261e}}</style></head>
<body><h1>Document Signer — your files</h1>{body}</body></html>"""


def _login_page(error: str = "") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    body = f"""{err}<div class="card"><form method="post" action="/files/login">
    <label>Portal password<br><input type="password" name="password" required autofocus
    style="width:100%;padding:.5rem;margin:.4rem 0"></label>
    <button type="submit" style="padding:.5rem 1rem">Sign in</button></form>
    <p class="note">Private page for the owner of this Document Signer service.</p></div>"""
    return HTMLResponse(_PAGE.format(body=body))


async def files_page(request: Request) -> HTMLResponse:
    if not _authed(request):
        return _login_page()
    csrf = _csrf_token(request.cookies.get(COOKIE_NAME, ""))
    rows = ""
    for f in list_uploads():
        rows += (f"<tr><td>{html.escape(f['name'])}<br><code>{html.escape(f['tool_path'])}</code></td>"
                 f"<td>{f['size'] // 1024} KB<br>{f['age_min']} min ago</td>"
                 f"<td><a href=\"/files/download/{html.escape(f['name'])}\">Download</a> "
                 f"<form method=\"post\" action=\"/files/delete/{html.escape(f['name'])}\" style=\"display:inline\">"
                 f"<input type=\"hidden\" name=\"csrf\" value=\"{csrf}\"><button type=\"submit\">Delete</button></form></td></tr>")
    if not rows:
        rows = '<tr><td colspan="3">No uploaded files right now.</td></tr>'
    body = f"""
    <div class="card"><form method="post" action="/files/upload" enctype="multipart/form-data">
    <input type="hidden" name="csrf" value="{csrf}">
    <label>Upload a PDF or signature image (max 20 MB)<br>
    <input type="file" name="file" accept=".pdf,.png,.jpg,.jpeg" required style="margin:.4rem 0"></label>
    <button type="submit" style="padding:.5rem 1rem">Upload</button></form>
    <p class="note">Uploaded files are deleted automatically after 1 hour. In Claude, use the grey path shown for each file.</p></div>
    <div class="card"><table><tr><th>File</th><th>Size / age</th><th></th></tr>{rows}</table>
    <form method="post" action="/files/delete-all" style="margin-top:.6rem">
    <input type="hidden" name="csrf" value="{csrf}"><button type="submit">Delete all files</button></form></div>
    <form method="post" action="/files/logout"><button type="submit">Sign out</button></form>"""
    return HTMLResponse(_PAGE.format(body=body))


async def login(request: Request):
    form = await request.form()
    if PORTAL_PASSWORD and hmac.compare_digest(form.get("password", ""), PORTAL_PASSWORD):
        resp = RedirectResponse("/files", status_code=303)
        resp.set_cookie(COOKIE_NAME, _make_session(), max_age=12 * 3600,
                        httponly=True, samesite="lax", secure=COOKIE_SECURE)
        return resp
    return _login_page("Wrong password — try again.")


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
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        return PlainTextResponse("File is over the 20 MB limit.", status_code=400)
    with open(_unique_path(name), "wb") as fh:
        fh.write(data)
    return RedirectResponse("/files", status_code=303)


def _upload_abspath(name: str) -> str | None:
    safe = _safe_name(name)
    if not safe:
        return None
    path = os.path.realpath(os.path.join(UPLOAD_DIR, safe))
    if os.path.dirname(path) != os.path.realpath(UPLOAD_DIR):
        return None
    return path if os.path.isfile(path) else None


async def download(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    path = _upload_abspath(request.path_params["name"])
    if not path:
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(path, filename=os.path.basename(path))


async def delete_one(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    path = _upload_abspath(request.path_params["name"])
    if path:
        os.remove(path)
    return RedirectResponse("/files", status_code=303)


async def delete_all(request: Request):
    if not _authed(request):
        return RedirectResponse("/files", status_code=303)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("bad csrf", status_code=403)
    if UPLOAD_DIR and os.path.isdir(UPLOAD_DIR):
        for name in os.listdir(UPLOAD_DIR):
            try:
                os.remove(os.path.join(UPLOAD_DIR, name))
            except OSError:
                pass
    return RedirectResponse("/files", status_code=303)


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
    ]
