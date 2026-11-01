#!/bin/bash
# Installs the Evrit watcher as a launchd agent (auto-start at login).
#
#   ./contrib/install_service.sh
#
# Copies evrit.py to ~/.local/bin/evrit and registers the launchd agent so
# that newly-downloaded books are decrypted automatically.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_DIR/evrit.py"
DEST="$HOME/.local/bin/evrit"
PLIST="$HOME/Library/LaunchAgents/com.evrit.watch.plist"
PY="$(command -v python3)"

mkdir -p "$HOME/.local/bin" "$HOME/Library/LaunchAgents" "$HOME/.config/evrit"
cp "$SRC" "$DEST"
chmod +x "$DEST"

cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.evrit.watch</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>-u</string>
        <string>$DEST</string>
        <string>watch</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>$HOME/.config/evrit/watch.log</string>
    <key>StandardErrorPath</key>
    <string>$HOME/.config/evrit/watch.err</string>
</dict>
</plist>
PLIST_EOF

launchctl bootout gui/"$(id -u)"/com.evrit.watch 2>/dev/null || true
launchctl bootstrap gui/"$(id -u)" "$PLIST"

echo "Installed. Next, run: python3 evrit.py setup   (enter deviceID + sid once)"
