#!/usr/bin/env bash
set -euo pipefail

# Usage: ./scripts/runner.sh 300
# Runs the TCAM collection every N seconds

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <interval_seconds>"
  echo "Example: $0 300   # Run every 300 seconds (5 minutes)"
  exit 1
fi

INTERVAL="$1"

if ! [[ "$INTERVAL" =~ ^[0-9]+$ ]] || [[ "$INTERVAL" -le 0 ]]; then
  echo "ERROR: Interval must be an integer greater than 0 (seconds)"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$REPO_DIR/.venv/bin/python}"
SCRIPT="$REPO_DIR/scripts/collect_pyats_command.py"
INVENTORY="$REPO_DIR/inventories/switches.example.yaml"
ENV_FILE="$REPO_DIR/influx.env"

if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi

if [[ -z "${PYTHON_BIN:-}" ]]; then
  echo "ERROR: Python interpreter not found. Set PYTHON_BIN or install python3."
  exit 1
fi

# Source the environment file (must be created from influx.env.example)
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: $ENV_FILE not found. Please create it from influx.env.example"
  exit 1
fi
source "$ENV_FILE"

echo "Starting TCAM collection runner (interval: ${INTERVAL}s)"
echo "Press Ctrl+C to stop"

# Trap Ctrl+C to exit cleanly
trap 'echo ""; echo "Runner stopped"; exit 0' INT

while true; do
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] Running collection..."
  
  if "$PYTHON_BIN" "$SCRIPT" \
    --inventory "$INVENTORY" \
    --no-output \
    --influx-write \
    --influx-url "$INFLUX_URL" \
    --influx-org "$INFLUX_ORG" \
    --influx-bucket "$INFLUX_BUCKET" \
    --influx-token "$INFLUX_TOKEN"
  then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Collection succeeded. Next run in ${INTERVAL}s"
  else
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Collection failed (exit code: $?)"
  fi
  
  sleep "$INTERVAL"
done
