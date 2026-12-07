#!/usr/bin/env python3
"""Guarded single-batch trial crawl: up to 200 posts immediately above the highest
indexed id.

Order of operations, per the owner's approval:
  1. verify SQLite 3.54.1 is actually loaded (not just configured)
  2. verify the pause flags, then set an in-process trial marker
  3. run the storage preflight BEFORE any write transaction opens
  4. fetch one batch, insert, commit
  5. restore the pause flag -- on success, on refusal, and on any exception

The band is left marked incomplete deliberately: this is a trial, not progress.
"""
import json
import os
import signal
import sqlite3
import sys
import time
import traceback
import urllib.parse
import urllib.request

sys.path.insert(0, "/srv/hermes-workspace/danbo")
os.chdir("/srv/hermes-workspace/danbo")

import storageguard as SG          # noqa: E402
import crawl as C                  # noqa: E402

DB = "/srv/hermes-workspace/danbo/danbooru.db"
PAUSE = "/var/lib/danbo-storage-watch/CRAWL-PAUSED-BY-STORAGE"
RUNTIME_PAUSE = os.path.join(C.os.path.dirname(os.path.abspath(__file__)),
                             "CRAWL-PAUSED-BY-STORAGE")
LOG = "/srv/hermes-workspace/danbo/logs/app.log"
TRIAL_MAX = 200

# The pause text is preserved verbatim so the flag is restored exactly.
_original_flag_text = None


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} TRIAL {msg}"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def flag_texts():
    """Current contents of every authoritative pause flag."""
    out = {}
    for p in (PAUSE, RUNTIME_PAUSE):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                out[p] = f.read().strip()
        except Exception:
            pass
    return out


def restore_pause(reason):
    """Recreate the pause flag. Idempotent, and safe after a crash."""
    global _original_flag_text
    text = _original_flag_text or (
        "danbo-storage-watch: trial crawl finished; ingestion paused again")
    for p in (PAUSE, RUNTIME_PAUSE):
        try:
            d = os.path.dirname(p)
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            log(f"pause restored at {p} ({reason})")
        except Exception as e:
            log(f"FAILED to restore pause at {p}: {e}")


def _on_signal(signum, _frame):
    restore_pause(f"signal {signum}")
    sys.exit(1)


signal.signal(signal.SIGTERM, _on_signal)
signal.signal(signal.SIGINT, _on_signal)


def main():
    global _original_flag_text

    t_start = time.time()
    log("start")

    # ---- 1. SQLite version must really be 3.54.1 -------------------------
    if sqlite3.sqlite_version != "3.54.1":
        log(f"REFUSED: sqlite {sqlite3.sqlite_version}, expected 3.54.1")
        return 2
    log(f"sqlite {sqlite3.sqlite_version} confirmed")

    con = sqlite3.connect(DB, timeout=60, isolation_level=None)

    # ---- 2. capture then clear the pause --------------------------------
    _original_flag_text = flag_texts().get(PAUSE)
    if not _original_flag_text:
        log("REFUSED: no pause flag found; refusing to run outside the paused state")
        return 2
    log(f"pause flag captured: {_original_flag_text[:90]}")
    for p in (PAUSE, RUNTIME_PAUSE):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"REFUSED: cannot clear pause at {p}: {e}")
            restore_pause("clear failed")
            return 2

    try:
        # ---- 3. preflight BEFORE any write transaction ------------------
        reason = SG.refuse_reason(con, DB)
        if reason:
            log(f"REFUSED by storage preflight: {reason}")
            restore_pause("preflight refusal")
            return 3
        st = SG.wal_status(con, DB)
        log("preflight PASS "
            f"free_gib={st.get('free_gib')} "
            f"pending_frames={st.get('pending_frames')} "
            f"wal_bytes={st.get('wal_bytes')} "
            f"measurement_ok={st.get('measurement_ok')}")

        # ---- 4. one batch, immediately above the highest indexed id -----
        hi_local = con.execute("SELECT max(id) FROM posts").fetchone()[0]
        lo = hi_local + 1
        log(f"local max id {hi_local}; trial window {lo}..{lo + TRIAL_MAX - 1}")

        before = con.execute("SELECT count(*) FROM posts").fetchone()[0]
        cover_before = con.execute(
            "SELECT fetched,last_id,complete FROM coverage WHERE band_lo=?",
            (12550001,)).fetchone()

        # fetch_range takes (lo, hi] and asks for LIMIT rows newest-first.
        batch = C.fetch_range(lo - 1, lo + TRIAL_MAX + 200)
        batch = [p for p in batch if p.get("id") and lo <= p["id"] < lo + TRIAL_MAX]
        log(f"fetched {len(batch)} posts in window"
            + (f" ids {min(p['id'] for p in batch)}..{max(p['id'] for p in batch)}"
               if batch else " (none)"))

        if not batch:
            log("no posts above the local max id; nothing to insert")
            restore_pause("trial end: empty")
            return 0

        # guard re-check immediately before the write, as the crawler does
        reason = SG.refuse_reason(con, DB)
        if reason:
            log(f"REFUSED at write time: {reason}")
            restore_pause("preflight refusal at write")
            return 3

        inserted = C.upsert(con, batch)
        after = con.execute("SELECT count(*) FROM posts").fetchone()[0]
        new_rows = after - before
        log(f"committed: upsert returned {inserted}, table grew by {new_rows} "
            f"({before} -> {after})")

        # ---- 5. is a newly added post searchable? ----------------------
        sample_id = max(p["id"] for p in batch)
        hit = con.execute(
            "SELECT 1 FROM posts_fts WHERE posts_fts MATCH ? LIMIT 1",
            (f"id:{sample_id}",)).fetchone()
        # posts_fts is tag-based, so also confirm the row itself is present and
        # that its tags are findable.
        row = con.execute("SELECT tags FROM posts WHERE id=?", (sample_id,)).fetchone()
        first_tag = (row[0].split()[0] if row and row[0] else "")
        tag_hit = con.execute(
            "SELECT 1 FROM posts_fts WHERE posts_fts MATCH ? AND rowid=? LIMIT 1",
            (f'"{first_tag}"', sample_id)).fetchone() if first_tag else None
        log(f"searchable check: post {sample_id} row_present={bool(row)} "
            f"first_tag={first_tag!r} fts_contains_row={bool(tag_hit)}")

        # ---- 6. leave the band incomplete ------------------------------
        cover_after = con.execute(
            "SELECT fetched,last_id,complete FROM coverage WHERE band_lo=?",
            (12550001,)).fetchone()
        log(f"coverage band 12550001 before={cover_before} after={cover_after} "
            "(left incomplete by design)")

        log(f"done in {time.time() - t_start:.1f}s")
        return 0

    except Exception:
        log("EXCEPTION during trial:\n" + traceback.format_exc())
        return 4
    finally:
        restore_pause("trial end")
        try:
            con.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
