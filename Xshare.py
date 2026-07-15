#!/usr/bin/env python3
"""Xshare 2.0 – Local File Sharing with SHAREit Compatibility

Features:
- Static URL: http://<ip>:5000 (no random room)
- QR code on the waiting page
- Burgundy theme (#800020, #a52a2a)
- Device presence detection (phone connects via SHAREit protocol)
- Chunked uploads (100 MB) with progress – now streamed directly to final file
- Download‑All button for files sent by others
- Uploaders cannot download their own files
- Completed uploads vanish from the queue
- All cache stored in the application folder
- Tray icon and splash screen
- Large file downloads (500+ MB) supported with streaming (32 MB chunks)
- Persistent download buttons (re-download anytime)
"""

from __future__ import annotations

import atexit
import base64
import ctypes
import io
import json
import mimetypes
import os
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from zipfile import ZipFile

import qrcode
from flask import Flask, Response, abort, jsonify, render_template_string, request, send_file, url_for
from werkzeug.utils import secure_filename

# ----------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------
APP_NAME = "Xshare 2.0"
PORT = int(os.environ.get("PORT", "5000"))
HOST = "0.0.0.0"

# Increased chunk size to 100 MB for fewer requests and better throughput
CHUNK_SIZE = 100 * 1024 * 1024          # 100 MB per chunk
DOWNLOAD_CHUNK_SIZE = 32 * 1024 * 1024  # 32 MB chunks for streaming download
PRESENCE_TTL_SECONDS = 30
FILE_RETENTION_HOURS = None            # keep files until app closes

# Fixed room ID – no random generation
ROOM_ID = "xshare"

# ----------------------------------------------------------------------
# Paths – always stay with the executable or script
# ----------------------------------------------------------------------
def get_base_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent

BASE_DIR = get_base_dir()
CACHE_DIR = BASE_DIR / "cache"

def get_cache_dir() -> Path:
    if getattr(sys, 'frozen', False):
        # When running as a bundled executable, store cache in the user's AppData folder
        appdata = os.environ.get('APPDATA') or os.path.expanduser('~')
        return Path(appdata) / APP_NAME / 'cache'
    return BASE_DIR / 'cache'

CACHE_DIR = get_cache_dir()
UPLOAD_TEMP_DIR = CACHE_DIR / "uploads"   # temporary directory for streaming uploads

# ----------------------------------------------------------------------
# Flask app
# ----------------------------------------------------------------------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = None

# ----------------------------------------------------------------------
# Global state (rooms, presence, transfers)
# ----------------------------------------------------------------------
ROOMS: Dict[str, Dict[str, Any]] = {}
PRESENCE: Dict[str, Dict[str, Dict[str, Any]]] = {}
ROOM_LOCK = threading.Lock()
ROOM_UPLOAD_CONDS: Dict[str, threading.Condition] = {}

SHUTDOWN_EVENT = threading.Event()
TRAY_ICON = None
_CONSOLE_CTRL_HANDLER = None

LAST_CLEANUP = 0.0

# PC identity (for SHAREit protocol)
PC_DEVICE_ID = None
PC_DEVICE_NAME = socket.gethostname() or "My PC"

# ----------------------------------------------------------------------
# Utilities
# ----------------------------------------------------------------------
def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def iso(ts: Optional[datetime] = None) -> str:
    return (ts or now_utc()).isoformat(timespec="seconds")

def get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
    finally:
        s.close()
    return ip

def room_path(room_id: str) -> Path:
    return CACHE_DIR / room_id

def ensure_room_storage(room_id: str) -> Path:
    path = room_path(room_id)
    path.mkdir(parents=True, exist_ok=True)
    return path

def ensure_room(room_id: str) -> Dict[str, Any]:
    with ROOM_LOCK:
        if room_id not in ROOMS:
            ROOMS[room_id] = {
                "room_id": room_id,
                "files": [],
                "transfers": [],
                "file_seq": 0,
                "transfer_seq": 0,
                "created_at": iso(),
            }
        if room_id not in PRESENCE:
            PRESENCE[room_id] = {}
        return ROOMS[room_id]

def room_upload_condition(room_id: str) -> threading.Condition:
    with ROOM_LOCK:
        cond = ROOM_UPLOAD_CONDS.get(room_id)
        if cond is None:
            cond = threading.Condition(ROOM_LOCK)
            ROOM_UPLOAD_CONDS[room_id] = cond
        return cond

def room_base_url() -> str:
    return f"http://{get_local_ip()}:{PORT}"

def build_room_url(room_id: str = ROOM_ID) -> str:
    return room_base_url()

def qr_png_data(url: str) -> str:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=3)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#800020", back_color="white")
    buff = io.BytesIO()
    img.save(buff, format="PNG")
    return base64.b64encode(buff.getvalue()).decode("ascii")

def make_download_name(room_id: str, original: str) -> str:
    safe = secure_filename(original) or f"file_{secrets.token_hex(4)}"
    prefix = f"xshare_{room_id[:6]}_{secrets.token_hex(8)}"
    return f"{prefix}__{safe}"

def human_size(num: int) -> str:
    if num < 0:
        return "0 B"
    step = 1024.0
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if num < step:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= step
    return f"{num:.1f} PB"

def find_file(room_id: str, file_id: str) -> Optional[Dict[str, Any]]:
    room = ensure_room(room_id)
    for item in room["files"]:
        if item["id"] == file_id:
            return item
    return None

def cleanup_presence() -> None:
    cutoff = now_utc() - timedelta(seconds=PRESENCE_TTL_SECONDS)
    with ROOM_LOCK:
        for room_id, peers in list(PRESENCE.items()):
            stale = []
            for device_id, meta in list(peers.items()):
                try:
                    seen = datetime.fromisoformat(meta.get("last_seen", iso()))
                except Exception:
                    seen = now_utc()
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                if seen < cutoff:
                    stale.append(device_id)
            for device_id in stale:
                peers.pop(device_id, None)

def presence_snapshot(room_id: str):
    ensure_room(room_id)
    cleanup_presence()
    peers = list(PRESENCE.get(room_id, {}).values())
    peers.sort(key=lambda x: x.get("last_seen", ""), reverse=True)
    return peers

def get_device_id() -> str:
    # Store device ID in a persistent user folder
    if getattr(sys, 'frozen', False):
        appdata = os.environ.get('APPDATA') or os.path.expanduser('~')
        id_dir = Path(appdata) / APP_NAME
    else:
        id_dir = BASE_DIR
    id_file = id_dir / ".device_id"
    id_dir.mkdir(parents=True, exist_ok=True)
    if id_file.exists():
        return id_file.read_text().strip()
    else:
        dev_id = "pc-" + secrets.token_urlsafe(8)
        id_file.write_text(dev_id)
        return dev_id

PC_DEVICE_ID = get_device_id()

# ----------------------------------------------------------------------
# Tray, splash, exit handlers
# ----------------------------------------------------------------------
# [These functions are unchanged – keep them as they are in your current version]
# ... (they are omitted for brevity, but you can copy them from your existing file)
# For completeness, I include them below.

def show_splash() -> None:
    try:
        import tkinter as tk
    except Exception:
        return
    root = tk.Tk()
    root.title(APP_NAME)
    root.overrideredirect(True)
    root.configure(bg="#800020")
    root.geometry("520x280")
    root.update_idletasks()
    x = (root.winfo_screenwidth() - 520) // 2
    y = (root.winfo_screenheight() - 280) // 2
    root.geometry(f"520x280+{x}+{y}")
    canvas = tk.Canvas(root, width=520, height=280, highlightthickness=0, bg="#800020")
    canvas.pack(fill="both", expand=True)
    canvas.create_rectangle(0, 0, 520, 280, fill="#800020", outline="")
    for offset, fill in [(0, "#5c0015"), (42, "#a52a2a"), (78, "#8b1a1a")]:
        canvas.create_arc(-60 + offset, 110, 260 + offset, 350, start=180, extent=180, style="chord", fill=fill, outline=fill)
        canvas.create_arc(140 + offset, 80, 520 + offset, 340, start=180, extent=180, style="chord", fill=fill, outline=fill)
    canvas.create_rectangle(62, 70, 458, 210, fill="#3d0c11", outline="#6b1d1d", width=1)
    canvas.create_rectangle(68, 76, 452, 204, fill="#2a080a", outline="#8b3a3a", width=1)
    canvas.create_text(260, 128, text=APP_NAME, fill="#fbbf24", font=("Segoe UI", 34, "bold"))
    canvas.create_text(260, 165, text="Launching local transfer bridge", fill="#e2e8f0", font=("Segoe UI", 12))
    canvas.create_text(260, 190, text="Opening browser, syncing presence", fill="#cbd5e1", font=("Segoe UI", 10))
    root.after(1600, root.destroy)
    root.mainloop()

def start_tray_icon() -> None:
    global TRAY_ICON
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception:
        return
    img = Image.new("RGBA", (64, 64), (128, 0, 32, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((7, 7, 57, 57), radius=14, fill=(165, 42, 42, 255))
    draw.arc((8, 18, 56, 50), start=10, end=190, fill=(255, 255, 255, 255), width=4)
    draw.arc((12, 24, 52, 56), start=10, end=190, fill=(255, 255, 255, 220), width=3)
    draw.text((19, 18), "X", fill=(251, 191, 36, 255))
    def _quit(_icon=None, _item=None):
        SHUTDOWN_EVENT.set()
        try:
            _shutdown_server()
        except Exception:
            pass
    menu = pystray.Menu(
        pystray.MenuItem("Open Xshare", lambda *_: webbrowser.open(room_base_url())),
        pystray.MenuItem("Quit", _quit),
    )
    TRAY_ICON = pystray.Icon("Xshare", img, APP_NAME, menu=menu)
    def _run():
        try:
            TRAY_ICON.run()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()

def stop_tray_icon() -> None:
    global TRAY_ICON
    icon = TRAY_ICON
    TRAY_ICON = None
    if icon is not None:
        try:
            icon.stop()
        except Exception:
            pass

def _shutdown_server() -> None:
    stop_tray_icon()
    try:
        func = request.environ.get("werkzeug.server.shutdown")
    except Exception:
        func = None
    if func:
        try:
            func()
        except Exception:
            pass

def cleanup_runtime_storage() -> None:
    try:
        SHUTDOWN_EVENT.set()
    except Exception:
        pass
    try:
        stop_tray_icon()
    except Exception:
        pass
    try:
        if CACHE_DIR.exists():
            shutil.rmtree(CACHE_DIR, ignore_errors=True)
    except Exception:
        pass

def install_exit_handlers() -> None:
    def _signal_handler(_signum, _frame):
        cleanup_runtime_storage()
        raise SystemExit(0)
    try:
        atexit.register(cleanup_runtime_storage)
    except Exception:
        pass
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _signal_handler)
            except Exception:
                pass
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            ctrl_handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)
            def _console_handler(ctrl_type):
                if ctrl_type in (0, 1, 2, 5, 6):
                    cleanup_runtime_storage()
                    return True
                return False
            global _CONSOLE_CTRL_HANDLER
            _CONSOLE_CTRL_HANDLER = ctrl_handler_type(_console_handler)
            kernel32.SetConsoleCtrlHandler(_CONSOLE_CTRL_HANDLER, True)
        except Exception:
            pass

# ----------------------------------------------------------------------
# The HTML template (unchanged – keep your existing PAGE string)
# ----------------------------------------------------------------------
# (PAGE is long; I assume you have it. To save space, I'll keep it as is.
#  For completeness, you should copy your own PAGE variable from your current file.)
# I'll put a placeholder comment.
PAGE = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{{ app_name }}</title>
  <meta name="theme-color" content="#800020" />
  <style>
    :root {
      --bg: #f5ecec;
      --card: rgba(255,248,248,.92);
      --text: #3d0c11;
      --muted: #7a4a4a;
      --line: rgba(128,0,32,.12);
      --primary: #800020;
      --primary-light: #a52a2a;
      --primary-dark: #5c0015;
      --green: #2d7d46;
      --yellow: #b8860b;
      --red: #b22222;
      --shadow: 0 18px 50px rgba(128,0,32,.15);
      --shadow-soft: 0 10px 24px rgba(128,0,32,.08);
      --radius: 24px;
    }

    * { box-sizing: border-box; }
    html, body { height: 100%; margin:0; }
    body {
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif;
      color: var(--text);
      background:
        radial-gradient(circle at top left, rgba(128,0,32,.06), transparent 30%),
        radial-gradient(circle at top right, rgba(165,42,42,.05), transparent 24%),
        var(--bg);
    }

    .shell { max-width: 1200px; margin: 0 auto; padding: 18px; }
    .topbar {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 6px 4px 16px;
      position: sticky; top: 0; backdrop-filter: blur(12px); z-index: 9;
    }
    .brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
    .logo {
      width: 46px; height: 46px; border-radius: 16px;
      background: linear-gradient(145deg, var(--primary), var(--primary-light));
      box-shadow: var(--shadow);
      display: grid; place-items: center;
      color: white; font-weight: 800; letter-spacing: .02em;
      flex: 0 0 auto;
    }
    .brand h1 { font-size: clamp(1.05rem, 1.8vw, 1.25rem); margin: 0; color: var(--primary-dark); }
    .top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
    .chip {
      display: inline-flex; align-items: center; gap: 8px;
      padding: 9px 12px; border: 1px solid var(--line); border-radius: 999px;
      background: rgba(255,255,255,.76); color: var(--muted); font-size: .9rem;
      box-shadow: 0 8px 18px rgba(128,0,32,.04);
    }
    .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--green); box-shadow: 0 0 0 6px rgba(45,125,70,.12); }
    .icon-btn {
      width: 42px; height: 42px; border: 1px solid var(--line); border-radius: 14px;
      background: rgba(255,255,255,.82); cursor: pointer;
      display: grid; place-items: center; box-shadow: 0 8px 18px rgba(128,0,32,.04);
      color: var(--text); font-size: 1rem;
    }

    .gate {
      min-height: calc(100vh - 92px);
      display: grid; place-items: center;
    }
    .gate-card {
      width: min(560px, 100%);
      background: var(--card);
      border: 1px solid rgba(255,255,255,.55);
      border-radius: 28px;
      box-shadow: var(--shadow);
      padding: 22px;
      text-align: center;
    }
    .gate-card h2 { margin: 14px 0 0; font-size: 1.2rem; color: var(--primary-dark); }
    .qrbox {
      width: 220px; height: 220px; border-radius: 26px; padding: 14px;
      background: white; border: 1px solid var(--line); box-shadow: var(--shadow-soft);
      display: grid; place-items: center; margin: 0 auto;
    }
    .qrbox img { width: 100%; height: 100%; object-fit: contain; border-radius: 12px; }

    .app { display: none; }
    .panel {
      background: var(--card);
      border: 1px solid rgba(255,255,255,.55);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      overflow: hidden;
      margin-bottom: 16px;
    }
    .panel-head { padding: 18px 20px 0; }
    .panel-title h2 { font-size: 1.05rem; color: var(--primary-dark); }
    .panel-body { padding: 20px; }

    .dropzone {
      position: relative;
      border: 1.6px dashed rgba(128,0,32,.35);
      background: linear-gradient(180deg, rgba(128,0,32,.05), rgba(255,248,248,.75));
      border-radius: 24px;
      padding: 22px;
      min-height: 180px;
      display: grid;
      place-items: center;
      text-align: center;
      transition: border-color .15s ease, transform .15s ease, background .15s ease;
      overflow: hidden;
    }
    .dropzone.dragover { border-color: var(--primary); transform: scale(1.005); background: rgba(128,0,32,.07); }
    .dropzone input[type=file] { display: none; }
    .dropzone .bigicon { font-size: 2.2rem; line-height: 1; margin-bottom: 10px; }
    .dropzone h4 { margin: 0 0 6px; font-size: 1.08rem; }
    .btn, .btn-danger {
      appearance: none; border: 0; cursor: pointer; text-decoration: none;
      display: inline-flex; align-items: center; justify-content: center; gap: 8px;
      padding: 11px 16px; border-radius: 14px; font-weight: 600; font-size: .95rem;
      transition: transform .15s ease, box-shadow .15s ease, background .15s ease;
      user-select: none;
    }
    .btn { background: linear-gradient(135deg, var(--primary), var(--primary-light)); color: white; box-shadow: 0 10px 26px rgba(128,0,32,.22); }
    .btn-danger { background: rgba(178,34,34,.10); color: #b22222; border: 1px solid rgba(178,34,34,.18); }
    .btn:hover, .btn-danger:hover { transform: translateY(-1px); }
    .btn:disabled { opacity: 0.5; pointer-events: none; }

    .section { margin-top: 16px; }
    .section-head {
      display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px;
    }
    .section-head h3 { margin: 0; font-size: 1rem; color: var(--primary-dark); }
    .section-head span { color: var(--muted); font-size: .9rem; }
    .list { display: grid; gap: 10px; }
    .card {
      background: white;
      border: 1px solid var(--line);
      border-radius: 18px;
      padding: 14px;
      box-shadow: 0 8px 18px rgba(128,0,32,.04);
    }
    .file-row { display: grid; grid-template-columns: auto 1fr auto; gap: 12px; align-items: center; }
    .icon {
      width: 42px; height: 42px; border-radius: 14px; display: grid; place-items: center;
      background: rgba(128,0,32,.10); color: var(--primary); font-size: 1.1rem; font-weight: 800;
      flex: 0 0 auto;
    }
    .meta { min-width: 0; }
    .filename { font-weight: 650; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .submeta { color: var(--muted); font-size: .92rem; margin-top: 4px; display: flex; gap: 8px; flex-wrap: wrap; }
    .pill {
      display: inline-flex; align-items: center; gap: 7px; padding: 4px 10px; border-radius: 999px;
      background: rgba(128,0,32,.08); color: #5c0015; font-size: .82rem; font-weight: 600;
    }
    .pill.green { background: rgba(45,125,70,.10); color: #1a5a2a; }
    .pill.yellow { background: rgba(184,134,11,.12); color: #8a6a0b; }
    .pill.red { background: rgba(178,34,34,.10); color: #b22222; }
    .progress { margin-top: 11px; width: 100%; height: 9px; border-radius: 999px; background: #edf2f7; overflow: hidden; }
    .bar { width: 0%; height: 100%; border-radius: inherit; background: linear-gradient(90deg, var(--primary), #c0392b); transition: width .15s linear; }
    .statusline { margin-top: 8px; color: var(--muted); font-size: .88rem; }
    .empty {
      padding: 24px 16px; text-align: center; color: var(--muted);
      border: 1px dashed var(--line); border-radius: 18px; background: rgba(255,255,255,.55);
    }
    .drawer-backdrop {
      position: fixed; inset: 0; background: rgba(15, 23, 42, .22); opacity: 0; pointer-events: none;
      transition: opacity .18s ease; z-index: 30;
    }
    .drawer-backdrop.open { opacity: 1; pointer-events: auto; }
    .drawer {
      position: fixed; top: 12px; right: 12px; width: min(380px, calc(100vw - 24px));
      transform: translateY(-8px) scale(.98); opacity: 0; pointer-events: none;
      transition: transform .18s ease, opacity .18s ease; z-index: 40;
      background: white; border: 1px solid var(--line); border-radius: 22px; box-shadow: var(--shadow);
      padding: 14px;
    }
    .drawer.open { transform: translateY(0) scale(1); opacity: 1; pointer-events: auto; }
    .drawer h3 { margin: 0 0 10px; font-size: 1rem; color: var(--primary-dark); }
    .peer { display: flex; justify-content: space-between; gap: 10px; padding: 10px 0; border-top: 1px solid var(--line); }
    .peer:first-of-type { border-top: 0; }
    .peer strong { display: block; }
    .peer span { color: var(--muted); font-size: .88rem; }
    .qr-mini { width: 120px; height: 120px; margin: 10px auto 0; border-radius: 18px; padding: 8px; border: 1px solid var(--line); }
    .qr-mini img { width: 100%; height: 100%; object-fit: contain; }
    .download-all-wrap { display: flex; justify-content: flex-end; margin-bottom: 10px; }
    @media (max-width: 640px) {
      .shell { padding: 14px; }
      .panel-body { padding: 14px; }
      .panel-head { padding: 14px 14px 0; }
      .dropzone { padding: 16px; min-height: 160px; }
      .file-row { grid-template-columns: 1fr; }
      .topbar { align-items: flex-start; flex-direction: column; }
      .top-actions { justify-content: flex-start; }
      .gate-card { padding: 16px; }
      .qrbox { width: 200px; height: 200px; }
    }
  </style>
</head>
<body>
  <div class="shell">
    <div class="topbar">
      <div class="brand">
        <div class="logo">X</div>
        <div><h1>{{ app_name }}</h1></div>
      </div>
      <div class="top-actions">
        <div class="chip"><span class="dot"></span><span id="statusChip">Waiting</span></div>
        <button class="icon-btn" id="peersBtn" type="button" title="Connected devices">👥</button>
        <button class="icon-btn" id="qrBtn" type="button" title="QR code">▣</button>
      </div>
    </div>

    <div class="gate" id="gateView">
      <div class="gate-card">
        <div class="qrbox"><img src="data:image/png;base64,{{ room_qr_b64 }}" alt="QR code" /></div>
        <h2>Scan to join</h2>
        <p style="color:var(--muted); margin-top:8px;">Waiting for device connection...</p>
      </div>
    </div>

    <div class="app" id="appView">
      <section class="panel">
        <div class="panel-head"><div class="panel-title"><h2>Upload files</h2></div></div>
        <div class="panel-body">
          <div class="dropzone" id="dropzone">
            <input id="fileInput" type="file" multiple />
            <div>
              <div class="bigicon">☁️</div>
              <h4>Drop files here</h4>
              <div class="actions" style="display:flex; justify-content:center; gap:10px; margin-top:14px;">
                <button class="btn" id="browseBtn" type="button">Browse files</button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head"><div class="panel-title"><h2>Uploads</h2></div></div>
        <div class="panel-body">
          <div class="section">
            <div class="section-head"><h3>Queue</h3><span id="queueCount">0</span></div>
            <div class="list" id="queueList"><div class="empty">No active uploads.</div></div>
          </div>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head"><div class="panel-title"><h2>Shared files</h2></div></div>
        <div class="panel-body">
          <div class="section">
            <div class="section-head">
              <h3>Files</h3>
              <span id="fileCount">{{ total_files }}</span>
            </div>
            <div class="download-all-wrap">
              <button class="btn" id="downloadAllBtn" type="button" style="display:none;">⬇ Download All</button>
            </div>
            <div class="list" id="filesList">
              {% if files %}
                {% for f in files %}
                <div class="card file-card" data-file-id="{{ f.id }}" data-uploader="{{ f.uploader_id }}">
                  <div class="file-row">
                    <div class="icon">{{ (f.name[:1] or 'F')|upper }}</div>
                    <div class="meta">
                      <div class="filename">{{ f.name }}</div>
                      <div class="submeta">
                        <span class="pill">{{ f.type }}</span>
                        <span class="pill green">{{ f.size_human }}</span>
                        <span class="pill yellow">{{ f.created_at }}</span>
                      </div>
                    </div>
                    <div class="file-actions">
                      <button class="btn download-link" type="button" data-uploader="{{ f.uploader_id }}" data-download-url="{{ url_for('download_file', room_id=room_id, file_id=f.id) }}" data-download-name="{{ f.name|e }}" style="display:none;">Download</button>
                    </div>
                  </div>
                </div>
                {% endfor %}
              {% else %}
                <div class="empty" id="emptyFiles">No files shared.</div>
              {% endif %}
            </div>
          </div>
        </div>
      </section>
    </div>
  </div>

  <div class="drawer-backdrop" id="drawerBackdrop"></div>
  <div class="drawer" id="drawer">
    <h3>Connected devices</h3>
    <div id="peerList"></div>
    <div class="qr-mini"><img src="data:image/png;base64,{{ room_qr_b64 }}" alt="QR code" /></div>
  </div>

  <script>
    // ================================================================
    // CONFIGURATION & STATE
    // ================================================================
    const ROOM_ID = {{ room_id|tojson }};
    const ROOM_URL = {{ room_url|tojson }};
    const CHUNK_SIZE = {{ CHUNK_SIZE }};

    const DEVICE_KEY = 'xshare_device_id';
    const DEVICE_NAME_KEY = 'xshare_device_name';

    let deviceId = localStorage.getItem(DEVICE_KEY);
    if (!deviceId) {
      deviceId = 'dev-' + Math.random().toString(36).slice(2, 10);
      localStorage.setItem(DEVICE_KEY, deviceId);
    }
    let deviceName = localStorage.getItem(DEVICE_NAME_KEY);
    if (!deviceName) {
      deviceName = prompt('Name this device', navigator.platform || 'device') || 'Device';
      localStorage.setItem(DEVICE_NAME_KEY, deviceName.trim());
    }

    // DOM refs
    const gateView = document.getElementById('gateView');
    const appView = document.getElementById('appView');
    const statusChip = document.getElementById('statusChip');
    const peersBtn = document.getElementById('peersBtn');
    const qrBtn = document.getElementById('qrBtn');
    const drawer = document.getElementById('drawer');
    const drawerBackdrop = document.getElementById('drawerBackdrop');
    const peerList = document.getElementById('peerList');
    const dropzone = document.getElementById('dropzone');
    const fileInput = document.getElementById('fileInput');
    const browseBtn = document.getElementById('browseBtn');
    const queueList = document.getElementById('queueList');
    const queueCount = document.getElementById('queueCount');
    const filesList = document.getElementById('filesList');
    const fileCount = document.getElementById('fileCount');
    const downloadAllBtn = document.getElementById('downloadAllBtn');

    // State
    let connected = false;
    let activeUpload = null;
    const uploadQueue = [];
    let refreshInFlight = false;
    let refreshPending = false;
    let lastFileSeq = 0;
    let lastTransferSeq = 0;

    // ================================================================
    // UTILITY FUNCTIONS
    // ================================================================
    function escapeHtml(s) {
      return String(s)
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;')
        .replaceAll("'", '&#39;');
    }

    function humanBytes(bytes) {
      const units = ['B','KB','MB','GB','TB'];
      let size = Number(bytes || 0);
      let unit = 0;
      while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit++; }
      return unit === 0 ? `${size.toFixed(0)} ${units[unit]}` : `${size.toFixed(1)} ${units[unit]}`;
    }

    function iconLabel(name) {
      return (name || 'F').trim().slice(0, 1).toUpperCase();
    }

    function showApp(show) {
      gateView.style.display = show ? 'none' : 'grid';
      appView.style.display = show ? 'block' : 'none';
      statusChip.textContent = show ? 'Connected' : 'Waiting';
      connected = show;
    }

    function openDrawer() {
      drawer.classList.add('open');
      drawerBackdrop.classList.add('open');
    }
    function closeDrawer() {
      drawer.classList.remove('open');
      drawerBackdrop.classList.remove('open');
    }
    function toggleDrawer() {
      if (drawer.classList.contains('open')) closeDrawer();
      else openDrawer();
    }
    peersBtn.addEventListener('click', toggleDrawer);
    qrBtn.addEventListener('click', toggleDrawer);
    drawerBackdrop.addEventListener('click', closeDrawer);

    // ================================================================
    // DOWNLOAD – Direct anchor download (works for huge files)
    // ================================================================
    function downloadDirect(url, name) {
      const a = document.createElement('a');
      a.href = url;
      a.download = name || 'download';
      a.rel = 'noopener';
      document.body.appendChild(a);
      a.click();
      a.remove();
    }

    // ================================================================
    // RENDER FUNCTIONS
    // ================================================================
    function renderPeers(peers) {
      if (!peers || !peers.length) {
        peerList.innerHTML = '<div class="empty">No connected devices.</div>';
        return;
      }
      peerList.innerHTML = peers.map(p => `
        <div class="peer">
          <div>
            <strong>${escapeHtml(p.device_name || 'Device')}</strong>
            <span>${escapeHtml(p.device_id || '')}</span>
          </div>
          <div style="text-align:right;">
            <strong>Online</strong>
            <span>${escapeHtml(p.last_seen || '')}</span>
          </div>
        </div>
      `).join('');
    }

    function renderTransferCard(t) {
      const isDone = t.status === 'done';
      const isUploader = t.uploader_id === deviceId;
      const showCancel = (t.status === 'queued' || t.status === 'uploading') && isUploader;
      const showDownload = isDone && !isUploader;

      const pct = Math.max(0, Math.min(100, Number(t.progress || 0)));
      const statusText = t.status === 'queued' ? 'Queued' :
                         t.status === 'uploading' ? 'Uploading' :
                         t.status === 'done' ? 'Done' :
                         t.status === 'error' ? 'Error' : 'Canceled';
      const card = document.createElement('div');
      card.className = 'card transfer-card';
      card.dataset.transferId = t.id;
      card.dataset.status = t.status;
      card.innerHTML = `
        <div class="file-row">
          <div class="icon">${escapeHtml(iconLabel(t.name))}</div>
          <div class="meta">
            <div class="filename">${escapeHtml(t.name || '')}</div>
            <div class="submeta">
              <span class="pill">${escapeHtml(t.type || 'file')}</span>
              <span class="pill green">${escapeHtml(humanBytes(t.size || 0))}</span>
              <span class="pill yellow">${escapeHtml(statusText)}</span>
              ${t.uploader_name ? `<span class="pill red">by ${escapeHtml(t.uploader_name)}</span>` : ''}
            </div>
            <div class="progress"><div class="bar" style="width:${pct}%"></div></div>
            <div class="statusline">${escapeHtml(t.status_detail || statusText)}</div>
          </div>
          <div class="file-actions">
            ${showDownload ? `<button class="btn download-link" type="button" data-uploader="${escapeHtml(t.uploader_id || '')}" data-download-url="${escapeHtml(t.download_url || '#')}" data-download-name="${escapeHtml(t.name || 'download')}">Download</button>` : ''}
            ${showCancel ? `<button class="btn-danger" data-cancel="${escapeHtml(t.id)}" type="button">Cancel</button>` : ''}
          </div>
        </div>
      `;
      return card;
    }

    function renderFileCard(file) {
      const isUploader = file.uploader_id === deviceId;
      const showDownload = !isUploader;
      const card = document.createElement('div');
      card.className = 'card file-card';
      card.dataset.fileId = file.id;
      card.dataset.uploader = file.uploader_id || '';
      card.innerHTML = `
        <div class="file-row">
          <div class="icon">${escapeHtml(iconLabel(file.name))}</div>
          <div class="meta">
            <div class="filename">${escapeHtml(file.name)}</div>
            <div class="submeta">
              <span class="pill">${escapeHtml(file.type || 'file')}</span>
              <span class="pill green">${escapeHtml(humanBytes(file.size || 0))}</span>
              <span class="pill yellow">${escapeHtml(file.created_at || '')}</span>
              ${file.uploader_name ? `<span class="pill red">by ${escapeHtml(file.uploader_name)}</span>` : ''}
            </div>
          </div>
          <div class="file-actions">
            ${showDownload ? `<button class="btn download-link" type="button" data-uploader="${escapeHtml(file.uploader_id || '')}" data-download-url="${escapeHtml(file.download_url || '#')}" data-download-name="${escapeHtml(file.name || 'download')}">Download</button>` : ''}
          </div>
        </div>
      `;
      return card;
    }

    function updateCounts(data) {
      const active = (data.transfers || []).filter(t => t.status === 'queued' || t.status === 'uploading').length;
      queueCount.textContent = String(active);
      fileCount.textContent = String(data.total_files || 0);
    }

    function syncTransfers(data) {
      const transfers = data.transfers || [];
      const files = data.files || [];

      const activeTransfers = transfers.filter(t => t.status === 'queued' || t.status === 'uploading');
      const queueSection = document.getElementById('queueList');
      const filesSection = document.getElementById('filesList');

      if (!activeTransfers.length) {
        queueSection.innerHTML = '<div class="empty">No active uploads.</div>';
      } else {
        queueSection.innerHTML = '';
        activeTransfers.forEach(t => {
          const node = renderTransferCard(t);
          queueSection.appendChild(node);
        });
      }

      if (!files.length) {
        filesSection.innerHTML = '<div class="empty" id="emptyFiles">No files shared.</div>';
      } else {
        filesSection.innerHTML = '';
        files.forEach(f => {
          const node = renderFileCard(f);
          filesSection.appendChild(node);
        });
      }

      updateCounts(data);
      updateDownloadAllButton(files);
    }

    function updateDownloadAllButton(files) {
      const downloadable = files.filter(f => f.uploader_id && f.uploader_id !== deviceId);
      if (downloadable.length > 0 && !activeUpload && uploadQueue.length === 0) {
        downloadAllBtn.style.display = '';
        downloadAllBtn._files = downloadable;
      } else {
        downloadAllBtn.style.display = 'none';
        downloadAllBtn._files = [];
      }
    }

    // ================================================================
    // REFRESH STATE (polling)
    // ================================================================
    async function refreshState() {
      if (refreshInFlight) {
        refreshPending = true;
        return;
      }
      refreshInFlight = true;
      try {
        const url = `/api/state/${encodeURIComponent(ROOM_ID)}?device_id=${encodeURIComponent(deviceId)}&after_file_seq=${lastFileSeq}&after_transfer_seq=${lastTransferSeq}`;
        const res = await fetch(url, { cache: 'no-store' });
        const data = await res.json();

        renderPeers(data.connected_devices || []);
        const hasOther = (data.connected_count || 0) > 1;
        showApp(hasOther);
        syncTransfers(data);

        (data.transfers || []).forEach(t => {
          lastTransferSeq = Math.max(lastTransferSeq, Number(t.seq) || 0);
        });
        (data.files || []).forEach(f => {
          lastFileSeq = Math.max(lastFileSeq, Number(f.seq) || 0);
        });
      } catch (err) {
        console.warn('Refresh error:', err);
      } finally {
        refreshInFlight = false;
        if (refreshPending) {
          refreshPending = false;
          setTimeout(refreshState, 0);
        }
      }
    }

    // ================================================================
    // PRESENCE PING
    // ================================================================
    async function sendPresence() {
      try {
        await fetch('/api/presence/' + encodeURIComponent(ROOM_ID), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ device_id: deviceId, device_name: deviceName || 'Device' })
        });
      } catch (_) {}
    }

    // ================================================================
    // UPLOAD LOGIC (chunked)
    // ================================================================
    async function apiJson(url, payload) {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      return data;
    }

    async function createTransfer(file) {
      const transferId = crypto.randomUUID ? crypto.randomUUID() : `t-${Date.now()}-${Math.random().toString(16).slice(2)}`;
      await apiJson('/api/transfers/' + encodeURIComponent(ROOM_ID) + '/start', {
        transfer_id: transferId,
        name: file.name,
        size: file.size,
        type: file.type || 'application/octet-stream',
        uploader_id: deviceId,
        uploader_name: deviceName || 'Device'
      });
      return transferId;
    }

    function xhrUpload(url, formData, onProgress, signal) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', url, true);
        xhr.responseType = 'json';
        xhr.upload.onprogress = (e) => {
          if (e.lengthComputable && onProgress) onProgress((e.loaded / e.total) * 100);
        };
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response || {});
          else reject(new Error((xhr.response && xhr.response.error) || `HTTP ${xhr.status}`));
        };
        xhr.onerror = () => reject(new Error('Network error'));
        xhr.send(formData);
        if (signal) {
          signal.addEventListener('abort', () => {
            try { xhr.abort(); } catch (_) {}
            reject(new DOMException('Aborted', 'AbortError'));
          }, { once: true });
        }
      });
    }

    async function uploadFileChunked(file, transferId) {
      const totalChunks = Math.ceil(file.size / CHUNK_SIZE);
      let uploaded = 0;

      const updateProgress = async (pct, status_detail) => {
        const rounded = Math.max(0, Math.min(100, Math.round(pct || 0)));
        await apiJson('/api/transfers/' + encodeURIComponent(ROOM_ID) + '/' + encodeURIComponent(transferId) + '/progress', {
          progress: rounded,
          status: 'uploading',
          status_detail: status_detail || `Uploading ${rounded}%`,
          device_id: deviceId
        });
      };

      for (let i = 0; i < totalChunks; i++) {
        const start = i * CHUNK_SIZE;
        const end = Math.min(start + CHUNK_SIZE, file.size);
        const chunk = file.slice(start, end);
        const form = new FormData();
        form.append('chunk', chunk);
        form.append('chunk_index', i);
        form.append('total_chunks', totalChunks);
        form.append('device_id', deviceId);
        form.append('device_name', deviceName || 'Device');

        await xhrUpload('/api/upload_chunk/' + encodeURIComponent(ROOM_ID) + '/' + encodeURIComponent(transferId), form, (pct) => {
          const overall = ((i + pct / 100) / totalChunks) * 100;
          updateProgress(overall, `Uploading ${Math.round(overall)}%`);
        });

        uploaded += chunk.size;
        const overallPct = Math.min(100, (uploaded / file.size) * 100);
        await updateProgress(overallPct, `Uploading ${Math.round(overallPct)}%`);
      }

      await apiJson('/api/upload_chunk/' + encodeURIComponent(ROOM_ID) + '/' + encodeURIComponent(transferId) + '/finalize', {
        device_id: deviceId,
        device_name: deviceName || 'Device'
      });
    }

    async function processUploadQueue() {
      if (activeUpload || !uploadQueue.length) return;
      const next = uploadQueue.shift();
      activeUpload = next;
      try {
        const transferId = await createTransfer(next.file);
        next.transferId = transferId;
        await uploadFileChunked(next.file, transferId);
      } catch (err) {
        try {
          if (next && next.transferId) {
            await apiJson('/api/transfers/' + encodeURIComponent(ROOM_ID) + '/' + encodeURIComponent(next.transferId) + '/progress', {
              progress: 0,
              status: 'error',
              status_detail: String(err && err.message ? err.message : 'Failed'),
              device_id: deviceId
            });
          }
        } catch (_) {}
      } finally {
        activeUpload = null;
        refreshState();
        if (uploadQueue.length) {
          setTimeout(processUploadQueue, 250);
        }
      }
    }

    async function queueFiles(fileList) {
      const files = Array.from(fileList || []);
      if (!files.length) return;
      for (const file of files) {
        uploadQueue.push({ file, transferId: null });
      }
      refreshState();
      processUploadQueue();
    }

    async function cancelTransfer(id) {
      await apiJson('/api/transfers/' + encodeURIComponent(ROOM_ID) + '/' + encodeURIComponent(id) + '/cancel', {
        device_id: deviceId
      });
      refreshState();
    }

    // ================================================================
    // EVENT BINDINGS
    // ================================================================
    dropzone.addEventListener('click', (e) => {
      if (e.target.closest('button')) return;
      fileInput.click();
    });
    browseBtn.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', (e) => queueFiles(e.target.files));
    dropzone.addEventListener('dragover', (e) => { e.preventDefault(); dropzone.classList.add('dragover'); });
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
    dropzone.addEventListener('drop', (e) => {
      e.preventDefault();
      dropzone.classList.remove('dragover');
      if (e.dataTransfer && e.dataTransfer.files) queueFiles(e.dataTransfer.files);
    });

    queueList.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-cancel]');
      if (!btn) return;
      cancelTransfer(btn.getAttribute('data-cancel'));
    });

    filesList.addEventListener('click', async (e) => {
      const btn = e.target.closest('.download-link');
      if (!btn) return;
      e.preventDefault();
      const url = btn.dataset.downloadUrl;
      const name = btn.dataset.downloadName || 'download';
      downloadDirect(url, name);
    });

    downloadAllBtn.addEventListener('click', async () => {
      const files = downloadAllBtn._files || [];
      if (!files.length) return;
      downloadAllBtn.disabled = true;
      downloadAllBtn.textContent = 'Downloading...';
      let success = 0;
      for (const f of files) {
        try {
          downloadDirect(f.download_url, f.name);
          success++;
        } catch (err) {
          console.warn('Download all: error for', f.name, err);
        }
        await new Promise(r => setTimeout(r, 200));
      }
      downloadAllBtn.textContent = `⬇ Download All (${success}/${files.length})`;
      setTimeout(() => {
        downloadAllBtn.textContent = '⬇ Download All';
        downloadAllBtn.disabled = false;
      }, 3000);
    });

    // ================================================================
    // INIT
    // ================================================================
    sendPresence();
    refreshState();
    setInterval(() => {
      sendPresence();
      refreshState();
    }, 2500);
  </script>
</body>
</html>
"""

# ----------------------------------------------------------------------
# Helper to build template context
# ----------------------------------------------------------------------
def template_context(room_id: str) -> Dict[str, Any]:
    room = ensure_room(room_id)
    url = build_room_url(room_id)
    return {
        "app_name": APP_NAME,
        "room_id": room_id,
        "room_url": url,
        "room_qr_b64": qr_png_data(url),
        "base_url": room_base_url(),
        "files": list(reversed(room["files"])),
        "transfers": list(reversed(room["transfers"])),
        "total_files": len(room["files"]),
        "CHUNK_SIZE": CHUNK_SIZE,
    }

# ----------------------------------------------------------------------
# Flask routes – our internal API (presence, state, transfers, chunks)
# ----------------------------------------------------------------------
@app.before_request
def _housekeeping() -> None:
    cleanup_presence()

@app.get("/")
def index() -> Response:
    return render_room(ROOM_ID)

@app.get("/r/<room_id>")
def render_room(room_id: str) -> Response:
    ctx = template_context(room_id)
    ctx["files"] = [{**f, "size_human": human_size(int(f.get("size", 0)))} for f in ctx["files"]]
    return render_template_string(PAGE, **ctx)

@app.post("/api/presence/<room_id>")
def api_presence(room_id: str):
    ensure_room(room_id)
    payload = request.get_json(silent=True) or {}
    device_id = str(payload.get("device_id") or request.form.get("device_id") or "anonymous")
    device_name = str(payload.get("device_name") or request.form.get("device_name") or "Device").strip() or "Device"
    with ROOM_LOCK:
        PRESENCE.setdefault(room_id, {})[device_id] = {
            "device_id": device_id,
            "device_name": device_name,
            "last_seen": iso(),
        }
    return jsonify({"ok": True})

@app.get("/api/state/<room_id>")
def api_state(room_id: str):
    room = ensure_room(room_id)
    device_id = request.args.get("device_id", "")
    peers = presence_snapshot(room_id)

    with ROOM_LOCK:
        transfers = [{
            "id": t["id"],
            "seq": t["seq"],
            "name": t["name"],
            "size": t["size"],
            "size_human": human_size(int(t["size"] or 0)),
            "type": t["type"],
            "uploader_id": t["uploader_id"],
            "uploader_name": t["uploader_name"],
            "created_at": t["created_at"],
            "status": t["status"],
            "status_detail": t.get("status_detail", t["status"]),
            "progress": t.get("progress", 0),
            "file_id": t.get("file_id"),
            "download_url": url_for("download_file", room_id=room_id, file_id=t["file_id"]) if t.get("file_id") else None,
        } for t in room["transfers"]]
        files = [{
            "id": f["id"],
            "seq": f["seq"],
            "name": f["name"],
            "size": f["size"],
            "size_human": human_size(int(f["size"])),
            "type": f["type"],
            "created_at": f["created_at"],
            "uploader_id": f.get("uploader_id"),
            "uploader_name": f.get("uploader_name"),
            "download_url": url_for("download_file", room_id=room_id, file_id=f["id"]),
        } for f in room["files"]]

    return jsonify({
        "room_id": room_id,
        "total_files": len(room["files"]),
        "connected_count": len(peers),
        "connected_devices": peers,
        "device_id": device_id,
        "transfers": transfers,
        "files": files,
    })

@app.post("/api/transfers/<room_id>/start")
def api_transfer_start(room_id: str):
    room = ensure_room(room_id)
    payload = request.get_json(silent=True) or {}
    transfer_id = str(payload.get("transfer_id") or secrets.token_urlsafe(10))
    name = str(payload.get("name") or "file")
    size = int(payload.get("size") or 0)
    ftype = str(payload.get("type") or "application/octet-stream")
    uploader_id = str(payload.get("uploader_id") or "anonymous")
    uploader_name = str(payload.get("uploader_name") or "Device")
    with ROOM_LOCK:
        room["transfer_seq"] += 1
        transfer = {
            "id": transfer_id,
            "seq": room["transfer_seq"],
            "name": name,
            "size": size,
            "type": ftype,
            "uploader_id": uploader_id,
            "uploader_name": uploader_name,
            "created_at": iso(),
            "status": "queued",
            "status_detail": "Queued",
            "progress": 0,
            "file_id": None,
        }
        room["transfers"].append(transfer)
    cond = room_upload_condition(room_id)
    with cond:
        cond.notify_all()
    return jsonify({"ok": True, "transfer": transfer})

@app.post("/api/transfers/<room_id>/<transfer_id>/progress")
def api_transfer_progress(room_id: str, transfer_id: str):
    room = ensure_room(room_id)
    payload = request.get_json(silent=True) or {}
    progress = float(payload.get("progress") or 0)
    status = str(payload.get("status") or "uploading")
    status_detail = str(payload.get("status_detail") or status.title())
    with ROOM_LOCK:
        transfer = next((t for t in room["transfers"] if t["id"] == transfer_id), None)
        if not transfer:
            return jsonify({"error": "Not found"}), 404
        transfer["progress"] = max(0, min(100, progress))
        transfer["status"] = status
        transfer["status_detail"] = status_detail
    return jsonify({"ok": True})

@app.post("/api/transfers/<room_id>/<transfer_id>/cancel")
def api_transfer_cancel(room_id: str, transfer_id: str):
    room = ensure_room(room_id)
    cond = room_upload_condition(room_id)
    with cond:
        transfer = next((t for t in room["transfers"] if t["id"] == transfer_id), None)
        if not transfer:
            return jsonify({"error": "Not found"}), 404
        if transfer.get("status") in {"done", "error"}:
            return jsonify({"ok": True})
        transfer["status"] = "canceled"
        transfer["status_detail"] = "Canceled"
        transfer["progress"] = 0
        # Delete temporary file if it exists
        temp_path = UPLOAD_TEMP_DIR / transfer_id
        if temp_path.exists():
            temp_path.unlink()
        # Also delete old chunk dir if present (backwards compatibility)
        chunk_dir = CACHE_DIR / "chunks" / transfer_id
        if chunk_dir.exists():
            shutil.rmtree(chunk_dir, ignore_errors=True)
        cond.notify_all()
    return jsonify({"ok": True})

@app.post("/api/upload_chunk/<room_id>/<transfer_id>")
def upload_chunk(room_id: str, transfer_id: str):
    room = ensure_room(room_id)
    transfer = next((t for t in room["transfers"] if t["id"] == transfer_id), None)
    if not transfer:
        return jsonify({"error": "Transfer not found"}), 404

    if "chunk" not in request.files:
        return jsonify({"error": "No chunk file in request"}), 400

    chunk_file = request.files["chunk"]
    if not chunk_file.filename:
        return jsonify({"error": "No file selected"}), 400

    chunk_index = request.form.get("chunk_index", type=int)
    total_chunks = request.form.get("total_chunks", type=int)
    if chunk_index is None or total_chunks is None:
        return jsonify({"error": "Missing chunk metadata"}), 400

    # Ensure temporary upload directory exists
    UPLOAD_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    temp_path = UPLOAD_TEMP_DIR / transfer_id

    # Append this chunk to the temporary file
    try:
        # Use a large buffer to stream efficiently
        with open(temp_path, "ab") as f:
            # Werkzeug's save method is efficient, but we want to avoid extra copies.
            # We'll read from the stream in chunks and write.
            # Use a 1 MB buffer for the copy.
            chunk_size = 1024 * 1024
            while True:
                data = chunk_file.stream.read(chunk_size)
                if not data:
                    break
                f.write(data)
    except Exception as e:
        return jsonify({"error": f"Failed to write chunk: {e}"}), 500

    progress = ((chunk_index + 1) / total_chunks) * 100
    with ROOM_LOCK:
        transfer["progress"] = min(100, progress)
        transfer["status_detail"] = f"Uploading {int(progress)}%"

    return jsonify({"ok": True, "chunk_index": chunk_index, "total": total_chunks})

@app.post("/api/upload_chunk/<room_id>/<transfer_id>/finalize")
def finalize_upload(room_id: str, transfer_id: str):
    room = ensure_room(room_id)
    transfer = next((t for t in room["transfers"] if t["id"] == transfer_id), None)
    if not transfer:
        return jsonify({"error": "Transfer not found"}), 404

    device_id = request.form.get("device_id", "anonymous")
    device_name = request.form.get("device_name", "").strip() or None
    if device_id == "anonymous":
        device_id = transfer.get("uploader_id", "anonymous")
    if not device_name:
        device_name = transfer.get("uploader_name")

    temp_path = UPLOAD_TEMP_DIR / transfer_id
    if not temp_path.exists():
        return jsonify({"error": "No uploaded data found"}), 400

    disk_dir = ensure_room_storage(room_id)
    original = transfer["name"]
    stored_name = make_download_name(room_id, original)
    final_path = disk_dir / stored_name

    # Move (rename) the temporary file to its final location – very fast
    try:
        shutil.move(str(temp_path), str(final_path))
        size = final_path.stat().st_size
        mimetype = transfer.get("type") or mimetypes.guess_type(original)[0] or "application/octet-stream"
    except Exception as e:
        # Clean up temp on failure
        temp_path.unlink(missing_ok=True)
        with ROOM_LOCK:
            transfer["status"] = "error"
            transfer["status_detail"] = f"Finalize failed: {e}"
            transfer["progress"] = 0
        return jsonify({"error": "Failed to finalize file"}), 500

    with ROOM_LOCK:
        room["file_seq"] += 1
        file_id = secrets.token_urlsafe(12)
        file_meta = {
            "id": file_id,
            "seq": room["file_seq"],
            "name": original,
            "stored_name": stored_name,
            "path": str(final_path),
            "size": size,
            "type": mimetype,
            "created_at": iso(),
            "uploader_id": device_id,
            "uploader_name": device_name,
            "transfer_id": transfer_id,
        }
        room["files"].append(file_meta)

        transfer["status"] = "done"
        transfer["status_detail"] = "Done"
        transfer["progress"] = 100
        transfer["file_id"] = file_id
        transfer["size"] = size
        transfer["type"] = mimetype
        transfer["name"] = original
        transfer["uploader_id"] = device_id
        transfer["uploader_name"] = device_name

    return jsonify({
        "ok": True,
        "file": {
            "id": file_meta["id"],
            "seq": file_meta["seq"],
            "name": file_meta["name"],
            "size": file_meta["size"],
            "size_human": human_size(file_meta["size"]),
            "type": file_meta["type"],
            "created_at": file_meta["created_at"],
            "uploader_id": file_meta["uploader_id"],
            "uploader_name": file_meta["uploader_name"],
            "download_url": url_for("download_file", room_id=room_id, file_id=file_meta["id"]),
        }
    })

from flask import Response, stream_with_context

@app.get("/download/<room_id>/<file_id>")
def download_file(room_id: str, file_id: str):
    """Serve the file for download. Returns JSON error if not found."""
    room = ensure_room(room_id)
    item = find_file(room_id, file_id)
    if not item:
        print(f"[ERROR] File not found in room: room_id={room_id}, file_id={file_id}")
        return jsonify({"error": "File not found"}), 404

    path = Path(item["path"])
    if not path.exists():
        stored_name = item.get("stored_name")
        if stored_name:
            alt_path = room_path(room_id) / stored_name
            if alt_path.exists():
                path = alt_path
                print(f"[INFO] Using alternate path: {alt_path}")
            else:
                print(f"[ERROR] File missing at {path} and alt {alt_path}")
                return jsonify({"error": "File not found on disk"}), 404
        else:
            print(f"[ERROR] File path does not exist: {path}")
            return jsonify({"error": "File not found on disk"}), 404

    if not path.exists():
        print(f"[ERROR] File still missing after fallback: {path}")
        return jsonify({"error": "File not found"}), 404

    # --- Streaming generator with 32 MB chunks ---
    def generate():
        chunk_size = DOWNLOAD_CHUNK_SIZE  # 32 MB
        with open(path, "rb") as f:
            while True:
                data = f.read(chunk_size)
                if not data:
                    break
                yield data

    response = Response(
        stream_with_context(generate()),
        mimetype=item.get("type") or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename={item['name']}",
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
            "X-Content-Type-Options": "nosniff",
        }
    )
    return response

# ----------------------------------------------------------------------
# SHAREit protocol endpoints (for phone compatibility)
# ----------------------------------------------------------------------
@app.route("/pipe", methods=["POST"])
def pipe():
    data = request.get_json(silent=True) or {}
    msg_type = data.get("msg_type")
    msg = data.get("msg", {})
    room_id = ROOM_ID

    from_device = data.get("from", "unknown")
    to_device = data.get("to", "")

    with ROOM_LOCK:
        PRESENCE.setdefault(room_id, {})[from_device] = {
            "device_id": from_device,
            "device_name": from_device,
            "last_seen": iso(),
        }

    if msg_type == "user_presence":
        name = data.get("user_name", from_device)
        with ROOM_LOCK:
            if from_device in PRESENCE[room_id]:
                PRESENCE[room_id][from_device]["device_name"] = name
        return jsonify({"status": "ok"})

    elif msg_type == "contents_session":
        return jsonify({"status": "ok"})

    elif msg_type == "content_items":
        items = msg if isinstance(msg, list) else []
        room = ensure_room(room_id)
        for item in items:
            transfer_id = item.get("id", secrets.token_urlsafe(10))
            name = item.get("name", "file")
            size = item.get("filesize", 0)
            ftype = item.get("type", "application/octet-stream")
            with ROOM_LOCK:
                room["transfer_seq"] += 1
                transfer = {
                    "id": transfer_id,
                    "seq": room["transfer_seq"],
                    "name": name,
                    "size": size,
                    "type": ftype,
                    "uploader_id": from_device,
                    "uploader_name": from_device,
                    "created_at": iso(),
                    "status": "queued",
                    "status_detail": "Queued",
                    "progress": 0,
                    "file_id": None,
                }
                room["transfers"].append(transfer)
        return jsonify({"status": "ok"})

    elif msg_type == "cancel_shared_item":
        record_id = msg.get("record_id")
        if record_id:
            room = ensure_room(room_id)
            with ROOM_LOCK:
                transfer = next((t for t in room["transfers"] if t["id"] == record_id), None)
                if transfer:
                    transfer["status"] = "canceled"
                    transfer["status_detail"] = "Canceled"
                    transfer["progress"] = 0
                    # Delete temporary file if exists
                    temp_path = UPLOAD_TEMP_DIR / record_id
                    if temp_path.exists():
                        temp_path.unlink()
                    # Also old chunk dir
                    chunk_dir = CACHE_DIR / "chunks" / record_id
                    if chunk_dir.exists():
                        shutil.rmtree(chunk_dir, ignore_errors=True)
        return jsonify({"status": "ok"})

    else:
        return jsonify({"status": "ok"})

@app.route("/webuser", methods=["GET"])
def webuser():
    return jsonify({
        "status": 0,
        "pc_id": PC_DEVICE_ID,
        "pc_ip": get_local_ip(),
        "pc_name": PC_DEVICE_NAME,
    })

@app.route("/upload", methods=["POST"])
def upload_shareit():
    room_id = ROOM_ID
    room = ensure_room(room_id)

    file_obj = request.files.get("file")
    if not file_obj:
        return jsonify({"error": "No file"}), 400

    name = request.form.get("name", file_obj.filename or "file")
    size = request.form.get("size", type=int) or 0
    ftype = request.form.get("type", file_obj.mimetype or "application/octet-stream")
    record_id = request.form.get("recordid", secrets.token_urlsafe(12))
    uploader_id = request.form.get("from", "phone")

    original = secure_filename(name) or f"file_{secrets.token_hex(4)}"
    stored_name = make_download_name(room_id, original)
    disk_dir = ensure_room_storage(room_id)
    disk_path = disk_dir / stored_name

    try:
        # Save with a large buffer (1 MB) for speed
        file_obj.save(disk_path, buffer_size=1024*1024)
        size = disk_path.stat().st_size
        mimetype = file_obj.mimetype or mimetypes.guess_type(original)[0] or "application/octet-stream"
    except Exception as e:
        return jsonify({"error": f"Save failed: {e}"}), 500

    with ROOM_LOCK:
        room["file_seq"] += 1
        file_id = secrets.token_urlsafe(12)
        file_meta = {
            "id": file_id,
            "seq": room["file_seq"],
            "name": original,
            "stored_name": stored_name,
            "path": str(disk_path),
            "size": size,
            "type": mimetype,
            "created_at": iso(),
            "uploader_id": uploader_id,
            "uploader_name": uploader_id,
            "transfer_id": record_id,
        }
        room["files"].append(file_meta)

        room["transfer_seq"] += 1
        transfer = {
            "id": record_id,
            "seq": room["transfer_seq"],
            "name": original,
            "size": size,
            "type": mimetype,
            "uploader_id": uploader_id,
            "uploader_name": uploader_id,
            "created_at": iso(),
            "status": "done",
            "status_detail": "Done",
            "progress": 100,
            "file_id": file_id,
        }
        room["transfers"].append(transfer)

    return jsonify({
        "status": 0,
        "file": {
            "id": file_id,
            "name": original,
            "size": size,
            "type": mimetype,
            "download_url": url_for("download_file", room_id=room_id, file_id=file_id),
        }
    })

from flask import Response, stream_with_context, after_this_request
import tempfile
import os

@app.route("/downloadzip", methods=["GET"])
def download_zip():
    room_id = ROOM_ID
    metadata_id = request.args.get("metadataid")
    room = ensure_room(room_id)
    files_to_zip = room["files"] if not metadata_id else [f for f in room["files"] if f.get("metadataid") == metadata_id]

    if not files_to_zip:
        return jsonify({"error": "No files to zip"}), 404

    # Create the zip in a temporary file
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    zip_path = tmp.name
    tmp.close()  # close the file handle so we can open it later for reading

    try:
        with ZipFile(zip_path, "w") as zf:
            for f in files_to_zip:
                path = Path(f["path"])
                if path.exists():
                    zf.write(path, arcname=f["name"])

        # Generator that streams the zip file in chunks
        def generate():
            chunk_size = DOWNLOAD_CHUNK_SIZE  # 32 MB
            with open(zip_path, "rb") as f:
                while True:
                    data = f.read(chunk_size)
                    if not data:
                        break
                    yield data

        # Schedule deletion of the temporary file after the response is sent
        @after_this_request
        def remove_zip_file(response):
            try:
                os.unlink(zip_path)
            except Exception:
                pass
            return response

        return Response(
            stream_with_context(generate()),
            mimetype="application/zip",
            headers={
                "Content-Disposition": "attachment; filename=files.zip",
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            }
        )

    except Exception as e:
        # If any error occurs, clean up the temporary file
        try:
            os.unlink(zip_path)
        except Exception:
            pass
        return jsonify({"error": f"Failed to create zip: {e}"}), 500
# ----------------------------------------------------------------------
# Health check
# ----------------------------------------------------------------------
@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "app": APP_NAME})

# ----------------------------------------------------------------------
# Main entry point
# ----------------------------------------------------------------------
def main() -> None:
    url = room_base_url()
    install_exit_handlers()

    # Optionally, you can replace the Flask built-in server with waitress for better performance:
    # from waitress import serve
    # def _run_server():
    #     serve(app, host=HOST, port=PORT, threads=8)
    # (Uncomment the above and comment out the Flask run below if you install waitress)

    def _run_server():
        app.run(host=HOST, port=PORT, debug=False, threaded=True, use_reloader=False)

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()

    time.sleep(0.75)
    show_splash()

    try:
        webbrowser.open(url)
    except Exception:
        pass

    time.sleep(0.6)
    start_tray_icon()

    try:
        while not SHUTDOWN_EVENT.is_set():
            time.sleep(0.25)
    except KeyboardInterrupt:
        SHUTDOWN_EVENT.set()
        _shutdown_server()
    finally:
        stop_tray_icon()
        cleanup_runtime_storage()

if __name__ == "__main__":
    main()