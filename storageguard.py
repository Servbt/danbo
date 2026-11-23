"""Danbo WAL observation and ingestion protection.

CAPABILITY FINDING (verified 16 Nov 2026 on the live runtime, SQLite 3.45.1):

    PRAGMA wal_checkpoint(NOOP) is NOT supported on this runtime.

Direct evidence:
  * Upstream SQLite 3.45.1 `src/pragma.c` parses only
    passive|full|restart|truncate, initialises `eMode = SQLITE_CHECKPOINT_PASSIVE`
    and silently ignores an unrecognised mode string. `SQLITE_CHECKPOINT_NOOP`
    does not exist in 3.45.1 (`grep -c` returns 0).
  * Capability test (fresh temp DB, WAL, autocheckpoint off, no blocking
    readers, 3,500+ genuinely uncheckpointed frames): NOOP returned
    (0, 3517, 3517) — every frame checkpointed. A bogus mode string
    ("TOTALLYBOGUS") returned the identical (0, 3515, 3515), as did PASSIVE.
    The mode string is ignored; all three perform checkpoint work.
  * A read-only URI connection cannot read counters either: PASSIVE raises
    "disk I/O error", and the WAL file was unchanged.

  This runtime therefore offers NO read-only way to read checkpoint counters.
  Because a monitor that silently performs checkpoint work would race with
  ingestion, the checkpoint observation path is DISABLED.

Behaviour with observation disabled:
  * `measurement_ok` is False and pending/log/checkpointed are None — reported
    as unavailable, never as healthy, never as zero.
  * The pause-flag refusal and the free-space floor still work and still stop
    ingestion; they do not need checkpoint counters.
  * There is no silent fallback to PASSIVE.

This module never deletes, truncates, moves or VACUUMs database files and never
issues a checkpoint (no PASSIVE/FULL/RESTART/TRUNCATE/NOOP).

Re-enable observation only on a runtime with SQLite >= 3.51.3, which defines
SQLITE_CHECKPOINT_NOOP — see danbo/SQLITE-WAL-BUG-STATUS.md.
"""
import os

# --- enforcement limits (hard stops for ingestion) -------------------------
MIN_FREE_GIB = 8.0
# Evaluated only when checkpoint counters are readable. On this runtime that
# rule is explicitly skipped rather than guessed.
MAX_PENDING_FRAMES = 20000
PAUSE_FLAG = "CRAWL-PAUSED-BY-STORAGE"
# Minimum elapsed time before an unchanged checkpoint position is called a
# stall. Count of samples is insufficient: the ingestion guard can sample
# before every batch, seconds apart.
STALL_MINUTES = 30

# Observation is enabled ONLY when the runtime provably supports a read-only
# checkpoint read. walcapability runs an isolated probe (temp database) and
# requires the PASSIVE positive control to differ from the NOOP probe; a mere
# successful call with two identical results is not evidence of support.
try:
    import walcapability as _walcap
    _CAP_OK, _CAP_DETAIL = _walcap.supported()
except Exception as _error:                      # never break import
    _CAP_OK, _CAP_DETAIL = False, f"capability probe unavailable: {_error}"

WAL_OBSERVATION_SUPPORTED = _CAP_OK
CAPABILITY_DETAIL = _CAP_DETAIL

_runtime_dir = os.path.dirname(os.path.abspath(__file__))


class StorageGuardError(RuntimeError):
    """Raised when ingestion must not proceed. Batch never started."""


def free_gib(path=None):
    st = os.statvfs(path or _runtime_dir)
    return (st.f_bavail * st.f_frsize) / (1024 ** 3)


def _sqlite_version():
    try:
        import sqlite3
        return sqlite3.sqlite_version
    except Exception:
        return "unknown"


def wal_bytes(db_path=None):
    """WAL file size on disk. Pure I/O; performs no checkpoint.

    `db_path` may be a database file path or a directory. Without it the
    module's own runtime directory is used.
    """
    if db_path:
        base = db_path
        if not base.endswith(".db"):
            base = os.path.join(base, "danbooru.db")
    else:
        base = os.path.join(_runtime_dir, "danbooru.db")
    wal = base + "-wal"
    try:
        return os.path.getsize(wal) if os.path.exists(wal) else 0
    except OSError:
        return None


def observe_checkpoint(con):
    """Checkpoint counters, iff the runtime supports a read-only read.

    When the capability probe passes, this uses wal_checkpoint(NOOP), which is
    genuinely read-only on that runtime. When it fails, it reports unavailable
    and never falls back to PASSIVE (which would perform checkpoint work).
    """
    if not WAL_OBSERVATION_SUPPORTED:
        return {
            "ok": False,
            "busy": None,
            "log_frames": None,
            "checkpointed": None,
            "pending_frames": None,
            "journal_mode": None,
            "error": (f"checkpoint counters unavailable: SQLite {_sqlite_version()} "
                      "has no read-only checkpoint mode; "
                      f"({CAPABILITY_DETAIL})"),
            "observation_supported": False,
        }

    result = {"ok": False, "busy": None, "log_frames": None,
              "checkpointed": None, "pending_frames": None,
              "journal_mode": None, "error": None,
              "observation_supported": True}
    try:
        mode = con.execute("PRAGMA journal_mode").fetchone()[0].lower()
    except Exception as error:
        result["error"] = f"journal_mode: {type(error).__name__}: {error}"
        return result
    result["journal_mode"] = mode
    if mode != "wal":
        result.update(ok=True, log_frames=0, checkpointed=0, pending_frames=0)
        return result
    try:
        row = con.execute("PRAGMA wal_checkpoint(NOOP)").fetchone()
    except Exception as error:
        result["error"] = f"NOOP: {type(error).__name__}: {error}"
        return result
    if not row or len(row) < 3:
        result["error"] = f"NOOP returned unexpected row: {row!r}"
        return result
    busy, log_frames, checkpointed = row[0], row[1], row[2]
    result.update(busy=busy, log_frames=log_frames, checkpointed=checkpointed)
    # Documented: -1 means there is no write-ahead log.
    if (log_frames is None or checkpointed is None
            or log_frames < 0 or checkpointed < 0):
        result["error"] = (f"counters unavailable (log={log_frames}, "
                           f"checkpointed={checkpointed})")
        return result
    result["ok"] = True
    result["pending_frames"] = max(0, log_frames - checkpointed)
    return result


def observe_with_space_guard(con):
    """Kept for API compatibility; observation is disabled on this runtime."""
    return observe_checkpoint(con)


def _pause_flag_paths():
    """All pause-flag locations that stop ingestion.

    Two producers can raise a pause:
      * the Hermes-side monitor writes inside the Danbo directory
      * the independent systemd watchdog writes inside its own state directory
        (so the sandbox never needs write access to the app tree)
    Either one is authoritative.
    """
    paths = [os.path.join(_runtime_dir, PAUSE_FLAG)]
    watchdog_flag = "/var/lib/danbo-storage-watch/" + PAUSE_FLAG
    if watchdog_flag not in paths:
        paths.append(watchdog_flag)
    return paths


def refuse_reason(con, db_path=None):
    """Reason to refuse ingestion, or None when safe. No counter dependence."""
    for flag in _pause_flag_paths():
        if not os.path.exists(flag):
            continue
        try:
            with open(flag, encoding="utf-8", errors="replace") as handle:
                detail = handle.read().strip()
        except Exception:
            detail = ""
        return f"pause flag present ({flag}): {detail or ''}".strip()

    free = None
    try:
        free = free_gib(db_path)
    except Exception:
        pass
    if free is not None and free < MIN_FREE_GIB:
        return (f"free space {free:.2f} GiB below the {MIN_FREE_GIB} GiB "
                f"ingestion floor")

    # The pending-frame limit applies ONLY when counters are readable. An
    # unavailable measurement must not be read as a pass or a failure.
    if WAL_OBSERVATION_SUPPORTED:
        obs = observe_with_space_guard(con)
        if obs.get("ok"):
            pending = obs.get("pending_frames")
            if pending is not None and pending > MAX_PENDING_FRAMES:
                return (f"{pending} frames pending checkpoint, above the "
                        f"{MAX_PENDING_FRAMES} frame limit")
    return None


def require_safe(con, db_path=None):
    """Raise StorageGuardError if ingestion must not proceed."""
    reason = refuse_reason(con, db_path)
    if reason:
        raise StorageGuardError(reason)
    return True


def wal_status(con, db_path=None):
    """Lightweight status for logging and tests (no filesystem writes)."""
    obs = observe_checkpoint(con)
    try:
        free = round(free_gib(db_path), 2)
        free_error = None
    except Exception as error:
        free, free_error = None, f"{type(error).__name__}: {error}"
    status = {
        "journal_mode": obs.get("journal_mode"),
        "wal_bytes": wal_bytes(db_path),
        "pending_frames": obs.get("pending_frames"),
        "log_frames": obs.get("log_frames"),
        "checkpointed": obs.get("checkpointed"),
        "measurement_ok": bool(obs.get("ok")),
        "measurement_error": obs.get("error"),
        "observation_supported": WAL_OBSERVATION_SUPPORTED,
        "capability_detail": CAPABILITY_DETAIL,
        "free_gib": free,
        # None (not False) when counters are unavailable, so it cannot be read
        # as "confirmed retained/healthy".
        "retained_only": (bool(wal_bytes(db_path)) if obs.get("ok") else None),
    }
    if obs.get("ok"):
        status["retained_only"] = bool(status["wal_bytes"]
                                       and obs.get("pending_frames") == 0)
    if free_error:
        status["free_error"] = free_error
    return status


def classify(history, status):
    """Classify checkpoint behaviour from a history of samples.

    `history` entries: {"ts": epoch_seconds, "checkpointed": int|None,
    "log_frames": int|None, "wal_bytes": int|None}. Newest last.

    Returns one of:
      unknown_metrics  counters unavailable (always, on this runtime)
      not_wal          database is not in WAL mode
      healthy_retained every frame checkpointed, or the WAL was reset/reused
      not_draining     backlog present but `checkpointed` is advancing
      stalled          `checkpointed` unchanged for >= STALL_MINUTES of REAL
                       ELAPSED TIME with a backlog still present

    Elapsed time, not sample count, decides a stall: the ingestion guard can
    sample seconds apart, so "two samples" would trip far too early.
    """
    if not status.get("measurement_ok"):
        return "unknown_metrics"
    if status.get("journal_mode") != "wal":
        return "not_wal"

    pending = status.get("pending_frames") or 0
    if pending == 0:
        return "healthy_retained"

    cur_ckpt = status.get("checkpointed")
    cur_log = status.get("log_frames")
    if cur_ckpt is None or not history:
        return "not_draining"

    # Walk back to find when `checkpointed` last advanced. A reset (log going
    # backwards) counts as healthy progress, not a stall.
    earliest_ts = None
    for sample in reversed(history):
        sample_ckpt = sample.get("checkpointed")
        sample_log = sample.get("log_frames")
        if sample_ckpt is None:
            break
        if sample_log is not None and cur_log is not None and sample_log > cur_log:
            # the log position was higher before -> WAL was reset and reused
            return "healthy_retained"
        if sample_ckpt < cur_ckpt:
            break                     # progress happened at this sample
        earliest_ts = sample.get("ts")

    if earliest_ts is None:
        return "not_draining"         # only the current sample so far

    elapsed = _now() - earliest_ts
    if elapsed >= STALL_MINUTES * 60:
        return "stalled"
    return "not_draining"             # no progress yet, but not long enough


def _now():
    import time
    return int(time.time())
