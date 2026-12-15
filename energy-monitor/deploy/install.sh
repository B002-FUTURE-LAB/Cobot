#!/usr/bin/env bash
# Installs the logger as a systemd service on a Linux desktop/Raspberry Pi.
# Run from the repository folder:  bash deploy/install.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
SERVICE=shelly-energy

echo "Repository: $DIR"
echo "Runs as:    $RUN_USER"

# 1. Python 3.8+
if ! command -v python3 >/dev/null; then
  echo "python3 not found. Install it first, e.g.: sudo apt install python3" >&2
  exit 1
fi
python3 - <<'PY' || { echo "Python 3.8 or newer is required" >&2; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)
PY
echo "Python:     $(python3 --version)"

# 2. settings file
if [ ! -f "$DIR/shelly.env" ]; then
  cp "$DIR/shelly.env.example" "$DIR/shelly.env"
  chmod 600 "$DIR/shelly.env"
  echo
  echo "Created shelly.env. Set your plugs (SHELLY_PLUG_1, SHELLY_PLUG_2) and the price, then run: bash deploy/install.sh"
  echo "  nano $DIR/shelly.env"
  exit 0
fi
mkdir -p "$DIR/data"

# 3. quick check that the plugs answer
DEMO="$(grep -E '^SHELLY_DEMO=' "$DIR/shelly.env" | cut -d= -f2- | tr -d '"'"'"' ')"
if [ "${DEMO:-0}" != "1" ]; then
  PLUGS="$(grep -E '^SHELLY_PLUG_[0-9]+=' "$DIR/shelly.env" || true)"
  [ -z "$PLUGS" ] && PLUGS="$(grep -E '^SHELLY_IP=.+' "$DIR/shelly.env" | sed 's/^SHELLY_IP=/SHELLY_PLUG_1=Plug 1,/' || true)"
  if [ -z "$PLUGS" ]; then
    echo "No plugs set in shelly.env (SHELLY_PLUG_1=Name,IP). Edit it and run this script again." >&2
    exit 1
  fi
  while IFS= read -r line; do
    key="${line%%=*}"; val="${line#*=}"; ip="${val##*,}"; name="${val%,*}"
    ip="$(echo "$ip" | tr -d '"'"'"' ')"
    if python3 -c "import urllib.request; urllib.request.urlopen('http://$ip/rpc/PM1.GetStatus?id=0', timeout=4)" 2>/dev/null; then
      echo "Plug:       $name ($ip) reachable"
    else
      echo "Plug:       $name ($ip) NOT reachable right now (wrong IP, other network, or password set)."
      echo "            The service keeps retrying, so you can fix this later."
    fi
  done <<< "$PLUGS"
fi

# 4. systemd service
sed -e "s|__USER__|$RUN_USER|g" -e "s|__DIR__|$DIR|g" "$DIR/deploy/shelly-energy.service" \
  | sudo tee /etc/systemd/system/$SERVICE.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now $SERVICE
sleep 2
sudo systemctl --no-pager --lines=5 status $SERVICE || true

# 5. firewall (only if ufw is active)
PORT="$(grep -E '^SHELLY_PORT=' "$DIR/shelly.env" | cut -d= -f2- | tr -d ' ')"
PORT="${PORT:-8080}"
if command -v ufw >/dev/null && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow from 192.168.0.0/16 to any port "$PORT" proto tcp comment "Shelly dashboard" >/dev/null
  echo "Firewall:   opened port $PORT for the local network"
fi

# 6. shortcuts: command, app icon, Downloads starter (only on a desktop session)
if [ -n "${SUDO_USER:-}" ]; then
  echo "Shortcuts:  skipped (run without sudo, then: bash deploy/install_shortcuts.sh)"
else
  bash "$DIR/deploy/install_shortcuts.sh" | sed 's/^/            /' || true
fi

HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "Done. Combined dashboard: http://localhost:$PORT  (other devices: http://${HOST_IP:-<this-pc-ip>}:$PORT)"
echo "      Single plugs:       http://localhost:$PORT/plug/p1, /plug/p2, ..."
echo "Open:   shelly_dashboard   (or the shelly_dashboard app / icon)"
echo "Logs:   journalctl -u $SERVICE -f"
echo "Update: bash deploy/update.sh"
