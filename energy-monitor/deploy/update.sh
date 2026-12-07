#!/usr/bin/env bash
# Pulls the newest version from GitHub and restarts the service.
# Your data (data/) and settings (shelly.env) are not touched.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"
git pull --ff-only
python3 -m py_compile shelly_dashboard.py
sudo systemctl restart shelly-energy
sleep 2
sudo systemctl --no-pager --lines=5 status shelly-energy || true
