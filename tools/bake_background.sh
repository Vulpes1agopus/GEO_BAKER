#!/usr/bin/env bash
# Low-priority bake runner. No arguments means global. Refuse ambiguous modes.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$(dirname "$SCRIPT_DIR")"

usage() {
    cat <<'EOF'
Usage:
  bash tools/bake_background.sh [--dry-run]
  bash tools/bake_background.sh --retry [--dry-run]
  bash tools/bake_background.sh --region <lon_min> <lat_min> <lon_max> <lat_max> [--dry-run]

Env overrides:
  WORKERS=4 CONN=30 TILE_TIMEOUT=900 PYTHON_BIN=python3
EOF
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --retry) args=(--retry-errors); shift ;;
    --region)
        if (( $# < 5 )); then usage >&2; exit 2; fi
        args=(--bbox "$2" "$3" "$4" "$5")
        shift 5
        ;;
    ""|--dry-run) args=(--global) ;;
    *) usage >&2; exit 2 ;;
esac

PYTHON_BIN="${PYTHON_BIN:-python3}"
if (( $# == 1 )) && [[ "$1" == --dry-run ]]; then
    exec "$PYTHON_BIN" -m geo_baker_pkg "${args[@]}" --dry-run
fi
if (( $# )); then usage >&2; exit 2; fi

mkdir -p logs
LOCK_DIR=logs/bake_background.lock
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "Another bake job is running or a stale lock exists at $LOCK_DIR" >&2
    exit 1
fi
trap 'rmdir "$LOCK_DIR"' EXIT
LOG_FILE="logs/bake_bg_$(date +%Y%m%d_%H%M%S).log"
priority=(nice -n 19)
if command -v ionice >/dev/null 2>&1; then
    priority=(ionice -c 3 nice -n 19)
fi

echo "Log: $LOG_FILE"
"${priority[@]}" "$PYTHON_BIN" -m geo_baker_pkg "${args[@]}" \
    --workers "${WORKERS:-4}" --conn "${CONN:-30}" --tile-timeout "${TILE_TIMEOUT:-900}" \
    2>&1 | tee -a "$LOG_FILE"
echo "Completed at $(date)" | tee -a "$LOG_FILE"
