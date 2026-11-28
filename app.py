"""
Streamlit Torrent & Magnet Downloader
Modern UI + Folder Browse button + pure libtorrent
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
# libtorrent import
# ---------------------------------------------------------------------------
try:
    import libtorrent as lt
    LIBTORRENT_OK = True
    LIBTORRENT_ERROR = None
except ImportError as e:
    LIBTORRENT_OK = False
    LIBTORRENT_ERROR = str(e)

# ---------------------------------------------------------------------------
# Paths & History
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
DEFAULT_DOWNLOAD_DIR = BASE_DIR / "downloads"
HISTORY_DIR = BASE_DIR / "history"
HISTORY_FILE = HISTORY_DIR / "history.json"

DEFAULT_DOWNLOAD_DIR.mkdir(exist_ok=True)
HISTORY_DIR.mkdir(exist_ok=True)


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
    save_history(history[:80])


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
def init_state():
    defaults = {
        "is_downloading": False,
        "is_paused": False,
        "progress": 0.0,
        "status_text": "Ready to download",
        "speed_down": 0.0,
        "speed_up": 0.0,
        "num_seeds": 0,
        "num_peers": 0,
        "total_size": 0,
        "downloaded": 0,
        "name": "",
        "info_hash": "",
        "save_path": str(DEFAULT_DOWNLOAD_DIR.resolve()),
        "magnet_or_file": "",
        "min_seeders": 0,
        "error": None,
        "finished": False,
        "logs": [],
        "handle": None,
        "session": None,
        "stop_flag": False,
        "eta": "—",
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


init_state()


def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    st.session_state.logs.append(f"[{ts}] {msg}")
    st.session_state.logs = st.session_state.logs[-40:]


def format_size(nbytes: float) -> str:
    if nbytes < 1024:
        return f"{nbytes:.0f} B"
    elif nbytes < 1024 ** 2:
        return f"{nbytes / 1024:.1f} KB"
    elif nbytes < 1024 ** 3:
        return f"{nbytes / (1024 ** 2):.1f} MB"
    else:
        return f"{nbytes / (1024 ** 3):.2f} GB"


def format_speed(kb_s: float) -> str:
    if kb_s < 1024:
        return f"{kb_s:.1f} KB/s"
    return f"{kb_s / 1024:.2f} MB/s"


# ---------------------------------------------------------------------------
# Folder browser (works on local desktop)
# ---------------------------------------------------------------------------
def browse_folder():
    """Open native folder picker. Returns selected path or None."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        folder = filedialog.askdirectory(title="Select download folder")
        root.destroy()
        return folder if folder else None
    except Exception as e:
        st.session_state.error = f"Folder browser failed: {e}"
        return None


# ---------------------------------------------------------------------------
# Download worker
# ---------------------------------------------------------------------------
def download_worker(magnet_or_path: str, save_path: str, min_seeders: int):
    try:
        log("Starting libtorrent session...")
        ses = lt.session()
        ses.listen_on(6881, 6891)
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
            log(f"Loading .torrent file: {magnet_or_path}")
            if not os.path.isfile(magnet_or_path):
                st.session_state.error = f"File not found: {magnet_or_path}"
                st.session_state.is_downloading = False
                return
            info = lt.torrent_info(magnet_or_path)
            params["ti"] = info
            handle = ses.add_torrent(params)

        st.session_state.handle = handle
        log("Torrent added → waiting for metadata...")

        for i in range(180):
            if st.session_state.stop_flag:
                log("Stopped while waiting for metadata")
                return
            if handle.has_metadata():
                break
            time.sleep(1)
            if i % 15 == 0 and i > 0:
                log(f"Still fetching metadata... {i}s")

        if not handle.has_metadata():
            st.session_state.error = "Timeout waiting for metadata. The magnet may be dead or network is blocked."
            st.session_state.is_downloading = False
            log("ERROR: Metadata timeout")
            return

        ti = handle.torrent_info()
        st.session_state.name = ti.name()
        st.session_state.total_size = ti.total_size()
        st.session_state.info_hash = str(handle.info_hash())
        log(f"Metadata OK → {ti.name()} ({format_size(ti.total_size())})")

        if min_seeders > 0:
            log(f"Waiting for ≥ {min_seeders} seeders...")
            while not st.session_state.stop_flag:
                s = handle.status()
                st.session_state.num_seeds = s.num_seeds
                st.session_state.num_peers = s.num_peers
                if s.num_seeds >= min_seeders:
                    log(f"Got {s.num_seeds} seeders – downloading")
                    break
                time.sleep(2)

        log("Download in progress...")

        while not st.session_state.stop_flag:
            s = handle.status()

            if st.session_state.is_paused:
                if not s.paused:
                    handle.pause()
                time.sleep(1)
                continue
            else:
                if s.paused:
                    handle.resume()

            progress = s.progress
            st.session_state.progress = progress
            st.session_state.downloaded = s.total_done
            st.session_state.speed_down = s.download_rate / 1024
            st.session_state.speed_up = s.upload_rate / 1024
            st.session_state.num_seeds = s.num_seeds
            st.session_state.num_peers = s.num_peers

            # Simple ETA
            remaining = st.session_state.total_size - st.session_state.downloaded
            if st.session_state.speed_down > 1:
                seconds = remaining / (st.session_state.speed_down * 1024)
                if seconds < 60:
                    st.session_state.eta = f"{int(seconds)}s"
                elif seconds < 3600:
                    st.session_state.eta = f"{int(seconds // 60)}m {int(seconds % 60)}s"
                else:
                    st.session_state.eta = f"{int(seconds // 3600)}h {int((seconds % 3600) // 60)}m"
            else:
                st.session_state.eta = "—"

            st.session_state.status_text = (
                f"{progress * 100:.1f}%  ·  "
                f"↓ {format_speed(st.session_state.speed_down)}  ·  "
                f"Seeds {s.num_seeds}  ·  Peers {s.num_peers}"
            )

            if s.is_seeding or progress >= 0.999:
                st.session_state.progress = 1.0
                st.session_state.finished = True
                st.session_state.status_text = "Download complete"
                st.session_state.is_downloading = False
                log("Finished successfully")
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
        st.session_state.error = f"{type(e).__name__}: {e}"
        st.session_state.is_downloading = False
        log(f"EXCEPTION → {e}")
    finally:
        st.session_state.is_downloading = False


# ---------------------------------------------------------------------------
# Page config & custom CSS
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Torrent Downloader",
    page_icon="🧲",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
    .block-container { padding-top: 1.5rem; padding-bottom: 2rem; }
    div[data-testid="stMetric"] {
        background: rgba(255,255,255,0.04);
        border: 1px solid rgba(255,255,255,0.08);
        border-radius: 12px;
        padding: 12px 16px;
    }
    .stProgress > div > div > div > div {
        background: linear-gradient(90deg, #ff4b4b, #ff6b6b);
    }
</style>
""", unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
st.markdown("## 🧲 Torrent & Magnet Downloader")
st.caption("Local save · Live progress · History · Seeders control")

# ---------------------------------------------------------------------------
# libtorrent check
# ---------------------------------------------------------------------------
if not LIBTORRENT_OK:
    st.error(
        f"**libtorrent is missing or broken**\n\n"
        f"`{LIBTORRENT_ERROR}`\n\n"
        "Fix (Windows):\n"
        "```\npip uninstall libtorrent -y\npip install libtorrent\n```\n"
        "Then restart the app."
    )
    st.stop()

# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### 📁 Download Location")

    path_col, btn_col = st.columns([4, 1])
    with path_col:
        save_path = st.text_input(
            "Folder path",
            value=st.session_state.save_path,
            label_visibility="collapsed",
            placeholder="Select or type a folder path",
        )
    with btn_col:
        st.write("")
        if st.button("📂", help="Browse for folder", use_container_width=True):
            selected = browse_folder()
            if selected:
                st.session_state.save_path = selected
                st.rerun()

    st.session_state.save_path = save_path

    st.markdown("---")
    st.markdown("### ⚙️ Options")
    min_seeders = st.number_input(
        "Minimum seeders",
        min_value=0,
        max_value=200,
        value=st.session_state.min_seeders,
        help="Wait until this many seeders are available (0 = start immediately)",
    )
    st.session_state.min_seeders = min_seeders

    st.markdown("---")
    st.markdown("### 🕘 Recent Downloads")
    history = load_history()
    if not history:
        st.caption("No history yet")
    else:
        for i, h in enumerate(history[:10]):
            name = h.get("name") or "Unknown"
            size = format_size(h.get("total_size") or 0)
            st.markdown(f"**{name[:38]}**")
            st.caption(f"{h.get('status', '?')} · {size}")
            if h.get("magnet"):
                if st.button("Re-add", key=f"hist_{i}", use_container_width=True):
                    st.session_state.magnet_or_file = h["magnet"]
                    st.rerun()

# ---------------------------------------------------------------------------
# Main content
# ---------------------------------------------------------------------------
with st.container():
    st.markdown("#### Add Torrent")
    magnet = st.text_area(
        "Magnet link or path to .torrent file",
        value=st.session_state.magnet_or_file,
        height=100,
        placeholder="magnet:?xt=urn:btih:............",
        label_visibility="collapsed",
    )
    st.session_state.magnet_or_file = magnet

    b1, b2, b3, b4, spacer = st.columns([1.4, 1, 1, 1, 3])
    with b1:
        start_btn = st.button(
            "▶  Start",
            type="primary",
            use_container_width=True,
            disabled=st.session_state.is_downloading,
        )
    with b2:
        pause_btn = st.button(
            "⏸ Pause",
            use_container_width=True,
            disabled=not st.session_state.is_downloading or st.session_state.is_paused,
        )
    with b3:
        resume_btn = st.button(
            "⏯ Resume",
            use_container_width=True,
            disabled=not st.session_state.is_paused,
        )
    with b4:
        stop_btn = st.button(
            "⏹ Stop",
            use_container_width=True,
            disabled=not st.session_state.is_downloading,
        )

# ---------------------------------------------------------------------------
# Button logic
# ---------------------------------------------------------------------------
if start_btn:
    if not magnet.strip():
        st.warning("Paste a magnet link or .torrent path first.")
    else:
        try:
            Path(save_path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            st.error(f"Cannot create folder: {e}")
            st.stop()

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
        st.session_state.eta = "—"

        log(f"Target folder → {save_path}")
        t = threading.Thread(
            target=download_worker,
            args=(magnet.strip(), save_path, min_seeders),
            daemon=True,
        )
        t.start()
        time.sleep(0.4)
        st.rerun()

if pause_btn:
    st.session_state.is_paused = True
    log("Paused")
    st.rerun()

if resume_btn:
    st.session_state.is_paused = False
    log("Resumed")
    st.rerun()

if stop_btn:
    st.session_state.stop_flag = True
    st.session_state.is_downloading = False
    st.session_state.is_paused = False
    st.session_state.status_text = "Stopped"
    log("Stopped by user")
    st.rerun()

# ---------------------------------------------------------------------------
# Status section
# ---------------------------------------------------------------------------
st.markdown("---")
st.markdown("#### Status")

if st.session_state.error:
    st.error(st.session_state.error)

if st.session_state.name:
    st.markdown(f"**{st.session_state.name}**")
if st.session_state.info_hash:
    st.code(st.session_state.info_hash, language=None)

progress_pct = st.session_state.progress
st.progress(progress_pct, text=f"{progress_pct * 100:.1f}% complete")

c1, c2, c3, c4, c5, c6 = st.columns(6)
c1.metric("Downloaded", format_size(st.session_state.downloaded))
c2.metric("Total Size", format_size(st.session_state.total_size))
c3.metric("↓ Speed", format_speed(st.session_state.speed_down))
c4.metric("↑ Speed", format_speed(st.session_state.speed_up))
c5.metric("Seeds", st.session_state.num_seeds)
c6.metric("ETA", st.session_state.eta)

if st.session_state.is_paused:
    st.warning("⏸ Paused")
elif st.session_state.finished:
    st.success(f"✅ Finished — files saved to `{st.session_state.save_path}`")
    st.balloons()
else:
    st.info(st.session_state.status_text)

with st.expander("Live activity log", expanded=st.session_state.is_downloading or bool(st.session_state.logs)):
    if st.session_state.logs:
        log_text = "\n".join(st.session_state.logs)
        st.code(log_text, language=None)
    else:
        st.caption("Logs will appear here when a download starts.")

if st.session_state.is_downloading:
    time.sleep(1.1)
    st.rerun()

st.markdown("---")
st.caption("Keep this window and the terminal open while downloading. Closing the terminal stops the process.")
