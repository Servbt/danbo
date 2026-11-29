#!/usr/bin/env bash
# danbo launcher — start / stop / status
#
# Lessons baked in from the earlier build's failures:
#   * every long-lived child is spawned with setsid, NOT bare nohup: plain
#     `nohup cmd &` survives SIGHUP but dies on SIGTERM to the process group,
#     which is exactly what an agent/cron shell sends on exit (silent death).
#   * process checks are PORT-based, not `pgrep -f <script>`: a pgrep pattern
#     that appears in the invoking command line self-matches and lies.
#   * the interpreter is pinned, never bare `python3`: PATH resolves differently
#     for cron vs an interactive shell, and that once launched an app that
#     couldn't import its own deps.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

DIR="$(pwd)"
[ -f .env ] && . ./.env
PORT="${DANBO_PORT:-8790}"
DB="${DANBO_DB:-$DIR/danbooru.db}"
PY="${DANBO_PY:-/usr/bin/python3}"

# --- SQLite runtime selection ----------------------------------------------
# Danbo runs on the app-local patched SQLite when it is installed. Without this
# every restart would silently fall back to the system library and lose the
# read-only checkpoint mode. The system library and HERMES are not affected.
DANBO_RUNTIME_LIB="${DANBO_RUNTIME_LIB:-/opt/danbo-runtime/sqlite-3541/lib}"
# Staging tests select their library explicitly with DANBO_RUNTIME_LIB.
# Normal launches use the installed runtime, or the system library on rollback.
if [ -f "$DANBO_RUNTIME_LIB/libsqlite3.so.0" ]; then
  export LD_LIBRARY_PATH="$DANBO_RUNTIME_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  SQLITE_RUNTIME="app-local ($DANBO_RUNTIME_LIB)"
else
  unset DANBO_RUNTIME_LIB 2>/dev/null || true
  SQLITE_RUNTIME="system"
fi
export LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}"
LOG="$DIR/logs"
mkdir -p "$LOG"

port_open() { (exec 3<>/dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; }

start_tunnel() {
  # The quick tunnel is the ONLY public path to the site, and it died silently
  # once (SIGTERM) leaving Cloudflare returning 530 with nothing to notice it.
  # Reuse the current hostname when the process is alive; only start a new one
  # when it is genuinely gone (which changes the URL — quick tunnels can't avoid
  # that; a named Cloudflare tunnel on a domain is the only permanent fix).
  if pgrep -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:$PORT" >/dev/null 2>&1; then
    echo "tunnel: already running — $(current_url)"
    return 0
  fi
  setsid env PATH=/usr/bin:/bin HOME="$HOME" \
    "$DIR/bin/cloudflared" tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" \
    >>"$LOG/tunnel.log" 2>&1 </dev/null &
  for _ in $(seq 1 30); do
    sleep 1
    local u; u=$(current_url)
    if [ -n "$u" ] && curl -s -o /dev/null -w '%{http_code}' --max-time 8 "$u/" 2>/dev/null | grep -qE '^(200|401)$'; then
      echo "tunnel: up — $u"
      return 0
    fi
  done
  echo "tunnel: FAILED to come up — see $LOG/tunnel.log"
  return 1
}

current_url() {
  # a dead hostname lingers in the log, so verify before publishing
  local host
  host=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG/tunnel.log" 2>/dev/null | tail -1)
  [ -n "$host" ] && echo "$host"
}

healthy() {
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT/healthz" 2>/dev/null)
  [ "$code" = "200" ]
}

start_app() {
  # port-based check: a stale/unauthorised app on the port must not be reported as ours
  if port_open && healthy; then echo "app: already up on $PORT"; return 0; fi
  if port_open; then
    echo "app: port $PORT busy but not answering /healthz — stopping the old process"
    local pid
    pid=$(ss -tlnp 2>/dev/null | awk -v p=":$PORT" '$0 ~ p {match($0, /pid=([0-9]+)/, m); print m[1]}')
    [ -n "$pid" ] && kill "$pid" 2>/dev/null && sleep 2
  fi
  # env -i wipes the environment, so every variable the app reads must be listed
  # explicitly. Missing RULE34_* here silently disabled the Rule34 tab with a
  # "not configured" error even though .env had the keys.
  setsid env -i PATH=/usr/bin:/bin HOME="$HOME" DANBO_PORT="$PORT" DANBO_DB="$DB" \
    DANBO_TOKEN="${DANBO_TOKEN:-}" LD_LIBRARY_PATH="$LD_LIBRARY_PATH" \
    RULE34_API_KEY="${RULE34_API_KEY:-}" RULE34_USER_ID="${RULE34_USER_ID:-}" \
    PIXIV_ARTISTS="${PIXIV_ARTISTS:-}" \
    "$PY" -u "$DIR/app.py" >>"$LOG/app.log" 2>&1 </dev/null &
  for _ in $(seq 1 24); do sleep 1; healthy && { echo "app: up on $PORT"; return 0; }; done
  echo "app: FAILED to start — see $LOG/app.log"; return 1
}

start_crawl() {
  # resumable: crawl.py skips bands already marked complete
  if [ "${DANBO_CRAWL:-1}" != "1" ]; then echo "crawl: disabled (DANBO_CRAWL=0)"; return 0; fi
  # Storage guard veto: danbo-wal-guard.sh drops this flag when the WAL or free
  # space breaches a tested limit. Refuse to start rather than let a crawl fill
  # the disk again; clearing it must be a deliberate act, not a side effect.
  if [ -f "$DIR/CRAWL-PAUSED-BY-STORAGE" ]; then
    echo "crawl: REFUSED — paused by storage guard:"
    sed 's/^/  /' "$DIR/CRAWL-PAUSED-BY-STORAGE"
    echo "  resolve the storage condition, then remove $DIR/CRAWL-PAUSED-BY-STORAGE"
    return 1
  fi
  # DANBO_LO must be passed explicitly: without it crawl.py defaults to id 1 and
  # would crawl emptiest band first. Every env var the child needs is named here.
  setsid env PATH=/usr/bin:/bin HOME="$HOME" LD_LIBRARY_PATH="$LD_LIBRARY_PATH" \
    DANBO_DB="$DB" DANBO_LO="${DANBO_LO:-1}" DANBO_BAND="${DANBO_BAND:-50000}" \
    "$PY" -u "$DIR/crawl.py" crawl >>"$LOG/crawl.log" 2>&1 </dev/null &
  echo "crawl: started (from id ${DANBO_LO:-1}, resumable, logs to $LOG/crawl.log)"
}

status() {
  echo "== danbo status =="
  # which SQLite this shell would hand to a launch; if the app is running, the
  # process map is authoritative and is preferred.
  if pid=$(ss -tlnp 2>/dev/null | awk -v p=":$PORT" '$0 ~ p {match($0, /pid=([0-9]+)/, m); print m[1]; exit}') && [ -n "${pid:-}" ]; then
    live=$(grep -oE '/[^ ]*libsqlite3[^ ]*' "/proc/$pid/maps" 2>/dev/null | head -1)
    [ -n "$live" ] && echo "sqlite:   $live (live app)" || echo "sqlite:   (app map unreadable)"
  else
    echo "sqlite:   $SQLITE_RUNTIME"
  fi
  if healthy; then echo "app:      RUNNING (http://127.0.0.1:$PORT)"; else echo "app:      DOWN"; fi
  if pgrep -f "$DIR/crawl.py crawl" >/dev/null 2>&1; then echo "crawl:    RUNNING"; else echo "crawl:    stopped"; fi
  if [ -f "$DB" ]; then
    "$PY" - "$DB" <<'SQL'
import sqlite3,sys,os
c=sqlite3.connect(sys.argv[1])
p=c.execute("select count(*) from posts").fetchone()[0]
t=c.execute("select count(*) from tags").fetchone()[0]
b=c.execute("select count(*) from coverage where complete=1").fetchone()[0]
print(f"posts:    {p:,}")
print(f"tags:     {t:,}")
print(f"bands:    {b} complete")
print(f"db size:  {os.path.getsize(sys.argv[1])/1e6:,.0f} MB")
SQL
  fi
  echo "token:    $( [ -f "$DIR/.env" ] && grep -q DANBO_TOKEN "$DIR/.env" && echo 'set (see .env)' || echo 'NOT SET')"
  # tunnel state matters most: if this is down the site is unreachable even
  # though the app is healthy, which is how it failed silently before.
  if pgrep -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:$PORT" >/dev/null 2>&1; then
    local u; u=$(current_url)
    local code; code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "${u}/" 2>/dev/null)
    echo "tunnel:   RUNNING ($u) public=$code"
  else
    echo "tunnel:   DOWN  <-- site is NOT publicly reachable; run: ./start.sh tunnel"
  fi
}

case "${1:-status}" in
  start)  start_app; start_tunnel; start_crawl; status ;;
  app)    start_app ;;
  crawl)  start_crawl ;;
  tunnel) start_tunnel ;;
  url)    u=$(current_url); echo "${u}/?k=$(grep -oP '(?<=^DANBO_TOKEN=).*' "$DIR/.env" 2>/dev/null)" ;;
  stop)    pkill -f "$DIR/app.py" 2>/dev/null && echo "app: stopped" || echo "app: not running"
    ;;
  # restart touches ONLY the app. It must never kill the tunnel: a quick-tunnel
  # restart mints a new hostname, which silently broke the owner's phone link.
  restart) pkill -f "$DIR/app.py" 2>/dev/null; sleep 1; start_app; status ;;
  status) status ;;
  *) echo "usage: $0 {start|app|crawl|tunnel|url|stop|restart|status}"; exit 1 ;;
esac
