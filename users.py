"""Per-user accounts for the hosted Document Signer connector.

Round 4 (panel fix loop): the hosted service is a real multi-user product.
Anyone can get a free personal API key from the /get-key page; the key is a
bearer token for the /mcp endpoint and doubles as their /files portal login
(email + key). Only the SHA-256 hash of each key is stored — the raw key is
shown to the user exactly once, at issue time, and can never be recovered
from the server. Re-issuing a key for an email revokes the previous one
(one active key per email); the user's id — and therefore their workspace
folder — stays stable across re-issues.

Store: $MCP_WORKDIR/users.json
    {"users": [{"id": "u_<hex>", "name": ..., "email": ...,
                "key_hash": "<sha256 hex>", "created": <epoch>,
                "key_created": <epoch>}]}
Workspaces: $MCP_WORKDIR/users/<user_id>/{uploads,outputs,d}/

The owner's MCP_HTTP_TOKEN is NOT in this store; hosted_server.py checks it
first and treats it as the "owner" identity (backwards compatible).
"""
import hashlib
import json
import os
import re
import secrets
import threading
import time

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


def issue_key(name: str, email: str) -> tuple[dict, str]:
    """Create (or re-key) the account for `email`. Returns (user, raw_token).

    Re-issuing replaces the stored hash, which revokes the previous key;
    the user id (and workspace) is kept.
    """
    email = email.strip().lower()
    name = (name or "").strip()[:120]
    token = "dsk_" + secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        data = _load()
        user = next((u for u in data["users"] if u.get("email") == email), None)
        if user is None:
            user = {
                "id": "u_" + secrets.token_hex(6),
                "name": name,
                "email": email,
                "key_hash": _hash(token),
                "created": now,
                "key_created": now,
            }
            data["users"].append(user)
        else:
            user["name"] = name or user.get("name", "")
            user["key_hash"] = _hash(token)
            user["key_created"] = now
        _save(data)
    ensure_user_dirs(user["id"])
    return dict(user), token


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
