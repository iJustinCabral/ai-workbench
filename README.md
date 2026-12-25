# AI Workbench

A hands-free **Raspberry Pi 5 AI Computer** for electronics and physical workbench projects—inspired by Ben Thompson's December 2026 *Stratechery* essay **"AI Computers."**

Plug in an overhead webcam, a USB microphone, a 3-pedal USB foot switch, and a monitor. Step on pedals while your hands stay on the soldering iron, multimeter probes, or calipers.

## Features

- **Hands-Free 3-Pedal Workflow** (direct Linux `evdev` grab—no keyboard focus or X11/Wayland key-injection hacks needed):
  - **Left Pedal (tap):** Captures a 1080p overhead workbench photo (with configurable rotation) and stages it for your next prompt.
  - **Center Pedal (hold-to-talk):** Records from your USB mic while held, transcribes locally with **`whisper.cpp`** (`base.en-q5_1`), and stages your spoken prompt.
  - **Right Pedal (tap):** Sends your staged photo(s) + voice prompt to your AI agent—or, when nothing is staged, **checks off the current project step and advances to the next step**.
- **1080p Retro Terminal Bench Dashboard** (`http://127.0.0.1:8765` + LAN sync for OBS / phones / tablets / TVs):
  - **1970s/80s CRT Hacker Themes** (live switchable & saved in `config.json`): **P31 Green Phosphor CRT** (default), **P3 Amber Phosphor CRT**, **DEC 1981 Dual-Tone Terminal**, and **Modern Slate**, with toggleable subtle CRT scanlines & phosphor bloom (`CRT: ON/OFF`).
  - **Live [`dotplan.sh`](https://dotplan.sh) Integration:** Displays your Carmack-style plain-text `plan.txt` live on the bench display & OBS stream (`*` done, `-` todo, `+` fix, notes), supports one-click resolve/log/undo/git-push, auto-logs completed workbench checklist steps, and hooks into `dotplan mcp` for voice commands.
  - Large bench-readable conversation feed with inline photo thumbnails.
  - **Live Project Checklist & Specs Log** maintained collaboratively by you and the AI agent (`state/project.json`).
  - **Theme-Synced Generative UI Panel** (`state/ui_card.html`) where the AI renders on-demand pinout tables, SVG wiring diagrams, calculators, and quick references that automatically inherit the active CRT theme.
  - **Project Switcher Drawer** to archive, resume, and jump between multiple builds.
- **Local Neural Voice Replies (`Piper TTS`):** Speaks concise summaries and announces the next checklist step out loud (~0.4s local synthesis on Pi 5) and **auto-interrupts** the instant you step on any pedal.
- **Phone Macro Camera Companion (`/phone` + Scannable QR Code):** Scan the QR code on your bench display with your phone to shoot macro close-ups of tiny IC markings, resistor bands, or underside solder joints directly into the active session.
- **Live Overhead Viewfinder + Drag-to-Crop Macro Inspection:** Toggle live MJPEG preview to line up boards under the lens (automatically yields for full 1080p pedal snaps), or click any captured photo and drag a box to stage a 1:1 full-resolution crop.
- **Pluggable AI CLI Backend:** Defaults to Antigravity (`agy`), with built-in support for `claude` or custom CLI agents in `~/.config/workbench-ai/config.json`.
- **Boot-to-Dashboard:** Auto-starts the background service (`systemd --user`) and opens the fullscreen dashboard on login.

## Hardware Setup (Bill of Materials)

Tested on **Raspberry Pi 5 (8 GB RAM)** running Raspberry Pi OS (Debian Trixie, Wayland/`labwc`):

| Component | Example Hardware | Notes |
| :--- | :--- | :--- |
| Computer | Raspberry Pi 5 (8 GB) | Runs `whisper.cpp` + `Piper TTS` locally with ~7 GB free |
| Overhead Webcam | Logitech C920 PRO HD (or any UVC webcam) | Set `"camera_rotation": 180` in config if mounted inverted |
| USB Microphone | 360° USB conference mic (TI PCM2912A or any USB mic) | Auto-detected; prefers dedicated USB mics over webcam mics |
| 3-Pedal Foot Switch | PCsensor FS3-P / Kinesis Savanta | Auto-detected under `/dev/input/by-id/`; calibrated live in browser |
| Bench Display | Any 1080p HDMI monitor | Opens fullscreen in Chromium on boot |

## Quick Start

### 1. System Prerequisites (Raspberry Pi OS / Debian)

```bash
sudo apt-get update
sudo apt-get install -y git python3-venv python3-libevdev ffmpeg v4l-utils alsa-utils
```

Make sure your user belongs to `input`, `video`, and `audio` (default on Raspberry Pi OS):

```bash
sudo usermod -aG input,video,audio "$USER"
```

Install and sign into your AI CLI agent (default: [Antigravity CLI](https://antigravity.google) `agy`, or set `"agent_backend": "claude"` in config).

### 2. Clone & Run Installer

```bash
git clone https://github.com/iJustinCabral/ai-workbench.git ~/ai-workbench
cd ~/ai-workbench
./install.sh
```

`install.sh` creates `.venv`, installs Python dependencies (`pywhispercpp`, `piper-tts`, `qrcode`, `Pillow`), downloads the local Whisper (~57 MB) and Piper (~63 MB) models, links `~/bin/workbench-ai` and `~/bin/workbench-av`, installs the Antigravity skill, and enables `workbench-ai.service` + boot-to-dashboard autostart.

### 3. Open & Calibrate Your 3 Pedals

```bash
~/bin/workbench-ai open
```

1. Click **Calibrate** in the top-right corner of the dashboard and step on **Left → Center → Right** once.
2. If your overhead webcam is mounted upside down, set `"camera_rotation": 180` in `~/.config/workbench-ai/config.json` and run `~/bin/workbench-ai restart`.
3. Click **📱 Phone Cam** to scan the QR code from your phone for instant macro close-ups.

## Configuration

User configuration lives outside the repo at `~/.config/workbench-ai/config.json` (see [`config.example.json`](config.example.json)):

- `camera_rotation`: `0`, `90`, `180`, or `270` degrees.
- `camera_device` / `mic_device`: `"auto"` (default) or explicit `/dev/v4l/by-id/...` / `plughw:CARD=...,DEV=0`.
- `theme`: `"p31-green"` (default), `"amber-crt"`, `"dec-modern"`, or `"slate-modern"`.
- `crt_fx`: `true` / `false` (toggle subtle scanlines & phosphor bloom).
- `dotplan_enabled` / `dotplan_auto_log_steps` / `dotplan_plan_path`: Control [`dotplan.sh`](https://dotplan.sh) live panel and automatic logging of completed workbench steps.
- `whisper_model`: `"base.en-q5_1"` (default, fast & accurate on Pi 5) or `"tiny.en-q5_1"` for even lower latency.
- `tts_enabled` / `sound_cues`: Toggle Piper spoken replies and hardware pedal chimes.
- `agent_backend`: `"agy"` (default) or `"claude"`.

## CLI Commands

```bash
workbench-ai open          # Open fullscreen dashboard in Chromium
workbench-ai status        # Check background service status
workbench-ai restart       # Restart service after editing config.json
workbench-ai logs          # Tail live service logs
workbench-ai calibrate     # Calibrate pedals from terminal

workbench-av status        # Inspect detected camera & USB mic
workbench-av snap out.jpg  # Capture a 1080p rotated workbench photo
workbench-av listen out.wav -s 5
workbench-av mic-gain 85%  # Adjust USB mic capture gain
workbench-av test          # End-to-end camera + mic + A/V clip self-test
```

## OBS / Streaming Tip

Because the dashboard runs on your LAN (`http://<pi-ip>:8765`), you can drop it straight into **OBS Studio** on a separate streaming machine (e.g., Mac Studio) as a `1920×1080` **Browser Source**—zero capture cards required.

## Privacy Note

Personal workbench photos (`~/workbench_captures/`), active project conversations (`state/`), downloaded models (`models/`), `.venv/`, and `~/.config/workbench-ai/config.json` are excluded via `.gitignore` and never committed.

## License

MIT
