#!/bin/bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
if [[ -f .env ]]; then
    set -a
    source .env
    set +a
fi
exec "${PYTHON_BIN:-$SCRIPT_DIR/venv/bin/python}" "$SCRIPT_DIR/quote_bot.py"
