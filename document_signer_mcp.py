#!/usr/bin/env python3
"""Document Signer MCP server — sign, fill forms, merge and split PDFs as a connector.

The connector version of Document Signer (https://documentsigner.online/).
Every tool runs locally against files on the machine running this server —
nothing is uploaded to Document Signer or any third party.

Transports:
  stdio (default)        for Claude Desktop, Claude Code, Cursor, VS Code, Muse
  streamable HTTP        for remote connectors (e.g. ChatGPT) once hosted:
      python3 server.py --http            # path /mcp on $PORT (default 8000);
                                          # loopback-only unless MCP_HTTP_TOKEN is set

Environment:
  MCP_HTTP_TOKEN   bearer token required on every HTTP request when set;
                   without it, HTTP mode refuses to bind beyond localhost
  MCP_HTTP_HOST    bind host for HTTP mode (default 127.0.0.1, or 0.0.0.0 with a token)
  MCP_WORKDIR      if set, every tool path must resolve inside this directory
  MCP_PUBLIC_BASE_URL  if set, sign/merge/split results also carry a public
                   download URL ({base}/d/<uuid>/<filename>) for the finished
                   file; hosted_server.py serves those and expires the copies
                   after 1 hour, alongside portal uploads

Requires: pip install -r requirements.txt
"""
import argparse
import contextvars
import datetime
import hashlib
import io
import json
import math
import os
import shutil
import sys
import threading
import time
import uuid

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import Icon, ToolAnnotations
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject

SERVER_INSTRUCTIONS = """Document Signer signs, fills, merges and splits PDFs. Keep it effortless:
the person should only have to say what they want signed.

Getting the document in (don't send the person to a portal):
- A document you drafted in this chat: create_pdf with its text, each
  signature and date fields on separate lines. Use at least 30 underscores
  after "Signature:" and 20 after "Date:", e.g.
  "Signature: ______________________________" and "Date: ____________________".
- A file the person gave you in the chat: upload_file with its bytes
  (base64; for a large file send parts in order, with the SHA-256).
- Otherwise list_files shows what they already uploaded.

Signing for the person:
1. find_signature_spots to see the lines.
2. Confirm ONCE, in one short line: document, who signs, which line, and
   that today's date goes on the Date line if there is one. Example:
   "I'll sign consent.pdf as Alex Example beside 'By:' and date it — OK?"
   Don't ask again after a yes unless the confirmed placement cannot fit.
   If it cannot fit at a readable size, explain that nothing was signed and
   ask where to place it instead. Never move or drop a confirmed date silently.
3. sign_pdf with anchor= the label (anchor_index when it repeats),
   add_date=true when there's a Date line, tz= the person's timezone.
   Leave name empty to use their saved signature (or the name on their
   key); output_path can be left empty.
4. Show the preview and give the download link.
If they'd like to sign the same way every time, offer save_my_signature.
Signed the wrong line or the wrong document? undo_signature takes it off
(it goes back to the copy from before). A signing link sent by mistake:
cancel_signature_request.

Someone else needs to sign (a partner, client, landlord):
- Sign the person's own lines first, then request_signature on the signed
  copy for the other person's line (anchor_index if the label repeats).
- Give the person the ready-to-send message from the result.
- Later, signature_requests shows who has signed and gives the signed copy.

Results are visual signatures, not certified digital signatures; mention
it only if the person's situation might need a certified one."""

mcp = FastMCP(
    "document-signer",
    instructions=SERVER_INSTRUCTIONS,
    website_url="https://documentsigner.online/",
    icons=[
        Icon(
            src="https://documentsigner.online/icon-512.png",
            mimeType="image/png",
            sizes=["512x512"],
        )
    ],
)


def _annotations(title: str, *, read_only: bool, destructive: bool = False) -> ToolAnnotations:
    """Directory-grade tool annotations, kept truthful to what the code
    does. The read-only tools only ever read the PDFs they are pointed
    at — nothing is written anywhere — so they are read-only,
    non-destructive and idempotent. The write tools (sign / fill /
    merge / split) create NEW files, never modify their inputs and
    refuse to overwrite an existing output, so they are not read-only
    but also not destructive; they are not idempotent either (a signed
    result carries the current date, and a repeat call against an
    existing output errors instead of reproducing it). No tool talks
    to any external service, so openWorldHint is false throughout."""
    if read_only:
        return ToolAnnotations(title=title, readOnlyHint=True,
                               destructiveHint=False, idempotentHint=True,
                               openWorldHint=False)
    # undo_signature and cancel_signature_request delete something (the
    # mistaken signed copy; a waiting request), so they say so.
    return ToolAnnotations(title=title, readOnlyHint=False,
                           destructiveHint=destructive, idempotentHint=False,
                           openWorldHint=False)


_WORKDIR = os.environ.get("MCP_WORKDIR", "")

# ---------------------------------------------------------------------------
# Hosted multi-user context (round 4). hosted_server.py authenticates every
# /mcp request and calls set_user_context() for it; the tools below then
# confine that caller to their own workspace and apply the hosted quotas.
# In stdio / local mode no context is ever set and every tool behaves
# exactly as before.
#
#   user_id  "" in local mode; "owner" for Zee's MCP_HTTP_TOKEN; otherwise
#            the per-user id from users.py ("u_<hex>").
#   base     directory relative tool paths resolve against: the user's own
#            workspace folder; "" for the owner (legacy cwd-relative paths
#            like "demo-files/contract.pdf" keep working unchanged).
#   confine  directory every resolved path must stay inside: the user's
#            workspace; $MCP_WORKDIR for the owner / local HTTP mode.
# ---------------------------------------------------------------------------
_CTX_USER_ID: contextvars.ContextVar = contextvars.ContextVar("ds_user_id", default="")
_CTX_BASE: contextvars.ContextVar = contextvars.ContextVar("ds_base", default="")
_CTX_CONFINE: contextvars.ContextVar = contextvars.ContextVar("ds_confine", default="")


def set_user_context(user_id: str, base_dir: str, confine_dir: str):
    """Called by hosted_server.py per authenticated request. Returns the
    context tokens; pass them to reset_user_context() when done."""
    return (_CTX_USER_ID.set(user_id or ""),
            _CTX_BASE.set(base_dir or ""),
            _CTX_CONFINE.set(confine_dir or ""))


def reset_user_context(tokens) -> None:
    for var, tok in zip((_CTX_USER_ID, _CTX_BASE, _CTX_CONFINE), tokens):
        var.reset(tok)


def current_user_id() -> str:
    return _CTX_USER_ID.get()


def current_confine_root() -> str:
    return _CTX_CONFINE.get() or _WORKDIR


def _note_activation(kind: str) -> None:
    """Growth instrumentation: record a hosted user's FIRST tool call
    ("call"), first successful sign ("sign") or first successful form
    fill ("fill") — first-event timestamps only, via users.py (see
    stats.py for the readout). Best-effort by design: a bookkeeping
    failure must never break a tool call, and this is a no-op in local
    mode and for the owner, who has no user record. Nothing about the
    document (contents, filename, values) is ever passed or stored."""
    user_id = _CTX_USER_ID.get()
    if not user_id or user_id == "owner":
        return
    try:
        import users as _users_mod
        if kind == "call":
            _users_mod.note_tool_call(user_id)
        elif kind == "sign":
            _users_mod.note_sign_success(user_id)
        elif kind == "fill":
            _users_mod.note_fill_success(user_id)
    except Exception:
        pass


def _count_completed_customer_pdf(user_id: str) -> None:
    """Best-effort aggregate measurement, not part of writing the PDF."""
    if not user_id or user_id == "owner":
        return
    try:
        import stats as _stats_mod
        _stats_mod.record_sign_success()
    except Exception:
        pass


def _in_hosted_mode() -> bool:
    return bool(_CTX_USER_ID.get())


def _confine_root() -> str:
    return _CTX_CONFINE.get() or _WORKDIR


_OWNER_WORKSPACE_FOLDERS = {"uploads", "outputs"}


def _owner_workspace_key(path: str) -> str | None:
    """Short reference for an owner file in the two standard storage folders."""
    if current_user_id() != "owner" or not _confine_root() or not path:
        return None
    key = os.path.relpath(os.path.realpath(path), os.path.realpath(_confine_root()))
    if key.split(os.sep, 1)[0] in _OWNER_WORKSPACE_FOLDERS:
        return key
    return None


def _resolve(path: str) -> str:
    """Resolve an INPUT path for the current caller: in hosted mode a
    relative path is read against the caller's base directory (list_files
    returns paths like "uploads/contract.pdf"). Absolute paths and local
    mode pass through unchanged."""
    base = _CTX_BASE.get()
    if path and not os.path.isabs(path):
        if base:
            return os.path.join(base, path)
        # Owner demo paths (demo-files/...) still resolve relative to the
        # process. Only the documented workspace aliases use the workdir.
        if current_user_id() == "owner" and _confine_root() and (
            path.split(os.sep, 1)[0] in _OWNER_WORKSPACE_FOLDERS
        ):
            return os.path.join(_confine_root(), path)
    return path


def _resolve_output(path: str) -> str:
    """Resolve an OUTPUT path for the current caller. Hosted mode: a BARE
    filename (no directory part) lands in the caller's outputs/ folder —
    this fixes the old trap where a sensible output name like "signed.pdf"
    failed the workdir check (Claude round-3 #4). Other relative paths
    resolve against the caller's base; absolute paths pass through."""
    if not _in_hosted_mode() or not path:
        return path
    if os.path.dirname(path) in ("", "."):
        outdir = os.path.join(_confine_root(), "outputs")
        os.makedirs(outdir, exist_ok=True)
        return os.path.join(outdir, os.path.basename(path))
    return _resolve(path)


def _shown(path: str) -> str:
    """A path as the caller should see it. Hosted users get a short path
    inside their workspace ("outputs/signed.pdf"), never the server's real
    folders. The owner gets the same keys for uploads/ and outputs/, and
    keeps legacy paths elsewhere. Local mode is unchanged."""
    if not path or not _in_hosted_mode():
        return path
    if current_user_id() == "owner":
        return _owner_workspace_key(path) or path
    base = _CTX_BASE.get()
    try:
        if base and os.path.commonpath([os.path.realpath(path), os.path.realpath(base)]) \
                == os.path.realpath(base):
            return os.path.relpath(os.path.realpath(path), os.path.realpath(base))
    except ValueError:
        pass
    return os.path.basename(path)


def _scrub(text: str) -> str:
    """Replace any server folder of the caller's workspace in a message
    with nothing, so hosted users only ever see short paths."""
    if not text or not _in_hosted_mode() or current_user_id() == "owner":
        return text
    base = _CTX_BASE.get()
    for root in {base, os.path.realpath(base)} if base else ():
        if root:
            text = text.replace(root.rstrip("/") + "/", "")
    return text


# ---------------------------------------------------------------------------
# Hosted quotas (round 4): human-readable errors, never stack traces.
# Applied only when a hosted user context is active.
# ---------------------------------------------------------------------------
MAX_FILE_BYTES = 20 * 1024 * 1024          # per file
MAX_WORKSPACE_BYTES = 50 * 1024 * 1024     # per user
MAX_PAGES = 200                            # per operation
RATE_LIMIT_PER_MIN = int(os.environ.get("DS_RATE_LIMIT_PER_MIN", "60"))

_rate_lock = threading.Lock()
_rate_hits: dict = {}


_CTX_INTERNAL: contextvars.ContextVar = contextvars.ContextVar("ds_internal", default=False)
# How the signing-summary page names the signer when the signature is an
# image (a signature drawn on the signing page): set only internally.
_CTX_SIGNER_LABEL: contextvars.ContextVar = contextvars.ContextVar("ds_signer_label", default="")


def _internal_call(fn, *args, **kwargs):
    """Call another tool from inside a tool without counting it again
    against the caller's per-minute limit."""
    tok = _CTX_INTERNAL.set(True)
    try:
        return fn(*args, **kwargs)
    finally:
        _CTX_INTERNAL.reset(tok)


def _gate_rate() -> None:
    if _CTX_INTERNAL.get():
        return
    # Every tool calls _gate_rate() first, so this is the single place
    # that sees every tool call: note the caller's first one (activation
    # instrumentation — a no-op outside hosted user context).
    _note_activation("call")
    if not _in_hosted_mode():
        return
    user = _CTX_USER_ID.get()
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(user, []) if now - t < 60.0]
        if len(hits) >= RATE_LIMIT_PER_MIN:
            _rate_hits[user] = hits
            raise ValueError(
                f"Rate limit reached: the hosted service allows "
                f"{RATE_LIMIT_PER_MIN} tool calls per minute per user. "
                f"Wait a few seconds and try again.")
        hits.append(now)
        _rate_hits[user] = hits


def _gate_file_size(path: str) -> None:
    if not _in_hosted_mode():
        return
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size > MAX_FILE_BYTES:
        raise ValueError(
            f"{os.path.basename(path)} is {size / 1048576:.1f} MB — larger than "
            f"the hosted limit of 20 MB per file. Split or compress it first; "
            f"hosted files are also deleted automatically one hour after upload.")


def _gate_pages(count: int, what: str = "document") -> None:
    if not _in_hosted_mode():
        return
    if count > MAX_PAGES:
        raise ValueError(
            f"That {what} has {count} pages — the hosted limit is "
            f"{MAX_PAGES} pages per operation. Split it into smaller parts first.")


def _workspace_usage() -> int:
    root = _confine_root()
    total = 0
    if not root or not os.path.isdir(root):
        return 0
    # The owner's workspace is the whole workdir MINUS the users/ subtree —
    # each user has their own 50 MB cap, and one user's files must never
    # count against (or block) the owner or anyone else.
    skip_users = bool(_WORKDIR) and os.path.realpath(root) == os.path.realpath(_WORKDIR)
    for dirpath, dirs, files in os.walk(root):
        if skip_users and os.path.realpath(dirpath) == os.path.realpath(root):
            dirs[:] = [d for d in dirs if d not in ("users", "requests", "profile")]
        for name in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def _gate_storage(extra_bytes: int = 0) -> None:
    if not _in_hosted_mode():
        return
    if _workspace_usage() + extra_bytes > MAX_WORKSPACE_BYTES:
        raise ValueError(
            "Your hosted workspace is full (50 MB limit per user). Files are "
            "deleted automatically one hour after they are created — wait for "
            "older files to expire, or work with smaller files.")


def _within_workdir(path: str) -> None:
    root = _confine_root()
    if not root:
        return
    root = os.path.realpath(root)
    if os.path.commonpath([os.path.realpath(path), root]) != root:
        raise ValueError(f"That file is outside the allowed working directory (your workspace): {_shown(path)}" if _in_hosted_mode() and current_user_id() != "owner"
                         else f"Path is outside the allowed working directory ({root}): {path}")


def _check_new_output(input_path: str, output_path: str) -> None:
    """The output must be a genuinely new file: never the input (by path or by
    hard link), and never an existing file that would be silently overwritten."""
    _within_workdir(output_path)
    if os.path.realpath(input_path) == os.path.realpath(output_path):
        raise ValueError("Output must differ from the input — the original is never overwritten.")
    if os.path.exists(output_path):
        if os.path.isfile(output_path) and os.path.samefile(input_path, output_path):
            raise ValueError("Output is the same file as the input (hard link) — "
                             "the original is never overwritten.")
        raise ValueError(f"Output file already exists and will not be overwritten: "
                         f"{_shown(output_path)} — pick a new output name.")


def _check_paths(input_path: str, output_path: str) -> None:
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {_shown(input_path)}")
    _within_workdir(input_path)
    _check_new_output(input_path, output_path)


def _open_reader(path: str) -> PdfReader:
    reader = PdfReader(path)
    if reader.is_encrypted:
        raise ValueError(f"{_shown(path)} is password-protected — decrypt it first; encrypted PDFs are not supported.")
    return reader


def _char_width(ch: str, font_dict, font_size: float) -> float:
    """Width of one character in unscaled text units (before the text
    matrix's own scale): font /Widths first, reportlab metrics for the
    standard fonts second, a half-em guess last."""
    try:
        widths = font_dict["/Widths"]
        first = int(font_dict["/FirstChar"])
        idx = ord(ch) - first
        if 0 <= idx < len(widths):
            return float(widths[idx]) / 1000.0 * font_size
    except Exception:
        pass
    try:
        from reportlab.pdfbase import pdfmetrics
        base = str(font_dict.get("/BaseFont", "")).lstrip("/")
        if "+" in base:  # subset prefix, e.g. ABCDEF+Helvetica-Bold
            base = base.split("+", 1)[1]
        if base in pdfmetrics.getRegisteredFontNames() or base in (
                "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique",
                "Times-Roman", "Times-Bold", "Times-Italic", "Times-BoldItalic",
                "Courier", "Courier-Bold", "Courier-Oblique", "Courier-BoldOblique"):
            return pdfmetrics.stringWidth(ch, base, font_size)
    except Exception:
        pass
    return font_size * 0.5


# Characters that make up a fill-in line on a form ("Signature: ______",
# "Date: . . . .") — a signature is meant to sit ON the line, so these
# never count as the "next text element" that bounds a signature's width.
_FILL_CHARS = "_.-–—·…"


def _find_anchor_matches(page, anchor: str):
    """Locate every occurrence of `anchor` text on a PDF page using pypdf
    text extraction with positions. Returns a list of matches in reading
    order (top line first, left to right within a line). Each match is a
    dict: end_x / baseline_y in page user-space points (the point
    immediately after the anchor text, on its baseline), line (the full
    text of the line the match sits on), start_x / font_size and bbox —
    the anchor text's approximate bounding box (x0, y0, x1, y1). Matching
    is case-insensitive and whitespace-normalised. Empty list when the
    anchor does not appear on the page."""
    segments = []

    def visitor(text, cm, tm, font_dict, font_size):
        if not text:
            return
        # Combine the text matrix with the current transformation matrix.
        a = tm[0] * cm[0] + tm[1] * cm[2]
        b = tm[0] * cm[1] + tm[1] * cm[3]
        e = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        f = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        xscale = math.hypot(a, b) or 1.0
        segments.append({"text": text, "x": e, "y": f, "xscale": xscale,
                         "font_dict": font_dict, "font_size": font_size})

    page.extract_text(visitor_text=visitor)
    if not segments:
        return []

    # Group segments into lines by baseline y, then order each line by x.
    segments.sort(key=lambda s: (-s["y"], s["x"]))
    lines = []
    for seg in segments:
        if lines and abs(seg["y"] - lines[-1][0]["y"]) <= 2.0:
            lines[-1].append(seg)
        else:
            lines.append([seg])

    # Matching is tolerant (round 4): case-insensitive and whitespace-
    # normalised — "signature :" finds "Signature:", extra spaces in the
    # document don't matter. Both the line text and the anchor are reduced
    # to lowercase with ALL whitespace removed; an index map ties every
    # normalised character back to its original char so positions stay
    # exact. The refuse-to-guess rule for multiple matches is unchanged.
    needle = "".join(ch for ch in anchor.lower() if not ch.isspace())
    matches = []
    if not needle:
        return matches
    for line in lines:
        line.sort(key=lambda s: s["x"])
        chars = []  # (char, x_start, x_end, font_size)
        for seg in line:
            x = seg["x"]
            for ch in seg["text"]:
                w = _char_width(ch, seg["font_dict"], seg["font_size"]) * seg["xscale"]
                chars.append((ch, x, x + w, float(seg["font_size"] or 0)))
                x += w
        text = "".join(c[0] for c in chars)
        norm = []  # (normalised char, index into chars)
        for ci, c in enumerate(chars):
            if not c[0].isspace():
                norm.append((c[0].lower(), ci))
        norm_text = "".join(c for c, _ in norm)
        start = 0
        while True:
            idx = norm_text.find(needle, start)
            if idx < 0:
                break
            first = norm[idx][1]
            last = norm[idx + len(needle) - 1][1]
            fs = chars[first][3] or 10.0
            # The next real text element on this line after the match:
            # fill-in lines (underscores, dots, dashes) and spaces don't
            # count — a signature is meant to sit ON the line. Anything
            # else (a "Date:" label, a name, punctuation) bounds how wide
            # a signature beside this anchor may grow (round 5).
            next_x = None
            for j in range(last + 1, len(chars)):
                cj = chars[j][0]
                if cj.isspace() or cj in _FILL_CHARS:
                    continue
                if cj == ":" and j == last + 1:
                    continue  # the label's own colon, e.g. anchor "Signature"
                next_x = chars[j][1]
                break
            # Treat a nearby, continuous underscore run as a bounded field.
            # Do not infer a field from punctuation, a distant table cell or
            # vector rules that have no corresponding text coordinates.
            j = last + 1
            if j < len(chars) and chars[j][0] == ":":
                j += 1
            while j < len(chars) and chars[j][0] in " \t":
                j += 1
            fill_end_x = None
            if j < len(chars) and 0 <= chars[j][1] - chars[last][2] <= 2.5 * fs:
                first_fill = j
                while j < len(chars) and chars[j][0] == "_" and (
                        j == first_fill or abs(chars[j][1] - chars[j-1][2]) <= 2.0):
                    j += 1
                if j - first_fill >= 3:
                    fill_end_x = chars[j-1][2]
            matches.append({
                "fill_end_x": fill_end_x,
                "end_x": chars[last][2],
                "baseline_y": line[0]["y"],
                "line": text.strip(),
                # Bounding box of the anchor text itself (approximate:
                # baseline minus a quarter-em descender, plus one em up).
                "start_x": chars[first][1],
                "font_size": fs,
                "next_x": next_x,
                "bbox": (chars[first][1], line[0]["y"] - 0.25 * fs,
                         chars[last][2], line[0]["y"] + fs),
            })
            start = idx + 1
    return matches


def _find_anchor(page, anchor: str):
    """First anchor match only, as (end_x, baseline_y) — see
    _find_anchor_matches for the all-matches version."""
    found = _find_anchor_matches(page, anchor)
    if not found:
        return None
    return found[0]["end_x"], found[0]["baseline_y"]


_registry_lock = threading.Lock()


def _record_download(root: str, uid: str, user_id: str, dest: str) -> None:
    """Record a download copy in <server root>/downloads.json:
    uuid -> {user, created, file, path}. hosted_server.py's /d/ route reads
    this to enforce the 60-minute expiry from the recorded creation time and
    to know which user a copy belongs to (one user's files never appear in
    another's list_files). Best-effort: a failed record write never breaks
    the tool call (the /d/ route falls back to the legacy on-disk layout
    for owner copies)."""
    try:
        path = os.path.join(root, "downloads.json")
        with _registry_lock:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            data[uid] = {"user": user_id or "owner", "created": time.time(),
                         "file": os.path.basename(dest), "path": dest}
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)
    except Exception:
        pass


def _public_download_url(output_path: str):
    """When MCP_PUBLIC_BASE_URL is set (hosted mode), copy the output into a
    download folder and return its public download URL, so a chat client can
    hand the finished file back to the user. Copies for regular users live
    under their own workspace (users/<id>/d/<uuid>/); owner copies keep the
    legacy <workdir>/d/<uuid>/ layout. Every copy is recorded in
    downloads.json with its owner and creation time, and the copies expire
    on the same 1-hour retention as uploads. Returns None when no public
    base URL is configured (local/stdio mode)."""
    base = os.environ.get("MCP_PUBLIC_BASE_URL", "").rstrip("/")
    if not base:
        return None
    try:
        src = os.path.realpath(output_path)
        root = os.path.realpath(_WORKDIR) if _WORKDIR else os.path.dirname(src)
        uid = uuid.uuid4().hex
        user_id = current_user_id()
        if user_id and user_id != "owner":
            dest_dir = os.path.join(root, "users", user_id, "d", uid)
        else:
            dest_dir = os.path.join(root, "d", uid)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(src))
        shutil.copyfile(src, dest)
        _record_download(root, uid, user_id, dest)
        return f"{base}/d/{uid}/{os.path.basename(src)}"
    except OSError:
        return None


def _with_download(result: str, output_paths) -> str:
    result = _scrub(result)
    if _CTX_INTERNAL.get():
        return result  # a tool calling a tool: no extra download copy
    if isinstance(output_paths, str):
        output_paths = [output_paths]
    urls = [u for u in (_public_download_url(p) for p in output_paths) if u]
    if not urls:
        return result
    if len(urls) == 1:
        return result + f"\nDownload the finished file here: {urls[0]}"
    listing = "\n".join(f"  {u}" for u in urls)
    return result + f"\nDownload the finished files here:\n{listing}"


@mcp.tool(title="PDF info", annotations=_annotations("PDF info", read_only=True))
def pdf_info(input_path: str) -> str:
    """Report a PDF's page count, encryption status and page sizes.

    Use this before signing or splitting so placement and page choices are
    based on the real document."""
    _gate_rate()
    input_path = _resolve(input_path)
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {_shown(input_path)}")
    _within_workdir(input_path)
    _gate_file_size(input_path)
    reader = PdfReader(input_path)
    if reader.is_encrypted:
        return (f"{os.path.basename(input_path)}: encrypted: True — the file is "
                f"password-protected, so page details cannot be read and the other "
                f"tools cannot process it until it is decrypted.")
    lines = [f"{os.path.basename(input_path)}: {len(reader.pages)} page(s), encrypted: {reader.is_encrypted}"]
    for i, page in enumerate(reader.pages, 1):
        lines.append(f"  page {i}: {float(page.mediabox.width):.0f} x {float(page.mediabox.height):.0f} pts")
    return "\n".join(lines)


# Labels find_signature_spots looks for — the places documents conventionally
# ask for a signature, initials, a date or a printed name.
_SPOT_LABELS = ("Signature", "Sign here", "Sign:", "Initials", "Date:", "Name:")


@mcp.tool(title="Find signature spots", annotations=_annotations("Find signature spots", read_only=True))
def find_signature_spots(input_path: str) -> str:
    """Scan a PDF for candidate signing spots and list them, grouped by page.

    Looks for the labels documents conventionally use — "Signature",
    "Sign here", "Sign:", "Initials", "Date:", "Name:" — using the same
    forgiving matching as sign_pdf's anchors (case-insensitive,
    whitespace-normalised). Each spot is reported with its page number and
    bounding box (PDF points, origin bottom-left), so a following sign_pdf
    call can use the label as its anchor. Read-only: nothing is written.
    A PDF with no text layer (a scan) has no findable spots and is reported
    as such."""
    _gate_rate()
    input_path = _resolve(input_path)
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {_shown(input_path)}")
    _within_workdir(input_path)
    _gate_file_size(input_path)
    reader = _open_reader(input_path)
    _gate_pages(len(reader.pages))
    base = os.path.basename(input_path)
    lines = []
    total = 0
    pages_with = 0
    for i, page in enumerate(reader.pages, 1):
        spots = []
        for label in _SPOT_LABELS:
            for m in _find_anchor_matches(page, label):
                spots.append((m, label))
        if not spots:
            continue
        pages_with += 1
        # Reading order: top line first (higher bbox top first), then left
        # to right within a line.
        spots.sort(key=lambda s: (-s[0]["bbox"][3], s[0]["bbox"][0]))
        lines.append(f"Page {i} ({float(page.mediabox.width):.0f} x "
                     f"{float(page.mediabox.height):.0f} pts):")
        for m, label in spots:
            bx = m["bbox"]
            lines.append(f'  "{label}" — bbox=({bx[0]:.0f}, {bx[1]:.0f}, '
                         f'{bx[2]:.0f}, {bx[3]:.0f}) — line: "{m["line"][:80]}"')
            total += 1
    if not total:
        return (f"{base}: no candidate signing spots found — none of the "
                f"labels {', '.join(repr(l) for l in _SPOT_LABELS)} appear in "
                f"the document's text layer. The PDF may be a scan (no text "
                f"layer), or its labels are worded differently; sign_pdf can "
                f"still place a signature by position or x/y.")
    header = (f"{base}: {total} candidate signing spot(s) on {pages_with} "
              f"page(s). Coordinates: PDF points, origin at the bottom-left. "
              f"Use a spot's label as sign_pdf's anchor to sign beside it.")
    return header + "\n" + "\n".join(lines)


_TYPED_FONT_NAME = "GreatVibes"
_FONT_DIR = os.path.dirname(os.path.abspath(__file__))
_TYPED_FONT_PATHS = (
    os.path.join(_FONT_DIR, "assets", "GreatVibes-Regular.ttf"),
    os.path.join(_FONT_DIR, "..", "assets", "GreatVibes-Regular.ttf"),
)
_typed_font_ok = None  # None = not tried yet


def _typed_font() -> str:
    """The font for typed signatures: the bundled Great Vibes TTF — the
    same handwriting font the web app uses by default for typed signatures
    (SIL Open Font License 1.1; see assets/OFL.txt) — registered with
    reportlab once. Falls back to the built-in Times-Italic if the bundled
    font is missing or unreadable, so signing never breaks over a font."""
    global _typed_font_ok
    if _typed_font_ok is None:
        _typed_font_ok = False
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        for path in _TYPED_FONT_PATHS:
            try:
                if os.path.isfile(path):
                    pdfmetrics.registerFont(TTFont(_TYPED_FONT_NAME, path))
                    _typed_font_ok = True
                    break
            except Exception:
                continue
    return _TYPED_FONT_NAME if _typed_font_ok else "Times-Italic"


def _typed_font_size() -> int:
    # Great Vibes designs small for its point size; 36pt reads like a real
    # signature next to 10-12pt body text. Times-Italic keeps the old 28.
    return 36 if _typed_font() == _TYPED_FONT_NAME else 28


# ---------------------------------------------------------------------------
# Signature geometry (round 5). A typed name is measured in the handwriting
# font and SHRUNK to fit the space it is given: beside an anchor, the space
# runs from the anchor's end to the next real text element on the line (a
# "Date:" label, say) or to the page edge, whichever is nearer — and never
# beyond the documented 180 pt anchor cap. (Round 4 measured the name AFTER
# applying the cap to the requested width, so a long name rendered at full
# size, was clamped back against the page edge, and silently overprinted
# the label and whatever followed it.) If a name cannot fit even at
# MIN_TYPED_FONT_SIZE the tool errors — a signature is never silently
# allowed to overprint something else.
# ---------------------------------------------------------------------------
ANCHOR_WIDTH_CAP = 180.0
ANCHOR_EDGE_MARGIN = 36.0
MIN_TYPED_FONT_SIZE = 12.0


def _typed_text_width(name: str, font_size: float) -> float:
    from reportlab.pdfbase import pdfmetrics
    return pdfmetrics.stringWidth(name, _typed_font(), font_size)


def _fit_typed(name: str, avail_text_w: float, where: str):
    """(font_size, text_width) for a typed name fitted into avail_text_w
    points of horizontal space, shrinking the handwriting font from its
    standard size as needed. Raises a clear ValueError when the name
    cannot fit even at the minimum legible size."""
    base = float(_typed_font_size())
    text_w = _typed_text_width(name, base)
    if text_w <= avail_text_w:
        return base, text_w
    if text_w <= 0:
        return base, text_w
    size = base * avail_text_w / text_w
    if size < MIN_TYPED_FONT_SIZE:
        need = _typed_text_width(name, MIN_TYPED_FONT_SIZE)
        raise ValueError(
            f'The name "{name}" does not fit {where}: even at the smallest '
            f"legible size ({MIN_TYPED_FONT_SIZE:.0f} pt) it needs "
            f"{need:.0f} pts, but only {max(avail_text_w, 0.0):.0f} pts are "
            f"available there. Nothing was signed. Use a shorter name or "
            f"initials, place the signature somewhere with more room "
            f"(position or x/y), or use a signature image instead.")
    return size, _typed_text_width(name, size)


def _image_size(signature_image: str, w: float):
    """(w, h) for a signature image scaled to width w, aspect preserved."""
    from PIL import Image
    if not os.path.isfile(signature_image):
        raise ValueError(f"Signature image not found: {signature_image}")
    with Image.open(signature_image) as im:
        iw, ih = im.size
    return float(w), float(w) * ih / iw


def _sig_geometry(name: str, signature_image: str, width: float, anchor_mode: bool):
    """(w, h) in points of the signature stamp at the STANDARD font size.
    Typed placement now goes through _fit_typed so an over-wide name
    shrinks instead of overflowing; this remains for the image paths and
    as the dry-run fallback geometry."""
    w = float(width)
    if anchor_mode:
        w = min(w, ANCHOR_WIDTH_CAP)
    if signature_image:
        return _image_size(signature_image, w)
    font_size = _typed_font_size()
    text_w = _typed_text_width(name, font_size)
    w = text_w + 8 if anchor_mode else max(w, text_w + 8)
    return w, font_size * 1.3


def _render_overlay(page_w: float, page_h: float, ops: list):
    """A one-page PDF holding the given stamp ops, ready to merge onto a
    page of that size. Ops:
      {"kind": "sig", "image": path-or-"", "name": str, "px", "py", "w",
       "h", "font_size"} — a signature stamp (image or typed name)
      {"kind": "text", "x", "y", "text", "font", "size", "color"} — one
       line of text (a date, initials), drawn with its baseline at y.
    The canvas is invariant=1 so identical inputs produce byte-identical
    overlays — reproducible outputs, which the signing-summary hashes and
    their tests rely on."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import HexColor

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h), invariant=1)
    for op in ops:
        if op["kind"] == "sig":
            if op.get("image"):
                c.drawImage(op["image"], op["px"], op["py"], width=op["w"],
                            height=op["h"], mask="auto",
                            preserveAspectRatio=True)
            else:
                c.setFillColor(HexColor("#14213d"))
                c.setFont(_typed_font(), op["font_size"])
                c.drawString(op["px"] + 4, op["py"] + 8, op["name"])
        else:
            c.setFillColor(HexColor(op.get("color", "#333333")))
            c.setFont(op.get("font", "Helvetica"), op.get("size", 11))
            c.drawString(op["x"], op["y"], op["text"])
    c.save()
    buf.seek(0)
    return PdfReader(buf).pages[0]


def _tzinfo(tz_name: str):
    """A zoneinfo tzinfo for an IANA name, with a clear error otherwise."""
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(tz_name or "UTC")
    except Exception:
        raise ValueError(
            f'Unknown timezone "{tz_name}" — use an IANA timezone name '
            f'like "America/New_York", "Europe/London" or "UTC".')


def _date_in_tz(tz_name: str, instant=None) -> datetime.date:
    """The calendar date in tz_name at `instant` (an aware datetime;
    default: right now). Split out so the day-boundary conversion is
    directly testable."""
    tz = _tzinfo(tz_name)
    now = instant or datetime.datetime.now(datetime.timezone.utc)
    return now.astimezone(tz).date()


def _resolve_tz(tz_param: str) -> str:
    """The timezone a stamp actually uses, resolved in order: the
    caller's explicit `tz` parameter, then the server-configured
    DS_DEFAULT_TZ environment variable, then UTC. Pure string
    resolution — the winner is validated by _tzinfo when a stamp is
    actually computed, so an unused bad value never fails a call that
    stamps no date."""
    return ((tz_param or "").strip()
            or os.environ.get("DS_DEFAULT_TZ", "").strip()
            or "UTC")


def _preview_png(pdf_path: str, page_idx: int):
    """PNG bytes rendering one page of a finished PDF — the preview image
    sign_pdf returns next to its text result — or None when no renderer
    is available: a missing preview must never fail a signing. Rendered
    with PyMuPDF at 150 DPI, stepping down until the PNG is under
    ~1.5 MB."""
    try:
        import pymupdf
    except Exception:
        try:
            import fitz as pymupdf  # PyMuPDF < 2 import name
        except Exception:
            return None
    try:
        doc = pymupdf.open(pdf_path)
        try:
            if not 0 <= page_idx < len(doc):
                return None
            data = None
            for dpi in (150, 120, 100, 80):
                data = doc[page_idx].get_pixmap(dpi=dpi).tobytes("png")
                if len(data) <= 1_500_000:
                    break
            return data
        finally:
            doc.close()
    except Exception:
        return None


def _summary_page(page_w: float, page_h: float, signer_label: str,
                  timestamp: str, orig_name: str, orig_hash: str,
                  signed_hash: str):
    """The signing-summary page appended when add_summary_page=true: who
    signed, when (with timezone), and SHA-256 hashes of the original file
    and of the signed file. The signed hash is computed BEFORE this page
    is added, and the page says so, so it can always be re-verified
    against the signed document itself."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import HexColor

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h), invariant=1)
    x = 56.0
    y = page_h - 72.0
    c.setFillColor(HexColor("#14213d"))
    c.setFont("Helvetica-Bold", 17)
    c.drawString(x, y, "Signing summary")
    y -= 32
    c.setFillColor(HexColor("#1c2430"))
    for label, value in (("Signer:", signer_label),
                         ("Signed at:", timestamp),
                         ("Original file:", orig_name)):
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x, y, label)
        c.setFont("Helvetica", 11)
        c.drawString(x + 92, y, value)
        y -= 19
    y -= 8
    for label, digest in (
            ("SHA-256 of the original file:", orig_hash),
            ("SHA-256 of the signed file, computed before this summary "
             "page was added:", signed_hash)):
        c.setFont("Helvetica", 11)
        c.drawString(x, y, label)
        y -= 15
        c.setFont("Courier", 9.5)
        c.drawString(x, y, digest)
        y -= 26
    c.setFont("Helvetica-Oblique", 11)
    c.drawString(x, y, "This is a visual signature placement record, not a "
                       "certified digital signature.")
    c.save()
    buf.seek(0)
    return PdfReader(buf).pages[0]


@mcp.tool(title="Sign PDF", annotations=_annotations("Sign PDF", read_only=False))
def sign_pdf(input_path: str, output_path: str = "", name: str = "", signature_image: str = "",
             page: str = "last", position: str = "bottom-right", width: float = 180,
             add_date: bool = False, x: float = -1, y: float = -1, anchor: str = "",
             anchor_index: int = 0, offset_x: float = 0, offset_y: float = 0,
             dry_run: bool = False, placements: str = "",
             date_anchor: str = "", date_anchor_index: int = 0, tz: str = "",
             initials: str = "", initials_all_pages: bool = True,
             add_summary_page: bool | None = None) -> list:
    """Place a signature on a PDF and write the signed copy to output_path.

    IMPORTANT — before calling this tool you must have confirmed with the user:
    (1) the exact document, (2) who is signing, and (3) where the signature
    goes. Never sign on assumption. The original file is never overwritten.

    Signature source — give at most one of:
      name:            a typed signature (the signer's name, rendered in a
                       handwriting font — Great Vibes, the same font the web
                       app uses for typed signatures)
      signature_image: path to a PNG/JPG image of a handwritten signature
      Give neither to use the signature saved with save_my_signature (and
      its timezone, when tz is not given).

    Placement:
      anchor:   PREFERRED when the page has a signature label. Give the label
                text as printed on the page, e.g. anchor="Signature:" —
                the signature is placed immediately to the right of that text,
                on the same line, sized to fit beside it (width capped at
                180 pts). A typed name is SHRUNK to fit the space beside the
                label — it stops before the next label or text on the line
                (a "Date:" field, say), the end of a recognized underscore
                field, and the page edge; if it cannot fit at a legible size
                the tool errors instead of letting it
                overprint anything. Matching is forgiving: case-insensitive
                and whitespace-normalised, so "signature :" finds "Signature:".
                If the anchor text is not found on the chosen page
                the tool errors and signs nothing, so a signature is never
                silently misplaced. When anchor is given it wins over
                `position` (explicit x/y still override).
      anchor_index: when the anchor text appears MORE THAN ONCE on the page,
                the tool refuses to guess and errors, listing every match.
                Pass anchor_index (1-based, in reading order) to choose which
                occurrence to sign beside.
      offset_x / offset_y: fine adjustment in points applied to an anchor
                placement (positive x moves right, positive y moves up).
      page:     1-based page number or "last" (default "last")
      position: bottom-right | bottom-left | top-right | top-left
      width:    signature width in PDF points (default 180)
      x, y:     explicit position in points from the bottom-left corner;
                leave at -1 to use `position`
      add_date: also stamp today's date. Placement is automatic: when
                the signing page has a "Date:" label that can be chosen
                unambiguously (one on the signature's own line wins, else
                the one just below it), the date is stamped beside it —
                with placements, each signature gets its own Date line; when no label can be
                chosen — none on the page, several ambiguous ones, or
                one the date would not fit beside — the date goes under
                the signature instead and the result text says why.
                Explicit x/y placement keeps the date under the
                signature. A recognized underscore date field uses an
                abbreviated month if needed. If neither format fits legibly,
                the operation stops without writing a signed copy.
      date_anchor: label text for the DATE, e.g. "Date:" — the explicit
                form of the automatic placement above. When given, the
                date is stamped beside that label (on the signing page)
                instead of under the signature, and add_date is implied.
                Same forgiving matching and refuse-to-guess rules as
                `anchor`; date_anchor_index (1-based) picks between
                multiple matches. The date is also fitted: if it would run
                into the next text or the page edge, the tool errors.
      tz:       the signer's timezone, e.g. "America/New_York" — pass
                it whenever you know where the signer is. An IANA
                timezone name used to compute the stamped date (and the
                summary-page timestamp). Defaults to the server default
                (the DS_DEFAULT_TZ environment variable) or UTC. The
                result text states the date used and the timezone.
      initials: optional initials (e.g. "ZL"), stamped in the handwriting
                font at the bottom-right of pages — see initials_all_pages.
      initials_all_pages: when true (the default), initials go on every
                page EXCEPT the last — the common "initial each page, sign
                the last" pattern (a 1-page PDF gets them on its only
                page). When false, initials go on the first page only.
      add_summary_page: append a final "Signing summary" page recording
                the signer, the timestamp (with timezone) and the SHA-256
                hashes of the original and signed files. The signed hash
                is computed before the summary page is added, and the page
                says so. Default: on for the hosted connector, off locally;
                pass true or false to choose.
      dry_run:  when true, write NOTHING — return a report of where the
                signature would go (anchor matches with page, coordinates,
                occurrence count and page size) so placement can be checked
                before anything is signed. output_path may be left empty.
      placements: optional JSON list for signing several places in ONE call,
                e.g. [{"page": 1, "anchor": "Signature:", "anchor_index": 1},
                {"page": 2, "anchor": "Signature:", "anchor_index": 1}].
                Each item takes page / anchor / anchor_index / offset_x /
                offset_y; the same name or signature_image is used for all.
                The ambiguity rule applies per item. When placements is
                given, the single-placement parameters are ignored.

    output_path: on the hosted connector, a BARE filename (e.g. "signed.pdf")
    is fine — the file lands in your outputs/ folder and list_files shows it
    there. Paths with directories must stay inside your own workspace.

    If the PDF's form fields are already filled in, they are flattened into
    the page before signing (the values become un-editable) and the result
    text says so. Empty, unfilled fields are left fillable.

    Alongside the result text, the tool returns a PNG preview image of the
    first signed page (when a page renderer is available) so the placement
    can be eyeballed before the file is used.

    This places a visual signature, like signing a printed page. It is NOT a
    certified digital signature and provides no identity verification or audit
    trail — say so if the user's situation may require one. Note: if the PDF
    already carries a certified digital signature, modifying it will
    invalidate that signature — warn the user before proceeding."""
    import json as _json

    _gate_rate()
    # The timezone every stamp in this call uses: the caller's `tz`,
    # else the server-configured DS_DEFAULT_TZ, else UTC.
    signed_as_note = ""
    if not name and not signature_image:
        saved = _load_profile()
        if saved.get("signature_image") and os.path.isfile(saved["signature_image"]):
            signature_image = saved["signature_image"]
        elif saved.get("name"):
            name = saved["name"]
        elif _account_name():
            name = _account_name()
            signed_as_note = (f' Signed as "{name}" (the name on your key) — say '
                              f'"save my signature as …" to use a different one.')
        if not tz and saved.get("timezone"):
            tz = saved["timezone"]
    elif not tz:
        tz = _load_profile().get("timezone", "")
    signer_display = " ".join((name or "").split())
    if name:
        name = "  ".join(name.split())  # handwriting fonts run words together
    tz = _resolve_tz(tz)
    if add_summary_page is None:
        add_summary_page = _in_hosted_mode()
    if bool(name) == bool(signature_image):
        if not name:
            raise ValueError("Who is signing? Give `name` (a typed signature) or "
                             "`signature_image` — or save a signature once with "
                             "save_my_signature and it is used automatically.")
        raise ValueError("Give only one of `name` or `signature_image`.")
    input_path = _resolve(input_path)
    if signature_image:
        signature_image = _resolve(signature_image)
        if not os.path.isfile(signature_image):
            raise ValueError(f"Signature image not found: {_shown(signature_image)}")
        _within_workdir(signature_image)
    if not os.path.isfile(input_path):
        raise ValueError(f"Input file not found: {_shown(input_path)}")
    if not output_path and not dry_run:
        stem = os.path.splitext(os.path.basename(input_path))[0]
        output_path = f"{stem}-signed.pdf"
        n_try = 2
        while os.path.exists(_resolve_output(output_path)):
            output_path = f"{stem}-signed-{n_try}.pdf"
            n_try += 1
        if not _in_hosted_mode():
            output_path = os.path.join(os.path.dirname(input_path), output_path)
    _within_workdir(input_path)
    _gate_file_size(input_path)
    if signature_image:
        _gate_file_size(signature_image)
    reader = _open_reader(input_path)
    n = len(reader.pages)
    _gate_pages(n)

    # ---- Date preparation: the stamped date is computed in `tz` (already
    # resolved above: parameter → DS_DEFAULT_TZ → UTC) — never silently
    # in the server's own timezone. The timezone is validated up front
    # so a bad name fails before any placement work happens. ----
    want_date = bool(add_date or date_anchor)
    date_str = ""
    if want_date or add_summary_page:
        _tzinfo(tz)  # raises a clear error for an unknown timezone name
        signing_day = _date_in_tz(tz)
        date_str = signing_day.strftime("%d %B %Y")
        compact_date = signing_day.strftime("%d %b %Y")

    # ---- Build the job list: one job per signature to place ----
    jobs = []
    if placements:
        try:
            items = _json.loads(placements)
        except Exception:
            raise ValueError('placements must be a JSON list like '
                             '[{"page": 1, "anchor": "Signature:", "anchor_index": 1}]')
        if not isinstance(items, list) or not items:
            raise ValueError("placements must be a non-empty JSON list.")
        for i, it in enumerate(items, 1):
            if not isinstance(it, dict) or not it.get("anchor"):
                raise ValueError(f'placements item {i} must be an object with an '
                                 f'"anchor" — placements are anchor-based.')
            p = it.get("page", "last")
            pidx = n - 1 if p == "last" else int(p) - 1
            if not 0 <= pidx < n:
                raise ValueError(f"placements item {i}: page {p} is out of range — "
                                 f"the PDF has {n} page(s).")
            jobs.append({"page_idx": pidx, "anchor": str(it["anchor"]),
                         "anchor_index": int(it.get("anchor_index", 0) or 0),
                         "offset_x": float(it.get("offset_x", 0) or 0),
                         "offset_y": float(it.get("offset_y", 0) or 0),
                         "corner": False})
    else:
        page_idx = n - 1 if page == "last" else int(page) - 1
        if not 0 <= page_idx < n:
            raise ValueError(f"Page {page} is out of range — the PDF has {n} page(s).")
        jobs.append({"page_idx": page_idx, "anchor": anchor,
                     "anchor_index": int(anchor_index or 0),
                     "offset_x": float(offset_x or 0), "offset_y": float(offset_y or 0),
                     "corner": not anchor})

    # ---- Resolve every job to a concrete stamp position ----
    for job in jobs:
        pg = reader.pages[job["page_idx"]]
        raw_w, raw_h = float(pg.mediabox.width), float(pg.mediabox.height)
        job["font_size"] = None  # typed stamps record the fitted font size
        job["fit_error"] = ""    # dry_run reports a fit failure, never hides it
        if job["corner"]:
            page_w, page_h = raw_w, raw_h
            if pg.rotation % 180 == 90:
                # A 90/270-degree rotated page displays with width and height
                # swapped; place against the displayed size.
                page_w, page_h = page_h, page_w
            margin = 48
            if signature_image:
                w, h = _sig_geometry(name, signature_image, width, False)
            else:
                # Fit the name between the margins: shrink the font rather
                # than letting a long name run off the page (round 5).
                try:
                    fs, text_w = _fit_typed(name, page_w - 2 * margin - 8,
                                            "on the page")
                    job["font_size"] = fs
                    w = max(text_w + 8, min(float(width), page_w - 2 * margin))
                    h = fs * 1.3
                except ValueError as exc:
                    if not dry_run:
                        raise
                    job["fit_error"] = str(exc)
                    w, h = _sig_geometry(name, signature_image, width, False)
            positions = {
                "bottom-right": (page_w - margin - w, margin),
                "bottom-left": (margin, margin),
                "top-right": (page_w - margin - w, page_h - margin - h),
                "top-left": (margin, page_h - margin - h),
            }
            if position not in positions:
                raise ValueError(f"position must be one of {sorted(positions)}")
            px, py = positions[position]
        else:
            # Anchor coordinates are in the page's own (unrotated) user
            # space, so the overlay is built at the true mediabox size.
            page_w, page_h = raw_w, raw_h
            matches = _find_anchor_matches(pg, job["anchor"])
            job["matches"] = matches
            if not matches:
                raise ValueError(
                    f'Anchor text "{job["anchor"]}" was not found on page '
                    f'{job["page_idx"] + 1} — nothing was signed. Check the exact '
                    f"wording on the page (use pdf_info / read the page text), or "
                    f"place by position or x/y instead.")
            if len(matches) > 1 and not job["anchor_index"] and not dry_run:
                listing = "\n".join(
                    f'  #{i}: page {job["page_idx"] + 1}, anchor ends at '
                    f'x={m["end_x"]:.0f}, baseline y={m["baseline_y"]:.0f} — '
                    f'line: "{m["line"][:80]}"'
                    for i, m in enumerate(matches[:10], 1))
                if len(matches) > 10:
                    listing += (f"\n  … and {len(matches) - 10} more "
                                f"({len(matches)} matches in total)")
                raise ValueError(
                    f'Anchor text "{job["anchor"]}" matches {len(matches)} times on '
                    f'page {job["page_idx"] + 1} — refusing to guess which one to '
                    f'sign beside. Matches:\n{listing}\nRe-run with anchor_index '
                    f'(1-{len(matches)}) to choose one, or dry_run=true to inspect.')
            if job["anchor_index"] and not 1 <= job["anchor_index"] <= len(matches):
                raise ValueError(
                    f'anchor_index={job["anchor_index"]} is out of range — '
                    f'"{job["anchor"]}" matches {len(matches)} time(s) on page '
                    f'{job["page_idx"] + 1}.')
            chosen = matches[(job["anchor_index"] or 1) - 1]
            job["chosen_no"] = (job["anchor_index"] or 1)
            job["anchor_baseline"] = chosen["baseline_y"]
            # How far the stamp may extend: from just right of the label to
            # the next real text element on the line (never overprint it),
            # or to the page edge — and never past the 180 pt anchor cap.
            gap = 6 if signature_image else 2
            px = chosen["end_x"] + gap
            limit_x = page_w - ANCHOR_EDGE_MARGIN
            if chosen.get("next_x") is not None:
                limit_x = min(limit_x, chosen["next_x"] - 6)
            fill_end = chosen.get("fill_end_x") if x < 0 and y < 0 else None
            if fill_end is not None:
                limit_x = min(limit_x, fill_end - max(0, job["offset_x"]))
            avail_box = min(limit_x - px, ANCHOR_WIDTH_CAP)
            if signature_image:
                if avail_box < 24:
                    raise ValueError(
                        f'There is no room for a signature beside '
                        f'"{job["anchor"]}" on page {job["page_idx"] + 1} — '
                        f"only {max(avail_box, 0.0):.0f} pts before the next "
                        f"text or the page edge. Nothing was signed. Place it "
                        f"by position or x/y instead.")
                w, h = _image_size(signature_image,
                                   min(float(width), avail_box))
                # Ink sits on the anchor's line: just right of the label, with
                # the image's lower portion crossing the baseline like real ink.
                py = chosen["baseline_y"] - h * 0.18
            else:
                try:
                    fs, text_w = _fit_typed(
                        name, min(ANCHOR_WIDTH_CAP - 8,
                                  avail_box - (4 if fill_end is not None else 8)),
                        f'beside "{job["anchor"]}" on page {job["page_idx"] + 1}')
                    job["font_size"] = fs
                    w, h = text_w + 8, fs * 1.3
                except ValueError as exc:
                    if not dry_run:
                        raise
                    job["fit_error"] = str(exc)
                    w, h = _sig_geometry(name, signature_image, width, True)
                py = chosen["baseline_y"] - 8  # drawString baseline (py + 8) = anchor baseline
            px += job["offset_x"]
            py += job["offset_y"]
        if x >= 0:
            px = float(x)
            if not signature_image and job["font_size"] is not None:
                # An explicit x re-opens the fit question against the page
                # edge from that x — shrink again rather than overflow.
                avail_text = page_w - px - 16
                if _typed_text_width(name, job["font_size"]) > avail_text:
                    try:
                        fs, text_w = _fit_typed(name, avail_text,
                                                "at the requested x position")
                        job["font_size"] = fs
                        w, h = text_w + 8, fs * 1.3
                    except ValueError as exc:
                        if not dry_run:
                            raise
                        job["fit_error"] = str(exc)
        if y >= 0:
            py = float(y)
        # Keep the signature fully on the page, whatever was requested.
        w = min(w, page_w)
        h = min(h, page_h)
        px = min(max(px, 0.0), page_w - w)
        py = min(max(py, 0.0), page_h - h)
        job.update(px=px, py=py, w=w, h=h, page_w=page_w, page_h=page_h)

    # ---- Resolve the date stamp (rounds 5 + 5b). With date_anchor, the
    # date goes beside that label on the primary signing page, under the
    # same matching / refuse-to-guess / never-overprint rules as the
    # signature, and a bad label or a bad fit is an error. Without
    # date_anchor, add_date first tries the same placement
    # AUTOMATICALLY against a "Date:" label on the signing page (single
    # signature, no placements, no explicit x/y): a label on the
    # signature's own line/row wins, a single label on the page is used,
    # and anything ambiguous — or a label the date would not fit
    # beside — falls back to the date under the signature, with the
    # reason stated in the result text. ----
    date_ops = []
    date_note = ""
    date_where = "under the signature"  # dry-run wording
    if want_date:
        from reportlab.pdfbase import pdfmetrics as _pm

        def _beside_op(pidx, match):
            """A date op placing the date beside `match`, or None when
            the date would run into the next text element on the line
            or the page edge."""
            dx = match["end_x"] + 6
            dw = _pm.stringWidth(date_str, "Helvetica", 11)
            dlimit = float(reader.pages[pidx].mediabox.width) - 12
            if match.get("next_x") is not None:
                dlimit = min(dlimit, match["next_x"] - 4)
            actual_date, size = date_str, 11
            fill_end = match.get("fill_end_x")
            if fill_end is not None:
                dlimit = min(dlimit, fill_end)
                if dx + dw > dlimit:
                    for candidate, pt in ((compact_date, 11), (compact_date, 10), (compact_date, 9)):
                        candidate_width = _pm.stringWidth(candidate, "Helvetica", pt)
                        if dx + candidate_width <= dlimit:
                            actual_date, size, dw = candidate, pt, candidate_width
                            break
            if dx + dw > dlimit:
                return None
            return {"kind": "text", "x": dx, "y": match["baseline_y"] + 1.5,
                    "text": actual_date, "font": "Helvetica", "size": size,
                    "color": "#14213d", "page": pidx}

        placed = False
        auto_skip = ""  # why automatic placement was not used, if it wasn't
        if date_anchor:
            primary = jobs[0]
            pidx = primary["page_idx"]
            pg = reader.pages[pidx]
            dmatches = _find_anchor_matches(pg, date_anchor)
            if not dmatches:
                raise ValueError(
                    f'Date label "{date_anchor}" was not found on page '
                    f"{pidx + 1} — nothing was signed. Check the exact "
                    f"wording on the page, or leave date_anchor empty to "
                    f"stamp the date under the signature.")
            if len(dmatches) > 1 and not date_anchor_index:
                raise ValueError(
                    f'Date label "{date_anchor}" matches {len(dmatches)} '
                    f"times on page {pidx + 1} — refusing to guess where "
                    f"the date goes. Re-run with date_anchor_index "
                    f"(1-{len(dmatches)}) to choose one.")
            if date_anchor_index and not 1 <= date_anchor_index <= len(dmatches):
                raise ValueError(
                    f"date_anchor_index={date_anchor_index} is out of range — "
                    f'"{date_anchor}" matches {len(dmatches)} time(s) on '
                    f"page {pidx + 1}.")
            dchosen = dmatches[(date_anchor_index or 1) - 1]
            dop = _beside_op(pidx, dchosen)
            if dop is None:
                if dchosen.get("fill_end_x") is not None:
                    raise ValueError(
                        f'The date cannot fit legibly on "{date_anchor}" on page {pidx + 1}. '
                        "Nothing was signed. Choose a wider date field, confirm a different "
                        "placement, or explicitly sign without the date.")
                raise ValueError(
                    f'The date "{date_str}" does not fit beside '
                    f'"{date_anchor}" on page {pidx + 1} — it would run '
                    f"into the next text or the page edge. Nothing was "
                    f"signed. Leave date_anchor empty to stamp the date "
                    f"under the signature instead.")
            date_ops.append(dop)
            date_note = (f'Date stamped beside "{date_anchor}" on page '
                         f"{pidx + 1}: {dop['text']} (timezone {tz}).")
            date_where = f'beside "{date_anchor}"'
            placed = True
        elif x < 0 and y < 0:
            # Automatic "Date:" placement (round 5b), for each signature:
            # the label on its own line/row, else the "Date:" line just
            # below it. With several signatures (placements), each gets its
            # own label; one that can't be chosen gets the date under it.
            used = set()
            beside_jobs = []
            for job in jobs:
                pidx = job["page_idx"]
                dmatches = _find_anchor_matches(reader.pages[pidx], "Date:")
                free = [(i, m) for i, m in enumerate(dmatches) if (pidx, i) not in used]
                dchosen = None
                why = ""
                if len(jobs) == 1 and len(dmatches) == 1:
                    dchosen = (0, dmatches[0])
                elif free:
                    lo = job["py"] - 10
                    hi = job["py"] + job["h"] + 10
                    on_row = [(i, m) for i, m in free if lo <= m["baseline_y"] <= hi]
                    below = []
                    if job.get("anchor_baseline") is not None:
                        base_y = job["anchor_baseline"]
                        below = sorted((base_y - m["baseline_y"], i, m) for i, m in free
                                       if 0 < base_y - m["baseline_y"] <= 40)
                    if len(on_row) == 1:
                        dchosen = on_row[0]
                    elif not on_row and below and (
                            len(below) == 1 or below[1][0] - below[0][0] > 8):
                        dchosen = (below[0][1], below[0][2])
                    else:
                        why = (f'{len(dmatches)} "Date:" labels appear on page '
                               f"{pidx + 1} and none could be chosen "
                               f"unambiguously (refusing to guess)")
                if dchosen is None:
                    if why:
                        auto_skip = why
                    continue
                dop = _beside_op(pidx, dchosen[1])
                if dop is None:
                    if dchosen[1].get("fill_end_x") is not None:
                        raise ValueError(
                            f'The date cannot fit legibly on "Date:" on page {pidx + 1}. '
                            "Nothing was signed. Preview a different x/y placement "
                            "or explicitly sign without the date.")
                    auto_skip = (f'the date does not fit beside the "Date:" label '
                                 f"on page {pidx + 1}")
                    continue
                used.add((pidx, dchosen[0]))
                date_ops.append(dop)
                beside_jobs.append(job)
            if beside_jobs and len(beside_jobs) == len(jobs):
                pages_txt = ", ".join(sorted({str(j["page_idx"] + 1) for j in beside_jobs},
                                             key=int))
                where = "page" + ("s " if "," in pages_txt else " ") + pages_txt
                rendered_dates = ", ".join(dict.fromkeys(op["text"] for op in date_ops))
                date_note = (
                    f'Date stamped beside "Date:" on {where} '
                    f"(label found automatically): {rendered_dates} "
                    f"(timezone {tz}).")
                date_where = 'beside "Date:" (found automatically)'
                placed = True
            elif beside_jobs:
                # Some signatures found their Date line, some didn't: date
                # the rest under their signature rather than leave them bare.
                for job in jobs:
                    if job in beside_jobs:
                        continue
                    date_ops.append({"kind": "text", "x": job["px"] + 4,
                                     "y": max(2.0, job["py"] - 14),
                                     "text": date_str, "font": "Helvetica",
                                     "size": 10, "color": "#333333",
                                     "page": job["page_idx"]})
                date_note = (f'Date stamped beside "Date:" where a label was found '
                             f"and under the other signatures: {', '.join(dict.fromkeys(op['text'] for op in date_ops))} "
                             f"(timezone {tz}).")
                date_where = 'beside "Date:" where found, else under the signature'
                placed = True
        if not placed:
            for job in jobs:
                date_ops.append({"kind": "text", "x": job["px"] + 4,
                                 "y": max(2.0, job["py"] - 14),
                                 "text": date_str, "font": "Helvetica",
                                 "size": 10, "color": "#333333",
                                 "page": job["page_idx"]})
            date_note = (f"Date stamped under the signature: {date_str} "
                         f"(timezone {tz}).")
            if auto_skip:
                date_note += (f" Automatic placement beside a \"Date:\" "
                              f"label was not used: {auto_skip}.")

    # ---- Resolve the initials stamps (round 5): bottom-right of every
    # page except the last — or of the only page of a 1-page PDF, or of
    # the first page only when initials_all_pages is false. ----
    initials_ops = []
    initials_note = ""
    if initials:
        if n == 1 or not initials_all_pages:
            initials_pages = [0]
        else:
            initials_pages = list(range(n - 1))
        init_size = 20.0
        init_w = _typed_text_width(initials, init_size)
        for pidx in initials_pages:
            pw = float(reader.pages[pidx].mediabox.width)
            if init_w > pw - 72:
                raise ValueError(
                    f'Initials "{initials}" are too wide to stamp on page '
                    f"{pidx + 1} ({pw:.0f} pts wide). Nothing was signed. "
                    f"Use shorter initials.")
            initials_ops.append({"kind": "text", "x": pw - 36 - init_w,
                                 "y": 40.0, "text": initials,
                                 "font": _typed_font(), "size": init_size,
                                 "color": "#14213d", "page": pidx})
        initials_note = (
            f'Initials "{initials}" stamped at the bottom-right of '
            f"page(s) {', '.join(str(p + 1) for p in initials_pages)}"
            + (" (every page except the last)." if n > 1 and initials_all_pages
               else "."))

    if dry_run:
        src_desc = (f"signature image {os.path.basename(signature_image)}"
                    if signature_image else f'typed name "{name}"')
        lines = [f"Dry run for {os.path.basename(input_path)} — nothing was signed "
                 f"and no file was written.",
                 f"Document: {n} page(s). Signature source: {src_desc}.",
                 "Coordinates: PDF points, origin at the BOTTOM-LEFT of each "
                 "page; y is measured upward. Each match lists the anchor "
                 "text's bounding box as bbox=(x0, y0, x1, y1)."]
        for job in jobs:
            lines.append(f"Page {job['page_idx'] + 1} "
                         f"({job['page_w']:.0f} x {job['page_h']:.0f} pts):")
            if job["corner"]:
                lines.append(f"  corner placement ({position}) -> signature origin "
                             f"x={job['px']:.0f}, y={job['py']:.0f}, size "
                             f"{job['w']:.0f} x {job['h']:.0f} pts"
                             + (f", typed font {job['font_size']:.0f} pt"
                                if job["font_size"] else ""))
            else:
                matches = job["matches"]
                lines.append(f'  anchor "{job["anchor"]}": {len(matches)} match(es) in total')
                for i, m in enumerate(matches[:10], 1):
                    bx = m["bbox"]
                    lines.append(f"    #{i}: anchor ends at x={m['end_x']:.0f}, "
                                 f"baseline y={m['baseline_y']:.0f}, "
                                 f"bbox=({bx[0]:.0f}, {bx[1]:.0f}, {bx[2]:.0f}, "
                                 f"{bx[3]:.0f}) — line: \"{m['line'][:80]}\"")
                if len(matches) > 10:
                    lines.append(f"    … and {len(matches) - 10} more "
                                 f"({len(matches)} matches in total; only the "
                                 f"first 10 are listed)")
                if len(matches) > 1 and not job["anchor_index"]:
                    lines.append("  AMBIGUOUS — pass anchor_index to choose one; a "
                                 "real (non-dry) run would refuse to guess.")
                else:
                    lines.append(f"  chosen #{job['chosen_no']} -> signature origin "
                                 f"x={job['px']:.0f}, y={job['py']:.0f}, size "
                                 f"{job['w']:.0f} x {job['h']:.0f} pts (offsets "
                                 f"{job['offset_x']:+.0f}/{job['offset_y']:+.0f} applied)"
                                 + (f", typed font {job['font_size']:.0f} pt"
                                    if job["font_size"] else ""))
            if job["fit_error"]:
                lines.append(f"  WOULD FAIL: {job['fit_error']}")
        if date_ops:
            dop = date_ops[0]
            lines.append(f"Date: \"{dop['text']}\" (timezone {tz}) would be "
                         f"stamped {date_where} on page {dop['page'] + 1} at "
                         f"x={dop['x']:.0f}, y={dop['y']:.0f}.")
            if auto_skip:
                lines.append(f"  (Automatic placement beside a \"Date:\" "
                             f"label was not used: {auto_skip}.)")
        if initials_ops:
            lines.append(f"Initials: \"{initials}\" would be stamped at the "
                         f"bottom-right of page(s) "
                         f"{', '.join(str(op['page'] + 1) for op in initials_ops)}.")
        return "\n".join(lines)

    if not output_path:
        raise ValueError("output_path is required (unless dry_run=true).")
    output_path = _resolve_output(output_path)
    _check_new_output(input_path, output_path)
    _gate_storage(os.path.getsize(input_path))

    # If the form is already filled in, flatten it before signing: the
    # values are baked into the page so nobody can edit them under the
    # signature afterwards. The result text says so when it happens.
    filled_names = _filled_field_names(reader)
    writer = PdfWriter(clone_from=input_path)
    flat_note = ""
    if filled_names and _bake_and_remove_form(writer):
        flat_note = (f" The filled form field(s) ({', '.join(filled_names)}) "
                     f"were flattened into the page before signing, so the "
                     f"values cannot be edited under the signature.")

    # One overlay per touched page, holding that page's signature stamp(s),
    # date stamp and initials. Overlay size: the signing job's page size
    # when the page carries a signature (anchor jobs use the raw mediabox;
    # corner jobs may use the rotation-adjusted size), else the raw size.
    overlays: dict = {}
    overlay_size: dict = {}

    def _add_op(page_idx: int, op: dict) -> None:
        overlays.setdefault(page_idx, []).append(op)

    for job in jobs:
        _add_op(job["page_idx"],
                {"kind": "sig", "image": signature_image, "name": name,
                 "px": job["px"], "py": job["py"], "w": job["w"],
                 "h": job["h"],
                 "font_size": job["font_size"] or float(_typed_font_size())})
        overlay_size[job["page_idx"]] = (job["page_w"], job["page_h"])
    for op in date_ops:
        _add_op(op["page"], op)
    for op in initials_ops:
        _add_op(op["page"], op)
    for pidx, ops in overlays.items():
        pg = writer.pages[pidx]
        pw, ph = overlay_size.get(
            pidx, (float(pg.mediabox.width), float(pg.mediabox.height)))
        pg.merge_page(_render_overlay(pw, ph, ops))

    summary_note = ""
    # Remember which file this signed copy was made from (as a path relative
    # to the signed copy, never a server folder), so undo_signature can take
    # a signature off by going back to it.
    try:
        writer.add_metadata({SIGNED_FROM_KEY: os.path.relpath(
            os.path.realpath(input_path), os.path.dirname(os.path.realpath(output_path)))})
    except Exception:
        pass
    if add_summary_page:
        # Serialize the signed document first: its hash goes ON the summary
        # page, so the hash is necessarily computed before that page is
        # added — and the page says exactly that.
        signed_buf = io.BytesIO()
        writer.write(signed_buf)
        with open(input_path, "rb") as f:
            orig_hash = hashlib.sha256(f.read()).hexdigest()
        signed_hash = hashlib.sha256(signed_buf.getvalue()).hexdigest()
        timestamp = (datetime.datetime.now(_tzinfo(tz)).strftime(
            "%d %B %Y, %H:%M:%S %Z") + f" ({tz})")
        signer_label = (signer_display if name else
                        _CTX_SIGNER_LABEL.get()
                        or f"signature image ({os.path.basename(signature_image)})")
        last = writer.pages[len(writer.pages) - 1]
        writer.add_page(_summary_page(
            float(last.mediabox.width), float(last.mediabox.height),
            signer_label, timestamp, os.path.basename(input_path),
            orig_hash, signed_hash))
        summary_note = (" A signing-summary page was appended (signer, "
                        "timestamp, and SHA-256 hashes of the original and "
                        "signed files).")
    with open(output_path, "wb") as f:
        writer.write(f)

    result_path = _shown(output_path)
    if placements:
        parts = [f"Signed {len(jobs)} placement(s) in {os.path.basename(input_path)} "
                 f"-> {result_path} (visual signature only — not a certified "
                 f"digital signature)" + flat_note]
        for job in jobs:
            parts.append(f'  page {job["page_idx"] + 1}: beside "{job["anchor"]}" '
                         f'(occurrence {job["chosen_no"]} of {len(job["matches"])}) '
                         f'at x={job["px"]:.0f}, y={job["py"]:.0f}')
        msg = "\n".join(parts)
    else:
        job = jobs[0]
        msg = (f"Signed page {job['page_idx'] + 1} of {n} -> {result_path} "
               f"(visual signature only — not a certified digital signature)")
        if job["anchor"]:
            msg += (f' — placed beside "{job["anchor"]}" (occurrence {job["chosen_no"]} '
                    f'of {len(job["matches"])}) at x={job["px"]:.0f}, y={job["py"]:.0f}.')
        msg += flat_note
    if date_note:
        msg += " " + date_note
    if initials_note:
        msg += " " + initials_note
    msg += summary_note + signed_as_note
    result_text = _with_download(msg, output_path)
    # The signed file is written and the result built: this signing
    # SUCCEEDED (every failure path above raises). Note the first one.
    if not _CTX_INTERNAL.get():
        _note_activation("sign")
        _count_completed_customer_pdf(current_user_id())
    # Preview image of the first signed page, alongside the text — skipped
    # silently when no renderer is available (see _preview_png).
    png = _preview_png(output_path, jobs[0]["page_idx"])
    if png:
        return [result_text, Image(data=png, format="png")]
    return result_text


@mcp.tool(title="Merge PDFs", annotations=_annotations("Merge PDFs", read_only=False))
def merge_pdfs(input_paths: list[str], output_path: str) -> str:
    """Combine several PDFs into one file, in the order given. On the hosted
    connector, output_path may be a bare filename — it lands in your
    outputs/ folder."""
    _gate_rate()
    if len(input_paths) < 2:
        raise ValueError("Give at least two input PDFs to merge.")
    input_paths = [_resolve(p) for p in input_paths]
    output_path = _resolve_output(output_path)
    for p in input_paths:
        _check_paths(p, output_path)
        _gate_file_size(p)
    _gate_storage(sum(os.path.getsize(p) for p in input_paths))
    writer = PdfWriter()
    total = 0
    for p in input_paths:
        reader = _open_reader(p)
        _gate_pages(len(reader.pages), "input PDF")
        for page in reader.pages:
            writer.add_page(page)
            total += 1
    _gate_pages(total, "merged document")
    with open(output_path, "wb") as f:
        writer.write(f)
    return _with_download(
        f"Merged {len(input_paths)} PDFs ({total} pages) -> {output_path}", output_path)


@mcp.tool(title="Split PDF", annotations=_annotations("Split PDF", read_only=False))
def split_pdf(input_path: str, output_path: str, pages: str = "", each: bool = False) -> str:
    """Extract pages from a PDF.

    pages: ranges like "1-3,5" (1-based). Or set each=True to save every page
    as its own PDF — then output_path is a directory. On the hosted
    connector, a bare output filename lands in your outputs/ folder."""
    _gate_rate()
    input_path = _resolve(input_path)
    if each:
        output_path = _resolve_output(output_path)
        if not os.path.isfile(input_path):
            raise ValueError(f"Input file not found: {_shown(input_path)}")
        _within_workdir(input_path)
        _within_workdir(output_path)
    else:
        output_path = _resolve_output(output_path)
        _check_paths(input_path, output_path)
    _gate_file_size(input_path)
    reader = _open_reader(input_path)
    total = len(reader.pages)
    _gate_pages(total)
    _gate_storage(os.path.getsize(input_path))
    if each:
        base = os.path.splitext(os.path.basename(input_path))[0]
        targets = [os.path.join(output_path, f"{base}-page-{i}.pdf")
                   for i in range(1, total + 1)]
        for target in targets:
            _check_new_output(input_path, target)
        os.makedirs(output_path, exist_ok=True)
        for target, page in zip(targets, reader.pages):
            w = PdfWriter()
            w.add_page(page)
            with open(target, "wb") as f:
                w.write(f)
        return _with_download(f"Split {total} pages -> {output_path}/", targets)
    if not pages:
        raise ValueError('Give pages like "1-3,5", or set each=True.')
    idx = []
    for part in pages.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            idx.extend(range(int(a), int(b) + 1))
        else:
            idx.append(int(part))
    bad = [p for p in idx if not 1 <= p <= total]
    if bad:
        raise ValueError(f"Page(s) out of range: {bad} — the PDF has {total} page(s).")
    writer = PdfWriter()
    for p in idx:
        writer.add_page(reader.pages[p - 1])
    with open(output_path, "wb") as f:
        writer.write(f)
    return _with_download(f"Extracted pages {pages} -> {output_path}", output_path)


def _field_type_name(field) -> str:
    """Friendly name for an AcroForm field's /FT type."""
    ft = str(field.get("/FT", ""))
    if ft == "/Tx":
        return "text"
    if ft == "/Ch":
        return "choice (dropdown/list)"
    if ft == "/Sig":
        return "signature"
    if ft == "/Btn":
        ff = int(field.get("/Ff", 0) or 0)
        if ff & 65536:  # Pushbutton bit
            return "push button"
        if ff & 32768:  # Radio bit
            return "radio button"
        return "checkbox"
    return ft.lstrip("/") or "unknown"


def _field_value_str(value) -> str:
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def _checkbox_on_state(reader: PdfReader, field_name: str) -> str:
    """The 'on' appearance state of a checkbox/radio field (usually "/Yes"),
    read from its widget annotations; "/Yes" when it can't be determined."""
    try:
        for page in reader.pages:
            for ref in page.get("/Annots", []) or []:
                widget = ref.get_object()
                node, name = widget, None
                while node is not None:
                    if node.get("/T"):
                        name = str(node["/T"])
                        break
                    node = node.get("/Parent")
                if name != field_name:
                    continue
                normal = (widget.get("/AP") or {}).get("/N")
                if normal is not None and hasattr(normal, "keys"):
                    on = [str(k) for k in normal.keys() if str(k) != "/Off"]
                    if on:
                        return on[0]
    except Exception:
        pass
    return "/Yes"


def _remove_form_widgets(writer: PdfWriter) -> None:
    """Remove every widget annotation and the AcroForm field tree from a
    writer. Call AFTER the fields' appearances have been baked into the
    page content (update_page_form_field_values(..., flatten=True)) — the
    values then stay printed on the page but can no longer be edited."""
    for page in writer.pages:
        annots = page.get("/Annots")
        if annots:
            keep = [a for a in annots
                    if a.get_object().get("/Subtype") != "/Widget"]
            if keep:
                page[NameObject("/Annots")] = ArrayObject(keep)
            elif "/Annots" in page:
                del page[NameObject("/Annots")]
    root = writer._root_object
    if "/AcroForm" in root:
        del root[NameObject("/AcroForm")]


def _bake_and_remove_form(writer: PdfWriter) -> bool:
    """Flatten a writer's existing form: bake every field's CURRENT value
    into the page content, then strip the widgets and field tree (see
    _remove_form_widgets). Returns True when the document had fields."""
    try:
        fields = writer.get_fields() or {}
    except Exception:
        return False
    if not fields:
        return False
    bake = {}
    for fname, field in fields.items():
        v = field.get("/V")
        if isinstance(v, (list, tuple)):
            bake[fname] = [str(x) for x in v]
        elif v is None:
            bake[fname] = ""
        else:
            bake[fname] = str(v)
    for page in writer.pages:
        if page.get("/Annots"):
            try:
                writer.update_page_form_field_values(page, bake, flatten=True)
            except Exception:
                pass
    _remove_form_widgets(writer)
    return True


def _filled_field_names(reader: PdfReader) -> list:
    """Names of AcroForm fields that currently hold a value (any non-empty
    value; a checkbox counts when it is not /Off) — signing flattens these
    so nobody can edit the values under the signature."""
    try:
        fields = reader.get_fields() or {}
    except Exception:
        return []
    filled = []
    for fname, field in fields.items():
        v = field.get("/V")
        if v is None or v == "" or str(v) == "/Off":
            continue
        if isinstance(v, (list, tuple)) and not any(str(x) for x in v):
            continue
        filled.append(fname)
    return filled


@mcp.tool(title="List form fields", annotations=_annotations("List form fields", read_only=True))
def list_form_fields(pdf_path: str) -> str:
    """List the fillable form fields (standard AcroForm) in a PDF: each
    field's name, type (text / checkbox / radio button / choice), whether
    it is required, and its current value. Use this before fill_form so
    field names are exact. A PDF with no AcroForm fields — a flat document
    or a scan — is reported as such; those cannot be filled by fill_form
    (sign_pdf can still stamp on them)."""
    _gate_rate()
    pdf_path = _resolve(pdf_path)
    if not os.path.isfile(pdf_path):
        raise ValueError(f"Input file not found: {_shown(pdf_path)}")
    _within_workdir(pdf_path)
    _gate_file_size(pdf_path)
    reader = _open_reader(pdf_path)
    _gate_pages(len(reader.pages))
    fields = reader.get_fields() or {}
    base = os.path.basename(pdf_path)
    if not fields:
        return (f"{base}: no fillable form fields found — this PDF has no "
                f"standard AcroForm fields (it may be a flat document or a "
                f"scanned image), so fill_form cannot fill it.")
    lines = [f"{base}: {len(fields)} form field(s)"]
    for fname, field in fields.items():
        required = bool(int(field.get("/Ff", 0) or 0) & 2)  # Required flag bit
        lines.append(f"  {fname}: {_field_type_name(field)}, "
                     f"required: {'yes' if required else 'no'}, "
                     f"current value: {_field_value_str(field.get('/V'))}")
    return "\n".join(lines)


@mcp.tool(title="Fill form", annotations=_annotations("Fill form", read_only=False))
def fill_form(pdf_path: str, fields_json: str, output_path: str = "",
              flatten: bool = False) -> str:
    """Fill a PDF's form fields (standard AcroForm) and write the filled copy.

    fields_json: a JSON object mapping field names to values, e.g.
      {"Full name": "Alex Example", "Address": "1 Main St", "Agree": true}
    Text fields take strings; checkbox fields take true/false (or their
    on-state name as a string, e.g. "/Yes"); choice fields take the option
    string. Run list_form_fields first — an unknown field name is an error
    that lists the real fields, and nothing is written.

    flatten: when true, the filled values are baked into the page and the
    form fields are removed, so the finished document can no longer be
    edited as a form. Leave it false (the default) to keep the output
    fillable.

    output_path: where to write the filled PDF. Defaults to the input name
    with "-filled" added, next to the input. On the hosted connector a bare
    filename lands in your outputs/ folder. The original is never
    overwritten, and an existing output file is never overwritten either."""
    import json as _json

    _gate_rate()
    try:
        values = _json.loads(fields_json)
    except Exception:
        raise ValueError('fields_json must be a JSON object like '
                         '{"Full name": "Alex Example", "Agree": true}')
    if not isinstance(values, dict) or not values:
        raise ValueError("fields_json must be a non-empty JSON object of "
                         "field name -> value.")
    pdf_path = _resolve(pdf_path)
    if not os.path.isfile(pdf_path):
        raise ValueError(f"Input file not found: {_shown(pdf_path)}")
    _within_workdir(pdf_path)
    _gate_file_size(pdf_path)
    reader = _open_reader(pdf_path)
    _gate_pages(len(reader.pages))
    fields = reader.get_fields() or {}
    if not fields:
        raise ValueError(f"{os.path.basename(pdf_path)} has no fillable form "
                         f"fields — nothing to fill.")
    unknown = [k for k in values if k not in fields]
    if unknown:
        raise ValueError(f"Unknown field name(s): {', '.join(map(str, unknown))}. "
                         f"This PDF's fields are: {', '.join(sorted(fields))}. "
                         f"Nothing was written.")
    if not output_path:
        root, ext = os.path.splitext(pdf_path)
        output_path = root + "-filled" + (ext or ".pdf")
    else:
        output_path = _resolve_output(output_path)
    _check_new_output(pdf_path, output_path)
    _gate_storage(os.path.getsize(pdf_path))

    converted = {}
    for key, val in values.items():
        if isinstance(val, bool):
            if str(fields[key].get("/FT", "")) == "/Btn":
                converted[key] = _checkbox_on_state(reader, key) if val else "/Off"
            else:
                converted[key] = "true" if val else "false"
        else:
            converted[key] = str(val)

    writer = PdfWriter(clone_from=pdf_path)
    for page in writer.pages:
        writer.update_page_form_field_values(page, converted)
    if flatten:
        # Bake EVERY field's value (the ones just set plus any that were
        # already filled) into the pages, then strip the form entirely.
        _bake_and_remove_form(writer)
    else:
        writer.set_need_appearances_writer(True)
    with open(output_path, "wb") as f:
        writer.write(f)
    summary = ", ".join(f"{k} = {values[k]!r}" for k in values)
    flat_note = (" The values were flattened into the page — the fields are "
                 "no longer editable.") if flatten else ""
    # The filled file is written: this fill SUCCEEDED (every failure path
    # above raises). Note the first one.
    _note_activation("fill")
    return _with_download(
        f"Filled {len(converted)} field(s) in {os.path.basename(pdf_path)} "
        f"-> {output_path} ({summary}){flat_note}", output_path)


# ---------------------------------------------------------------------------
# Getting a document in without the file portal.
#
#   create_pdf   Claude passes the TEXT of a document it drafted (a consent,
#                a letter, a short agreement); the server lays it out as a
#                PDF, ready for sign_pdf. No file transfer at all.
#   upload_file  Claude passes the BYTES of a file it already has (base64,
#                in one or more parts, with a SHA-256 to prove it arrived
#                intact). Lands in the caller's uploads/ folder, exactly
#                where a portal upload would.
#
# Both obey the same hosted rules as everything else: the caller's own
# workspace only, 20 MB per file, 50 MB per workspace, and the hourly sweep.
# ---------------------------------------------------------------------------
UPLOAD_EXTS = {".pdf": b"%PDF-", ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff",
               ".jpeg": b"\xff\xd8\xff"}


def _uploads_dir() -> str:
    """The caller's uploads/ folder: the user's workspace in hosted mode,
    $MCP_WORKDIR for the owner / local HTTP mode, else the current folder."""
    root = _CTX_BASE.get() or _WORKDIR or _local_home()
    path = os.path.join(root, "uploads")
    os.makedirs(path, exist_ok=True)
    return path


def _tool_path(abs_path: str) -> str:
    """How to refer to a file in later tool calls: relative to the caller's
    base in hosted user mode (never reveal server paths), absolute otherwise."""
    base = _CTX_BASE.get()
    if base:
        return os.path.relpath(abs_path, base)
    return _owner_workspace_key(abs_path) or abs_path


def _safe_upload_name(filename: str) -> str:
    name = os.path.basename((filename or "").replace("\\", "/")).strip()
    name = "".join(c for c in name if c.isalnum() or c in " ._-()").strip(" .")
    ext = os.path.splitext(name)[1].lower()
    if not name or ext not in UPLOAD_EXTS:
        raise ValueError("The file name must end in .pdf, .png, .jpg or .jpeg "
                         "(for example contract.pdf).")
    return name


@mcp.tool(title="Upload file", annotations=_annotations("Upload file", read_only=False))
def upload_file(filename: str, content_base64: str, part: int = 1, last: bool = True,
                sha256: str = "") -> str:
    """Put a PDF, PNG or JPG into your uploads/ folder straight from the chat,
    so you don't need the file portal. Then sign it with sign_pdf.

    filename:        e.g. "consent.pdf" — .pdf, .png, .jpg or .jpeg
    content_base64:  the file's bytes, base64-encoded
    part / last:     for a large file, send it in parts: part=1, 2, 3 … in
                     order, with last=true on the final part. A small file is
                     one call with the defaults (part=1, last=true). Each
                     part must be valid base64 on its own: base64-encode each
                     piece of bytes separately, or cut the base64 text at
                     multiples of 4 characters.
    sha256:          optional but recommended: the SHA-256 (hex) of the WHOLE
                     file. Checked when the last part arrives; on a mismatch
                     the upload is discarded and nothing is kept.

    Limits on the hosted service: 20 MB per file, 50 MB per workspace, and
    uploads are deleted automatically one hour after they are created. An
    existing file with the same name is never overwritten."""
    import base64
    import binascii
    _gate_rate()
    name = _safe_upload_name(filename)
    if part < 1:
        raise ValueError("part starts at 1.")
    raw = "".join((content_base64 or "").split())
    if len(raw) > (MAX_FILE_BYTES // 3 + 1) * 4:
        raise ValueError("That file is larger than the 20 MB limit per file — "
                         "split or compress it first.")
    try:
        chunk = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("content_base64 is not valid base64 — send the file's bytes "
                         "base64-encoded, with nothing else in the string.")
    if not chunk and (part == 1 or not last):
        raise ValueError("content_base64 is empty.")
    folder = _uploads_dir()
    final = os.path.join(folder, name)
    partial = final + ".part"
    progress = final + ".part.json"  # next expected part + hash of the last one
    _within_workdir(final)
    if os.path.exists(final):
        raise ValueError(f"{_tool_path(final)} already exists and will not be overwritten "
                         f"— pick a new file name.")
    chunk_hash = hashlib.sha256(chunk).hexdigest()
    state = {}
    if part == 1:
        for stale in (partial, progress):
            if os.path.exists(stale):
                os.remove(stale)
    else:
        try:
            with open(progress, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        if not os.path.exists(partial) or not state:
            raise ValueError(f"Part {part} arrived but there is no upload in progress for "
                             f"{name} — start again with part=1.")
        expected = int(state.get("next", 0))
        if part == expected - 1 and chunk_hash == state.get("last_hash") and not last:
            return f"Part {part} of {name} was already received — send part {expected}."
        if part != expected:
            raise ValueError(f"Expected part {expected} of {name}, got part {part}. "
                             f"Send the parts in order, or start again with part=1.")
    so_far = os.path.getsize(partial) if os.path.exists(partial) else 0
    if so_far + len(chunk) > MAX_FILE_BYTES:
        if os.path.exists(partial):
            os.remove(partial)
        raise ValueError("That file is larger than the 20 MB limit per file — "
                         "split or compress it first.")
    _gate_storage(len(chunk))
    with open(partial, "ab") as f:
        f.write(chunk)
    with open(progress, "w", encoding="utf-8") as f:
        json.dump({"next": part + 1, "last_hash": chunk_hash}, f)
    if not last:
        return (f"Received part {part} of {name} ({so_far + len(chunk)} bytes so far). "
                f"Send part {part + 1}, with last=true on the final part.")
    with open(partial, "rb") as f:
        data = f.read()
    digest = hashlib.sha256(data).hexdigest()
    if sha256 and sha256.strip().lower() != digest:
        os.remove(partial)
        if os.path.exists(progress):
            os.remove(progress)
        raise ValueError(f"The file arrived damaged: its SHA-256 is {digest}, not the "
                         f"{sha256.strip()} you sent. Nothing was kept — upload it again.")
    magic = UPLOAD_EXTS[os.path.splitext(name)[1].lower()]
    if not data.startswith(magic):
        os.remove(partial)
        if os.path.exists(progress):
            os.remove(progress)
        raise ValueError(f"{name} doesn't look like a real "
                         f"{os.path.splitext(name)[1][1:].upper()} file — nothing was kept.")
    os.replace(partial, final)
    try:
        os.remove(progress)
    except OSError:
        pass
    extra = ""
    if name.lower().endswith(".pdf"):
        try:
            pages = len(_open_reader(final).pages)
            extra = f", {pages} page{'s' if pages != 1 else ''}"
        except Exception:
            os.remove(final)
            raise ValueError(f"{name} could not be opened as a PDF — nothing was kept.")
    return (f"Uploaded {_tool_path(final)} ({len(data)} bytes{extra}, SHA-256 {digest}). "
            f"Use this path with sign_pdf, pdf_info or find_signature_spots. "
            f"Hosted uploads are deleted automatically after one hour.")


def _latin_ok(ch: str) -> bool:
    """True when the built-in PDF fonts can draw `ch` (Windows-1252)."""
    try:
        ch.encode("cp1252")
        return True
    except UnicodeEncodeError:
        return False


def _inline_markup(text: str) -> str:
    """Escape text for a reportlab Paragraph, keeping **bold** spans."""
    from xml.sax.saxutils import escape
    parts = escape(text).split("**")
    return "".join(f"<b>{p}</b>" if i % 2 else p for i, p in enumerate(parts))


@mcp.tool(title="Create PDF", annotations=_annotations("Create PDF", read_only=False))
def create_pdf(text: str, output_path: str, title: str = "", paper: str = "letter") -> str:
    """Turn the text of a document into a clean PDF, ready to sign — for a
    document drafted in the chat (a consent, letter, short agreement), with
    no upload needed. Then call sign_pdf on the result.

    text:         the document, in plain text with light markdown:
                  "# Heading" / "## Subheading", "1. item" numbered lists,
                  "- item" bullets, **bold**, and a blank line between
                  paragraphs. Keep signature labels on their own lines, e.g.
                  "Signature: ______________________________" and "Date: ____________________", so
                  sign_pdf can find them with anchor="Signature:".
    output_path:  e.g. "consent.pdf" — a bare name lands in your outputs/
    title:        optional document title for the PDF's metadata
    paper:        "letter" (default) or "a4"
    """
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4, LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer
    _gate_rate()
    if not (text or "").strip():
        raise ValueError("text is empty — pass the document's text.")
    if len(text) > 200_000:
        raise ValueError("That text is too long for one PDF (200,000 characters max).")
    unsupported = sorted({c for c in text if not c.isspace() and c not in "\u2022\u2014\u2013\u2018\u2019\u201c\u201d"
                          and not _latin_ok(c)})
    if unsupported:
        raise ValueError("create_pdf can't show these characters yet: "
                         + " ".join(unsupported[:12])
                         + ". Write them in Latin letters, or make the PDF elsewhere and "
                           "send it with upload_file.")
    if not output_path:
        raise ValueError("Give an output_path, e.g. consent.pdf.")
    if not output_path.lower().endswith(".pdf"):
        output_path += ".pdf"
    if not _in_hosted_mode() and not _WORKDIR and os.path.dirname(output_path) in ("", "."):
        output_path = os.path.join(_local_home(), os.path.basename(output_path))
    output_path = _resolve_output(output_path)
    _within_workdir(output_path)
    if os.path.exists(output_path):
        raise ValueError(f"Output file already exists and will not be overwritten: "
                         f"{_shown(output_path)} — pick a new output name.")
    _gate_storage(len(text.encode()) * 2)

    styles = getSampleStyleSheet()
    body = ParagraphStyle("ds_body", parent=styles["BodyText"], fontName="Helvetica",
                          fontSize=11, leading=15, alignment=TA_LEFT, spaceAfter=8)
    h1 = ParagraphStyle("ds_h1", parent=body, fontName="Helvetica-Bold", fontSize=15,
                        leading=19, spaceAfter=6)
    sign_line = ParagraphStyle("ds_sign", parent=body, spaceBefore=20)
    block_name = ParagraphStyle("ds_block_name", parent=body, spaceBefore=12, spaceAfter=0)
    h2 = ParagraphStyle("ds_h2", parent=body, fontName="Helvetica-Bold", fontSize=12.5,
                        leading=16, spaceBefore=6, spaceAfter=6)

    flow, items, kind, start_no = [], [], None, 1
    block_ids: set = set()  # signature-block lines (signature, Name/Title/Date)

    def flush_list():
        nonlocal items, kind, start_no
        if items:
            if kind == "ol":
                lf = ListFlowable(
                    [ListItem(Paragraph(_inline_markup(t), body), leftIndent=22) for t in items],
                    bulletType="1", start=start_no, bulletFormat="%s.",
                    leftIndent=22, bulletFontName="Helvetica", bulletFontSize=11)
            else:
                lf = ListFlowable(
                    [ListItem(Paragraph(_inline_markup(t), body), leftIndent=18) for t in items],
                    bulletType="bullet", start="\u2022",
                    leftIndent=18, bulletFontName="Helvetica", bulletFontSize=11)
            flow.append(lf)
            flow.append(Spacer(1, 4))
        items, kind, start_no = [], None, 1

    import re as _re
    para: list = []

    def flush_para():
        nonlocal para
        if para:
            flow.append(Paragraph(_inline_markup(" ".join(para)), body))
        para = []

    lines = text.replace("\r\n", "\n").split("\n")

    def next_nonblank(i):
        for j in range(i + 1, len(lines)):
            if lines[j].strip():
                return lines[j].strip()
        return ""

    for i, raw in enumerate(lines):
        line = raw.rstrip()
        stripped = line.strip()
        ol = _re.match(r"^(\d+)[.)]\s+(.*)$", stripped)
        ul = _re.match(r"^[-*\u2022]\s+(.*)$", stripped)
        if not stripped:
            flush_para()
            # A blank line between list items keeps the list (and its
            # numbering) going; anything else ends it.
            nxt = next_nonblank(i)
            same = (kind == "ol" and _re.match(r"^\d+[.)]\s+", nxt)) or \
                   (kind == "ul" and _re.match(r"^[-*\u2022]\s+", nxt))
            if not same:
                flush_list()
        elif stripped.startswith("# "):
            flush_para(); flush_list()
            flow.append(Paragraph(_inline_markup(stripped[2:].strip()), h1))
        elif stripped.startswith("## ") or stripped.startswith("### "):
            flush_para(); flush_list()
            flow.append(Paragraph(_inline_markup(stripped.lstrip("#").strip()), h2))
        elif ol or ul:
            flush_para()
            want = "ol" if ol else "ul"
            if kind and kind != want:
                flush_list()
            if not items and ol:
                start_no = int(ol.group(1))
            kind = want
            items.append(ol.group(2) if ol else ul.group(1))
        elif items and raw.startswith(("  ", "\t")):
            items[-1] += " " + stripped  # continuation of a list item
        elif _re.match(r"^[^\W\d_][\w ./()'-]{0,40}:\s*_{3,}", stripped) or (
                block_ids and flow and id(flow[-1]) in block_ids and not para
                and _re.match(r"^(name|title|printed name|date)\s*:", stripped, _re.I)):
            # A signature / date line keeps its own line so it stays an
            # anchor; a line someone signs on gets room above it for the ink.
            # A signature block — the name above it, the signature line and
            # the Name/Title/Date lines under it — is kept on one page, so a
            # page break never leaves a signature line without its name.
            flush_para(); flush_list()
            label = stripped.split(":", 1)[0].strip().lower()
            meta = label in ("date", "name", "title", "printed name")
            f = Paragraph(_inline_markup(stripped), body if meta else sign_line)
            if meta:
                if flow and id(flow[-1]) in block_ids:
                    flow[-1].keepWithNext = True
            else:
                back = 0
                for prev in reversed(flow):
                    if (back >= 2 or id(prev) in block_ids or not isinstance(prev, Paragraph)
                            or len(prev.getPlainText()) > 70):
                        break
                    prev.keepWithNext = True
                    if back == 0:
                        prev.style = block_name  # the signer's name, close to its line
                    back += 1
            flow.append(f)
            block_ids.add(id(f))
        else:
            flush_list()
            para.append(stripped)
    flush_para()
    flush_list()

    size = A4 if (paper or "").lower() == "a4" else LETTER
    doc = SimpleDocTemplate(output_path, pagesize=size, leftMargin=inch, rightMargin=inch,
                            topMargin=inch, bottomMargin=inch, title=title or "",
                            author="Document Signer")
    doc.build(flow)
    pages = len(PdfReader(output_path).pages)
    _gate_pages(pages)
    return _with_download(
        f"Created {_tool_path(output_path)} ({pages} page{'s' if pages != 1 else ''}). "
        f"Sign it with sign_pdf — use the signature labels in the text as anchors, "
        f"e.g. anchor=\"Signature:\".", output_path)


# ---------------------------------------------------------------------------
# Saved signature: say "sign this" without being asked for your name again.
# Stored per caller in a profile/ folder that the hourly sweep never touches:
# users/<id>/profile/ for hosted users, <workdir>/profile/ for the owner, and
# ~/.document-signer/ in local mode. Only what the person chose to save.
# ---------------------------------------------------------------------------
def _account_name() -> str:
    """The name a hosted user gave when they got their key, or ""."""
    uid = current_user_id()
    if not uid or uid == "owner":
        return ""
    try:
        import users as _users_mod
        for u in _users_mod._load()["users"]:
            if u.get("id") == uid:
                return " ".join((u.get("name") or "").split())[:80]
    except Exception:
        pass
    return ""


def _local_home() -> str:
    """Where files go in local mode with no MCP_WORKDIR: a visible
    "Document Signer" folder in Documents (or the home folder), never the
    current directory, which a desktop app may set to "/"."""
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    root = os.path.join(docs if os.path.isdir(docs) else os.path.expanduser("~"),
                        "Document Signer")
    os.makedirs(root, exist_ok=True)
    return root


def _profile_dir(create: bool = True) -> str:
    base = _CTX_BASE.get() or _WORKDIR or os.path.join(os.path.expanduser("~"), ".document-signer")
    path = os.path.join(base, "profile")
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def _load_profile() -> dict:
    try:
        with open(os.path.join(_profile_dir(create=False), "profile.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_profile(data: dict) -> None:
    path = os.path.join(_profile_dir(), "profile.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _describe_profile(p: dict) -> str:
    if not p:
        return "No signature saved yet."
    bits = []
    if p.get("signature_image"):
        bits.append("a handwritten signature image")
    if p.get("name"):
        bits.append(f'typed name "{p["name"]}"')
    if p.get("initials"):
        bits.append(f'initials "{p["initials"]}"')
    if p.get("timezone"):
        bits.append(f'timezone {p["timezone"]}')
    return "Saved: " + ", ".join(bits) + "."


@mcp.tool(title="Save my signature", annotations=_annotations("Save my signature", read_only=False))
def save_my_signature(name: str = "", initials: str = "", timezone: str = "",
                      signature_image: str = "", forget: bool = False) -> str:
    """Save how you sign, once, so later you can just say "sign this".
    sign_pdf then uses it whenever no name or image is given.

    name:            your typed signature, e.g. "Alex Example"
    initials:        e.g. "AE" (used only when you ask for initials)
    timezone:        e.g. "America/New_York" — dates are stamped in it
    signature_image: path to a PNG/JPG of your handwritten signature (for
                     example one you just sent with upload_file); a copy is
                     kept with your profile, so it outlives the upload
    forget:          true to delete everything saved

    Call with no arguments to see what is saved. Only fields you pass change."""
    _gate_rate()
    if forget:
        folder = _profile_dir()
        for fname in os.listdir(folder):
            try:
                os.remove(os.path.join(folder, fname))
            except OSError:
                pass
        return "Done — your saved signature, initials and timezone are deleted."
    p = _load_profile()
    if not any((name, initials, timezone, signature_image)):
        return _describe_profile(p) + (" Save one with save_my_signature(name=…)."
                                       if not p else "")
    if name:
        name = " ".join(name.split())[:80]
        p["name"] = name
    if initials:
        p["initials"] = "".join(initials.split())[:6]
    if timezone:
        _tzinfo(timezone.strip())  # clear error for an unknown timezone name
        p["timezone"] = timezone.strip()
    if signature_image:
        src = _resolve(signature_image)
        if not os.path.isfile(src):
            raise ValueError(f"Signature image not found: {signature_image}")
        _within_workdir(src)
        _gate_file_size(src)
        ext = os.path.splitext(src)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg"):
            raise ValueError("The signature image must be a PNG or JPG.")
        dest = os.path.join(_profile_dir(), "signature" + ext)
        for old in ("signature.png", "signature.jpg", "signature.jpeg"):
            try:
                os.remove(os.path.join(_profile_dir(), old))
            except OSError:
                pass
        shutil.copyfile(src, dest)
        p["signature_image"] = dest
    _save_profile(p)
    shown = dict(p)
    return (_describe_profile(shown) + " From now on, sign_pdf uses this when no name or "
            "image is given" + (" (the image wins over the typed name)."
                                if p.get("signature_image") and p.get("name") else "."))


# ---------------------------------------------------------------------------
# Signature requests: send someone a private link; they sign in the browser
# (no account, no key); the signed copy comes back to the person who asked.
#
# Each request lives in <workdir>/requests/<sha256(token)>/ — the raw token
# exists only in the link. A request (and its files) is deleted
# REQUEST_TTL_SECONDS after it is created, signed or not; this is the one
# place files are kept longer than an hour, because the other person needs
# time to open the link, and the result says so plainly.
# ---------------------------------------------------------------------------
REQUEST_TTL_SECONDS = int(os.environ.get("DS_REQUEST_TTL_SECONDS", str(72 * 3600)))
MAX_OPEN_REQUESTS = 20
_requests_lock = threading.RLock()


def _requests_root() -> str:
    root = os.path.join(_WORKDIR, "requests") if _WORKDIR else ""
    if root:
        os.makedirs(root, exist_ok=True)
    return root


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def request_dir_for_token(token: str) -> str:
    """The folder of a request by its link token, or "" if there is none."""
    root = _requests_root()
    if not root or not token or len(token) > 200:
        return ""
    folder = os.path.join(root, _token_hash(token))
    return folder if os.path.isfile(os.path.join(folder, "request.json")) else ""


def load_request(folder: str) -> dict:
    with open(os.path.join(folder, "request.json"), encoding="utf-8") as f:
        return json.load(f)


def save_request(folder: str, data: dict) -> None:
    path = os.path.join(folder, "request.json")
    with _requests_lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)


def request_files(folder: str, data: dict) -> tuple[str, str]:
    """(original, signed) file paths of a request. The original keeps its own
    name, so the signing-summary page and the download show the real name."""
    original = os.path.join(folder, "original", data["document"])
    stem = os.path.splitext(data["document"])[0]
    slug = "".join(c if c.isalnum() else "-" for c in data.get("signer", "")).strip("-")
    signed = os.path.join(folder, "signed", f"{stem}-signed-by-{slug or 'signer'}.pdf")
    return original, signed


def request_expired(data: dict) -> bool:
    return time.time() > float(data.get("expires", 0))


def sweep_requests() -> None:
    """Delete signature requests past their expiry (signed or not)."""
    root = _requests_root()
    if not root:
        return
    for rid in os.listdir(root):
        folder = os.path.join(root, rid)
        try:
            data = load_request(folder)
            expired = request_expired(data)
        except (OSError, ValueError):
            # an unreadable request older than the TTL is removed too
            try:
                expired = time.time() - os.path.getmtime(folder) > REQUEST_TTL_SECONDS
            except OSError:
                expired = False
        if expired:
            shutil.rmtree(folder, ignore_errors=True)


MAX_DRAWN_BYTES = 400 * 1024


def _clean_drawn_signature(png: bytes, dest: str) -> None:
    """Check a signature drawn on the signing page and save a clean copy.
    It must be a real PNG of sensible size with some ink on it; it is
    re-encoded (dropping anything but the pixels) and cropped to the ink."""
    if not png:
        raise ValueError("Please draw your signature in the box.")
    if len(png) > MAX_DRAWN_BYTES:
        raise ValueError("That drawing is too large. Please clear it and draw again.")
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("The drawing didn't come through. Please clear it and draw again.")
    from PIL import Image
    import io
    try:
        with Image.open(io.BytesIO(png)) as im:
            if im.width > 3000 or im.height > 1500 or im.width < 20 or im.height < 10:
                raise ValueError("bad size")
            im.load()
            rgba = im.convert("RGBA")
    except Exception:
        raise ValueError("The drawing didn't come through. Please clear it and draw again.")
    alpha = rgba.getchannel("A")
    box = alpha.point(lambda v: 255 if v > 40 else 0).getbbox()
    if not box:
        raise ValueError("Please draw your signature in the box.")
    inked = sum(1 for v in alpha.getdata() if v > 40)
    if inked < 60 or (box[2] - box[0]) < 25:
        raise ValueError("That looks too small to be a signature. Please draw it a little bigger.")
    pad = 6
    box = (max(0, box[0] - pad), max(0, box[1] - pad),
           min(rgba.width, box[2] + pad), min(rgba.height, box[3] + pad))
    out = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    out.paste(rgba, (0, 0))
    out.crop(box).save(dest, "PNG")


def complete_request(folder: str, typed_name: str, tz: str, drawn_png: bytes = b"") -> dict:
    """Sign a request's document with the signer's typed name, or with the
    signature they drew on the page (drawn_png), the typed name then being
    recorded on the summary page (called by the signing page). Returns the updated request record. Single-use: a lock
    file claims the request, so two people submitting at once can't both
    sign; the second gets the first one's result."""
    lock = os.path.join(folder, "signing.lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        data = load_request(folder)
        if data.get("status") == "signed":
            return data
        raise ValueError("Someone is signing this right now — reload the page in a moment.")
    try:
        return _complete_request_locked(folder, typed_name, tz, drawn_png)
    finally:
        data = load_request(folder)
        if data.get("status") != "signed":
            try:
                os.remove(lock)
            except OSError:
                pass


def _complete_request_locked(folder: str, typed_name: str, tz: str,
                             drawn_png: bytes = b"") -> dict:
    data = load_request(folder)
    if data.get("status") == "signed":
        return data
    if data.get("status") == "declined":
        raise ValueError("This request was declined, so it can't be signed. "
                         "Ask the sender for a new link if that was a mistake.")
    if request_expired(data):
        raise ValueError("This signing link has expired.")
    typed_name = " ".join((typed_name or "").split())[:80]
    if len(typed_name) < 2:
        raise ValueError("Please type your full name.")
    try:
        _tzinfo(tz)
    except Exception:
        tz = "UTC"
    src, out = request_files(folder, data)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if os.path.exists(out):
        os.remove(out)
    sig = {"name": typed_name}
    drawn_path = ""
    if drawn_png:
        drawn_path = os.path.join(folder, "drawn-signature.png")
        _clean_drawn_signature(drawn_png, drawn_path)
        sig = {"signature_image": drawn_path}
    label_tok = _CTX_SIGNER_LABEL.set(f"{typed_name} (signature drawn on the signing page)"
                                      if drawn_png else "")
    try:
        spec = data["placements"]
        if len(spec) == 1:
            one = spec[0]
            _internal_call(sign_pdf, src, out, anchor=one.get("anchor", ""),
                           anchor_index=int(one.get("anchor_index", 0) or 0),
                           page=str(one.get("page", "last")),
                           offset_x=float(one.get("offset_x", 0) or 0),
                           offset_y=float(one.get("offset_y", 0) or 0),
                           add_date=bool(data.get("add_date", True)), tz=tz,
                           add_summary_page=True, **sig)
        else:
            _internal_call(sign_pdf, src, out, placements=json.dumps(spec),
                           add_date=bool(data.get("add_date", True)), tz=tz,
                           add_summary_page=True, **sig)
    finally:
        _CTX_SIGNER_LABEL.reset(label_tok)
        if drawn_path:
            try:
                os.remove(drawn_path)
            except OSError:
                pass
    data.update(status="signed", signed_at=time.time(), signed_name=typed_name, signer_tz=tz,
                signature_kind="drawn" if drawn_png else "typed")
    save_request(folder, data)
    _count_completed_customer_pdf(data.get("owner", ""))
    return data


@mcp.tool(title="Request a signature", annotations=_annotations("Request a signature", read_only=False))
def request_signature(input_path: str, signer_name: str, anchor: str = "Signature:",
                      anchor_index: int = 0, page: str = "last", placements: str = "",
                      message: str = "", add_date: bool = True) -> str:
    """Ask someone else to sign a PDF: makes a private link to send them. They
    open it in any browser, see the document, and sign by typing their name or
    drawing their signature (finger or mouse) — no account or key needed. The signed copy (with a signing-summary page)
    comes back to you: check with signature_requests.

    Confirm with the person first: the document, who should sign, and which
    line(s) are theirs. Sign your own lines first (sign_pdf), then request
    the other person's signature on the signed copy.

    input_path:   the PDF, e.g. outputs/consent-signed.pdf
    signer_name:  who should sign, e.g. "Sam Partner" (shown on the page and
                  pre-filled; they can correct it)
    anchor / anchor_index / page: the label beside which they sign (as in
                  sign_pdf); anchor_index picks among repeats
    placements:   instead, a JSON list for several lines, as in sign_pdf
    message:      optional short note shown to them on the signing page
    add_date:     stamp the date they sign (beside a "Date:" label on the
                  same line, else under the signature). Default true.

    The link works for 72 hours; the request and its files are then deleted
    automatically, signed or not. Anyone with the link can sign, so send it
    only to the signer. Hosted connector only."""
    _gate_rate()
    base = os.environ.get("MCP_PUBLIC_BASE_URL", "").rstrip("/")
    if not base or not _requests_root():
        raise ValueError("Signature requests need the hosted Document Signer connector "
                         "(they create a web link for the other person). In this local "
                         "setup, send them the PDF to sign instead.")
    src = _resolve(input_path)
    if not os.path.isfile(src):
        raise ValueError(f"Input file not found: {_shown(input_path)}")
    _within_workdir(src)
    _gate_file_size(src)
    signer_name = " ".join((signer_name or "").split())[:80]
    if not signer_name:
        raise ValueError("Who should sign? Give signer_name.")
    if placements:
        try:
            spec = json.loads(placements)
        except ValueError:
            raise ValueError("placements must be a JSON list, e.g. "
                             '[{"page": 1, "anchor": "Signature:", "anchor_index": 2}].')
        if not isinstance(spec, list) or not spec:
            raise ValueError("placements must be a non-empty JSON list.")
    else:
        if not anchor:
            raise ValueError("Give the label they sign beside, e.g. anchor=\"Signature:\".")
        spec = [{"page": page, "anchor": anchor, "anchor_index": anchor_index}]
    # Every label must point at exactly one line, so the other person never
    # meets a "which one?" error they can't answer.
    reader = _open_reader(src)
    _gate_pages(len(reader.pages))
    for item in spec:
        pg_spec = str(item.get("page", "last"))
        pidx = len(reader.pages) - 1 if pg_spec == "last" else int(pg_spec) - 1
        if not 0 <= pidx < len(reader.pages):
            raise ValueError(f"Page {pg_spec} doesn't exist — the PDF has {len(reader.pages)} pages.")
        label = item.get("anchor", "")
        found = _find_anchor_matches(reader.pages[pidx], label) if label else []
        if label and not found:
            raise ValueError(f'"{label}" isn\'t on page {pidx + 1}. Check the label with '
                             f"find_signature_spots.")
        if len(found) > 1 and not int(item.get("anchor_index", 0) or 0):
            raise ValueError(
                f'"{label}" appears {len(found)} times on page {pidx + 1}. Say which line '
                f"is {signer_name}'s with anchor_index (1 = the first from the top, "
                f"{len(found)} = the last) — find_signature_spots lists them.")
    # Check the whole placement now (fit, room), so the link never breaks.
    _internal_call(sign_pdf, src, "", name=signer_name, placements=json.dumps(spec),
                   dry_run=True, add_summary_page=False)
    size = os.path.getsize(src)
    me = current_user_id() or "owner"
    with _requests_lock:
        waiting, held = 0, 0
        for rid in os.listdir(_requests_root()):
            folder_i = os.path.join(_requests_root(), rid)
            try:
                d = load_request(folder_i)
            except (OSError, ValueError):
                continue
            if d.get("owner") != me or request_expired(d):
                continue
            if d.get("status", "waiting") == "waiting":
                waiting += 1
            for dirpath, _dirs, files in os.walk(folder_i):
                held += sum(os.path.getsize(os.path.join(dirpath, f)) for f in files)
        if waiting >= MAX_OPEN_REQUESTS:
            raise ValueError(f"You already have {MAX_OPEN_REQUESTS} requests waiting to be "
                             f"signed. Each clears when it's signed or 72 hours after it "
                             f"was made.")
        if _in_hosted_mode() and held + 2 * size > MAX_WORKSPACE_BYTES:
            raise ValueError("Your open signature requests already use the 50 MB allowed "
                             "per person. They clear 72 hours after they were made.")
        token = uuid.uuid4().hex + uuid.uuid4().hex
        folder = os.path.join(_requests_root(), _token_hash(token))
        os.makedirs(os.path.join(folder, "original"))
        # Show the document by its own name, not "…-signed.pdf" from the
        # requester's earlier signing.
        stem, ext = os.path.splitext(os.path.basename(src))
        for suffix in ("-signed", "_signed", " signed"):
            if stem.lower().endswith(suffix) and len(stem) > len(suffix):
                stem = stem[: -len(suffix)]
                break
        doc_name = stem + (ext or ".pdf")
        shutil.copyfile(src, os.path.join(folder, "original", doc_name))
        requester = (_load_profile().get("name") or "").strip() or _account_name()
        now = time.time()
        save_request(folder, {
            "id": _token_hash(token)[:12], "owner": me,
            "requester": requester or "Someone", "signer": signer_name,
            "document": doc_name, "message": (message or "").strip()[:600],
            "placements": spec, "add_date": bool(add_date), "created": now,
            "expires": now + REQUEST_TTL_SECONDS, "status": "waiting"})
    link = f"{base}/sign/{token}"
    first = signer_name.split()[0]
    return (f"Signature request ready for {signer_name}. Here is a message you can send "
            f"them as it is:\n\n"
            f"Hi {first}, please sign {doc_name} here — it takes about 30 seconds, no "
            f"account needed: {link}\n\n"
            f"The link works once, for 72 hours; then the request and its files are "
            f"deleted. It can't be shown again, so if it's lost, just make a new request. "
            f"Anyone with the link can sign, so send it only to {signer_name}. Ask "
            f"\"has {first} signed?\" any time to get the signed copy — or see it, "
            f"cancel it or download the signed copy yourself at {base}/files.")


SIGNED_FROM_KEY = "/DocumentSignerSignedFrom"


def decline_request(folder: str, name: str = "", reason: str = "") -> dict:
    """The person asked to sign says no (wrong person, wrong document,
    something to fix): the link stops working and the sender sees it,
    with the reason. Called by the signing page."""
    lock = os.path.join(folder, "signing.lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        data = load_request(folder)
        if data.get("status") in ("signed", "declined"):
            return data
        raise ValueError("Someone is signing this right now — reload the page in a moment.")
    data = load_request(folder)
    if data.get("status", "waiting") != "waiting":
        return data
    data.update(status="declined", declined_at=time.time(),
                declined_name=" ".join((name or "").split())[:80],
                decline_reason=" ".join((reason or "").split())[:300])
    save_request(folder, data)
    return data


def my_requests() -> list[dict]:
    """The current caller's live signature requests, newest first, as plain
    records (for signature_requests and the website's request list)."""
    root = _requests_root()
    me = current_user_id() or "owner"
    rows = []
    if root:
        for rid in os.listdir(root):
            folder = os.path.join(root, rid)
            try:
                data = load_request(folder)
            except (OSError, ValueError):
                continue
            if data.get("owner") != me or request_expired(data):
                continue
            signed = request_files(folder, data)[1]
            rows.append({
                "id": str(data.get("id", rid[:12])), "folder": folder,
                "document": data.get("document", ""), "signer": data.get("signer", ""),
                "status": data.get("status", "waiting"), "created": data.get("created", 0),
                "hours_left": max(0, int((float(data["expires"]) - time.time()) / 3600)),
                "signed_name": data.get("signed_name", ""), "signed_at": data.get("signed_at"),
                "signer_tz": data.get("signer_tz") or "UTC",
                "declined_name": data.get("declined_name", ""),
                "decline_reason": data.get("decline_reason", ""),
                "signed_file": signed if os.path.isfile(signed) else "",
            })
    rows.sort(key=lambda r: r["created"], reverse=True)
    return rows


def cancel_request_by_id(req_id: str) -> str:
    """Cancel one of the caller's waiting requests by its id (the website's
    Cancel button). Returns a short message; never touches anyone else's."""
    for r in my_requests():
        if r["id"] == req_id:
            if r["status"] != "waiting":
                return ("Already signed — nothing to cancel." if r["status"] == "signed"
                        else "Already declined — the link no longer works.")
            folder = r["folder"]
            with _requests_lock:
                lock = os.path.join(folder, "signing.lock")
                try:
                    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.close(fd)
                except FileExistsError:
                    return "They're signing it right now — try again in a moment."
                shutil.rmtree(folder, ignore_errors=True)
            return f"Cancelled the link for {r['document']} (sent to {r['signer']})."
    return "That request wasn't found (it may have expired)."


def can_undo(signed_path: str) -> bool:
    """True when undo_signature would work on this file (it was signed here
    and the copy from before is still in the workspace)."""
    try:
        rel = (PdfReader(signed_path).metadata or {}).get(SIGNED_FROM_KEY)
        if not rel:
            return False
        source = os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(signed_path)),
                                               str(rel)))
        _within_workdir(source)
        return os.path.isfile(source) and source != os.path.realpath(signed_path)
    except Exception:
        return False


@mcp.tool(title="Undo signature", annotations=_annotations("Undo signature", read_only=False,
                                                                 destructive=True))
def undo_signature(signed_path: str) -> str:
    """Take a signature off: for a signature placed by mistake (wrong line,
    wrong document, wrong name). Gives back the copy from just before that
    signing and deletes the mistaken signed copy. Nothing else changes: the
    original file is never touched, so this is always safe.

    signed_path: the signed copy sign_pdf made, e.g. outputs/consent-signed.pdf

    Undo goes back one signing at a time. It works while the earlier copy is
    still in the workspace (hosted: uploads and outputs are kept for an
    hour). If you already sent a signing link for the mistaken copy, cancel
    it too with cancel_signature_request — and only signatures you placed
    yourself can be undone this way: a signature someone else gave through a
    signing link is never removed; cancel and send a fresh copy instead."""
    _gate_rate()
    path = _resolve(signed_path)
    if not os.path.isfile(path):
        raise ValueError(f"File not found: {_shown(signed_path)}")
    _within_workdir(path)
    try:
        meta = PdfReader(path).metadata or {}
        rel = meta.get(SIGNED_FROM_KEY)
    except Exception:
        rel = None
    if not rel:
        raise ValueError(f"{os.path.basename(path)} wasn't signed by Document Signer (or was "
                         f"signed before undo existed), so there's no earlier copy to go back to. "
                         f"Sign the original again instead.")
    source = os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(path)), str(rel)))
    try:
        _within_workdir(source)
    except ValueError:
        raise ValueError("The copy this was made from isn't in your workspace any more. "
                         "Sign the original again instead.")
    if os.path.realpath(source) == os.path.realpath(path):
        raise ValueError("Nothing to undo.")
    if not os.path.isfile(source):
        raise ValueError(f"The copy from before this signing ({os.path.basename(source)}) has "
                         f"already been deleted (files are kept for an hour), so it can't be "
                         f"restored automatically. Upload or create the document again and "
                         f"sign the right line.")
    os.remove(path)
    msg = (f"Signature removed: deleted {os.path.basename(path)}. The copy from before that "
           f"signing is {_shown(source)} — sign it again on the right line, or use it as it is.")
    return _with_download(msg, source)


@mcp.tool(title="Cancel a signature request",
          annotations=_annotations("Cancel a signature request", read_only=False,
                                   destructive=True))
def cancel_signature_request(document: str = "", signer_name: str = "",
                             all_matching: bool = False) -> str:
    """Cancel a signing link you sent: the link stops working at once and the
    request and its files are deleted. For a link sent to the wrong person,
    for the wrong document, or before you change the document.

    document / signer_name: which request (as signature_requests lists them).
    Give at least one; if more than one waiting request matches, nothing is
    cancelled and the matches are listed — unless all_matching is true,
    which cancels every waiting request that matches (for example two links
    made for the same document and person). A request that is already
    signed can't be cancelled — the signed copy stays until it expires."""
    _gate_rate()
    root = _requests_root()
    me = current_user_id() or "owner"
    doc_q = " ".join((document or "").split()).lower()
    who_q = " ".join((signer_name or "").split()).lower()
    if not doc_q and not who_q:
        raise ValueError("Which request? Give the document name or the signer's name "
                         "(signature_requests lists them).")
    matches = []
    if root:
        for rid in os.listdir(root):
            folder = os.path.join(root, rid)
            try:
                data = load_request(folder)
            except (OSError, ValueError):
                continue
            if data.get("owner") != me or request_expired(data):
                continue
            if doc_q and doc_q not in str(data.get("document", "")).lower():
                continue
            if who_q and who_q not in str(data.get("signer", "")).lower():
                continue
            matches.append((data.get("created", 0), folder, data))
    waiting = [m for m in matches if m[2].get("status", "waiting") == "waiting"]
    if not waiting:
        if any(m[2].get("status") == "declined" for m in matches):
            return ("That request was already declined by the signer, so the link "
                    "no longer works — there's nothing to cancel.")
        if matches:
            return ("That request is already signed, so there's nothing to cancel — "
                    "signature_requests has the signed copy.")
        return "No open signature request matches that."
    if len(waiting) > 1 and not all_matching:
        listing = "\n".join(f"  - {d['document']} — waiting for {d['signer']}"
                             for _, _, d in sorted(waiting, reverse=True))
        raise ValueError(f"{len(waiting)} waiting requests match — say which one "
                         f"(document and signer), or pass all_matching=true to cancel "
                         f"all of them:\n{listing}")
    done, busy = [], 0
    for _, folder, data in waiting:
        with _requests_lock:
            lock = os.path.join(folder, "signing.lock")
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            except FileExistsError:
                busy += 1
                continue
            shutil.rmtree(folder, ignore_errors=True)
            done.append(data)
    if not done:
        raise ValueError("They're signing it right now — check signature_requests in a moment.")
    if len(done) == 1:
        msg = (f"Cancelled: the signing link for {done[0]['document']} (sent to "
               f"{done[0]['signer']}) no longer works, and the request was deleted.")
    else:
        msg = (f"Cancelled {len(done)} signing links: "
               + "; ".join(f"{d['document']} (sent to {d['signer']})" for d in done)
               + ". They no longer work, and the requests were deleted.")
    if busy:
        msg += (f" {busy} more {'is' if busy == 1 else 'are'} being signed right now and "
                f"{'was' if busy == 1 else 'were'} left alone.")
    return msg


@mcp.tool(title="Signature requests", annotations=_annotations("Signature requests", read_only=True))
def signature_requests() -> str:
    """Your signature requests: who was asked, for which document, whether
    they have signed, and — once signed — a download link for the signed
    copy. Requests disappear 72 hours after they were created."""
    _gate_rate()
    rows = my_requests()
    if not rows:
        return "No open signature requests. Make one with request_signature."
    lines = []
    for r in rows:
        if r["status"] == "signed":
            when = datetime.datetime.fromtimestamp(
                r["signed_at"], _tzinfo(r["signer_tz"])).strftime("%d %B %Y, %H:%M %Z")
            line = f"✓ {r['document']} — signed by {r['signed_name']} on {when}."
            url = _public_download_url(r["signed_file"]) if r["signed_file"] else None
            if url:
                line += f" Download (link valid 1 hour): {url}"
        elif r["status"] == "declined":
            who = r["declined_name"] or r["signer"]
            line = f"✗ {r['document']} — declined by {who}"
            line += f': "{r["decline_reason"]}".' if r["decline_reason"] else "."
            line += " Fix what's needed and send a new request."
        else:
            line = (f"… {r['document']} — waiting for {r['signer']} "
                    f"(link expires in about {r['hours_left']} h).")
        lines.append(line)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Document Signer MCP server")
    ap.add_argument("--http", action="store_true",
                    help="serve over streamable HTTP (for remote connectors) instead of stdio")
    args = ap.parse_args()
    if args.http:
        port = int(os.environ.get("PORT", "8000"))
        token = os.environ.get("MCP_HTTP_TOKEN", "")
        host = os.environ.get("MCP_HTTP_HOST", "")
        if token:
            host = host or "0.0.0.0"
            import uvicorn
            from starlette.middleware.base import BaseHTTPMiddleware
            from starlette.responses import JSONResponse

            class _Auth(BaseHTTPMiddleware):
                async def dispatch(self, request, call_next):
                    if request.headers.get("authorization") != f"Bearer {token}":
                        return JSONResponse({"error": "unauthorized"}, status_code=401)
                    return await call_next(request)

            app = mcp.streamable_http_app()
            app.add_middleware(_Auth)
            uvicorn.run(app, host=host, port=port)
        else:
            host = host or "127.0.0.1"
            if host not in ("127.0.0.1", "localhost", "::1"):
                raise SystemExit(
                    f"Refusing to bind {host} without MCP_HTTP_TOKEN — set a token "
                    "before exposing this server beyond this machine.")
            print("HTTP mode without MCP_HTTP_TOKEN — bound to this machine only "
                  "(loopback). Set MCP_HTTP_TOKEN to expose it.", file=sys.stderr)
            mcp.settings.host = host
            mcp.settings.port = port
            mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
