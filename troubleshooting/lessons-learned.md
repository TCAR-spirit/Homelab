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
- **Cause:** the whole fleet shares ONE Claude Pro OAuth login, stored by the
  Claude Code CLI at `~/.claude/.credentials.json` (access token + a *single-use*
  refresh token + an `expiresAt`). The access token lives only ~8h. When it
  lapses with nothing refreshing it, every context that resolves a token fails
  together.
- **Key diagnostic finding (verified 2026-12-13):** each Hermes context also
  keeps its own token *snapshot* in its `auth.json`
  (`~/.hermes/auth.json`, `~/.hermes/profiles/*/auth.json`,
  `credential_pool.anthropic[0]`). These snapshots *look* like they drift stale
  — but that drift is **cosmetic**. Hermes re-reads the source credentials file
  at token-resolution time (`_sync_anthropic_entry_from_credentials_file`) and
  self-heals. Proof: a profile (`vesto`) whose snapshot showed EXPIRED still
  returned a valid fresh token from `resolve_anthropic_token()`. So the REAL
  failure is only when the **source token itself** expires unrefreshed.
- **Fix applied (2026-12-13) — belt and suspenders:**
  1. **(B) Proactive auto-refresh nudge** — `scripts/claude_token_refresh.py`,
     a zero-token `no_agent` cron (`claude-token-refresh-nudge`, hourly). When
     the source token's TTL drops under `REFRESH_BELOW_HOURS` (default 2h) it
     refreshes via Hermes's own `refresh_anthropic_oauth_pure()` and writes the
     new pair back to the source file. Flock-guarded so concurrent runs never
     race and burn the single-use refresh token twice. No-op (and free) when the
     token is healthy. This is what actually PREVENTS the outage.
  2. **(A) Read-only health reporter surfaced by Alpha-5** —
     `scripts/claude_token_health.py` emits source TTL, refresh-token presence,
     and an `overall` verdict (OK / WARN / CRIT / RELOGIN_REQUIRED). It's run by
     `scripts/alpha5_prerun.sh` (alongside the LAN/PVE scan) and injected into
     the Alpha-5 network-admin cron's context, so Alpha reports token health in
     his normal #network-admin sitreps and raises a loud `RELOGIN_REQUIRED`
     alert when the refresh token itself is dead. Alpha runs on **OpenRouter**,
     not the Anthropic token — so he can still speak to warn you even when the
     shared token is down. Alpha is strictly read-only; he never re-auths.
- **The one thing auto-refresh CANNOT fix:** if the *refresh token* itself is
  revoked/expired (not just the access token), no automation helps — a human
  must re-login on the Hermes VM: run `claude` (or `claude setup-token`). That
  is exactly the `RELOGIN_REQUIRED` case Alpha escalates.
- **Runbook:** `claude-oauth-token.md` in this directory.

---

*Part of the Command Center home lab. Maintained alongside the agent fleet; the
agents point their working memory here instead of carrying the full detail.*
