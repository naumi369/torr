"""
Streamlit Torrent & Magnet Downloader
- Local hard-drive save
- Magnet + .torrent support
- Live progress, seeders, peers, speed
- Minimum seeder option
- History + basic resume
"""

import streamlit as st
import os
import json
import time
import asyncio
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any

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
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)


def add_to_history(entry: Dict[str, Any]):
    history = load_history()
    # Avoid exact duplicates by info_hash or magnet
    key = entry.get("info_hash") or entry.get("magnet") or entry.get("name")
    history = [h for h in history if (h.get("info_hash") or h.get("magnet") or h.get("name")) != key]
    history.insert(0, entry)
    # Keep last 100
    save_history(history[:100])


# ---------------------------------------------------------------------------
# Session state initialization
# ---------------------------------------------------------------------------
def init_state():
    defaults = {
        "downloader": None,
        "is_downloading": False,
        "is_paused": False,
        "progress": 0.0,
        "status_text": "",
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
        "thread": None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


init_state()

# ---------------------------------------------------------------------------
# Core download logic (runs in background thread)
# ---------------------------------------------------------------------------
def run_download(magnet_or_path: str, save_path: str, min_seeders: int = 0):
    """Background worker that uses torrentp + libtorrent status polling."""
    try:
        from torrentp import TorrentDownloader
        import libtorrent as lt

        st.session_state.error = None
        st.session_state.finished = False
        st.session_state.is_downloading = True
        st.session_state.is_paused = False
        st.session_state.progress = 0.0
        st.session_state.status_text = "Initializing session..."

        # Create downloader
        td = TorrentDownloader(magnet_or_path, save_path, low_memory=False)
        st.session_state.downloader = td

        # Start the async download in a new event loop (thread-safe)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _start():
            # Start without speed limits
            await td.start_download(download_speed=0, upload_speed=0)

        # We run start_download in background and poll status
        def start_and_monitor():
            try:
                # torrentp starts the session; we poll the underlying handle
                future = asyncio.run_coroutine_threadsafe(_start(), loop)

                # Give it a moment to create the handle
                time.sleep(2)

                handle = None
                # Try to get the handle from torrentp internals (best-effort)
                if hasattr(td, "handle"):
                    handle = td.handle
                elif hasattr(td, "_handle"):
                    handle = td._handle
                elif hasattr(td, "session") and td.session:
                    torrents = list(td.session.get_torrents())
                    if torrents:
                        handle = torrents[0]

                # Fallback: create our own session if needed
                if handle is None:
                    ses = lt.session()
                    ses.listen_on(6881, 6891)
                    params = {
                        "save_path": save_path,
                        "storage_mode": lt.storage_mode_t.storage_mode_sparse,
                    }
                    if magnet_or_path.startswith("magnet:"):
                        params["url"] = magnet_or_path
                    else:
                        info = lt.torrent_info(magnet_or_path)
                        params["ti"] = info
                    handle = ses.add_torrent(params)
                    st.session_state._lt_session = ses  # keep alive

                st.session_state.status_text = "Fetching metadata / connecting..."

                # Wait for metadata
                for _ in range(120):  # ~2 min timeout for metadata
                    if not st.session_state.is_downloading:
                        break
                    if handle.has_metadata():
                        break
                    time.sleep(1)

                if not handle.has_metadata():
                    st.session_state.error = "Timeout waiting for metadata. Check the magnet / torrent and your network."
                    st.session_state.is_downloading = False
                    return

                ti = handle.get_torrent_info()
                st.session_state.name = ti.name()
                st.session_state.total_size = ti.total_size()
                st.session_state.info_hash = str(handle.info_hash())

                # Optional: wait for minimum seeders
                if min_seeders > 0:
                    st.session_state.status_text = f"Waiting for at least {min_seeders} seeders..."
                    while st.session_state.is_downloading:
                        s = handle.status()
                        if s.num_seeds >= min_seeders:
                            break
                        st.session_state.num_seeds = s.num_seeds
                        st.session_state.num_peers = s.num_peers
                        time.sleep(2)

                st.session_state.status_text = "Downloading..."

                # Main progress loop
                while st.session_state.is_downloading:
                    if st.session_state.is_paused:
                        handle.pause()
                        time.sleep(1)
                        continue
                    else:
                        handle.resume()

                    s = handle.status()
                    progress = s.progress  # 0.0 – 1.0
                    st.session_state.progress = progress
                    st.session_state.downloaded = s.total_done
                    st.session_state.speed_down = s.download_rate / 1024  # KB/s
                    st.session_state.speed_up = s.upload_rate / 1024
                    st.session_state.num_seeds = s.num_seeds
                    st.session_state.num_peers = s.num_peers
                    st.session_state.status_text = (
                        f"{progress*100:.1f}% | "
                        f"↓ {st.session_state.speed_down:.1f} KB/s | "
                        f"↑ {st.session_state.speed_up:.1f} KB/s | "
                        f"Seeds: {s.num_seeds} | Peers: {s.num_peers}"
                    )

                    if s.is_seeding or progress >= 0.999:
                        st.session_state.progress = 1.0
                        st.session_state.finished = True
                        st.session_state.status_text = "✅ Download complete!"
                        st.session_state.is_downloading = False

                        # Save to history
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
                st.session_state.error = str(e)
                st.session_state.is_downloading = False
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        # Run monitor in this thread
        start_and_monitor()

    except Exception as e:
        st.session_state.error = f"Failed to start: {e}"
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

# Sidebar – settings & history
with st.sidebar:
    st.header("Settings")
    save_path = st.text_input(
        "Download folder",
        value=st.session_state.save_path,
        help="Full path where files will be saved",
    )
    st.session_state.save_path = save_path

    min_seeders = st.number_input(
        "Minimum seeders (0 = no wait)",
        min_value=0,
        max_value=100,
        value=st.session_state.min_seeders,
        help="Wait until at least this many seeders are available before starting the main download",
    )
    st.session_state.min_seeders = min_seeders

    st.divider()
    st.header("History")
    history = load_history()
    if history:
        for i, h in enumerate(history[:15]):
            name = h.get("name") or "Unknown"
            status = h.get("status", "unknown")
            size_mb = (h.get("total_size") or 0) / (1024 * 1024)
            st.markdown(f"**{name[:40]}**")
            st.caption(f"{status} • {size_mb:.1f} MB")
            if h.get("magnet") and st.button(f"Re-add #{i+1}", key=f"readd_{i}"):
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
        height=100,
        placeholder="magnet:?xt=urn:btih:...   or   /path/to/file.torrent",
    )
    st.session_state.magnet_or_file = magnet

with col2:
    st.write("")  # spacing
    st.write("")
    start_btn = st.button("▶ Start Download", type="primary", use_container_width=True, disabled=st.session_state.is_downloading)
    pause_btn = st.button("⏸ Pause", use_container_width=True, disabled=not st.session_state.is_downloading or st.session_state.is_paused)
    resume_btn = st.button("⏯ Resume", use_container_width=True, disabled=not st.session_state.is_paused)
    stop_btn = st.button("⏹ Stop", use_container_width=True, disabled=not st.session_state.is_downloading)

# Handle buttons
if start_btn and magnet.strip():
    # Validate path
    Path(save_path).mkdir(parents=True, exist_ok=True)

    # Start background thread
    t = threading.Thread(
        target=run_download,
        args=(magnet.strip(), save_path, min_seeders),
        daemon=True,
    )
    st.session_state.thread = t
    t.start()
    st.rerun()

if pause_btn:
    st.session_state.is_paused = True
    st.rerun()

if resume_btn:
    st.session_state.is_paused = False
    st.rerun()

if stop_btn:
    st.session_state.is_downloading = False
    st.session_state.is_paused = False
    st.session_state.status_text = "Stopped by user"
    # Try to stop torrentp if available
    if st.session_state.downloader:
        try:
            st.session_state.downloader.stop_download()
        except Exception:
            pass
    st.rerun()

# Status panel
st.divider()
st.subheader("Status")

if st.session_state.error:
    st.error(st.session_state.error)

if st.session_state.name:
    st.write(f"**Name:** {st.session_state.name}")
if st.session_state.info_hash:
    st.write(f"**Info hash:** `{st.session_state.info_hash}`")

# Progress bar
progress_val = st.session_state.progress
st.progress(progress_val, text=f"{progress_val*100:.1f}%")

# Metrics
m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Downloaded", f"{st.session_state.downloaded / (1024**2):.1f} MB")
m2.metric("Total", f"{st.session_state.total_size / (1024**2):.1f} MB")
m3.metric("↓ Speed", f"{st.session_state.speed_down:.1f} KB/s")
m4.metric("Seeds", st.session_state.num_seeds)
m5.metric("Peers", st.session_state.num_peers)

st.info(st.session_state.status_text or "Ready")

if st.session_state.finished:
    st.success(f"✅ Finished! Files are in: `{st.session_state.save_path}`")
    st.balloons()

# Auto-refresh while downloading
if st.session_state.is_downloading:
    time.sleep(1.5)
    st.rerun()

# Footer
st.divider()
st.caption(
    "This app runs the torrent client inside the Streamlit process. "
    "Keep the terminal / process alive for long downloads. "
    "For always-on / cloud use, prefer a dedicated client (qBittorrent WebUI) on a VPS or seedbox."
)
