#!/usr/bin/env bash
# alpha5_prerun.sh — pre-run data collector for the Alpha-5 network-admin cron agent.
#
# Alpha-5's cron runs ONE script whose stdout is injected into his prompt as
# context. This wrapper lets Alpha see MORE than just the LAN scan: it runs the
# read-only LAN/Proxmox scanner AND the read-only Claude OAuth token-health
# reporter, concatenating both into one context block.
#
# WHY token health belongs to Alpha: the whole agent fleet (Alpha included)
# runs on ONE shared Claude Pro OAuth login. If that credential lapses with no
# warning, every agent 401s at once — an infrastructure-health event squarely
# in the network guardian's domain. Alpha only OBSERVES and ALERTS on it; the
# actual refresh is handled separately (claude_token_refresh.py nudge), and a
# dead refresh token needs Tristen to re-login manually. Alpha never writes.
#
# Both sub-scripts are READ-ONLY and degrade gracefully (they never crash the
# scan). Dependency-free: bash + the two python scripts under this same dir.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_PY="$HOME/.hermes/hermes-agent/venv/bin/python"
[ -x "$HERMES_PY" ] || HERMES_PY="python3"

# 1) LAN + Proxmox read-only inventory (the existing Alpha scanner).
python3 "$SCRIPT_DIR/netadmin_scan.py"

# 2) Claude OAuth token health (separate section so Alpha can report on it).
echo
echo "============================================================"
echo "CLAUDE OAUTH TOKEN HEALTH (read-only — the shared fleet credential)"
echo "============================================================"
"$HERMES_PY" "$SCRIPT_DIR/claude_token_health.py" 2>&1 || \
  echo "token-health: ERROR wrapper could not run the health reporter"
