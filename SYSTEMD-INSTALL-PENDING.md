# Independent storage watchdog — administrator install (PENDING)

**Status: NOT INSTALLED.** The `hermes` account has no privilege escalation
(`sudo` is blocked by `no_new_privs`, `/etc/systemd/system` is not writable,
there is no systemd user bus, and the crontab is not writable). Everything below
must be run by an administrator. Until then, monitoring runs only through the
Hermes-scheduled job, which stops if the gateway is down.

## What this adds

A systemd service + timer that runs the watchdog every 5 minutes as `hermes`,
independently of Hermes. It reads the Danbo database, obtains checkpoint
counters with **`PRAGMA wal_checkpoint(NOOP)`** (counters only — PASSIVE would
perform checkpoint work), and writes the `CRAWL-PAUSED-BY-STORAGE` flag that the
ingestion guard honours. No model calls, no network, no privileges.

## Files

| Source | Destination |
|---|---|
| `/home/hermes/.hermes/scripts/systemd/danbo-storage-watch.py` | `/usr/local/lib/danbo-storage-watch/danbo-storage-watch.py` |
| `/home/hermes/.hermes/scripts/systemd/danbo-storage-watch.service` | `/etc/systemd/system/danbo-storage-watch.service` |
| `/home/hermes/.hermes/scripts/systemd/danbo-storage-watch.timer` | `/etc/systemd/system/danbo-storage-watch.timer` |

Verified by `systemd-analyze verify` (no errors) and by running the script
directly against the live database with a scratch state directory: it reported
`level=ok classification=healthy_retained measurement_ok=true`, and a second run
was silent.

## Install

```bash
# 1. program + state directory, owned by the service account
sudo install -d -o root -g root -m 755 /usr/local/lib/danbo-storage-watch
sudo install -o root -g root -m 755 \
  /home/hermes/.hermes/scripts/systemd/danbo-storage-watch.py \
  /usr/local/lib/danbo-storage-watch/danbo-storage-watch.py
sudo install -d -o hermes -g hermes -m 750 /var/lib/danbo-storage-watch

# 2. units
sudo install -o root -g root -m 644 \
  /home/hermes/.hermes/scripts/systemd/danbo-storage-watch.service \
  /etc/systemd/system/danbo-storage-watch.service
sudo install -o root -g root -m 644 \
  /home/hermes/.hermes/scripts/systemd/danbo-storage-watch.timer \
  /etc/systemd/system/danbo-storage-watch.timer

# 3. verify before enabling
sudo systemd-analyze verify /etc/systemd/system/danbo-storage-watch.service

# 4. one manual run under the sandbox: proves ProtectSystem/ReadWritePaths work
sudo systemctl start danbo-storage-watch.service
sudo systemctl status danbo-storage-watch.service --no-pager
sudo cat /var/lib/danbo-storage-watch/status.json
journalctl -u danbo-storage-watch.service -n 20 --no-pager

# 5. enable the timer
sudo systemctl daemon-reload
sudo systemctl enable --now danbo-storage-watch.timer
systemctl list-timers danbo-storage-watch.timer
```

## Verification the administrator MUST confirm before retiring anything

1. The manual run under systemd exits **0** and `status.json` exists in
   `/var/lib/danbo-storage-watch/` with sane `wal_bytes`, `free_gib`,
   `pending_frames`, and `measurement_ok: true`.
   - If it fails with a permission error, the sandbox is too tight; report the
     exact `journalctl` line rather than loosening it blindly.
2. A second run within 5 minutes prints nothing (silent unless the level changes).
3. `systemctl stop hermes` (or the gateway) and confirm
   `systemctl list-timers` still fires the watchdog and `status.json` updates.
4. Confirm the exit-code contract: force a warning condition (e.g. temporarily
   set `WARN_FREE_GIB` high in the installed copy) and check the unit shows
   `status=3`; restore afterwards.

## Least-privilege review of the units

| Setting | Why |
|---|---|
| `User=hermes`, `Group=hermes` | same unprivileged account as the app |
| `NoNewPrivileges=yes` | the watchdog can never escalate |
| `ProtectSystem=strict` | `/` is read-only; `ReadWritePaths` re-grants exactly two paths |
| `ReadWritePaths=/var/lib/danbo-storage-watch` | its own state, status and log |
| `ReadWritePaths=/srv/hermes-workspace/danbo` | needed for the pause-flag file |
| `ProtectHome=read-only` | no access to HERMES home beyond reads; `ExecStart` uses `/usr/local/lib` so no home dependency |
| `RestrictAddressFamilies=AF_UNIX` | no network use at all |
| `CapabilityBoundingSet=` (empty) | drops every capability |
| `PrivateTmp`, `PrivateDevices`, `ProtectClock`, `ProtectHostname` | standard isolation |
| `SuccessExitStatus=` (empty) | warn=3/enforce=4/fatal=1 are recorded as failed units so alerting sees them |
| `SyslogIdentifier=danbo-storage-watch` | makes journal filtering reliable |

Known trade-off: `ReadWritePaths=/srv/hermes-workspace/danbo` covers the whole
Danbo directory because systemd cannot grant a single file that does not exist
yet. The script only ever touches `CRAWL-PAUSED-BY-STORAGE` and never writes the
database, but the sandbox permits more than the script uses. If the owner prefers
a tighter boundary, move the flag to `/var/lib/danbo-storage-watch/PAUSE-FLAG`
and have `storageguard.py` read both locations.

## Retiring the duplicate schedule (only after all of the above passes)

The Hermes job `storage-guard` (`bc31fe428766`) currently covers free space **and**
the WAL. Once the timer is verified, remove only the WAL half so each check has a
single owner and no duplicate alerts:

```bash
# keep hermes-retention (7c651dab68a6) running — do not disable it
# edit /home/hermes/.hermes/scripts/storage-all.sh and comment out the
# danbo-wal-guard.py block, leaving storage-monitor.sh (free space) active
```

The systemd timer then owns WAL monitoring exclusively. **Retention stays active.**
Until this step is done, both monitors run — which is safe (they agree on the
limits) but can produce duplicate alerts.

## Notes

- `Persistent=false`: a missed run is not replayed; a stale check is not useful,
  and the next 5-minute tick re-measures everything.
- The Hermes-side monitor (`danbo-wal-guard.py`) and this watchdog implement the
  same classification and the same thresholds, so they cannot disagree about
  `healthy_retained` / `not_draining` / `stalled` / `unknown_metrics`.
- To remove the timer later: `sudo systemctl disable --now danbo-storage-watch.timer`.
