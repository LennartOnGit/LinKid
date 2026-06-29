#!/usr/bin/env bash
#
# setup.sh — one-command bootstrap for a fresh LinKid deployment.
#
# Creates server/.env from .env.example, prompts for the handful of values an
# operator must choose (hostname, kid name, TURN host), generates the secrets
# (coturn auth secret + VAPID keypair) inside the app image, and optionally runs
# the Telegram setup. Advanced tunables keep their .env.example defaults.
#
# Run this BEFORE `docker compose up -d`, with the stack DOWN (the Telegram step
# needs the single bot poll-connection free — see scripts/telegram-setup.sh).
#
# Usage: scripts/setup.sh [--force]
#        --force   overwrite an existing server/.env
#
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
SERVER_DIR="$REPO_ROOT/server"
ENV_FILE="$SERVER_DIR/.env"
ENV_EXAMPLE="$SERVER_DIR/.env.example"

FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

command -v docker >/dev/null 2>&1 || { echo "error: docker is required." >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "error: the Docker Compose v2 plugin is required ('docker compose')." >&2; exit 1; }

# --- portable .env writer ---------------------------------------------------
# NOTE: set_env COLLAPSES duplicate KEY= lines — it writes the key exactly once
# (rewriting the first match, dropping any others) so the file never carries a
# stale duplicate. This matters because the runtime consumers (pydantic-settings,
# python-dotenv, Docker Compose env_file) all resolve a duplicated key to the
# LAST occurrence, while these shell helpers read the FIRST — so a leftover
# duplicate would make the scripts and the app silently disagree. After collapse
# there is at most one KEY= line, so read_env's first-match (`head -n1`) is
# unambiguous and consistent with set_env.
#
# NOTE: the secret-ingestion loop below (section 2) splits genkeys output on the
# FIRST '=' into KEY/VALUE via `while IFS='=' read -r key val`. That split SILENTLY
# DROPS a single trailing '=' from the value (a 1-pad-char base64 secret would be
# truncated), whereas read_env's `cut -d= -f2-` PRESERVES a trailing '=' — so the
# two helpers would disagree on a padded value, i.e. silent value corruption. The
# invariant that keeps them in sync is: app.genkeys MUST emit UNPADDED url-safe
# base64 (no '=' chars) for COTURN_STATIC_AUTH_SECRET / VAPID_*. (A genkeys test
# locks this unpadded invariant.) Keep genkeys unpadded.
set_env() {  # set_env KEY VALUE — collapse to a single KEY= line (rewrite first, drop dups), else append
  local key="$1" val="$2"
  if grep -qE "^${key}=" "$ENV_FILE"; then
    # Pass key/value via the environment (not awk -v) so awk does NOT interpret
    # backslash escapes in the value — a hand-edited preserved secret containing
    # a '\' must survive byte-for-byte.
    KEY="$key" VAL="$val" awk '
      BEGIN{FS=OFS="="}
      $1==ENVIRON["KEY"] { if(!done){print ENVIRON["KEY"]"="ENVIRON["VAL"]; done=1} next }
      {print}
      END{ if(!done) print ENVIRON["KEY"]"="ENVIRON["VAL"] }
    ' "$ENV_FILE" > "$ENV_FILE.tmp" && mv "$ENV_FILE.tmp" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}

read_env() {  # read_env FILE KEY — echo the value of the FIRST KEY= line (may be empty)
  local file="$1" key="$2"
  grep -E "^${key}=" "$file" 2>/dev/null | head -n1 | cut -d= -f2- || true
}

# Returns 0 if VALUE is a real (non-placeholder, non-empty) secret worth keeping.
is_real_secret() {  # is_real_secret VALUE
  local v="$1"
  # Strip surrounding whitespace so a whitespace-only value (e.g. "   ") is
  # treated as empty/placeholder rather than a real secret worth preserving.
  v="${v#"${v%%[![:space:]]*}"}"   # leading whitespace
  v="${v%"${v##*[![:space:]]}"}"   # trailing whitespace
  [ -n "$v" ] || return 1
  case "$v" in
    replace-me|replace-me-*|""|CHANGEME|changeme) return 1 ;;
  esac
  return 0
}

prompt() {  # prompt VAR "question" "default"
  local __var="$1" __q="$2" __def="${3:-}" __ans
  if [ -n "$__def" ]; then
    printf '%s [%s]: ' "$__q" "$__def"
  else
    printf '%s: ' "$__q"
  fi
  read -r __ans
  [ -z "$__ans" ] && __ans="$__def"
  printf -v "$__var" '%s' "$__ans"
}

# --- 0. create .env ---------------------------------------------------------
# Secrets carried over from an existing .env on --force (so we don't invalidate
# live push subscriptions / TURN credentials). Empty unless we harvest them.
PRESERVED_COTURN=""
PRESERVED_VAPID_PUB=""
PRESERVED_VAPID_PRIV=""

if [ -f "$ENV_FILE" ] && [ "$FORCE" -ne 1 ]; then
  echo "error: $ENV_FILE already exists. Re-run with --force to overwrite." >&2
  exit 1
fi
[ -f "$ENV_EXAMPLE" ] || { echo "error: $ENV_EXAMPLE not found." >&2; exit 1; }

if [ -f "$ENV_FILE" ]; then
  # --force path: an existing .env is about to be overwritten. Back it up and
  # harvest the live secrets so we can carry them forward instead of rotating
  # them (rotating COTURN/VAPID would break active sessions + push subs).
  # Include the pid so two --force runs within the same 1-second `date` tick get
  # distinct backup names (a unique name is never silently lost), and use `cp -n`
  # as a belt-and-suspenders no-clobber guard on the off chance the name collides.
  BACKUP_FILE="$ENV_FILE.bak.$(date +%Y%m%d%H%M%S).$$"
  cp -n "$ENV_FILE" "$BACKUP_FILE"
  echo "Existing $ENV_FILE backed up to $BACKUP_FILE."

  PRESERVED_COTURN=$(read_env "$ENV_FILE" COTURN_STATIC_AUTH_SECRET)
  PRESERVED_VAPID_PUB=$(read_env "$ENV_FILE" VAPID_PUBLIC_KEY)
  PRESERVED_VAPID_PRIV=$(read_env "$ENV_FILE" VAPID_PRIVATE_KEY)
fi

cp "$ENV_EXAMPLE" "$ENV_FILE"
echo "Created $ENV_FILE from .env.example."
echo

# --- 1. operator-chosen values ---------------------------------------------
# Use PUBLIC_HOSTNAME (not HOSTNAME) so we don't clobber the shell-provided
# $HOSTNAME variable. The env KEY written to .env is still PUBLIC_HOSTNAME.
prompt PUBLIC_HOSTNAME "Public hostname (DNS name that points at this server, e.g. linkid.example.com)"
[ -n "$PUBLIC_HOSTNAME" ] || { echo "error: a hostname is required." >&2; exit 1; }
PUBLIC_HOSTNAME=${PUBLIC_HOSTNAME#http://}; PUBLIC_HOSTNAME=${PUBLIC_HOSTNAME#https://}; PUBLIC_HOSTNAME=${PUBLIC_HOSTNAME%/}
set_env PUBLIC_HOSTNAME "$PUBLIC_HOSTNAME"
set_env PUBLIC_BASE_URL "https://$PUBLIC_HOSTNAME"

prompt KID_NAME "Child's display name" "Kid"
set_env KID_NAME "$KID_NAME"

# COTURN_HOST is the address the TURN relay advertises — usually this server's
# public IP (VPS) or a uniformly-resolvable LAN address (home box).
DETECTED_IP=$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)
prompt COTURN_HOST "TURN host (public IP reachable by every device)" "$DETECTED_IP"
[ -n "$COTURN_HOST" ] || { echo "error: COTURN_HOST is required." >&2; exit 1; }
set_env COTURN_HOST "$COTURN_HOST"
echo

# --- 2. secrets: preserve existing, generate only what's missing -------------
# First, carry forward any real secrets harvested from the overwritten .env so a
# --force re-run does NOT rotate live COTURN/VAPID credentials.
PRESERVED_NAMES=""
NEED_SECRETS=0
if is_real_secret "$PRESERVED_COTURN"; then
  set_env COTURN_STATIC_AUTH_SECRET "$PRESERVED_COTURN"
  PRESERVED_NAMES="$PRESERVED_NAMES COTURN_STATIC_AUTH_SECRET"
else
  NEED_SECRETS=1
fi
if is_real_secret "$PRESERVED_VAPID_PUB" && is_real_secret "$PRESERVED_VAPID_PRIV"; then
  set_env VAPID_PUBLIC_KEY "$PRESERVED_VAPID_PUB"
  set_env VAPID_PRIVATE_KEY "$PRESERVED_VAPID_PRIV"
  PRESERVED_NAMES="$PRESERVED_NAMES VAPID_PUBLIC_KEY VAPID_PRIVATE_KEY"
else
  NEED_SECRETS=1
fi

[ -n "$PRESERVED_NAMES" ] && echo "  ✓ preserved existing secret(s):$PRESERVED_NAMES"

if [ "$NEED_SECRETS" -eq 1 ]; then
  echo "Building the app image (first run only) and generating secrets…"
  ( cd "$SERVER_DIR" && docker compose build app >/dev/null )
  # --no-deps: never start coturn (its entrypoint would fail on the not-yet-set
  # secret). --entrypoint python: bypass the uvicorn entrypoint. app.genkeys is
  # standalone and imports no settings, so it runs fine against the placeholder .env.
  #
  # genkeys prints KEY=VALUE lines on stdout. We split on the first '=' and only
  # accept the THREE secret names genkeys is known to emit — an explicit NAME
  # allowlist, not a shape filter. (A shape filter like ^[A-Z_]+$ would still let
  # stray all-caps compose/runtime chatter such as `ERROR=...` or `PATH=/usr/bin`
  # through and turn it into a junk .env key.) This parsing also assumes genkeys
  # emits UNPADDED url-safe base64 (no '=' in values); see the note above set_env.
  SECRETS=$(cd "$SERVER_DIR" && docker compose run --rm --no-deps --entrypoint python app -m app.genkeys)
  GENERATED_NAMES=""
  while IFS='=' read -r key val; do
    [ -n "$key" ] || continue
    val=${val%$'\r'}  # strip a trailing CR so we survive CRLF output
    case "$key" in
      COTURN_STATIC_AUTH_SECRET|VAPID_PUBLIC_KEY|VAPID_PRIVATE_KEY) ;;
      *) continue ;;
    esac
    # Only write secrets we actually still need; don't clobber a preserved one.
    case " $PRESERVED_NAMES " in
      *" $key "*) continue ;;
    esac
    set_env "$key" "$val"
    GENERATED_NAMES="$GENERATED_NAMES $key"
  done <<< "$SECRETS"
  [ -n "$GENERATED_NAMES" ] && echo "  ✓ generated fresh secret(s):$GENERATED_NAMES"
fi
echo

# --- 3. Telegram (optional) -------------------------------------------------
printf 'Set up the Telegram bot now (verify token, capture parent chat id)? [Y/n] '
read -r DO_TG
case "${DO_TG:-y}" in
  n|N|no|NO)
    echo "Skipped. Fill TELEGRAM_BOT_TOKEN and TELEGRAM_PARENT_CHAT_ID in $ENV_FILE"
    echo "later, or run: scripts/telegram-setup.sh" ;;
  *)
    "$SCRIPT_DIR/telegram-setup.sh" --env-file "$ENV_FILE" ;;
esac

# --- 4. next steps ----------------------------------------------------------
cat <<EOF

────────────────────────────────────────────────────────────────────────────
Setup complete. Next:

  1. Point DNS for '$PUBLIC_HOSTNAME' at this server's public IP, and confirm it:
         dig +short $PUBLIC_HOSTNAME
     Caddy needs this resolving BEFORE startup to mint its TLS certificate.

  2. Bring up the stack:
         cd server && docker compose up -d

  3. Verify:
         curl https://$PUBLIC_HOSTNAME/healthz

See docs/DEPLOYMENT.md for prerequisites, ports, and troubleshooting.
────────────────────────────────────────────────────────────────────────────
EOF
