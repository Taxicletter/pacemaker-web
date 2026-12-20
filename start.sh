#!/usr/bin/env bash
set -euo pipefail
dir="$(dirname "$(readlink -f "$0")")"
if [ ! -x "$dir/.venv/bin/python" ]; then
    echo "Run ./install.sh first."
    exit 1
fi
exec "$dir/.venv/bin/python" "$dir/pacemaker_web.py" "$@"
