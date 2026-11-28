#!/usr/bin/env bash
# pve-disk-monitor.sh - host-side disk-space watchdog for the Proxmox node.
# Checks root filesystem usage; alerts a Discord webhook on tier changes.
# Dependency-free: df, awk, curl only. Runs from /etc/cron.d every 15 min.
#
# Tiers:  OK (<80%)  WARN (80-89%)  CRIT (>=90%)
# Anti-spam: only posts when the tier CHANGES vs the last run (stored in STATE).
# Also reports the backup dump dir size so a silently-broken retention shows up
# before it fills the disk (this is what caused the 2026-11-26 outage).
#
# Incident origin: vzdump keep-last=30 on 'local' (root disk) filled / to 100%,
# wedging the host. Fix was keep-last=3 + this monitor. See docs/incidents/.
set -euo pipefail

ENV_FILE="/etc/pve-disk-monitor.env"
STATE_FILE="/var/lib/pve-disk-monitor.state"
MOUNT="/"
DUMP_DIR="/var/lib/vz/dump"
WARN=80
CRIT=90

[ -r "$ENV_FILE" ] || { echo "missing $ENV_FILE" >&2; exit 1; }
# shellcheck disable=SC1090
. "$ENV_FILE"
: "${DISCORD_WEBHOOK:?DISCORD_WEBHOOK not set in $ENV_FILE}"

USE=$(df --output=pcent "$MOUNT" | awk 'NR==2{gsub(/%/,"");print $1+0}')
AVAIL=$(df -h --output=avail "$MOUNT" | awk 'NR==2{print $1}')
DUMP=$(du -sh "$DUMP_DIR" 2>/dev/null | awk '{print $1}')
HOST=$(hostname)

if   [ "$USE" -ge "$CRIT" ]; then TIER=CRIT; MARK="[CRITICAL]"
elif [ "$USE" -ge "$WARN" ]; then TIER=WARN; MARK="[WARNING]"
else TIER=OK;   MARK="[OK]"; fi

LAST=OK
[ -r "$STATE_FILE" ] && LAST=$(cat "$STATE_FILE" 2>/dev/null || echo OK)
echo "$TIER" > "$STATE_FILE"

# Only notify when the tier changed (either direction: worsened or recovered).
[ "$TIER" = "$LAST" ] && exit 0

MSG="${MARK} [${HOST}] disk ${TIER}: / at ${USE}% used, ${AVAIL} free. backups=${DUMP}. (was ${LAST})"
curl -fsS -m 15 -H 'Content-Type: application/json' \
  -d "$(printf '{"content": "%s"}' "$MSG")" \
  "$DISCORD_WEBHOOK" >/dev/null && echo "alerted: $MSG"
