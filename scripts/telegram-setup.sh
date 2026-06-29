#!/usr/bin/env bash
#
# telegram-setup.sh — verify the bot token and capture the parent chat id,
# writing both into server/.env. (The slash-command menu is registered by the
# server automatically on every boot, so this script no longer does it.)
#
# ┌───────────────────────────────────────────────────────────────────────────┐
# │ RUN THIS WITH THE STACK DOWN (`docker compose down` / before first start). │
# │ Telegram allows only ONE long-poll connection per bot token. If the server │
# │ is running it owns that connection, and this script's getUpdates call gets │
# │ HTTP 409 Conflict. The script detects that and aborts with instructions.   │
# └───────────────────────────────────────────────────────────────────────────┘
#
# Usage: scripts/telegram-setup.sh [--env-file PATH]
#
set -euo pipefail

# --- locate repo + .env -----------------------------------------------------
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
ENV_FILE="$REPO_ROOT/server/.env"
API="https://api.telegram.org"

while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) ENV_FILE="$2"; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# --- prerequisites ----------------------------------------------------------
command -v curl >/dev/null 2>&1 || { echo "error: curl is required." >&2; exit 1; }
if command -v jq >/dev/null 2>&1; then
  JSON=jq
elif command -v python3 >/dev/null 2>&1; then
  JSON=python3
else
  echo "error: need either 'jq' or 'python3' to parse Telegram API responses." >&2
  exit 1
fi

# json_field <json> <dotted.path>  — minimal getter (e.g. result.username)
json_field() {
  local json="$1" path="$2"
  if [ "$JSON" = jq ]; then
    printf '%s' "$json" | jq -r ".$path // empty"
  else
    printf '%s' "$json" | JPATH="$path" python3 -c '
import json, os, sys
cur = json.load(sys.stdin)
for part in os.environ["JPATH"].split("."):
    if isinstance(cur, list):
        try: cur = cur[int(part)]
        except (ValueError, IndexError): cur = None
    elif isinstance(cur, dict):
        cur = cur.get(part)
    else:
        cur = None
    if cur is None: break
print("" if cur is None else cur)'
  fi
}

# --- portable .env writer ---------------------------------------------------
set_env() {  # set_env KEY VALUE
  local key="$1" val="$2"
  if [ -f "$ENV_FILE" ] && grep -qE "^${key}=" "$ENV_FILE"; then
    # Rewrite the key once and drop any duplicate KEY= lines. Pass key/value
    # through the environment (ENVIRON[]) rather than awk -v so a value
    # containing a backslash is not mangled by awk's escape interpretation.
    KEY="$key" VAL="$val" awk '
      BEGIN{FS=OFS="="}
      $1==ENVIRON["KEY"]{ if(!done){print ENVIRON["KEY"]"="ENVIRON["VAL"]; done=1} next }
      {print}
    ' "$ENV_FILE" > "$ENV_FILE.tmp" && mv "$ENV_FILE.tmp" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}

read_env() {  # read_env KEY -> prints current value (uncommented) or empty
  [ -f "$ENV_FILE" ] || return 0
  grep -E "^$1=" "$ENV_FILE" | head -n1 | cut -d= -f2-
}

# --- 1. token ---------------------------------------------------------------
TOKEN=$(read_env TELEGRAM_BOT_TOKEN)
if [ -z "$TOKEN" ] || [ "$TOKEN" = "replace-me" ]; then
  printf 'Telegram bot token (from @BotFather): '
  read -r TOKEN
fi
[ -n "$TOKEN" ] || { echo "error: no token provided." >&2; exit 1; }

echo "Verifying token with getMe…"
ME=$(curl -fsS "$API/bot$TOKEN/getMe") || { echo "error: getMe failed — is the token correct?" >&2; exit 1; }
[ "$(json_field "$ME" ok)" = "True" ] || [ "$(json_field "$ME" ok)" = "true" ] \
  || { echo "error: Telegram rejected the token: $ME" >&2; exit 1; }
USERNAME=$(json_field "$ME" result.username)
echo "  ✓ bot is @$USERNAME"
set_env TELEGRAM_BOT_TOKEN "$TOKEN"

# --- 2. capture parent chat id ---------------------------------------------
echo
echo "Now open Telegram and send any message to @$USERNAME."
printf 'Press Enter once you have sent it… '
read -r _

# Drain updates; a 409 here means the live bot already owns the poll connection.
# Note: no -f, so we can inspect the HTTP status (curl -f swallows the 409 body).
RAW=$(curl -sS -w '\n%{http_code}' \
  "$API/bot$TOKEN/getUpdates?timeout=0&allowed_updates=%5B%22message%22%5D") || {
  echo "error: getUpdates request failed." >&2; exit 1; }
HTTP_CODE=${RAW##*$'\n'}
RESP=${RAW%$'\n'*}
if [ "$HTTP_CODE" = "409" ]; then
  echo "error: Telegram returned 409 Conflict — the bot is already running." >&2
  echo "       Stop the stack first ('docker compose down'), then re-run this script." >&2
  exit 1
fi
if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
  echo "error: getUpdates failed (HTTP $HTTP_CODE): $RESP" >&2
  exit 1
fi
if [ "$(json_field "$RESP" ok)" != "True" ] && [ "$(json_field "$RESP" ok)" != "true" ]; then
  echo "error: getUpdates failed: $RESP" >&2
  exit 1
fi

# Take the chat id from the most recent message-bearing update.
if [ "$JSON" = jq ]; then
  CHAT_ID=$(printf '%s' "$RESP" | jq -r '[.result[].message.chat.id] | last // empty')
  CHAT_NAME=$(printf '%s' "$RESP" | jq -r '[.result[].message.chat | (.first_name // .title // .username // "")] | last // empty')
else
  CHAT_ID=$(printf '%s' "$RESP" | python3 -c '
import json,sys
ms=[u["message"] for u in json.load(sys.stdin).get("result",[]) if "message" in u]
print(ms[-1]["chat"]["id"] if ms else "")')
  CHAT_NAME=$(printf '%s' "$RESP" | python3 -c '
import json,sys
ms=[u["message"] for u in json.load(sys.stdin).get("result",[]) if "message" in u]
c=ms[-1]["chat"] if ms else {}
print(c.get("first_name") or c.get("title") or c.get("username") or "")')
fi

if [ -z "$CHAT_ID" ]; then
  echo "error: no message found. Make sure you messaged @$USERNAME, then re-run." >&2
  echo "       (Fallback: set TELEGRAM_FIRST_RUN_PAIRING=true and let the bot adopt" >&2
  echo "        the first chat — see docs/TELEGRAM_SETUP.md.)" >&2
  exit 1
fi

echo
echo "Captured chat id: $CHAT_ID  (from: ${CHAT_NAME:-unknown})"
printf 'Is this the PARENT chat? Writing it locks the bot to this chat. [y/N] '
read -r CONFIRM
case "$CONFIRM" in
  y|Y|yes|YES) ;;
  *) echo "Aborted — nothing written. Re-run when ready." >&2; exit 1 ;;
esac

set_env TELEGRAM_PARENT_CHAT_ID "$CHAT_ID"
set_env TELEGRAM_FIRST_RUN_PAIRING "false"
echo "  ✓ wrote TELEGRAM_PARENT_CHAT_ID=$CHAT_ID and TELEGRAM_FIRST_RUN_PAIRING=false to $ENV_FILE"
echo
echo "Telegram setup complete."
