#!/usr/bin/env bash
# Print the current working danbo URL — only after verifying it answers.
# A dead hostname lingers in the tunnel log, so never trust the log alone.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
[ -f .env ] && . ./.env
TOK="${DANBO_TOKEN:-}"
HOST=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' logs/tunnel.log 2>/dev/null | tail -1)
if [ -z "$HOST" ]; then echo "no tunnel URL in logs/tunnel.log — is cloudflared running?"; exit 1; fi
CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$HOST/?k=$TOK")
if [ "$CODE" = "200" ]; then
  echo "$HOST/?k=$TOK"
else
  echo "tunnel host $HOST answers HTTP $CODE — not publishing a dead link" >&2
  exit 1
fi
