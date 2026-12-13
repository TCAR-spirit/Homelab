# Lessons Learned — Running Log of Gotchas & Fixes

A running log of the non-obvious technical lessons from building this Command
Center home lab and its agent fleet. These are the things that cost me real time
to figure out, written down so I (and the agents) don't relearn them the hard
way, and so a reader can see how problems actually get diagnosed here.

> This file is the **durable home** for cross-cutting technical lessons. The
> Hermes agents keep only a short pointer to it in their working memory; the
> full "why" lives here, versioned in git. Incident-sized events get their own
> file in this directory (see `incident-*.md`); smaller gotchas live here.

Format: each entry is **Symptom → Cause → Fix/Rule**, newest-relevant on top.

---

## Networking / scanning

### `bash /dev/tcp` reports a reachable port as "closed" — use nmap
- **Symptom:** a quick `bash /dev/tcp/HOST/PORT` connectivity test said a port
  (e.g. the Proxmox API on `.47:8006`) was closed, even though the service was
  up and reachable from the same subnet.
- **Cause:** on this flat L2 `/24`, the hosts are reachable at L3/L4; what gates
  them is credentials, not a firewall. `/dev/tcp` gave a misleading negative.
- **Rule:** don't trust `/dev/tcp` for reachability on this network — use
  `nmap` (which Alpha-5 already uses for its read-only scans). `/dev/tcp` false
  negatives have burned me more than once here.

---

## Proxmox / virtualization

### Host wedged by a full root disk (vzdump retention)
- **Symptom:** whole lab dark, Proxmox GUI (`:8006`) unreachable, hard
  power-cycle required.
- **Cause:** `vzdump` backups written to storage `local` (= the host root disk)
  with `keep-last` set too high filled root to 100%, wedging the host.
- **Fix applied:** `keep-last=3`, plus a host watchdog `pve-disk-monitor.sh`
  (80% WARN / 90% CRIT, Discord webhook, cron every 15 min — see
  `scripts/pve-disk-monitor.sh`).
- **Still open (TODO):** move backups off the root disk entirely (NAS / PBS) so
  retention can't threaten the host again.
- **Full incident writeup:** `incident-2026-11-26-pve-disk-full.md`.

### SSH to the Proxmox host is still walled from the Hermes VM
- The PVE API (`.47:8006`) is reachable read-only with Alpha-5's PVEAuditor
  token (see `docs/agents/alpha-5.md`), but an interactive SSH shell to the host
  is not available from the agent VM. When host-shell output is needed, Tristen
  runs the command on the host and pastes the output back.

---

## Hermes agent fleet (Discord + profiles)

### Running each agent as its own Discord bot
- **Pattern:** each agent is its OWN Discord bot, implemented as a separate
  Hermes **profile**, fronted by the gateway's multiplex feature:
  `multiplex_profiles: true`, an allowlist `[default, <name>]`, and
  `profile_routes` mapping a channel → the profile that answers in it.
- **Lesson — editing `config.yaml`:** the structured patch/edit tool REFUSES to
  edit the gateway config cleanly. Edit it via a small venv Python script that
  does a YAML load → merge → dump, then VERIFY with
  `gateway.config.load_gateway_config` before restarting the gateway.
- **Lesson — creating a bot profile:** create new agent profiles WITHOUT
  `--clone`. Cloning copies the main session's memory into the new profile,
  which is wrong — each agent should start with its own clean identity.
- **Lesson — Discord formatting:** Discord's API rejects certain emoji in bot
  output with a `400`. Keep agent output plain text.
- **Live roster + per-agent mechanics:** `docs/agents/` (`roster.md`,
  `gandalf.md`, `bilbo.md`, `alpha-5.md`).

### Cron / model gotcha (Anthropic via OAuth Pro)
- **Symptom:** cron jobs pinned to the bare alias `claude-sonnet-4-5` failed
  with `404 not_found_error` on this OAuth/Pro account.
- **Cause:** that bare alias isn't resolvable on this account's auth.
- **Rule:** the working model is `claude-opus-4-8` (the config default). Don't
  pin crons to `claude-sonnet-4-5`.
- **Related:** the quota-watcher crons are `no_agent` script jobs (they run
  `claude_quota_watch.py` directly — zero model tokens). The monthly cap config
  lives at `~/.hermes/claude_quota_config.json`.

### OAuth single point of failure (the "Hermes keeps disconnecting" problem)
- **Symptom:** the entire fleet (main session + every profile + every cron)
  401s silently all at once; feels like Hermes randomly "disconnected."
- **Cause:** the whole fleet shares ONE Claude Pro OAuth token. When it expires,
  everything that depends on it fails simultaneously.
- **Status:** known, not yet solved. Tracked as item 3 in the working DOCKET
  with solution directions (pre-expiry monitor / auto-refresh / fallback creds /
  long-lived token). To be worked through with Tristen.

---

*Part of the Command Center home lab. Maintained alongside the agent fleet; the
agents point their working memory here instead of carrying the full detail.*
