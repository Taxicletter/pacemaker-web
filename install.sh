#!/usr/bin/env bash
# Creates a private Python environment in .venv next to this script (about 1 GB).
# Needs no root and changes nothing outside this folder, apart from pip's cache.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

missing=0
for cmd in python3 ffmpeg ffprobe findmnt udisksctl; do
    command -v "$cmd" >/dev/null || { echo "Missing: $cmd"; missing=1; }
done
if command -v python3 >/dev/null; then
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
        { echo "Python 3.10 or newer is required (found $(python3 -V))"; missing=1; }
    python3 -c 'import ensurepip, venv' 2>/dev/null ||
        { echo "Missing: Python venv module"; missing=1; }
fi
if [ "$missing" = 1 ]; then
    echo
    echo "Install the missing parts first:"
    echo "  Fedora:               sudo dnf install python3 ffmpeg-free udisks2 util-linux"
    echo "  Debian, Ubuntu, Mint: sudo apt install python3 python3-venv ffmpeg udisks2"
    exit 1
fi

python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
# The CPU build: much smaller than the default one, and no graphics card needed.
.venv/bin/python -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -c 'import flask, mutagen, numpy; from beat_this.inference import Audio2Beats'

echo
echo "Done. Start with: ./start.sh"
