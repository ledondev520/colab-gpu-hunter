#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG_PATH="${1:-${REPO_DIR}/config.json}"
LABEL="local.colab-gpu-hunter"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
PY_BIN="$(command -v python3)"
LOG_DIR="${HOME}/.config/colab-gpu-hunter"

if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "Error: config file not found at ${CONFIG_PATH}"
  echo "Copy config.example.json to config.json first."
  exit 1
fi

mkdir -p "$(dirname "$PLIST_PATH")" "$LOG_DIR"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>WorkingDirectory</key>
  <string>${REPO_DIR}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PY_BIN}</string>
    <string>-m</string>
    <string>colab_hunter</string>
    <string>--config</string>
    <string>${CONFIG_PATH}</string>
    <string>hunt</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>30</integer>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/hunter.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/hunter.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
echo "Installed and started LaunchAgent: ${LABEL}"
echo "Plist: ${PLIST_PATH}"
echo "Logs : ${LOG_DIR}/hunter.log"
