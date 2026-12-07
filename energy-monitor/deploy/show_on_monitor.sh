#!/usr/bin/env bash
# Opens the energy dashboard full screen on this computer's monitor.
#
#   bash deploy/show_on_monitor.sh                  combined dashboard
#   bash deploy/show_on_monitor.sh /plug/p1         one plug
#   bash deploy/show_on_monitor.sh "/?rotate=30"    switch between all dashboards every 30 s
#   bash deploy/show_on_monitor.sh --autostart [page]   also open it after every login
#   bash deploy/show_on_monitor.sh --remove-autostart
#
# Leave full screen with Alt+F4 (or F11 in Firefox).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUTOSTART_FILE="$HOME/.config/autostart/shelly-energy-dashboard.desktop"

MODE=open; PAGE="/"
for arg in "$@"; do
  case "$arg" in
    --autostart) MODE=autostart ;;
    --remove-autostart) MODE=remove ;;
    /*) PAGE="$arg" ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

if [ "$MODE" = remove ]; then
  rm -f "$AUTOSTART_FILE"; echo "Autostart removed."; exit 0
fi

if [ "$MODE" = autostart ]; then
  mkdir -p "$(dirname "$AUTOSTART_FILE")"
  cat > "$AUTOSTART_FILE" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Energy dashboard
Comment=Shows the Shelly energy dashboard full screen
Exec=bash "$DIR/deploy/show_on_monitor.sh" "$PAGE"
X-GNOME-Autostart-enabled=true
DESKTOP
  echo "Autostart set: the dashboard ($PAGE) opens full screen after every login."
  # keep the screen on (GNOME/Ubuntu); harmless elsewhere
  if command -v gsettings >/dev/null; then
    gsettings set org.gnome.desktop.session idle-delay 0 2>/dev/null || true
    gsettings set org.gnome.desktop.screensaver lock-enabled false 2>/dev/null || true
    echo "Screen blanking and screen lock turned off for this user."
  fi
fi

PORT="$(grep -E '^SHELLY_PORT=' "$DIR/shelly.env" 2>/dev/null | cut -d= -f2- | tr -d ' "' || true)"
URL="http://localhost:${PORT:-8080}$PAGE"

# wait up to 60 s for the logger (useful right after boot)
for _ in $(seq 1 60); do
  python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:${PORT:-8080}/api/config', timeout=1)" 2>/dev/null && break
  sleep 1
done

for b in chromium-browser chromium google-chrome google-chrome-stable; do
  if command -v "$b" >/dev/null; then
    exec "$b" --kiosk --noerrdialogs --disable-infobars --no-first-run \
      --user-data-dir="$HOME/.config/shelly-dashboard-browser" "$URL" >/dev/null 2>&1
  fi
done
if command -v firefox >/dev/null; then
  exec firefox --kiosk "$URL" >/dev/null 2>&1
fi
echo "No browser found. Install one with: sudo apt install chromium-browser   (or firefox)" >&2
exit 1
