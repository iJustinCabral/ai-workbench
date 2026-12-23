#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UID_NUM="$(id -u)"

echo "=== AI Workbench Installer ==="
echo "Repo directory: $REPO_DIR"

# 1. Verify required system tools
MISSING=()
for bin in python3 ffmpeg arecord v4l2-ctl; do
  command -v "$bin" >/dev/null 2>&1 || MISSING+=("$bin")
done
if [ "${#MISSING[@]}" -gt 0 ]; then
  echo "Missing required system packages for: ${MISSING[*]}"
  echo "Install them first on Debian / Raspberry Pi OS with:"
  echo "  sudo apt-get update && sudo apt-get install -y python3-venv python3-libevdev ffmpeg v4l-utils alsa-utils"
  exit 1
fi

if ! python3 -c "import libevdev" 2>/dev/null; then
  echo "Missing python3-libevdev. Install with: sudo apt-get install -y python3-libevdev"
  exit 1
fi

# 2. Check user groups for direct camera / mic / foot-pedal access
for grp in input video audio; do
  if ! id -nG "$USER" | grep -qw "$grp"; then
    echo "Warning: user '$USER' is not in group '$grp'. Run: sudo usermod -aG input,video,audio $USER (then log out/in)."
  fi
done

# 3. Create venv & install Python dependencies
if [ ! -d "$REPO_DIR/.venv" ]; then
  echo "Creating Python virtual environment..."
  python3 -m venv --system-site-packages "$REPO_DIR/.venv"
fi
echo "Installing Python dependencies (pywhispercpp, piper-tts, qrcode, Pillow)..."
"$REPO_DIR/.venv/bin/pip" install --upgrade -r "$REPO_DIR/requirements.txt"

# 4. Pre-download local Whisper + Piper models if missing
mkdir -p "$REPO_DIR/models/whisper" "$REPO_DIR/models/piper"
if [ ! -f "$REPO_DIR/models/whisper/ggml-base.en-q5_1.bin" ]; then
  echo "Downloading whisper.cpp base.en-q5_1 model (~57 MB)..."
  "$REPO_DIR/.venv/bin/python3" -c "
from pywhispercpp.model import Model
Model('base.en-q5_1', models_dir='$REPO_DIR/models/whisper', print_realtime=False, print_progress=False)
"
fi
if [ ! -f "$REPO_DIR/models/piper/en_US-lessac-medium.onnx" ]; then
  echo "Downloading Piper TTS en_US-lessac-medium voice (~63 MB)..."
  "$REPO_DIR/.venv/bin/python3" -m piper_tts.download_voices --download-dir "$REPO_DIR/models/piper" en_US-lessac-medium
fi

# 5. Seed user config if not already present
mkdir -p "$HOME/.config/workbench-ai" "$HOME/bin" "$HOME/workbench_captures"
if [ ! -f "$HOME/.config/workbench-ai/config.json" ]; then
  cp "$REPO_DIR/config.example.json" "$HOME/.config/workbench-ai/config.json"
  echo "Created default config at $HOME/.config/workbench-ai/config.json"
fi

# 6. Link CLI helpers into ~/bin
chmod +x "$REPO_DIR/bin/workbench-av" "$REPO_DIR/bin/workbench-ai" "$REPO_DIR/server.py"
ln -sf "$REPO_DIR/bin/workbench-av" "$HOME/bin/workbench-av"
ln -sf "$REPO_DIR/bin/workbench-ai" "$HOME/bin/workbench-ai"

# 7. Install global Antigravity skill
mkdir -p "$HOME/.gemini/config/skills/workbench-av"
cp "$REPO_DIR/skills/workbench-av/SKILL.md" "$HOME/.gemini/config/skills/workbench-av/SKILL.md"

# 8. Install & enable systemd user service
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/workbench-ai.service" <<EOF
[Unit]
Description=AI Workbench Computer (Web Dashboard + 3-Pedal Foot Switch + Whisper + Piper TTS)
After=graphical-session.target network-online.target pipewire.service

[Service]
Type=simple
WorkingDirectory=$REPO_DIR
Environment=PATH=$HOME/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=XDG_RUNTIME_DIR=/run/user/$UID_NUM
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$UID_NUM/bus
Environment=PYTHONUNBUFFERED=1
ExecStart=$REPO_DIR/.venv/bin/python3 $REPO_DIR/server.py serve
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

# 9. Install XDG autostart entry to open dashboard on desktop login
mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/workbench-ai-display.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=AI Workbench Computer
Comment=Launch AI Workbench Dashboard fullscreen on boot
Exec=$HOME/bin/workbench-ai autostart
Terminal=false
X-GNOME-Autostart-enabled=true
EOF

systemctl --user daemon-reload
systemctl --user enable --now workbench-ai.service

echo
echo "=== AI Workbench Installed! ==="
echo "  Dashboard : http://127.0.0.1:8765"
echo "  Open UI   : $HOME/bin/workbench-ai open"
echo "  Config    : $HOME/.config/workbench-ai/config.json"
echo "  Next step : Open the dashboard and click 'Calibrate' to map your 3 foot pedals."
