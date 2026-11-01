#!/bin/bash
# Stops and removes the Evrit watcher (launchd agent + ~/.local/bin/evrit).
set -euo pipefail
launchctl bootout gui/"$(id -u)"/com.evrit.watch 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.evrit.watch.plist" "$HOME/.local/bin/evrit"
echo "Evrit watcher uninstalled."
