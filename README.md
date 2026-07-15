# Xshare 2.0 – Local File Sharing with SHAREit Compatibility

A Python‑based local file transfer application using Flask that enables devices on the same network (Wi‑Fi or hotspot) to share files via a browser interface. Xshare launches a local web server, provides a fixed URL and QR code, and manages file uploads/downloads with progress tracking, a system tray icon, and compatibility with SHAREit mobile clients.

--

## Project Structure

```
.
├── Xshare.py             # Main application script
└── README.md             # Project documentation (this file)
```



## Purpose and High‑Level Description

Xshare creates a **static sharing room** with a fixed URL `http://<local-ip>:5000`. No random token is used – all devices that open this page (or scan the QR code) join the same session. The web interface shows connected devices (presence is automatically updated every few seconds), lists of shared files, and ongoing uploads.

Key features:

- **Fixed URL, fixed room ID** – no room creation; every instance serves the same room.
- **QR code** embedded on the page for quick access from mobile devices.
- **SHAREit protocol support** – Xshare mimics a SHAREit‑compatible server, allowing Android/iPhone SHAREit apps to discover and send files to your PC.
- **Chunked uploads** – files are sent in 100 MB chunks, with real‑time progress updates. Chunks are streamed directly to a temporary file and finalized on completion.
- **Download‑All** – a single button to download all files that were uploaded by others (excluding your own).
- **Smart file visibility** – you cannot download files you uploaded yourself; downloads are only shown for files from other devices.
- **Large‑file support** – downloads are streamed in 32 MB chunks, supporting files larger than 500 MB without memory issues.
- **Ephemeral storage** – uploaded files are stored in a local cache directory (`./cache` or `%APPDATA%/Xshare 2.0/cache` when frozen) and are deleted when the app exits.
- **System tray icon** – provides "Open Xshare" and "Quit" actions; the app runs in the background.

No internet connection is required – all transfers happen directly over HTTP.


## Detailed Code Walkthrough

The main script `Xshare.py` is structured as follows:

### Constants & Global State

- `APP_NAME`, `PORT`, `HOST`, `CHUNK_SIZE` (100 MB), `DOWNLOAD_CHUNK_SIZE` (32 MB), `PRESENCE_TTL_SECONDS` (30 s).
- `ROOM_ID` fixed to `"xshare"` – no random generation.
- Global dictionaries: `ROOMS` (per‑room metadata), `PRESENCE` (connected devices), `ROOM_UPLOAD_CONDS` (condition variables for upload synchronization).
- `PC_DEVICE_ID` and `PC_DEVICE_NAME` – persistent device identity stored in `%APPDATA%/Xshare 2.0/.device_id` (or alongside the script).

### Utility Functions

- `get_base_dir()`, `get_cache_dir()` – determine cache location (script directory or AppData when frozen).
- `now_utc()`, `iso()` – timestamp helpers.
- `get_local_ip()` – find the machine’s local IP.
- `room_path()`, `ensure_room_storage()` – manage per‑room directories.
- `ensure_room()` – initialises the room data structure if not present.
- `room_upload_condition()` – returns a thread‑safe condition for upload coordination.
- `build_room_url()` – builds the fixed URL `http://<ip>:<port>`.
- `qr_png_data()` – generates a Base64‑encoded QR code.
- `make_download_name()` – creates a unique safe filename for stored files.
- `human_size()` – converts bytes to human‑readable strings.
- `find_file()` – retrieves file metadata by ID.

### Presence & Cleanup

- `cleanup_presence()` – removes devices not seen for `PRESENCE_TTL_SECONDS`.
- `presence_snapshot()` – returns a sorted list of active devices.
- `get_device_id()` – loads or creates a persistent device ID.

### Tray, Splash, Exit Handlers

- `show_splash()` – displays a Tkinter splash screen on startup.
- `start_tray_icon()` / `stop_tray_icon()` – create/remove a system tray icon using `pystray`.
- `_shutdown_server()` – attempts to shut down the Flask development server.
- `cleanup_runtime_storage()` – deletes the entire cache directory.
- `install_exit_handlers()` – registers cleanup on normal exit, `SIGINT`, `SIGTERM`, and Windows console close events.

### HTML Template

A large multi‑line string `PAGE` contains the full HTML/CSS/JavaScript frontend. It:

- Shows a gate (QR code) until at least one other device is detected.
- Provides a drag‑and‑drop zone for uploading files.
- Lists active uploads with progress bars.
- Shows shared files with download buttons (only for files from other devices).
- Includes a “Download All” button that triggers sequential downloads.
- Automatically polls the server via `/api/state` every 2.5 seconds and sends presence updates via `/api/presence`.

### Flask Routes – Internal API

- `@app.get("/")` – redirects to the fixed room page.
- `@app.get("/r/<room_id>")` – renders the HTML interface; `room_id` is ignored (always uses `ROOM_ID`).
- `@app.post("/api/presence/<room_id>")` – updates a device’s presence (device_id, device_name, last_seen).
- `@app.get("/api/state/<room_id>")` – returns the current room state: files, transfers, connected devices, and per‑file download URLs.
- `@app.post("/api/transfers/<room_id>/start")` – creates a new transfer record (queued).
- `@app.post("/api/transfers/<room_id>/<transfer_id>/progress")` – updates progress/status of a transfer.
- `@app.post("/api/transfers/<room_id>/<transfer_id>/cancel")` – cancels a transfer and deletes any partial data.

- **Chunked Upload Endpoints** (core new feature):
  - `@app.post("/api/upload_chunk/<room_id>/<transfer_id>")` – receives a chunk (100 MB max) and appends it to a temporary file `uploads/<transfer_id>`. The client sends `chunk`, `chunk_index`, and `total_chunks`.
  - `@app.post("/api/upload_chunk/<room_id>/<transfer_id>/finalize")` – finalises the upload: moves the temporary file to the room directory, creates a file metadata entry, and marks the transfer as `done`.

- `@app.get("/download/<room_id>/<file_id>")` – streams the file to the client in 32 MB chunks. Sets appropriate cache headers and Content‑Disposition.

### SHAREit Protocol Endpoints (Mobile Compatibility)

Xshare implements a subset of the SHAREit protocol so that SHAREit apps on Android/iOS can discover the PC and send files:

- `@app.route("/pipe", methods=["POST"])` – handles various SHAREit messages:
  - `user_presence` – updates presence.
  - `contents_session` – acknowledges a session.
  - `content_items` – creates transfer records for multiple files.
  - `cancel_shared_item` – cancels a transfer.
- `@app.route("/webuser", methods=["GET"])` – returns PC identity and IP for discovery.
- `@app.route("/upload", methods=["POST"])` – accepts a direct file upload (used by SHAREit clients) and creates a file entry.
- `@app.route("/downloadzip", methods=["GET"])` – optionally creates a ZIP archive of selected files and streams it (used for “download all” in some SHAREit clients).

### Health Check & Main

- `@app.get("/healthz")` – simple health check.
- `main()` – initialises exit handlers, starts the Flask server in a background thread, shows the splash screen, opens the browser, starts the tray icon, and waits for the shutdown event.


## Usage Examples

### Running the Server

Install dependencies:

```bash
pip install flask qrcode pillow pystray
```

Run:

```bash
python Xshare.py
```

This will:
- Start the HTTP server on `http://<your-ip>:5000`.
- Display a splash screen.
- Open your default browser to the sharing page.
- Create a tray icon.

### Sharing Files

- Open the displayed URL on any device in the same network.
- Scan the QR code with a mobile browser (or SHAREit app) to access the page.
- Drag & drop files onto the web interface, or use the file browser.
- Upload progress is shown in real time.
- Files from other devices appear in the “Shared files” section; click “Download” to save them.

### Using SHAREit Mobile App

- On your phone, open SHAREit and select “Send”.
- The PC running Xshare should appear as a receiver (because of the SHAREit protocol endpoints).
- Select files and send – they will appear in the web interface and can be downloaded from the PC or other devices.

### Stopping the Server

- Right‑click the tray icon and choose **Quit**, or press `Ctrl+C` in the terminal.
- The application cleans up all cached files and exits.

### Environment Variables

| Variable | Description                                        |
| -------- | -------------------------------------------------- |
| `PORT`   | Port used by the Flask server. Defaults to `5000`. |

*(Note: `XSHARE_CACHE_DIR` is not used in this version; cache is placed in `./cache` when running as a script, or in `%APPDATA%/Xshare 2.0/cache` when compiled as a Windows executable.)*


## Dependencies and Environment

- **Python 3.8+** (tested on 3.8, 3.9, 3.10, 3.11).
- **Flask** – web server and API endpoints.
- **qrcode** – QR code generation.
- **Pillow** – used for drawing the tray icon image.
- **pystray** – system tray icon support.

Install all dependencies via:

```bash
pip install flask qrcode pillow pystray
```

No database or external services are required.


## Security and Privacy Considerations

- **Local network only** – no SSL/TLS. Do not expose this server to the internet.
- **No authentication** – anyone on the same network can access the URL and upload/download files. Share the URL carefully.
- **Data retention** – files are stored temporarily in the cache directory and deleted on shutdown. Until then, they remain on disk.
- **Filename sanitisation** – `secure_filename` prevents directory traversal attacks.
- **Streaming** – large files are streamed in chunks to avoid memory exhaustion.
- **Self‑upload protection** – your own uploads are not shown with a download button; you cannot download files you uploaded (this avoids confusion and duplicates).


## Testing and Examples

No automated tests are included. To manually test:

1. Run `Xshare.py`.
2. On the same machine, open `http://127.0.0.1:5000` in a browser.
3. Upload a file – you’ll see it in the queue and then in the shared files list, but you won’t see a download button for it.
4. On a phone (or another computer), open the same URL (use the IP address from the terminal). You should see the uploaded file and be able to download it.
5. From the phone’s SHAREit app, try sending a file – it should appear in the Xshare interface.


## Building an Executable

Xshare can be packaged into a standalone Windows executable with PyInstaller.

### Recommended Build (includes hidden imports & resources)

This command bundles all required hidden imports and collects necessary resources for Flask, Pillow, and pystray to work correctly:

```bash
pyinstaller --onedir --noconsole --name Xshare \
  --hidden-import flask \
  --hidden-import werkzeug \
  --hidden-import jinja2 \
  --hidden-import markupsafe \
  --hidden-import itsdangerous \
  --hidden-import click \
  --hidden-import PIL \
  --hidden-import PIL._imaging \
  --hidden-import pystray \
  --hidden-import qrcode \
  --collect-all pystray \
  --collect-all PIL \
  Xshare.py
```

This produces a `dist/Xshare/` directory containing the executable and all needed dependencies. You can run `Xshare.exe` from that folder.

### Simplified Onedir Build

```bash
pyinstaller --onedir --noconsole --name Xshare Xshare.py
```

### Onefile Build

```bash
pyinstaller --onefile --noconsole --name Xshare Xshare.py
```

**Important**: If you omit the hidden-import and collect-all flags, the executable may fail at runtime due to missing modules (especially `PIL._imaging` and `pystray` resources). The recommended build above is the most reliable.

After building, the cache directory will be created in `%APPDATA%/Xshare 2.0/cache` to keep user data separate from the executable location.


## Troubleshooting

- **Browser not opening** – ensure `webbrowser` is not blocked; you can manually open `http://<your-ip>:5000`.
- **Other devices can’t connect** – check firewall settings; allow inbound connections on the port you are using.
- **Upload fails** – if the file is very large, ensure the temporary directory has enough free space (chunks are stored in `cache/uploads`).
- **Tray icon not showing** – on some Linux systems, a system tray may not be available; the app still runs without it.
- **PyInstaller build fails** – use the recommended build command with all hidden imports; if you still see issues, ensure all dependencies are installed in your Python environment.
