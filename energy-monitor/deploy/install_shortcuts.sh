#!/usr/bin/env bash
# Creates the "shelly_dashboard" shortcuts for the current user:
#   - command  shelly_dashboard       (terminal, and Alt+F2 "Run a command")
#   - app      shelly_dashboard       (app menu, can be pinned to the dock)
#   - starter  ~/Downloads/shelly_dashboard.sh
#   - icon     on the Desktop (if a Desktop folder exists)
# All of them open the dashboard full screen without blocking a terminal.
#
#   bash deploy/install_shortcuts.sh            create / refresh
#   bash deploy/install_shortcuts.sh --remove   remove them again
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME=shelly_dashboard
BIN="$HOME/.local/bin/$NAME"
APP="$HOME/.local/share/applications/$NAME.desktop"
ICON="$DIR/deploy/$NAME.svg"
DL_DIR="$(xdg-user-dir DOWNLOAD 2>/dev/null || echo "$HOME/Downloads")"
DESK_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
STARTER="$DL_DIR/$NAME.sh"
DESK="$DESK_DIR/$NAME.desktop"
MARK="# shelly_dashboard: ~/.local/bin on PATH"

if [ "${1:-}" = "--remove" ]; then
  rm -f "$BIN" "$APP" "$STARTER" "$DESK"
  sed -i "/alias $NAME=/d" "$HOME/.bashrc" 2>/dev/null || true
  echo "Removed the $NAME command, app, Downloads starter and Desktop icon."
  exit 0
fi

# 1. command in ~/.local/bin (works in every terminal and in Alt+F2)
mkdir -p "$(dirname "$BIN")"
cat > "$BIN" <<SCRIPT
#!/usr/bin/env bash
# Opens the Shelly energy dashboard full screen. Close it with Alt+F4.
# The logger itself always keeps running in the background.
setsid -f bash "$DIR/deploy/show_on_monitor.sh" "\$@" >/dev/null 2>&1
SCRIPT
chmod +x "$BIN"
# an older alias with the same name is no longer needed
sed -i "/alias $NAME=/d" "$HOME/.bashrc" 2>/dev/null || true
# make sure ~/.local/bin is on PATH in new terminals
if ! grep -qF "$MARK" "$HOME/.bashrc" 2>/dev/null; then
  printf '\n%s\ncase ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) PATH="$HOME/.local/bin:$PATH" ;; esac\n' "$MARK" >> "$HOME/.bashrc"
fi

# 2. app in the app menu
mkdir -p "$(dirname "$APP")"
cat > "$APP" <<DESKTOP
[Desktop Entry]
Type=Application
Name=$NAME
GenericName=Energy dashboard
Comment=Energy consumption of the Learning Factory line (Shelly Plug PM Gen3)
Exec=$BIN
Icon=$ICON
Terminal=false
Categories=Utility;
Keywords=shelly;energy;dashboard;power;
DESKTOP
chmod +x "$APP"
update-desktop-database "$(dirname "$APP")" >/dev/null 2>&1 || true

# 3. starter in Downloads
mkdir -p "$DL_DIR"
cat > "$STARTER" <<SCRIPT
#!/usr/bin/env bash
# Double-click (or right-click > Run as a Program) to open the energy dashboard.
exec "$BIN"
SCRIPT
chmod +x "$STARTER"

# 4. icon on the Desktop
if [ -d "$DESK_DIR" ]; then
  cp "$APP" "$DESK"
  chmod +x "$DESK"
  gio set "$DESK" metadata::trusted true >/dev/null 2>&1 || true
fi

echo "Shortcuts created:"
echo "  command : $NAME   (open a NEW terminal the first time)"
echo "  app     : press the Super key, type $NAME"
echo "  starter : $STARTER"
[ -d "$DESK_DIR" ] && echo "  desktop : $DESK  (if it shows a red cross: right-click > Allow Launching)"
