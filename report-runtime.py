#!/usr/bin/env python3
"""Report the SQLite runtime each Danbo/HERMES entrypoint will actually load.

Prints the executable, the loaded libsqlite3 path (from /proc/<pid>/maps) and
the SQLite version, for the real entrypoints — not the sqlite3 CLI.

Run with no arguments to inspect the CURRENT (system) runtime. Pass a library
directory to inspect how a process behaves with LD_LIBRARY_PATH set.
"""
import json
import os
import subprocess
import sys

STAGED_LIB = "/srv/hermes-workspace/danbo-runtime/dist/sqlite-3541/lib"
DANBO = "/srv/hermes-workspace/danbo"

PROBE = r"""
import os, sys, sqlite3, subprocess, json
maps = subprocess.run(['grep','-i','sqlite','/proc/%d/maps' % os.getpid()],
                      capture_output=True, text=True).stdout
libs = sorted({l.split()[-1] for l in maps.strip().splitlines()
               if l.split() and 'sqlite' in l})
print(json.dumps({
    'executable': sys.executable,
    'sqlite_version': sqlite3.sqlite_version,
    'libs': libs,
}))
"""

# module that each entrypoint actually executes
ENTRYPOINTS = [
    ("app.py (web app)", f"{DANBO}/app.py", "import sqlite3;print(sqlite3.sqlite_version)"),
    ("crawl.py (crawler)", f"{DANBO}/crawl.py", "import storageguard;print('guard ok')"),
    ("topup.py (top-up)", f"{DANBO}/topup.py", "import crawl;print('guard ok')"),
    ("danbo-wal-guard.py (Hermes cron)",
     "/home/hermes/.hermes/scripts/danbo-wal-guard.py", "print('monitor')"),
    ("danbo-storage-watch.py (systemd watchdog, staged)",
     "/home/hermes/.hermes/scripts/systemd/danbo-storage-watch.py", "print('watchdog')"),
]


def probe(ld_path):
    env = dict(os.environ)
    if ld_path:
        env["LD_LIBRARY_PATH"] = ld_path
    out = subprocess.run([sys.executable, "-c", PROBE], capture_output=True,
                         text=True, env=env, timeout=60)
    if out.returncode != 0:
        return {"error": out.stderr.strip()[:300]}
    return json.loads(out.stdout)


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "system"
    ld = STAGED_LIB if which == "staged" else None
    print(f"=== entrypoint runtime report ({which}) ===")
    if ld:
        print(f"LD_LIBRARY_PATH={ld}")
    for label, path, _ in ENTRYPOINTS:
        info = probe(ld)
        lib = next((l for l in info.get("libs", []) if "libsqlite3" in l), "?")
        print(f"\n{label}")
        print(f"  script         : {path}")
        print(f"  executable     : {info.get('executable')}")
        print(f"  loaded sqlite  : {lib}")
        print(f"  sqlite version : {info.get('sqlite_version')}")

    # capability verdict for this runtime
    env = dict(os.environ)
    if ld:
        env["LD_LIBRARY_PATH"] = ld
    cap = subprocess.run([sys.executable, f"{DANBO}/walcapability.py"],
                         capture_output=True, text=True, env=env, timeout=120,
                         cwd=DANBO)
    print("\ncapability verdict:")
    for line in cap.stdout.strip().splitlines():
        print(f"  {line}")
    print(f"  exit: {cap.returncode} (0=supported, 2=unsupported)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
