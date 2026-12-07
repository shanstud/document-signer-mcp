"""Aggregate activation stats for the hosted Document Signer.

Growth instrumentation (panel growth-plan condition 1): the owner needs
to know whether strangers actually activate — get a key, make a tool
call, complete a signing — without the service keeping any record of
WHAT anyone signed. This module therefore stores exactly one number in
$MCP_WORKDIR/stats.json:

    {"keys_issued_total": <int>}

incremented once per NEW account (the first key issuance for an email;
re-issuing a key for an existing account revokes the old key but does
not double-count). Every other figure in the owner readout is derived
at read time from the first-event timestamps on the user records in
users.json (first_tool_call_at / first_successful_sign_at /
first_successful_fill_at / active_weeks), so there is no second copy of
per-user data here to drift out of sync.

Nothing in this module — or in the users.py activation fields — ever
records document contents, filenames, signature names, form values,
IP addresses or user agents. Counts and first-event timestamps only.

Persistence: stats.json lives on the same disk as users.json, so it has
exactly the same limits — on the Render free tier the filesystem is
wiped on spin-down/redeploy, and BOTH files reset together.
"""
import json
import os
import threading

WORKDIR = os.environ.get("MCP_WORKDIR", "")
STORE_PATH = os.path.join(WORKDIR, "stats.json") if WORKDIR else ""
USERS_PATH = os.path.join(WORKDIR, "users.json") if WORKDIR else ""

_lock = threading.Lock()


def _load() -> dict:
    try:
        with open(STORE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, STORE_PATH)


def record_key_issued() -> None:
    """Count one newly issued key (called by users.issue_key only when a
    brand-new account is created). No-op in local mode (no store)."""
    if not STORE_PATH:
        return
    with _lock:
        data = _load()
        data["keys_issued_total"] = int(data.get("keys_issued_total", 0)) + 1
        _save(data)


def keys_issued_total() -> int:
    if not STORE_PATH:
        return 0
    return int(_load().get("keys_issued_total", 0))


def _load_users() -> list:
    try:
        with open(USERS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("users"), list):
            return data["users"]
    except Exception:
        pass
    return []


def summary() -> dict:
    """The owner readout, derived fresh from stats.json + users.json.

    keys_issued_total counts every account ever created on this disk;
    the rest count CURRENT user records carrying each first-event
    timestamp, and records whose active_weeks list spans two or more
    distinct ISO weeks (repeat activity without any per-call log)."""
    users = _load_users()
    return {
        "keys_issued_total": keys_issued_total(),
        "accounts": len(users),
        "keys_with_tool_call": sum(
            1 for u in users if u.get("first_tool_call_at")),
        "keys_with_successful_sign": sum(
            1 for u in users if u.get("first_successful_sign_at")),
        "keys_with_successful_fill": sum(
            1 for u in users if u.get("first_successful_fill_at")),
        "keys_active_2plus_weeks": sum(
            1 for u in users if len(u.get("active_weeks") or []) >= 2),
    }
