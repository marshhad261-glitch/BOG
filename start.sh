#!/usr/bin/env bash
set -e
echo "=== Craftland Control Center (VPS / Termux) ==="
python3 ui_server.py --host 0.0.0.0 --port 8765 --no-browser
