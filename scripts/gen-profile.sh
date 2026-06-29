#!/usr/bin/env bash
# gen-profile.sh — wrapper around scripts/gen_profile.py, which generates the
# populated .local.mobileconfig profiles (real XML escaping via a library).
#
# Usage:
#   scripts/gen-profile.sh           # prompts for path (a or b) + Wi-Fi
#   scripts/gen-profile.sh a         # Path A — single profile
#   scripts/gen-profile.sh b         # Path B — base + App Lock
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$(command -v python3 || true)"
if [[ -z "$PY" ]]; then
  echo "ERROR: python3 not found on PATH." >&2
  exit 1
fi
exec "$PY" "$SCRIPT_DIR/gen_profile.py" "$@"
