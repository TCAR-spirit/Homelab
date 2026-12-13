#!/usr/bin/env python3
"""
Claude Code OAuth token-health reporter for the Hermes fleet — READ-ONLY.

Why this exists:
  The whole Command Center fleet (main CLI + profiles vesto/gandalf/bilbo +
  cron jobs) shares ONE Claude Pro OAuth login. The source of truth is
  ~/.claude/.credentials.json; every Hermes context additionally keeps its OWN
  snapshot (~/.hermes/auth.json and ~/.hermes/profiles/*/auth.json) under
  credential_pool.anthropic[0]. Those snapshots DRIFT from the source whenever
  the upstream token is refreshed/relogged elsewhere — and a lapsed snapshot is
  exactly how the Dec 8–10 outage happened: one expiry, every context 401'd at
  once. Compounding it, the OAuth refresh token is SINGLE-USE, so we must never
  casually consume it.

  This script is the deterministic, non-LLM health probe. It does NO network,
  NO refresh, NO writes — it only reads the source creds and every snapshot,
  computes TTLs and drift, and emits both a human report and a machine-readable
  JSON block. Its stdout is injected into the Alpha-5 network-admin cron agent
  prompt as context, exactly like netadmin_scan.py. It must NEVER crash the
  Alpha scan: any failure prints a 'token-health: ERROR' line and exits 0.

Pure stdlib. Target Python 3.13.
"""

import argparse
import datetime
import glob
import json
import os
import sys

REPO_ROOT = "/home/tristen/.hermes/hermes-agent"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

HERMES_HOME = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
MAIN_AUTH = os.path.join(HERMES_HOME, "auth.json")
PROFILES_GLOB = os.path.join(HERMES_HOME, "profiles", "*", "auth.json")

JSON_DELIM = "---TOKEN-HEALTH-JSON---"
MS_PER_HOUR = 3_600_000


def _now_ms():
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)


def _ttl_hours(expires_at_ms, now_ms):
    return (expires_at_ms - now_ms) / MS_PER_HOUR


def _snapshot_contexts():
    """Yield (context_label, path) for the main auth.json and every profile."""
    contexts = [("main", MAIN_AUTH)]
    for p in sorted(glob.glob(PROFILES_GLOB)):
        # .../profiles/NAME/auth.json -> NAME
        name = os.path.basename(os.path.dirname(p))
        contexts.append((name, p))
    return contexts


def _read_snapshot(path, source_expires_at_ms, now_ms):
    """Read credential_pool.anthropic[0] from a snapshot file (read-only).

    Returns a snapshot dict or None if the file/shape is absent.
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return None

    try:
        pool = data["credential_pool"]["anthropic"]
    except (KeyError, TypeError):
        return None
    if not isinstance(pool, list) or not pool:
        return None

    elem = pool[0]
    if not isinstance(elem, dict):
        return None

    exp = elem.get("expires_at_ms")
    fingerprint = elem.get("secret_fingerprint")

    snap = {
        "context": None,  # filled by caller
        "ttl_hours": None,
        "expired": None,
        "drifted": None,
        "fingerprint": fingerprint,
    }
    if isinstance(exp, (int, float)):
        exp = int(exp)
        snap["ttl_hours"] = round(_ttl_hours(exp, now_ms), 3)
        snap["expired"] = exp < now_ms
        if source_expires_at_ms is not None:
            snap["drifted"] = abs(exp - source_expires_at_ms) > 1000
    return snap


def _classify(source_ttl_hours, source_has_refresh_token,
              source_access_valid, snapshots):
    # What ACTUALLY predicts a fleet outage is the SOURCE token: its TTL and
    # whether a refresh token exists to renew it. Profile-snapshot drift is
    # cosmetic metadata — Hermes re-reads the source credentials file at token
    # resolution time (_sync_anthropic_entry_from_credentials_file) and
    # self-heals, so a drifted/expired snapshot does NOT by itself mean an
    # outage. Verified live 2026-12-13: a profile with a stale snapshot still
    # resolved a valid fresh token. So drift is reported (INFO) but does not
    # drive WARN/CRIT on its own.

    # RELOGIN_REQUIRED: no refresh token, or source access already expired and
    # therefore unrefreshable — the real "fleet is down, human must re-login".
    source_expired = (source_ttl_hours is not None) and (source_ttl_hours <= 0)
    if not source_has_refresh_token:
        return "RELOGIN_REQUIRED"
    if source_expired and not source_access_valid:
        return "RELOGIN_REQUIRED"

    # CRIT: source token about to lapse (under 1h) — the auto-refresh nudge
    # should have fired by now; if we are this low something is wrong with it.
    if source_ttl_hours is not None and source_ttl_hours < 1:
        return "CRIT"

    # WARN: source getting low (under 2h) — refresh is imminent/overdue.
    if source_ttl_hours is not None and source_ttl_hours < 2:
        return "WARN"

    return "OK"


def build_report():
    from agent.anthropic_adapter import (
        read_claude_code_credentials,
        is_claude_code_token_valid,
    )

    now_ms = _now_ms()
    now_utc_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"
    )

    creds = read_claude_code_credentials()
    if creds is None:
        creds = {}

    source_expires_at_ms = creds.get("expiresAt")
    if isinstance(source_expires_at_ms, (int, float)):
        source_expires_at_ms = int(source_expires_at_ms)
        source_ttl_hours = round(_ttl_hours(source_expires_at_ms, now_ms), 3)
    else:
        source_expires_at_ms = None
        source_ttl_hours = None

    refresh_token = creds.get("refreshToken")
    source_has_refresh_token = bool(
        isinstance(refresh_token, str) and refresh_token
    )

    # Non-destructive validity check (uses a 60s buffer internally).
    try:
        source_access_valid = bool(is_claude_code_token_valid(creds)) if creds else False
    except Exception:
        source_access_valid = False

    snapshots = []
    for label, path in _snapshot_contexts():
        snap = _read_snapshot(path, source_expires_at_ms, now_ms)
        if snap is None:
            continue
        snap["context"] = label
        snapshots.append(snap)

    overall = _classify(
        source_ttl_hours,
        source_has_refresh_token,
        source_access_valid,
        snapshots,
    )

    payload = {
        "source_ttl_hours": source_ttl_hours,
        "source_has_refresh_token": source_has_refresh_token,
        "source_access_valid": source_access_valid,
        "now_utc_iso": now_utc_iso,
        "snapshots": snapshots,
        "overall": overall,
    }
    return payload


def print_human(payload):
    sttl = payload["source_ttl_hours"]
    sttl_str = f"{sttl:.2f}h" if sttl is not None else "unknown"
    print("=" * 60)
    print(f"CLAUDE TOKEN HEALTH — {payload['now_utc_iso']}")
    print(f"overall: {payload['overall']}")
    print("=" * 60)
    print(
        f"source: ttl={sttl_str} "
        f"access_valid={payload['source_access_valid']} "
        f"has_refresh_token={payload['source_has_refresh_token']}"
    )
    print("\nSNAPSHOTS:")
    if not payload["snapshots"]:
        print("  (none found)")
    for s in payload["snapshots"]:
        ttl = s.get("ttl_hours")
        ttl_str = f"{ttl:.2f}h" if ttl is not None else "unknown"
        flags = []
        if s.get("expired"):
            flags.append("EXPIRED")
        if s.get("drifted"):
            flags.append("DRIFTED")
        flag_str = (" [" + ",".join(flags) + "]") if flags else ""
        fp = s.get("fingerprint") or "-"
        print(f"  {s['context']:<10} ttl={ttl_str:<9} fp={fp}{flag_str}")


def print_json_block(payload):
    print(JSON_DELIM)
    print(json.dumps(payload, indent=2, sort_keys=True))
    print(JSON_DELIM)


def main():
    parser = argparse.ArgumentParser(
        description="Read-only Claude Code OAuth token-health reporter."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print only the machine-readable JSON block.",
    )
    args = parser.parse_args()

    try:
        payload = build_report()
        if args.json:
            print_json_block(payload)
        else:
            print_human(payload)
            print()
            print_json_block(payload)
    except Exception as e:
        # NEVER crash the Alpha scan. Emit a clear error line and exit 0.
        print(f"token-health: ERROR {type(e).__name__}: {e}")
        sys.exit(0)


if __name__ == "__main__":
    main()
