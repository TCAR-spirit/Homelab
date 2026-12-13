#!/usr/bin/env python3
"""
Claude Code OAuth proactive refresh NUDGE for the Hermes fleet.

Why this exists:
  The whole Command Center fleet (main CLI + profiles vesto/gandalf/bilbo +
  cron jobs) shares ONE Claude Pro OAuth login stored in
  ~/.claude/.credentials.json. Every Hermes context also keeps its own token
  SNAPSHOT (~/.hermes/auth.json and ~/.hermes/profiles/*/auth.json) under
  credential_pool.anthropic[0]. When the upstream token expires, EVERY context
  401s at once — that is precisely the Dec 8–10 outage. Snapshots also DRIFT
  stale from the source, so a context can 401 on a lapsed snapshot even while
  the source is fine.

  This script is the proactive fix: a zero-token no_agent cron run every few
  hours. It refreshes the shared source token BEFORE it lapses and then
  PROPAGATES the new expiry (and, where those fields already exist, the new
  tokens) into every snapshot so the whole fleet stays coherent.

  CRITICAL: the OAuth refresh token is SINGLE-USE. A refresh consumes it and
  issues a new one, so we refresh ONLY when genuinely near expiry, and we hold
  a non-blocking file lock so concurrent cron runs never race and burn the
  single-use token twice. All file writes are atomic (temp + os.replace) so a
  crash never leaves a half-written credential file.

Config: ~/.hermes/claude_token_config.json (created with defaults if missing).
Pure stdlib. Target Python 3.13.
"""

import datetime
import fcntl
import glob
import json
import os
import sys
import tempfile

REPO_ROOT = "/home/tristen/.hermes/hermes-agent"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

HERMES_HOME = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
CONFIG_PATH = os.path.join(HERMES_HOME, "claude_token_config.json")
LOCK_PATH = os.path.join(HERMES_HOME, ".claude_token_refresh.lock")
MAIN_AUTH = os.path.join(HERMES_HOME, "auth.json")
PROFILES_GLOB = os.path.join(HERMES_HOME, "profiles", "*", "auth.json")

MS_PER_HOUR = 3_600_000

# ── CONFIG (overridable via ~/.hermes/claude_token_config.json) ──────────────
DEFAULTS = {
    # Refresh the shared source token when its TTL drops below this many hours.
    # Kept low so we don't needlessly consume the single-use refresh token.
    "REFRESH_BELOW_HOURS": 2.0,
    # If true: do all reads/decisions but perform NO network refresh and NO
    # writes — just print what WOULD happen.
    "DRY_RUN": False,
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        # Create sensible defaults so the knob is discoverable/editable.
        try:
            with open(CONFIG_PATH, "w") as f:
                json.dump(DEFAULTS, f, indent=2)
        except OSError:
            pass
    return cfg


def _now_ms():
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)


def _ttl_hours(expires_at_ms, now_ms):
    return (expires_at_ms - now_ms) / MS_PER_HOUR


def _source_ttl_hours(creds, now_ms):
    exp = creds.get("expiresAt") if creds else None
    if not isinstance(exp, (int, float)):
        return None
    return _ttl_hours(int(exp), now_ms)


def _atomic_write_json(path, data):
    """Write JSON to path atomically: temp file in same dir then os.replace."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_auth_", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        # Never leave a stray temp file behind on failure.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _snapshot_paths():
    paths = [MAIN_AUTH]
    paths.extend(sorted(glob.glob(PROFILES_GLOB)))
    return paths


def _propagate(new_access, new_refresh, new_expires_at_ms, dry_run):
    """Update every snapshot's credential_pool.anthropic[0] in place.

    Only touches element 0 when its source == 'claude_code'. Updates
    expires_at_ms always; updates access_token / refresh_token ONLY if those
    keys already exist in that element. Never fabricates a secret_fingerprint;
    leaves fingerprint and all other keys untouched. Returns the count updated.
    """
    updated = 0
    for path in _snapshot_paths():
        try:
            with open(path) as f:
                data = json.load(f)
        except (FileNotFoundError, OSError, ValueError):
            continue

        try:
            pool = data["credential_pool"]["anthropic"]
        except (KeyError, TypeError):
            continue
        if not isinstance(pool, list) or not pool:
            continue
        elem = pool[0]
        if not isinstance(elem, dict):
            continue
        if elem.get("source") != "claude_code":
            continue

        # Apply updates to the in-memory copy.
        elem["expires_at_ms"] = new_expires_at_ms
        if "access_token" in elem:
            elem["access_token"] = new_access
        if "refresh_token" in elem:
            elem["refresh_token"] = new_refresh
        # secret_fingerprint intentionally left untouched (never fabricated).

        if dry_run:
            print(f"nudge: [DRY_RUN] would update snapshot {path}")
            updated += 1
            continue

        _atomic_write_json(path, data)
        updated += 1
    return updated


def _do_refresh(cfg, threshold):
    """Inside the lock: re-read, re-check, refresh, write, propagate."""
    from agent.anthropic_adapter import (
        read_claude_code_credentials,
        refresh_anthropic_oauth_pure,
        _write_claude_code_credentials,
    )

    dry_run = bool(cfg.get("DRY_RUN", False))

    # RE-READ: another process may have refreshed between our first read and
    # acquiring the lock.
    creds = read_claude_code_credentials()
    if not creds:
        print("nudge: ERROR source credentials unreadable after lock")
        return 1

    now_ms = _now_ms()
    ttl = _source_ttl_hours(creds, now_ms)
    if ttl is None:
        print("nudge: ERROR source token has no usable expiresAt")
        return 1

    if ttl >= threshold:
        print(
            f"nudge: token already healthy after lock, ttl={ttl:.2f}h, "
            "no refresh needed"
        )
        return 0

    refresh_token = creds.get("refreshToken")
    if not (isinstance(refresh_token, str) and refresh_token):
        print("nudge: ERROR no refresh token present — relogin required")
        return 1

    if dry_run:
        print(
            f"nudge: [DRY_RUN] would refresh (ttl={ttl:.2f}h < "
            f"{threshold}h) consuming single-use refresh token"
        )
        n = _propagate(None, None, None, dry_run=True)
        print(f"nudge: [DRY_RUN] would propagate to {n} snapshot(s)")
        return 0

    # Network POST that CONSUMES the single-use refresh token.
    result = refresh_anthropic_oauth_pure(refresh_token, use_json=False)
    new_access = result["access_token"]
    new_refresh = result["refresh_token"]
    new_expires_at_ms = int(result["expires_at_ms"])

    # Persist the new pair back to the source credentials file.
    _write_claude_code_credentials(new_access, new_refresh, new_expires_at_ms)

    new_ttl = _ttl_hours(new_expires_at_ms, _now_ms())
    print(f"nudge: refreshed OK, new ttl={new_ttl:.2f}h")

    n = _propagate(new_access, new_refresh, new_expires_at_ms, dry_run=False)
    print(f"nudge: propagated to {n} snapshot(s)")
    return 0


def main():
    try:
        cfg = load_config()
        threshold = float(cfg.get("REFRESH_BELOW_HOURS", 2.0))

        from agent.anthropic_adapter import read_claude_code_credentials

        creds = read_claude_code_credentials()
        if not creds:
            print("nudge: ERROR source credentials unreadable")
            sys.exit(1)

        now_ms = _now_ms()
        ttl = _source_ttl_hours(creds, now_ms)
        if ttl is None:
            print("nudge: ERROR source token has no usable expiresAt")
            sys.exit(1)

        refresh_token = creds.get("refreshToken")
        has_refresh = bool(isinstance(refresh_token, str) and refresh_token)

        # DECISION: only refresh when genuinely near expiry AND a refresh token
        # exists — avoids needlessly consuming the single-use token.
        if ttl >= threshold:
            print(f"nudge: token healthy, ttl={ttl:.2f}h, no refresh needed")
            sys.exit(0)

        if not has_refresh:
            print("nudge: ERROR no refresh token present — relogin required")
            sys.exit(1)

        # Serialize across concurrent cron runs: non-blocking flock. If held,
        # another run is already refreshing — skip to avoid racing the
        # single-use refresh token.
        lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                print("nudge: another refresh in progress, skipping")
                sys.exit(0)

            rc = _do_refresh(cfg, threshold)
            sys.exit(rc)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)

    except SystemExit:
        raise
    except Exception as e:
        # Visible cron failure; atomic writes guarantee no half-written file.
        print(f"nudge: ERROR {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
