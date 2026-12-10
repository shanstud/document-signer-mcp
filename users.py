"""Per-user accounts for the hosted Document Signer connector.

Round 4 (panel fix loop): the hosted service is a real multi-user product.
Anyone can get a free personal API key from the /get-key page; the key is a
bearer token for the /mcp endpoint and doubles as their /files portal login
(email + key). Only the SHA-256 hash of each key is stored — the raw key is
shown to the user exactly once, at issue time, and can never be recovered
from the server. Re-issuing a key requires the current personal key and revokes the previous one
(one active key per email); the user's id — and therefore their workspace
folder — stays stable across re-issues.

Store: $MCP_WORKDIR/users.json
    {"users": [{"id": "u_<hex>", "name": ..., "email": ...,
                "key_hash": "<sha256 hex>", "created": <epoch>,
                "key_created": <epoch>}]}
Workspaces: $MCP_WORKDIR/users/<user_id>/{uploads,outputs,d}/

Activation fields (growth instrumentation, added by the note_* functions
below): a user record may additionally carry first_tool_call_at,
first_successful_sign_at and first_successful_fill_at (epoch timestamps
of the FIRST such event — later events never move them) and active_weeks
(a list of ISO week buckets, "2026-W49", one entry per week the user
made a tool call in). Counts and first-event timestamps only: no document
contents, filenames, form values, IPs or user agents are ever recorded.

The owner's MCP_HTTP_TOKEN is NOT in this store; hosted_server.py checks it
first and treats it as the "owner" identity (backwards compatible).
"""
import datetime
import hashlib
import json
import os
import re
import secrets
import threading
import time

import stats as stats_mod

WORKDIR = os.environ.get("MCP_WORKDIR", "")
STORE_PATH = os.path.join(WORKDIR, "users.json") if WORKDIR else ""

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_lock = threading.Lock()


def valid_email(email: str) -> bool:
    return bool(email) and len(email) <= 254 and bool(_EMAIL_RE.match(email))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load() -> dict:
    try:
        with open(STORE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("users"), list):
            return data
    except Exception:
        pass
    return {"users": []}


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, STORE_PATH)


def user_root(user_id: str) -> str:
    return os.path.join(WORKDIR, "users", user_id)


def ensure_user_dirs(user_id: str) -> str:
    root = user_root(user_id)
    for sub in ("uploads", "outputs", "d"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    return root


def find_by_email(email: str) -> dict | None:
    email = (email or "").strip().lower()
    for user in _load()["users"]:
        if user.get("email") == email:
            return user
    return None


class KeyReplacementDenied(ValueError):
    """The request did not prove possession of the current personal key."""


def issue_key(name: str, email: str, *, current_key: str = "") -> tuple[dict, str]:
    """Create (or re-key) the account for `email`. Returns (user, raw_token).

    Authenticated re-issuance replaces the stored hash and revokes the previous key;
    the user id (and workspace) is kept.
    """
    email = email.strip().lower()
    name = (name or "").strip()[:120]
    token = "dsk_" + secrets.token_urlsafe(32)
    now = time.time()
    is_new = False
    with _lock:
        data = _load()
        user = next((u for u in data["users"] if u.get("email") == email), None)
        if user is None:
            if current_key:
                raise KeyReplacementDenied()
            user = {
                "id": "u_" + secrets.token_hex(6),
                "name": name,
                "email": email,
                "key_hash": _hash(token),
                "created": now,
                "key_created": now,
            }
            data["users"].append(user)
            is_new = True
        else:
            if not current_key or not secrets.compare_digest(user.get("key_hash", ""), _hash(current_key)):
                raise KeyReplacementDenied()
            user["name"] = name or user.get("name", "")
            user["key_hash"] = _hash(token)
            user["key_created"] = now
        _save(data)
    if is_new:
        # One count per new account in stats.json (re-issues don't
        # double-count). Best-effort: stats must never break issuance.
        try:
            stats_mod.record_key_issued()
        except Exception:
            pass
    ensure_user_dirs(user["id"])
    return dict(user), token



def oauth_stage_account(issuer: str, subject: str) -> dict:
    """Resolve a verified issuer+subject without trusting email for linking."""
    if not STORE_PATH or not issuer or not subject:
        raise ValueError("OAuth identity storage unavailable")
    # Never share the legacy accounts' identity namespace or trust an email
    # claim to acquire a preexisting account.
    user_id = "u_oauth_" + _hash(json.dumps([issuer, subject], ensure_ascii=True))
    with _lock:
        try:
            with open(STORE_PATH, encoding="utf-8") as source:
                data = json.load(source)
            if not isinstance(data, dict) or not isinstance(data.get("users"), list):
                raise ValueError("Invalid OAuth identity store")
        except FileNotFoundError:
            data = {"users": []}
        user = next((u for u in data["users"] if u.get("id") == user_id), None)
        if user is None:
            # No copied OIDC profile, email, name, token or key.
            user = {"id": user_id, "created": time.time()}
            data["users"].append(user)
            _save(data)
        return dict(user)


def verify_token(token: str) -> dict | None:
    """Resolve a bearer token to its user, or None."""
    if not token or not STORE_PATH:
        return None
    digest = _hash(token)
    for user in _load()["users"]:
        if secrets.compare_digest(user.get("key_hash", ""), digest):
            return dict(user)
    return None


def verify_email_key(email: str, key: str) -> dict | None:
    """Portal login for regular users: email + their personal key."""
    user = find_by_email(email)
    if user is None or not key:
        return None
    if secrets.compare_digest(user.get("key_hash", ""), _hash(key)):
        return dict(user)
    return None


# ---------------------------------------------------------------------------
# Activation notes (growth instrumentation). Called by the MCP tools via
# document_signer_mcp._note_activation. Each note records a FIRST event
# only; the write happens only when something actually changes, so
# steady-state tool calls cost no disk write.
# ---------------------------------------------------------------------------
def _week_key(ts: float) -> str:
    """ISO week bucket ("2026-W49") for an epoch timestamp, in UTC. A week
    bucket is the coarsest possible record of repeat activity — it powers
    the "active in two or more separate weeks" readout without any
    per-call log."""
    iso = datetime.datetime.fromtimestamp(
        ts, datetime.timezone.utc).isocalendar()
    return f"{iso[0]:04d}-W{iso[1]:02d}"


def _note_first(user_id: str, field: str, *, week: bool = False) -> None:
    """Set `field` to now on the user record if it is not already set
    (later events never move it); with week=True, also add the current
    ISO week to active_weeks (capped at the most recent 104 buckets).
    No-ops for unknown users, the owner identity and local mode."""
    if not STORE_PATH or not user_id or user_id == "owner":
        return
    now = time.time()
    with _lock:
        data = _load()
        user = next((u for u in data["users"] if u.get("id") == user_id), None)
        if user is None:
            return
        changed = False
        if field and not user.get(field):
            user[field] = now
            changed = True
        if week:
            wk = _week_key(now)
            weeks = user.setdefault("active_weeks", [])
            if wk not in weeks:
                weeks.append(wk)
                weeks.sort()
                del weeks[:-104]
                changed = True
        if changed:
            _save(data)


def note_tool_call(user_id: str) -> None:
    """First tool call by this user (+ the current activity week)."""
    _note_first(user_id, "first_tool_call_at", week=True)


def note_sign_success(user_id: str) -> None:
    """First SUCCESSFUL sign_pdf by this user (failures never call this)."""
    _note_first(user_id, "first_successful_sign_at")


def note_fill_success(user_id: str) -> None:
    """First SUCCESSFUL fill_form by this user (failures never call this)."""
    _note_first(user_id, "first_successful_fill_at")
