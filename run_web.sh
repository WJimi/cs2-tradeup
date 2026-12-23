#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PY_BIN="python3"
if [[ -x ".venv/bin/python" ]]; then
  PY_BIN=".venv/bin/python"
fi
PYTHONPATH=src exec "$PY_BIN" -m cs2_tradeup web --db "${1:-forge.db}" --host 127.0.0.1 --port "${2:-8765}"
