"""
Streamlit Torrent & Magnet Downloader (Reliable version)
Works with pure libtorrent. Better error reporting.
"""

import streamlit as st
import os
import json
import time
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, Any

# ---------------------------------------------------------------------------
# Try to import libtorrent early so we can show a clear error
# ---------------------------------------------------------------------------
try:
    import libtorrent as lt
    LIBTORRENT_OK = True
    LIBTORRENT_ERROR = None
except ImportError as e:
    LIBTORRENT_OK = False
    LIBTORRENT_ERROR = str(e)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
DEFAULT_DOWNLOAD_DIR = BASE_DIR / "downloads"
HISTORY_DIR = BASE_DIR / "history"
HISTORY_FILE = HISTORY_DIR / "history.json"

DEFAULT_DOWNLOAD_DIR.mkdir(exist_ok=True)
HISTORY_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# History helpers
# ---------------------------------------------------------------------------
def load_history() -> list:
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_history(history: list):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def add_to_history(entry: Dict[str, Any]):
    history = load_history()
    key = entry.get("info_hash") or entry.get("magnet") or entry.get("name")
    history = [h for h in history if (h.get("info_hash") or h.get("magnet") or h.get("name")) != key]
    history.insert(0, entry)
    save_history(history[:100])


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
def init_state():
    defaults = {
        "is_downloading": False,
        "is_paused": False,
        "progress": 0.0,
        "status_text": "Ready",
        "speed_down": 0.0,
        "speed_up": 0.0,
        "num_seeds": 0,
        "num_peers": 0,
        "total_size": 0,
        "downloaded": 0,
        "name": "",
        "info_hash": "",
        "save_path": str(DEFAULT_DOWNLOAD_DIR),
        "magnet_or_file": "",
        "min_seeders": 0,
        "error": None,
        "finished": False,
        "logs": [],
        "handle": None,
        "session": None,
        "stop_flag": False,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


init_state()


def log(msg: str):
    """Add a log line that the user can see."""
    timestamp = datetime.now().strftime("%H:%M:%S")
    st.session_state.logs.append(f"[{timestamp}] {msg}")
    # Keep only last 30 lines
    st.session_state.logs = st.session_state.logs[-30:]


# ---------------------------------------------------------------------------
# Download worker (runs in background thread)
# ---------------------------------------------------------------------------
def download_worker(magnet_or_path: str, save_path: str, min_seeders: int):
    """Pure libtorrent download loop – more reliable than torrentp wrapper."""
    try:
        log("Creating libtorrent session...")
        ses = lt.session()
        ses.listen_on(6881, 6891)

        # Enable DHT + LSD for better peer finding
        ses.add_dht_router("router.bittorrent.com", 6881)
        ses.add_dht_router("router.utorrent.com", 6881)
        ses.add_dht_router("dht.transmissionbt.com", 6881)
        ses.start_dht()
        ses.start_lsd()

        st.session_state.session = ses

        params = {
            "save_path": save_path,
            "storage_mode": lt.storage_mode_t.storage_mode_sparse,
        }

        if magnet_or_path.startswith("magnet:"):
            log("Adding magnet link...")
            params["url"] = magnet_or_path
            handle = ses.add_torrent(params)
        else:
            log(f"Loading torrent file: {magnet_or_path}")
            if not os.path.isfile(magnet_or_path):
                st.session_state.error = f"Torrent file not found: {magnet_or_path}"
                st.session_state.is_downloading = False
                return
            info = lt.torrent_info(magnet_or_path)
            params["ti"] = info
            handle = ses.add_torrent(params)

        st.session_state.handle = handle
        log("Torrent added. Waiting for metadata...")

        # Wait for metadata (max ~3 minutes)
        for i in range(180):
            if st.session_state.stop_flag:
                log("Stopped by user while waiting for metadata")
                return
            if handle.has_metadata():
                break
            time.sleep(1)
            if i % 10 == 0:
                log(f"Still waiting for metadata... ({i}s)")

        if not handle.has_metadata():
            st.session_state.error = "Timeout: Could not fetch metadata. Magnet may be dead or network is blocked."
            st.session_state.is_downloading = False
            log("ERROR: Metadata timeout")
            return

        ti = handle.torrent_info()
        st.session_state.name = ti.name()
        st.session_state.total_size = ti.total_size()
        st.session_state.info_hash = str(handle.info_hash())
        log(f"Metadata received: {ti.name()} ({ti.total_size() / (1024**2):.1f} MB)")

        # Optional: wait for minimum seeders
        if min_seeders > 0:
            log(f"Waiting for at least {min_seeders} seeders...")
            while not st.session_state.stop_flag:
                s = handle.status()
                st.session_state.num_seeds = s.num_seeds
                st.session_state.num_peers = s.num_peers
                if s.num_seeds >= min_seeders:
                    log(f"Got {s.num_seeds} seeders – starting download")
                    break
                time.sleep(2)

        log("Downloading...")

        # Main download loop
        while not st.session_state.stop_flag:
            s = handle.status()

            if st.session_state.is_paused:
                if not handle.status().paused:
                    handle.pause()
                time.sleep(1)
                continue
            else:
                if handle.status().paused:
                    handle.resume()

            progress = s.progress
            st.session_state.progress = progress
            st.session_state.downloaded = s.total_done
            st.session_state.speed_down = s.download_rate / 1024  # KB/s
            st.session_state.speed_up = s.upload_rate / 1024
            st.session_state.num_seeds = s.num_seeds
            st.session_state.num_peers = s.num_peers

            st.session_state.status_text = (
                f"{progress*100:.1f}%  |  "
                f"↓ {st.session_state.speed_down:.1f} KB/s  |  "
                f"↑ {st.session_state.speed_up:.1f} KB/s  |  "
                f"Seeds: {s.num_seeds}  Peers: {s.num_peers}"
            )

            if s.is_seeding or progress >= 0.999:
                st.session_state.progress = 1.0
                st.session_state.finished = True
                st.session_state.status_text = "✅ Download complete!"
                st.session_state.is_downloading = False
                log("Download finished successfully")

                add_to_history({
                    "name": st.session_state.name,
                    "info_hash": st.session_state.info_hash,
                    "magnet": magnet_or_path if magnet_or_path.startswith("magnet:") else None,
                    "save_path": save_path,
                    "total_size": st.session_state.total_size,
                    "finished_at": datetime.now().isoformat(),
                    "status": "completed",
                })
                break

            time.sleep(1)

    except Exception as e:
        st.session_state.error = f"Error: {type(e).__name__}: {e}"
        st.session_state.is_downloading = False
        log(f"EXCEPTION: {e}")
    finally:
        st.session_state.is_downloading = False


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Torrent Downloader",
    page_icon="🧲",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title("🧲 Torrent & Magnet Downloader")
st.caption("Local hard-drive save • History • Seeders control • Resume friendly")

# Show libtorrent status immediately
if not LIBTORRENT_OK:
    st.error(
        f"**libtorrent is not installed correctly.**\n\n"
        f"Error: `{LIBTORRENT_ERROR}`\n\n"
        "**Fix for Windows:**\n"
        "1. Open PowerShell / CMD as Administrator\n"
        "2. Run: `pip uninstall libtorrent -y`\n"
        "3. Run: `pip install libtorrent`\n"
        "4. Restart the Streamlit app\n\n"
        "If it still fails, try: `pip install python-libtorrent`"
    )
    st.stop()

# Sidebar
with st.sidebar:
    st.header("Settings")
    save_path = st.text_input(
        "Download folder",
        value=st.session_state.save_path,
        help="Full path where files will be saved (example: D:\\Movies)",
    )
    st.session_state.save_path = save_path

    min_seeders = st.number_input(
        "Minimum seeders (0 = no wait)",
        min_value=0,
        max_value=100,
        value=st.session_state.min_seeders,
    )
    st.session_state.min_seeders = min_seeders

    st.divider()
    st.header("History")
    history = load_history()
    if history:
        for i, h in enumerate(history[:12]):
            name = h.get("name") or "Unknown"
            status = h.get("status", "?")
            size_mb = (h.get("total_size") or 0) / (1024 * 1024)
            st.markdown(f"**{name[:45]}**")
            st.caption(f"{status} • {size_mb:.1f} MB")
            if h.get("magnet") and st.button("Re-add", key=f"readd_{i}"):
                st.session_state.magnet_or_file = h["magnet"]
                st.rerun()
    else:
        st.info("No history yet")

# Main area
col1, col2 = st.columns([3, 1])

with col1:
    magnet = st.text_area(
        "Magnet link or path to .torrent file",
        value=st.session_state.magnet_or_file,
        height=110,
        placeholder="magnet:?xt=urn:btih:...",
    )
    st.session_state.magnet_or_file = magnet

with col2:
    st.write("")
    st.write("")
    start_btn = st.button(
        "▶ Start Download",
        type="primary",
        use_container_width=True,
        disabled=st.session_state.is_downloading,
    )
    pause_btn = st.button(
        "⏸ Pause",
        use_container_width=True,
        disabled=not st.session_state.is_downloading or st.session_state.is_paused,
    )
    resume_btn = st.button(
        "⏯ Resume",
        use_container_width=True,
        disabled=not st.session_state.is_paused,
    )
    stop_btn = st.button(
        "⏹ Stop",
        use_container_width=True,
        disabled=not st.session_state.is_downloading,
    )

# Button actions
if start_btn:
    if not magnet.strip():
        st.warning("Please paste a magnet link or torrent file path first.")
    else:
        # Make sure folder exists
        try:
            Path(save_path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            st.error(f"Cannot create download folder: {e}")
            st.stop()

        # Reset state
        st.session_state.is_downloading = True
        st.session_state.is_paused = False
        st.session_state.stop_flag = False
        st.session_state.progress = 0.0
        st.session_state.finished = False
        st.session_state.error = None
        st.session_state.name = ""
        st.session_state.info_hash = ""
        st.session_state.logs = []
        st.session_state.status_text = "Starting..."

        log(f"Starting download to: {save_path}")

        t = threading.Thread(
            target=download_worker,
            args=(magnet.strip(), save_path, min_seeders),
            daemon=True,
        )
        t.start()
        time.sleep(0.5)  # give thread a moment to start
        st.rerun()

if pause_btn:
    st.session_state.is_paused = True
    log("Paused by user")
    st.rerun()

if resume_btn:
    st.session_state.is_paused = False
    log("Resumed by user")
    st.rerun()

if stop_btn:
    st.session_state.stop_flag = True
    st.session_state.is_downloading = False
    st.session_state.is_paused = False
    st.session_state.status_text = "Stopped by user"
    log("Stopped by user")
    st.rerun()

# Status section
st.divider()
st.subheader("Status")

if st.session_state.error:
    st.error(st.session_state.error)

if st.session_state.name:
    st.write(f"**Name:** {st.session_state.name}")
if st.session_state.info_hash:
    st.code(st.session_state.info_hash, language=None)

# Progress
st.progress(st.session_state.progress, text=f"{st.session_state.progress*100:.1f}%")

# Metrics
m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Downloaded", f"{st.session_state.downloaded / (1024**2):.1f} MB")
m2.metric("Total", f"{st.session_state.total_size / (1024**2):.1f} MB")
m3.metric("↓ Speed", f"{st.session_state.speed_down:.1f} KB/s")
m4.metric("Seeds", st.session_state.num_seeds)
m5.metric("Peers", st.session_state.num_peers)

st.info(st.session_state.status_text)

if st.session_state.finished:
    st.success(f"✅ Finished! Files saved in: `{st.session_state.save_path}`")
    st.balloons()

# Live logs (very useful for debugging)
with st.expander("Live logs (click to expand)", expanded=True):
    if st.session_state.logs:
        for line in st.session_state.logs:
            st.text(line)
    else:
        st.caption("No logs yet. Click Start Download to begin.")

# Auto refresh while downloading
if st.session_state.is_downloading:
    time.sleep(1.2)
    st.rerun()

st.divider()
st.caption(
    "Keep this browser tab and the terminal running while downloading. "
    "Closing the terminal stops the download."
)
