#!/usr/bin/env bash
# Installs the Garmin -> Google Drive sync on macOS and schedules it with launchd
# (runs at 07:45 and 21:15 every day; a missed run fires when the Mac wakes).
# Run from the folder containing garmin_sync.py:  bash install.sh
#
# Optional settings (environment variables):
#   GARMIN_SYNC_OUT=/path/to/folder   where to write data (default: My Drive/Ironman in Google Drive)
#   GARMIN_SYNC_SINCE=YYYY-MM-DD      first-run backfill start (default: 30 days ago)
set -euo pipefail

APP_DIR="$HOME/.garmin-sync"           # venv + log
SCRIPT="$(cd "$(dirname "$0")" && pwd)/garmin_sync.py"  # run in place, so edits apply on the next run
KEY_FILE="$HOME/.config/garmin/connect-personal-api-key"
LABEL="com.garmin-sync"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SINCE="${GARMIN_SYNC_SINCE:-$(date -v-30d +%F)}"
# Override with GARMIN_SYNC_OUT=/path/to/Ironman bash install.sh
if [[ -n "${GARMIN_SYNC_OUT:-}" ]]; then
  OUT_DIR="$GARMIN_SYNC_OUT"
else
  OUT_DIR=$(ls -d "$HOME"/Library/CloudStorage/GoogleDrive-*/"My Drive/Ironman" 2>/dev/null | head -1 || true)
fi

if [[ -z "$OUT_DIR" || ! -d "$OUT_DIR" ]]; then
  echo "Can't find the Ironman folder in Google Drive (${OUT_DIR:-none found})"
  echo "Either install Google Drive for desktop and create a folder called Ironman in My Drive,"
  echo "or point the sync at any folder:  GARMIN_SYNC_OUT=\"\$HOME/Garmin\" bash install.sh"
  exit 1
fi

PY=$(command -v python3.13 || command -v python3.12 || true)
if [[ -z "$PY" ]]; then
  echo "Needs Python 3.12+. Install with: brew install python@3.12"; exit 1
fi

echo "==> Creating venv in $APP_DIR"
mkdir -p "$APP_DIR"
"$PY" -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$(dirname "$SCRIPT")/requirements.txt"

if [[ ! -s "$KEY_FILE" ]]; then
  echo "==> Create a key at https://connect.garmin.com/app/settings/personalApiToken"
  echo "    Paste your Garmin Personal API key (input hidden), then Enter:"
  read -rs KEY; echo
  mkdir -p "$(dirname "$KEY_FILE")"
  umask 077; printf '%s' "$KEY" > "$KEY_FILE"; unset KEY
  chmod 600 "$KEY_FILE"
fi

echo "==> Writing $PLIST"
mkdir -p "$HOME/Library/LaunchAgents"
# Remove jobs left by older versions of this script that used a different label.
for old in "$HOME"/Library/LaunchAgents/*garmin-sync.plist; do
  [[ -e "$old" && "$old" != "$PLIST" ]] || continue
  launchctl bootout "gui/$(id -u)" "$old" 2>/dev/null || true
  rm -f "$old"
  echo "    removed old job $(basename "$old")"
done
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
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

echo "==> Backfilling from $SINCE"
"$APP_DIR/venv/bin/python" "$SCRIPT" --out "$OUT_DIR" --since "$SINCE" -v

echo
echo "Done. Files land in $OUT_DIR/garmin. Log: $APP_DIR/sync.log"
echo "Run now any time:  launchctl kickstart gui/$(id -u)/$LABEL"
