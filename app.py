"""
Streamlit Torrent & Magnet Downloader  (v2)

Requirements:  pip install "streamlit>=1.37" "libtorrent>=2.0"
Run:           streamlit run app.py

What changed vs v1 (short version):
  * No more st.session_state access from background threads (that was the root cause of
    flaky/frozen progress). A single TorrentManager lives in @st.cache_resource, owns one
    libtorrent session, and a small monitor thread that never touches Streamlit.
  * Multiple torrents at once, per-torrent pause/resume/remove (optionally delete files).
  * Live UI via st.fragment(run_every=...) instead of sleep + st.rerun() (no full-page flicker).
  * Modern libtorrent 2.x API (with fallbacks for 1.2): settings pack, parse_magnet_uri,
    torrent flags, info_hashes.
  * "Minimum seeders" now really gates the download (v1 only delayed the status display).
  * Speed limits, sequential mode, disk-space warning, .torrent upload, multi-line magnet paste,
    queue persistence across restarts, safer history writes, folder picker in a subprocess.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import streamlit as st

st.set_page_config(
    page_title="Torrent Downloader",
    page_icon="🧲",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ---------------------------------------------------------------------------
# libtorrent import
# ---------------------------------------------------------------------------
try:
    import libtorrent as lt

    LIBTORRENT_OK = True
    LIBTORRENT_ERROR = None
except ImportError as e:  # pragma: no cover
    lt = None
    LIBTORRENT_OK = False
    LIBTORRENT_ERROR = str(e)

# ---------------------------------------------------------------------------
# Paths, constants, history
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
DEFAULT_DOWNLOAD_DIR = BASE_DIR / "downloads"
DATA_DIR = BASE_DIR / "history"
TORRENT_DIR = DATA_DIR / "torrents"          # uploaded .torrent files are kept here
HISTORY_FILE = DATA_DIR / "history.json"
QUEUE_FILE = DATA_DIR / "queue.json"         # unfinished torrents, restored on restart

for _d in (DEFAULT_DOWNLOAD_DIR, DATA_DIR, TORRENT_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HISTORY_LIMIT = 80
MONITOR_INTERVAL = 2.0          # seconds between monitor ticks
METADATA_WARN_SECS = 120        # warn if a magnet still has no metadata after this long
SEED_WAIT_TIMEOUT = 600         # give up waiting for min seeders after this long, start anyway

_FILE_LOCK = threading.Lock()


def _read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    """Atomic write so a crash mid-write can't corrupt the file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def load_history() -> list:
    with _FILE_LOCK:
        return _read_json(HISTORY_FILE, [])


def add_to_history(entry: Dict[str, Any]) -> None:
    with _FILE_LOCK:
        history = _read_json(HISTORY_FILE, [])
        key = entry.get("info_hash") or entry.get("source") or entry.get("name")
        history = [
            h for h in history
            if (h.get("info_hash") or h.get("source") or h.get("magnet") or h.get("name")) != key
        ]
        history.insert(0, entry)
        _write_json(HISTORY_FILE, history[:HISTORY_LIMIT])


def clear_history() -> None:
    with _FILE_LOCK:
        _write_json(HISTORY_FILE, [])


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def format_size(nbytes: float) -> str:
    if nbytes < 1024:
        return f"{nbytes:.0f} B"
    if nbytes < 1024 ** 2:
        return f"{nbytes / 1024:.1f} KB"
    if nbytes < 1024 ** 3:
        return f"{nbytes / 1024 ** 2:.1f} MB"
    return f"{nbytes / 1024 ** 3:.2f} GB"


def format_speed(bytes_per_s: float) -> str:
    return f"{format_size(bytes_per_s)}/s"


def format_eta(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"


# ---------------------------------------------------------------------------
# libtorrent compatibility helpers (2.x preferred, 1.2 tolerated)
# ---------------------------------------------------------------------------
def _hash_of(handle) -> str:
    try:
        return str(handle.info_hashes().get_best())
    except AttributeError:
        return str(handle.info_hash())


def _state_name(status) -> str:
    return str(status.state).split(".")[-1]


def _is_user_paused(handle) -> bool:
    f = handle.flags()
    return bool(f & lt.torrent_flags.paused) and not bool(f & lt.torrent_flags.auto_managed)


def _is_queued(handle) -> bool:
    f = handle.flags()
    return bool(f & lt.torrent_flags.paused) and bool(f & lt.torrent_flags.auto_managed)


def _error_text(status) -> str:
    try:
        if status.errc.value():
            return status.errc.message()
    except AttributeError:
        return getattr(status, "error", "") or ""
    return ""


STATE_LABELS = {
    "checking_files": "Checking files",
    "checking_resume_data": "Checking files",
    "downloading_metadata": "Fetching metadata",
    "downloading": "Downloading",
    "finished": "Finished",
    "seeding": "Seeding",
    "allocating": "Allocating",
}


# ---------------------------------------------------------------------------
# Torrent manager (single instance, shared by all browser sessions)
# ---------------------------------------------------------------------------
class TorrentManager:
    """Owns the libtorrent session. Never touches Streamlit state."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.items: Dict[str, Dict[str, Any]] = {}
        self.logs: deque = deque(maxlen=200)
        self.toasts: deque = deque()
        self.stop_on_finish = True
        self._limits = (None, None)
        self.session = self._make_session()
        self._restore_queue()
        threading.Thread(target=self._monitor, daemon=True, name="torrent-monitor").start()

    # -- session ----------------------------------------------------------
    def _make_session(self):
        self.log("Starting libtorrent session…")
        settings = {
            "user_agent": "StreamlitTorrent/2.0",
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            "dht_bootstrap_nodes": (
                "router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881"
            ),
        }
        try:
            return lt.session(settings)
        except Exception as e:  # very old builds
            self.log(f"Settings-pack session failed ({e}); using legacy setup")
            ses = lt.session()
            ses.listen_on(6881, 6891)
            ses.start_dht()
            ses.start_lsd()
            return ses

    def set_limits(self, down_kb: int, up_kb: int) -> None:
        if (down_kb, up_kb) == self._limits:
            return
        self._limits = (down_kb, up_kb)
        self.session.apply_settings({
            "download_rate_limit": int(down_kb) * 1024,   # 0 = unlimited
            "upload_rate_limit": int(up_kb) * 1024,
        })

    # -- logging ----------------------------------------------------------
    def log(self, msg: str) -> None:
        with self.lock:
            self.logs.append(f"[{datetime.now():%H:%M:%S}] {msg}")

    def pop_toasts(self) -> List[str]:
        with self.lock:
            out = list(self.toasts)
            self.toasts.clear()
            return out

    # -- adding / removing ------------------------------------------------
    def add(
        self,
        source: str,
        save_path: str,
        min_seeders: int = 0,
        sequential: bool = False,
        paused: bool = False,
        persist: bool = True,
    ) -> str:
        source = source.strip().strip('"').strip("'")
        if source.lower().startswith("magnet:"):
            if "xt=urn:bt" not in source.lower():
                raise ValueError("Magnet link is missing the xt=urn:btih:… part.")
            params = lt.parse_magnet_uri(source)
        else:
            p = Path(source).expanduser()
            if not p.is_file() or p.suffix.lower() != ".torrent":
                raise ValueError(f"Not a magnet link or .torrent file: {source[:80]}")
            params = lt.add_torrent_params()
            params.ti = lt.torrent_info(str(p))
            source = str(p.resolve())

        save = Path(save_path).expanduser()
        save.mkdir(parents=True, exist_ok=True)
        if not os.access(save, os.W_OK):
            raise PermissionError(f"Folder is not writable: {save}")

        params.save_path = str(save)
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        if sequential:
            params.flags |= lt.torrent_flags.sequential_download

        try:
            handle = self.session.add_torrent(params)
        except RuntimeError as e:
            if "duplicate" in str(e).lower():
                raise ValueError("That torrent is already in the list.") from e
            raise

        hid = _hash_of(handle)
        with self.lock:
            if hid in self.items:
                raise ValueError("That torrent is already in the list.")
            status = handle.status()
            self.items[hid] = dict(
                id=hid, handle=handle, source=source, save_path=str(save),
                min_seeders=int(min_seeders), sequential=bool(sequential),
                added_at=datetime.now().isoformat(timespec="seconds"), added_ts=time.time(),
                name=status.name or hid, total_size=0, num_files=0, meta_done=False,
                waiting_seeds=False, wait_started=0.0, finished_at=None, warning=None,
            )
        if paused:
            self.pause(hid, save=False)
        self.log(f"Added → {status.name or hid}")
        if persist:
            self._save_queue()
        return hid

    def remove(self, hid: str, delete_files: bool = False) -> None:
        with self.lock:
            it = self.items.pop(hid, None)
        if not it:
            return
        option = 0
        if delete_files:
            option = getattr(lt.session, "delete_files", None) or lt.options_t.delete_files
        try:
            self.session.remove_torrent(it["handle"], option)
        except Exception as e:
            self.log(f"Remove failed: {e}")
        self.log(f"Removed → {it['name']}" + (" (files deleted)" if delete_files else ""))
        self._save_queue()

    # -- pause / resume ---------------------------------------------------
    def pause(self, hid: str, save: bool = True) -> None:
        it = self.items.get(hid)
        if it and it["handle"].is_valid():
            it["handle"].unset_flags(lt.torrent_flags.auto_managed)
            it["handle"].pause()
            if save:
                self._save_queue()

    def resume(self, hid: str) -> None:
        it = self.items.get(hid)
        if it and it["handle"].is_valid():
            it["handle"].set_flags(lt.torrent_flags.auto_managed)
            it["handle"].resume()
            self._save_queue()

    def pause_all(self) -> None:
        for hid in list(self.items):
            self.pause(hid, save=False)
        self._save_queue()

    def resume_all(self) -> None:
        for hid in list(self.items):
            self.resume(hid)

    def clear_finished(self) -> None:
        for hid, it in list(self.items.items()):
            if it["finished_at"]:
                self.remove(hid)

    # -- persistence ------------------------------------------------------
    def _save_queue(self) -> None:
        with self.lock:
            data = [
                dict(
                    source=it["source"], save_path=it["save_path"], min_seeders=it["min_seeders"],
                    sequential=it["sequential"], added_at=it["added_at"],
                    paused=_is_user_paused(it["handle"]) if it["handle"].is_valid() else False,
                )
                for it in self.items.values() if not it["finished_at"]
            ]
        with _FILE_LOCK:
            _write_json(QUEUE_FILE, data)

    def _restore_queue(self) -> None:
        with _FILE_LOCK:
            queue = _read_json(QUEUE_FILE, [])
        for q in queue:
            try:
                self.add(
                    q["source"], q["save_path"], q.get("min_seeders", 0),
                    q.get("sequential", False), paused=q.get("paused", False), persist=False,
                )
            except Exception as e:
                self.log(f"Could not restore a queued torrent: {e}")
        if queue:
            self.log(f"Restored {len(self.items)} torrent(s) from the previous run")

    # -- monitor thread ---------------------------------------------------
    def _monitor(self) -> None:
        while True:
            try:
                self._tick()
            except Exception as e:
                self.log(f"Monitor error: {type(e).__name__}: {e}")
            time.sleep(MONITOR_INTERVAL)

    def _tick(self) -> None:
        now = time.time()
        dirty = False
        with self.lock:
            items = list(self.items.values())

        for it in items:
            h = it["handle"]
            if not h.is_valid():
                continue
            s = h.status()

            # Metadata arrived -----------------------------------------
            if s.has_metadata and not it["meta_done"]:
                ti = h.torrent_info()
                it.update(meta_done=True, name=ti.name(), total_size=ti.total_size(),
                          num_files=ti.num_files(), warning=None)
                self.log(f"Metadata OK → {ti.name()} ({format_size(ti.total_size())})")
                try:
                    if shutil.disk_usage(it["save_path"]).free < ti.total_size():
                        it["warning"] = (
                            f"Free space in the target folder is below the torrent size "
                            f"({format_size(ti.total_size())})."
                        )
                except OSError:
                    pass
                if it["min_seeders"] > 0 and not _is_user_paused(h):
                    h.prioritize_files([0] * it["num_files"])     # hold downloading
                    it.update(waiting_seeds=True, wait_started=now)
                    self.log(f"Waiting for ≥ {it['min_seeders']} seeders…")
                dirty = True
            elif not it["meta_done"] and not it["warning"] and now - it["added_ts"] > METADATA_WARN_SECS:
                it["warning"] = ("No metadata yet. The magnet may be dead, or the network may be "
                                 "blocking BitTorrent (DHT/UDP).")

            # Seeder gate ----------------------------------------------
            if it["waiting_seeds"]:
                # Idle (priority-0) connections to other seeds get dropped, so also look at the
                # swarm-wide counts reported by trackers/DHT.
                swarm = max(s.num_seeds, s.list_seeds, s.num_complete, 0)
                timed_out = now - it["wait_started"] > SEED_WAIT_TIMEOUT
                if swarm >= it["min_seeders"] or timed_out:
                    h.prioritize_files([4] * it["num_files"])
                    it["waiting_seeds"] = False
                    self.log(
                        f"{swarm} seeders found, starting" if not timed_out
                        else f"Seeder wait timed out after {SEED_WAIT_TIMEOUT // 60} min, starting anyway"
                    )
                continue

            # Completion -----------------------------------------------
            if (it["meta_done"] and not it["finished_at"]
                    and _state_name(s) in ("finished", "seeding")):
                it["finished_at"] = datetime.now().isoformat(timespec="seconds")
                self.log(f"Finished → {it['name']}")
                with self.lock:
                    self.toasts.append(f"Finished: {it['name']}")
                add_to_history(dict(
                    name=it["name"], info_hash=it["id"], source=it["source"],
                    save_path=it["save_path"], total_size=it["total_size"],
                    finished_at=it["finished_at"], status="completed",
                ))
                if self.stop_on_finish:
                    h.unset_flags(lt.torrent_flags.auto_managed)
                    h.pause()
                dirty = True

        if dirty:
            self._save_queue()

    # -- UI snapshot ------------------------------------------------------
    def snapshot(self) -> List[Dict[str, Any]]:
        rows = []
        with self.lock:
            items = list(self.items.values())
        for it in items:
            h = it["handle"]
            if not h.is_valid():
                continue
            s = h.status()
            err = _error_text(s)
            total = it["total_size"] or s.total_wanted
            done = s.total_wanted_done
            rate = s.download_rate
            finished = bool(it["finished_at"])

            if err:
                label = "Error"
            elif it["waiting_seeds"]:
                label = "Waiting for seeders"
            elif _is_user_paused(h):
                label = "Completed" if finished else "Paused"
            elif _is_queued(h):
                label = "Queued"
            else:
                label = STATE_LABELS.get(_state_name(s), _state_name(s).title())

            eta = None
            if not finished and rate > 0 and total > done:
                eta = (total - done) / rate

            rows.append(dict(
                id=it["id"], name=it["name"] or s.name, label=label, error=err,
                warning=it["warning"], save_path=it["save_path"], finished=finished,
                paused=_is_user_paused(h), total=total, done=total if finished else done,
                progress=1.0 if finished else (0.0 if it["waiting_seeds"] else float(s.progress)),
                down=rate, up=s.upload_rate, seeds=s.num_seeds, peers=s.num_peers,
                min_seeders=it["min_seeders"], waiting=it["waiting_seeds"], eta=eta,
            ))
        return rows


# ---------------------------------------------------------------------------
# Helpers that need Streamlit
# ---------------------------------------------------------------------------
@st.cache_resource(show_spinner="Starting torrent engine…")
def get_manager() -> TorrentManager:
    return TorrentManager()


_BROWSE_SNIPPET = (
    "import sys, tkinter as tk\n"
    "from tkinter import filedialog\n"
    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
    "print(filedialog.askdirectory(initialdir=sys.argv[1], title='Select download folder') or '')\n"
    "r.destroy()\n"
)


def browse_folder(initial: str) -> Optional[str]:
    """Native folder picker run in a subprocess (tkinter must own its main thread)."""
    try:
        out = subprocess.run(
            [sys.executable, "-c", _BROWSE_SNIPPET, initial or str(Path.home())],
            capture_output=True, text=True, timeout=300,
        )
        chosen = out.stdout.strip()
        return chosen or None
    except Exception as e:
        st.session_state.browse_error = f"Folder browser failed: {e}"
        return None


def open_folder(path: str) -> None:
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Page styling & header
# ---------------------------------------------------------------------------
st.markdown("""
<style>
    .block-container { padding-top: 1.5rem; padding-bottom: 2rem; }
    div[data-testid="stMetric"] {
        background: rgba(128,128,128,0.08);
        border: 1px solid rgba(128,128,128,0.25);
        border-radius: 12px;
        padding: 12px 16px;
    }
    .stProgress > div > div > div > div {
        background: linear-gradient(90deg, #ff4b4b, #ff6b6b);
    }
</style>
""", unsafe_allow_html=True)

st.markdown("## 🧲 Torrent & Magnet Downloader")
st.caption("Multiple downloads · Live progress · Speed limits · History · Seeders control")

if not LIBTORRENT_OK:
    st.error(
        f"**libtorrent is missing or broken**\n\n`{LIBTORRENT_ERROR}`\n\n"
        "Fix:\n```\npip uninstall libtorrent -y\npip install libtorrent\n```\n"
        "Then restart the app."
    )
    st.stop()

mgr = get_manager()

# ---------------------------------------------------------------------------
# Session-state defaults
# ---------------------------------------------------------------------------
st.session_state.setdefault("save_path_input", str(DEFAULT_DOWNLOAD_DIR.resolve()))
st.session_state.setdefault("source_input", "")
st.session_state.setdefault("uploader_n", 0)


# ---------------------------------------------------------------------------
# Callbacks (run before the rerun, so they may safely edit widget state)
# ---------------------------------------------------------------------------
def _browse_cb() -> None:
    chosen = browse_folder(st.session_state.save_path_input)
    if chosen:
        st.session_state.save_path_input = chosen


def _readd_cb(source: str) -> None:
    st.session_state.source_input = source


def _add_cb() -> None:
    ss = st.session_state
    sources = [ln.strip() for ln in ss.source_input.splitlines() if ln.strip()]
    for up in ss.get(f"uploader_{ss.uploader_n}") or []:
        dest = TORRENT_DIR / f"{int(time.time())}_{Path(up.name).name}"
        dest.write_bytes(up.getvalue())
        sources.append(str(dest))

    msgs = []
    if not sources:
        msgs.append(("warning", "Paste a magnet link, a .torrent path, or upload a .torrent file."))
    for src in sources:
        try:
            mgr.add(src, ss.save_path_input, ss.min_seeders, ss.sequential)
            msgs.append(("success", f"Added: {src[:70]}{'…' if len(src) > 70 else ''}"))
        except Exception as e:
            msgs.append(("error", f"{src[:50]}… → {e}" if len(src) > 50 else f"{src} → {e}"))
    ss.add_messages = msgs
    if any(k == "success" for k, _ in msgs):
        ss.source_input = ""
        ss.uploader_n += 1       # new key → empties the file uploader


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### 📁 Download Location")
    path_col, btn_col = st.columns([4, 1])
    with path_col:
        st.text_input("Folder path", key="save_path_input", label_visibility="collapsed",
                      placeholder="Select or type a folder path")
    with btn_col:
        st.button("📂", help="Browse for folder", on_click=_browse_cb, use_container_width=True)
    if st.session_state.pop("browse_error", None):
        st.warning("Folder picker unavailable here — type the path instead.")

    st.markdown("---")
    st.markdown("### ⚙️ Options")
    st.number_input("Minimum seeders", 0, 200, 0, key="min_seeders",
                    help="Hold the download until this many seeders are seen (0 = start at once). "
                         "Gives up after 10 minutes and starts anyway.")
    st.toggle("Sequential download", key="sequential",
              help="Download pieces in order (useful for previewing media). Slightly less swarm-friendly.")
    mgr.stop_on_finish = st.toggle("Stop when finished (don't seed)", value=True)
    down_kb = st.number_input("Download limit (KB/s, 0 = ∞)", 0, 10_000_000, 0, step=500)
    up_kb = st.number_input("Upload limit (KB/s, 0 = ∞)", 0, 10_000_000, 0, step=100)
    mgr.set_limits(int(down_kb), int(up_kb))

    st.markdown("---")
    st.markdown("### 🕘 Recent Downloads")
    history = load_history()
    if not history:
        st.caption("No history yet")
    else:
        for i, h in enumerate(history[:10]):
            st.markdown(f"**{(h.get('name') or 'Unknown')[:38]}**")
            st.caption(f"{h.get('status', '?')} · {format_size(h.get('total_size') or 0)}"
                       f" · {str(h.get('finished_at', ''))[:10]}")
            src = h.get("source") or h.get("magnet")
            if src:
                st.button("Re-add", key=f"hist_{i}", on_click=_readd_cb, args=(src,),
                          use_container_width=True)
        st.button("Clear history", on_click=clear_history, use_container_width=True)

# ---------------------------------------------------------------------------
# Add torrents
# ---------------------------------------------------------------------------
st.markdown("#### Add Torrents")
st.text_area(
    "Magnet links or .torrent paths (one per line)",
    key="source_input", height=100,
    placeholder="magnet:?xt=urn:btih:............\nC:\\path\\to\\file.torrent",
    label_visibility="collapsed",
)
st.file_uploader(
    "…or upload .torrent files", type=["torrent"], accept_multiple_files=True,
    key=f"uploader_{st.session_state.uploader_n}",
)
st.button("▶  Add to queue", type="primary", on_click=_add_cb)

for kind, msg in st.session_state.pop("add_messages", []):
    getattr(st, kind)(msg)

# ---------------------------------------------------------------------------
# Live view (refreshes itself; the rest of the page is not re-run)
# ---------------------------------------------------------------------------
@st.fragment(run_every=1.5)
def live_view() -> None:
    for t in mgr.pop_toasts():
        st.toast(t, icon="✅")

    rows = mgr.snapshot()

    st.markdown("---")
    head, bulk1, bulk2, bulk3 = st.columns([5, 1.3, 1.3, 1.6])
    head.markdown("#### Downloads")
    bulk1.button("⏸ Pause all", on_click=mgr.pause_all, use_container_width=True, disabled=not rows)
    bulk2.button("⏯ Resume all", on_click=mgr.resume_all, use_container_width=True, disabled=not rows)
    bulk3.button("🧹 Clear finished", on_click=mgr.clear_finished, use_container_width=True,
                 disabled=not any(r["finished"] for r in rows))

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Torrents", len(rows))
    m2.metric("↓ Total", format_speed(sum(r["down"] for r in rows)))
    m3.metric("↑ Total", format_speed(sum(r["up"] for r in rows)))
    m4.metric("Completed", sum(r["finished"] for r in rows))

    if not rows:
        st.info("Nothing in the queue yet. Add a magnet link or .torrent above.")

    for r in rows:
        with st.container(border=True):
            c_name, c_pause, c_open, c_rm = st.columns([8, 1.2, 0.8, 0.8])
            c_name.markdown(f"**{r['name']}**  \n`{r['label']}`")
            if r["paused"]:
                c_pause.button("⏯ Resume", key=f"res_{r['id']}", on_click=mgr.resume,
                               args=(r["id"],), use_container_width=True)
            else:
                c_pause.button("⏸ Pause", key=f"pau_{r['id']}", on_click=mgr.pause,
                               args=(r["id"],), use_container_width=True)
            c_open.button("📂", key=f"opn_{r['id']}", help=r["save_path"],
                          on_click=open_folder, args=(r["save_path"],), use_container_width=True)
            with c_rm.popover("🗑", use_container_width=True):
                st.button("Remove (keep files)", key=f"rm_{r['id']}", on_click=mgr.remove,
                          args=(r["id"], False), use_container_width=True)
                st.button("Remove + delete files", key=f"rmd_{r['id']}", on_click=mgr.remove,
                          args=(r["id"], True), use_container_width=True)

            st.progress(min(max(r["progress"], 0.0), 1.0), text=f"{r['progress'] * 100:.1f}%")
            st.caption(
                f"{format_size(r['done'])} / {format_size(r['total'])}  ·  "
                f"↓ {format_speed(r['down'])}  ·  ↑ {format_speed(r['up'])}  ·  "
                f"Seeds {r['seeds']}  ·  Peers {r['peers']}  ·  ETA {format_eta(r['eta'])}"
                + (f"  ·  waiting for ≥ {r['min_seeders']} seeders" if r["waiting"] else "")
            )
            if r["error"]:
                st.error(r["error"])
            if r["warning"]:
                st.warning(r["warning"])

    with st.expander("Activity log", expanded=False):
        logs = list(mgr.logs)
        st.code("\n".join(reversed(logs[-60:])) if logs else "No activity yet.", language=None)


live_view()

st.markdown("---")
st.caption(
    "Torrents keep running while this app is running, even if you close the browser tab. "
    "Unfinished torrents are restored the next time you start the app."
)
