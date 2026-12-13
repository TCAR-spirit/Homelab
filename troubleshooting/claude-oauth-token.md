# Runbook — Claude OAuth Token (shared fleet credential)

**What this covers:** the single Claude Pro OAuth login that the whole Command
Center agent fleet runs on, how it's kept alive automatically, and what to do
when it needs you.

---

## The one-paragraph model

Every agent in the fleet — the main Hermes CLI session and the profiles
(`vesto`, `gandalf`, `bilbo`) and all their cron jobs — authenticates to
Anthropic with **one shared Claude Pro OAuth login**. It is owned by the Claude
Code CLI and stored at `~/.claude/.credentials.json`: an **access token**
(short-lived, ~8h), a **refresh token** (single-use, long-lived), and an
`expiresAt`. The access token is renewed from the refresh token. If the access
token lapses with nothing renewing it, **the whole fleet 401s at once** — this
was the Dec 8–10 2026 outage.

## How it's kept alive (automatic — you do nothing)

- **Hourly refresh nudge** — cron `claude-token-refresh-nudge`
  (`scripts/claude_token_refresh.py`, zero-token `no_agent` job). When the
  token has under 2h left it refreshes it and writes the new pair back to
  `~/.claude/.credentials.json`. When the token is healthy it's a free no-op.
  A file lock stops concurrent runs from racing the single-use refresh token.
- **Health surfaced by Alpha-5** — `scripts/claude_token_health.py` (read-only)
  runs inside `scripts/alpha5_prerun.sh` alongside Alpha's LAN/Proxmox scan, so
  Alpha-5 reports token health in his #network-admin sitreps every 6h. Alpha
  runs on **OpenRouter**, not this token, so he can still warn you even when the
  Anthropic token itself is down.

## The alert you must act on: `RELOGIN_REQUIRED`

Auto-refresh fixes an expired *access* token. It CANNOT fix a dead *refresh*
token (revoked, or expired from long disuse). When that happens, Alpha-5 raises
a 🔴 **RELOGIN_REQUIRED** alert. That means: **the fleet is down (or about to be)
and only you can fix it.**

### Fix (on the Hermes VM)

```bash
# Re-login interactively (browser OAuth for Pro/Max):
claude
#   ...or, for a longer-lived token tied to the subscription:
claude setup-token
```

That rewrites `~/.claude/.credentials.json` with a fresh token pair. The fleet
picks it up automatically on the next token resolution — no per-profile action
needed (profiles re-sync from the source file on use).

### Verify it worked

```bash
cd ~/.hermes/hermes-agent
./venv/bin/python ~/.hermes/scripts/claude_token_health.py   # expect overall: OK
hermes auth status anthropic                                 # expect "logged in"
```

## Severity map (Alpha's `overall` field)

| overall            | meaning                                             | action |
|--------------------|-----------------------------------------------------|--------|
| `OK`               | healthy, auto-refresh armed                          | none |
| `WARN`             | source TTL under 2h — refresh imminent/overdue       | watch; usually self-heals within the hour |
| `CRIT`             | source TTL under 1h — nudge may be lagging           | check the nudge cron ran (`cronjob list`) |
| `RELOGIN_REQUIRED` | refresh token dead — automation cannot help          | **re-login now** (above) |

## Files

| Path | Role |
|------|------|
| `~/.claude/.credentials.json` | source of truth (Claude Code CLI owns it) |
| `~/.hermes/auth.json`, `~/.hermes/profiles/*/auth.json` | per-context snapshots (cosmetic; self-heal from source) |
| `~/.hermes/scripts/claude_token_refresh.py` | (B) proactive refresh nudge |
| `~/.hermes/scripts/claude_token_health.py` | (A) read-only health reporter |
| `~/.hermes/scripts/alpha5_prerun.sh` | wrapper feeding both scanners to Alpha-5 |
| `~/.hermes/claude_token_config.json` | `REFRESH_BELOW_HOURS`, `DRY_RUN` |

## Tuning

- Refresh earlier: lower `REFRESH_BELOW_HOURS` won't help (it means "refresh when
  BELOW"); to refresh *sooner before expiry*, RAISE it (e.g. 3.0). Keep it below
  the ~8h token life, and above the 1h cron cadence margin.
- Dry-run the nudge without mutating: set `"DRY_RUN": true` in the config.

## Why diagnosing this is tricky (lesson)

The failure surfaces as a *misleading downstream error*, not "token expired."
In the Dec 8–10 outage the symptom was a JSON-parse traceback in the vesto
runner — because the one-shot LLM call got a 401, printed nothing, and the
deterministic parser then failed on empty output. Always drop to the profile's
`sessions/request_dump_*.json` and read the real API `error` object before
believing a downstream traceback. (Full write-up in `lessons-learned.md`.)
