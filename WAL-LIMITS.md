# Danbo storage limits — reconciled and tested

Last revised 16 November 2026. This version reflects a **verified capability
finding** (see `NOOP-CAPABILITY.md`) and replaces sample-count stall detection
with an elapsed-time requirement.

Why this matters: the 13 November outage happened when `danbooru.db-wal` reached
**57 GiB** against a 6.1 GiB database with 2.6 GiB free. Nothing was watching the
WAL, so the crawl died with `database or disk is full` and stayed dead two days.

## Checkpoint observation is DISABLED on this runtime

`PRAGMA wal_checkpoint(NOOP)` does **not** exist in SQLite 3.45.1. Upstream
`src/pragma.c` at tag `version-3.45.1` parses only `passive|full|restart|truncate`,
initialises `eMode = SQLITE_CHECKPOINT_PASSIVE`, and silently ignores an
unrecognised string. Measured on the live runtime with 3,500+ genuinely
uncheckpointed frames:

| Call | Result | Meaning |
|---|---|---|
| `wal_checkpoint(NOOP)` | `(0, 3517, 3517)` | checkpointed everything |
| `wal_checkpoint(TOTALLYBOGUS)` | `(0, 3515, 3515)` | identical |
| `wal_checkpoint(PASSIVE)` | `(0, 3515, 3515)` | identical |

The mode string is ignored; all three perform checkpoint work. A read-only URI
connection cannot read the counters either (`disk I/O error`). There is therefore
**no read-only way** to read checkpoint counters here, and the guard does not
call any checkpoint pragma.

Consequences, stated plainly:

- `measurement_ok` is `false`; `pending_frames`, `log_frames`, `checkpointed` and
  `retained_only` are `null` — **unavailable**, never healthy, never a fake `0`.
- Classification on this runtime is always `unknown_metrics`.
- **WAL-specific stall detection is not active.** The guard cannot see a blocked
  checkpoint. That is a real gap, not a silent pass.
- Free-space enforcement and the pause flag still work; they do not need counters.
- There is **no silent fallback to PASSIVE**. Unsupported means off.

Re-enable only on a runtime verified to support NOOP (SQLite >= 3.51.3), by
flipping `WAL_OBSERVATION_SUPPORTED` after `test-noop-support.py` reports
`NOOP SUPPORTED: True`.

## Stall detection requires real elapsed time

A stall is declared only when `checkpointed` has not advanced for
**`STALL_MINUTES = 30` minutes of real elapsed time** with a backlog present.
Sample counts are insufficient: the ingestion guard runs before every batch and
can sample seconds apart, so "two samples" would trip almost immediately.

Handled explicitly:

- **Progress** — any advance of `checkpointed` resets the clock → `not_draining`.
- **Reset/reuse** — if `log_frames` was higher in an earlier sample than now, the
  WAL was rewound and reused → `healthy_retained`.
- **Unavailable** — counters `None` → `unknown_metrics`, never healthy.
- **Elapsed < 30 min** — `not_draining`, even if many samples agree.

Tests prove: two samples seconds apart do not stall; six samples across 10
minutes do not stall; 40 minutes of sustained blockage does stall; a recent
advance overrides a stale old sample; a WAL reset reads as healthy.

## Two tiers — warning vs enforcement

| Signal | Warning (monitor only) | Enforcement (refuses writes) |
|---|---|---|
| Free disk space (Danbo) | < 15 GiB | < 8 GiB |
| Pending WAL frames | >= 5,000 | >= 20,000 |
| `checkpointed` frozen | — | 30 min elapsed = stalled |
| Total disk free (HERMES) | < 5 GiB | < 2 GiB |

Rows mentioning pending frames are **inactive on this runtime** because counters
are unreadable; they take effect after a runtime upgrade.

Warnings produce a log line and a notified change of level only. Only
enforcement writes `CRAWL-PAUSED-BY-STORAGE`, honoured inside `crawl.upsert`
before any transaction opens.

The permanently-unavailable counters are treated as a **known limitation** rather
than an incident, so they are reported once and do not re-alert every interval.

## Why these numbers

- **8 GiB enforcement floor.** A checkpoint must write frames back into the main
  database. At the outage there was 2.6 GiB free with a 57 GiB WAL and nowhere to
  drain. The floor sits above the HERMES 2 GiB critical line so the two never
  conflict.
- **20,000 pending frames ≈ 80 MB** at 4 KiB pages — far below the 57 GiB failure
  point. Inactive until counters are readable.
- **30 minutes** excludes a single slow checkpoint and still precedes the 8 GiB
  floor at realistic write rates.
- **Batch size and growth between checks.** `crawl.upsert` commits one batch at a
  time, bounded by the API page size (<=1,000 posts). The 8 GiB floor absorbs the
  worst-case growth in a monitoring interval with wide margin; at ~370 posts/s
  observed during the earlier crawl, a 5-minute gap could not approach it.
- **No full-database integrity scans** in routine monitoring. `quick_check(N)`
  caps the number of *errors reported*, not pages scanned, so it does not make a
  full check cheap — a 13 GB `quick_check` takes minutes and looks like a hang.

## Enforcement inside the ingestion path

`danbo/storageguard.py` is imported by `crawl.py`; `topup.py` writes through
`crawl.upsert`, so both entrypoints are covered, including direct
`python3 crawl.py crawl` and `python3 topup.py`. The check runs **before**
`BEGIN IMMEDIATE`, so a refusal leaves no transaction open, no partial batch, and
the crawl stays resumable.

`start.sh` additionally refuses to launch the crawler when the flag exists — a
second line of defence, not the primary one. SIGTERM targets only
`crawl.py crawl` and `topup.py` patterns.

## Monitoring

- **Active now:** Hermes cron `storage-guard` (`bc31fe428766`), every 15 min,
  running `storage-all.sh` → free-space check + `danbo-wal-guard.py`. No model
  calls. Silent unless the level changes.
- **Prepared, NOT installed:** independent systemd service + 5-minute timer so
  monitoring survives a Hermes outage. See `SYSTEMD-INSTALL-PENDING.md`.
  Requires administrator access.
- **Retention:** `hermes-retention` (`7c651dab68a6`) daily at 3am, unchanged.

## Tested (54 tests, actual runtime)

- `test_crawl_upsert.py` + `test_search_lifecycle.py` — 14 original regressions.
- `test_storage_guard.py` — 10 ingestion-guard tests.
- `test_wal_semantics.py` — 13 observation/classification tests.
- `test_noop_and_elapsed.py` — 17 tests: NOOP gating (never issues a checkpoint,
  reports unavailable not zero, free-space and pause flag still enforced) and
  elapsed-time stalls.
- `test-noop-support.py` — capability test; exits 2 on this runtime.

## State files

- `~/.hermes/state/danbo-wal-status.json` — current db/wal/free, level, reason,
  `measurement_ok`, `classification`
- `~/.hermes/state/danbo-wal-state` — last level
- `~/.hermes/state/danbo-wal-history.json` — recent samples for elapsed tracking

## Not enforced / open

- WAL checkpoint metrics and WAL stall detection — disabled pending a patched
  runtime (needs SQLite >= 3.51.0 for NOOP, >= 3.51.3 for the WAL-reset fix).
- Systemd timer installation — **pending administrator action**.
- The guard cannot resolve a stalled checkpoint even when counters are
  available; draining may require the app idle or restarted, which is the
  owner's decision.
- Resuming the crawler remains paused by the owner's instruction.

## Never do

Do not delete, truncate, move or VACUUM `.db`, `-wal` or `-shm` files, and do not
checkpoint or copy a database without checking free space and active readers
first.

## What "refuses writes below 2 GiB" actually means

**HERMES conversation persistence is never gated by storage policy.**

- `storage-monitor.sh` computes `critical` below 2 GiB. That produces an
  **alert** (exit 2, recorded in `~/.hermes/state/storage-status.json`).
- No code path inspects that level to block a write to `~/.hermes/state.db`.
  `storageguard.py` is imported only by Danbo ingestion (`crawl.py`, and
  `topup.py` through `crawl.upsert`); nothing else imports it.
- Verified empirically: with the monitor forced to `critical`, a conversation row
  still wrote successfully to a `state.db`-shaped database.
- `hermes-retention.sh` never touches `state.db`, `config.yaml`, `skills/` or
  `cron/`.

**What is actually refused at low space** is *Danbo ingestion*: `crawl.upsert`
raises `StorageGuardError` before opening a transaction when free space is below
`MIN_FREE_GIB = 8 GiB`, and `start.sh` refuses to launch the crawler while the
pause flag exists.

Ordering: 15 GiB → warn the owner; 8 GiB → stop Danbo ingestion; 2 GiB → HERMES
alerts while conversation saving continues. The 2 GiB line is a *reserve for
HERMES to keep working*, not a switch that turns it off.
