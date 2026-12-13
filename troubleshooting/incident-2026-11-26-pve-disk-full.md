# Incident — Proxmox Host Wedged by Full Root Disk (vzdump retention)

**Date of incident:** 2026-11-26 (discovered 2026-11-28)
**Host:** Proxmox `pve` (M920q) · root disk `/dev/mapper/pve-root`, 94 GB
**Impact:** Total homelab outage. All guests down (VM 110 Hermes, CT 100 omada, CT 101 twingate-connector) for ~2 days. Proxmox GUI unreachable; host required a hard power-cycle.
**Severity:** High — full loss of service, host unresponsive.
**Status:** Resolved. Root cause fixed + monitoring added.

---

## Symptom (what I saw)

VMs were gone and the Proxmox web GUI (`:8006`) would not load. I had not
witnessed the failure — I found the lab dark. I power-cycled the physical box
and the GUI and guests came back. That recovered service but told me nothing
about *why* it happened, so this write-up is the investigation after the fact.

## Investigation (how we found the cause)

Done read-only from the Proxmox host shell, working backwards from the logs.

1. **Boot history** (`journalctl --list-boots`) showed a ~2-day gap: the host's
   last log entry was Thu 2026-11-26 17:00, next boot Sat 2026-11-28 12:23.
   So the box sat dead from Thursday evening until the Saturday power-cycle.
2. **End of the dead boot** (`journalctl -b -1`) was full of
   `No space left on device` — postfix could not write a single byte. Mail had
   been failing to queue for 1–4 days, so the disk had been filling for days.
3. **The last line before death** was a `vzdump` backup job starting at 17:00
   (`--all 1 --storage local`). The log then simply *stops* mid-backup — no
   "Stopping", no "Powering off", no kernel panic. The host froze hard. That is
   why the GUI died and a power-cycle was the only way back.
4. **Disk check** (`df -h`) confirmed it: `pve-root` at **100%, 0 bytes free**.
   `local` storage at **99.98%**. `/var/lib/vz` was 88 GB of the 94 GB disk,
   and `/var/lib/vz/dump` (backups) was the bulk of it.

## Root cause

The `local` storage is a **directory on the root disk** (`path /var/lib/vz`),
and it holds the backups. The single `vzdump` job was configured
`--storage local --prune-backups keep-last=30`.

Thirty full backups could never fit: the Hermes VM (110) alone is ~7 GB per
backup, so 30 kept copies implied ~210 GB+ of backups on a 94 GB disk. The
backups accumulated over days until the disk hit zero free space. On
2026-11-26 the scheduled 17:00 backup job ran into a full disk and the host
wedged.

**It was not** a power event (the box is on wall power, no UPS — that was the
first suspect and it was wrong), **not** a clean/intentional shutdown, and
**not** a kernel panic. It was self-inflicted by backup retention that the
disk could never satisfy.

## Fix (what we did)

1. **Freed space immediately.** Manually pruned old `vzdump` archives, keeping
   the newest 3 per guest and deleting all older + junk (0-byte / partial)
   backups. Root dropped **100% → 37%** (57 GB free).
2. **Fixed retention permanently:**
   ```
   pvesh set /cluster/backup/<job-id> --prune-backups keep-last=3
   ```
   `keep-last=30` → `keep-last=3`. Now the job auto-prunes and caps the dump
   dir at ~26 GB; root stays well under 50%.
3. **Verified** both the guests recovered (`qm list` / `pct list` all running)
   and the thin pool `local-lvm` was healthy (8% used — VM disks were never at
   risk; only the root/backup disk was).

## Prevention (so it can't fail silently again)

A host-side disk watchdog was added — **on the host, not inside a guest**, so
it survives the exact failure that killed the Hermes VM (if the monitor lived
inside Hermes, this incident would have taken the monitor down too).

- `scripts/pve-disk-monitor.sh` — checks root usage every 15 min via cron
  (`/etc/cron.d/pve-disk-monitor`). **WARN at 80%, CRITICAL at 90%**, posts to
  a Discord webhook. Anti-spam: only alerts when the tier changes. Also reports
  the backup dump-dir size, so a silently-broken retention shows up *before* it
  fills the disk. Dependency-free (df / awk / curl).
- Webhook URL stored in `/etc/pve-disk-monitor.env` (root-only, mode 600),
  never committed.

## Lessons

- **Backups sharing a disk with the thing they protect is a trap.** The default
  Proxmox `local` storage lives on root; pointing backups there with generous
  retention is a slow-motion disk-fill. Correct long-term fix is a *separate*
  backup target (NAS or Proxmox Backup Server) — tracked as a future task.
- **No UPS means a power event looked plausible first.** Reading the logs
  instead of guessing is what caught the real cause. Evidence over theory.
- **An outage you discover days late means you had no sensor.** Every incident
  should leave behind monitoring so it can't happen silently twice. That is the
  real deliverable here, more than the one-line config fix.
- **Even good practices can break the network if executed improperly.** Backups
  are a textbook good habit — but a backup job pointed at the wrong disk with
  retention the disk could never satisfy is what took the whole lab down. The
  practice wasn't the problem; the execution was. "Doing the right thing" still
  has to be sized and placed correctly or it becomes the failure.
- **`keep-last=3` is a stopgap, not the ideal.** It trades backup history (only
  3 days) for fitting on one small disk. The off-host backup target is the
  proper answer.

## Follow-ups (TODO)

- [ ] Move vzdump backups off the root disk → NAS or Proxmox Backup Server.
- [ ] Revisit `keep-last` once backups live on a larger/dedicated target.
- [ ] Consider a second node for host-level resilience (a full host freeze
      takes *all* guests down regardless of per-guest isolation).

---

## In my own words

One day my Twingate connector went dark. I didn't think much of it in the moment — I figured I'd look into it when I got home. It wasn't until later that day, when my network agent stopped posting its usual summary every six hours and I noticed it had dropped offline in Discord; that's when I actually got worried. That's the detail that sticks with me: the Twingate connector going quiet didn't alarm me, but my agent going silent did. That's what told me something real was wrong.

When I got home I tried to pull up the Proxmox GUI and it wouldn't load. After a few minutes of fighting with it, I checked the cables to make sure everything was seated, then decided to power-cycle the host. The VMs were already down, so a power-cycle couldn't make anything worse. The host came back, the GUI loaded, and I went straight into troubleshooting.

I worked through it with my network admin agent — we walked the host logs and guest status leading up to the crash and found the disk was full. The backup job I'd set up in Proxmox was defaulted to keep the last 30 backups, and on a machine this small that many copies was completely unnecessary — it just bloated the storage until there was nothing left. The root cause was the host trying to write one more backup with zero free space, and wedging.

The lesson I took from this is that too much of a good thing can be a bad thing. Backups and redundancy are supposed to protect you, but I'd scaled them like I was running a datacenter instead of a small node — and that's what took the whole machine down. Going forward I factor backups into storage planning from the start, and I size the number of backups to the actual capacity of the node instead of trusting a default.
