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
# BRANCH-DEPLOY: this directory is a DEPLOYMENT TARGET, not a source tree --
# the git checkout lives in ../danbo. Three things were being remembered by
# hand and each one broke a deploy:
#   1. PORT. app.py defaults to 8790, the same port as the main app, so a
#      restart without DANBO_PORT tried to take main's port, died with
#      "Address already in use", and left the OLD build serving 8899.
#   2. DB. This dir has its own 100KB stub danbooru.db; without DANBO_DB every
#      search and tag suggestion returned empty, which reads as "no data".
#   3. FILES. app.py and search.py are versioned together -- app.py passes an
#      `anim` argument only the newer search.py accepts. Copying one without
#      the other failed every search with "unexpected keyword argument 'anim'".
# All three are pinned here. `start`/`restart` sync from the checkout first.
SRC="${DANBO_SRC:-/srv/hermes-workspace/danbo}"
BRANCH="${DANBO_BRANCH:-codex/gallery-redesign}"
[ -f .env ] && . ./.env
PORT="${DANBO_PORT:-8899}"
DB="${DANBO_DB:-$SRC/danbooru.db}"
PY="${DANBO_PY:-/usr/bin/python3}"

# Files that must move together. A partial copy is what broke search.
SYNC_FILES=(app.py page.html search.py recommend.py rule34.py rule34video.py
            pixiv.py pixivfeed.py favorite_store.py recovery.py mediacache.py r34tagcache.py tags.py
            crawl.py storageguard.py preflight.py)

sync_src() {
  # Copy the branch's committed files here. Refuses on a dirty checkout or the
  # wrong branch so an uncommitted experiment cannot leak into what the tunnel
  # serves, and so this dir always matches a real commit.
  if [ ! -d "$SRC/.git" ]; then
    echo "sync: FAILED — no git checkout at $SRC"; return 1
  fi
  local dirty
  dirty=$(git -C "$SRC" status --porcelain -- "${SYNC_FILES[@]}" 2>/dev/null)
  if [ -n "$dirty" ]; then
    echo "sync: REFUSED — uncommitted changes in $SRC:"
    echo "$dirty" | sed 's/^/  /'
    echo "  commit them first; this dir must match a real commit."
    return 1
  fi
  local cur
  cur=$(git -C "$SRC" rev-parse --abbrev-ref HEAD 2>/dev/null)
  if [ "$cur" != "$BRANCH" ]; then
    echo "sync: REFUSED — $SRC is on '$cur', expected '$BRANCH'"
    echo "  run: git -C $SRC checkout $BRANCH"
    return 1
  fi
  local n=0 f
  for f in "${SYNC_FILES[@]}"; do
    if [ -f "$SRC/$f" ] && ! cmp -s "$SRC/$f" "$DIR/$f"; then
      cp "$SRC/$f" "$DIR/$f" && n=$((n+1))
    fi
  done
  echo "sync: $n file(s) updated from $BRANCH @ $(git -C "$SRC" rev-parse --short HEAD)"
  return 0
}

check_imports() {
  # A syntax check alone misses the real failure: app.py calling a search.py
  # that is too old. Parse both and assert the signature agrees.
  "$PY" - "$DIR" <<'PYEOF' || return 1
import ast, sys, pathlib
d = pathlib.Path(sys.argv[1])
for f in ("app.py", "favorite_store.py", "search.py", "recommend.py", "rule34.py"):
    p = d / f
    if p.exists():
        try:
            ast.parse(p.read_text())
        except SyntaxError as e:
            print(f"check: SYNTAX ERROR in {f}: {e}"); sys.exit(1)
if "anim" not in (d / "search.py").read_text():
    print("check: FAILED — search.py has no `anim` support but app.py sends it")
    sys.exit(1)
print("check: syntax ok, search() accepts anim")
PYEOF
}

smoke() {
  # Search AND suggest: the two endpoints that broke. A 200 with zero posts is
  # the exact symptom of the stale-search.py bug, so assert on content.
  local tok="${DANBO_TOKEN:-}" out
  out=$(curl -s --max-time 60 "http://127.0.0.1:$PORT/api/search?q=1girl&n=3&k=$tok" 2>/dev/null)
  if ! printf '%s' "$out" | grep -q '"posts": \[{'; then
    echo "smoke: FAILED — search returned no posts: $(printf '%s' "$out" | head -c 160)"
    return 1
  fi
  echo "smoke: search ok"
  out=$(curl -s --max-time 20 "http://127.0.0.1:$PORT/api/suggest?q=miku&k=$tok" 2>/dev/null)
  if ! printf '%s' "$out" | grep -q '"name"'; then
    echo "smoke: FAILED — suggest returned nothing: $(printf '%s' "$out" | head -c 160)"
    return 1
  fi
  echo "smoke: suggest ok"
  return 0
}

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

stop_app() {
  # PORT-based, not pkill -f: the process runs as `app.py` with a cwd, so a
  # pattern on the full path never matches it. The port is authoritative.
  local pid; pid=$(listener_pid)
  if [ -z "$pid" ]; then echo "app: not running on $PORT"; return 0; fi
  kill "$pid" 2>/dev/null
  for _ in $(seq 1 10); do sleep 1; port_open || { echo "app: stopped (was pid $pid)"; return 0; }; done
  echo "app: still up after SIGTERM (pid $pid)"; return 1
}

listener_pid() {
  ss -tlnp 2>/dev/null | awk -v p=":$PORT" '$0 ~ p {match($0, /pid=([0-9]+)/, m); print m[1]; exit}'
}

status() {
  echo "== danbo branch status =="
  echo "port:     $PORT"
  echo "db:       $DB"
  echo "source:   $SRC ($BRANCH)"
  # which SQLite this shell would hand to a launch; if the app is running, the
  # process map is authoritative and is preferred.
  if pid=$(ss -tlnp 2>/dev/null | awk -v p=":$PORT" '$0 ~ p {match($0, /pid=([0-9]+)/, m); print m[1]; exit}') && [ -n "${pid:-}" ]; then
    live=$(grep -oE '/[^ ]*libsqlite3[^ ]*' "/proc/$pid/maps" 2>/dev/null | head -1)
    [ -n "$live" ] && echo "sqlite:   $live (live app)" || echo "sqlite:   (app map unreadable)"
  else
    echo "sqlite:   $SQLITE_RUNTIME"
  fi
  if healthy; then echo "app:      RUNNING (http://127.0.0.1:$PORT)"; else echo "app:      DOWN"; fi
  if [ -d "$SRC/.git" ]; then
    echo "src head: $(git -C "$SRC" rev-parse --short HEAD) on $(git -C "$SRC" rev-parse --abbrev-ref HEAD)"
    local drift=0 f
    for f in "${SYNC_FILES[@]}"; do
      [ -f "$SRC/$f" ] && ! cmp -s "$SRC/$f" "$DIR/$f" && { echo "  DRIFT: $f"; drift=1; }
    done
    [ "$drift" = "0" ] && echo "  files match source"
  fi
  if [ -f "$DB" ]; then
    "$PY" - "$DB" <<'SQL'
import sqlite3,sys,os
c=sqlite3.connect(sys.argv[1])
p=c.execute("select count(*) from posts").fetchone()[0]
t=c.execute("select count(*) from tags").fetchone()[0]
print(f"posts:    {p:,}")
print(f"tags:     {t:,}")
print(f"db size:  {os.path.getsize(sys.argv[1])/1e6:,.0f} MB")
SQL
  fi
  echo "token:    $( [ -f "$DIR/.env" ] && grep -q DANBO_TOKEN "$DIR/.env" && echo 'set (see .env)' || echo 'NOT SET' )"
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
  # BRANCH-DEPLOY: sync from the checkout, verify the files agree, start, then
  # prove it with a real search. `start` never launches the crawler -- this dir
  # is a UI preview and must not ingest.
  start)   sync_src && check_imports && start_app && smoke && start_tunnel ;;
  app)     sync_src && check_imports && start_app && smoke ;;
  sync)    sync_src ;;
  smoke)   smoke ;;
  crawl)   echo "crawl: REFUSED — this is a UI preview dir; crawl from ../danbo" ; exit 1 ;;
  tunnel)  start_tunnel ;;
  url)     u=$(current_url); echo "${u}/?k=$(grep -oP '(?<=^DANBO_TOKEN=).*' "$DIR/.env" 2>/dev/null)" ;;
  stop)    stop_app ;;
  # restart touches ONLY the app. It must never kill the tunnel: a quick-tunnel
  # restart mints a new hostname, which silently broke the owner's phone link.
  restart) stop_app; sync_src && check_imports && start_app && smoke && status ;;
  status)  status ;;
  *) echo "usage: $0 {start|app|sync|smoke|tunnel|url|stop|restart|status}"; exit 1 ;;
esac
