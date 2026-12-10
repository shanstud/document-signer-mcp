"""Aggregate activation stats for the hosted Document Signer.

Growth instrumentation (panel growth-plan condition 1): the owner needs
to know whether strangers actually activate — get a key, make a tool
call, complete a signing — without the service keeping any record of
WHAT anyone signed. This module stores only two aggregate counters in
stats.json: distinct personal keys issued and PDFs successfully produced
by hosted customer signing. The latter counts one per successful sign operation or completed
recipient request, not unique source files or pages. All other figures
are derived from existing user activation timestamps and UTC week buckets
in users.json. Neither the owner nor Desktop activity is counted.

Nothing in this module — or in the users.py activation fields — ever
records document contents, filenames, signature names, form values,
IP addresses or user agents. Counts, first-event timestamps and existing
week buckets only.

Persistence: stats.json lives on the same disk as users.json, so it has
the same lifecycle as the accounts on the persistent Fly.io volume.
"""
import datetime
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


def _increment(counter: str) -> None:
    if not STORE_PATH:
        return
    with _lock:
        data = _load()
        data[counter] = int(data.get(counter, 0)) + 1
        _save(data)


def record_key_issued() -> None:
    """Called once for each brand-new personal account."""
    _increment("keys_issued_total")


def record_sign_success() -> None:
    """Record one finished hosted customer PDF; no document metadata."""
    _increment("documents_signed_total")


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
    the signing total counts completed operations since instrumentation
    began. The remaining figures count current accounts by their existing
    timestamps and ISO week buckets, without adding any per-call logs."""
    users = _load_users()
    iso = datetime.datetime.now(datetime.timezone.utc).isocalendar()
    week = f"{iso.year:04d}-W{iso.week:02d}"
    totals = _load() if STORE_PATH else {}
    return {
        "keys_issued_total": int(totals.get("keys_issued_total", 0)),
        "documents_signed_total": int(totals.get("documents_signed_total", 0)),
        "accounts_active_this_week": sum(1 for user in users
                                         if week in (user.get("active_weeks") or [])),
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
