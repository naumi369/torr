"""
Streamlit Torrent & Magnet Downloader  (v3)

Requirements:  pip install "streamlit>=1.37" "libtorrent>=2.0" pandas
Run:           streamlit run app.py

Optional environment variables
  TORRENT_APP_PASSWORD   require a password before the UI is shown (or put `password = "..."`
                         in .streamlit/secrets.toml). Strongly recommended if you ever bind the
                         server to anything other than localhost.
  TORRENT_ROOT           restrict download folders to this directory tree.

Features
  * One shared libtorrent session (TorrentManager) + a monitor thread that never touches Streamlit
  * Multiple torrents, per-torrent pause / resume / remove (optionally delete files)
  * File selection (choose which files of a torrent to download)
  * Seeding policy: stop / until ratio / for N minutes / forever  (global default + per-torrent)
  * Fast-resume data: saved periodically and on shutdown, restored on restart
  * Per-torrent speed limits, global limits, max simultaneous downloads, queue ordering
  * Peer, tracker and info views, force re-announce / force recheck
  * Auto-sort finished downloads into subfolders (by type and/or month)
  * Optional password gate and download-root restriction
"""

from __future__ import annotations

import atexit
import hmac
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

import pandas as pd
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
# Paths & constants
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
DEFAULT_DOWNLOAD_DIR = BASE_DIR / "downloads"
DATA_DIR = BASE_DIR / "history"
TORRENT_DIR = DATA_DIR / "torrents"      # uploaded .torrent files
RESUME_DIR = DATA_DIR / "resume"         # fast-resume data, one file per info-hash
HISTORY_FILE = DATA_DIR / "history.json"
QUEUE_FILE = DATA_DIR / "queue.json"     # torrents to restore on restart

for _d in (DEFAULT_DOWNLOAD_DIR, DATA_DIR, TORRENT_DIR, RESUME_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HISTORY_LIMIT = 80
MONITOR_INTERVAL = 2.0          # seconds between monitor ticks
METADATA_WARN_SECS = 120        # warn if a magnet still has no metadata after this long
SEED_WAIT_TIMEOUT = 600         # stop waiting for min seeders after this long
RESUME_INTERVAL = 300           # request fast-resume data this often
SHUTDOWN_RESUME_WAIT = 8        # seconds to wait for resume data on exit

DEFAULT_POLICY = {"mode": "stop", "ratio": 1.0, "minutes": 60}
SEED_MODES = {
    "Stop when finished": "stop",
    "Seed until ratio": "ratio",
    "Seed for a set time": "time",
    "Seed forever": "forever",
}
SORT_MODES = {
    "Off": "off",
    "By type": "type",
    "By month": "month",
    "By type, then month": "type_month",
}

_EXT_GROUPS = {
    "Video": "mkv mp4 avi mov wmv flv webm m4v mpg mpeg ts m2ts",
    "Audio": "mp3 flac wav aac ogg m4a opus wma alac",
    "Images": "jpg jpeg png gif bmp webp tiff svg raw",
    "Documents": "pdf epub mobi azw3 doc docx txt odt rtf cbz cbr djvu",
    "Archives": "zip rar 7z tar gz bz2 xz",
    "Software": "exe msi iso dmg pkg deb rpm appimage apk",
}
EXT_CATEGORY = {f".{ext}": cat for cat, exts in _EXT_GROUPS.items() for ext in exts.split()}

_root_env = os.environ.get("TORRENT_ROOT")
ALLOWED_ROOT: Optional[Path] = Path(_root_env).expanduser().resolve() if _root_env else None

_FILE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# JSON / history helpers
# ---------------------------------------------------------------------------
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


def _to_text(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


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


def _kb_to_limit(kb: int) -> int:
    return -1 if int(kb) <= 0 else int(kb) * 1024


def categorize(ti) -> str:
    """Pick the dominant file category of a torrent by total bytes."""
    sizes: Dict[str, int] = {}
    fs = ti.files()
    for i in range(fs.num_files()):
        cat = EXT_CATEGORY.get(Path(fs.file_path(i)).suffix.lower(), "Other")
        sizes[cat] = sizes.get(cat, 0) + fs.file_size(i)
    return max(sizes, key=sizes.get) if sizes else "Other"


STATE_LABELS = {
    "checking_files": "Checking files",
    "checking_resume_data": "Checking files",
    "downloading_metadata": "Fetching metadata",
    "downloading": "Downloading",
    "finished": "Finished",
    "seeding": "Seeding",
    "allocating": "Allocating",
}

DEFAULT_OPTS: Dict[str, Any] = dict(
    min_seeders=0, sequential=False, seed_policy=DEFAULT_POLICY, sort_mode="off",
    down_kb=0, up_kb=0, file_prios=None, sorted=False, base_path=None, added_at=None,
)


# ---------------------------------------------------------------------------
# Torrent manager (single instance, shared by all browser sessions)
# ---------------------------------------------------------------------------
class TorrentManager:
    """Owns the libtorrent session. Never touches Streamlit state."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._alert_lock = threading.Lock()
        self.items: Dict[str, Dict[str, Any]] = {}
        self.logs: deque = deque(maxlen=200)
        self.toasts: deque = deque()
        self._limits = (None, None)
        self._active = None
        self._stopping = False
        self._last_resume = time.time()
        self.session = self._make_session()
        self._restore_queue()
        threading.Thread(target=self._monitor, daemon=True, name="torrent-monitor").start()
        atexit.register(self.shutdown)

    # -- session ----------------------------------------------------------
    def _make_session(self):
        self.log("Starting libtorrent session…")
        settings = {
            "user_agent": "StreamlitTorrent/3.0",
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            "dht_bootstrap_nodes": (
                "router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881"
            ),
            "active_limit": 200,
            "active_seeds": 100,
            "active_checking": 2,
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

    def set_active_limits(self, max_downloads: int) -> None:
        if max_downloads == self._active:
            return
        self._active = max_downloads
        self.session.apply_settings({"active_downloads": int(max_downloads)})

    # -- logging ----------------------------------------------------------
    def log(self, msg: str) -> None:
        with self.lock:
            self.logs.append(f"[{datetime.now():%H:%M:%S}] {msg}")

    def pop_toasts(self) -> List[str]:
        with self.lock:
            out = list(self.toasts)
            self.toasts.clear()
            return out

    # -- fast-resume data ---------------------------------------------------
    def _resume_flags(self):
        return getattr(getattr(lt, "torrent_handle", None), "save_info_dict", 0)

    def _request_resume(self, h) -> bool:
        try:
            if h.is_valid() and h.status().has_metadata:
                h.save_resume_data(self._resume_flags())
                return True
        except Exception:
            pass
        return False

    def _write_resume(self, alert) -> None:
        try:
            try:
                buf = lt.write_resume_data_buf(alert.params)
            except AttributeError:
                buf = lt.bencode(lt.write_resume_data(alert.params))
            path = RESUME_DIR / f"{_hash_of(alert.handle)}.fastresume"
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(bytes(buf))
            os.replace(tmp, path)
        except Exception as e:
            self.log(f"Resume data write failed: {e}")

    def _load_resume(self, hid: Optional[str]):
        if not hid:
            return None
        path = RESUME_DIR / f"{hid}.fastresume"
        if not path.exists():
            return None
        try:
            return lt.read_resume_data(path.read_bytes())
        except Exception:
            return None

    def _process_alerts(self) -> None:
        with self._alert_lock:
            for a in self.session.pop_alerts():
                try:
                    if isinstance(a, lt.save_resume_data_alert):
                        self._write_resume(a)
                    elif isinstance(a, (lt.torrent_error_alert, lt.file_error_alert)):
                        self.log(f"⚠ {a.message()}")
                except Exception:
                    pass

    def shutdown(self) -> None:
        """Called at interpreter exit: flush fast-resume data and the queue."""
        if self._stopping:
            return
        self._stopping = True
        try:
            with self.lock:
                handles = [it["handle"] for it in self.items.values()]
            pending = sum(1 for h in handles if self._request_resume(h))
            deadline = time.time() + SHUTDOWN_RESUME_WAIT
            while pending > 0 and time.time() < deadline:
                with self._alert_lock:
                    if self.session.wait_for_alert(500) is None:
                        continue
                    for a in self.session.pop_alerts():
                        if isinstance(a, lt.save_resume_data_alert):
                            self._write_resume(a)
                            pending -= 1
                        elif isinstance(a, lt.save_resume_data_failed_alert):
                            pending -= 1
            self._save_queue()
        except Exception:
            pass

    # -- adding / removing ------------------------------------------------
    def add(
        self,
        source: str,
        save_path: str,
        opts: Optional[Dict[str, Any]] = None,
        *,
        paused: bool = False,
        persist: bool = True,
        resume_id: Optional[str] = None,
        restored: bool = False,
    ) -> str:
        o = {**DEFAULT_OPTS, **(opts or {})}
        source = source.strip().strip('"').strip("'")
        is_magnet = source.lower().startswith("magnet:")

        torrent_path: Optional[Path] = None
        if is_magnet:
            if "xt=urn:bt" not in source.lower():
                raise ValueError("Magnet link is missing the xt=urn:btih:… part.")
        else:
            torrent_path = Path(source).expanduser()
            if not torrent_path.is_file() or torrent_path.suffix.lower() != ".torrent":
                raise ValueError(f"Not a magnet link or .torrent file: {source[:80]}")
            source = str(torrent_path.resolve())

        save = Path(save_path).expanduser()
        if ALLOWED_ROOT is not None:
            try:
                save.resolve().relative_to(ALLOWED_ROOT)
            except ValueError:
                raise PermissionError(f"Downloads are restricted to {ALLOWED_ROOT}")
        save.mkdir(parents=True, exist_ok=True)
        if not os.access(save, os.W_OK):
            raise PermissionError(f"Folder is not writable: {save}")

        # Prefer fast-resume data; fall back to a plain add.
        params = self._load_resume(resume_id)
        used_resume = params is not None
        if params is None:
            if is_magnet:
                params = lt.parse_magnet_uri(source)
            else:
                params = lt.add_torrent_params()
                params.ti = lt.torrent_info(str(torrent_path))
        elif torrent_path is not None and getattr(params, "ti", None) is None:
            params.ti = lt.torrent_info(str(torrent_path))
        params.save_path = str(save)
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse

        try:
            handle = self.session.add_torrent(params)
        except RuntimeError as e:
            if "duplicate" in str(e).lower():
                raise ValueError("That torrent is already in the list.") from e
            raise

        if used_resume:                       # normalise flags restored from resume data
            handle.set_flags(lt.torrent_flags.auto_managed)
            handle.resume()
        if o["sequential"]:
            handle.set_flags(lt.torrent_flags.sequential_download)
        handle.set_download_limit(_kb_to_limit(o["down_kb"]))
        handle.set_upload_limit(_kb_to_limit(o["up_kb"]))

        hid = _hash_of(handle)
        with self.lock:
            if hid in self.items:
                raise ValueError("That torrent is already in the list.")
            status = handle.status()
            self.items[hid] = dict(
                id=hid, handle=handle, source=source,
                base_path=o["base_path"] or str(save), save_path=str(save),
                min_seeders=int(o["min_seeders"]), sequential=bool(o["sequential"]),
                seed_policy=dict(o["seed_policy"]), sort_mode=o["sort_mode"], sorted=bool(o["sorted"]),
                down_kb=int(o["down_kb"]), up_kb=int(o["up_kb"]), file_prios=o["file_prios"],
                added_at=o["added_at"] or datetime.now().isoformat(timespec="seconds"),
                added_ts=time.time(), name=status.name or hid, total_size=0, num_files=0,
                meta_done=False, waiting_seeds=False, wait_started=0.0,
                finished_at=None, finished_ts=None, done_seeding=False,
                warning=None, restored=restored,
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
        try:
            (RESUME_DIR / f"{hid}.fastresume").unlink(missing_ok=True)
        except OSError:
            pass
        self.log(f"Removed → {it['name']}" + (" (files deleted)" if delete_files else ""))
        self._save_queue()

    # -- pause / resume / queue ------------------------------------------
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

    def queue_move(self, hid: str, where: str) -> None:
        it = self.items.get(hid)
        if it and it["handle"].is_valid():
            fn = getattr(it["handle"], f"queue_position_{where}", None)
            if fn:
                fn()

    def recheck(self, hid: str) -> None:
        it = self.items.get(hid)
        if it and it["handle"].is_valid():
            it["handle"].force_recheck()
            self.log(f"Force recheck → {it['name']}")

    def reannounce(self, hid: str) -> None:
        it = self.items.get(hid)
        if it and it["handle"].is_valid():
            it["handle"].force_reannounce()
            try:
                it["handle"].force_dht_announce()
            except Exception:
                pass
            self.log(f"Re-announce → {it['name']}")

    # -- per-torrent options ---------------------------------------------
    def set_torrent_options(self, hid: str, down_kb: int, up_kb: int, policy: Dict[str, Any]) -> None:
        it = self.items.get(hid)
        if not it:
            return
        it["down_kb"], it["up_kb"] = int(down_kb), int(up_kb)
        it["seed_policy"] = dict(policy)
        it["handle"].set_download_limit(_kb_to_limit(down_kb))
        it["handle"].set_upload_limit(_kb_to_limit(up_kb))
        self._save_queue()
        self.log(f"Updated limits/seeding → {it['name']}")

    def get_options(self, hid: str) -> Optional[Dict[str, Any]]:
        it = self.items.get(hid)
        if not it:
            return None
        return dict(down_kb=it["down_kb"], up_kb=it["up_kb"], seed_policy=dict(it["seed_policy"]))

    # -- file selection ---------------------------------------------------
    def get_files(self, hid: str) -> List[Dict[str, Any]]:
        it = self.items.get(hid)
        if not it or not it["meta_done"] or not it["handle"].is_valid():
            return []
        fs = it["handle"].torrent_info().files()
        n = fs.num_files()
        prios = it["file_prios"] if it["file_prios"] and len(it["file_prios"]) == n else [4] * n
        return [
            dict(Download=prios[i] > 0, File=fs.file_path(i), Size=format_size(fs.file_size(i)))
            for i in range(n)
        ]

    def file_progress(self, hid: str) -> List[Dict[str, Any]]:
        it = self.items.get(hid)
        if not it or not it["meta_done"] or not it["handle"].is_valid():
            return []
        h = it["handle"]
        fs = h.torrent_info().files()
        prog = h.file_progress()
        return [
            dict(File=fs.file_path(i), Size=format_size(fs.file_size(i)),
                 Done=round(100.0 * prog[i] / max(fs.file_size(i), 1), 1))
            for i in range(fs.num_files())
        ]

    def set_file_selection(self, hid: str, selected: List[bool]) -> None:
        it = self.items.get(hid)
        if not it or not it["meta_done"] or len(selected) != it["num_files"]:
            return
        old = it["file_prios"] or [4] * it["num_files"]
        new = [4 if x else 0 for x in selected]
        it["file_prios"] = new
        if not it["waiting_seeds"]:
            it["handle"].prioritize_files(new)
        if it["finished_at"] and any(n > 0 and o == 0 for n, o in zip(new, old)):
            it.update(finished_at=None, finished_ts=None, done_seeding=False)
            self.resume(hid)
        self._save_queue()
        self.log(f"File selection updated → {it['name']} ({sum(selected)}/{len(selected)} files)")

    # -- detail views -------------------------------------------------------
    def list_basic(self) -> List[tuple]:
        with self.lock:
            return [(hid, it["name"]) for hid, it in self.items.items()]

    def get_peers(self, hid: str) -> List[Dict[str, Any]]:
        it = self.items.get(hid)
        if not it or not it["handle"].is_valid():
            return []
        rows = []
        for pi in it["handle"].get_peer_info()[:200]:
            try:
                ip = f"{pi.ip[0]}:{pi.ip[1]}"
            except Exception:
                ip = str(pi.ip)
            rows.append({
                "Peer": ip,
                "Client": _to_text(pi.client),
                "↓ KB/s": round(pi.down_speed / 1024, 1),
                "↑ KB/s": round(pi.up_speed / 1024, 1),
                "Progress %": round(pi.progress * 100, 1),
                "Seed": bool(pi.flags & lt.peer_info.seed),
            })
        return rows

    def get_trackers(self, hid: str) -> List[Dict[str, Any]]:
        it = self.items.get(hid)
        if not it or not it["handle"].is_valid():
            return []
        rows = []
        try:
            for t in it["handle"].trackers():
                msg = t.get("message", "") or ""
                if not msg:
                    for ep in t.get("endpoints", []) or []:
                        for ih in ep.get("info_hashes", []) or []:
                            msg = ih.get("message") or msg
                        msg = msg or ep.get("message", "") or ""
                rows.append({"URL": t.get("url", ""), "Tier": t.get("tier", 0),
                             "Fails": t.get("fails", 0), "Message": msg})
        except Exception:
            pass
        return rows

    def get_info(self, hid: str) -> Dict[str, str]:
        it = self.items.get(hid)
        if not it or not it["handle"].is_valid():
            return {}
        h = it["handle"]
        s = h.status()
        info = {
            "Info hash": hid, "Source": it["source"][:200], "Save path": it["save_path"],
            "Added": it["added_at"], "Finished": it["finished_at"] or "—",
            "Availability (copies)": f"{s.distributed_copies:.2f}",
            "Downloaded (all time)": format_size(s.all_time_download),
            "Uploaded (all time)": format_size(s.all_time_upload),
            "Seeds / peers in swarm": f"{max(s.list_seeds, 0)} / {max(s.list_peers, 0)}",
            "Pieces": f"{s.num_pieces}",
        }
        if it["meta_done"]:
            ti = h.torrent_info()
            for label, fn in (
                ("Total size", lambda: format_size(ti.total_size())),
                ("Files", lambda: str(ti.num_files())),
                ("Piece length", lambda: format_size(ti.piece_length())),
                ("Creator", lambda: ti.creator() or "—"),
                ("Comment", lambda: ti.comment() or "—"),
                ("Private", lambda: "yes" if ti.priv() else "no"),
            ):
                try:
                    info[label] = fn()
                except Exception:
                    pass
        return info

    # -- persistence ------------------------------------------------------
    def _save_queue(self) -> None:
        with self.lock:
            data = []
            for hid, it in self.items.items():
                if it["done_seeding"] or not it["handle"].is_valid():
                    continue
                data.append(dict(
                    id=hid, source=it["source"], base_path=it["base_path"],
                    save_path=it["save_path"], sorted=it["sorted"],
                    min_seeders=it["min_seeders"], sequential=it["sequential"],
                    seed_policy=it["seed_policy"], sort_mode=it["sort_mode"],
                    down_kb=it["down_kb"], up_kb=it["up_kb"], file_prios=it["file_prios"],
                    added_at=it["added_at"], paused=_is_user_paused(it["handle"]),
                ))
        with _FILE_LOCK:
            _write_json(QUEUE_FILE, data)

    def _restore_queue(self) -> None:
        with _FILE_LOCK:
            queue = _read_json(QUEUE_FILE, [])
        for q in queue:
            try:
                self.add(
                    q["source"], q.get("save_path") or q["base_path"],
                    {k: q.get(k, DEFAULT_OPTS[k]) for k in DEFAULT_OPTS},
                    paused=q.get("paused", False), persist=False,
                    resume_id=q.get("id"), restored=True,
                )
            except Exception as e:
                self.log(f"Could not restore a queued torrent: {e}")
        if queue:
            self.log(f"Restored {len(self.items)} torrent(s) from the previous run")

    # -- monitor thread ---------------------------------------------------
    def _monitor(self) -> None:
        while not self._stopping:
            try:
                self._process_alerts()
                self._tick()
            except Exception as e:
                self.log(f"Monitor error: {type(e).__name__}: {e}")
            time.sleep(MONITOR_INTERVAL)

    def _stop_seeding(self, it: Dict[str, Any], reason: str) -> None:
        h = it["handle"]
        h.unset_flags(lt.torrent_flags.auto_managed)
        h.pause()
        it["done_seeding"] = True
        self.log(f"Stopped seeding ({reason}) → {it['name']}")

    def _sort_dest(self, it: Dict[str, Any], ti) -> str:
        parts: List[str] = []
        mode = it["sort_mode"]
        if mode in ("type", "type_month"):
            parts.append(categorize(ti))
        if mode in ("month", "type_month"):
            parts.append(datetime.now().strftime("%Y-%m"))
        return str(Path(it["base_path"]).joinpath(*parts))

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

            # 1) Metadata arrived ----------------------------------------
            if s.has_metadata and not it["meta_done"]:
                ti = h.torrent_info()
                it.update(meta_done=True, name=ti.name(), total_size=ti.total_size(),
                          num_files=ti.num_files(), warning=None)
                self.log(f"Metadata OK → {ti.name()} ({format_size(ti.total_size())})")

                # Restore saved file selection
                prios = it["file_prios"]
                if prios and len(prios) == it["num_files"]:
                    h.prioritize_files(prios)
                else:
                    it["file_prios"] = None

                # Auto-sort into subfolders
                if it["sort_mode"] != "off" and not it["sorted"]:
                    try:
                        dest = self._sort_dest(it, ti)
                        if dest != it["save_path"]:
                            Path(dest).mkdir(parents=True, exist_ok=True)
                            h.move_storage(dest)
                            it["save_path"] = dest
                            self.log(f"Sorted into → {dest}")
                        it["sorted"] = True
                    except Exception as e:
                        self.log(f"Auto-sort failed: {e}")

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

            # 2) Seeder gate ---------------------------------------------
            if it["waiting_seeds"]:
                # Idle (priority-0) connections to other seeds get dropped, so also look at the
                # swarm-wide counts reported by trackers/DHT.
                swarm = max(s.num_seeds, s.list_seeds, s.num_complete, 0)
                timed_out = now - it["wait_started"] > SEED_WAIT_TIMEOUT
                if swarm >= it["min_seeders"] or timed_out:
                    h.prioritize_files(it["file_prios"] or [4] * it["num_files"])
                    it["waiting_seeds"] = False
                    self.log(
                        f"{swarm} seeders found, starting" if not timed_out
                        else f"Seeder wait timed out after {SEED_WAIT_TIMEOUT // 60} min, starting anyway"
                    )
                continue

            # 3) Completion ----------------------------------------------
            if (it["meta_done"] and not it["finished_at"]
                    and _state_name(s) in ("finished", "seeding")):
                it["finished_at"] = datetime.now().isoformat(timespec="seconds")
                it["finished_ts"] = now
                self.log(f"Finished → {it['name']}")
                if not it["restored"]:
                    with self.lock:
                        self.toasts.append(f"Finished: {it['name']}")
                add_to_history(dict(
                    name=it["name"], info_hash=it["id"], source=it["source"],
                    save_path=it["save_path"], total_size=it["total_size"],
                    finished_at=it["finished_at"], status="completed",
                ))
                self._request_resume(h)
                if it["seed_policy"]["mode"] == "stop":
                    self._stop_seeding(it, "policy: stop when finished")
                dirty = True

            # 4) Seeding policy ------------------------------------------
            if it["finished_at"] and not it["done_seeding"] and not _is_user_paused(h):
                pol = it["seed_policy"]
                if pol["mode"] == "ratio":
                    base = max(s.all_time_download, s.total_wanted, 1)
                    if s.all_time_upload / base >= pol["ratio"]:
                        self._stop_seeding(it, f"ratio {pol['ratio']:.2f} reached")
                        dirty = True
                elif pol["mode"] == "time" and it["finished_ts"]:
                    if now - it["finished_ts"] >= pol["minutes"] * 60:
                        self._stop_seeding(it, f"{pol['minutes']} min elapsed")
                        dirty = True

        # 5) Periodic fast-resume data -----------------------------------
        if now - self._last_resume > RESUME_INTERVAL:
            self._last_resume = now
            for it in items:
                try:
                    if it["handle"].need_save_resume_data():
                        self._request_resume(it["handle"])
                except Exception:
                    self._request_resume(it["handle"])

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
            total = s.total_wanted if (it["meta_done"] and s.total_wanted) else it["total_size"]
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

            try:
                qpos = h.queue_position()
            except Exception:
                qpos = -1

            ratio = s.all_time_upload / max(s.all_time_download, s.total_wanted, 1)
            rows.append(dict(
                id=it["id"], name=it["name"] or s.name, label=label, error=err,
                warning=it["warning"], save_path=it["save_path"], finished=finished,
                paused=_is_user_paused(h), total=total, done=total if finished else done,
                progress=1.0 if finished else (0.0 if it["waiting_seeds"] else float(s.progress)),
                down=rate, up=s.upload_rate, seeds=s.num_seeds, peers=s.num_peers,
                min_seeders=it["min_seeders"], waiting=it["waiting_seeds"], eta=eta,
                ratio=ratio, qpos=qpos if qpos >= 0 else 10 ** 9, added_ts=it["added_ts"],
            ))
        rows.sort(key=lambda r: (r["qpos"], r["added_ts"]))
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
        return out.stdout.strip() or None
    except Exception:
        st.session_state.browse_error = True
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


def _configured_password() -> Optional[str]:
    pw = os.environ.get("TORRENT_APP_PASSWORD")
    if pw:
        return pw
    try:
        return st.secrets.get("password")
    except Exception:
        return None


def require_login() -> Optional[str]:
    """Password gate. Returns the configured password (or None if the gate is off)."""
    pw = _configured_password()
    if not pw or st.session_state.get("authed"):
        return pw
    st.markdown("### 🔒 Locked")
    with st.form("login"):
        entered = st.text_input("Password", type="password")
        go = st.form_submit_button("Unlock", type="primary")
    if go:
        ss = st.session_state
        if time.time() < ss.get("locked_until", 0):
            st.error("Too many attempts. Wait a minute and try again.")
        elif hmac.compare_digest(entered.encode(), pw.encode()):
            ss.authed = True
            ss.fails = 0
            st.rerun()
        else:
            ss.fails = ss.get("fails", 0) + 1
            time.sleep(1)                    # slow down guessing
            if ss.fails >= 5:
                ss.locked_until = time.time() + 60
                ss.fails = 0
            st.error("Wrong password.")
    st.stop()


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
st.caption("Multiple downloads · File selection · Seeding rules · Limits · Queue · Peers & trackers")

if not LIBTORRENT_OK:
    st.error(
        f"**libtorrent is missing or broken**\n\n`{LIBTORRENT_ERROR}`\n\n"
        "Fix:\n```\npip uninstall libtorrent -y\npip install libtorrent\n```\n"
        "Then restart the app."
    )
    st.stop()

APP_PASSWORD = require_login()
mgr = get_manager()

# ---------------------------------------------------------------------------
# Session-state defaults
# ---------------------------------------------------------------------------
ss0 = st.session_state
ss0.setdefault("save_path_input", str(DEFAULT_DOWNLOAD_DIR.resolve()))
ss0.setdefault("source_input", "")
ss0.setdefault("uploader_n", 0)
ss0.setdefault("files_nonce", 0)


def _policy_from_state() -> Dict[str, Any]:
    ss = st.session_state
    return {
        "mode": SEED_MODES[ss.get("seed_mode_label", "Stop when finished")],
        "ratio": float(ss.get("seed_ratio", 1.0)),
        "minutes": int(ss.get("seed_minutes", 60)),
    }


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

    opts = dict(
        min_seeders=ss.get("min_seeders", 0), sequential=ss.get("sequential", False),
        seed_policy=_policy_from_state(), sort_mode=SORT_MODES[ss.get("sort_label", "Off")],
        base_path=ss.save_path_input,
    )
    msgs = []
    if not sources:
        msgs.append(("warning", "Paste a magnet link, a .torrent path, or upload a .torrent file."))
    for src in sources:
        short = src if len(src) <= 70 else src[:70] + "…"
        try:
            mgr.add(src, ss.save_path_input, opts)
            msgs.append(("success", f"Added: {short}"))
        except Exception as e:
            msgs.append(("error", f"{short} → {e}"))
    ss.add_messages = msgs
    if any(k == "success" for k, _ in msgs):
        ss.source_input = ""
        ss.uploader_n += 1       # new key → empties the file uploader


def _select_all_cb(hid: str, n: int, value: bool) -> None:
    mgr.set_file_selection(hid, [value] * n if value else [True] + [False] * (n - 1))
    st.session_state.files_nonce += 1          # re-key the editor so it shows the new state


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
    if ALLOWED_ROOT:
        st.caption(f"Restricted to `{ALLOWED_ROOT}`")

    st.selectbox("Auto-sort finished downloads", list(SORT_MODES), key="sort_label",
                 help="Moves the torrent into a subfolder once metadata is known: "
                      "Video / Audio / Documents / Software / … and/or YYYY-MM.")

    st.markdown("---")
    st.markdown("### ⚙️ Defaults for new torrents")
    st.number_input("Minimum seeders", 0, 200, 0, key="min_seeders",
                    help="Hold the download until this many seeders are seen (0 = start at once). "
                         "Gives up after 10 minutes and starts anyway.")
    st.toggle("Sequential download", key="sequential",
              help="Download pieces in order (useful for previewing media).")
    seed_label = st.selectbox("After finishing", list(SEED_MODES), key="seed_mode_label")
    st.number_input("Target ratio", 0.1, 100.0, 1.0, step=0.1, key="seed_ratio",
                    disabled=SEED_MODES[seed_label] != "ratio")
    st.number_input("Seed for (minutes)", 1, 100_000, 60, step=10, key="seed_minutes",
                    disabled=SEED_MODES[seed_label] != "time")

    st.markdown("---")
    st.markdown("### 🚦 Global limits")
    max_dl = st.number_input("Max simultaneous downloads", 1, 50, 3,
                             help="Extra torrents wait in the queue; use ▲/▼ to reorder.")
    down_kb = st.number_input("Download limit (KB/s, 0 = ∞)", 0, 10_000_000, 0, step=500)
    up_kb = st.number_input("Upload limit (KB/s, 0 = ∞)", 0, 10_000_000, 0, step=100)
    mgr.set_active_limits(int(max_dl))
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

    if APP_PASSWORD:
        st.markdown("---")
        if st.button("🔒 Log out", use_container_width=True):
            st.session_state.authed = False
            st.rerun()
    else:
        addr = (st.get_option("server.address") or "").strip()
        if addr not in ("", "localhost", "127.0.0.1"):
            st.warning("Server is network-accessible and no password is set. "
                       "Set TORRENT_APP_PASSWORD.")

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
            c_name, c_up, c_dn, c_pause, c_open, c_rm = st.columns([6, 0.6, 0.6, 1.3, 0.8, 0.8])
            c_name.markdown(f"**{r['name']}**  \n`{r['label']}`")
            c_up.button("▲", key=f"qu_{r['id']}", help="Move up the queue",
                        on_click=mgr.queue_move, args=(r["id"], "up"), use_container_width=True)
            c_dn.button("▼", key=f"qd_{r['id']}", help="Move down the queue",
                        on_click=mgr.queue_move, args=(r["id"], "down"), use_container_width=True)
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
                f"Seeds {r['seeds']}  ·  Peers {r['peers']}  ·  ETA {format_eta(r['eta'])}  ·  "
                f"Ratio {r['ratio']:.2f}"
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


# ---------------------------------------------------------------------------
# Detail panels (small self-refreshing fragments so edits aren't clobbered)
# ---------------------------------------------------------------------------
@st.fragment(run_every=3)
def file_progress_view(hid: str) -> None:
    rows = mgr.file_progress(hid)
    if rows:
        st.dataframe(
            pd.DataFrame(rows), hide_index=True, use_container_width=True,
            column_config={"Done": st.column_config.ProgressColumn(
                "Done", min_value=0, max_value=100, format="%.0f%%")},
        )


@st.fragment(run_every=3)
def peers_view(hid: str) -> None:
    peers = mgr.get_peers(hid)
    st.caption(f"{len(peers)} connected peer(s)")
    if peers:
        st.dataframe(pd.DataFrame(peers), hide_index=True, use_container_width=True)
    st.markdown("**Trackers**")
    trackers = mgr.get_trackers(hid)
    if trackers:
        st.dataframe(pd.DataFrame(trackers), hide_index=True, use_container_width=True)
    else:
        st.caption("No tracker data (DHT-only magnet or metadata not loaded yet).")


@st.fragment(run_every=3)
def info_view(hid: str) -> None:
    info = mgr.get_info(hid)
    if info:
        st.dataframe(pd.DataFrame({"Property": list(info), "Value": list(info.values())}),
                     hide_index=True, use_container_width=True)


def details_section() -> None:
    st.markdown("---")
    st.markdown("#### 🔍 Torrent details")
    basics = mgr.list_basic()
    if not basics:
        st.caption("Add a torrent to see its files, peers, trackers and per-torrent settings.")
        return
    names = dict(basics)
    ids = list(names)
    if st.session_state.get("detail_id") not in ids:
        st.session_state.pop("detail_id", None)
    hid = st.selectbox("Torrent", ids, format_func=lambda x: names.get(x, x)[:90], key="detail_id")

    tab_files, tab_peers, tab_opts, tab_info = st.tabs(
        ["📄 Files", "🌐 Peers & trackers", "🎚 Limits & seeding", "ℹ️ Info"]
    )

    with tab_files:
        files = mgr.get_files(hid)
        if not files:
            st.info("The file list appears once metadata has been downloaded.")
        else:
            st.caption("Untick files you don't want, then press Apply. "
                       "Unticked files are skipped; re-ticking later resumes them.")
            edited = st.data_editor(
                pd.DataFrame(files), hide_index=True, use_container_width=True,
                key=f"files_{hid}_{st.session_state.files_nonce}",
                disabled=["File", "Size"],
                column_config={"Download": st.column_config.CheckboxColumn("Download")},
            )
            b1, b2, b3, _ = st.columns([1.2, 1.2, 1.2, 4])
            if b1.button("Apply selection", type="primary", key=f"apply_{hid}"):
                sel = edited["Download"].tolist()
                if not any(sel):
                    st.error("Select at least one file (or remove the torrent).")
                else:
                    mgr.set_file_selection(hid, sel)
                    st.success(f"Downloading {sum(sel)} of {len(sel)} files.")
            b2.button("Select all", key=f"all_{hid}", on_click=_select_all_cb,
                      args=(hid, len(files), True))
            b3.button("Only first", key=f"none_{hid}", on_click=_select_all_cb,
                      args=(hid, len(files), False),
                      help="Keep only the first file selected, then tick the ones you want.")
            with st.expander("Per-file progress"):
                file_progress_view(hid)

    with tab_peers:
        p1, p2, _ = st.columns([1.3, 1.3, 5])
        p1.button("Re-announce", key=f"ann_{hid}", on_click=mgr.reannounce, args=(hid,),
                  help="Ask trackers and DHT for fresh peers")
        p2.button("Force recheck", key=f"chk_{hid}", on_click=mgr.recheck, args=(hid,),
                  help="Re-verify files on disk")
        peers_view(hid)

    with tab_opts:
        cur = mgr.get_options(hid)
        if not cur:
            st.info("This torrent is no longer in the list.")
        else:
            pol = cur["seed_policy"]
            labels = list(SEED_MODES)
            with st.form(f"opts_{hid}"):
                c1, c2 = st.columns(2)
                d = c1.number_input("Download limit (KB/s, 0 = ∞)", 0, 10_000_000,
                                    cur["down_kb"], step=100, key=f"dl_{hid}")
                u = c2.number_input("Upload limit (KB/s, 0 = ∞)", 0, 10_000_000,
                                    cur["up_kb"], step=100, key=f"ul_{hid}")
                mode_label = st.selectbox(
                    "After finishing", labels, key=f"sm_{hid}",
                    index=list(SEED_MODES.values()).index(pol["mode"]))
                c3, c4 = st.columns(2)
                ratio = c3.number_input("Target ratio", 0.1, 100.0, float(pol["ratio"]),
                                        step=0.1, key=f"sr_{hid}")
                mins = c4.number_input("Seed for (minutes)", 1, 100_000, int(pol["minutes"]),
                                       step=10, key=f"st_{hid}")
                if st.form_submit_button("Save", type="primary"):
                    mgr.set_torrent_options(
                        hid, int(d), int(u),
                        {"mode": SEED_MODES[mode_label], "ratio": float(ratio), "minutes": int(mins)})
                    st.success("Saved.")

    with tab_info:
        info_view(hid)


details_section()

st.markdown("---")
st.caption(
    "Torrents keep running while this app is running, even if you close the browser tab. "
    "On a clean exit (Ctrl+C) fast-resume data is saved and unfinished or seeding torrents are "
    "restored the next time you start the app."
)
