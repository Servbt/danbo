#!/usr/bin/env python3
"""Guarded one-batch trial crawl — administrator handoff.

WHAT THIS DOES
  Fetches up to 200 Danbooru posts with ids immediately above the highest id
  already in the local index, writes them in ONE transaction, then checks whether
  a newly committed post can be found through the site's own search function.

  It then restores the pause flag so scheduled ingestion stays disabled.

WHO RUNS IT
  The `hermes` account, once, from /srv/hermes-workspace/danbo.

WHY IT NEEDS THAT ACCOUNT
  The canonical pause flag lives at
      /var/lib/danbo-storage-watch/CRAWL-PAUSED-BY-STORAGE
  which is read-only for non-privileged processes. The storage guard checks that
  flag FIRST, so it must be lifted for the duration of the write and restored
  afterwards. This script refuses to run if it cannot do both.

SAFETY PROPERTIES
  * Refuses unless SQLite 3.54.1 is the loaded library (a NOOP-capable build).
  * Runs the storage preflight BEFORE opening any write transaction.
  * One batch, one transaction. Band progress is left INCOMPLETE by design.
  * Restores the pause on success, on refusal, on exception and on SIGTERM/SIGINT.
  * Never overwrites a newer watchdog reason: if the flag changed while the trial
    was running, the newer text is kept.
  * Refusal exits NONZERO (3), so a caller cannot mistake it for success.
  * Commit result and search result are reported separately, so a failed search
    check can never be read as a failed write.

DRY RUN
  --dry-run stops after the preflight and pause check, without writing. Use it to
  confirm permissions before the real run.
"""
import argparse
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

APP_DIR = "/srv/hermes-workspace/danbo"
sys.path.insert(0, APP_DIR)

DB = os.path.join(APP_DIR, "danbooru.db")
WATCHDOG_FLAG = "/var/lib/danbo-storage-watch/CRAWL-PAUSED-BY-STORAGE"
LOG = os.path.join(APP_DIR, "logs", "trial.log")
TRIAL_MAX = 200
EXPECTED_SQLITE = "3.54.1"

# exit codes
EX_OK = 0
EX_REFUSED = 3
EX_ERROR = 4
EX_RESTORE_FAILED = 5

_original_text = None
_cleared = False


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} TRIAL {msg}"
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def read_flag():
    try:
        with open(WATCHDOG_FLAG, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return None


def clear_flag():
    """Remove the pause so ingestion may run. Returns (ok, error)."""
    global _cleared
    try:
        os.remove(WATCHDOG_FLAG)
        _cleared = True
        return True, None
    except FileNotFoundError:
        return False, "pause flag not found (expected it to be present)"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def restore_flag(reason):
    """Put the pause back WITHOUT clobbering a newer watchdog reason.

    Atomic by construction: the flag is created with O_CREAT|O_EXCL, which fails
    if anything already exists at the path. That single syscall both tests for
    absence and creates the flag, so a watchdog reason raised microseconds earlier
    can never be overwritten by a check-then-write race.
    """
    d = os.path.dirname(WATCHDOG_FLAG)
    if d and not os.path.isdir(d):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception as e:
            log(f"RESTORE FAILED ({reason}): cannot create {d}: {e}")
            return False, f"mkdir: {e}"

    text = (_original_text
            or "trial crawl finished; ingestion paused again") + "\n"
    try:
        fd = os.open(WATCHDOG_FLAG, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        existing = read_flag() or ""
        log(f"pause left as-is ({reason}); current reason: {existing[:90]}")
        return True, "already present"
    except Exception as e:
        log(f"RESTORE FAILED ({reason}): {type(e).__name__}: {e}")
        return False, f"{type(e).__name__}: {e}"

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"pause restored ({reason})")
        return True, "created"
    except Exception as e:
        log(f"RESTORE FAILED ({reason}) while writing: {type(e).__name__}: {e}")
        return False, f"write: {type(e).__name__}: {e}"


def _storage_only_reason(SG, con, db):
    """Storage refusal reason IGNORING the pause flag.

    The real guard checks pause flags first and returns immediately, which would
    hide any storage problem behind an intentional pause. This evaluates only the
    storage half so the dry run can report the two independently.
    """
    free = None
    try:
        free = SG.free_gib(db)
    except Exception:
        pass
    if free is not None and free < SG.MIN_FREE_GIB:
        return (f"free space {free:.2f} GiB below the {SG.MIN_FREE_GIB} GiB "
                "ingestion floor")
    if getattr(SG, "WAL_OBSERVATION_SUPPORTED", False):
        obs = SG.observe_with_space_guard(con)
        if obs.get("ok"):
            pending = obs.get("pending_frames")
            if pending is not None and pending > SG.MAX_PENDING_FRAMES:
                return (f"{pending} frames pending checkpoint, above the "
                        f"{SG.MAX_PENDING_FRAMES} frame limit")
        else:
            # an unreadable measurement is not a pass; say so rather than guess
            return ("WAL counters unreadable: "
                    + str(obs.get("measurement_error") or "unknown"))
    return None


def _dir_writable(path):
    """Can this directory be written to? Checked with access(), not a test file.

    The dry run must not create anything, so no probe file is written. access()
    answers the permission question without side effects; on a read-only mount it
    reports failure correctly.
    """
    if not path:
        return True, None
    if not os.path.isdir(path):
        return False, f"{path} is not a directory"
    if not os.access(path, os.W_OK):
        return False, f"{path} is not writable by uid {os.geteuid()}"
    return True, None


def _sig(signum, _frame):
    log(f"received signal {signum}; aborting")
    ok = True
    if _cleared:
        ok, how = restore_flag(f"signal {signum}")
        log(f"PAUSE {'restored' if ok else 'RESTORE FAILED'}: {how}")
    sys.exit(EX_ERROR if ok else EX_RESTORE_FAILED)


signal.signal(signal.SIGTERM, _sig)
signal.signal(signal.SIGINT, _sig)


def fetch_above(lo, want):
    """Fetch ONE window: ids lo .. lo+want-1, newest-first order from the API.

    A single request over exactly [lo, lo+want-1]. Fewer than `want` posts is a
    valid result (the id range is sparse), not an error -- so there is no
    widening, no second request and no retry loop.
    """
    import crawl as C
    hi = lo + want - 1
    batch = C.fetch_range(lo - 1, hi)
    posts = [p for p in batch if p.get("id") and lo <= p["id"] <= hi]
    posts.sort(key=lambda p: p["id"])
    if os.environ.get("TEST_SPARSE"):      # test hook: simulate a thin window
        posts = posts[:int(os.environ["TEST_SPARSE"])]
    return posts


def main():
    global _original_text
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB, help="database to write to")
    ap.add_argument("--dry-run", action="store_true",
                    help="check version, pause and preflight; write nothing")
    ap.add_argument("--no-flag", action="store_true",
                    help="(testing only) skip clearing/restoring the real pause")
    args = ap.parse_args()

    t0 = time.time()
    log(f"start db={args.db} dry_run={args.dry_run} no_flag={args.no_flag}")

    # ---- 1. the loaded library must be the NOOP-capable build --------------
    if sqlite3.sqlite_version != EXPECTED_SQLITE:
        log(f"REFUSED: sqlite {sqlite3.sqlite_version} != {EXPECTED_SQLITE}. "
            "Run with LD_LIBRARY_PATH set to the app-local runtime.")
        return EX_REFUSED
    log(f"sqlite {sqlite3.sqlite_version} confirmed")

    import storageguard as SG

    con = sqlite3.connect(args.db, timeout=60, isolation_level=None)

    # ---- 2. pause handling ------------------------------------------------
    # The dry run never touches the flag. An intentional pause is EXPECTED here,
    # not a refusal -- so the two questions are answered separately:
    #   (a) is the pause present and readable?   -> expected, informational
    #   (b) is the flag directory writable?      -> checked without writing
    #   (c) does the storage guard pass on its own merits? -> checked directly,
    #       with the pause flag excluded, so a pause cannot masquerade as a
    #       storage failure and vice versa.
    pause_state = "not checked"
    if args.no_flag:
        log("pause handling skipped (--no-flag)")
        pause_state = "skipped"
    else:
        _original_text = read_flag()
        if _original_text is None:
            log("REFUSED: canonical pause flag not readable; cannot honour the "
                "pause contract")
            return EX_REFUSED
        log(f"pause present (expected): {_original_text[:90]}")
        pause_state = "present"
        if not args.dry_run:
            ok, err = clear_flag()
            if not ok:
                log(f"REFUSED: cannot clear pause: {err}")
                return EX_REFUSED
            pause_state = "cleared"
            log("pause cleared for the write")

    try:
        # ---- 3. storage readiness, independent of the pause flag ---------
        st = SG.wal_status(con, args.db)
        log("storage check: "
            f"free_gib={st.get('free_gib')} "
            f"pending_frames={st.get('pending_frames')} "
            f"measurement_ok={st.get('measurement_ok')} "
            f"journal_mode={st.get('journal_mode')}")
        storage_reason = _storage_only_reason(SG, con, args.db)

        if args.dry_run:
            if not args.no_flag:
                writable, werr = _dir_writable(os.path.dirname(WATCHDOG_FLAG))
                if not writable:
                    log(f"REFUSED: cannot clear pause later: {werr}")
                    return EX_REFUSED
                log("flag directory writable: confirmed (flag untouched)")
            if storage_reason:
                log(f"REFUSED at storage check: {storage_reason}")
                return EX_REFUSED
            log("dry run PASS: sqlite ok, pause present as expected, "
                "flag untouched, storage ready. Nothing written.")
            return EX_OK

        # live run: the REAL guard, unmodified, before any transaction
        reason = SG.refuse_reason(con, args.db)
        if reason:
            log(f"REFUSED by storage preflight: {reason}")
            if not args.no_flag:
                restore_flag("preflight refusal")
            return EX_REFUSED
        log("preflight PASS (real guard)")

        # ---- 4. one batch above the local maximum ------------------------
        hi_local = con.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
        lo = hi_local + 1
        log(f"local max id {hi_local}; window starts {lo}")

        before = con.execute("SELECT count(*) FROM posts").fetchone()[0]
        if os.environ.get("TEST_SLOW"):
            time.sleep(8)          # test hook: widen the interruption window
        posts = fetch_above(lo, TRIAL_MAX)
        if not posts:
            log(f"no posts in window {lo}..{lo + TRIAL_MAX - 1}; "
                "fewer than 200 is a valid result, nothing to write")
            restored, how = (True, "skipped") if args.no_flag else restore_flag("empty window")
            log(f"PAUSE {'restored' if restored else 'RESTORE FAILED'}: {how}")
            return EX_OK if restored else EX_RESTORE_FAILED
        log(f"fetched {len(posts)} posts: ids "
            f"{posts[0]['id']}..{posts[-1]['id']} "
            f"(window {lo}..{lo + TRIAL_MAX - 1})")

        # re-check right before the write, as crawl.upsert does
        reason = SG.refuse_reason(con, args.db)
        if reason:
            log(f"REFUSED at write time: {reason}")
            if not args.no_flag:
                restore_flag("preflight refusal at write")
            return EX_REFUSED

        # ---- 5. COMMIT (reported on its own) -----------------------------
        import crawl as C
        commit_ok, commit_err = False, None
        try:
            C.upsert(con, posts)
            after = con.execute("SELECT count(*) FROM posts").fetchone()[0]
            commit_ok = True
            log(f"COMMIT ok: table {before} -> {after} (+{after - before} rows)")
        except Exception as e:
            after = con.execute("SELECT count(*) FROM posts").fetchone()[0]
            commit_err = f"{type(e).__name__}: {e}"
            log(f"COMMIT FAILED: {commit_err}")

        # ---- 6. SEARCH (reported separately, never merged with the commit)
        # ID-descending: a popular tag such as 1girl matches millions of rows, so
        # a newest-first page would bury a just-inserted post below page 0 even
        # though it is indexed correctly. Ranking by id puts it on top by
        # construction, so the check measures indexing rather than tag popularity.
        target = posts[-1]["id"]
        search_ok, search_detail = False, "skipped (commit failed)"
        if commit_ok:
            try:
                import search as S
                if os.environ.get("TEST_BREAK_SEARCH"):
                    raise RuntimeError("simulated search failure (test hook)")
                row = con.execute("SELECT tags FROM posts WHERE id=?",
                                  (target,)).fetchone()
                tag = (row[0].split()[0] if row and row[0] else "")
                if not tag:
                    search_detail = "post has no tags; cannot search"
                else:
                    res = S.search(con, tag, sort="id", page=0, limit=200)
                    rows, ms, strat = (res if isinstance(res, tuple)
                                       else (res, 0, "?"))
                    ids = [r[0] if isinstance(r, (list, tuple)) else r
                           for r in rows]
                    found = target in ids
                    search_ok = found
                    search_detail = (f"query={tag!r} sort=id strat={strat} "
                                     f"returned={len(ids)} in {ms:.0f}ms "
                                     f"first_id={ids[0] if ids else None} "
                                     f"contains_post={found}")
            except Exception as e:
                search_detail = f"{type(e).__name__}: {e}"
        log(f"SEARCH {'ok' if search_ok else 'FAILED'}: {search_detail}")

        # ---- 7. restore the pause; a failure here is a nonzero exit ------
        restored, how = (True, "skipped") if args.no_flag else restore_flag("trial end")
        log(f"PAUSE {'restored' if restored else 'RESTORE FAILED'}: {how}")

        log(f"SUMMARY commit={'ok' if commit_ok else 'failed'} "
            f"search={'ok' if search_ok else 'failed'} "
            f"pause={'restored' if restored else 'RESTORE FAILED'} "
            f"in {time.time() - t0:.1f}s")

        # commit success is reported on its own; a failed restore is fatal even
        # when the rows are already committed, because ingestion must not stay
        # unpaused.
        if not restored:
            return EX_RESTORE_FAILED
        if commit_ok:
            return EX_OK
        return EX_ERROR

    except Exception:
        import traceback
        log("EXCEPTION:\n" + traceback.format_exc())
        return EX_ERROR
    finally:
        # Safety net only. The main path restores and reports explicitly; this
        # catches the exception path so a crash cannot leave ingestion unpaused.
        # restore_flag is O_EXCL-based, so if the flag already exists this is a
        # no-op that cannot overwrite a newer watchdog reason.
        if not args.no_flag and not args.dry_run and _cleared:
            try:
                if not os.path.exists(WATCHDOG_FLAG):
                    restore_flag("finally safety net")
            except Exception:
                pass
        try:
            con.close()
        except Exception:
            pass


if __name__ == "__main__":
    code = main()
    if code:
        log(f"exit {code}")
    sys.exit(code)
