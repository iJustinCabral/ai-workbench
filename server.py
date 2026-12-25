#!/usr/bin/env python3
"""AI Workbench — Raspberry Pi 5 Hands-Free AI Computer Server.

Inspired by Ben Thompson's Stratechery "AI Computers" bench setup:
- Directly grabs a USB 3-pedal foot switch (evdev + EVIOCGRAB)
- Left pedal   (tap)  : Snap 1080p overhead webcam photo & stage for next turn
- Center pedal (hold) : Hold-to-talk on USB mic -> local whisper.cpp STT
- Right pedal  (tap)  : Send staged photo/voice to AI agent, OR advance active step
- Local Piper TTS     : Speaks concise replies & next steps aloud (auto-interrupts on pedal)
- Phone Companion     : /phone mobile page + QR code for macro close-up uploads
- Live Viewfinder     : Shared MJPEG stream (/api/cam/stream) that cleanly yields to 1080p snaps
- Macro Crop          : Drag-to-crop full-res pixel regions via Pillow (/api/crop)
- Project Switcher    : Archive, switch, and resume saved workbench projects & Generative UI cards
"""

import argparse
import base64
import glob
import io
import json
import math
import os
import queue
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import wave
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import libevdev
from PIL import Image, ImageOps

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATE_DIR = BASE_DIR / "state"
PROJECTS_ARCHIVE_DIR = STATE_DIR / "projects"
PROJECT_JSON = STATE_DIR / "project.json"
UI_CARD_HTML = STATE_DIR / "ui_card.html"
MODELS_ROOT = BASE_DIR / "models"
WHISPER_MODELS_DIR = MODELS_ROOT / "whisper"
PIPER_MODELS_DIR = MODELS_ROOT / "piper"
WORKBENCH_AV = BASE_DIR / "bin" / "workbench-av"
CAPTURES_DIR = Path.home() / "workbench_captures"
CONFIG_DIR = Path.home() / ".config" / "workbench-ai"
CONFIG_PATH = CONFIG_DIR / "config.json"

PEDAL_KEYWORDS = ("footswitch", "pcsensor", "kinesis", "savanta", "pedal")
VALID_THEMES = ("p31-green", "amber-crt", "dec-modern", "slate-modern")

DEFAULT_CONFIG = {
    "host": "0.0.0.0",
    "port": 8765,
    "camera_device": "auto",
    "camera_rotation": 0,
    "camera_size": "1920x1080",
    "camera_warmup": 25,
    "mic_device": "auto",
    "devices": [],
    "pedals": {
        "left": "KEY_A",
        "center": "KEY_B",
        "right": "KEY_C",
    },
    "whisper_model": "base.en-q5_1",
    "whisper_threads": 4,
    "piper_voice": "en_US-lessac-medium",
    "tts_enabled": True,
    "sound_cues": True,
    "min_voice_seconds": 0.25,
    "theme": "p31-green",
    "crt_fx": True,
    "dotplan_enabled": True,
    "dotplan_bin": "",
    "dotplan_plan_path": "",
    "dotplan_auto_log_steps": True,
    "agent_backend": "agy",
    "agent_bin": "",
    "agent_model": "",
    "agent_effort": "medium",
    "agent_mode": "auto",
}


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def audio_env() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    env["XDG_RUNTIME_DIR"] = runtime
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = Path(runtime) / "bus"
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def rotation_filter(degrees: int) -> str | None:
    if degrees == 0:
        return None
    if degrees == 180:
        return "hflip,vflip"
    if degrees == 90:
        return "transpose=1"
    if degrees == 270:
        return "transpose=2"
    return None


def find_camera_device(cfg: dict) -> str:
    override = os.environ.get("WORKBENCH_CAM") or cfg.get("camera_device")
    if override and override != "auto" and os.path.exists(override):
        return override
    cands = sorted(glob.glob("/dev/v4l/by-id/*-video-index0"))
    if cands:
        return cands[0]
    return "/dev/video0"


def find_mic_device(cfg: dict) -> str:
    override = os.environ.get("WORKBENCH_MIC") or cfg.get("mic_device")
    if override and override != "auto":
        if override.startswith(("plughw:", "hw:", "default", "pulse", "pipewire")):
            return override
        return f"plughw:CARD={override},DEV=0"
    proc = subprocess.run(["arecord", "-l"], capture_output=True, text=True)
    if proc.returncode == 0:
        matches = re.findall(r"^card\s+\d+:\s+(\S+)\s+\[([^\]]+)\]", proc.stdout, flags=re.MULTILINE)
        for card, desc in matches:
            if "webcam" not in desc.lower() and "c920" not in card.lower():
                return f"plughw:CARD={card},DEV=0"
        if matches:
            return f"plughw:CARD={matches[0][0]},DEV=0"
    return "default"


def find_pedal_devices(cfg: dict) -> list[str]:
    configured = [p for p in (cfg.get("devices") or []) if os.path.exists(p)]
    if configured:
        return configured
    found = []
    for p in sorted(glob.glob("/dev/input/by-id/*-event-*")):
        lower = os.path.basename(p).lower()
        if any(kw in lower for kw in PEDAL_KEYWORDS) and not lower.endswith("-if01"):
            found.append(p)
    return found


def resolve_agent_bin(cfg: dict) -> str:
    if cfg.get("agent_bin"):
        return cfg["agent_bin"]
    backend = (cfg.get("agent_backend") or "agy").lower()
    candidates = {
        "agy": [shutil.which("agy"), str(Path.home() / ".local" / "bin" / "agy")],
        "claude": [shutil.which("claude"), str(Path.home() / ".local" / "bin" / "claude")],
        "gemini": [shutil.which("gemini"), str(Path.home() / ".local" / "bin" / "gemini")],
    }.get(backend, [shutil.which(backend)])
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return backend


def resolve_dotplan_bin(cfg: dict) -> str | None:
    if not cfg.get("dotplan_enabled", True):
        return None
    for cand in (
        cfg.get("dotplan_bin"),
        shutil.which("dotplan"),
        str(Path.home() / ".local" / "bin" / "dotplan"),
        str(Path.home() / ".cargo" / "bin" / "dotplan"),
    ):
        if cand and os.path.exists(cand):
            return cand
    return None


def resolve_dotplan_file(cfg: dict) -> Path | None:
    if cfg.get("dotplan_plan_path"):
        return Path(cfg["dotplan_plan_path"]).expanduser()
    toml = Path.home() / ".config" / "dotplan" / "config.toml"
    if toml.exists():
        try:
            m = re.search(r'^\s*plan_path\s*=\s*"([^"]+)"', toml.read_text(), flags=re.MULTILINE)
            if m:
                return Path(m.group(1)).expanduser()
        except Exception:
            pass
    default_p = Path.home() / "plan.txt"
    return default_p if default_p.exists() else None


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            user_cfg = json.loads(CONFIG_PATH.read_text())
            for k, v in user_cfg.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
            # Backwards-compat key aliases from earlier configs
            if user_cfg.get("agy_model") and not user_cfg.get("agent_model"):
                cfg["agent_model"] = user_cfg["agy_model"]
            if user_cfg.get("agy_effort") and not user_cfg.get("agent_effort"):
                cfg["agent_effort"] = user_cfg["agy_effort"]
            if user_cfg.get("agy_mode") and not user_cfg.get("agent_mode"):
                cfg["agent_mode"] = user_cfg["agy_mode"]
        except Exception as exc:
            print(f"[workbench-ai] Warning: failed to parse {CONFIG_PATH}: {exc}", file=sys.stderr)
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")


def default_project() -> dict:
    return {
        "id": datetime.now().strftime("proj_%Y%m%d_%H%M%S"),
        "title": "Electronics Workbench Session",
        "summary": "Snap a photo with the Left pedal, hold Center to talk, and tap Right to send.",
        "conversation_id": "",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "steps": [],
        "specs": {},
        "messages": [],
        "captures": [],
    }


def load_project() -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if PROJECT_JSON.exists():
        try:
            data = json.loads(PROJECT_JSON.read_text())
            base = default_project()
            base.update(data)
            return base
        except Exception as exc:
            print(f"[workbench-ai] Warning: corrupt project.json ({exc}); resetting.", file=sys.stderr)
    proj = default_project()
    save_project(proj)
    return proj


def save_project(proj: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    proj["updated_at"] = now_iso()
    tmp = PROJECT_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(proj, indent=2) + "\n")
    tmp.replace(PROJECT_JSON)


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def generate_qr_svg(url: str) -> bytes:
    try:
        import qrcode
        import qrcode.image.svg

        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue()
    except Exception as exc:
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="220" height="60"><text x="8" y="34" fill="#fff">{exc}</text></svg>'
        return svg.encode("utf-8")


def clean_text_for_speech(md: str, max_chars: int = 440) -> str:
    if not md:
        return ""
    text = re.sub(r"```[\s\S]*?```", " ", md)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+|file://\S+|/\S+/\S+", " ", text)
    text = re.sub(r"[#*_`>|~]+", " ", text)
    text = re.sub(r"\n\s*[-•]\s*", ". ", text)
    text = re.sub(r"\n+", ". ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\.\s*\.", ".", text)
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    last_end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if last_end > 120:
        return cut[: last_end + 1].strip()
    return cut.rsplit(" ", 1)[0].strip() + "."


def play_tone_async(freqs: list[tuple[float, float]], enabled: bool = True) -> None:
    if not enabled:
        return
    player = shutil.which("pw-play") or shutil.which("aplay")
    if not player:
        return

    def _play() -> None:
        try:
            rate = 22050
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                frames = bytearray()
                for freq, dur in freqs:
                    n = int(rate * dur)
                    fade = max(1, int(rate * 0.008))
                    for i in range(n):
                        env = 1.0
                        if i < fade:
                            env = i / fade
                        elif i > n - fade:
                            env = (n - i) / fade
                        val = int(5500 * env * math.sin(2.0 * math.pi * freq * i / rate))
                        frames.extend(struct.pack("<h", val))
                wf.writeframes(bytes(frames))
            cmd = [player, "-"] if Path(player).name == "pw-play" else [player, "-q", "-"]
            subprocess.run(
                cmd,
                input=buf.getvalue(),
                env=audio_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


class LiveCameraHub:
    """Shared MJPEG producer for live viewfinder that cleanly yields to 1080p snapshots."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.clients: int = 0
        self.paused_for_snap: bool = False
        self.latest_jpeg: bytes = b""
        self.frame_seq: int = 0
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.stop_producer = threading.Event()

    def register_client(self) -> None:
        with self.lock:
            self.clients += 1
            if not self.paused_for_snap:
                self._ensure_running_locked()

    def unregister_client(self) -> None:
        with self.lock:
            self.clients = max(0, self.clients - 1)
            if self.clients == 0:
                self._stop_producer_locked()

    def pause_for_snapshot(self) -> None:
        with self.lock:
            self.paused_for_snap = True
            self._stop_producer_locked()
        time.sleep(0.15)

    def resume_after_snapshot(self) -> None:
        with self.lock:
            self.paused_for_snap = False
            if self.clients > 0:
                self._ensure_running_locked()

    def wait_next_frame(self, last_seq: int, timeout: float = 3.0) -> tuple[int, bytes]:
        with self.cond:
            self.cond.wait_for(lambda: self.frame_seq != last_seq, timeout=timeout)
            return self.frame_seq, self.latest_jpeg

    def _ensure_running_locked(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        self.stop_producer.clear()
        self.thread = threading.Thread(target=self._producer_loop, daemon=True)
        self.thread.start()

    def _stop_producer_locked(self) -> None:
        self.stop_producer.set()
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _producer_loop(self) -> None:
        cam = find_camera_device(self.cfg)
        vf_parts = ["scale=960:-1"]
        rot = rotation_filter(int(self.cfg.get("camera_rotation", 0)))
        if rot:
            vf_parts.append(rot)
        vf_parts.append("fps=12")

        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "v4l2",
            "-input_format", "mjpeg",
            "-framerate", "15",
            "-video_size", "1280x720",
            "-i", cam,
            "-vf", ",".join(vf_parts),
            "-q:v", "6",
            "-f", "mjpeg",
            "pipe:1",
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception as exc:
            print(f"[workbench-ai] Live viewfinder launch error: {exc}", file=sys.stderr, flush=True)
            return

        with self.lock:
            if self.stop_producer.is_set() or self.paused_for_snap or self.clients == 0:
                proc.terminate()
                return
            self.proc = proc

        buf = bytearray()
        try:
            assert proc.stdout is not None
            while not self.stop_producer.is_set():
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    start = buf.find(b"\xff\xd8")
                    if start == -1:
                        buf.clear()
                        break
                    end = buf.find(b"\xff\xd9", start + 2)
                    if end == -1:
                        if start > 0:
                            del buf[:start]
                        break
                    frame = bytes(buf[start : end + 2])
                    del buf[: end + 2]
                    with self.cond:
                        self.latest_jpeg = frame
                        self.frame_seq += 1
                        self.cond.notify_all()
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    proc.kill()
            with self.lock:
                if self.proc is proc:
                    self.proc = None


def build_agent_prompt(user_text: str, photo_paths: list[str], proj: dict, is_first_turn: bool) -> str:
    parts = []
    if is_first_turn:
        parts.append(
            "[WORKBENCH AI COMPUTER CONTEXT]\n"
            "You are acting as the user's hands-free Raspberry Pi 5 Workbench AI Computer "
            "(inspired by Ben Thompson's bench computer).\n"
            f"- Live project dashboard state file: {PROJECT_JSON}\n"
            f"- Live Generative UI HTML card file: {UI_CARD_HTML}\n"
            "- Keep responses concise, practical, and scannable from workbench distance "
            "(your first 2-3 sentences may also be spoken aloud via Piper TTS).\n"
            "- Whenever you propose a multi-step procedure, log measurements/specs, or update the project "
            "title/summary, update the `title`, `summary`, `steps` (list of `{\"text\": \"...\", \"done\": false}`), "
            "and `specs` (object of key->value strings) fields in "
            f"{PROJECT_JSON} (preserve `id`, `conversation_id`, `messages`, `captures`, `created_at`).\n"
            "- Whenever a visual aid helps (pinout table, wiring diagram SVG, resistor color code, measurement "
            f"table, checklist summary), write a clean self-contained dark-theme HTML snippet to {UI_CARD_HTML}.\n"
            "- Whenever the user attaches workbench photo paths below (overhead, phone macro, or cropped detail), "
            "inspect them immediately with read_file (MediaResolution: high) before answering.\n"
            "[END CONTEXT]"
        )

    if photo_paths:
        lines = "\n".join(f"- {p}" for p in photo_paths)
        parts.append(f"Attached workbench photo(s) (inspect with read_file):\n{lines}")

    if proj.get("steps"):
        active = next((i + 1 for i, s in enumerate(proj["steps"]) if not s.get("done")), None)
        if active:
            parts.append(f"Current active checklist step: #{active} — {proj['steps'][active - 1].get('text', '')}")

    if user_text.strip():
        parts.append(f"User says:\n{user_text.strip()}")
    else:
        parts.append(
            "User snapped/attached the workbench photo(s) without speaking. "
            "Inspect the photo(s), describe what changed or what you notice, and suggest the next step."
        )

    return "\n\n".join(parts)


def build_agent_command(cfg: dict, prompt: str, conv_id: str) -> list[str]:
    backend = (cfg.get("agent_backend") or "agy").lower()
    agent_bin = resolve_agent_bin(cfg)

    if backend == "agy":
        cmd = [
            agent_bin,
            "-p", prompt,
            "--output-format", "stream-json",
            "--mode", cfg.get("agent_mode", "auto"),
            "--dangerously-skip-permissions",
            "--add-dir", str(CAPTURES_DIR),
        ]
        if conv_id:
            cmd += ["--conversation", conv_id]
        if cfg.get("agent_model"):
            cmd += ["--model", cfg["agent_model"]]
        if cfg.get("agent_effort"):
            cmd += ["--effort", cfg["agent_effort"]]
        return cmd

    if backend == "claude":
        cmd = [
            agent_bin,
            "-p", prompt,
            "--output-format", "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--add-dir", str(CAPTURES_DIR),
        ]
        if conv_id:
            cmd += ["--resume", conv_id]
        if cfg.get("agent_model"):
            cmd += ["--model", cfg["agent_model"]]
        return cmd

    return [agent_bin, "-p", prompt]


class WorkbenchEngine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        PROJECTS_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

        self.lock = threading.RLock()
        self.project = load_project()
        self.staged_photos: list[dict] = []
        self.staged_text: str = ""
        self.status: str = "ready"
        self.status_detail: str = "Ready at the workbench"
        self.last_pedal: dict = {"pedal": "", "ts": 0.0}
        self.pedal_connected: bool = False
        self.pedal_devices_active: list[str] = []

        self.calibrating: bool = False
        self.calibration_step: int = 0
        self.calibration_results: dict[str, str] = {}

        self.whisper_model = None
        self.whisper_ready = threading.Event()
        self.whisper_error: str | None = None

        self.piper_voice = None
        self.piper_ready = threading.Event()
        self.tts_lock = threading.Lock()
        self.tts_proc: subprocess.Popen | None = None
        self.speaking: bool = False
        self.tts_seq: int = 0
        self.latest_tts_wav: bytes = b""

        self.camera_hub = LiveCameraHub(cfg)

        self.voice_lock = threading.Lock()
        self.rec_proc: subprocess.Popen | None = None
        self.rec_path: Path | None = None
        self.rec_started_at: float = 0.0

        self.snap_lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.stop_event = threading.Event()

        # Live streaming response state
        self.stream_active: bool = False
        self.stream_msg_id: str = ""
        self.stream_text: str = ""
        self.stream_phase: str = ""
        self.stream_tools: list[str] = []
        self.stream_started_at: float = 0.0

        self.sse_lock = threading.Lock()
        self.sse_queues: list[queue.Queue] = []

        self._ui_card_mtime: float = UI_CARD_HTML.stat().st_mtime if UI_CARD_HTML.exists() else 0.0
        self._proj_mtime: float = PROJECT_JSON.stat().st_mtime if PROJECT_JSON.exists() else 0.0
        self._dotplan_mtime: float = 0.0
        self.dotplan_state: dict = self._read_dotplan_state()

    def _dotplan_cmd(self, *args: str) -> list[str] | None:
        dp = resolve_dotplan_bin(self.cfg)
        if not dp:
            return None
        cmd = [dp]
        if self.cfg.get("dotplan_plan_path"):
            cmd += ["--plan-path", str(Path(self.cfg["dotplan_plan_path"]).expanduser())]
        cmd.extend(args)
        return cmd

    def _read_dotplan_state(self) -> dict:
        cmd = self._dotplan_cmd("show", "--json")
        if not cmd:
            return {"available": False, "error": "dotplan CLI not installed"}
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if proc.returncode != 0:
                return {
                    "available": True,
                    "initialized": False,
                    "error": (proc.stderr or proc.stdout).strip()[:200],
                }
            data = json.loads(proc.stdout)
            pfile = resolve_dotplan_file(self.cfg)
            if pfile and pfile.exists():
                self._dotplan_mtime = pfile.stat().st_mtime
            open_todos = []
            for sec in data.get("sections", []):
                for ent in sec.get("entries", []):
                    if ent.get("kind") == "todo":
                        open_todos.append({"date": sec.get("date", ""), "text": ent.get("text", "")})
            return {
                "available": True,
                "initialized": True,
                "plan_path": str(pfile) if pfile else "",
                "login": data.get("login", ""),
                "name": data.get("name", ""),
                "project": data.get("project", ""),
                "projects": data.get("projects", []),
                "updated": data.get("updated", ""),
                "open_count": len(open_todos),
                "sections": data.get("sections", [])[:6],
            }
        except Exception as exc:
            return {"available": True, "initialized": False, "error": str(exc)}

    def refresh_dotplan(self, broadcast: bool = True) -> dict:
        dp = self._read_dotplan_state()
        with self.lock:
            self.dotplan_state = dp
        if broadcast:
            self.broadcast()
        return dp

    def dotplan_add(self, kind: str, text: str) -> tuple[bool, str]:
        kind = kind.lower().strip()
        if kind not in ("done", "todo", "fix", "note"):
            return False, f"Invalid dotplan kind: {kind}"
        text = text.strip()
        if not text:
            return False, "Entry text cannot be empty"
        cmd = self._dotplan_cmd(kind, text)
        if not cmd:
            return False, "dotplan CLI not installed"
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout).strip()
        self.refresh_dotplan(broadcast=False)
        sym = {"done": "*", "todo": "-", "fix": "+", "note": "note"}[kind]
        self.set_status("ready", f"dotplan [{sym}] {text[:72]}")
        return True, (proc.stdout or "").strip()

    def dotplan_switch_project(self, name: str) -> tuple[bool, str]:
        name = name.strip()
        if not name:
            return False, "Project name required"
        cmd = self._dotplan_cmd("project", name)
        if not cmd:
            return False, "dotplan CLI not installed"
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout).strip()
        self.refresh_dotplan(broadcast=False)
        self.set_status("ready", f"dotplan project -> # {name}")
        return True, (proc.stdout or "").strip()

    def dotplan_undo(self) -> tuple[bool, str]:
        cmd = self._dotplan_cmd("undo")
        if not cmd:
            return False, "dotplan CLI not installed"
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout).strip()
        self.refresh_dotplan(broadcast=False)
        self.set_status("ready", "dotplan: undid last write")
        return True, (proc.stdout or "").strip()

    def dotplan_push(self) -> tuple[bool, str]:
        cmd = self._dotplan_cmd("push")
        if not cmd:
            return False, "dotplan CLI not installed"
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        msg = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            self.set_status("ready", f"dotplan push: {msg[:90]}")
            return False, msg
        self.refresh_dotplan(broadcast=False)
        self.set_status("ready", "dotplan pushed to git remote!")
        return True, msg

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self.sse_lock:
            self.sse_queues.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.sse_lock:
            if q in self.sse_queues:
                self.sse_queues.remove(q)

    def broadcast(self, event_type: str = "state", payload: dict | None = None) -> None:
        msg = json.dumps({"type": event_type, "data": payload if payload is not None else self.snapshot_state()})
        with self.sse_lock:
            dead = []
            for q in self.sse_queues:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self.sse_queues.remove(q)

    def set_status(self, status: str, detail: str) -> None:
        with self.lock:
            self.status = status
            self.status_detail = detail
        self.broadcast()

    def ui_card_content(self) -> str:
        if UI_CARD_HTML.exists():
            try:
                return UI_CARD_HTML.read_text()
            except Exception:
                return ""
        return ""

    def list_projects_summary(self) -> list[dict]:
        items: list[dict] = []
        active_id = self.project.get("id", "")

        def _summarize(p: dict, is_active: bool) -> dict:
            steps = p.get("steps") or []
            done = sum(1 for s in steps if s.get("done"))
            caps = p.get("captures") or []
            return {
                "id": p.get("id", ""),
                "title": p.get("title", "Untitled Project"),
                "updated_at": p.get("updated_at", ""),
                "created_at": p.get("created_at", ""),
                "msg_count": len(p.get("messages") or []),
                "steps_done": done,
                "steps_total": len(steps),
                "thumb": caps[-1]["url"] if caps else "",
                "active": is_active,
            }

        with self.lock:
            items.append(_summarize(self.project, True))

        if PROJECTS_ARCHIVE_DIR.exists():
            for fp in sorted(PROJECTS_ARCHIVE_DIR.glob("*.json"), reverse=True):
                try:
                    p = json.loads(fp.read_text())
                    if p.get("id") and p.get("id") != active_id:
                        items.append(_summarize(p, False))
                except Exception:
                    continue

        active_items = [x for x in items if x["active"]]
        archived = sorted([x for x in items if not x["active"]], key=lambda x: x.get("updated_at", ""), reverse=True)
        return active_items + archived

    def snapshot_state(self) -> dict:
        with self.lock:
            lan_base = f"http://{get_lan_ip()}:{self.cfg['port']}"
            return {
                "status": self.status,
                "status_detail": self.status_detail,
                "project": self.project,
                "projects_list": self.list_projects_summary(),
                "staged_photos": self.staged_photos,
                "staged_text": self.staged_text,
                "ui_card_html": self.ui_card_content(),
                "last_pedal": self.last_pedal,
                "pedal_connected": self.pedal_connected,
                "pedal_devices": self.pedal_devices_active,
                "pedals_config": self.cfg["pedals"],
                "calibrating": self.calibrating,
                "calibration_step": self.calibration_step,
                "calibration_results": self.calibration_results,
                "sound_cues": bool(self.cfg.get("sound_cues", True)),
                "tts_enabled": bool(self.cfg.get("tts_enabled", True)),
                "tts_ready": self.piper_ready.is_set() and self.piper_voice is not None,
                "speaking": self.speaking,
                "tts_seq": self.tts_seq,
                "whisper_ready": self.whisper_ready.is_set() and self.whisper_model is not None,
                "theme": self.cfg.get("theme", "p31-green"),
                "crt_fx": bool(self.cfg.get("crt_fx", True)),
                "dotplan": self.dotplan_state,
                "dotplan_auto_log_steps": bool(self.cfg.get("dotplan_auto_log_steps", True)),
                "stream": {
                    "active": self.stream_active,
                    "id": self.stream_msg_id,
                    "text": self.stream_text,
                    "phase": self.stream_phase,
                    "tools": list(self.stream_tools),
                    "elapsed": round(time.monotonic() - self.stream_started_at, 1) if self.stream_active else 0.0,
                },
                "lan_url": lan_base,
                "phone_url": f"{lan_base}/phone",
            }

    def start_background_workers(self) -> None:
        threading.Thread(target=self._load_whisper_worker, daemon=True).start()
        threading.Thread(target=self._load_piper_worker, daemon=True).start()
        threading.Thread(target=self._pedal_loop, daemon=True).start()
        threading.Thread(target=self._watch_state_files, daemon=True).start()

    def _load_whisper_worker(self) -> None:
        t0 = time.monotonic()
        model_name = self.cfg["whisper_model"]
        models_dir = self.cfg.get("whisper_models_dir") or str(WHISPER_MODELS_DIR)
        Path(models_dir).mkdir(parents=True, exist_ok=True)
        threads = int(self.cfg["whisper_threads"])
        print(f"[workbench-ai] Loading whisper.cpp '{model_name}' (threads={threads})...", flush=True)
        try:
            from pywhispercpp.model import Model

            self.whisper_model = Model(
                model_name,
                models_dir=models_dir,
                n_threads=threads,
                print_realtime=False,
                print_progress=False,
                print_timestamps=False,
                redirect_whispercpp_logs_to=os.devnull,
            )
            print(f"[workbench-ai] Whisper ready in {time.monotonic() - t0:.2f}s.", flush=True)
        except Exception as exc:
            self.whisper_error = str(exc)
            print(f"[workbench-ai] Whisper load error: {exc}", file=sys.stderr, flush=True)
        finally:
            self.whisper_ready.set()
            self.broadcast()

    def _load_piper_worker(self) -> None:
        voice_name = self.cfg.get("piper_voice", "en_US-lessac-medium")
        model_path = Path(self.cfg.get("piper_model") or (PIPER_MODELS_DIR / f"{voice_name}.onnx"))
        if not model_path.exists():
            print(f"[workbench-ai] Piper model not found at {model_path}; TTS disabled.", file=sys.stderr, flush=True)
            self.piper_ready.set()
            return
        t0 = time.monotonic()
        try:
            from piper_tts import PiperVoice

            self.piper_voice = PiperVoice.load(str(model_path))
            print(f"[workbench-ai] Piper TTS ready ({model_path.name}) in {time.monotonic() - t0:.2f}s.", flush=True)
        except Exception as exc:
            print(f"[workbench-ai] Piper load error: {exc}", file=sys.stderr, flush=True)
        finally:
            self.piper_ready.set()
            self.broadcast()

    def stop_speaking(self) -> None:
        changed = False
        with self.tts_lock:
            proc = self.tts_proc
            self.tts_proc = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.6)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if self.speaking:
                self.speaking = False
                changed = True
        if changed:
            self.broadcast()

    def speak_async(self, text: str, force: bool = False) -> None:
        if not force and not self.cfg.get("tts_enabled", True):
            return
        spoken = clean_text_for_speech(text)
        if not spoken:
            return

        def _run() -> None:
            self.stop_speaking()
            self.piper_ready.wait(timeout=15)
            voice = self.piper_voice
            if voice is None:
                return
            try:
                t0 = time.monotonic()
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    voice.synthesize_wav(spoken, wf)
                wav_bytes = buf.getvalue()
                with self.lock:
                    self.latest_tts_wav = wav_bytes
                    self.tts_seq += 1
                    self.speaking = True
                self.broadcast()
                print(
                    f"[workbench-ai] Piper TTS ({time.monotonic() - t0:.2f}s synth): {spoken[:90]}",
                    flush=True,
                )

                player = shutil.which("pw-play") or shutil.which("aplay")
                if not player:
                    with self.lock:
                        self.speaking = False
                    self.broadcast()
                    return

                cmd = [player, "-"] if Path(player).name == "pw-play" else [player, "-q", "-"]
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=audio_env(),
                )
                with self.tts_lock:
                    self.tts_proc = proc
                try:
                    if proc.stdin:
                        proc.stdin.write(wav_bytes)
                        proc.stdin.close()
                    proc.wait()
                except Exception:
                    pass
                finally:
                    with self.tts_lock:
                        if self.tts_proc is proc:
                            self.tts_proc = None
                        self.speaking = False
                    self.broadcast()
            except Exception as exc:
                print(f"[workbench-ai] Piper TTS error: {exc}", file=sys.stderr, flush=True)
                with self.tts_lock:
                    self.speaking = False
                self.broadcast()

        threading.Thread(target=_run, daemon=True).start()

    def _watch_state_files(self) -> None:
        while not self.stop_event.is_set():
            changed = False
            try:
                if UI_CARD_HTML.exists():
                    mt = UI_CARD_HTML.stat().st_mtime
                    if mt != self._ui_card_mtime:
                        self._ui_card_mtime = mt
                        changed = True
                if PROJECT_JSON.exists():
                    mt = PROJECT_JSON.stat().st_mtime
                    if mt != self._proj_mtime:
                        self._proj_mtime = mt
                        disk = json.loads(PROJECT_JSON.read_text())
                        with self.lock:
                            for field in ("title", "summary", "steps", "specs"):
                                if field in disk:
                                    self.project[field] = disk[field]
                        changed = True
                pfile = resolve_dotplan_file(self.cfg)
                if pfile and pfile.exists():
                    mt = pfile.stat().st_mtime
                    if mt != self._dotplan_mtime:
                        self._dotplan_mtime = mt
                        dp = self._read_dotplan_state()
                        with self.lock:
                            self.dotplan_state = dp
                        changed = True
            except Exception:
                pass
            if changed:
                self.broadcast()
            self.stop_event.wait(0.6)

    def _pedal_loop(self) -> None:
        while not self.stop_event.is_set():
            opened = []
            for p in find_pedal_devices(self.cfg):
                try:
                    fd = open(p, "rb")
                    dev = libevdev.Device(fd)
                    dev.grab()
                    opened.append((p, fd, dev))
                except Exception as exc:
                    print(f"[workbench-ai] Could not open {p}: {exc}", file=sys.stderr, flush=True)

            if not opened:
                with self.lock:
                    self.pedal_connected = False
                    self.pedal_devices_active = []
                self.broadcast()
                self.stop_event.wait(2.5)
                continue

            with self.lock:
                self.pedal_connected = True
                self.pedal_devices_active = [Path(p).name for p, _, _ in opened]
            print(f"[workbench-ai] Grabbed foot switch: {self.pedal_devices_active}", flush=True)
            self.broadcast()

            fds = [fd for _, fd, _ in opened]
            try:
                while not self.stop_event.is_set():
                    r, _, _ = select.select(fds, [], [], 0.4)
                    for _path, fd, dev in opened:
                        if fd not in r:
                            continue
                        for ev in dev.events():
                            if ev.type != libevdev.EV_KEY:
                                continue
                            code = ev.code.name
                            if ev.value == 1:
                                self._on_key_down(code)
                            elif ev.value == 0:
                                self._on_key_up(code)
            except OSError as exc:
                print(f"[workbench-ai] Foot switch disconnected ({exc}); reconnecting...", file=sys.stderr, flush=True)
                time.sleep(1.0)
            finally:
                for _, fd, dev in opened:
                    try:
                        dev.ungrab()
                    except Exception:
                        pass
                    try:
                        fd.close()
                    except Exception:
                        pass

    def _on_key_down(self, code: str) -> None:
        self.stop_speaking()
        with self.lock:
            if self.calibrating:
                self._handle_calibration_press(code)
                return
            pedals = self.cfg["pedals"]

        if code == pedals["left"]:
            self._flash_pedal("left")
            self.trigger_snap()
        elif code == pedals["center"]:
            self._flash_pedal("center")
            self.start_voice_recording()
        elif code == pedals["right"]:
            self._flash_pedal("right")
            self.trigger_right_pedal()

    def _on_key_up(self, code: str) -> None:
        with self.lock:
            if self.calibrating:
                return
            center_code = self.cfg["pedals"]["center"]
        if code == center_code:
            self.stop_voice_recording()

    def _flash_pedal(self, name: str) -> None:
        with self.lock:
            self.last_pedal = {"pedal": name, "ts": time.time()}
        self.broadcast()

    def start_calibration(self) -> None:
        self.stop_speaking()
        with self.lock:
            self.calibrating = True
            self.calibration_step = 0
            self.calibration_results = {}
            self.status = "calibrating"
            self.status_detail = "Step on LEFT pedal (Snap Photo)..."
        play_tone_async([(660, 0.08)], self.cfg.get("sound_cues", True))
        self.broadcast()

    def cancel_calibration(self) -> None:
        with self.lock:
            self.calibrating = False
            self.status = "ready"
            self.status_detail = "Ready at the workbench"
        self.broadcast()

    def _handle_calibration_press(self, code: str) -> None:
        step_names = ["left", "center", "right"]
        prompts = [
            "Step on LEFT pedal (Snap Photo)...",
            "Step on CENTER pedal (Hold-to-Talk Voice)...",
            "Step on RIGHT pedal (Send / Next Step)...",
        ]
        slot = step_names[self.calibration_step]
        self.calibration_results[slot] = code
        print(f"[workbench-ai] Calibrated {slot} -> {code}", flush=True)
        play_tone_async([(880, 0.07)], self.cfg.get("sound_cues", True))

        self.calibration_step += 1
        if self.calibration_step >= 3:
            self.cfg["pedals"] = dict(self.calibration_results)
            save_config(self.cfg)
            self.calibrating = False
            self.status = "ready"
            self.status_detail = (
                f"Pedals saved! L={self.cfg['pedals']['left']} "
                f"C={self.cfg['pedals']['center']} R={self.cfg['pedals']['right']}"
            )
            play_tone_async([(523, 0.07), (659, 0.07), (784, 0.11)], self.cfg.get("sound_cues", True))
            self.speak_async("Foot pedals calibrated and saved.")
        else:
            self.status_detail = prompts[self.calibration_step]
        self.broadcast()

    def _record_and_stage_photo(self, out_path: Path, source: str, label: str = "") -> dict:
        filename = out_path.name
        entry = {
            "name": filename,
            "path": str(out_path),
            "url": f"/captures/{filename}",
            "source": source,
            "label": label,
            "ts": now_iso(),
        }
        with self.lock:
            self.staged_photos.append(entry)
            self.project["captures"].append(entry)
            self.project["captures"] = self.project["captures"][-40:]
            save_project(self.project)
            self._proj_mtime = PROJECT_JSON.stat().st_mtime
        return entry

    def trigger_snap(self) -> bool:
        if not self.snap_lock.acquire(blocking=False):
            return False

        def _snap() -> None:
            try:
                self.set_status("capturing", "Capturing 1080p overhead workbench photo...")
                play_tone_async([(1200, 0.035), (800, 0.045)], self.cfg.get("sound_cues", True))
                self.camera_hub.pause_for_snapshot()

                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"snap_{ts}.jpg"
                out_path = CAPTURES_DIR / filename

                proc = subprocess.run(
                    [str(WORKBENCH_AV), "snap", str(out_path)],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode != 0 or not out_path.exists():
                    err = (proc.stderr or proc.stdout or "capture failed").strip()
                    print(f"[workbench-ai] Snap failed: {err}", file=sys.stderr, flush=True)
                    self.set_status("ready", f"Camera error: {err[:100]}")
                    return

                latest = CAPTURES_DIR / "latest.jpg"
                tmp_link = CAPTURES_DIR / ".latest.jpg.tmp"
                try:
                    if tmp_link.exists() or tmp_link.is_symlink():
                        tmp_link.unlink()
                    tmp_link.symlink_to(filename)
                    tmp_link.replace(latest)
                except Exception:
                    pass

                self._record_and_stage_photo(out_path, "overhead", "Overhead 1080p")
                self.set_status("ready", f"Captured {filename} — hold Center to speak or tap Right to send")
                print(f"[workbench-ai] Captured {out_path}", flush=True)
            finally:
                self.camera_hub.resume_after_snapshot()
                self.snap_lock.release()

        threading.Thread(target=_snap, daemon=True).start()
        return True

    def ingest_phone_photo(self, image_b64: str, note: str = "") -> dict:
        if "," in image_b64:
            image_b64 = image_b64.split(",", 1)[1]
        raw = base64.b64decode(image_b64)
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img).convert("RGB")
        max_dim = 2048
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
        out_path = CAPTURES_DIR / f"phone_{ts}.jpg"
        img.save(out_path, format="JPEG", quality=92, optimize=True)

        entry = self._record_and_stage_photo(out_path, "phone", "Phone Macro")
        if note.strip():
            with self.lock:
                self.staged_text = (self.staged_text.rstrip() + " " + note.strip()).strip()
        play_tone_async([(988, 0.04), (1318, 0.06)], self.cfg.get("sound_cues", True))
        self.set_status("ready", f"Phone macro photo staged ({out_path.name})")
        print(f"[workbench-ai] Ingested phone photo: {out_path} ({img.size[0]}x{img.size[1]})", flush=True)
        return entry

    def crop_capture(self, name: str, x: float, y: float, w: float, h: float) -> dict:
        src = CAPTURES_DIR / os.path.basename(name)
        if not src.exists() or not src.is_file():
            raise FileNotFoundError(f"Capture not found: {name}")
        img = Image.open(src).convert("RGB")
        iw, ih = img.size

        x0 = max(0, min(iw - 1, int(round(x * iw))))
        y0 = max(0, min(ih - 1, int(round(y * ih))))
        x1 = max(x0 + 16, min(iw, int(round((x + w) * iw))))
        y1 = max(y0 + 16, min(ih, int(round((y + h) * ih))))

        cropped = img.crop((x0, y0, x1, y1))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
        out_path = CAPTURES_DIR / f"crop_{ts}.jpg"
        cropped.save(out_path, format="JPEG", quality=95)

        entry = self._record_and_stage_photo(
            out_path, "crop", f"Macro Crop ({cropped.size[0]}x{cropped.size[1]})"
        )
        play_tone_async([(1046, 0.04), (1396, 0.06)], self.cfg.get("sound_cues", True))
        self.set_status("ready", f"Staged macro crop {cropped.size[0]}x{cropped.size[1]} ({out_path.name})")
        print(f"[workbench-ai] Created macro crop: {out_path} ({cropped.size[0]}x{cropped.size[1]})", flush=True)
        return entry

    def start_voice_recording(self) -> bool:
        self.stop_speaking()
        with self.voice_lock:
            if self.rec_proc is not None and self.rec_proc.poll() is None:
                return False
            fd, tmp_name = tempfile.mkstemp(prefix="wb_voice_", suffix=".wav")
            os.close(fd)
            self.rec_path = Path(tmp_name)
            self.rec_started_at = time.monotonic()
            mic_dev = find_mic_device(self.cfg)
            cmd = [
                "arecord", "-q",
                "-D", mic_dev,
                "-f", "S16_LE",
                "-r", "16000",
                "-c", "1",
                str(self.rec_path),
            ]
            self.rec_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        play_tone_async([(520, 0.05), (780, 0.06)], self.cfg.get("sound_cues", True))
        self.set_status("listening", "Listening on USB mic — release Center pedal when done")
        print("[workbench-ai] Voice recording started", flush=True)
        return True

    def stop_voice_recording(self) -> bool:
        with self.voice_lock:
            proc = self.rec_proc
            wav_path = self.rec_path
            started_at = self.rec_started_at
            self.rec_proc = None
            self.rec_path = None

        if proc is None or wav_path is None:
            return False

        duration = time.monotonic() - started_at
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
            proc.wait()

        play_tone_async([(780, 0.045), (520, 0.055)], self.cfg.get("sound_cues", True))

        if duration < float(self.cfg.get("min_voice_seconds", 0.25)):
            wav_path.unlink(missing_ok=True)
            self.set_status("ready", "Voice press too short — hold Center pedal while speaking")
            return False

        def _transcribe() -> None:
            try:
                self.set_status("transcribing", f"Transcribing {duration:.1f}s locally with whisper.cpp...")
                if not wav_path.exists() or wav_path.stat().st_size <= 44:
                    self.set_status("ready", "Empty audio capture")
                    return
                try:
                    shutil.copy2(wav_path, CAPTURES_DIR / "last_voice.wav")
                except Exception:
                    pass

                self.whisper_ready.wait(timeout=30)
                if self.whisper_model is None:
                    self.set_status("ready", f"Whisper error: {self.whisper_error or 'unavailable'}")
                    return

                t0 = time.monotonic()
                segments = self.whisper_model.transcribe(str(wav_path), no_context=True)
                raw = " ".join(s.text.strip() for s in segments if s.text.strip()).strip()
                text = "" if raw.upper() in ("[BLANK_AUDIO]", "(SILENCE)") else raw
                dt = time.monotonic() - t0

                if not text:
                    self.set_status("ready", f"No speech detected ({duration:.1f}s)")
                    return

                with self.lock:
                    if self.staged_text.strip():
                        self.staged_text = self.staged_text.rstrip() + " " + text
                    else:
                        self.staged_text = text
                print(f"[workbench-ai] Transcribed ({duration:.1f}s -> {dt:.2f}s): {text}", flush=True)
                self.set_status("ready", f"Transcribed in {dt:.1f}s — tap Right pedal to send")
            except Exception as exc:
                print(f"[workbench-ai] Transcription error: {exc}", file=sys.stderr, flush=True)
                self.set_status("ready", f"STT error: {exc}")
            finally:
                wav_path.unlink(missing_ok=True)

        threading.Thread(target=_transcribe, daemon=True).start()
        return True

    def trigger_right_pedal(self) -> None:
        with self.lock:
            has_staged = bool(self.staged_text.strip() or self.staged_photos)
            has_steps = bool(self.project.get("steps"))
        if has_staged:
            self.send_staged_turn()
        elif has_steps:
            self.advance_step()
        else:
            self.set_status("ready", "Nothing staged — tap Left to snap or hold Center to speak")

    def advance_step(self) -> None:
        spoken_next = ""
        with self.lock:
            steps = self.project.get("steps", [])
            next_idx = next((i for i, s in enumerate(steps) if not s.get("done")), None)
            if next_idx is None:
                self.status_detail = "All project steps completed!"
                self.broadcast()
                self.speak_async("All project steps are complete.")
                return
            steps[next_idx]["done"] = True
            completed_text = steps[next_idx].get("text", "").strip()
            save_project(self.project)
            self._proj_mtime = PROJECT_JSON.stat().st_mtime
            following = next((i for i, s in enumerate(steps) if not s.get("done")), None)
            if following is not None:
                step_text = steps[following].get("text", "")
                detail = f"Step {next_idx + 1} done -> Step {following + 1}: {step_text[:70]}"
                spoken_next = f"Step {following + 1}: {step_text}"
            else:
                detail = f"Step {next_idx + 1} done — project checklist complete!"
                spoken_next = "Nice work! All checklist steps are complete."
        if completed_text and self.cfg.get("dotplan_auto_log_steps", True) and resolve_dotplan_bin(self.cfg):
            threading.Thread(target=self.dotplan_add, args=("done", completed_text), daemon=True).start()
        play_tone_async([(587, 0.05), (880, 0.08)], self.cfg.get("sound_cues", True))
        self.set_status("ready", detail)
        if spoken_next:
            self.speak_async(spoken_next)

    def toggle_step(self, index: int) -> None:
        with self.lock:
            steps = self.project.get("steps", [])
            if 0 <= index < len(steps):
                steps[index]["done"] = not bool(steps[index].get("done"))
                save_project(self.project)
                self._proj_mtime = PROJECT_JSON.stat().st_mtime
        self.broadcast()

    def send_staged_turn(self, override_text: str | None = None) -> bool:
        if not self.send_lock.acquire(blocking=False):
            return False

        self.stop_speaking()
        with self.lock:
            text = override_text if override_text is not None else self.staged_text
            photos = list(self.staged_photos)
            if not text.strip() and not photos:
                self.send_lock.release()
                return False
            self.staged_text = ""
            self.staged_photos = []

            user_msg = {
                "id": uuid.uuid4().hex[:8],
                "role": "user",
                "text": text.strip() or "(Workbench photo snapped)",
                "photos": photos,
                "ts": now_iso(),
            }
            self.project["messages"].append(user_msg)
            save_project(self.project)
            self._proj_mtime = PROJECT_JSON.stat().st_mtime

            conv_id = self.project.get("conversation_id", "")
            is_first = not bool(conv_id)
            prompt = build_agent_prompt(text, [p["path"] for p in photos], self.project, is_first)

        play_tone_async([(659, 0.05), (988, 0.07)], self.cfg.get("sound_cues", True))
        stream_id = uuid.uuid4().hex[:8]
        with self.lock:
            self.stream_active = True
            self.stream_msg_id = stream_id
            self.stream_text = ""
            self.stream_phase = "LINKING TO AGENT"
            self.stream_tools = []
            self.stream_started_at = time.monotonic()
        self.set_status("thinking", "Agent uplink open — awaiting stream...")

        def _call_agent() -> None:
            try:
                cmd = build_agent_command(self.cfg, prompt, conv_id)
                t0 = time.monotonic()
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(BASE_DIR),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )

                reply_chunks: list[str] = []
                final_response: str = ""
                new_conv_id = conv_id
                raw_fallback: list[str] = []

                def _emit_phase(phase_label: str, tool_name: str = "") -> None:
                    with self.lock:
                        self.stream_phase = phase_label
                        if tool_name and (not self.stream_tools or self.stream_tools[-1] != tool_name):
                            self.stream_tools.append(tool_name)
                            self.stream_tools = self.stream_tools[-8:]
                        tools_copy = list(self.stream_tools)
                        elapsed = round(time.monotonic() - t0, 1)
                    self.broadcast(
                        "stream_phase",
                        {"id": stream_id, "phase": phase_label, "tools": tools_copy, "elapsed": elapsed},
                    )

                def _emit_delta(delta: str) -> None:
                    if not delta:
                        return
                    reply_chunks.append(delta)
                    full = "".join(reply_chunks)
                    with self.lock:
                        self.stream_text = full
                        self.stream_phase = "RECEIVING STREAM"
                        elapsed = round(time.monotonic() - t0, 1)
                    self.broadcast(
                        "stream_delta",
                        {"id": stream_id, "delta": delta, "text": full, "phase": "RECEIVING STREAM", "elapsed": elapsed},
                    )

                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if not (line.startswith("{") and line.endswith("}")):
                        raw_fallback.append(raw_line)
                        _emit_delta(raw_line)
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        raw_fallback.append(raw_line)
                        continue

                    ev_type = ev.get("event") or ev.get("type") or ""
                    if ev.get("conversation_id"):
                        new_conv_id = ev["conversation_id"]
                    elif ev.get("session_id"):
                        new_conv_id = ev["session_id"]

                    if ev_type == "init":
                        _emit_phase("CARRIER LOCK // THINKING")
                    elif ev_type == "step_update":
                        su = ev.get("step_update") or {}
                        if su.get("conversation_id"):
                            new_conv_id = su["conversation_id"]
                        st_type = (su.get("step_type") or "").strip()
                        st_state = (su.get("state") or "").upper()
                        delta = su.get("text_delta") or ""
                        if st_type == "agent_response":
                            if delta:
                                _emit_delta(delta)
                            elif st_state == "ACTIVE":
                                _emit_phase("SYNTHESIZING RESPONSE")
                        elif st_type and st_type != "user_input":
                            clean_tool = st_type.replace("_", " ").upper()
                            if st_state == "ACTIVE":
                                _emit_phase(f"EXEC: {clean_tool}", clean_tool)
                            elif st_state == "DONE":
                                _emit_phase(f"DONE: {clean_tool} // THINKING")
                    elif ev_type == "result":
                        res = ev.get("result") if isinstance(ev.get("result"), dict) else ev
                        if isinstance(res, dict):
                            if res.get("conversation_id"):
                                new_conv_id = res["conversation_id"]
                            elif res.get("session_id"):
                                new_conv_id = res["session_id"]
                            final_response = (res.get("response") or res.get("result") or "").strip()
                        elif isinstance(ev.get("result"), str):
                            final_response = ev["result"].strip()
                    elif ev_type == "assistant":
                        # Claude stream-json compatibility
                        msg_obj = ev.get("message") or {}
                        for blk in msg_obj.get("content") or []:
                            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                _emit_delta(blk["text"])
                            elif isinstance(blk, dict) and blk.get("type") == "tool_use":
                                tname = str(blk.get("name") or "TOOL").upper()
                                _emit_phase(f"EXEC: {tname}", tname)

                stderr_out = proc.stderr.read() if proc.stderr else ""
                rc = proc.wait(timeout=300)
                dt = time.monotonic() - t0

                streamed_text = "".join(reply_chunks).strip()
                if rc == 0:
                    reply_text = final_response or streamed_text or "".join(raw_fallback).strip()
                else:
                    err = (stderr_out or final_response or streamed_text or f"exit code {rc}").strip()
                    reply_text = f"**Error calling AI agent:**\n\n```\n{err[-800:]}\n```"

                disk_updates = {}
                if PROJECT_JSON.exists():
                    try:
                        disk_updates = json.loads(PROJECT_JSON.read_text())
                    except Exception:
                        pass

                with self.lock:
                    self.stream_active = False
                    self.stream_msg_id = ""
                    self.stream_text = ""
                    self.stream_phase = ""
                    self.stream_tools = []
                    for field in ("title", "summary", "steps", "specs"):
                        if field in disk_updates:
                            self.project[field] = disk_updates[field]
                    if new_conv_id:
                        self.project["conversation_id"] = new_conv_id
                    self.project["messages"].append(
                        {
                            "id": stream_id,
                            "role": "assistant",
                            "text": reply_text or "(Empty response)",
                            "duration": round(dt, 1),
                            "ts": now_iso(),
                        }
                    )
                    save_project(self.project)
                    self._proj_mtime = PROJECT_JSON.stat().st_mtime

                play_tone_async([(784, 0.05), (1046, 0.08)], self.cfg.get("sound_cues", True))
                self.set_status("ready", f"Replied in {dt:.1f}s")
                if reply_text and not reply_text.startswith("**Error"):
                    self.speak_async(reply_text)
            except subprocess.TimeoutExpired:
                with self.lock:
                    self.stream_active = False
                self.set_status("ready", "AI agent timed out after 5 minutes")
            except Exception as exc:
                print(f"[workbench-ai] agent turn error: {exc}", file=sys.stderr, flush=True)
                with self.lock:
                    self.stream_active = False
                self.set_status("ready", f"Agent error: {exc}")
            finally:
                with self.lock:
                    self.stream_active = False
                self.send_lock.release()

        threading.Thread(target=_call_agent, daemon=True).start()
        return True

    def _archive_current_project_locked(self) -> None:
        pid = self.project.get("id")
        if not pid:
            return
        if self.project.get("messages") or self.project.get("steps") or self.project.get("captures"):
            PROJECTS_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            arch_json = PROJECTS_ARCHIVE_DIR / f"{pid}.json"
            arch_json.write_text(json.dumps(self.project, indent=2) + "\n")
            arch_ui = PROJECTS_ARCHIVE_DIR / f"{pid}.ui.html"
            if UI_CARD_HTML.exists():
                shutil.copy2(UI_CARD_HTML, arch_ui)
            elif arch_ui.exists():
                arch_ui.unlink(missing_ok=True)

    def new_project(self, title: str = "") -> None:
        self.stop_speaking()
        with self.lock:
            self._archive_current_project_locked()
            self.project = default_project()
            if title.strip():
                self.project["title"] = title.strip()
            self.staged_photos = []
            self.staged_text = ""
            save_project(self.project)
            self._proj_mtime = PROJECT_JSON.stat().st_mtime
            if UI_CARD_HTML.exists():
                UI_CARD_HTML.unlink(missing_ok=True)
            self._ui_card_mtime = 0.0
        self.set_status("ready", f"Started new project: {self.project['title']}")

    def switch_project(self, target_id: str) -> bool:
        target_id = os.path.basename(target_id)
        with self.lock:
            if target_id == self.project.get("id"):
                return True
            arch_json = PROJECTS_ARCHIVE_DIR / f"{target_id}.json"
            if not arch_json.exists():
                return False
            self._archive_current_project_locked()
            loaded = json.loads(arch_json.read_text())
            base = default_project()
            base.update(loaded)
            self.project = base
            self.staged_photos = []
            self.staged_text = ""
            save_project(self.project)
            self._proj_mtime = PROJECT_JSON.stat().st_mtime
            arch_ui = PROJECTS_ARCHIVE_DIR / f"{target_id}.ui.html"
            if arch_ui.exists():
                shutil.copy2(arch_ui, UI_CARD_HTML)
                self._ui_card_mtime = UI_CARD_HTML.stat().st_mtime
            else:
                UI_CARD_HTML.unlink(missing_ok=True)
                self._ui_card_mtime = 0.0
        self.stop_speaking()
        self.set_status("ready", f"Switched to project: {self.project['title']}")
        return True

    def delete_archived_project(self, target_id: str) -> bool:
        target_id = os.path.basename(target_id)
        with self.lock:
            if target_id == self.project.get("id"):
                return False
            arch_json = PROJECTS_ARCHIVE_DIR / f"{target_id}.json"
            arch_ui = PROJECTS_ARCHIVE_DIR / f"{target_id}.ui.html"
            existed = arch_json.exists()
            arch_json.unlink(missing_ok=True)
            arch_ui.unlink(missing_ok=True)
        self.broadcast()
        return existed

    def clear_staged(self) -> None:
        with self.lock:
            self.staged_photos = []
            self.staged_text = ""
        self.broadcast()

    def remove_staged_photo(self, name: str) -> None:
        with self.lock:
            self.staged_photos = [p for p in self.staged_photos if p.get("name") != name]
        self.broadcast()


def make_handler(engine: WorkbenchEngine):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            if args and str(args[0]).startswith("POST "):
                sys.stdout.write(f"[http] {self.address_string()} - {fmt % args}\n")
                sys.stdout.flush()

        def _send_json(self, obj: dict, code: int = 200) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 25 * 1024 * 1024:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}

        def _serve_file(self, fpath: Path, ctype: str, cache: str = "no-store") -> None:
            if not fpath.exists() or not fpath.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                self._serve_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                return

            if path in ("/phone", "/phone.html"):
                self._serve_file(STATIC_DIR / "phone.html", "text/html; charset=utf-8")
                return

            if path == "/api/state":
                self._send_json(engine.snapshot_state())
                return

            if path == "/api/projects":
                self._send_json({"projects": engine.list_projects_summary()})
                return

            if path == "/api/dotplan":
                self._send_json(engine.refresh_dotplan(broadcast=False))
                return

            if path == "/api/qr.svg":
                phone_url = f"http://{get_lan_ip()}:{engine.cfg['port']}/phone"
                svg = generate_qr_svg(phone_url)
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(svg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(svg)
                return

            if path == "/api/tts/latest.wav":
                with engine.lock:
                    data = engine.latest_tts_wav
                if not data:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/cam/stream":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Pragma", "no-cache")
                self.end_headers()
                engine.camera_hub.register_client()
                last_seq = -1
                try:
                    while not engine.stop_event.is_set():
                        seq, frame = engine.camera_hub.wait_next_frame(last_seq, timeout=2.5)
                        if seq == last_seq or not frame:
                            continue
                        last_seq = seq
                        hdr = (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                        )
                        self.wfile.write(hdr + frame + b"\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    engine.camera_hub.unregister_client()
                return

            if path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = engine.subscribe()
                try:
                    init = json.dumps({"type": "state", "data": engine.snapshot_state()})
                    self.wfile.write(f"data: {init}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not engine.stop_event.is_set():
                        try:
                            msg = q.get(timeout=15)
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    engine.unsubscribe(q)
                return

            if path.startswith("/captures/"):
                name = os.path.basename(urllib.parse.unquote(path[len("/captures/"):]))
                fpath = CAPTURES_DIR / name
                ctype = "image/jpeg" if name.lower().endswith((".jpg", ".jpeg")) else "application/octet-stream"
                self._serve_file(fpath, ctype, cache="public, max-age=3600")
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            body = self._read_json()

            if path == "/api/snap":
                self._send_json({"ok": engine.trigger_snap()})
                return

            if path == "/api/upload_photo":
                try:
                    img_b64 = str(body.get("image", ""))
                    note = str(body.get("note", ""))
                    if not img_b64:
                        self._send_json({"ok": False, "error": "missing image"}, 400)
                        return
                    entry = engine.ingest_phone_photo(img_b64, note=note)
                    self._send_json({"ok": True, "photo": entry})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            if path == "/api/crop":
                try:
                    entry = engine.crop_capture(
                        str(body.get("name", "")),
                        float(body.get("x", 0.0)),
                        float(body.get("y", 0.0)),
                        float(body.get("w", 1.0)),
                        float(body.get("h", 1.0)),
                    )
                    self._send_json({"ok": True, "photo": entry})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/voice/start":
                self._send_json({"ok": engine.start_voice_recording()})
                return

            if path == "/api/voice/stop":
                self._send_json({"ok": engine.stop_voice_recording()})
                return

            if path == "/api/stage/text":
                with engine.lock:
                    engine.staged_text = str(body.get("text", ""))
                engine.broadcast()
                self._send_json({"ok": True})
                return

            if path == "/api/stage/clear":
                engine.clear_staged()
                self._send_json({"ok": True})
                return

            if path == "/api/stage/remove_photo":
                engine.remove_staged_photo(str(body.get("name", "")))
                self._send_json({"ok": True})
                return

            if path == "/api/send":
                txt = body.get("text")
                ok = engine.send_staged_turn(override_text=txt if txt is not None else None)
                self._send_json({"ok": ok})
                return

            if path == "/api/step/advance":
                engine.advance_step()
                self._send_json({"ok": True})
                return

            if path == "/api/step/toggle":
                engine.toggle_step(int(body.get("index", -1)))
                self._send_json({"ok": True})
                return

            if path == "/api/project/new":
                engine.new_project(str(body.get("title", "")))
                self._send_json({"ok": True})
                return

            if path == "/api/projects/switch":
                ok = engine.switch_project(str(body.get("id", "")))
                self._send_json({"ok": ok}, 200 if ok else 404)
                return

            if path == "/api/projects/delete":
                ok = engine.delete_archived_project(str(body.get("id", "")))
                self._send_json({"ok": ok})
                return

            if path == "/api/project/title":
                t = str(body.get("title", "")).strip()
                if t:
                    with engine.lock:
                        engine.project["title"] = t
                        save_project(engine.project)
                        engine._proj_mtime = PROJECT_JSON.stat().st_mtime
                    engine.broadcast()
                self._send_json({"ok": True})
                return

            if path == "/api/calibrate/start":
                engine.start_calibration()
                self._send_json({"ok": True})
                return

            if path == "/api/calibrate/cancel":
                engine.cancel_calibration()
                self._send_json({"ok": True})
                return

            if path == "/api/sound/toggle":
                with engine.lock:
                    engine.cfg["sound_cues"] = not bool(engine.cfg.get("sound_cues", True))
                    save_config(engine.cfg)
                engine.broadcast()
                self._send_json({"ok": True, "sound_cues": engine.cfg["sound_cues"]})
                return

            if path == "/api/tts/toggle":
                with engine.lock:
                    engine.cfg["tts_enabled"] = not bool(engine.cfg.get("tts_enabled", True))
                    save_config(engine.cfg)
                if not engine.cfg["tts_enabled"]:
                    engine.stop_speaking()
                engine.broadcast()
                self._send_json({"ok": True, "tts_enabled": engine.cfg["tts_enabled"]})
                return

            if path == "/api/tts/stop":
                engine.stop_speaking()
                self._send_json({"ok": True})
                return

            if path == "/api/tts/speak":
                txt = str(body.get("text", "")).strip()
                if txt:
                    engine.speak_async(txt, force=True)
                self._send_json({"ok": bool(txt)})
                return

            if path == "/api/theme":
                th = str(body.get("theme", "")).strip()
                if th not in VALID_THEMES:
                    self._send_json({"ok": False, "error": f"Invalid theme: {th}"}, 400)
                    return
                with engine.lock:
                    engine.cfg["theme"] = th
                    save_config(engine.cfg)
                engine.broadcast()
                self._send_json({"ok": True, "theme": th})
                return

            if path == "/api/crt/toggle":
                with engine.lock:
                    engine.cfg["crt_fx"] = not bool(engine.cfg.get("crt_fx", True))
                    save_config(engine.cfg)
                engine.broadcast()
                self._send_json({"ok": True, "crt_fx": engine.cfg["crt_fx"]})
                return

            if path == "/api/dotplan/add":
                ok, msg = engine.dotplan_add(str(body.get("kind", "done")), str(body.get("text", "")))
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
                return

            if path == "/api/dotplan/project":
                ok, msg = engine.dotplan_switch_project(str(body.get("name", "")))
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
                return

            if path == "/api/dotplan/undo":
                ok, msg = engine.dotplan_undo()
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
                return

            if path == "/api/dotplan/push":
                ok, msg = engine.dotplan_push()
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
                return

            if path == "/api/dotplan/toggle_autolog":
                with engine.lock:
                    engine.cfg["dotplan_auto_log_steps"] = not bool(engine.cfg.get("dotplan_auto_log_steps", True))
                    save_config(engine.cfg)
                engine.broadcast()
                self._send_json({"ok": True, "dotplan_auto_log_steps": engine.cfg["dotplan_auto_log_steps"]})
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    return Handler


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.port:
        cfg["port"] = args.port
    engine = WorkbenchEngine(cfg)
    engine.start_background_workers()

    server = ThreadingHTTPServer((cfg["host"], int(cfg["port"])), make_handler(engine))
    server.daemon_threads = True

    def _shutdown(_sig, _frame):
        engine.stop_speaking()
        engine.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(
        f"[workbench-ai] Listening on http://127.0.0.1:{cfg['port']} "
        f"(LAN: http://{get_lan_ip()}:{cfg['port']})",
        flush=True,
    )
    server.serve_forever()
    server.server_close()
    print("[workbench-ai] Server stopped cleanly.", flush=True)
    return 0


def cmd_calibrate_cli(_args: argparse.Namespace) -> int:
    cfg = load_config()
    opened = []
    for p in find_pedal_devices(cfg):
        fd = open(p, "rb")
        dev = libevdev.Device(fd)
        dev.grab()
        opened.append((p, fd, dev))
    if not opened:
        print("No USB foot switch devices found under /dev/input/by-id/.", file=sys.stderr)
        return 1

    def _wait_key(prompt: str) -> str:
        print(prompt, flush=True)
        fds = [fd for _, fd, _ in opened]
        while True:
            r, _, _ = select.select(fds, [], [], 0.05)
            if not r:
                break
            for _, fd, dev in opened:
                if fd in r:
                    for _ in dev.events():
                        pass
        while True:
            r, _, _ = select.select(fds, [], [], 0.5)
            for path, fd, dev in opened:
                if fd not in r:
                    continue
                for ev in dev.events():
                    if ev.type == libevdev.EV_KEY and ev.value == 1:
                        print(f"  -> {ev.code.name} ({Path(path).name})", flush=True)
                        time.sleep(0.25)
                        return ev.code.name

    try:
        left = _wait_key("1/3: Step on LEFT pedal (Snap Workbench Photo)...")
        center = _wait_key("2/3: Step on CENTER pedal (Hold-to-Talk Voice)...")
        right = _wait_key("3/3: Step on RIGHT pedal (Send / Next Step)...")
    finally:
        for _, fd, dev in opened:
            try:
                dev.ungrab()
            except Exception:
                pass
            fd.close()

    cfg["pedals"] = {"left": left, "center": center, "right": right}
    save_config(cfg)
    print(f"Saved pedal config to {CONFIG_PATH}: {cfg['pedals']}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="workbench-ai", description="AI Workbench Computer server")
    sub = p.add_subparsers(dest="command", required=True)
    p_serve = sub.add_parser("serve", help="Run the AI Workbench HTTP + foot pedal server")
    p_serve.add_argument("--port", type=int, help="Override HTTP port (default 8765)")
    sub.add_parser("calibrate", help="Calibrate Left/Center/Right foot pedals in terminal")
    args = p.parse_args()
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "calibrate":
        return cmd_calibrate_cli(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
