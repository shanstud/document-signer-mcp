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
- a signing page at /sign/{token} for signature requests (request_signature):
  the other person sees who asked and the document, types their name and
  signs in the browser, with no account; the token is single-use, only its
  hash is stored, and the request is deleted 72 hours after it was made
- one extra hosted-only tool, list_files, shows the CALLER's files only
- an owner-only activation readout at /stats (portal owner session):
  counts only — keys issued, active accounts this week, and successful
  signing operations, plus first-event metrics (see stats.py). These
  metrics do not record document data.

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
import logging
import json
import re
import time

import uvicorn
from contextlib import asynccontextmanager
from urllib.parse import quote
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Mount, Route

OAUTH_STAGE = None
if os.environ.get("DS_OAUTH_STAGE") == "1":
    from oauth_stage import StageOAuth

    OAUTH_STAGE = StageOAuth.from_env(PUBLIC_BASE, os.environ.get("MCP_WORKDIR", ""))
    # Each request has its own OAuth actor; no shared MCP session state.
    dsm.mcp.settings.stateless_http = True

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
        if OAUTH_STAGE is not None and auth:
            subject = await asyncio.to_thread(
                OAUTH_STAGE.authenticate, auth[7:] if auth.startswith("Bearer ") else "")
            if not subject:
                return PlainTextResponse("not found", status_code=404)
            other = users_mod.oauth_stage_account(OAUTH_STAGE.issuer, subject)
            if other["id"] != rec.get("user"):
                return PlainTextResponse("not found", status_code=404)
        elif auth.startswith("Bearer ") and auth[7:] != TOKEN:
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


_ADD_TO_CLAUDE = ("https://claude.ai/customize/connectors?modal=add-custom-connector"
                  "&connectorName=Document%20Signer&connectorUrl="
                  + quote(PUBLIC_BASE + "/mcp", safe=""))

_TRY_PROMPT = ("Use Document Signer: write a one-page thank-you letter to my team "
               "with a signature line, then sign it as me.")


def _key_page(heading: str, sub: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_sign_shell("Document Signer — get started free", heading, sub, body),
                        status_code=status)


async def get_key_page(request: Request):
    body = """
    <div class="card"><div class="perks">
      <div><b>Just ask</b><span>“Sign this” — Claude does the rest</span></div>
      <div><b>Send for signing</b><span>The other person signs in their browser</span></div>
      <div><b>Free</b><span>No install, nothing to pay</span></div></div></div>
    <div class="card"><form method="post" action="/get-key">
    <label class="field" for="nm">Your name</label>
    <input type="text" id="nm" name="name" required maxlength="120" autocomplete="name">
    <label class="field" for="em" style="margin-top:.8rem">Email</label>
    <input type="email" id="em" name="email" required autocomplete="email">
    <label class="field" for="current-key" style="margin-top:.8rem">Current key (only if replacing a key)</label>
    <input type="password" id="current-key" name="current_key" maxlength="128" autocomplete="off">
    <button type="submit" style="margin-top:1rem">Get started — free</button></form>
    <p class="small center" style="margin-top:.5rem">Takes 10 seconds: just your name and email.</p>
    <p class="small" style="margin-top:1rem">Your name and email are used only to issue and administer your key —
    never sold. Files are private to your key and deleted one hour after creation; download
    links can be opened by anyone who has the link until they expire.
    <a href="https://shanstud.github.io/document-signer/privacy/">Privacy details</a></p></div>"""
    return _key_page("Sign PDFs just by asking Claude", "Free · takes 10 seconds", body)


async def get_key_issue(request: Request):
    ip = request.client.host if request.client else "?"
    if not _issue_rate_ok(ip):
        return _key_page("Please try again later", "",
                         '<div class="card"><p class="err">Too many keys requested from this '
                         'connection in the last hour — please wait a while and try again.</p></div>',
                         429)
    form = await request.form()
    name = (form.get("name", "") or "").strip()
    email = (form.get("email", "") or "").strip()
    if not name or not users_mod.valid_email(email):
        return _key_page("Almost there", "",
                         '<div class="card"><p class="err">Please give your name and a valid '
                         'email address.</p><p><a href="/get-key">Back to the form</a></p></div>', 400)
    current_key = (form.get("current_key", "") or "").strip()
    try:
        if len(current_key) > 128:
            raise users_mod.KeyReplacementDenied()
        _user, token = users_mod.issue_key(name, email, current_key=current_key)
    except users_mod.KeyReplacementDenied:
        return _key_page("Could not issue a key", "",
                         '<div class="card"><p class="err">To replace a key, enter the email and current personal key. '
                         'If you lost it, verified self-service recovery is not yet available. '
                         'No key was changed.</p><p><a href="/get-key">Back to the form</a></p></div>', 403)
    body = f"""
    <div class="card"><div class="step"><span class="num">1</span><div>
      <h3>Copy your key</h3>
      <p class="small">Shown only once. Keep it somewhere safe. You need this key to replace it.</p>
      <div class="keybox" id="keybox">{html.escape(token)}</div>
      <button type="button" class="secondary" onclick="copyText('keybox', this, 'Key copied ✓')">Copy key</button>
    </div></div></div>
    <div class="card"><div class="step"><span class="num">2</span><div>
      <h3>Add it to Claude</h3>
      <p class="small">Opens Claude with everything filled in. Click <b>Add</b>, paste your key
      in the <b>API key</b> box, then <b>Confirm and add</b>.</p>
      <a class="dl" href="{html.escape(_ADD_TO_CLAUDE)}" target="_blank" rel="noopener">Add to Claude</a>
      <p class="small" style="margin-top:.7rem">By hand: Customize → Connectors → Add custom
      connector, URL <code>{html.escape(PUBLIC_BASE)}/mcp</code>, API key = your key.</p>
    </div></div></div>
    <div class="card"><div class="step"><span class="num">3</span><div>
      <h3>Try it</h3>
      <p class="small">Paste this into Claude:</p>
      <div class="prompt" id="prompt">{html.escape(_TRY_PROMPT)}</div>
      <button type="button" class="secondary" onclick="copyText('prompt', this, 'Copied ✓')">Copy</button>
      <p class="small" style="margin-top:.9rem">Then try: <i>“Save my signature as {html.escape(name)}”</i>
      once, and <i>“Send this to Sam to sign”</i> for documents that need someone else.</p>
    </div></div></div>
    <p class="small center">Keep your key secret — it opens your private workspace.
    Files are deleted an hour after creation; a saved signature stays until you ask to forget it.</p>
    <script>
    function copyText(id, btn, done) {{
      navigator.clipboard.writeText(document.getElementById(id).textContent.trim())
        .then(() => {{ btn.textContent = done; }});
    }}
    </script>"""
    resp = _key_page(f"You're in, {html.escape(name.split()[0])}!", "Three quick steps and you're signing",
                     body)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------------
# / — public landing page for the hosted service root. No auth: it only
# points visitors at the key page, the file portal and the main site.
# ---------------------------------------------------------------------------
async def root_page(request: Request):
    body = """
    <div class="card"><div class="chat">
      <p class="you">Sign this lease for me, then send it to Sam to sign.</p>
      <p class="ai">Done ✓ — signed as you. Here’s the link for Sam; I’ll let you know when it’s signed.</p>
    </div></div>
    <div class="card center"><div class="perks">
      <div><b>Just ask</b><span>“Sign this” — Claude does the rest</span></div>
      <div><b>Send for signing</b><span>The other person signs in their browser</span></div>
      <div><b>Free</b><span>No install, nothing to pay</span></div></div>
    <a class="dl" style="background:#1d9e57;margin-top:1.2rem" href="/get-key">Get started — free</a>
    <p class="small" style="margin-top:.5rem">Takes 10 seconds: just your name and email.</p>
    <p class="small" style="margin-top:1rem">Files are private to your key and deleted one hour
    after creation. Already set up? <a href="/files">Your files</a> ·
    <a href="https://documentsigner.online">Main site</a></p></div>"""
    return HTMLResponse(_sign_shell("Document Signer", "Sign PDFs just by asking Claude",
                                    "Free · private to your key · nothing to install", body))


# ---------------------------------------------------------------------------
# /stats — owner-only activation readout (growth instrumentation). Behind
# the portal's OWNER session (password login); a regular user's session —
# or none — gets a 403. Counts only, from stats.json and existing
# timestamps and week buckets in users.json (see stats.py).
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
            ("Active accounts this week (UTC)", s["accounts_active_this_week"]),
            ("Documents signed since counting began", s["documents_signed_total"]),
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
    <p class="note">One active account per UTC calendar week if it called a
    tool. The signing total counts completed hosted customer signing
    operations, including recipient completions, not unique source files
    or pages. It excludes owner and Desktop activity and is not backfilled.
    Metrics contain no document contents, filenames, form values, or IP
    addresses.</p>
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
    dsm.sweep_requests()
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


# ---------------------------------------------------------------------------
# /sign/{token} — the page someone opens from a signature request. No
# account, no key: the unguessable token in the link is the permission.
# They see who asked and the document, then either type their name (shown
# live in the same handwriting font that goes on the PDF) or draw their
# signature with a finger or mouse, tick one box and sign. The
# signed copy goes back to the requester; the signer can download it too.
# ---------------------------------------------------------------------------
_SIGN_CSS = """
@font-face{font-family:'GreatVibes';src:url('/sign-font.ttf') format('truetype')}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;background:#f4f6f9;color:#1c2430}
header{background:linear-gradient(135deg,#0f1f38,#1d3b6b);color:#fff;padding:1.4rem 1rem 3.6rem;text-align:center}
header img{width:44px;height:44px;vertical-align:middle;border-radius:10px}
header .brand{font-weight:600;letter-spacing:.2px;margin-left:.4rem;vertical-align:middle}
header h1{font-size:1.45rem;margin:.9rem 0 .2rem;font-weight:700}
header p{margin:0;opacity:.85}
main{max-width:720px;margin:-2.6rem auto 2rem;padding:0 1rem}
.card{background:#fff;border-radius:16px;box-shadow:0 6px 24px rgba(15,31,56,.10);padding:1.3rem 1.4rem;margin-bottom:1rem}
.note{background:#f1f5fb;border-left:4px solid #1d3b6b;border-radius:8px;padding:.7rem .9rem;margin:.2rem 0 0;white-space:pre-wrap}
.doc{max-height:62vh;overflow-y:auto;border:1px solid #e3e8ef;border-radius:12px;background:#eef1f5;padding:.6rem}
.doc img{display:block;width:100%;height:auto;margin:0 auto .6rem;border-radius:6px;box-shadow:0 1px 6px rgba(0,0,0,.12);background:#fff}
label.field{display:block;font-weight:600;margin:.2rem 0 .35rem}
input[type=text]{width:100%;font-size:1.1rem;padding:.75rem .9rem;border:1.5px solid #cfd7e2;border-radius:10px;outline:none}
input[type=text]:focus{border-color:#1d9e57;box-shadow:0 0 0 3px rgba(29,158,87,.15)}
.preview{font-family:'GreatVibes',cursive;font-size:2.6rem;line-height:1.2;color:#0f1f38;min-height:3.6rem;
border-bottom:2px solid #1c2430;margin:.9rem 0 .3rem;padding:0 .2rem;overflow-wrap:anywhere}
.caption{font-size:.8rem;color:#68707c;margin:0 0 1rem}
.agree{display:flex;gap:.6rem;align-items:flex-start;margin:.4rem 0 1.1rem;font-size:.95rem}
.agree input{width:1.25rem;height:1.25rem;margin-top:.1rem;accent-color:#1d9e57}
button{width:100%;padding:1rem;font-size:1.1rem;font-weight:700;border:none;border-radius:12px;
background:#1d9e57;color:#fff;cursor:pointer;transition:transform .05s,opacity .2s}
button:disabled{opacity:.45;cursor:not-allowed} button:not(:disabled):active{transform:scale(.99)}
.tabs{display:flex;background:#eef1f5;border-radius:12px;padding:4px;margin:0 0 1rem}
.tabs button{flex:1;width:auto;padding:.6rem;font-size:1rem;font-weight:600;background:transparent;color:#4a5361;border-radius:9px}
.tabs button.on{background:#fff;color:#0f1f38;box-shadow:0 1px 4px rgba(15,31,56,.15)}
.pad{position:relative;margin:.9rem 0 .3rem}
.pad canvas{display:block;width:100%;height:170px;background:#fff;border:1.5px dashed #b8c3d2;border-radius:12px;
touch-action:none;cursor:crosshair}
.pad .line{position:absolute;left:6%;right:6%;bottom:42px;border-bottom:1.5px solid #c9d2de;pointer-events:none}
.pad .hint{position:absolute;left:0;right:0;top:50%;transform:translateY(-50%);text-align:center;color:#9aa5b4;
pointer-events:none;font-size:1rem}
.pad .clear{position:absolute;top:8px;right:8px;width:auto;padding:.35rem .75rem;font-size:.85rem;background:#eef1f5;color:#1c2430}
.hidden{display:none}
details.decline{margin-top:1rem;border-top:1px solid #e3e8ef;padding-top:.8rem}
details.decline summary{cursor:pointer;color:#68707c;font-size:.92rem}
.big{font-size:3rem;margin:.2rem 0} .center{text-align:center}
a.dl{display:inline-block;margin-top:.6rem;padding:.85rem 1.4rem;background:#0f1f38;color:#fff;border-radius:12px;
text-decoration:none;font-weight:700}
.small{font-size:.82rem;color:#68707c;line-height:1.45}
.err{color:#b3261e;font-weight:600}
input[type=email]{width:100%;font-size:1.1rem;padding:.75rem .9rem;border:1.5px solid #cfd7e2;border-radius:10px;outline:none}
input[type=email]:focus{border-color:#1d9e57;box-shadow:0 0 0 3px rgba(29,158,87,.15)}
a{color:#1e40af} code{background:#f0f2f5;padding:.1rem .3rem;border-radius:4px;word-break:break-all}
.perks{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.8rem;text-align:center}
.perks b{display:block;font-size:1.02rem;margin-bottom:.2rem} .perks span{font-size:.86rem;color:#4a5361}
.step{display:flex;gap:.9rem;align-items:flex-start} .step>div{flex:1;min-width:0}
.step h3{margin:.15rem 0 .3rem;font-size:1.12rem}
.num{flex:none;width:2rem;height:2rem;border-radius:50%;background:#1d9e57;color:#fff;font-weight:700;
display:flex;align-items:center;justify-content:center}
.keybox,.prompt{background:#0f1f38;color:#fff;padding:.85rem 1rem;border-radius:10px;font-family:ui-monospace,Menlo,monospace;
font-size:.95rem;word-break:break-all;margin:.5rem 0 .6rem}
.prompt{background:#f1f5fb;color:#1c2430;font-family:inherit;border-left:4px solid #1d9e57;word-break:normal;overflow-wrap:break-word}
button.secondary{width:auto;padding:.6rem 1.1rem;font-size:.95rem;background:#0f1f38}
.chat p{max-width:85%;padding:.7rem .95rem;border-radius:14px;margin:.35rem 0;line-height:1.4}
.chat .you{margin-left:auto;background:#0f1f38;color:#fff;border-bottom-right-radius:4px}
.chat .ai{background:#eef7f1;color:#14351f;border-bottom-left-radius:4px}
"""


def _sign_shell(title: str, heading: str, sub: str, body: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">
<title>{html.escape(title)}</title><style>{_SIGN_CSS}</style></head><body>
<header><img src="/icon-512.png" alt="Document Signer logo"><span class="brand">Document Signer</span>
<h1>{heading}</h1><p>{sub}</p></header><main>{body}</main></body></html>"""


def _sign_message_page(heading: str, text: str, status: int = 200) -> HTMLResponse:
    page = _sign_shell("Document Signer", html.escape(heading), "",
                       f'<div class="card center"><p>{text}</p></div>')
    resp = HTMLResponse(page, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _page_images(pdf_path: str, cache_dir: str, limit: int = 12) -> tuple[list, int]:
    """Base64 PNGs of the first `limit` pages for the in-page preview.
    Rendered once per request and cached beside it; each page is capped at
    about 1100 px on its longest side, so an oversized page can't eat the
    server's memory or time."""
    import base64
    os.makedirs(cache_dir, exist_ok=True)
    meta = os.path.join(cache_dir, "pages.json")
    try:
        with open(meta, encoding="utf-8") as f:
            info = json.load(f)
        out = []
        for i in range(info["shown"]):
            with open(os.path.join(cache_dir, f"{i}.png"), "rb") as f:
                out.append(base64.b64encode(f.read()).decode())
        return out, info["total"]
    except (OSError, ValueError, KeyError):
        pass
    try:
        import pymupdf
    except Exception:
        try:
            import fitz as pymupdf
        except Exception:
            return [], 0
    out = []
    try:
        doc = pymupdf.open(pdf_path)
        try:
            total = len(doc)
            shown = min(total, limit)
            for i in range(shown):
                rect = doc[i].rect
                longest = max(rect.width, rect.height, 1)
                dpi = max(10, min(96, int(1100 * 72 / longest)))
                png = doc[i].get_pixmap(dpi=dpi).tobytes("png")
                with open(os.path.join(cache_dir, f"{i}.png"), "wb") as f:
                    f.write(png)
                out.append(base64.b64encode(png).decode())
            with open(meta, "w", encoding="utf-8") as f:
                json.dump({"shown": shown, "total": total}, f)
        finally:
            doc.close()
    except Exception:
        return [], 0
    return out, total


def _request_or_page(token: str):
    folder = dsm.request_dir_for_token(token)
    if not folder:
        return None, None, _sign_message_page(
            "This signing link isn't valid",
            "It may have expired (links last 72 hours), been cancelled by the sender, "
            "or been mistyped. Ask the person who sent it for a new one.", 404)
    data = dsm.load_request(folder)
    if dsm.request_expired(data):
        return None, None, _sign_message_page(
            "This signing link has expired",
            "Links last 72 hours. Ask the person who sent it for a new one.", 410)
    return folder, data, None


def _signed_body(token: str, folder: str, data: dict) -> str:
    signed = dsm.request_files(folder, data)[1]
    dl = (f'<a class="dl" href="/sign/{html.escape(token)}/file">Download your signed copy</a>'
          f'<p class="small">Available from this page until the link expires.</p>'
          ) if os.path.isfile(signed) else ""
    return (f'<div class="card center"><div class="big">✓</div>'
            f'<h2 style="margin:.2rem 0">Signed. Thank you, {html.escape(data.get("signed_name", ""))}!</h2>'
            f'<p>{html.escape(data.get("requester", "The sender"))} now has the signed copy of '
            f'<strong>{html.escape(data.get("document", ""))}</strong>.</p>{dl}'
            f'<p class="small">A signing-summary page with the time and file fingerprints '
            f'was added to the end of the document.</p></div>')


async def sign_page(request: Request):
    token = request.path_params["token"]
    folder, data, err = _request_or_page(token)
    if err:
        return err
    requester = html.escape(data.get("requester", "Someone"))
    document = html.escape(data.get("document", "document.pdf"))
    if data.get("status") == "declined":
        reason = data.get("decline_reason", "")
        said = (f'<p class="small">Your note: “{html.escape(reason)}”</p>' if reason else "")
        resp = HTMLResponse(_sign_shell(
            "Declined — Document Signer", "You declined to sign", document,
            f'<div class="card center"><div class="big">✕</div>'
            f'<p>{requester} can see that you declined{" and why" if reason else ""}. '
            f'This link no longer works.</p>{said}'
            f'<p class="small">Declined by mistake? Ask {requester} to send you a new link.</p></div>'))
        resp.headers["Cache-Control"] = "no-store"
        return resp
    if data.get("status") == "signed":
        heading = "All done ✓" if request.query_params.get("done") else "This document is signed"
        resp = HTMLResponse(_sign_shell("Signed — Document Signer", heading,
                                        document, _signed_body(token, folder, data)))
        resp.headers["Cache-Control"] = "no-store"
        return resp
    images, total = await asyncio.to_thread(
        _page_images, dsm.request_files(folder, data)[0], os.path.join(folder, "preview"))
    pages = "".join(f'<img src="data:image/png;base64,{b}" alt="Page {i + 1}">'
                    for i, b in enumerate(images))
    more = (f'<p class="small center">Showing the first {len(images)} of {total} pages.</p>'
            if total > len(images) else "")
    note = (f'<p class="note">{html.escape(data["message"])}</p>' if data.get("message") else "")
    error = request.query_params.get("e", "")
    err_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
    hours = max(1, int((float(data["expires"]) - time.time()) / 3600))
    spots, counts = [], {}
    for item in data.get("placements", []):
        key = (str(item.get("anchor", "")), str(item.get("page", "last")))
        counts[key] = counts.get(key, 0) + 1
    for (anchor, pg), count in counts.items():
        where_pg = "the last page" if pg == "last" else f"page {html.escape(pg)}"
        times = f" ({count} places)" if count > 1 else ""
        spots.append(f'beside “<b>{html.escape(anchor)}</b>” on {where_pg}{times}')
    where = (f'<p class="small" style="margin:0 0 .8rem">Your signature goes '
             f'{" and ".join(spots)}{", with today’s date" if data.get("add_date", True) else ""}.</p>'
             if spots else "")
    body = f"""
<div class="card"><p style="margin:0 0 .4rem"><strong>{requester}</strong> asked you to sign
<strong>{document}</strong>.</p>{note}</div>
<div class="card"><div class="doc">{pages or '<p class="center">Preview unavailable.</p>'}</div>{more}</div>
<div class="card"><form method="post" id="f">
{where}
<label class="field" for="n">Your full name</label>
<input type="text" id="n" name="name" value="{html.escape(data.get('signer', ''), quote=True)}"
 autocomplete="name" maxlength="80" required>
<p class="caption" style="margin:.35rem 0 1rem">Recorded on the signing-summary page.</p>
<div class="tabs" role="tablist"><button type="button" id="tt" class="on" role="tab" aria-selected="true">Type</button>
<button type="button" id="td" role="tab" aria-selected="false">Draw</button></div>
<div id="typed"><div class="preview" id="p"></div><p class="caption">This is how your signature will look.</p></div>
<div id="drawn" class="hidden"><div class="pad"><canvas id="c" aria-label="Draw your signature here"></canvas>
<div class="line"></div><div class="hint" id="h">Draw your signature here</div>
<button type="button" class="clear" id="cl">Clear</button></div>
<p class="caption">Use your finger, a stylus or the mouse.</p></div>
<label class="agree"><input type="checkbox" id="a" name="agree" value="1" required>
<span id="at">I agree that the signature above is my signature on this document.</span></label>
<input type="hidden" name="tz" id="tz" value="UTC">
<input type="hidden" name="drawn" id="dv" value="">
{err_html}<button type="submit" id="b">Sign document</button>
<p class="small center" style="margin-top:.8rem">Visual e-signature with a signing-summary page
(time and file fingerprints). This link stays open for about {hours} more hours, then the
request and its files are deleted.</p></form>
<details class="decline"><summary>Can't sign this? Decline</summary>
<form method="post" action="/sign/{html.escape(token)}/decline">
<p class="small" style="margin:.6rem 0">Wrong person, wrong document, or something needs fixing?
Decline and {requester} will see it, with your note. The link then stops working.</p>
<label class="field" for="r">Note for {requester} (optional)</label>
<input type="text" id="r" name="reason" maxlength="300" placeholder="e.g. The amount in point 1 should be $24,500">
<input type="hidden" name="name" value="{html.escape(data.get('signer', ''), quote=True)}">
<button type="submit" class="secondary" style="margin-top:.7rem;background:#b3261e">Decline to sign</button>
</form></details></div>
<script>
const $=i=>document.getElementById(i);
const n=$('n'),p=$('p'),a=$('a'),b=$('b'),c=$('c'),h=$('h'),dv=$('dv');
let mode='type',ink=0,drawing=false,last=null,ctx=null;
function ok(){{return n.value.trim().length>1&&(mode==='type'||ink>8);}}
function u(){{p.textContent=n.value.trim();b.disabled=!(a.checked&&ok());}}
function size(){{const r=c.getBoundingClientRect(),d=Math.min(window.devicePixelRatio||1,2);
if(!r.width)return;c.width=Math.round(r.width*d);c.height=Math.round(r.height*d);ctx=c.getContext('2d');
ctx.scale(d,d);ctx.lineCap='round';ctx.lineJoin='round';ctx.strokeStyle='#0f1f38';ctx.lineWidth=2.6;ink=0;h.style.display='';u();}}
function pt(e){{const r=c.getBoundingClientRect();return{{x:e.clientX-r.left,y:e.clientY-r.top}};}}
c.addEventListener('pointerdown',e=>{{e.preventDefault();drawing=true;c.setPointerCapture(e.pointerId);last=pt(e);
ctx.beginPath();ctx.arc(last.x,last.y,1.3,0,7);ctx.fillStyle='#0f1f38';ctx.fill();h.style.display='none';}});
c.addEventListener('pointermove',e=>{{if(!drawing)return;e.preventDefault();const q=pt(e);
ctx.beginPath();ctx.moveTo(last.x,last.y);ctx.quadraticCurveTo(last.x,last.y,(last.x+q.x)/2,(last.y+q.y)/2);
ctx.lineTo(q.x,q.y);ctx.stroke();ink+=Math.hypot(q.x-last.x,q.y-last.y)>0.5?1:0;last=q;u();}});
['pointerup','pointercancel','pointerleave'].forEach(t=>c.addEventListener(t,()=>{{drawing=false;}}));
$('cl').addEventListener('click',size);
function setMode(m){{mode=m;$('tt').classList.toggle('on',m==='type');$('td').classList.toggle('on',m==='draw');
$('tt').setAttribute('aria-selected',m==='type');$('td').setAttribute('aria-selected',m==='draw');
$('typed').classList.toggle('hidden',m!=='type');$('drawn').classList.toggle('hidden',m!=='draw');
if(m==='draw'&&!ctx)size();u();}}
$('tt').addEventListener('click',()=>setMode('type'));$('td').addEventListener('click',()=>setMode('draw'));
window.addEventListener('resize',()=>{{if(mode==='draw'&&!ink)size();}});
n.addEventListener('input',u);a.addEventListener('change',u);u();
try{{$('tz').value=Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC';}}catch(e){{}}
$('f').addEventListener('submit',e=>{{if(!ok()){{e.preventDefault();return;}}
dv.value=mode==='draw'?c.toDataURL('image/png'):'';b.disabled=true;b.textContent='Signing…';}});
</script>"""
    resp = HTMLResponse(_sign_shell(f"Sign {data.get('document', '')} — Document Signer",
                                    "You've been asked to sign", f"by {requester}", body))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


# A drawn signature arrives as a PNG data URL in the form; the whole form is
# capped so nobody can post megabytes at the page.
_SIGN_FORM_MAX = 700 * 1024
_DATA_URL_PREFIX = "data:image/png;base64,"


def _drawn_png(value) -> bytes:
    if not isinstance(value, str) or not value:
        return b""
    if not value.startswith(_DATA_URL_PREFIX):
        raise ValueError("The drawing didn't come through. Please clear it and draw again.")
    raw = value[len(_DATA_URL_PREFIX):]
    if len(raw) > (dsm.MAX_DRAWN_BYTES * 4) // 3 + 4:
        raise ValueError("That drawing is too large. Please clear it and draw again.")
    import base64
    import binascii
    try:
        return base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The drawing didn't come through. Please clear it and draw again.")


async def sign_submit(request: Request):
    token = request.path_params["token"]
    folder, data, err = _request_or_page(token)
    if err:
        return err
    if data.get("status") in ("signed", "declined"):
        return RedirectResponse(f"/sign/{token}", status_code=303)
    try:
        declared = int(request.headers.get("content-length", "0") or 0)
    except ValueError:
        declared = 0
    if declared > _SIGN_FORM_MAX:
        return RedirectResponse(
            f"/sign/{token}?e={quote('That drawing is too large. Please clear it and draw again.')}",
            status_code=303)
    form = await request.form()
    name = (form.get("name", "") or "").strip()
    if form.get("agree") != "1":
        return RedirectResponse(f"/sign/{token}?e=Please+tick+the+box+to+agree.", status_code=303)
    try:
        drawn = _drawn_png(form.get("drawn", "") or "")
    except ValueError as e:
        return RedirectResponse(f"/sign/{token}?e={quote(str(e))}", status_code=303)
    try:
        await asyncio.to_thread(dsm.complete_request, folder, name,
                                form.get("tz", "UTC") or "UTC", drawn)
    except ValueError as e:
        return RedirectResponse(f"/sign/{token}?e={quote(str(e))}", status_code=303)
    except Exception:
        return RedirectResponse(
            f"/sign/{token}?e={quote('Something went wrong while signing. Please try again in a moment.')}",
            status_code=303)
    return RedirectResponse(f"/sign/{token}?done=1", status_code=303)


async def sign_decline(request: Request):
    token = request.path_params["token"]
    folder, data, err = _request_or_page(token)
    if err:
        return err
    if data.get("status") == "waiting" or "status" not in data:
        form = await request.form()
        try:
            await asyncio.to_thread(dsm.decline_request, folder, form.get("name", "") or "",
                                    form.get("reason", "") or "")
        except ValueError as e:
            return RedirectResponse(f"/sign/{token}?e={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/sign/{token}", status_code=303)


async def sign_file(request: Request):
    """The signed copy, for the person who signed (same token as the page)."""
    token = request.path_params["token"]
    folder, data, err = _request_or_page(token)
    if err:
        return err
    signed = dsm.request_files(folder, data)[1]
    if data.get("status") != "signed" or not os.path.isfile(signed):
        return RedirectResponse(f"/sign/{token}", status_code=303)
    resp = FileResponse(signed, filename=os.path.basename(signed), media_type="application/pdf")
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def icon_file(request: Request):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icon-512.png")
    if not os.path.isfile(path):
        return PlainTextResponse("not found", status_code=404)
    resp = FileResponse(path, media_type="image/png")
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


async def sign_font(request: Request):
    for path in dsm._TYPED_FONT_PATHS:
        if os.path.isfile(path):
            resp = FileResponse(path, media_type="font/ttf")
            resp.headers["Cache-Control"] = "public, max-age=604800"
            return resp
    return PlainTextResponse("not found", status_code=404)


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
            if OAUTH_STAGE is not None:
                subject = await asyncio.to_thread(OAUTH_STAGE.authenticate, token)
                if subject:
                    user = users_mod.oauth_stage_account(OAUTH_STAGE.issuer, subject)
                    root = users_mod.ensure_user_dirs(user["id"])
                    ctx = dsm.set_user_context(user["id"], root, root)
            elif token and token == TOKEN:
                ctx = dsm.set_user_context("owner", "", WORKDIR)
            elif token:
                user = users_mod.verify_token(token)
                if user is not None:
                    root = users_mod.ensure_user_dirs(user["id"])
                    ctx = dsm.set_user_context(user["id"], root, root)
            if ctx is None:
                challenge = {}
                if OAUTH_STAGE is not None:
                    challenge["WWW-Authenticate"] = (
                        f'Bearer resource_metadata="{OAUTH_STAGE.metadata_url}"'
                    )
                resp = PlainTextResponse("unauthorized", status_code=401, headers=challenge)
                await resp(scope, receive, send)
                return
            try:
                await self.app(scope, receive, send)
            finally:
                dsm.reset_user_context(ctx)
            return
        await self.app(scope, receive, send)


async def oauth_resource_metadata(request: Request):
    if OAUTH_STAGE is None:
        return PlainTextResponse("not found", status_code=404)
    return JSONResponse(OAUTH_STAGE.metadata())


async def oauth_stage_home(request: Request):
    return PlainTextResponse(
        "Document Signer staging. Connect using OAuth in Claude. Test files only.",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"},
    )


app = Starlette(routes=[
    *portal.portal_routes(),
    Route("/.well-known/oauth-protected-resource/mcp", oauth_resource_metadata, methods=["GET"]),
    Route("/.well-known/oauth-protected-resource", oauth_resource_metadata, methods=["GET"]),
    Route("/", oauth_stage_home if OAUTH_STAGE is not None else root_page, methods=["GET"]),
    Route("/stats", stats_page, methods=["GET"]),
    *([] if OAUTH_STAGE is not None else [
        Route("/get-key", get_key_page, methods=["GET"]),
        Route("/get-key", get_key_issue, methods=["POST"]),
    ]),
    Route("/d/{uuid}/{filename}", serve_download, methods=["GET"]),
    Route("/sign-font.ttf", sign_font, methods=["GET"]),
    Route("/icon-512.png", icon_file, methods=["GET"]),
    Route("/sign/{token}/file", sign_file, methods=["GET"]),
    Route("/sign/{token}", sign_page, methods=["GET"]),
    Route("/sign/{token}", sign_submit, methods=["POST"]),
    Route("/sign/{token}/decline", sign_decline, methods=["POST"]),
    Mount("/", app=mcp_app),
], lifespan=lifespan)
app.add_middleware(UserGate)

class _RedactLinks(logging.Filter):
    """Access logs must not hold working links: a /sign/ token is the only
    key to a signature request, and a /d/ id to a finished file."""
    _pattern = re.compile(r"(/sign/|/d/)[0-9a-f]{8,}")

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(self._pattern.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                                for a in record.args)
        if isinstance(record.msg, str):
            record.msg = self._pattern.sub(r"\1[redacted]", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactLinks())

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=dsm.mcp.settings.port, log_level="info")
