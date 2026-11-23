"""Runtime capability probe: decides whether WAL observation may be enabled.

This is the single source of truth for `WAL_OBSERVATION_SUPPORTED`. It is
cheap, runs against a throwaway temp database, and never touches production.

Rule: observation is enabled ONLY when the runtime provably leaves frames
uncheckpointed after `PRAGMA wal_checkpoint(NOOP)` and the PASSIVE positive
control then advances. Two identical results are not evidence — the control
must differ from the probe.
"""
import os
import pathlib
import sqlite3
import tempfile

SCHEMA_CANDIDATES = (
    "/srv/hermes-workspace/danbo/schema.sql",
)
FRAME_COUNT = 400


def _verdict():
    """Return (supported, detail). Runs in an isolated temp database."""
    tmp = tempfile.TemporaryDirectory(prefix="wal-cap-")
    try:
        db = pathlib.Path(tmp.name) / "cap.db"
        con = sqlite3.connect(db, timeout=10, isolation_level=None)
        try:
            schema = None
            for candidate in SCHEMA_CANDIDATES:
                if os.path.exists(candidate):
                    schema = pathlib.Path(candidate).read_text()
                    break
            if schema:
                con.executescript(schema)
            else:
                con.execute("CREATE TABLE posts(id INTEGER PRIMARY KEY, tags TEXT)")
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

            for i in range(FRAME_COUNT):
                con.execute(
                    "INSERT INTO posts(id,created_at,tags) "
                    "VALUES (?,0,'probe')" if schema else
                    "INSERT INTO posts(id,tags) VALUES (?,'probe')", (i,))

            probe = con.execute("PRAGMA wal_checkpoint(NOOP)").fetchone()
            checkpoints_after_noop = probe[2] if probe and len(probe) >= 3 else None
            log_frames = probe[1] if probe and len(probe) >= 3 else None
            pending = (log_frames - checkpoints_after_noop
                       if log_frames is not None and
                       checkpoints_after_noop is not None else None)

            control = con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            checkpoints_after_passive = (control[2] if control and len(control) >= 3
                                         else None)

            version = sqlite3.sqlite_version

            if pending is None:
                return False, f"SQLite {version}: NOOP returned no usable counters"

            # NOOP did work if it checkpointed frames on a connection where
            # frames were definitely pending.
            if checkpoints_after_noop and checkpoints_after_noop > 0:
                return False, (f"SQLite {version}: NOOP checkpointed "
                               f"{checkpoints_after_noop} frames -> treated as "
                               f"PASSIVE, not read-only")

            # Positive control must advance, or the test itself is meaningless.
            if not checkpoints_after_passive:
                return False, (f"SQLite {version}: PASSIVE control advanced no "
                               f"frames; probe inconclusive")

            return True, (f"SQLite {version}: NOOP left {pending} frames pending; "
                          f"PASSIVE control checkpointed "
                          f"{checkpoints_after_passive}")
        finally:
            con.close()
    finally:
        tmp.cleanup()


_cache = {}


def supported():
    """Memoised verdict for this process."""
    if "value" not in _cache:
        try:
            ok, detail = _verdict()
        except Exception as error:
            ok, detail = False, f"probe failed: {type(error).__name__}: {error}"
        _cache["value"] = (ok, detail)
    return _cache["value"]


if __name__ == "__main__":
    ok, detail = supported()
    print(f"WAL_OBSERVATION_SUPPORTED = {ok}")
    print(f"detail: {detail}")
    raise SystemExit(0 if ok else 2)
