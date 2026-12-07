#!/usr/bin/env bash
# Removes the service. Keeps the repository, settings and data.
set -euo pipefail
sudo systemctl disable --now shelly-energy || true
sudo rm -f /etc/systemd/system/shelly-energy.service
sudo systemctl daemon-reload
echo "Service removed. Data is still in $(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/data"
