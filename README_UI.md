# Craftland Control Center UI (VPS, Termux & Desktop)

## Quick Start
- **Linux VPS / Android Termux:**
  ```bash
  bash start.sh
  ```
  (Or `python3 ui_server.py --host 0.0.0.0 --port 8765 --no-browser`)
  Open `http://<YOUR_VPS_IP>:8765` (or `http://127.0.0.1:8765` on Termux browser).
- **Windows:** Double-click `run_ui.bat` or run `python ui_server.py`.

## Features
- **ID Selection & 4-State Tracking:** Select specific IDs to launch into a Map Code; track **Available**, **In Match**, **Off**, and **Banned** IDs in real time.
- **Match Time Presets:** Quick-select `60s`, `180s`, `300s`, `600s`, `900s`, or custom match lifetime.
- **Performance:** Auto-uses `uvloop` on Linux VPS when installed (`pip install uvloop`), zero-dependency fallback on Termux/Windows.
