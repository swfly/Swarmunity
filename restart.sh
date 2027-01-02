#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python run.py --restart --no-browser "$@"
elif command -v python3 >/dev/null 2>&1; then
  exec python3 run.py --restart --no-browser "$@"
else
  exec python run.py --restart --no-browser "$@"
fi
