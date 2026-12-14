#!/usr/bin/env bash
# One-time installer: start the Scholar reviewer at login, add it to the app menu, and start it now.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=8766  # not 8765: AnkiConnect uses that

mkdir -p "$HOME/.config/autostart" "$HOME/.local/share/applications"
chmod +x "$DIR/launch.sh"

cat > "$HOME/.config/autostart/scholar-reviewer.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Scholar Reviewer (background)
Comment=Runs the local Google Scholar reviewer and its daily Gmail scan
Exec="$DIR/launch.sh" --no-browser
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF

cat > "$HOME/.local/share/applications/scholar-reviewer.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Scholar Reviewer
Comment=Review papers from your Google Scholar alerts
Exec="$DIR/launch.sh"
Icon=accessories-dictionary
Terminal=false
Categories=Education;
EOF

# Desktop icon (GNOME needs it executable and marked trusted to launch on double-click).
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
if [ -d "$DESKTOP_DIR" ]; then
  cp "$HOME/.local/share/applications/scholar-reviewer.desktop" "$DESKTOP_DIR/scholar-reviewer.desktop"
  chmod +x "$DESKTOP_DIR/scholar-reviewer.desktop"
  gio set "$DESKTOP_DIR/scholar-reviewer.desktop" metadata::trusted true 2>/dev/null || true
fi

# Start it now unless it's already running.
if ! (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
  cd "$DIR"
  setsid nohup "$DIR/launch.sh" --no-browser < /dev/null > /dev/null 2>&1 &
  sleep 1
fi

if (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
  echo "OK: Scholar Reviewer is running at http://127.0.0.1:$PORT/ and will start automatically at login."
else
  echo "FAILED to start. Last log lines:"; tail -n 20 "$DIR/server.log"; exit 1
fi
