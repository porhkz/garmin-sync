#!/usr/bin/env bash
# Installs the Garmin -> Google Drive sync on macOS and schedules it with launchd
# (runs at 07:45 and 21:15 every day; a missed run fires when the Mac wakes).
# Run from the folder containing garmin_sync.py:  bash install.sh
set -euo pipefail

APP_DIR="$HOME/.garmin-sync"           # venv + log
SCRIPT="$(cd "$(dirname "$0")" && pwd)/garmin_sync.py"  # run in place, so edits apply on the next run
KEY_FILE="$HOME/.config/garmin/connect-personal-api-key"
PLIST="$HOME/Library/LaunchAgents/com.will.garmin-sync.plist"
# Override with GARMIN_SYNC_OUT=/path/to/Ironman bash install.sh
if [[ -n "${GARMIN_SYNC_OUT:-}" ]]; then
  OUT_DIR="$GARMIN_SYNC_OUT"
else
  OUT_DIR=$(ls -d "$HOME"/Library/CloudStorage/GoogleDrive-*/"My Drive/Ironman" 2>/dev/null | head -1 || true)
fi

if [[ -z "$OUT_DIR" || ! -d "$OUT_DIR" ]]; then
  echo "Can't find the Ironman folder in Google Drive (${OUT_DIR:-none found})"
  echo "Install/sign in to Google Drive for desktop, or set GARMIN_SYNC_OUT to your Ironman folder."
  exit 1
fi

PY=$(command -v python3.13 || command -v python3.12 || true)
if [[ -z "$PY" ]]; then
  echo "Needs Python 3.12+. Install with: brew install python@3.12"; exit 1
fi

echo "==> Creating venv in $APP_DIR"
mkdir -p "$APP_DIR"
"$PY" -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip garmin-connect-personal-api-python

if [[ ! -s "$KEY_FILE" ]]; then
  echo "==> Paste your Garmin Personal API key (input hidden), then Enter:"
  read -rs KEY; echo
  mkdir -p "$(dirname "$KEY_FILE")"
  umask 077; printf '%s' "$KEY" > "$KEY_FILE"; unset KEY
  chmod 600 "$KEY_FILE"
fi

echo "==> Writing $PLIST"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.will.garmin-sync</string>
  <key>ProgramArguments</key><array>
    <string>$APP_DIR/venv/bin/python</string>
    <string>$SCRIPT</string>
    <string>--out</string><string>$OUT_DIR</string>
    <string>-v</string>
  </array>
  <key>StartCalendarInterval</key><array>
    <dict><key>Hour</key><integer>7</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Hour</key><integer>21</integer><key>Minute</key><integer>15</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$APP_DIR/sync.log</string>
  <key>StandardErrorPath</key><string>$APP_DIR/sync.log</string>
</dict></plist>
EOF

launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo "==> Backfilling from 2 Nov 2026 (plan start)"
"$APP_DIR/venv/bin/python" "$SCRIPT" --out "$OUT_DIR" --since 2026-11-02 -v

echo
echo "Done. Files land in Ironman/garmin in Drive. Log: $APP_DIR/sync.log"
echo "Run now any time:  launchctl kickstart gui/$(id -u)/com.will.garmin-sync"
