# Verified runtime capability: NOOP is NOT supported

Tested 16 November 2026 on the live runtime (SQLite 3.45.1, Ubuntu
`3.45.1-1ubuntu2.8`). Direct evidence, not inference:

- Upstream `src/pragma.c` at tag `version-3.45.1` parses only
  `passive|full|restart|truncate`, initialises `eMode = SQLITE_CHECKPOINT_PASSIVE`,
  and ignores an unrecognised mode string. `SQLITE_CHECKPOINT_NOOP` appears
  0 times in 3.45.1.
- Capability test (`~/.hermes/scripts/test-noop-support.py`): fresh temp DB, WAL,
  `wal_autocheckpoint=0`, writer held open, no blocking readers, 3,500+ genuinely
  uncheckpointed frames.
  - `wal_checkpoint(NOOP)` -> `(0, 3517, 3517)` — checkpointed everything.
  - `wal_checkpoint(TOTALLYBOGUS)` -> `(0, 3515, 3515)` — identical.
  - `wal_checkpoint(PASSIVE)` -> `(0, 3515, 3515)` — identical.

  The mode string is ignored; all three perform checkpoint work.
- A read-only URI connection cannot read the counters either: PASSIVE raises
  `disk I/O error` and leaves the WAL unchanged.

**Consequence:** there is no read-only way to read checkpoint counters on this
runtime. The checkpoint observation path is **disabled**. `measurement_ok` is
false, counters are `null`, classification is `unknown_metrics`, and no
checkpoint pragma is ever executed. The pause flag and free-space enforcement
continue to work and do not depend on counters. There is no silent fallback to
PASSIVE.

## Patched runtime plan (no OS upgrade, no library replacement)

Upgrade to a SQLite that defines `SQLITE_CHECKPOINT_NOOP` (>= 3.51.0) and also
carries the WAL-reset fix (>= 3.51.3). Options, least invasive first:

1. **Canonical backport.** Monitor with
   `apt-get changelog libsqlite3-0 | grep -i "wal.reset|863c171b"`.
   Not available as of 16 Nov 2026 for `.8` or `.9`.
2. **Application-local build (recommended for Danbo only).** Build 3.51.3 into
   `/opt/sqlite-3513`, then run the Danbo processes with
   `LD_LIBRARY_PATH=/opt/sqlite-3513/lib`. The system library is untouched.
   Verify with the capability test, then set `WAL_OBSERVATION_SUPPORTED = True`
   in `storageguard.py` and in the monitor. Caveat: requires a read-only
   compatibility check of the existing 13 GB database (FTS5 external content)
   against the new library first.
3. **Distribution upgrade** to one shipping >= 3.51.3. Out of scope here.

**Re-enabling observation is a deliberate two-step change**, not automatic: flip
`WAL_OBSERVATION_SUPPORTED` and re-run `test-noop-support.py`. Until that test
reports `NOOP SUPPORTED: True`, the guard stays in the unavailable-metrics state.
