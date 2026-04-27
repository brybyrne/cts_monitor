#!/usr/bin/env bash
set -euo pipefail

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

"$PYTHON_BIN" "$SCRIPT" \
  --inventory "$INVENTORY" \
  --no-output \
  --influx-write \
  --influx-url "$INFLUX_URL" \
  --influx-org "$INFLUX_ORG" \
  --influx-bucket "$INFLUX_BUCKET" \
  --influx-token "$INFLUX_TOKEN"
