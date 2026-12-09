#!/usr/bin/env python3
"""Hosted entrypoint for the Document Signer MCP server — multi-user.

Same tools as document_signer_mcp.py, packaged for a public host (Render):
- MCP over streamable HTTP at /mcp on $PORT, bound to 0.0.0.0
- every /mcp request must carry a bearer key: the owner's $MCP_HTTP_TOKEN
  or a user's personal key from /get-key (users.py; only key hashes are
  stored). The resolved identity is pushed into the tools' request context
  (document_signer_mcp.set_user_context), so each caller is confined to
  their own workspace — users/<user_id>/ for users, $MCP_WORKDIR for the
  owner (backwards compatible with the original single-owner connection)
- hosted quotas per caller: 20 MB per file, 50 MB workspace, 200 pages per
  operation, 60 tool calls/minute (enforced in document_signer_mcp)
- DNS-rebinding protection stays ON, with $MCP_ALLOWED_HOSTS (comma-separated)
  added to the allowed Host values, plus loopback for health checks
- a file portal (portal.py) at /files: the owner signs in with the portal
  password; users sign in with their email + personal key and see only
  their own uploads. Uploads auto-delete after 1 hour
- a key-issuance page at /get-key: name + email -> a personal key, shown
  once, with Claude setup instructions. One active key per email
- a public landing page at / (no auth): logo, name, and links to /get-key,
  /files and the main site
- tool results include a public download URL (GET /d/{uuid}/{filename}) so
  chat users get their finished file back; copies live in the owner's
  <workdir>/d/ or the user's users/<id>/d/ and are recorded in
  downloads.json (uuid -> owner + creation time). Access is refused at
  exactly 60 minutes from creation whether or not the sweep has run yet,
  and a request carrying a DIFFERENT user's key never resolves the link
- a background task (started in the lifespan, every 5 minutes by default)
  sweeps expired uploads, download copies, user workspaces and generated
  outputs, so the 1-hour retention holds even when no requests are coming
  in; an expired or unknown download link returns a friendly 410 page
- one extra hosted-only tool, list_files, shows the CALLER's files only
- an owner-only activation readout at /stats (portal owner session):
  counts only — keys issued, and how many keys reached a first tool
  call, a first successful sign and a first successful form fill, plus
  repeat-week activity — from stats.json + the first-event timestamps
  in users.json (see stats.py). No document data is ever recorded

The stdio / Claude Desktop entrypoint (server.py) is unaffected.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TOKEN = os.environ.get("MCP_HTTP_TOKEN", "")
if not TOKEN:
    sys.exit("MCP_HTTP_TOKEN is required for hosted mode")
if not os.environ.get("PORTAL_PASSWORD") or not os.environ.get("PORTAL_SECRET"):
    sys.exit("PORTAL_PASSWORD and PORTAL_SECRET are required for hosted mode")

ALLOWED = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
if not ALLOWED:
    sys.exit("MCP_ALLOWED_HOSTS is required for hosted mode (comma-separated hostnames)")

# Tool results carry a public download URL for the finished file (served by
# the /d route below) so chat users can actually get their signed PDF back.
os.environ.setdefault("MCP_PUBLIC_BASE_URL", "https://mcp.documentsigner.online")
PUBLIC_BASE = os.environ["MCP_PUBLIC_BASE_URL"].rstrip("/")

import document_signer_mcp as dsm
import portal
import stats as stats_mod
import users as users_mod
from mcp.server.transport_security import TransportSecuritySettings


def _mins_left(path: str) -> int:
    import time as _time
    age_min = int((_time.time() - os.path.getmtime(path)) / 60)
    return max(0, 60 - age_min)


@dsm.mcp.tool(title="List files", annotations=dsm._annotations("List files", read_only=True))
def list_files() -> str:
    """List the files the PDF tools can open FOR YOU on this server, with
    the exact path to pass to pdf_info / sign_pdf / merge_pdfs / split_pdf,
    each file's size, and how long until it auto-deletes. On the hosted
    connector every user sees only their own files: uploads/ holds what
    was uploaded (through upload_file or the file portal), outputs/ holds
    finished files the tools made. (The owner additionally sees the bundled demo
    files.)"""
    # list_files doesn't pass through document_signer_mcp._gate_rate, so
    # note the caller's first tool call here (activation instrumentation).
    dsm._note_activation("call")
    user_id = dsm.current_user_id()
    if user_id and user_id != "owner":
        root = dsm.current_confine_root()
        lines = []
        for sub, label in (("uploads", "uploaded"), ("outputs", "output")):
            folder = os.path.join(root, sub)
            if os.path.isdir(folder):
                for name in sorted(os.listdir(folder)):
                    path = os.path.join(folder, name)
                    if os.path.isfile(path):
                        lines.append(
                            f"{sub}/{name} ({os.path.getsize(path) // 1024} KB, "
                            f"{label}, auto-deletes in ~{_mins_left(path)} min)")
        if not lines:
            return ("No files in your workspace yet. To add one, use upload_file "
                    "for a file from the chat, or create_pdf for a document "
                    "drafted in the chat. (People can also upload at "
                    f"{PUBLIC_BASE}/files with their email and personal key.)")
        return "\n".join(lines)
    lines = []
    workdir = os.environ.get("MCP_WORKDIR", "")
    prefix = portal.DISPLAY_PREFIX
    if workdir and os.path.isdir(workdir):
        for name in sorted(os.listdir(workdir)):
            path = os.path.join(workdir, name)
            if os.path.isfile(path):
                lines.append(f"{prefix}/{name} ({os.path.getsize(path) // 1024} KB, demo file)")
    for f in portal.list_uploads():
        left = max(0, 60 - f["age_min"])
        lines.append(f"{f['tool_path']} ({f['size'] // 1024} KB, uploaded, auto-deletes in ~{left} min)")
    outputs_dir = os.path.join(workdir, "outputs") if workdir else ""
    if outputs_dir and os.path.isdir(outputs_dir):
        for name in sorted(os.listdir(outputs_dir)):
            path = os.path.join(outputs_dir, name)
            if os.path.isfile(path):
                lines.append(f"{prefix}/outputs/{name} ({os.path.getsize(path) // 1024} KB, "
                             f"output, auto-deletes in ~{_mins_left(path)} min)")
    return "\n".join(lines) if lines else "No files available."


dsm.mcp.settings.transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=ALLOWED + ["127.0.0.1:*", "localhost:*"],
    allowed_origins=["https://claude.ai"] + [f"https://{h}" for h in ALLOWED if ":" not in h],
)
dsm.mcp.settings.host = "0.0.0.0"
dsm.mcp.settings.port = int(os.environ.get("PORT", "10000"))

import asyncio
import html
import json
import re
import time

import uvicorn
from contextlib import asynccontextmanager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse
from starlette.routing import Mount, Route

mcp_app = dsm.mcp.streamable_http_app()

_EXPIRED_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — link expired</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}
.card{border:1px solid #d5dbe3;border-radius:10px;padding:1rem 1.2rem;margin:1rem 0}
a{color:#1e40af}</style></head>
<body><h1>This download link has expired</h1>
<div class="card"><p>Hosted files are deleted one hour after they are created
&mdash; ask your assistant to create the file again.</p>
<p><a href="https://documentsigner.online/">Document Signer home</a></p></div>
</body></html>"""


# ---------------------------------------------------------------------------
# Download registry: <workdir>/downloads.json maps uuid -> {user, created,
# file, path} (written by document_signer_mcp._record_download).
# ---------------------------------------------------------------------------
WORKDIR = os.environ.get("MCP_WORKDIR", "")


def _registry() -> dict:
    try:
        with open(os.path.join(WORKDIR, "downloads.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _prune_registry() -> None:
    """Drop registry entries that are expired or whose file is gone."""
    if not WORKDIR:
        return
    path = os.path.join(WORKDIR, "downloads.json")
    data = _registry()
    if not data:
        return
    now = time.time()
    keep = {uid: rec for uid, rec in data.items()
            if now - float(rec.get("created", 0)) <= portal.RETENTION_SECONDS
            and os.path.isfile(rec.get("path", ""))}
    if len(keep) != len(data):
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(keep, f)
            os.replace(tmp, path)
        except OSError:
            pass


async def serve_download(request: Request):
    """GET /d/{uuid}/{filename} — public-by-unguessable-uuid download of a
    finished file the MCP tools produced. No listing, no other paths.
    A malformed uuid or a traversal attempt is a plain 404; a well-formed
    link whose file is gone (expired or never existed) gets a friendly
    410 page explaining the 1-hour retention. Access expires at exactly
    RETENTION_SECONDS from the copy's creation, independent of the sweep:
    the 5-minute sweep may not have physically removed an older copy yet,
    but the link is already dead — so the age check runs before (and
    regardless of) any sweeping. Registry records (round 4) carry the
    owning user and creation time: a request that presents a DIFFERENT
    user's valid key is refused with a 404 — one user's download never
    resolves for another user."""
    uid = request.path_params["uuid"]
    name = os.path.basename(request.path_params["filename"])
    if not re.fullmatch(r"[0-9a-f]{32}", uid) or not name:
        return PlainTextResponse("not found", status_code=404)
    rec = _registry().get(uid)
    if rec is not None:
        if rec.get("file") != name:
            return PlainTextResponse("not found", status_code=404)
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer ") and auth[7:] != TOKEN:
            other = users_mod.verify_token(auth[7:])
            if other is not None and other.get("id") != rec.get("user"):
                return PlainTextResponse("not found", status_code=404)
        path = os.path.realpath(rec.get("path", ""))
        root = os.path.realpath(WORKDIR) if WORKDIR else ""
        if not root or os.path.commonpath([path, root]) != root:
            return PlainTextResponse("not found", status_code=404)
        if not os.path.isfile(path):
            return HTMLResponse(_EXPIRED_PAGE, status_code=410)
        if time.time() - float(rec.get("created", 0)) > portal.RETENTION_SECONDS:
            return HTMLResponse(_EXPIRED_PAGE, status_code=410)
        return FileResponse(path, filename=name)
    # Legacy layout (copies made before the registry existed, and test
    # fixtures planted directly on disk): <workdir>/d/<uuid>/<filename>.
    folder = os.path.realpath(os.path.join(portal.DL_DIR, uid)) if portal.DL_DIR else ""
    path = os.path.realpath(os.path.join(folder, name)) if folder else ""
    if not folder or os.path.dirname(path) != folder:
        return PlainTextResponse("not found", status_code=404)
    if not os.path.isfile(path):
        return HTMLResponse(_EXPIRED_PAGE, status_code=410)
    if time.time() - os.path.getmtime(path) > portal.RETENTION_SECONDS:
        return HTMLResponse(_EXPIRED_PAGE, status_code=410)
    portal.sweep_downloads()
    return FileResponse(path, filename=name)


# ---------------------------------------------------------------------------
# /get-key — free personal key issuance. The raw key is shown ONCE on the
# POST response (no-store); only its SHA-256 hash is kept (users.py).
# Re-issuing for the same email revokes the previous key.
# ---------------------------------------------------------------------------
_KEY_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — get your free key</title>
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}}
.logo{{width:72px;height:72px}}
h1{{font-size:1.3rem;margin-top:.6rem}} .card{{border:1px solid #d5dbe3;border-radius:10px;padding:1rem 1.2rem;margin:1rem 0}}
code{{background:#f0f2f5;padding:.1rem .3rem;border-radius:4px;word-break:break-all}}
.keybox{{background:#0f1f38;color:#fff;padding:.8rem;border-radius:8px;font-size:1.05rem;word-break:break-all}}
button{{cursor:pointer;padding:.6rem 1.2rem;background:#0f1f38;color:#fff;border:none;border-radius:8px;font-weight:600;font-size:1rem}}
button:hover{{opacity:.92}}
input{{width:100%;padding:.5rem;margin:.4rem 0;box-sizing:border-box;border:1px solid #d5dbe3;border-radius:6px;font-size:1rem}}
a{{color:#1e40af}}
.note{{font-size:.85rem;color:#68707c}} .err{{color:#b3261e}} li{{margin:.35rem 0}}</style></head>
<body><img class="logo" src="https://documentsigner.online/icon-512.png" alt="Document Signer logo">
<h1>Document Signer — get your free key</h1>{body}</body></html>"""

_issue_hits: dict = {}
ISSUE_LIMIT_PER_HOUR = 10


def _issue_rate_ok(ip: str) -> bool:
    now = time.time()
    hits = [t for t in _issue_hits.get(ip, []) if now - t < 3600.0]
    if len(hits) >= ISSUE_LIMIT_PER_HOUR:
        _issue_hits[ip] = hits
        return False
    hits.append(now)
    _issue_hits[ip] = hits
    return True


async def get_key_page(request: Request):
    body = f"""
    <div class="card"><p>The hosted Document Signer connector is free. Get a
    personal key, add it to Claude as a custom connector, upload a PDF, and ask
    Claude to sign it — no install, nothing to pay.</p>
    <form method="post" action="/get-key">
    <label>Your name<br><input type="text" name="name" required maxlength="120"></label>
    <label>Email<br><input type="email" name="email" required></label>
    <button type="submit">Get my free key</button></form>
    <p class="note">Your name and email are used only to issue and administer your
    key — never sold, never used for marketing. Details:
    <a href="https://documentsigner.online/privacy/">Privacy &amp; terms</a>.</p>
    <p class="note">Your key is private to you: your files live in your own workspace,
    are processed on the server, and are automatically deleted one hour after creation.
    One honest exception: a download link for a finished file can be opened by anyone
    who has the link until it expires (one hour after creation) — share links the way
    you would share the file itself.
    Limits: 20 MB per file, 50 MB per workspace, 200 pages per operation.
    Asking for a new key with the same email replaces (revokes) the old one.</p></div>"""
    return HTMLResponse(_KEY_PAGE.format(body=body))


async def get_key_issue(request: Request):
    ip = request.client.host if request.client else "?"
    if not _issue_rate_ok(ip):
        return HTMLResponse(_KEY_PAGE.format(
            body='<div class="card"><p class="err">Too many keys requested from '
                 'this connection in the last hour — please wait a while and '
                 'try again.</p></div>'), status_code=429)
    form = await request.form()
    name = (form.get("name", "") or "").strip()
    email = (form.get("email", "") or "").strip()
    if not name or not users_mod.valid_email(email):
        return HTMLResponse(_KEY_PAGE.format(
            body='<div class="card"><p class="err">Please give your name and a '
                 'valid email address.</p><p><a href="/get-key">Back to the form</a></p></div>'),
            status_code=400)
    _user, token = users_mod.issue_key(name, email)
    body = f"""
    <div class="card"><p><strong>Save this key now — it is shown only once.</strong>
    If you lose it, just come back here and get a new one (that revokes this one).</p>
    <div class="keybox" id="keybox">{html.escape(token)}</div>
    <p><button type="button" onclick="navigator.clipboard.writeText(document.getElementById('keybox').textContent.trim()).then(()=>{{this.textContent='Copied ✓'}})">Copy key</button></p>
    <p><strong>Set it up in Claude (2 minutes):</strong></p>
    <ol>
    <li>In Claude, open <em>Settings → Connectors → Add custom connector</em>.</li>
    <li>Name: <code>Document Signer</code> — URL: <code>{PUBLIC_BASE}/mcp</code></li>
    <li>Under authentication, choose the API key option and paste your key
    (it is sent as an <code>Authorization: Bearer</code> header).</li>
    <li>Upload your PDF at <a href="/files">the files page</a> — sign in with
    your email and this same key.</li>
    <li>Then ask Claude: <em>“Use Document Signer to sign uploads/contract.pdf
    where it says ‘Signature:’, with my name.”</em></li>
    </ol>
    <p class="note">Your files are private to your key, processed on the server, and
    automatically deleted one hour after creation. Download links for finished files
    can be opened by anyone who has the link until they expire (one hour) — share
    them the way you would share the file itself. Keep the key secret — anyone
    with it can use your workspace. Prefer zero upload? The
    <a href="https://documentsigner.online/">browser version</a> and the
    local Claude Desktop bundle never upload anything.</p></div>"""
    resp = HTMLResponse(_KEY_PAGE.format(body=body))
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------------
# / — public landing page for the hosted service root. No auth: it only
# points visitors at the key page, the file portal and the main site.
# ---------------------------------------------------------------------------
_ROOT_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430;text-align:center}
.logo{width:96px;height:96px}
h1{font-size:1.6rem;margin:.6rem 0 .3rem}
.tagline{font-size:1.05rem;color:#3d4654;margin:.2rem 0 1.4rem}
.btns{display:flex;flex-direction:column;gap:.7rem;align-items:center}
a.btn{display:inline-block;min-width:240px;padding:.7rem 1.2rem;border-radius:8px;
background:#0f1f38;color:#fff;text-decoration:none;font-weight:600}
a.btn.primary{background:#1d9e57}
a.btn:hover{opacity:.92}
.note{font-size:.85rem;color:#68707c;margin-top:1.4rem}</style></head>
<body>
<img class="logo" src="https://documentsigner.online/icon-512.png" alt="Document Signer logo">
<h1>Document Signer</h1>
<p class="tagline">Sign and fill PDFs with your AI assistant &mdash; free.</p>
<div class="btns">
<a class="btn primary" href="/get-key">Get your free key</a>
<a class="btn" href="/files">Your files</a>
<a class="btn" href="https://documentsigner.online">Main site</a>
</div>
<p class="note">Your files are private to your key, processed on the server,
and automatically deleted one hour after creation. Download links for finished
files can be opened by anyone who has the link until they expire (one hour).</p>
</body></html>"""


async def root_page(request: Request):
    return HTMLResponse(_ROOT_PAGE)


# ---------------------------------------------------------------------------
# /stats — owner-only activation readout (growth instrumentation). Behind
# the portal's OWNER session (password login); a regular user's session —
# or none — gets a 403. Counts only, derived per request from stats.json
# (keys issued) and the first-event timestamps in users.json (stats.py).
# ---------------------------------------------------------------------------
_STATS_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document Signer — activation stats</title>
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;color:#1c2430}}
h1{{font-size:1.3rem}} .card{{border:1px solid #d5dbe3;border-radius:10px;padding:1rem 1.2rem;margin:1rem 0}}
table{{width:100%;border-collapse:collapse}} td{{padding:.45rem .4rem;border-bottom:1px solid #e5e9ee}}
td.n{{text-align:right;font-size:1.05rem}} .note{{font-size:.85rem;color:#68707c}} a{{color:#1e40af}}</style></head>
<body><h1>Document Signer — activation stats</h1>{body}</body></html>"""


async def stats_page(request: Request):
    info = portal._session_info(request.cookies.get(portal.COOKIE_NAME, ""))
    if not info or info[0] != "owner":
        return HTMLResponse(_STATS_PAGE.format(body="""
        <div class="card"><p>These counts are for the owner only.</p>
        <p><a href="/files">Sign in to the file portal</a> with the owner
        password (no email), then come back here.</p></div>"""),
            status_code=403)
    s = stats_mod.summary()
    rows = "".join(
        f'<tr><td>{label}</td><td class="n"><strong>{value}</strong></td></tr>'
        for label, value in (
            ("Personal keys issued", s["keys_issued_total"]),
            ("Accounts on file", s["accounts"]),
            ("Keys with at least one tool call", s["keys_with_tool_call"]),
            ("Keys with at least one successful signing",
             s["keys_with_successful_sign"]),
            ("Keys with at least one successful form fill",
             s["keys_with_successful_fill"]),
            ("Keys active in 2 or more separate weeks",
             s["keys_active_2plus_weeks"]),
        ))
    body = f"""
    <div class="card"><table>{rows}</table>
    <p class="note">Counts and first-event timestamps only — the service never
    records document contents, filenames, form values, IP addresses or user
    agents. "Keys issued" counts each account once, when its first key was
    created; re-issued keys do not add to it. The per-key figures count
    accounts whose first tool call / signing / form fill has happened.
    These files live on the same disk as the user accounts: if the host
    wipes its filesystem (the free tier does, on spin-down), the counts
    reset together with the accounts.</p>
    <p class="note"><a href="/files">Back to your files</a></p></div>"""
    return HTMLResponse(_STATS_PAGE.format(body=body))


# --------------------------------------------------------------------------
# Retention sweep. Uploads and download copies already expire via
# portal.sweep_uploads()/sweep_downloads(), but those only ran when a
# request happened to trigger them. This background task runs the full
# sweep every DS_SWEEP_INTERVAL_SECONDS (default 300 = 5 minutes),
# independent of traffic, across owner files AND every user's workspace,
# and also removes generated outputs: files the tools wrote into the
# workdir root that were NOT there at startup (the bundled demo files are
# in the startup snapshot and are never swept).
# --------------------------------------------------------------------------
SWEEP_INTERVAL = float(os.environ.get("DS_SWEEP_INTERVAL_SECONDS", "300"))
_startup_files: set = set()


def _snapshot_workdir() -> None:
    _startup_files.clear()
    if WORKDIR and os.path.isdir(WORKDIR):
        for name in os.listdir(WORKDIR):
            path = os.path.join(WORKDIR, name)
            if os.path.isfile(path):
                _startup_files.add(os.path.realpath(path))


def sweep_outputs() -> None:
    """Delete generated outputs in the workdir root older than the
    retention window. Files present at startup (bundled demo files) and
    anything inside subdirectories (uploads/, d/, users/) are not touched
    here — those have their own sweeps."""
    if not WORKDIR or not os.path.isdir(WORKDIR):
        return
    cutoff = time.time() - portal.RETENTION_SECONDS
    for name in os.listdir(WORKDIR):
        path = os.path.join(WORKDIR, name)
        try:
            if (os.path.isfile(path)
                    and os.path.realpath(path) not in _startup_files
                    and os.path.getmtime(path) < cutoff):
                os.remove(path)
        except OSError:
            pass


def run_full_sweep() -> None:
    portal.sweep_uploads()  # owner uploads + owner download copies
    portal.sweep_user_workspaces()  # every user's uploads/outputs/downloads
    sweep_outputs()
    _prune_registry()


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL)
        try:
            run_full_sweep()
        except Exception:
            pass  # a failed sweep must never take the server down


@asynccontextmanager
async def lifespan(app):
    _snapshot_workdir()
    run_full_sweep()  # startup pass: retention holds from the first minute
    sweep_task = asyncio.create_task(_sweep_loop())
    try:
        async with mcp_app.router.lifespan_context(app):
            yield
    finally:
        sweep_task.cancel()


class UserGate:
    """Pure-ASGI gate: /mcp traffic needs a bearer key — the owner's
    MCP_HTTP_TOKEN or any user's personal key. The resolved identity is
    pushed into the tools' request context for the duration of the call,
    so every tool confines the caller to their own workspace."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            auth = headers.get("authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            ctx = None
            if token and token == TOKEN:
                ctx = dsm.set_user_context("owner", "", WORKDIR)
            elif token:
                user = users_mod.verify_token(token)
                if user is not None:
                    root = users_mod.ensure_user_dirs(user["id"])
                    ctx = dsm.set_user_context(user["id"], root, root)
            if ctx is None:
                resp = PlainTextResponse("unauthorized", status_code=401)
                await resp(scope, receive, send)
                return
            try:
                await self.app(scope, receive, send)
            finally:
                dsm.reset_user_context(ctx)
            return
        await self.app(scope, receive, send)


app = Starlette(routes=[
    *portal.portal_routes(),
    Route("/", root_page, methods=["GET"]),
    Route("/stats", stats_page, methods=["GET"]),
    Route("/get-key", get_key_page, methods=["GET"]),
    Route("/get-key", get_key_issue, methods=["POST"]),
    Route("/d/{uuid}/{filename}", serve_download, methods=["GET"]),
    Mount("/", app=mcp_app),
], lifespan=lifespan)
app.add_middleware(UserGate)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=dsm.mcp.settings.port, log_level="info")
