---
name: workbench-av
description: >-
  See the electronics workbench with the overhead USB webcam, listen through the
  USB microphone, and update the live AI Workbench dashboard (project checklist,
  specs, and Generative UI panel). Use whenever the user asks you to look at the
  workbench, inspect a circuit/board/part, record a demo clip, listen to the mic,
  or update the bench display.
---

# AI Workbench Camera, Mic & Live Dashboard Skill

This machine runs **AI Workbench** (`workbench-av` + `workbench-ai`), providing an overhead camera, USB microphone, 3-pedal foot switch, and a live 1080p bench dashboard.

## Common Workflows

Save temporary captures in the current conversation's scratch directory (`<appDataDir>/brain/<conversation-id>/scratch/`) unless the user specifies another path.

### 1. Look at the Workbench
Capture a crisp 1080p snapshot (automatically rotated per `~/.config/workbench-ai/config.json`), then open it with `read_file` (`MediaResolution: "high"`):

```bash
workbench-av snap <scratch_dir>/workbench.jpg
```

### 2. Listen to the USB Mic
Record a WAV clip (default 5 seconds) and inspect it with `read_file`:

```bash
workbench-av listen <scratch_dir>/mic.wav --seconds 5
```

### 3. Record a Synchronized Video + Audio Clip
Capture both overhead video and USB mic audio into an MP4, then view/listen with `read_file`:

```bash
workbench-av clip <scratch_dir>/workbench_clip.mp4 --seconds 5
```

### 4. Check Status or Adjust Mic Gain
```bash
workbench-av status
workbench-av mic-gain 85%
workbench-av test <scratch_dir>/av_test
```

### 5. Live Bench Dashboard & 3-Pedal Controls (`workbench-ai`)
- **Left pedal (tap)**: Snaps a 1080p overhead photo into `~/workbench_captures/` and stages it.
- **Center pedal (hold-to-talk)**: Records from the USB mic while held, transcribes locally with `whisper.cpp`, and stages the spoken prompt.
- **Right pedal (tap)**: Sends the staged photo/voice to the AI agent, or advances the active checklist step when idle.
- **Phone Macro Cam (`/phone`)**: Uploads close-up phone photos straight into the staged turn.
- **Live `dotplan.sh` Panel**: Watches `plan.txt` live on the bench display (and exposes `dotplan mcp` tools when configured so the user can voice-log `* done`, `- todo`, `+ fix`, notes, and `push`).

When a prompt includes photo paths under `~/workbench_captures/`, inspect them immediately with `read_file` (`MediaResolution: "high"`).
When updating the live dashboard during a workbench session, edit the active `state/project.json` (`title`, `summary`, `steps`, `specs`) and `state/ui_card.html` (clean dark/terminal-friendly HTML/SVG diagrams, pinout tables, calculators — avoid hardcoding bright light backgrounds so it adapts cleanly to P31 Green / Amber CRT themes).
