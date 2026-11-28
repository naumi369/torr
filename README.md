# Streamlit Torrent & Magnet Downloader

A clean, GitHub-ready Streamlit app for downloading torrents and magnet links with:

- Local hard-drive save (any folder you choose)
- Real-time progress, speed, peers & seeders
- Manual minimum seeder count option
- Download history + resume support (continue next day)
- Pause / Resume / Stop controls
- Simple, modern UI

> **Legal disclaimer**: Only use this tool for content you have the legal right to download.

## Features

| Feature | Status |
|---------|--------|
| Magnet links | ✅ |
| .torrent files | ✅ |
| Custom download directory | ✅ |
| Live progress + speed | ✅ |
| Seeders / Peers count | ✅ |
| Minimum seeders filter | ✅ |
| History + resume | ✅ |
| Pause / Resume / Stop | ✅ |
| Cloud / always-on | ⚠️ Limited (see below) |

## Requirements

- Python 3.9+
- System packages for `libtorrent` (see installation)

### Platform notes for libtorrent

**Ubuntu / Debian**
```bash
sudo apt update
sudo apt install python3-libtorrent libtorrent-rasterbar-dev
```

**Fedora**
```bash
sudo dnf install rb_libtorrent-python3
```

**macOS**
```bash
brew install libtorrent-rasterbar
```

**Windows**
- Install Microsoft Visual C++ Redistributable
- `pip install libtorrent` usually works, or use the pre-built wheels

## Quick Start (Local)

```bash
# 1. Clone or download this repo
git clone <your-repo-url>
cd torrent-streamlit

# 2. Create virtual environment (recommended)
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Run the app
streamlit run app.py
```

The app opens at `http://localhost:8501`.

## How to use

1. Paste a **magnet link** or upload a **.torrent** file.
2. Choose (or type) the **download folder**.
3. Optionally set a **minimum number of seeders**.
4. Click **Start Download**.
5. Watch live progress, speed, seeders and peers.
6. Use **Pause / Resume / Stop**.
7. History is automatically saved so you can continue the next day.

## History & Resume

- Every download is recorded in `history/history.json`.
- Resume data is stored so incomplete downloads can be continued.
- Just re-add the same magnet / torrent or select it from history.

## Cloud / Run without keeping your PC on

Streamlit Cloud / free hosting is **not suitable** for real torrent downloading (ephemeral instances, no persistent storage, firewalls, process timeouts).

### Better options

1. **Cheap VPS** (Hetzner, Contabo, Oracle free tier, etc.)
   - Install Docker + this app, or better: install **qBittorrent** and use its WebUI.
2. **Seedbox** services (many come with WebUI + high bandwidth).
3. **Home always-on machine** (old PC / Raspberry Pi / mini PC) running this app or qBittorrent + rclone to sync finished files to Google Drive / Dropbox / OneDrive.

### Optional: sync finished files to cloud

After a download finishes you can use `rclone` to push the folder to any cloud drive:

```bash
rclone copy ./downloads remote:Torrents --progress
```

## Project structure

```
torrent-streamlit/
├── app.py              # Main Streamlit application
├── requirements.txt
├── README.md
├── .gitignore
├── downloads/          # Default download location (ignored by git)
└── history/            # Download history & resume data
```

## Limitations

- Long-running downloads work best when the Streamlit process stays alive.
- Closing the browser tab does **not** stop the download (the Python process continues).
- For production / always-on use, prefer a dedicated torrent client (qBittorrent, Transmission, Deluge) with WebUI.

## Contributing

PRs and issues are welcome. Keep the code simple and focused on local reliability.

## License

MIT
