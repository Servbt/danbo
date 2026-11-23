# SQLite WAL-reset bug — patch status and upgrade plan

Investigated 16 November 2026. **Status: the running SQLite is UNPATCHED.**
Do not treat the version string as evidence of a backported fix.

## What is running

| Fact | Value |
|---|---|
| Python | 3.12.3 (`/usr/bin/python3`) |
| Loaded library | `/usr/lib/x86_64-linux-gnu/libsqlite3.so.0.8.6` (confirmed via `/proc/<pid>/maps`) |
| `sqlite3.sqlite_version` | **3.45.1** |
| Package | `libsqlite3-0 3.45.1-1ubuntu2.8` (also `sqlite3 3.45.1-1ubuntu2.8`) |
| OS | Ubuntu 24.04.5 LTS (Noble) |
| Available candidate | `3.45.1-1ubuntu2.9` (noble-updates) |

## The bug

Per the official SQLite documentation (`https://www.sqlite.org/wal.html#the_wal_reset_bug`,
section 11, last updated 2026-08-25):

- Present in **all versions from 3.7.0 (2010-07-21) through 3.51.2 (2026-01-09)**.
- **Fixed in 3.51.3 (2026-03-13)** and later.
- **Backports exist only for 3.44.6 and 3.50.7.**
- Requires two or more connections on the same WAL database in separate threads
  or processes, writing or checkpointing at the same instant. A data race with
  tight timing; the SQLite developers could not reproduce it organically.
- Consequence if triggered: part of a transaction never reaches the database,
  and the database file goes corrupt.

## Why 3.45.1 is unpatched

3.45.1 falls inside the affected range and is **not** one of the two backported
releases (3.44.6 / 3.50.7). The Ubuntu package revision does not add the fix:

- `changelog.Debian.gz` for the installed `1ubuntu2.8` lists only CVE patches:
  CVE-2026-39113 (sqlar overflow), CVE-2026-50812/50813 (session extension),
  CVE-2026-11822/11824 (FTS5), CVE-2025-7709 (FTS5), CVE-2025-6965, CVE-2025-29087/3277.
  **No WAL-reset entry, and no mention of check-in `863c171b76cd36e0`.**
- The available candidate `1ubuntu2.9` fixes only a segfault in
  `sqlite3MatchEName()` (LP: #2087772). Also no WAL-reset fix.

So an ordinary `apt upgrade` will **not** remediate this. The version string
would still read 3.45.1 either way.

## Relevance to Danbo

Danbo matches the vulnerable pattern: the app holds long-lived read connections
while `crawl.py` / `topup.py` write, and the storage guard now issues checkpoints.
That is precisely "two or more connections writing or checkpointing at the same
instant."

Mitigations already in place, which reduce but do not eliminate the window:

- The ingestion guard's checkpoint call is the **NOOP** mode (observation only),
  so it does not itself race with a writer.
- `db()` gives each HTTP request its own native-autocommit connection, closed
  after the request (verified by the 14 regressions).
- The crawler is currently **paused**, so concurrent write+checkpoint traffic
  only comes from the app itself.

## Supported upgrade options

Ranked by risk. **None of these is performed in this task.**

### Option A — Ubuntu backport, if Canonical ships it (preferred if available)

Canonical has not published a WAL-reset fix as of 16 Nov 2026. Monitor:

```bash
apt-get changelog libsqlite3-0 | grep -i "wal.reset\|863c171b"
apt-cache policy libsqlite3-0
```

If a future revision adds it, the supported path is:

```bash
sudo apt-get update
sudo apt-get install --only-upgrade libsqlite3-0
sudo systemctl restart <services linked against libsqlite3>
# then verify in the new process:
python3 -c "import sqlite3;print(sqlite3.sqlite_version)"
```

Note: upgrading the shared library requires restarting every process that has
it mapped (including the HERMES gateway and the Danbo app) before the fix is
active. That is an availability event and needs owner scheduling.

### Option B — upgrade to a release that contains the fix

Ubuntu 26.04 or any distribution shipping SQLite ≥ 3.51.3 (or 3.50.7 / 3.44.6).
This is a supported, distribution-level change but is an **OS upgrade**, which
this task explicitly forbids. Recommend scheduling separately.

### Option C — application-local SQLite build (no OS change)

Build a patched SQLite and point only these processes at it, leaving the system
library untouched:

```bash
# as a normal user, in a scratch directory — no root required
curl -LO https://www.sqlite.org/2026/sqlite-autoconf-3510300.tar.gz
tar xzf sqlite-autoconf-3510300.tar.gz && cd sqlite-autoconf-3510300
./configure --prefix=/opt/sqlite-3513 && make -j"$(nproc)" && make install

# Python then loads it via:
export LD_LIBRARY_PATH=/opt/sqlite-3513/lib
python3 -c "import sqlite3;print(sqlite3.sqlite_version)"   # expect >= 3.51.3
```

This is the least invasive route that actually removes the bug, and it does not
touch the OS library. Caveats:

- Requires verifying the FTS5 external-content behaviour of the existing
  database against the new library (read-only checks first).
- File format is compatible; 3.51.3 can read a 3.45.1 WAL database.
- The version must stay pinned and patched; a floating build reintroduces risk.
- Installing under `/opt` needs administrator cooperation for a system-wide
  install, or can stay per-user for Danbo only.

## Recommendation

Do **not** rush. The SQLite developers describe occurrence as no more likely
than an SSD malfunction or cosmic ray. The immediate, zero-risk mitigations are
already in place (NOOP observation, per-request connections, crawler paused).
Before ingestion resumes, either:

1. wait for Canonical to backport (Option A), or
2. adopt Option C for the Danbo processes only, with a read-only compatibility
   check against the existing database.

Record whichever path the owner chooses here before crawling resumes.

See also: NOOP-CAPABILITY.md for the verified capability test and the patched-runtime plan.
