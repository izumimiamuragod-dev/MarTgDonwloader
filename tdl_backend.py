import base64
import codecs
import ctypes
import gc
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
import winsound
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import webview

from archive_helper import inspect_archives, unpack_archives_in_dir
from conpty_runner import ConPtyProcess
from mtproto_bridge import MtprotoLocalBridge, parse_mtproto_secret, ping_mtproto_dc
from updater import APP_VERSION, GITHUB_URL, check_github_update, download_and_apply_update
from network_probe import (
    auto_detect_proxy,
    compute_bot_recommendations,
    get_ram_gb,
    http_connect as _http_connect,
    measure_sustained_channel_mbps,
    socks5_connect as _socks5_connect,
    trim_process_memory,
)
from storage import (
    AppSettings,
    DATA_DIR,
    FONTS_DIR,
    HistoryItem,
    LANGUAGES_DIR,
    SNAPSHOTS_DIR,
    SPEED_PRESETS,
    TDL_EXE,
    add_history_entry,
    load_history,
    load_settings,
    now_str,
    save_history,
    save_settings,
)

ANSI_RE = re.compile(r"\x1B(?:\][^\x07\x1B]*(?:\x07|\x1B\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)%")
SPEED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGTP]?i?B)/s", re.IGNORECASE)
VALUE_IN_RE = re.compile(r"\[(\d+(?:\.\d+)?)\s*([KMGTP]?i?B)\s+in\s+", re.IGNORECASE)
ETA_RE = re.compile(r"(?:ETA\s*[:=]?\s*)((?:\d+h)?(?:\d+m)?\d+(?:\.\d+)?s)\b", re.IGNORECASE)
DIALOG_MSG_RE = re.compile(r"\((-?\d+)\):(\d+)")
ELEM_RE = re.compile(r":(\d+)\s*->\s*(.+?)(?:\s{2,}|\s+\[|\s+\d+(?:\.\d+)?%|\s+done!|\s+failed!|$)")
MULTIPART_RE = re.compile(r"^(.+?)\.(z\d{2,3}|r\d{2,3}|part\d+\.rar|\d{3})$", re.IGNORECASE)
ZIP_MAIN_RE = re.compile(r"^(.+?)\.(zip|rar|7z)$", re.IGNORECASE)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HIGH_PRIORITY_CLASS = 0x00000080
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
MARTG_STORAGE_DIR = DATA_DIR / "tdl_martg"


def translate_error(raw: str, lang: str = "ru") -> str:
    """Translate technical English / tdl errors into Russian or English messages."""
    txt = (raw or "").strip()
    is_ru = (lang or "ru") == "ru"
    if not txt:
        return "Произошла неизвестная ошибка." if is_ru else "An unknown error occurred."
    low = txt.lower()

    if "used by another process" in low or "database is locked" in low:
        return (
            "База сессии временно занята другим фоновым процессом загрузки. Дождитесь его завершения или используйте отдельную сессию (QR / Desktop) в настройках."
            if is_ru else
            "Session database is temporarily locked by another process. Wait for it to finish or switch to the independent session in Settings."
        )
    m_fw = re.search(r"flood_wait_?(\d+)", low)
    if m_fw:
        return (
            f"Telegram временно ограничил частоту запросов. Подождите {m_fw.group(1)} сек."
            if is_ru else
            f"Telegram rate limit triggered. Wait {m_fw.group(1)}s."
        )
    if "password_hash_invalid" in low:
        return (
            "Неверный облачный пароль (2FA). Проверьте пароль и попробуйте снова."
            if is_ru else
            "Incorrect 2FA cloud password. Please check it and try again."
        )
    if "not authorized" in low or "auth_key_unregistered" in low or "session_revoked" in low:
        return (
            "Сессия Telegram не авторизована или была сброшена. Нажмите «Импорт из Telegram Desktop» или «Вход по QR» в настройках."
            if is_ru else
            "Telegram session is not authorized or was revoked. Use «Import from Telegram Desktop» or «QR Login» in Settings."
        )
    if "context deadline exceeded" in low or "timed out" in low or "timeout" in low:
        return (
            "Превышено время ожидания ответа от Telegram. Проверьте интернет или настройки прокси."
            if is_ru else
            "Connection to Telegram timed out. Check your internet connection or proxy settings."
        )
    if "connection refused" in low or "actively refused" in low or "10061" in low:
        return (
            "Подключение отклонено. Проверьте, запущен ли ваш прокси (например, TG WS Proxy) и верный ли порт."
            if is_ru else
            "Connection refused. Check that your local proxy (e.g., TG WS Proxy) is running and the port is correct."
        )
    if "no such host" in low or "getaddrinfo" in low:
        return (
            "Не удалось определить адрес сервера. Проверьте интернет-соединение или DNS."
            if is_ru else
            "Could not resolve server host. Check internet connection or DNS."
        )
    if "channel_private" in low or "chat_id_invalid" in low or "peer_id_invalid" in low or "failed to get peer" in low:
        return (
            "Чат или канал недоступен: возможно, неверный ID, канал приватный или вы в нём не состоите."
            if is_ru else
            "Chat or channel is unavailable: invalid ID, private channel, or you are not a member."
        )
    if "msg_id_invalid" in low or "message not found" in low:
        return "Сообщение не найдено или было удалено." if is_ru else "Message not found or was deleted."
    if "socks" in low and ("fail" in low or "error" in low or "eof" in low):
        return (
            f"Ошибка подключения через прокси ({txt[:140]}). Проверьте адрес, порт или тип прокси."
            if is_ru else
            f"Proxy connection error ({txt[:140]}). Check proxy address, port or type."
        )
    return txt


def natural_sort_key(text: str) -> List[Any]:
    parts = re.split(r"(\d+)", str(text or "").lower())
    return [int(p) if p.isdigit() else p for p in parts if p != ""]


def tdl_id_from_bot_chat_id(chat_id: str) -> str:
    s = str(chat_id or "").strip()
    if s.startswith("-100"):
        return s[4:]
    return s.lstrip("-")


def set_keep_awake(awake: bool) -> None:
    try:
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if awake else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def clean_ansi(text: str) -> str:
    return ANSI_RE.sub("", text).strip()


def parse_bytes_unit(value_str: str, unit_str: str) -> int:
    return int(round(parse_speed_to_bps(value_str, unit_str)))


def parse_speed_to_bps(value_str: str, unit_str: str) -> float:
    val = float(value_str)
    u = unit_str.lower()
    if u == "b":
        return val
    if u == "kb":
        return val * 1000.0
    if u == "kib":
        return val * 1024.0
    if u == "mb":
        return val * 1000.0 ** 2
    if u == "mib":
        return val * 1024.0 ** 2
    if u == "gb":
        return val * 1000.0 ** 3
    if u == "gib":
        return val * 1024.0 ** 3
    return val


def parse_eta_to_seconds(eta_str: str) -> Optional[int]:
    if not eta_str:
        return None
    total = 0.0
    matched = False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)(h|m|s)", eta_str.lower()):
        matched = True
        v = float(num)
        if unit == "h":
            total += v * 3600
        elif unit == "m":
            total += v * 60
        elif unit == "s":
            total += v
    return max(0, int(round(total))) if matched else None


def extract_size_from_raw(msg: Dict[str, Any]) -> int:
    for key in ("size", "file_size"):
        if msg.get(key):
            try:
                return int(msg[key])
            except (TypeError, ValueError):
                pass

    raw = msg.get("raw")
    if not isinstance(raw, dict):
        return 0

    media = raw.get("Media")
    if not isinstance(media, dict):
        return 0

    doc = media.get("Document")
    if isinstance(doc, dict) and doc.get("Size"):
        try:
            return int(doc["Size"])
        except (TypeError, ValueError):
            pass

    photo = media.get("Photo")
    if isinstance(photo, dict):
        sizes = photo.get("Sizes") or []
        best = 0
        for s in sizes:
            if isinstance(s, dict):
                try:
                    best = max(best, int(s.get("Size") or 0))
                except (TypeError, ValueError):
                    pass
        if best > 0:
            return best

    return 0


def sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" .")
    return cleaned[:64] or "Telegram"


def annotate_groups(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    multipart_stems: Dict[str, int] = {}
    for it in items:
        m = MULTIPART_RE.match(it["file"])
        if m:
            stem = m.group(1)
            multipart_stems[stem.lower()] = multipart_stems.get(stem.lower(), 0) + 1

    for it in items:
        fname = it["file"]
        m_part = MULTIPART_RE.match(fname)
        if m_part:
            it["group"] = m_part.group(1)
            it["group_type"] = "archive"
            continue

        m_main = ZIP_MAIN_RE.match(fname)
        if m_main and m_main.group(1).lower() in multipart_stems:
            it["group"] = m_main.group(1)
            it["group_type"] = "archive"
            continue

        gid = it.get("grouped_id")
        if gid:
            it["group"] = f"Альбом #{str(gid)[-5:]}"
            it["group_type"] = "album"
        else:
            it["group"] = ""
            it["group_type"] = ""

    return items


def _socks5_connect(proxy_host: str, proxy_port: int, dest_host: str, dest_port: int, user: str = "", password: str = "", timeout: float = 4.0) -> socket.socket:
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        if user:
            sock.sendall(b"\x05\x02\x00\x02")
        else:
            sock.sendall(b"\x05\x01\x00")
        resp = sock.recv(2)
        if len(resp) < 2 or resp[0] != 5:
            raise OSError("Некорректный ответ SOCKS5")
        method = resp[1]
        if method == 2 and user:
            u_b = user.encode("utf-8")
            p_b = (password or "").encode("utf-8")
            sock.sendall(bytes([1, len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            aresp = sock.recv(2)
            if len(aresp) < 2 or aresp[1] != 0:
                raise OSError("Неверный логин или пароль прокси")
        elif method != 0:
            raise OSError("Прокси требует авторизацию")

        try:
            ip_bytes = socket.inet_aton(dest_host)
            addr_part = b"\x01" + ip_bytes
        except OSError:
            hb = dest_host.encode("utf-8")
            addr_part = bytes([3, len(hb)]) + hb

        sock.sendall(b"\x05\x01\x00" + addr_part + struct.pack("!H", dest_port))
        reply = sock.recv(10)
        if len(reply) < 4 or reply[1] != 0:
            code = reply[1] if len(reply) > 1 else -1
            raise OSError(f"SOCKS5 отклонил подключение (код {code})")
        return sock
    except Exception:
        sock.close()
        raise


def _http_connect(proxy_host: str, proxy_port: int, dest_host: str, dest_port: int, user: str = "", password: str = "", timeout: float = 4.0) -> socket.socket:
    """Open an HTTP CONNECT tunnel to dest_host:dest_port without using system proxy."""
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        headers = [
            f"CONNECT {dest_host}:{dest_port} HTTP/1.1",
            f"Host: {dest_host}:{dest_port}",
            "Proxy-Connection: Keep-Alive",
        ]
        if user:
            tok = base64.b64encode(f"{user}:{password or ''}".encode("utf-8")).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {tok}")
        req = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("HTTP-прокси закрыл соединение при CONNECT")
            buf += chunk
            if len(buf) > 16384:
                raise OSError("Слишком длинный ответ HTTP-прокси")
        status_line = buf.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        if " 200 " not in f"{status_line} " and not status_line.startswith("HTTP/1.1 200") and not status_line.startswith("HTTP/1.0 200"):
            raise OSError(f"HTTP-прокси отклонил туннель ({status_line.strip()})")
        return sock
    except Exception:
        sock.close()
        raise


class Api:
    def __init__(self) -> None:
        self._window: Optional[webview.Window] = None
        self.settings: AppSettings = load_settings()
        self.history: List[HistoryItem] = load_history()

        self._lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._export_data: Optional[Dict[str, Any]] = None
        self._last_items: List[Dict[str, Any]] = []

        self._mtproto_bridge = MtprotoLocalBridge()
        self._last_tg_ping_ms: Optional[int] = None
        self._last_ping_at: str = ""

        self._dl_thread: Optional[threading.Thread] = None
        self._dl_proc: Optional[subprocess.Popen] = None
        self._dl_stopped = False
        self._swarm_stop_event = threading.Event()
        self._dl_heal_restart = False
        self._live_apply_restart = False
        self._dl_target_dir: Optional[Path] = None
        self._active_seq = 0
        self._overall_speed_ts = 0.0
        self._peak_speed_bps = 0.0
        self._ema_speed_bps = 0.0
        self._low_speed_since: Optional[float] = None
        self._last_tune_ts = 0.0
        self._tune_step = 0
        self._heal_count = 0
        self._last_disk_sync_ts = 0.0
        self._disk_mb_s_cache: Optional[float] = None
        self._last_bot_rec: Optional[Dict[str, Any]] = None
        self._shutting_down = False
        self._pending_unpack_ctx: Optional[Dict[str, Any]] = None
        self._win_hwnd: int = 0
        self._dl_state: Dict[str, Any] = self._empty_dl_state()

        self._qr_proc: Optional[ConPtyProcess] = None
        self._qr_state: Dict[str, Any] = {
            "active": False,
            "qr_text": "",
            "qr_matrix": None,
            "status": "",
            "needs_2fa": False,
            "done": False,
            "error": "",
        }

    def attach_window(self, window: webview.Window) -> None:
        self._window = window
        threading.Thread(target=self._init_win32_styles, daemon=True).start()

    def _get_hwnd(self) -> int:
        if self._win_hwnd:
            return self._win_hwnd
        try:
            native = getattr(self._window, "native", None)
            if native is not None and hasattr(native, "Handle"):
                hwnd = int(native.Handle.ToInt64())
                if hwnd:
                    self._win_hwnd = hwnd
                    return hwnd
        except Exception:
            pass
        try:
            hwnd = int(ctypes.windll.user32.FindWindowW(None, "MarTgDonwloader") or 0)
            if hwnd:
                self._win_hwnd = hwnd
                return hwnd
        except Exception:
            pass
        return 0

    def _init_win32_styles(self) -> None:
        for _ in range(12):
            time.sleep(0.25)
            hwnd = self._get_hwnd()
            if hwnd:
                try:
                    user32 = ctypes.windll.user32
                    GWL_STYLE = -16
                    WS_MINIMIZEBOX = 0x00020000
                    WS_SYSMENU = 0x00080000
                    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
                    if (style & WS_MINIMIZEBOX) != WS_MINIMIZEBOX:
                        user32.SetWindowLongW(hwnd, GWL_STYLE, style | WS_MINIMIZEBOX | WS_SYSMENU)
                except Exception:
                    pass
                return

    def _empty_dl_state(self) -> Dict[str, Any]:
        return {
            "active": False,
            "phase": "idle",
            "finished": False,
            "ok": False,
            "stopped": False,
            "message": "Готово к загрузке",
            "anomaly_alert": "",
            "started_at": 0.0,
            "elapsed_sec": 0,
            "total_bytes": 0,
            "downloaded_bytes": 0,
            "remaining_bytes": 0,
            "percent": 0.0,
            "speed_bps": 0.0,
            "eta_sec": None,
            "done_count": 0,
            "total_count": 0,
            "tasks": [],
            "logs": [],
            "unpack_active": False,
            "unpack_percent": 0.0,
            "unpack_stage": "",
            "unpack_file": "",
            "unpack_error": "",
            "unpack_dest": "",
            "unpack_needs_password": False,
            "swarm_active": False,
            "swarm_bots": [],
            "swarm_group_title": "",
        }

    # --- Languages / i18n ---
    def get_languages(self) -> Dict[str, Any]:
        LANGUAGES_DIR.mkdir(parents=True, exist_ok=True)
        langs: List[Dict[str, str]] = []
        dicts: Dict[str, Dict[str, str]] = {}
        sig_parts: List[str] = []

        for fp in sorted(LANGUAGES_DIR.glob("*.json")):
            try:
                st = fp.stat()
                raw = json.loads(fp.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    continue
                meta = raw.get("_meta") if isinstance(raw.get("_meta"), dict) else {}
                code = str(meta.get("code") or fp.stem).strip()
                name = str(meta.get("name") or fp.stem).strip()
                flat = {k: str(v) for k, v in raw.items() if k != "_meta" and isinstance(v, (str, int, float))}
                langs.append({"code": code, "name": name, "file": fp.name})
                dicts[code] = flat
                sig_parts.append(f"{fp.name}:{int(st.st_mtime_ns)}:{st.st_size}")
            except Exception:
                continue

        return {
            "languages": langs,
            "dicts": dicts,
            "dir": str(LANGUAGES_DIR),
            "sig": "|".join(sig_parts),
        }

    def open_languages_folder(self) -> bool:
        LANGUAGES_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(LANGUAGES_DIR))
        return True

    # --- Fonts ---
    def get_fonts(self) -> Dict[str, Any]:
        FONTS_DIR.mkdir(parents=True, exist_ok=True)
        exts = {".ttf", ".otf", ".woff", ".woff2"}
        custom: List[Dict[str, str]] = []
        sig_parts: List[str] = []
        for fp in sorted(FONTS_DIR.iterdir(), key=lambda p: p.name.lower()):
            if fp.is_file() and fp.suffix.lower() in exts:
                try:
                    st = fp.stat()
                    sig_parts.append(f"{fp.name}:{int(st.st_mtime_ns)}:{st.st_size}")
                except OSError:
                    pass
                custom.append({
                    "id": f"file:{fp.name}",
                    "name": fp.stem,
                    "file": fp.name,
                    "ext": fp.suffix.lower().lstrip("."),
                })
        return {"custom_fonts": custom, "dir": str(FONTS_DIR), "sig": "|".join(sig_parts)}

    def get_custom_font_data(self, filename: str) -> Dict[str, Any]:
        safe_name = Path(str(filename or "")).name
        if not safe_name:
            return {"ok": False, "error": "Invalid font filename"}
        fp = FONTS_DIR / safe_name
        if not fp.is_file():
            return {"ok": False, "error": f"Font file not found: {safe_name}"}
        ext = fp.suffix.lower()
        mime_map = {
            ".ttf": ("font/ttf", "truetype"),
            ".otf": ("font/otf", "opentype"),
            ".woff": ("font/woff", "woff"),
            ".woff2": ("font/woff2", "woff2"),
        }
        if ext not in mime_map:
            return {"ok": False, "error": "Unsupported font format"}
        mime, css_fmt = mime_map[ext]
        raw_b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
        return {
            "ok": True,
            "file": safe_name,
            "format": css_fmt,
            "data_url": f"data:{mime};base64,{raw_b64}",
        }

    def open_fonts_folder(self) -> bool:
        FONTS_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(FONTS_DIR))
        return True

    # --- Window Controls ---
    def trim_idle_memory(self) -> None:
        gc.collect()
        trim_process_memory()

    def window_minimize(self) -> None:
        hwnd = self._get_hwnd()
        if hwnd:
            try:
                # SW_MINIMIZE (6) enables smooth Windows DWM minimize/restore taskbar transition
                ctypes.windll.user32.ShowWindowAsync(hwnd, 6)
                self.trim_idle_memory()
                return
            except Exception:
                pass
        if self._window:
            self._window.minimize()
        self.trim_idle_memory()

    def window_toggle_maximize(self) -> bool:
        if not self._window:
            return False
        if getattr(self, "_is_max", False):
            self._window.restore()
            self._is_max = False
        else:
            self._window.maximize()
            self._is_max = True
        return self._is_max

    def shutdown(self) -> None:
        if getattr(self, "_shutting_down", False):
            return
        self._shutting_down = True
        self.stop_download()
        proc = getattr(self, "_dl_proc", None)
        if proc and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=2,
                )
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            self.cancel_qr_login()
        except Exception:
            pass
        try:
            self._mtproto_bridge.stop()
        except Exception:
            pass
        dl_t = getattr(self, "_dl_thread", None)
        if dl_t and dl_t.is_alive():
            try:
                dl_t.join(timeout=0.7)
            except Exception:
                pass
        set_keep_awake(False)

    def window_close(self) -> None:
        self.shutdown()
        if self._window:
            self._window.destroy()

    def _measure_disk_write_mbs(self, dl_dir: Path) -> Optional[float]:
        """Measure real sequential write + fsync throughput on the target download drive (8 MB probe)."""
        probe_dir = dl_dir if dl_dir.exists() else dl_dir.parent
        try:
            probe_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            return None
        probe_file = probe_dir / f".martg_disk_probe_{os.getpid()}.tmp"
        chunk = os.urandom(1024 * 1024)
        total_mb = 8
        try:
            t0 = time.perf_counter()
            with open(probe_file, "wb") as fh:
                for _ in range(total_mb):
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
            dur = max(0.005, time.perf_counter() - t0)
            mbs = round(total_mb / dur, 1)
            self._disk_mb_s_cache = mbs
            return mbs
        except Exception:
            return self._disk_mb_s_cache
        finally:
            try:
                probe_file.unlink(missing_ok=True)
            except OSError:
                pass

    # --- System Info & Speed Benchmark (Routes Web Traffic Through Proxy When Enabled) ---
    def get_system_info(self, measure_disk: bool = False) -> Dict[str, Any]:
        cpu_count = os.cpu_count() or 4
        ram_gb = get_ram_gb()
        dl_dir = Path(self.settings.download_dir)
        free_gb = 0.0
        try:
            check_dir = dl_dir if dl_dir.exists() else dl_dir.parent
            if check_dir.exists():
                free_gb = round(shutil.disk_usage(check_dir).free / (1024 ** 3), 1)
        except Exception:
            pass

        disk_mb_s = self._measure_disk_write_mbs(dl_dir) if measure_disk else self._disk_mb_s_cache

        ns_martg_exists = self._session_db_exists("martg")
        default_tdl_exists = self._session_db_exists("default")

        return {
            "cpu_count": cpu_count,
            "ram_gb": ram_gb,
            "free_disk_gb": free_gb,
            "disk_mb_s": disk_mb_s,
            "has_independent_session": ns_martg_exists,
            "has_default_session": default_tdl_exists,
            "active_session": self.settings.session_ns or "default",
        }

    def run_speed_benchmark(self, duration_sec: float = 8.5) -> Dict[str, Any]:
        with self._lock:
            if self._dl_state.get("active"):
                return {"ok": False, "skipped": True}

        sys_info = self.get_system_info(measure_disk=True)
        tg_ping_ms: Optional[int] = None
        mode = self.settings.proxy_mode
        host = (self.settings.proxy_host or "").strip()
        port = int(self.settings.proxy_port or 1080)

        # 1. Measure real latency to Telegram DC2 through active proxy
        try:
            if mode in ("socks5", "tgws") and host:
                t0 = time.perf_counter()
                s = _socks5_connect(
                    host, port, "149.154.167.50", 443,
                    self.settings.proxy_user or "",
                    self.settings.proxy_pass or "",
                    timeout=3.5,
                )
                s.close()
                tg_ping_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            elif mode == "http" and host:
                t0 = time.perf_counter()
                s = _http_connect(
                    host, int(self.settings.proxy_port or 8080), "149.154.167.50", 443,
                    self.settings.proxy_user or "",
                    self.settings.proxy_pass or "",
                    timeout=3.5,
                )
                s.close()
                tg_ping_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            elif mode == "mtproto" and host and self.settings.proxy_secret:
                tg_ping_ms = ping_mtproto_dc(
                    host, int(self.settings.proxy_port or 443),
                    self.settings.proxy_secret, dc_id=2, timeout=3.5,
                )
            else:
                t0 = time.perf_counter()
                with socket.create_connection(("149.154.167.50", 443), timeout=3.0):
                    tg_ping_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
        except Exception:
            tg_ping_ms = None

        # 2. Measure sustained ~8.5-10s channel speed (90th percentile near-peak Mbps)
        net_res = measure_sustained_channel_mbps(
            proxy_mode=mode,
            proxy_host=host,
            proxy_port=port,
            proxy_user=self.settings.proxy_user or "",
            proxy_pass=self.settings.proxy_pass or "",
            duration_sec=duration_sec,
        )
        measured_mbps = net_res.get("p90_mbps")
        peak_mbps = net_res.get("peak_mbps")
        recommendations = compute_bot_recommendations(
            measured_mbps,
            sys_info.get("disk_mb_s"),
            sys_info.get("cpu_count", 4),
            sys_info.get("ram_gb", 8.0),
        )
        self._last_bot_rec = recommendations

        if tg_ping_ms is not None:
            self._last_tg_ping_ms = tg_ping_ms
            self._last_ping_at = now_str()

        return {
            "ok": True,
            "measured_mbps": measured_mbps,
            "peak_mbps": peak_mbps,
            "tg_ping_ms": tg_ping_ms,
            "presets_est": {},
            "recommendations": recommendations,
            "sys_info": sys_info,
            "checked_at": now_str(),
        }

    def recommend_swarm_bot_count(self) -> Dict[str, Any]:
        """Run sustained ~8.5s speed & hardware probe and return Recommended / Maximum bot counts."""
        res = self.run_speed_benchmark(duration_sec=8.5)
        if not res.get("ok"):
            return res
        rec = res.get("recommendations") or {}
        configured = len([t for t in (self.settings.swarm_bots or []) if ":" in str(t)])
        return {
            **res,
            **rec,
            "configured_bots": configured,
        }

    # --- Init / Settings ---
    def get_init_state(self) -> Dict[str, Any]:
        return {
            "tdl_exists": TDL_EXE.exists(),
            "settings": asdict(self.settings),
            "presets": SPEED_PRESETS,
            "history": [asdict(h) for h in self.history],
            "sys_info": self.get_system_info(),
            "i18n": self.get_languages(),
            "fonts": self.get_fonts(),
            "proxy_pulse": self.get_network_pulse(),
            "app_version": APP_VERSION,
            "github_url": GITHUB_URL,
        }

    def save_settings_data(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        speed_live_changed = False
        with self._lock:
            is_dl_active = bool(self._dl_state.get("active"))
            is_unpacking = self._dl_state.get("phase") == "unpacking"
            if is_dl_active:
                locked_net_keys = {
                    "proxy_mode", "proxy", "proxy_host", "proxy_port",
                    "proxy_user", "proxy_pass", "proxy_secret", "session_ns",
                    "swarm_enabled", "swarm_bot_count", "swarm_group_invite",
                    "swarm_group_id", "swarm_group_tdl_id", "swarm_bots",
                }
                for k in locked_net_keys:
                    patch.pop(k, None)
                if not is_unpacking and any(k in patch for k in ("speed_preset", "threads", "limit", "pool")):
                    speed_live_changed = True

        data = asdict(self.settings)
        for k, v in patch.items():
            if k in data:
                data[k] = v

        # Auto-sync swarm_group_id if user pasted a raw numeric chat ID (-522... or -100...)
        raw_inv = str(patch.get("swarm_group_invite") or "").strip()
        if "swarm_group_invite" in patch:
            if re.fullmatch(r"-?\d{6,}", raw_inv):
                gid_norm = raw_inv if raw_inv.startswith("-") else f"-{raw_inv}"
                data["swarm_group_id"] = gid_norm
                data["swarm_group_tdl_id"] = tdl_id_from_bot_chat_id(gid_norm)
            elif raw_inv != (self.settings.swarm_group_invite or "").strip():
                # Clear cached ID so check_swarm_health_now re-discovers new group
                data["swarm_group_id"] = ""
                data["swarm_group_tdl_id"] = ""

        # Normalize swarm bot token list & keep swarm_bot_count valid for 2..N bots
        bots_list = [str(t).strip() for t in (data.get("swarm_bots") or []) if ":" in str(t).strip()]
        data["swarm_bots"] = bots_list
        cur_cnt = int(data.get("swarm_bot_count") or 0)
        if not bots_list:
            data["swarm_bot_count"] = 0
        elif "swarm_bots" in patch and cur_cnt <= 0:
            data["swarm_bot_count"] = len(bots_list)
        elif cur_cnt > len(bots_list):
            data["swarm_bot_count"] = len(bots_list)
        elif cur_cnt < 1:
            data["swarm_bot_count"] = len(bots_list)
        dl_dir = str(data.get("download_dir") or "").strip()
        if dl_dir:
            rec = [d for d in data.get("recent_dirs", []) if d != dl_dir]
            rec.insert(0, dl_dir)
            data["recent_dirs"] = rec[:6]

        self.settings = AppSettings(**data)
        save_settings(self.settings)
        proxy_keys = {"proxy_mode", "proxy_host", "proxy_port", "proxy_user", "proxy_pass", "proxy_secret"}
        if any(k in patch for k in proxy_keys):
            self._sync_proxy_runtime()

        if speed_live_changed:
            with self._lock:
                if self._dl_state.get("active") and not self._dl_stopped:
                    self._live_apply_restart = True
                    self._low_speed_since = None
                    self._dl_state["message"] = self._tr(
                        f"Применяем новые параметры скорости ({self.settings.threads}×{self.settings.limit})...",
                        f"Applying new speed settings ({self.settings.threads}×{self.settings.limit})...",
                    )
                    proc = self._dl_proc
                    if proc and proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
        return asdict(self.settings)

    def _sync_proxy_runtime(self) -> None:
        """Apply proxy settings immediately without restarting the launcher."""
        try:
            self._mtproto_bridge.stop()
            if self.settings.proxy_mode == "mtproto" and self.settings.proxy_host and self.settings.proxy_secret:
                self._mtproto_bridge.start(
                    self.settings.proxy_host.strip(),
                    int(self.settings.proxy_port or 443),
                    self.settings.proxy_secret,
                )
        except Exception:
            pass

    def pick_folder(self) -> Optional[str]:
        if not self._window:
            return None
        res = self._window.create_file_dialog(
            webview.FileDialog.FOLDER,
            directory=self.settings.download_dir if Path(self.settings.download_dir).exists() else "",
        )
        if res and len(res) > 0:
            chosen = str(res[0])
            self.save_settings_data({"download_dir": chosen})
            return chosen
        return None

    def pick_unpack_folder(self, current_dir: str = "") -> Optional[str]:
        if not self._window:
            return None
        base = Path(str(current_dir or self.settings.download_dir or ""))
        start_dir = str(base) if base.exists() else ""
        res = self._window.create_file_dialog(
            webview.FileDialog.FOLDER,
            directory=start_dir,
        )
        if res and len(res) > 0:
            return str(res[0])
        return None

    def open_folder(self, path_str: Optional[str] = None) -> bool:
        target = Path(path_str or self.settings.download_dir)
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))
        return True

    def get_clipboard_text(self) -> str:
        try:
            import tkinter as tk
            r = tk.Tk()
            r.withdraw()
            txt = r.clipboard_get()
            r.destroy()
            return str(txt)
        except Exception:
            return ""

    # --- Proxy Management (SOCKS5, HTTP, TG WS Proxy, MTProto) ---
    def parse_proxy_link(self, raw_link: str) -> Dict[str, Any]:
        s = (raw_link or "").strip()
        if not s:
            return {"ok": False, "error": "Вставьте ссылку прокси"}

        try:
            if s.startswith("tg://proxy") or "t.me/proxy" in s:
                parsed = urllib.parse.urlparse(s)
                qs = urllib.parse.parse_qs(parsed.query)
                server = (qs.get("server") or [""])[0]
                port = int((qs.get("port") or ["443"])[0])
                secret = (qs.get("secret") or [""])[0]
                if not server:
                    return {"ok": False, "error": "В ссылке не указан сервер"}
                return {"ok": True, "mode": "mtproto", "host": server, "port": port, "secret": secret}

            if s.startswith("tg://socks") or "t.me/socks" in s:
                parsed = urllib.parse.urlparse(s)
                qs = urllib.parse.parse_qs(parsed.query)
                server = (qs.get("server") or [""])[0]
                port = int((qs.get("port") or ["1080"])[0])
                user = (qs.get("user") or [""])[0]
                pw = (qs.get("pass") or [""])[0]
                return {"ok": True, "mode": "socks5", "host": server, "port": port, "user": user, "pass": pw}

            if "://" in s:
                parsed = urllib.parse.urlparse(s)
                scheme = parsed.scheme.lower()
                mode = "http" if scheme in ("http", "https") else "socks5"
                return {
                    "ok": True,
                    "mode": mode,
                    "host": parsed.hostname or "127.0.0.1",
                    "port": parsed.port or (8080 if mode == "http" else 1080),
                    "user": parsed.username or "",
                    "pass": parsed.password or "",
                }

            if ":" in s:
                host, port_s = s.rsplit(":", 1)
                return {"ok": True, "mode": "socks5", "host": host.strip(), "port": int(port_s.strip()), "user": "", "pass": ""}
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc))}

        return {"ok": False, "error": "Не распознан формат ссылки прокси"}

    def detect_tg_ws_proxy(self) -> Dict[str, Any]:
        return auto_detect_proxy("", self.settings.language or "ru")

    def _tr(self, ru: str, en: str) -> str:
        return ru if (self.settings.language or "ru") == "ru" else en

    def _record_ping(self, ms: int) -> int:
        self._last_tg_ping_ms = ms
        self._last_ping_at = now_str()
        return ms

    def get_network_pulse(self) -> Dict[str, Any]:
        return {
            "mode": self.settings.proxy_mode,
            "host": (self.settings.proxy_host or "").strip(),
            "port": int(self.settings.proxy_port or 0),
            "ping_ms": self._last_tg_ping_ms,
            "checked_at": self._last_ping_at,
        }

    def test_proxy_connection(self) -> Dict[str, Any]:
        lang = self.settings.language or "ru"
        mode = self.settings.proxy_mode
        if mode == "none":
            t0 = time.perf_counter()
            try:
                with socket.create_connection(("149.154.167.50", 443), timeout=3.5):
                    ms = self._record_ping(max(1, int(round((time.perf_counter() - t0) * 1000))))
                return {
                    "ok": True,
                    "ping_ms": ms,
                    "message": self._tr(
                        f"Прямое подключение к Telegram работает • пинг: {ms} мс",
                        f"Direct Telegram connection works • ping: {ms} ms",
                    ),
                }
            except Exception as exc:
                return {"ok": False, "error": self._tr(f"Нет прямого ответа от Telegram: {translate_error(str(exc), lang)}", f"No direct response from Telegram: {translate_error(str(exc), lang)}")}

        host = (self.settings.proxy_host or "").strip()
        port = int(self.settings.proxy_port or 0)
        if not host or port <= 0:
            return {"ok": False, "error": self._tr("Укажите корректный адрес и порт прокси.", "Enter a valid proxy host and port.")}

        try:
            if mode == "mtproto":
                ms = self._record_ping(ping_mtproto_dc(host, port, self.settings.proxy_secret, dc_id=2, timeout=4.5))
                return {
                    "ok": True,
                    "ping_ms": ms,
                    "message": self._tr(
                        f"MTProto подключён ({host}:{port}) • пинг до Telegram: {ms} мс",
                        f"MTProto connected ({host}:{port}) • Telegram ping: {ms} ms",
                    ),
                }

            if mode in ("tgws", "socks5"):
                t0 = time.perf_counter()
                s = _socks5_connect(
                    host, port, "149.154.167.50", 443,
                    self.settings.proxy_user or "",
                    self.settings.proxy_pass or "",
                    timeout=4.0,
                )
                s.close()
                ms = self._record_ping(max(1, int(round((time.perf_counter() - t0) * 1000))))
                return {
                    "ok": True,
                    "ping_ms": ms,
                    "message": self._tr(
                        f"Прокси подключён ({host}:{port}) • пинг до Telegram: {ms} мс",
                        f"Proxy connected ({host}:{port}) • Telegram ping: {ms} ms",
                    ),
                }

            if mode == "http":
                t0 = time.perf_counter()
                s = _http_connect(
                    host, port, "149.154.167.50", 443,
                    self.settings.proxy_user or "",
                    self.settings.proxy_pass or "",
                    timeout=4.0,
                )
                s.close()
                ms = self._record_ping(max(1, int(round((time.perf_counter() - t0) * 1000))))
                return {
                    "ok": True,
                    "ping_ms": ms,
                    "message": self._tr(
                        f"HTTP-прокси подключён ({host}:{port}) • пинг до Telegram: {ms} мс",
                        f"HTTP proxy connected ({host}:{port}) • Telegram ping: {ms} ms",
                    ),
                }

            return {"ok": False, "error": self._tr("Неизвестный режим прокси.", "Unknown proxy mode.")}
        except Exception as exc:
            err = translate_error(str(exc), lang)
            return {
                "ok": False,
                "error": self._tr(
                    f"Ошибка подключения к Telegram через {host}:{port}: {err}",
                    f"Failed to reach Telegram via {host}:{port}: {err}",
                ),
            }

    def refresh_ping(self) -> Dict[str, Any]:
        """Lightweight background ping to Telegram DC2 through current proxy settings."""
        mode = self.settings.proxy_mode
        host = (self.settings.proxy_host or "").strip()
        port = int(self.settings.proxy_port or 0)
        try:
            if mode == "none":
                t0 = time.perf_counter()
                with socket.create_connection(("149.154.167.50", 443), timeout=3.0):
                    ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            elif not host or port <= 0:
                return {**self.get_network_pulse(), "ok": False}
            elif mode == "mtproto":
                ms = ping_mtproto_dc(host, port, self.settings.proxy_secret, dc_id=2, timeout=3.5)
            elif mode in ("tgws", "socks5"):
                t0 = time.perf_counter()
                s = _socks5_connect(
                    host, port, "149.154.167.50", 443,
                    self.settings.proxy_user or "",
                    self.settings.proxy_pass or "",
                    timeout=3.5,
                )
                s.close()
                ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            elif mode == "http":
                t0 = time.perf_counter()
                s = _http_connect(
                    host, port, "149.154.167.50", 443,
                    self.settings.proxy_user or "",
                    self.settings.proxy_pass or "",
                    timeout=3.5,
                )
                s.close()
                ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            else:
                return {**self.get_network_pulse(), "ok": False}

            self._record_ping(ms)
            return {**self.get_network_pulse(), "ok": True}
        except Exception:
            return {**self.get_network_pulse(), "ok": False}

    def check_swarm_health_now(self) -> Dict[str, Any]:
        lang = self.settings.language or "ru"
        try:
            proxy_url = self._resolve_effective_proxy()
        except Exception:
            proxy_url = ""

        chats_hint: Optional[List[Dict[str, Any]]] = None
        gid = (self.settings.swarm_group_id or "").strip()
        if not gid:
            try:
                with self._lock:
                    idle = not self._dl_state.get("active")
                if idle:
                    lr = self.list_chats()
                    if lr.get("ok"):
                        chats_hint = lr.get("chats")
            except Exception:
                pass

        from swarm_downloader import check_swarm_health
        res = check_swarm_health(
            self.settings.swarm_bots,
            int(self.settings.swarm_bot_count or 0),
            gid,
            self.settings.swarm_group_invite,
            tdl_chats_hint=chats_hint,
            proxy_url=proxy_url,
            lang=lang,
        )
        new_gid = str(res.get("group_id") or "").strip()
        if new_gid and new_gid != gid:
            self.save_settings_data({
                "swarm_group_id": new_gid,
                "swarm_group_tdl_id": tdl_id_from_bot_chat_id(new_gid),
            })
        return res

    def _clean_subprocess_env(self) -> Dict[str, str]:
        """Strip external system/VPN proxy variables so traffic uses only our selected proxy (or direct)."""
        env = os.environ.copy()
        for k in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "ftp_proxy", "no_proxy",
            "TDL_PROXY",
        ):
            env.pop(k, None)
        return env

    def _resolve_effective_proxy(self) -> str:
        mode = self.settings.proxy_mode
        if mode == "none":
            self._mtproto_bridge.stop()
            return ""
        host = (self.settings.proxy_host or "127.0.0.1").strip()
        port = int(self.settings.proxy_port or 1080)
        if mode == "tgws":
            self._mtproto_bridge.stop()
            return f"socks5://{host}:{port}"
        if mode in ("socks5", "http"):
            self._mtproto_bridge.stop()
            auth = ""
            if self.settings.proxy_user:
                u = urllib.parse.quote(self.settings.proxy_user, safe="")
                p = urllib.parse.quote(self.settings.proxy_pass or "", safe="")
                auth = f"{u}:{p}@"
            scheme = "http" if mode == "http" else "socks5"
            return f"{scheme}://{auth}{host}:{port}"
        if mode == "mtproto":
            local_port = self._mtproto_bridge.start(host, port, self.settings.proxy_secret)
            return f"socks5://127.0.0.1:{local_port}"
        return ""

    def _session_db_exists(self, ns: Optional[str] = None) -> bool:
        """Check whether the exact session BoltDB/KV file (excluding logs/empty 32KB stubs) exists."""
        target_ns = (ns or self.settings.session_ns or "default").strip() or "default"
        try:
            if target_ns == "martg":
                db = MARTG_STORAGE_DIR / "martg"
                if db.is_file() and db.stat().st_size > 32768:
                    return True
                if MARTG_STORAGE_DIR.exists():
                    for p in MARTG_STORAGE_DIR.iterdir():
                        if p.is_file() and p.suffix.lower() != ".log" and p.stat().st_size > 32768:
                            return True
                return False

            tdl_home = Path.home() / ".tdl"
            for cand in (tdl_home / "data" / target_ns, tdl_home / "data.kv"):
                if cand.is_file() and cand.stat().st_size > 32768:
                    return True
        except OSError:
            pass
        return False

    @staticmethod
    def _is_session_auth_error(raw_err: str) -> bool:
        low = (raw_err or "").lower()
        markers = (
            "not authorized",
            "auth_key_unregistered",
            "session_revoked",
            "session_expired",
            "user_deactivated",
            "please login first",
            "unauthorized",
            "invalid session",
            "corrupt",
        )
        return any(m in low for m in markers)

    def check_session_auth(self, ns_override: str = "") -> Dict[str, Any]:
        """Verify live Telegram access for the active or requested session namespace."""
        lang = self.settings.language or "ru"
        ns = (ns_override or self.settings.session_ns or "default").strip() or "default"
        kind = "independent" if ns == "martg" else "shared"

        if not TDL_EXE.exists():
            return {
                "ok": False,
                "authorized": False,
                "status": "missing",
                "broken": True,
                "session_ns": ns,
                "kind": kind,
                "sys_info": self.get_system_info(),
                "error": self._tr("Нет активной сессии", "No active session"),
            }

        if not self._session_db_exists(ns):
            return {
                "ok": False,
                "authorized": False,
                "status": "missing",
                "broken": False,
                "session_ns": ns,
                "kind": kind,
                "sys_info": self.get_system_info(),
                "error": self._tr("Нет активной сессии", "No active session"),
            }

        with self._lock:
            if self._dl_state.get("active"):
                return {
                    "ok": True,
                    "authorized": True,
                    "status": "active",
                    "busy": True,
                    "session_ns": ns,
                    "kind": kind,
                    "sys_info": self.get_system_info(),
                    "message": self._tr("Сессия активна (идёт скачивание)", "Session active (download running)"),
                }

        cmd = [
            str(TDL_EXE), "chat", "ls", "-o", "json", "-f", "false",
            "--reconnect-timeout", "6s",
        ] + self._base_ns_flags(ns)
        try:
            proxy_url = self._resolve_effective_proxy()
            if proxy_url:
                cmd.extend(["--proxy", proxy_url])
        except Exception as exc:
            return {
                "ok": False,
                "authorized": False,
                "status": "broken",
                "broken": True,
                "session_ns": ns,
                "kind": kind,
                "sys_info": self.get_system_info(),
                "error": translate_error(str(exc), lang),
            }

        try:
            with self._db_lock:
                proc = self._run_tdl_short(cmd, timeout=16)
            if proc.returncode == 0:
                return {
                    "ok": True,
                    "authorized": True,
                    "status": "active",
                    "broken": False,
                    "session_ns": ns,
                    "kind": kind,
                    "sys_info": self.get_system_info(),
                    "message": (
                        self._tr("Доступ подтверждён • Отдельная сессия (MarTg)", "Access verified • Independent session (MarTg)")
                        if kind == "independent"
                        else self._tr("Доступ подтверждён • Прямая (общая с Telegram)", "Access verified • Direct (shared with Telegram)")
                    ),
                }
            combined = clean_ansi((proc.stderr or "") + "\n" + (proc.stdout or ""))
            return {
                "ok": False,
                "authorized": False,
                "status": "broken",
                "broken": True,
                "session_ns": ns,
                "kind": kind,
                "sys_info": self.get_system_info(),
                "error": self._tr("Нет активной сессии", "No active session"),
                "detail": translate_error(combined or "Session check failed", lang),
            }
        except Exception as exc:
            return {
                "ok": False,
                "authorized": False,
                "status": "broken",
                "broken": True,
                "session_ns": ns,
                "kind": kind,
                "sys_info": self.get_system_info(),
                "error": self._tr("Нет активной сессии", "No active session"),
                "detail": translate_error(str(exc), lang),
            }

    def _base_ns_flags(self, ns_override: Optional[str] = None) -> List[str]:
        ns = (ns_override or self.settings.session_ns or "default").strip() or "default"
        flags = ["-n", ns]
        if ns == "martg":
            MARTG_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
            flags.extend(["--storage", f"type=bolt,path={MARTG_STORAGE_DIR}"])
        return flags

    def _cleanup_zombie_tdl_if_safe(self) -> None:
        """Kill orphaned tdl.exe only when our app has no active download running."""
        with self._lock:
            if self._dl_state.get("active"):
                return
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "tdl.exe"],
                capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=5,
            )
            time.sleep(0.35)
        except Exception:
            pass

    def _run_tdl_short(self, cmd: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
        sub_env = self._clean_subprocess_env()
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=sub_env,
            creationflags=CREATE_NO_WINDOW,
            timeout=timeout,
        )
        combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
        if proc.returncode != 0 and "used by another process" in combined.lower():
            # Automatically recover from stale locked tdl.exe if no download is active
            with self._lock:
                dl_active = bool(self._dl_state.get("active"))
            if not dl_active:
                self._cleanup_zombie_tdl_if_safe()
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=sub_env,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=timeout,
                )
        return proc

    def import_desktop_session(self, passcode: str = "", user_id: str = "") -> Dict[str, Any]:
        """Import authorization directly from local Telegram Desktop (tdata), supporting multi-account selection."""
        lang = self.settings.language or "ru"
        if not TDL_EXE.exists():
            return {"ok": False, "error": self._tr("Модуль загрузки не найден", "Downloader engine not found")}
        with self._lock:
            if self._dl_state.get("active"):
                return {"ok": False, "error": self._tr("Сначала остановите текущую загрузку.", "Stop the active download first.")}

        self.cancel_qr_login()
        cmd = [str(TDL_EXE), "login", "-T", "desktop"] + self._base_ns_flags("martg")
        if passcode:
            cmd.extend(["-p", passcode])
        try:
            proxy_url = self._resolve_effective_proxy()
            if proxy_url:
                cmd.extend(["--proxy", proxy_url])
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc), lang)}

        proc: Optional[ConPtyProcess] = None
        chosen_uid = str(user_id or "").strip()
        try:
            with self._db_lock:
                proc = ConPtyProcess(cmd, env=self._clean_subprocess_env(), cols=120, rows=40)
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                buf = ""
                sent_choice = False
                deadline = time.time() + 30.0

                while time.time() < deadline:
                    chunk = proc.read_chunk(4096)
                    if not chunk:
                        break
                    buf += decoder.decode(chunk, final=False)
                    clean = ANSI_RE.sub("", buf)
                    low = clean.lower()

                    if "choose a user id" in low and not sent_choice:
                        # Give tdl a brief moment to print all user IDs in the list
                        time.sleep(0.18)
                        extra = proc.read_chunk(4096)
                        if extra:
                            buf += decoder.decode(extra, final=False)
                            clean = ANSI_RE.sub("", buf)
                        idx_prompt = clean.lower().rfind("choose a user id")
                        tail_txt = clean[idx_prompt:]
                        accounts = list(dict.fromkeys(re.findall(r"\b(\d{5,15})\b", tail_txt)))
                        if not chosen_uid:
                            proc.terminate()
                            return {
                                "ok": False,
                                "needs_user_choice": True,
                                "accounts": accounts,
                                "error": self._tr(
                                    "В Telegram Desktop найдено несколько аккаунтов. Выберите нужный ID:",
                                    "Multiple accounts found in Telegram Desktop. Choose a user ID:",
                                ),
                            }
                        proc.write_input(chosen_uid.encode("utf-8"))
                        time.sleep(0.12)
                        proc.write_input(b"\r")
                        sent_choice = True
                        buf = ""
                        continue

                    if "enter passcode" in low:
                        proc.terminate()
                        return {
                            "ok": False,
                            "needs_passcode": True,
                            "error": self._tr(
                                "Telegram Desktop защищён локальным код-паролем. Введите его ниже.",
                                "Telegram Desktop is locked with a local passcode. Enter it below.",
                            ),
                        }

                rc = proc.wait(3000)
            combined = clean_ansi(buf)
            low = combined.lower()
            if "passcode" in low and ("incorrect" in low or "invalid" in low or "required" in low or "empty" in low):
                return {"ok": False, "needs_passcode": True, "error": self._tr("Telegram Desktop защищён локальным код-паролем. Введите его ниже.", "Telegram Desktop is locked with a local passcode. Enter it below.")}
            if rc != 0:
                return {"ok": False, "error": translate_error(combined or f"Import failed ({rc})", lang)}
            self.save_settings_data({"session_ns": "martg"})
            return {"ok": True, "sys_info": self.get_system_info()}
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc), lang)}
        finally:
            if proc:
                try:
                    proc.close()
                except Exception:
                    pass

    # --- Independent QR Session Login (ConPTY + Separate BoltDB + Active Proxy) ---
    @staticmethod
    def _parse_qr_matrix(qr_lines: List[str]) -> Optional[List[List[int]]]:
        """Convert terminal half-block QR lines (█▀▄ ) into normalized square matrix (1=module, 0=bg)."""
        if not qr_lines:
            return None
        # Determine exact QR character width from the quiet-zone header line (or median row width)
        # avoiding ANSI/terminal wrap noise at line edges
        non_empty = [ln.rstrip() for ln in qr_lines if ln.strip()]
        if len(non_empty) < 12:
            return None

        # Strip common leading spaces across the block
        lead_spaces = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
        trimmed = [ln[lead_spaces:] for ln in non_empty]
        # Pure QR lines only contain block elements or spaces
        qr_chars = set(" \u2588\u2580\u2584")
        filtered = []
        for ln in trimmed:
            clean_ln = "".join(ch if ch in qr_chars else " " for ch in ln).rstrip()
            if clean_ln:
                filtered.append(clean_ln)
        if len(filtered) < 12:
            return None

        widths = sorted(len(ln) for ln in filtered)
        max_w = widths[len(widths) // 2]
        # Top & bottom rows with full-width █ / ▀ / ▄ reflect actual module width best
        dense_widths = [len(ln) for ln in filtered if any(c in ln for c in ("\u2588", "\u2580", "\u2584"))]
        if dense_widths:
            max_w = max(dense_widths)

        raw_rows: List[List[int]] = []
        for ln in filtered:
            padded = ln[:max_w].ljust(max_w, " ")
            top_row: List[int] = []
            bot_row: List[int] = []
            for ch in padded:
                if ch == "\u2588":
                    top_row.append(1)
                    bot_row.append(1)
                elif ch == "\u2580":
                    top_row.append(1)
                    bot_row.append(0)
                elif ch == "\u2584":
                    top_row.append(0)
                    bot_row.append(1)
                else:
                    top_row.append(0)
                    bot_row.append(0)
            raw_rows.append(top_row)
            raw_rows.append(bot_row)

        # Invert colors if terminal rendered white-on-black vs black-on-white quiet zone
        # Corner finder patterns inside QR always occupy corners -> after bounding crop, top row is dark finder edge
        # Find tight bounding box of dark vs light polarity that yields squarest matrix with finder at (0,0)
        def _crop(grid: List[List[int]]) -> List[List[int]]:
            h_g = len(grid)
            w_g = len(grid[0]) if h_g else 0
            r_idx = [r for r in range(h_g) if any(grid[r])]
            c_idx = [c for c in range(w_g) if any(grid[r][c] for r in range(h_g))]
            if not r_idx or not c_idx:
                return []
            r0, r1 = r_idx[0], r_idx[-1]
            c0, c1 = c_idx[0], c_idx[-1]
            return [row[c0:c1 + 1] for row in grid[r0:r1 + 1]]

        m_normal = _crop(raw_rows)
        m_inv = _crop([[1 - v for v in r] for r in raw_rows])

        def _score_finder(mat: List[List[int]]) -> Tuple[int, List[List[int]]]:
            if not mat or len(mat) < 21 or len(mat[0]) < 21:
                return (-999, mat)
            h_m, w_m = len(mat), len(mat[0])
            # Trim 1 empty bottom row caused by odd module height encoded in half-blocks
            if abs(h_m - w_m) == 1 and h_m > w_m and sum(mat[-1]) == 0:
                mat = mat[:-1]
                h_m -= 1
            # Force exact square by padding/clipping symmetric edge if off by 1 due to terminal cursor
            if abs(h_m - w_m) > 3:
                return (-500, mat)
            score = 0
            # Valid QR always has 7x7 Finder patterns at Top-Left, Top-Right, Bottom-Left:
            # Row 0 of each finder is 7 solid dark modules (sum >= 6)
            for rr, cc in ((0, 0), (0, w_m - 7), (h_m - 7, 0)):
                score += sum(mat[rr][cc:cc + 7])
                score += sum(mat[rr + 6][cc:cc + 7])
                # Center 3x3 box of finder is dark (mat[rr+3][cc+3] == 1)
                score += 4 if mat[rr + 3][cc + 3] == 1 else -4
                # Inner ring around center is light (mat[rr+1][cc+1] == 0)
                score += 3 if mat[rr + 1][cc + 1] == 0 else -3
            return (score, mat)

        s1, c1 = _score_finder(m_normal)
        s2, c2 = _score_finder(m_inv)
        chosen = c2 if s2 > s1 else c1
        if not chosen or len(chosen) < 21:
            return None

        # Normalize to exact square + 2-module quiet zone around all sides
        sz = max(len(chosen), len(chosen[0]))
        while len(chosen) < sz:
            chosen.append([0] * len(chosen[0]))
        for r in chosen:
            while len(r) < sz:
                r.append(0)
        chosen = [r[:sz] for r in chosen[:sz]]

        margin = 2
        out_w = sz + margin * 2
        out: List[List[int]] = [[0] * out_w for _ in range(margin)]
        for r in chosen:
            out.append(([0] * margin) + r + ([0] * margin))
        out.extend([[0] * out_w for _ in range(margin)])
        return out

    def start_qr_login(self) -> Dict[str, Any]:
        if not TDL_EXE.exists():
            return {"ok": False, "error": self._tr("Модуль загрузки не найден", "Engine binary not found")}
        self.cancel_qr_login()

        self._qr_state = {
            "active": True,
            "qr_text": "",
            "qr_matrix": None,
            "status": self._tr("Подключаемся и генерируем QR-код...", "Connecting and generating QR code..."),
            "needs_2fa": False,
            "done": False,
            "error": "",
        }
        threading.Thread(target=self._run_qr_login_thread, daemon=True).start()
        return {"ok": True}

    def get_qr_login_state(self) -> Dict[str, Any]:
        return dict(self._qr_state)

    def submit_qr_2fa(self, password: str) -> Dict[str, Any]:
        proc = self._qr_proc
        if proc and proc.poll() is None:
            try:
                proc.write_input((password + "\r\n").encode("utf-8"))
                self._qr_state["needs_2fa"] = False
                self._qr_state["error"] = ""
                self._qr_state["status"] = self._tr("Проверяем облачный пароль (2FA)...", "Verifying 2FA cloud password...")
                return {"ok": True}
            except Exception as exc:
                return {"ok": False, "error": translate_error(str(exc), self.settings.language or "ru")}
        return {"ok": False, "error": self._tr("Процесс входа не активен", "Login process is not active")}

    def cancel_qr_login(self) -> None:
        proc = self._qr_proc
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
        self._qr_proc = None
        self._qr_state["active"] = False

    def _run_qr_login_thread(self) -> None:
        lang = self.settings.language or "ru"
        cmd = [str(TDL_EXE), "login", "-T", "qr"] + self._base_ns_flags("martg")
        try:
            proxy_url = self._resolve_effective_proxy()
            if proxy_url:
                cmd.extend(["--proxy", proxy_url])
        except Exception as exc:
            self._qr_state["active"] = False
            self._qr_state["error"] = translate_error(str(exc), lang)
            return

        proc: Optional[ConPtyProcess] = None
        try:
            proc = ConPtyProcess(cmd, env=self._clean_subprocess_env(), cols=120, rows=70)
            self._qr_proc = proc
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            buf = ""

            while True:
                chunk = proc.read_chunk(4096)
                if not chunk:
                    break
                buf += decoder.decode(chunk, final=False)
                clean = ANSI_RE.sub("", buf)
                low = clean.lower()

                if "login successfully" in low:
                    self._qr_state["done"] = True
                    self._qr_state["active"] = False
                    self._qr_state["needs_2fa"] = False
                    self._qr_state["status"] = self._tr("Отдельная сессия успешно подключена!", "Independent session connected!")
                    self.save_settings_data({"session_ns": "martg"})
                    break

                if "2fa password" in low or "enter password" in low or "session_password_needed" in low:
                    self._qr_state["needs_2fa"] = True
                    self._qr_state["status"] = self._tr("Введите облачный пароль (2FA)", "Enter your 2FA cloud password")
                    buf = ""
                    continue

                # Extract latest complete QR frame rendered in ConPTY
                frames = re.split(r"\x1B\[(?:2J|H|\d*A)", buf)
                candidate_text = ANSI_RE.sub("", frames[-1] if frames else clean)
                qr_lines = [ln for ln in candidate_text.splitlines() if any(ch in ln for ch in ("█", "▀", "▄"))]
                if len(qr_lines) < 12:
                    qr_lines = [ln for ln in clean.splitlines() if any(ch in ln for ch in ("█", "▀", "▄"))]
                if len(qr_lines) >= 12:
                    block: List[str] = []
                    for ln in reversed(qr_lines):
                        if block and abs(len(ln.strip()) - len(block[-1].strip())) > 6:
                            break
                        block.append(ln)
                    block.reverse()
                    matrix = self._parse_qr_matrix(block)
                    if matrix:
                        self._qr_state["qr_matrix"] = matrix
                    self._qr_state["qr_text"] = "\n".join(block)
                    self._qr_state["status"] = self._tr(
                        "Отсканируйте QR в Telegram: Настройки → Устройства → Подключить",
                        "Scan QR in Telegram: Settings → Devices → Link Desktop Device",
                    )
                    buf = ""

            rc = proc.wait(3000)
            if not self._qr_state["done"] and self._qr_state["active"]:
                self._qr_state["active"] = False
                if rc != 0:
                    self._qr_state["error"] = translate_error(clean_ansi(buf) or f"Login failed ({rc})", lang)
        except Exception as exc:
            self._qr_state["active"] = False
            self._qr_state["error"] = translate_error(str(exc), lang)
        finally:
            if proc:
                try:
                    proc.close()
                except Exception:
                    pass
            if self._qr_proc is proc:
                self._qr_proc = None

    # --- Chats & Export (Serialized via _db_lock to prevent BoltDB lock errors) ---
    def list_chats(self) -> Dict[str, Any]:
        lang = self.settings.language or "ru"
        if not TDL_EXE.exists():
            return {"ok": False, "error": self._tr(f"Модуль загрузки не найден: {TDL_EXE}", f"Downloader engine missing: {TDL_EXE}"), "chats": []}

        with self._lock:
            if self._dl_state.get("active"):
                return {
                    "ok": False,
                    "error": self._tr(
                        "Во время активного скачивания список чатов в той же сессии недоступен. Дождитесь завершения или остановите загрузку.",
                        "Chat list is unavailable while downloading on the same session. Wait or stop the download first.",
                    ),
                    "chats": [],
                }

        cmd = [str(TDL_EXE), "chat", "ls", "-o", "json"] + self._base_ns_flags()
        try:
            proxy_url = self._resolve_effective_proxy()
            if proxy_url:
                cmd.extend(["--proxy", proxy_url])
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc), lang), "chats": []}

        try:
            with self._db_lock:
                proc = self._run_tdl_short(cmd, timeout=45)
            if proc.returncode != 0:
                raw_err = clean_ansi(proc.stderr or proc.stdout or self._tr("Не удалось получить список чатов", "Failed to fetch chat list"))
                return {
                    "ok": False,
                    "session_broken": self._is_session_auth_error(raw_err),
                    "error": translate_error(raw_err, lang),
                    "chats": [],
                }
            raw = proc.stdout.strip()
            data = json.loads(raw) if raw else []
            chats = []
            for c in data:
                cid = str(c.get("id") or "")
                name = str(c.get("visible_name") or c.get("title") or c.get("username") or cid)
                chats.append({
                    "id": cid,
                    "name": name,
                    "type": str(c.get("type") or "chat"),
                    "username": str(c.get("username") or ""),
                })
            return {"ok": True, "chats": chats}
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc)), "chats": []}

    def export_messages(self, mode: str, chat_id: str, count: int) -> Dict[str, Any]:
        if not TDL_EXE.exists():
            return {"ok": False, "error": f"Модуль загрузки не найден: {TDL_EXE}"}

        with self._lock:
            if self._dl_state.get("active"):
                return {
                    "ok": False,
                    "error": "Сейчас идёт загрузка — дождитесь завершения или остановите её перед обновлением списка.",
                }

        count = max(1, min(5000, int(count)))
        chat_id = (chat_id or "").strip()
        if mode == "chat" and not chat_id:
            return {"ok": False, "error": "Укажите ID чата или выберите его в «Мои чаты»."}

        self.save_settings_data({
            "last_source_mode": mode,
            "last_chat_id": chat_id if mode == "chat" else self.settings.last_chat_id,
            "last_export_count": count,
        })

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        out_path = DATA_DIR / "last_export.json"
        if out_path.exists():
            try:
                out_path.unlink()
            except OSError:
                pass

        cmd = [
            str(TDL_EXE),
            "chat",
            "export",
            "-T", "last",
            "-i", str(count),
            "--with-content",
            "--raw",
            "-o", str(out_path),
        ] + self._base_ns_flags()
        if mode == "chat" and chat_id:
            cmd.extend(["-c", chat_id])

        try:
            proxy_url = self._resolve_effective_proxy()
            if proxy_url:
                cmd.extend(["--proxy", proxy_url])
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc))}

        try:
            with self._db_lock:
                proc = self._run_tdl_short(cmd, timeout=120)
            if proc.returncode != 0:
                raw_err = clean_ansi(proc.stderr or proc.stdout or "Ошибка получения сообщений")
                return {
                    "ok": False,
                    "session_broken": self._is_session_auth_error(raw_err),
                    "error": translate_error(raw_err, self.settings.language or "ru"),
                }
            if not out_path.exists():
                return {"ok": False, "error": "В последних сообщениях не найдено файлов."}

            export_data = json.loads(out_path.read_text(encoding="utf-8", errors="replace"))
            messages = export_data.get("messages") or []

            dl_dir = self._resolve_target_dir(mode, chat_id)
            existing = self._scan_existing_files(dl_dir)

            parsed: List[Dict[str, Any]] = []
            for m in messages:
                fname = m.get("file") or ""
                if not fname:
                    continue
                msg_id = m.get("id")
                size = extract_size_from_raw(m)
                raw_obj = m.get("raw") if isinstance(m.get("raw"), dict) else {}
                grouped_id = raw_obj.get("GroupedID") or 0
                on_disk = any(n.endswith(f"_{fname.lower()}") or n == fname.lower() for n in existing)

                parsed.append({
                    "id": msg_id,
                    "file": fname,
                    "size": size,
                    "date": int(m.get("date") or 0),
                    "text": (m.get("text") or "").strip(),
                    "grouped_id": grouped_id,
                    "on_disk": on_disk,
                })

            annotate_groups(parsed)
            with self._lock:
                self._export_data = export_data
                self._last_items = parsed

            return {"ok": True, "items": parsed, "target_dir": str(dl_dir)}
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc))}

    def refresh_disk_status(self, mode: str, chat_id: str) -> List[Dict[str, Any]]:
        dl_dir = self._resolve_target_dir(mode, chat_id)
        existing = self._scan_existing_files(dl_dir)
        with self._lock:
            for it in self._last_items:
                fname = it["file"].lower()
                it["on_disk"] = any(n.endswith(f"_{fname}") or n == fname for n in existing)
            return [dict(it) for it in self._last_items]

    def _scan_existing_files(self, dl_dir: Path) -> set[str]:
        names: set[str] = set()
        if dl_dir.exists():
            try:
                for p in dl_dir.iterdir():
                    if p.is_file() and not p.name.endswith(".tmp"):
                        names.add(p.name.lower())
            except OSError:
                pass
        return names

    def _resolve_target_dir(self, mode: str, source_label: str) -> Path:
        base = Path(self.settings.download_dir)
        if not self.settings.subfolder_by_source:
            return base
        if mode == "saved":
            sub = "Избранное"
        elif mode == "links":
            sub = "Ссылки"
        else:
            sub = sanitize_folder_name(self.settings.last_chat_name or source_label or "Chat")
        return base / sub

    # --- Archives Check / Unpack & Downloads ---
    def inspect_selected_archives(self, mode: str, chat_id: str, selected_ids: List[Any]) -> Dict[str, Any]:
        """Inspect selected files for archives, missing split parts, disk space, and extractors."""
        lang = self.settings.language or "ru"
        id_set = set(selected_ids or [])
        with self._lock:
            all_items = list(self._last_items)
        sel_items = [it for it in all_items if it["id"] in id_set]
        dl_dir = self._resolve_target_dir(mode, chat_id or "")
        free_bytes = 0
        try:
            check_dir = dl_dir if dl_dir.exists() else Path(self.settings.download_dir)
            if not check_dir.exists():
                check_dir = check_dir.parent
            if check_dir.exists():
                free_bytes = shutil.disk_usage(check_dir).free
        except OSError:
            pass
        return inspect_archives(sel_items, all_items=all_items, disk_free_bytes=free_bytes, lang=lang)

    def _set_unpack_progress(self, pct: float, cur_file: str, stage: str) -> None:
        with self._lock:
            st = self._dl_state
            st["unpack_active"] = True
            st["unpack_percent"] = float(pct)
            st["unpack_file"] = str(cur_file or "")
            st["unpack_stage"] = str(stage or "")
            if stage:
                st["message"] = str(stage)

    def _run_manual_unpack_thread(self, target: HistoryItem, delete_sources: bool, unpack_dir: str, password: str = "") -> None:
        lang = self.settings.language or "ru"
        src_dir = Path(target.download_dir)
        dest_root = Path(unpack_dir) if unpack_dir.strip() else src_dir
        self._pending_unpack_ctx = {
            "target_dir": str(src_dir),
            "files": list(target.files),
            "delete_sources": bool(delete_sources),
            "unpack_dir": str(unpack_dir or ""),
        }
        try:
            ures = unpack_archives_in_dir(
                src_dir,
                target.files,
                delete_sources=delete_sources,
                lang=lang,
                log_cb=self._append_log,
                unpack_dir=Path(unpack_dir) if unpack_dir.strip() else None,
                progress_cb=self._set_unpack_progress,
                password=password,
            )
            ok = bool(ures.get("ok"))
            needs_pwd = bool(ures.get("needs_password"))
            u_err = str(ures.get("error") or "; ".join(ures.get("warnings") or []))
            dest_list = ures.get("dest_folders") or []
            final_dest = str(dest_list[-1] if dest_list else dest_root)
            if ok and not u_err:
                msg = self._tr("Архивы успешно распакованы", "Archives extracted successfully")
            elif ok and u_err:
                msg = self._tr(f"Распаковано с ошибками: {u_err}", f"Extracted with errors: {u_err}")
            else:
                msg = self._tr(f"Ошибка распаковки: {u_err}", f"Extraction failed: {u_err}")
            with self._lock:
                st = self._dl_state
                st["active"] = False
                st["phase"] = "idle"
                st["finished"] = True
                st["ok"] = ok
                st["unpack_active"] = False
                st["unpack_percent"] = 100.0 if ok else float(st.get("unpack_percent") or 0.0)
                st["unpack_stage"] = msg
                st["unpack_error"] = u_err
                st["unpack_needs_password"] = needs_pwd
                st["unpack_dest"] = final_dest
                st["message"] = msg
        except Exception as exc:
            err_s = str(exc)
            msg = self._tr(f"Ошибка распаковки: {err_s}", f"Extraction failed: {err_s}")
            with self._lock:
                st = self._dl_state
                st["active"] = False
                st["phase"] = "idle"
                st["finished"] = True
                st["ok"] = False
                st["unpack_active"] = False
                st["unpack_stage"] = msg
                st["unpack_error"] = err_s
                st["unpack_needs_password"] = False
                st["message"] = msg

    def unpack_history_item(self, item_id: str, delete_sources: bool = False, unpack_dir: str = "", password: str = "") -> Dict[str, Any]:
        """Manually unpack archives belonging to a history entry in background with live progress."""
        target = next((h for h in self.history if h.id == item_id), None)
        if not target:
            return {"ok": False, "error": self._tr("Запись не найдена.", "History entry not found.")}

        with self._lock:
            if self._dl_state.get("active") or (self._dl_thread and self._dl_thread.is_alive()):
                return {"ok": False, "error": self._tr("Дождитесь завершения текущей операции.", "Wait for the current operation to finish.")}
            dest_preview = str(Path(unpack_dir) if str(unpack_dir or "").strip() else Path(target.download_dir))
            init_stage = self._tr("Подготовка к распаковке...", "Preparing extraction...")
            self._dl_state = {
                **self._empty_dl_state(),
                "active": True,
                "phase": "unpacking",
                "started_at": time.time(),
                "message": init_stage,
                "unpack_active": True,
                "unpack_percent": 0.0,
                "unpack_stage": init_stage,
                "unpack_dest": dest_preview,
                "unpack_needs_password": False,
            }

        t = threading.Thread(
            target=self._run_manual_unpack_thread,
            args=(target, bool(delete_sources), str(unpack_dir or ""), str(password or "")),
            daemon=True,
        )
        t.start()
        return {"ok": True, "async": True}

    def retry_unpack_with_password(self, password: str = "") -> Dict[str, Any]:
        """Retry extracting the latest archive batch using user-supplied decryption password."""
        ctx = self._pending_unpack_ctx
        if not ctx:
            return {"ok": False, "error": self._tr("Нет ожидающего архива для распаковки.", "No pending archive to extract.")}
        pwd = str(password or "")
        if not pwd:
            return {"ok": False, "error": self._tr("Введите пароль архива.", "Enter the archive password.")}
        dummy_item = HistoryItem(
            id="retry",
            timestamp="",
            source_type="",
            source_label="",
            files=list(ctx.get("files") or []),
            download_dir=str(ctx.get("target_dir") or self.settings.download_dir),
        )
        with self._lock:
            if self._dl_state.get("active") or (self._dl_thread and self._dl_thread.is_alive()):
                return {"ok": False, "error": self._tr("Дождитесь завершения текущей операции.", "Wait for the current operation to finish.")}
            unpack_d = str(ctx.get("unpack_dir") or "")
            dest_preview = unpack_d if unpack_d.strip() else dummy_item.download_dir
            init_stage = self._tr("Распаковка с паролем...", "Extracting with password...")
            self._dl_state = {
                **self._empty_dl_state(),
                "active": True,
                "phase": "unpacking",
                "started_at": time.time(),
                "message": init_stage,
                "unpack_active": True,
                "unpack_percent": 0.0,
                "unpack_stage": init_stage,
                "unpack_dest": dest_preview,
                "unpack_needs_password": False,
            }
        t = threading.Thread(
            target=self._run_manual_unpack_thread,
            args=(dummy_item, bool(ctx.get("delete_sources", False)), str(ctx.get("unpack_dir") or ""), pwd),
            daemon=True,
        )
        t.start()
        return {"ok": True, "async": True}

    def start_download(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if self._dl_thread and self._dl_thread.is_alive():
                return {"ok": False, "error": "Загрузка уже выполняется."}

        mode = payload.get("mode", "saved")
        history_id = str(uuid.uuid4())[:8]

        try:
            proxy_url = self._resolve_effective_proxy()
        except Exception as exc:
            return {"ok": False, "error": translate_error(str(exc))}

        if mode == "links":
            links = [ln.strip() for ln in (payload.get("links") or []) if ln.strip()]
            if not links:
                return {"ok": False, "error": "Укажите хотя бы одну ссылку t.me/..."}
            target_dir = Path(payload.get("target_dir") or self._resolve_target_dir("links", "Ссылки"))
            tasks = []
            for idx, ln in enumerate(links):
                m_id = re.search(r"/(\d+)(?:\?|$)", ln)
                tid = int(m_id.group(1)) if m_id else (9000000 + idx)
                tasks.append({
                    "key": str(tid),
                    "id": tid,
                    "name": ln,
                    "total_bytes": 0,
                    "downloaded_bytes": 0,
                    "remaining_bytes": 0,
                    "percent": 0.0,
                    "speed_bps": 0.0,
                    "eta_sec": None,
                    "status": "queued",
                    "order": idx,
                    "started_order": 0,
                    "active_bots": [],
                })
            meta = {
                "history_id": history_id,
                "mode": "links",
                "source_type": "Ссылки",
                "source_label": f"{len(links)} ссыл.",
                "links": links,
                "target_dir": str(target_dir),
                "files": links,
                "total_size": 0,
                "proxy_url": proxy_url,
                "export_payload": None,
                "auto_unpack": bool(payload.get("auto_unpack", False)),
                "delete_after_unpack": bool(payload.get("delete_after_unpack", False)),
                "unpack_dir": str(payload.get("unpack_dir") or "").strip(),
                "unpack_password": str(payload.get("unpack_password") or ""),
            }
        else:
            snapshot_payload = payload.get("snapshot_payload")
            if snapshot_payload:
                export_payload = snapshot_payload
                selected_items = payload.get("snapshot_items") or []
                target_dir = Path(payload.get("target_dir") or self.settings.download_dir)
                src_type = payload.get("source_type") or "Архив"
                src_label = payload.get("source_label") or "Продолжение"
            else:
                selected_ids = list(payload.get("selected_ids") or [])
                if not selected_ids or not self._export_data:
                    return {"ok": False, "error": "Выберите хотя бы один файл для скачивания."}
                id_set = set(selected_ids)
                selected_items = [it for it in self._last_items if it["id"] in id_set]
                if not selected_items:
                    return {"ok": False, "error": "Не найдены выбранные файлы."}
                chat_id = str(payload.get("chat_id") or "")
                target_dir = self._resolve_target_dir(mode, chat_id)
                src_type = "Избранное" if mode == "saved" else "Чат"
                src_label = "Избранное" if mode == "saved" else (self.settings.last_chat_name or chat_id or "Чат")
                filtered_msgs = [
                    {
                        "id": m.get("id"),
                        "type": m.get("type", "message"),
                        "file": m.get("file", ""),
                    }
                    for m in (self._export_data.get("messages") or [])
                    if m.get("id") in id_set
                ]
                export_payload = {"id": self._export_data.get("id"), "messages": filtered_msgs}

            selected_items.sort(key=lambda x: natural_sort_key(str(x.get("file") or "")))
            tasks = []
            for idx, it in enumerate(selected_items):
                tasks.append({
                    "key": str(it["id"]),
                    "id": it["id"],
                    "name": it["file"],
                    "total_bytes": int(it["size"]),
                    "downloaded_bytes": 0,
                    "remaining_bytes": int(it["size"]),
                    "percent": 0.0,
                    "speed_bps": 0.0,
                    "eta_sec": None,
                    "status": "queued",
                    "order": idx,
                    "started_order": 0,
                    "active_bots": [],
                })
            meta = {
                "history_id": history_id,
                "mode": "export",
                "source_type": src_type,
                "source_label": src_label,
                "target_dir": str(target_dir),
                "files": [it["file"] for it in selected_items],
                "total_size": sum(int(it["size"]) for it in selected_items),
                "proxy_url": proxy_url,
                "export_payload": export_payload,
                "snapshot_items": [{"id": it["id"], "file": it["file"], "size": int(it["size"])} for it in selected_items],
                "auto_unpack": bool(payload.get("auto_unpack", False)),
                "delete_after_unpack": bool(payload.get("delete_after_unpack", False)),
                "unpack_dir": str(payload.get("unpack_dir") or "").strip(),
                "unpack_password": str(payload.get("unpack_password") or ""),
            }

        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        snap_path = SNAPSHOTS_DIR / f"{history_id}.json"
        snap_data = {
            "mode": meta["mode"],
            "source_type": meta["source_type"],
            "source_label": meta["source_label"],
            "target_dir": meta["target_dir"],
            "links": meta.get("links") or [],
            "export_payload": meta.get("export_payload"),
            "snapshot_items": meta.get("snapshot_items") or [],
        }
        snap_path.write_text(json.dumps(snap_data, ensure_ascii=False), encoding="utf-8")

        with self._lock:
            self._dl_stopped = False
            self._swarm_stop_event.clear()
            self._dl_heal_restart = False
            self._live_apply_restart = False
            self._dl_target_dir = target_dir
            self._active_seq = 0
            self._overall_speed_ts = 0.0
            self._peak_speed_bps = 0.0
            self._ema_speed_bps = 0.0
            self._low_speed_since = None
            self._last_tune_ts = 0.0
            self._tune_step = 0
            self._heal_count = 0
            self._last_disk_sync_ts = 0.0
            self._dl_state = {
                **self._empty_dl_state(),
                "active": True,
                "phase": "downloading",
                "message": self._tr("Подключение к серверам Telegram...", "Connecting to Telegram servers..."),
                "started_at": time.time(),
                "total_bytes": meta["total_size"],
                "remaining_bytes": meta["total_size"],
                "total_count": len(tasks),
                "tasks": tasks,
            }

        self._dl_thread = threading.Thread(
            target=self._run_download_thread,
            args=(meta,),
            daemon=True,
        )
        self._dl_thread.start()
        return {"ok": True}

    def resume_history_item(self, item_id: str) -> Dict[str, Any]:
        snap_path = SNAPSHOTS_DIR / f"{item_id}.json"
        if not snap_path.exists():
            return {"ok": False, "error": "Для этой записи нет данных для докачки (создана в старой версии)."}
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": f"Ошибка чтения данных загрузки: {translate_error(str(exc))}"}

        return self.start_download({
            "mode": snap.get("mode", "export"),
            "links": snap.get("links") or [],
            "target_dir": snap.get("target_dir") or self.settings.download_dir,
            "source_type": snap.get("source_type") or "Продолжение",
            "source_label": snap.get("source_label") or "",
            "snapshot_payload": snap.get("export_payload"),
            "snapshot_items": snap.get("snapshot_items") or [],
        })

    def stop_download(self) -> bool:
        with self._lock:
            self._dl_stopped = True
            self._swarm_stop_event.set()
            proc = self._dl_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return True

    def get_download_state(self, include_logs: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self._dl_state["active"]:
                cur_phase = self._dl_state.get("phase")
                if self._dl_target_dir and cur_phase not in ("unpacking", "swarm", "swarm_prep", "finalizing"):
                    self._sync_disk_files_locked(self._dl_target_dir)
                self._check_anomalies_locked()
                if cur_phase not in ("unpacking", "swarm", "swarm_prep", "finalizing"):
                    self._recompute_aggregates_locked()
            st = dict(self._dl_state)
            if st["active"] and st["started_at"]:
                st["elapsed_sec"] = int(time.time() - st["started_at"])
            st["tasks"] = [dict(t) for t in self._dl_state["tasks"]]
            st["logs"] = list(self._dl_state["logs"][-120:]) if include_logs else []
            st["proxy_pulse"] = self.get_network_pulse()
            return st

    def _check_anomalies_locked(self) -> None:
        st = self._dl_state
        if st.get("phase") in ("swarm", "swarm_prep"):
            return
        if st.get("phase") in ("unpacking", "finalizing"):
            st["anomaly_alert"] = ""
            return
        now = time.time()
        elapsed = now - st["started_at"] if st["started_at"] else 0.0
        spd = float(st.get("speed_bps") or 0.0)
        rem_b = int(st.get("remaining_bytes") or 0)

        if spd > 0:
            self._ema_speed_bps = spd if self._ema_speed_bps <= 0 else (0.25 * spd + 0.75 * self._ema_speed_bps)
        if spd > self._peak_speed_bps:
            self._peak_speed_bps = spd

        if elapsed < 12.0:
            st["anomaly_alert"] = ""
            return

        # Skip speed recovery near tail / disk flush (>= 90% when nearly done)
        pct = float(st.get("percent") or 0.0)
        if pct >= 90.0 and st.get("done_count", 0) >= max(0, st.get("total_count", 1) - 1):
            self._low_speed_since = None
            st["anomaly_alert"] = ""
            return

        is_stalled = spd < 150_000
        eff_spd = self._ema_speed_bps if self._ema_speed_bps > 0 else spd
        is_peak_drop = (
            self.settings.realtime_speed_opt
            and self._peak_speed_bps >= 3_000_000
            and eff_spd < self._peak_speed_bps * 0.62
            and rem_b > 20_000_000
        )
        is_big_drop = self._peak_speed_bps > 3_500_000 and spd < self._peak_speed_bps * 0.14

        if is_stalled or is_big_drop or is_peak_drop:
            if self._low_speed_since is None:
                self._low_speed_since = now
            low_dur = now - self._low_speed_since
            cooldown_ok = (now - self._last_tune_ts) >= 22.0

            if low_dur >= 8.0:
                if is_stalled:
                    st["anomaly_alert"] = self._tr(
                        f"Низкая скорость ({int(low_dur)} сек) — готовим переподключение потоков...",
                        f"Low speed ({int(low_dur)}s) — preparing stream reconnect...",
                    )
                elif is_peak_drop:
                    st["anomaly_alert"] = self._tr(
                        f"Скорость снизилась с пика {self._peak_speed_bps / 1e6:.1f} до {eff_spd / 1e6:.1f} МБ/с — оптимизируем...",
                        f"Throughput dropped from {self._peak_speed_bps / 1e6:.1f} peak to {eff_spd / 1e6:.1f} MB/s — optimizing...",
                    )

            should_opt = (
                self.settings.realtime_speed_opt
                and is_peak_drop
                and low_dur >= 10.0
                and cooldown_ok
                and self._heal_count < 4
            )
            should_heal = (
                self.settings.auto_heal_stall
                and (is_stalled or is_big_drop)
                and low_dur >= 18.0
                and cooldown_ok
                and self._heal_count < 4
            )

            if (should_opt or should_heal) and not self._dl_heal_restart and not self._dl_stopped:
                self._dl_heal_restart = True
                self._heal_count += 1
                self._last_tune_ts = now
                self._low_speed_since = None
                self._ema_speed_bps = 0.0

                if should_opt:
                    # Adaptive profiles balanced to clear Telegram DC/proxy throttling
                    base_t = max(4, int(self.settings.threads or 8))
                    base_l = max(1, int(self.settings.limit or 4))
                    profiles = [
                        (min(16, max(10, base_t + 4)), min(3, max(2, base_l)), 32),
                        (max(6, base_t), 2, 24),
                        (12, 3, 32),
                        (base_t, base_l, max(16, int(self.settings.pool or 16))),
                    ]
                    nt, nl, np = profiles[self._tune_step % len(profiles)]
                    self._tune_step += 1
                    self.settings.threads = nt
                    self.settings.limit = nl
                    self.settings.pool = np
                    st["anomaly_alert"] = self._tr(
                        f"Авто-ускорение #{self._heal_count}: переключение потоков ({nt}×{nl}, пул {np})...",
                        f"Auto-boost #{self._heal_count}: tuning streams ({nt}×{nl}, pool {np})...",
                    )
                else:
                    st["anomaly_alert"] = self._tr(
                        f"Перезапуск соединения #{self._heal_count} для восстановления скорости...",
                        f"Restarting connection #{self._heal_count} to restore speed...",
                    )

                proc = self._dl_proc
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
        else:
            self._low_speed_since = None
            st["anomaly_alert"] = ""

    def _sync_disk_files_locked(self, dl_dir: Path, force: bool = False) -> None:
        if not dl_dir.exists():
            return
        now = time.time()
        if not force and (now - self._last_disk_sync_ts) < 0.30:
            return
        self._last_disk_sync_ts = now

        try:
            entries = [p for p in dl_dir.iterdir() if p.is_file()]
        except OSError:
            return

        tmp_map: Dict[str, int] = {}
        done_names = set()
        for p in entries:
            nl = p.name.lower()
            if nl.endswith(".tmp"):
                try:
                    tmp_map[nl] = p.stat().st_size
                except OSError:
                    tmp_map[nl] = 0
            else:
                done_names.add(nl)

        for t in self._dl_state["tasks"]:
            tid = t["id"]
            fname_low = t["name"].lower()
            matched_tmp_size: Optional[int] = None
            for nl, sz in tmp_map.items():
                if f"_{tid}_" in nl or nl.endswith(f"_{fname_low}.tmp") or nl == f"{fname_low}.tmp":
                    matched_tmp_size = sz
                    break
            is_tmp = matched_tmp_size is not None
            is_done = any(f"_{tid}_" in n or n.endswith(f"_{fname_low}") or n == fname_low for n in done_names)
            if is_tmp and t["status"] == "queued":
                t["status"] = "downloading"
                t["last_prog_ts"] = now
                if not t.get("started_order"):
                    self._active_seq += 1
                    t["started_order"] = self._active_seq
            elif is_done and not is_tmp and t["status"] in ("queued", "downloading", "writing"):
                t["status"] = "done"
                t["percent"] = 100.0
                if t["total_bytes"] > 0:
                    t["downloaded_bytes"] = t["total_bytes"]
                    t["remaining_bytes"] = 0
                t["speed_bps"] = 0.0
                t["eta_sec"] = 0
            elif is_tmp and t["status"] == "downloading":
                stalled_at_end = t.get("percent", 0.0) >= 88.0 and (
                    t.get("speed_bps", 0.0) < 80_000 or (now - t.get("last_prog_ts", now)) >= 1.4
                )
                near_complete = t.get("percent", 0.0) >= 97.0
                if stalled_at_end or near_complete:
                    t["status"] = "writing"
                    t["speed_bps"] = 0.0
                    t["eta_sec"] = 0

    def _export_group_messages(self, group_tdl_id: str, limit: int, proxy_url: str, raw: bool = False) -> List[Dict[str, Any]]:
        """Export latest messages from Swarm buffer group using user's tdl session."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        out_path = DATA_DIR / "swarm_group_probe.json"
        if out_path.exists():
            try:
                out_path.unlink()
            except OSError:
                pass
        cmd = [
            str(TDL_EXE), "chat", "export",
            "-c", str(group_tdl_id),
            "-T", "last",
            "-i", str(max(1, limit)),
            "-o", str(out_path),
        ] + self._base_ns_flags()
        if raw:
            cmd.append("--raw")
        if proxy_url:
            cmd.extend(["--proxy", proxy_url])

        with self._db_lock:
            proc = self._run_tdl_short(cmd, timeout=40)
        if proc.returncode != 0 or not out_path.exists():
            return []
        try:
            data = json.loads(out_path.read_text(encoding="utf-8-sig"))
            return list(data.get("messages") or [])
        except Exception:
            return []
        finally:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _extract_msg_size(m: Dict[str, Any]) -> int:
        raw = m.get("raw") if isinstance(m.get("raw"), dict) else {}
        media = raw.get("Media") or raw.get("media") or {}
        doc = media.get("Document") or media.get("document") or {}
        if isinstance(doc, dict) and doc.get("Size"):
            return int(doc.get("Size") or 0)
        if isinstance(doc, dict) and doc.get("size"):
            return int(doc.get("size") or 0)
        return 0

    def _update_migrated_group_ids(self, new_gid: str) -> None:
        """Persist migrated Swarm group IDs even while a download is active."""
        tdl_id = tdl_id_from_bot_chat_id(new_gid)
        self.settings.swarm_group_id = new_gid
        self.settings.swarm_group_tdl_id = tdl_id
        save_settings(self.settings)

    def _reset_swarm_fallback_state(self) -> None:
        with self._lock:
            st = self._dl_state
            st["phase"] = "downloading"
            st["swarm_active"] = False
            st["swarm_bots"] = []
            st["swarm_group_title"] = ""
            st["message"] = self._tr("Подключение к серверам Telegram...", "Connecting to Telegram servers...")

    def _try_swarm_download(self, meta: Dict[str, Any], dl_dir: Path) -> Optional[Tuple[bool, bool, str]]:
        """Attempt multi-bot Swarm download through buffer group. Returns None to seamlessly fallback to tdl."""
        if not self.settings.swarm_enabled:
            return None
        all_tokens = [t.strip() for t in (self.settings.swarm_bots or []) if ":" in t.strip()]
        raw_count = int(self.settings.swarm_bot_count or 0)
        bot_count = min(len(all_tokens), raw_count if raw_count > 0 else len(all_tokens))
        use_tokens = all_tokens[:bot_count]
        if not use_tokens or not TDL_EXE.exists():
            return None

        lang = self.settings.language or "ru"
        proxy_url = str(meta.get("proxy_url") or "")

        from swarm_downloader import BotSwarmCoordinator, SwarmTarget, check_swarm_health, tdl_id_from_bot_chat_id

        # Resolve / verify active bots and handle basic -> supergroup migration automatically
        gid = (self.settings.swarm_group_id or "").strip()
        health = check_swarm_health(
            use_tokens, len(use_tokens), gid,
            self.settings.swarm_group_invite,
            proxy_url=proxy_url, lang=lang,
        )
        new_gid = str(health.get("group_id") or "").strip()
        if new_gid and new_gid != gid:
            self._update_migrated_group_ids(new_gid)
            gid = new_gid
        group_tdl_id = tdl_id_from_bot_chat_id(gid)
        if not gid or not group_tdl_id:
            return None

        ready_tokens = [
            tok for tok, b in zip(use_tokens, health.get("bots") or [])
            if b.get("ok") and b.get("can_read")
        ]
        if not ready_tokens:
            if health.get("needs_admin_hint"):
                self._append_log(self._tr(
                    "Боты в группе-буфере ещё не видят пересланные файлы (назначьте их администраторами группы или отключите Group Privacy в @BotFather) — качаем напрямую основным аккаунтом...",
                    "Swarm bots cannot read forwarded messages in buffer group yet (make bots Admins or disable Group Privacy in @BotFather) — falling back to direct download...",
                ))
            else:
                self._append_log(self._tr(
                    "Рой ботов недоступен — переключаемся на прямое скачивание...",
                    "Bot Swarm unavailable — falling back to direct download...",
                ))
            return None

        # Warn cleanly if active bot count exceeds recommended/safe capacity (ISP/CPU/disk)
        rec = self._last_bot_rec
        if rec is None:
            sys_now = self.get_system_info(measure_disk=False)
            rec = compute_bot_recommendations(
                None, sys_now.get("disk_mb_s"), sys_now.get("cpu_count", 4), sys_now.get("ram_gb", 8.0)
            )
        max_safe = int(rec.get("max_bots") or 10)
        rec_safe = int(rec.get("recommended_bots") or 4)
        swarm_lag_warn = ""
        if len(ready_tokens) > max_safe:
            swarm_lag_warn = self._tr(
                f"Ботов слишком много ({len(ready_tokens)} при рек. {rec_safe} / макс. {max_safe}): возможны лаги интернета и высокий пинг. Не советуем держать открытыми Discord и онлайн-игры.",
                f"Too many bots ({len(ready_tokens)} vs rec {rec_safe} / max {max_safe}): internet lag & ping spikes likely. Close Discord and online games.",
            )
            self._append_log(f"⚠ {swarm_lag_warn}")

        with self._lock:
            tasks = list(self._dl_state["tasks"])
            pending_tasks = []
            for idx, t in enumerate(tasks):
                fname = str(t.get("name") or f"file_{t['id']}")
                clean_fname = Path(fname).name if ("/" in fname or "\\" in fname) else fname
                cand = dl_dir / clean_fname
                expected_sz = int(t.get("total_bytes") or 0)
                if self.settings.skip_same and expected_sz > 0 and cand.exists() and cand.stat().st_size == expected_sz:
                    t["status"] = "done"
                    t["percent"] = 100.0
                    t["downloaded_bytes"] = expected_sz
                    t["remaining_bytes"] = 0
                    continue
                pending_tasks.append((idx, t, clean_fname))

            if not pending_tasks:
                self._recompute_aggregates_locked()
                return True, False, self._tr("Все файлы уже скачаны (пропущены)", "All files already present (skipped)")

            self._dl_state["phase"] = "swarm_prep"
            self._dl_state["swarm_active"] = True
            self._dl_state["swarm_group_title"] = health.get("group_title") or "Swarm"
            self._dl_state["anomaly_alert"] = swarm_lag_warn
            self._dl_state["message"] = self._tr(
                f"Запуск ботов ({len(ready_tokens)}) внутри приложения...",
                f"Starting {len(ready_tokens)} bots inside app...",
            )

        def _on_swarm_progress(snap: Dict[str, Any]) -> None:
            with self._lock:
                st = self._dl_state
                st["swarm_bots"] = snap.get("swarm_bots") or []
                file_updates = snap.get("files") or []
                if not file_updates:
                    return
                st["speed_bps"] = float(snap.get("total_speed_bps") or 0.0)
                for f_upd in file_updates:
                    t_i = f_upd["task_idx"]
                    if 0 <= t_i < len(st["tasks"]):
                        t = st["tasks"][t_i]
                        t["status"] = f_upd["status"]
                        if f_upd["total_bytes"] > 0:
                            t["total_bytes"] = f_upd["total_bytes"]
                        t["downloaded_bytes"] = f_upd["downloaded_bytes"]
                        t["remaining_bytes"] = max(0, int(t["total_bytes"]) - int(t["downloaded_bytes"]))
                        t["percent"] = f_upd["percent"]
                        t["active_bots"] = f_upd["active_bots"]

                tasks_now = st["tasks"]
                tot_b = sum(int(x.get("total_bytes") or 0) for x in tasks_now)
                done_b = sum(int(x.get("downloaded_bytes") or 0) for x in tasks_now)
                rem_b = max(0, tot_b - done_b)
                st["total_bytes"] = tot_b
                st["downloaded_bytes"] = done_b
                st["remaining_bytes"] = rem_b
                st["done_count"] = sum(1 for x in tasks_now if x["status"] == "done")
                st["percent"] = round((done_b / tot_b) * 100.0, 1) if tot_b > 0 else round(
                    sum(float(x.get("percent") or 0.0) for x in tasks_now) / max(1, len(tasks_now)), 1
                )
                st["eta_sec"] = int(rem_b / st["speed_bps"]) if (st["speed_bps"] > 0 and rem_b > 0) else (0 if st["done_count"] == len(tasks_now) else None)

                writing = [x["name"] for x in tasks_now if x["status"] == "writing"]
                active = [x["name"] for x in tasks_now if x["status"] == "downloading"]
                active_bot_cnt = sum(1 for b in st["swarm_bots"] if b.get("status") == "downloading")
                if writing and active:
                    st["phase"] = "swarm"
                    st["message"] = self._tr(
                        f"Рой ({active_bot_cnt} ботов): {active[0]} • Запись: {writing[0]}",
                        f"Swarm ({active_bot_cnt} bots): {active[0]} • Writing: {writing[0]}",
                    )
                elif writing:
                    st["phase"] = "finalizing"
                    st["message"] = self._tr(
                        f"Запись на диск и проверка: {writing[0]}",
                        f"Writing & verifying on disk: {writing[0]}",
                    )
                elif active:
                    st["phase"] = "swarm"
                    st["message"] = self._tr(
                        f"Рой ({active_bot_cnt} ботов): {active[0]}",
                        f"Swarm ({active_bot_cnt} bots): {active[0]}",
                    )

        # Stage 1: Launch & connect all bots INSIDE the app FIRST before moving/forwarding files
        coord = BotSwarmCoordinator(
            tokens=ready_tokens,
            group_id=gid,
            targets=None,
            proxy_url=proxy_url,
            auto_clean=bool(self.settings.swarm_auto_clean),
            distribution_mode=str(self.settings.swarm_mode or "spread"),
            lang=lang,
            stop_event=self._swarm_stop_event,
            progress_cb=_on_swarm_progress,
            log_cb=self._append_log,
        )
        coord.start_background()
        connected_cnt = coord.wait_connected(timeout=12.0)

        if self._dl_stopped:
            coord.abort()
            coord.wait_finished()
            return False, True, self._tr("Загрузка остановлена и сохранена в историю", "Download stopped and saved to history")

        if connected_cnt == 0:
            coord.abort()
            coord.wait_finished()
            self._append_log(self._tr("Боты не смогли подключиться — качаем напрямую...", "Bots could not connect — falling back to direct download..."))
            self._reset_swarm_fallback_state()
            return None

        self._append_log(self._tr(
            f"Боты запущены ({connected_cnt}/{len(ready_tokens)} онлайн). Подготовка файлов...",
            f"Bots started ({connected_cnt}/{len(ready_tokens)} online). Preparing files...",
        ))

        try:
            targets: List[SwarmTarget] = []
            rem_pool: List[Tuple[int, Dict[str, Any], str]] = []
            used_names: Set[str] = set()
            clean_after = bool(self.settings.swarm_auto_clean)

            export_chat_id = str((meta.get("export_payload") or {}).get("id") or "").strip().lstrip("-")
            already_in_swarm_group = (
                meta["mode"] == "export"
                and export_chat_id
                and export_chat_id in (group_tdl_id, gid.lstrip("-"), gid.replace("-100", ""))
            )

            if already_in_swarm_group:
                # Files are already inside the Swarm buffer group — assign directly without re-forwarding!
                clean_after = False
                for t_idx, task_dict, clean_fname in pending_tasks:
                    dest_name = clean_fname or f"{task_dict['id']}.bin"
                    if dest_name.lower() in used_names:
                        dest_name = f"{task_dict['id']}_{dest_name}"
                    used_names.add(dest_name.lower())
                    targets.append(SwarmTarget(
                        task_idx=t_idx,
                        task_key=str(task_dict["key"]),
                        msg_id=int(task_dict["id"]),
                        filename=dest_name,
                        dest_path=dl_dir / dest_name,
                        total_bytes=int(task_dict.get("total_bytes") or 0),
                    ))
            else:
                with self._lock:
                    self._dl_state["message"] = self._tr(
                        f"Пересылка файлов в группу для {connected_cnt} ботов...",
                        f"Forwarding files to group for {connected_cnt} bots...",
                    )

                base_msgs = self._export_group_messages(group_tdl_id, 1, proxy_url, raw=False)
                baseline_id = max((int(m.get("id") or 0) for m in base_msgs), default=0)

                fwd_cmd = [
                    str(TDL_EXE), "forward",
                    "--mode", "direct",
                    "--single",
                    "--to", group_tdl_id,
                    "--silent",
                ] + self._base_ns_flags()
                if proxy_url:
                    fwd_cmd.extend(["--proxy", proxy_url])

                fwd_file = DATA_DIR / "swarm_forward.json"
                if meta["mode"] == "export":
                    DATA_DIR.mkdir(parents=True, exist_ok=True)
                    if meta.get("export_payload"):
                        fwd_file.write_text(json.dumps(meta["export_payload"], ensure_ascii=False), encoding="utf-8")
                    fwd_cmd.extend(["--from", str(fwd_file)])
                else:
                    for ln in (meta.get("links") or []):
                        fwd_cmd.extend(["--from", ln])

                self._append_log(self._tr(
                    f"Пересылка {len(pending_tasks)} файл(ов) в группу роя ({group_tdl_id})...",
                    f"Forwarding {len(pending_tasks)} file(s) to Swarm group ({group_tdl_id})...",
                ))
                with self._db_lock:
                    fwd_proc = subprocess.Popen(
                        fwd_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=self._clean_subprocess_env(),
                        creationflags=CREATE_NO_WINDOW,
                    )
                    with self._lock:
                        self._dl_proc = fwd_proc
                    out_txt, _ = fwd_proc.communicate()
                    with self._lock:
                        self._dl_proc = None

                if self._dl_stopped:
                    coord.abort()
                    coord.wait_finished()
                    return False, True, self._tr("Загрузка остановлена и сохранена в историю", "Download stopped and saved to history")

                if fwd_proc.returncode != 0 or (out_txt and ("chat_forwards_restricted" in out_txt.lower() or "protected" in out_txt.lower())):
                    self._append_log(self._tr(
                        "Быстрая пересылка в группу недоступна (канал защищён от копирования) — качаем напрямую основным аккаунтом...",
                        "Direct group forward unavailable (protected chat) — falling back to direct download...",
                    ))
                    coord.abort()
                    coord.wait_finished()
                    self._reset_swarm_fallback_state()
                    return None

                probe_cnt = min(1000, len(pending_tasks) * 2 + 12)
                recent_msgs = self._export_group_messages(group_tdl_id, probe_cnt, proxy_url, raw=True)
                new_msgs = sorted(
                    [m for m in recent_msgs if int(m.get("id") or 0) > baseline_id],
                    key=lambda x: int(x.get("id") or 0),
                )
                if not new_msgs:
                    self._append_log(self._tr(
                        "Пересланные файлы не найдены в группе — качаем напрямую...",
                        "Forwarded files not found in group — falling back to direct download...",
                    ))
                    coord.abort()
                    coord.wait_finished()
                    self._reset_swarm_fallback_state()
                    return None

                rem_pool = list(pending_tasks)
                for gm in new_msgs:
                    g_id = int(gm.get("id") or 0)
                    g_file = str(gm.get("file") or "").strip()
                    g_size = self._extract_msg_size(gm)

                    match_pos: Optional[int] = None
                    if g_file:
                        for p_i, (_, t, cfn) in enumerate(rem_pool):
                            if cfn.lower() == g_file.lower() and (g_size <= 0 or int(t.get("total_bytes") or 0) in (0, g_size)):
                                match_pos = p_i
                                break
                        if match_pos is None:
                            for p_i, (_, t, cfn) in enumerate(rem_pool):
                                if cfn.lower() == g_file.lower() or g_file.lower() in cfn.lower():
                                    match_pos = p_i
                                    break
                    if match_pos is None and rem_pool and len(new_msgs) == len(pending_tasks):
                        match_pos = 0
                    if match_pos is None:
                        continue

                    t_idx, task_dict, clean_fname = rem_pool.pop(match_pos)
                    dest_name = clean_fname or g_file or f"{task_dict['id']}.bin"
                    if dest_name.lower() in used_names:
                        dest_name = f"{task_dict['id']}_{dest_name}"
                    used_names.add(dest_name.lower())

                    tot_b = g_size if g_size > 0 else int(task_dict.get("total_bytes") or 0)
                    if tot_b > 0 and task_dict.get("total_bytes", 0) <= 0:
                        task_dict["total_bytes"] = tot_b
                        task_dict["remaining_bytes"] = tot_b

                    targets.append(SwarmTarget(
                        task_idx=t_idx,
                        task_key=str(task_dict["key"]),
                        msg_id=g_id,
                        filename=dest_name,
                        dest_path=dl_dir / dest_name,
                        total_bytes=tot_b,
                    ))

            if not targets:
                coord.abort()
                coord.wait_finished()
                self._reset_swarm_fallback_state()
                return None

            # Stage 2: Explicitly assign targets & chunks to pre-started bots
            with self._lock:
                self._dl_state["phase"] = "swarm"
                self._dl_state["swarm_active"] = True
                self._dl_state["message"] = self._tr(
                    f"Боты получили задания ({len(targets)} файл., {connected_cnt} ботов)...",
                    f"Bots assigned ({len(targets)} file(s), {connected_cnt} bots)...",
                )
            self._append_log(self._tr(
                f"Распределение по рою: {len(targets)} файл(ов) передано {connected_cnt} активным ботам (без дублирования чанков).",
                f"Swarm dispatch: assigned {len(targets)} file(s) across {connected_cnt} active bots (zero duplicate chunks).",
            ))

            coord.submit_targets(targets, auto_clean=clean_after)
            swarm_res = coord.wait_finished()
        except Exception as exc:
            coord.abort()
            coord.wait_finished()
            self._append_log(f"Swarm error: {exc}")
            self._reset_swarm_fallback_state()
            return None

        if self._dl_stopped:
            return False, True, self._tr("Загрузка остановлена и сохранена в историю", "Download stopped and saved to history")

        if swarm_res.get("ok") and not rem_pool:
            return True, False, self._tr(
                f"Все файлы скачаны роем ({connected_cnt} ботов)",
                f"All files downloaded via Swarm ({connected_cnt} bots)",
            )

        if swarm_res.get("ok") and rem_pool:
            rem_ids = {t["id"] for _, t, _ in rem_pool}
            if meta["mode"] == "export" and meta.get("export_payload"):
                meta["export_payload"] = {
                    "id": meta["export_payload"].get("id"),
                    "messages": [m for m in (meta["export_payload"].get("messages") or []) if m.get("id") in rem_ids],
                }
            self._append_log(self._tr(
                f"Оставшиеся {len(rem_pool)} файл(ов) докачиваем основным аккаунтом...",
                f"Downloading remaining {len(rem_pool)} file(s) via user account...",
            ))
            self._reset_swarm_fallback_state()
            return None

        err_count = int(swarm_res.get("failed") or 0)
        reason_txt = str(swarm_res.get("reason") or "").strip()
        if err_count == len(targets) and reason_txt == "bots_cannot_read_group":
            self._append_log(self._tr(
                "Боты не смогли прочитать сообщения в группе-буфере — переключаемся на прямое скачивание...",
                "Bots could not read messages in buffer group — falling back to direct download...",
            ))
            self._reset_swarm_fallback_state()
            return None

        err_msg = self._tr(
            f"Рой завершился с ошибкой ({err_count} файл.)",
            f"Swarm finished with errors ({err_count} file(s))",
        )
        if reason_txt and reason_txt not in ("stopped",):
            err_msg = f"{err_msg}: {translate_error(reason_txt)}"
        return False, False, err_msg

    def _build_dl_cmd(self, meta: Dict[str, Any], dl_dir: Path, force_continue: bool = False) -> List[str]:
        cmd: List[str] = [
            str(TDL_EXE),
            "dl",
            "--disable-progress-ps",
            "--reconnect-timeout", "0",
            "-t", str(self.settings.threads),
            "-l", str(self.settings.limit),
            "--pool", str(self.settings.pool),
            "-d", str(dl_dir),
        ] + self._base_ns_flags()

        if self.settings.auto_continue or force_continue:
            cmd.append("--continue")
        if self.settings.skip_same or force_continue:
            cmd.append("--skip-same")
        if self.settings.takeout:
            cmd.append("--takeout")
        if meta.get("proxy_url"):
            cmd.extend(["--proxy", meta["proxy_url"]])

        if meta["mode"] == "export":
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            export_file = DATA_DIR / "selected_export.json"
            if not export_file.exists() or not force_continue:
                export_file.write_text(
                    json.dumps(meta["export_payload"], ensure_ascii=False),
                    encoding="utf-8",
                )
            cmd.extend(["-f", str(export_file)])
        else:
            for ln in meta["links"]:
                cmd.extend(["-u", ln])
            if self.settings.group_links:
                cmd.append("--group")
        return cmd

    def _run_download_thread(self, meta: Dict[str, Any]) -> None:
        dl_dir = Path(meta["target_dir"])
        dl_dir.mkdir(parents=True, exist_ok=True)
        set_keep_awake(True)

        ok = False
        stopped = False
        final_msg = ""
        db_retried = False
        is_restarted = False

        try:
            swarm_outcome = self._try_swarm_download(meta, dl_dir)
            if swarm_outcome is not None:
                ok, stopped, final_msg = swarm_outcome
            else:
                with self._db_lock:
                    while True:
                        with self._lock:
                            self._dl_heal_restart = False
                            self._live_apply_restart = False
                            if self._dl_stopped:
                                break
                            for t in self._dl_state["tasks"]:
                                if t["status"] in ("downloading", "writing"):
                                    t["speed_bps"] = 0.0

                        cmd = self._build_dl_cmd(meta, dl_dir, force_continue=is_restarted)
                        self._append_log(f"Запуск потока ({self.settings.threads}×{self.settings.limit}, пул {self.settings.pool})...")
                        proc = subprocess.Popen(
                            cmd,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            bufsize=0,
                            env=self._clean_subprocess_env(),
                            creationflags=CREATE_NO_WINDOW | HIGH_PRIORITY_CLASS,
                        )
                        with self._lock:
                            self._dl_proc = proc

                        assert proc.stdout is not None
                        fd = proc.stdout.fileno()
                        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                        buf = ""
                        last_raw_tail = ""

                        while True:
                            chunk = os.read(fd, 4096)
                            if not chunk:
                                tail = decoder.decode(b"", final=True)
                                if tail:
                                    buf += tail
                                last_raw_tail = clean_ansi(buf)
                                self._process_output_buffer(buf, flush=True)
                                break

                            buf += decoder.decode(chunk, final=False)
                            buf = self._process_output_buffer(buf, flush=False)

                            if self._dl_stopped or self._dl_heal_restart or self._live_apply_restart:
                                break

                        rc = proc.wait()

                        if (self._dl_heal_restart or self._live_apply_restart) and not self._dl_stopped:
                            is_restarted = True
                            self._append_log(
                                f"Перезапуск потоков ({self.settings.threads}×{self.settings.limit}, пул {self.settings.pool}) — продолжаем докачку..."
                            )
                            time.sleep(0.35)
                            continue

                        stopped = self._dl_stopped
                        if not stopped and rc != 0 and not db_retried:
                            logs_tail = " ".join(self._dl_state["logs"][-8:]).lower()
                            if "used by another process" in logs_tail or "used by another process" in last_raw_tail.lower():
                                db_retried = True
                                self._append_log("Обнаружена блокировка базы зависшим процессом — освобождаем и повторяем...")
                                with self._lock:
                                    self._dl_proc = None
                                try:
                                    subprocess.run(
                                        ["taskkill", "/F", "/IM", "tdl.exe"],
                                        capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=5,
                                    )
                                except Exception:
                                    pass
                                time.sleep(0.5)
                                continue

                        if stopped:
                            final_msg = "Загрузка остановлена и сохранена в историю"
                        elif rc == 0:
                            ok = True
                            final_msg = "Все файлы успешно скачаны"
                        else:
                            err_sample = self._dl_state["logs"][-1] if self._dl_state["logs"] else ""
                            final_msg = translate_error(err_sample) or f"Загрузка завершилась с ошибкой (код {rc})"
                        break
        except Exception as exc:
            final_msg = translate_error(str(exc))
        finally:
            set_keep_awake(False)
            gc.collect()

        if ok and meta.get("auto_unpack"):
            lang = self.settings.language or "ru"
            custom_unpack_dir = str(meta.get("unpack_dir") or "").strip()
            unpack_pwd = str(meta.get("unpack_password") or "")
            dest_preview = custom_unpack_dir or str(dl_dir)
            init_stage = self._tr("Распаковываем скачанные архивы...", "Extracting downloaded archives...")
            self._pending_unpack_ctx = {
                "target_dir": str(dl_dir),
                "files": list(meta.get("files") or []),
                "delete_sources": bool(meta.get("delete_after_unpack", False)),
                "unpack_dir": custom_unpack_dir,
            }
            with self._lock:
                st = self._dl_state
                st["phase"] = "unpacking"
                st["message"] = init_stage
                st["speed_bps"] = 0.0
                st["eta_sec"] = None
                st["unpack_active"] = True
                st["unpack_percent"] = 0.0
                st["unpack_stage"] = init_stage
                st["unpack_file"] = ""
                st["unpack_error"] = ""
                st["unpack_needs_password"] = False
                st["unpack_dest"] = dest_preview

            try:
                ures = unpack_archives_in_dir(
                    dl_dir,
                    meta.get("files") or [],
                    delete_sources=bool(meta.get("delete_after_unpack", False)),
                    lang=lang,
                    log_cb=self._append_log,
                    unpack_dir=Path(custom_unpack_dir) if custom_unpack_dir else None,
                    progress_cb=self._set_unpack_progress,
                    password=unpack_pwd,
                )
            except Exception as exc:
                ures = {"ok": False, "error": str(exc), "dest_folders": [], "needs_password": False}

            dest_list = ures.get("dest_folders") or []
            u_err = str(ures.get("error") or "; ".join(ures.get("warnings") or []))
            with self._lock:
                st = self._dl_state
                st["unpack_active"] = False
                st["unpack_error"] = u_err
                st["unpack_needs_password"] = bool(ures.get("needs_password"))
                st["unpack_dest"] = str(dest_list[-1] if dest_list else dest_preview)
                if ures.get("ok") and not u_err:
                    st["unpack_percent"] = 100.0
                    st["unpack_stage"] = self._tr("Распаковка завершена", "Extraction complete")
                elif ures.get("ok"):
                    st["unpack_percent"] = 100.0
                    st["unpack_stage"] = self._tr("Распаковано с предупреждениями", "Extracted with errors")
                else:
                    st["unpack_stage"] = self._tr("Ошибка распаковки", "Extraction failed")

            if ures.get("ok") and not u_err:
                del_cnt = int(ures.get("deleted_sources") or 0)
                if del_cnt > 0:
                    final_msg = self._tr(
                        f"Скачано и распаковано (удалено частей архива: {del_cnt})",
                        f"Downloaded and extracted ({del_cnt} archive files cleaned)",
                    )
                else:
                    final_msg = self._tr("Все архивы скачаны и распакованы", "All archives downloaded and extracted")
            else:
                final_msg = self._tr(
                    f"Скачано, но ошибка распаковки: {u_err}",
                    f"Downloaded, extraction error: {u_err}",
                )

        with self._lock:
            self._dl_proc = None
            st = self._dl_state
            elapsed = int(time.time() - st["started_at"]) if st["started_at"] else 0
            st["active"] = False
            st["phase"] = "idle"
            st["finished"] = True
            st["ok"] = ok
            st["stopped"] = stopped
            st["message"] = final_msg
            st["session_broken"] = bool(
                (not ok) and (not stopped) and self._is_session_auth_error(
                    final_msg + "\n" + "\n".join((st.get("raw_logs") or [])[-12:])
                )
            )
            st["anomaly_alert"] = ""
            st["elapsed_sec"] = elapsed

            if ok:
                for t in st["tasks"]:
                    if t["status"] != "error":
                        t["status"] = "done"
                        t["percent"] = 100.0
                        t["downloaded_bytes"] = t["total_bytes"]
                        t["remaining_bytes"] = 0
                        t["speed_bps"] = 0.0
                        t["eta_sec"] = 0
                st["percent"] = 100.0
                st["downloaded_bytes"] = st["total_bytes"]
                st["remaining_bytes"] = 0
                st["speed_bps"] = 0.0
                st["eta_sec"] = 0
                st["done_count"] = len(st["tasks"])
            elif stopped:
                st["swarm_active"] = False
                st["swarm_bots"] = []
                st["tasks"] = []
                st["total_count"] = 0
                st["done_count"] = 0
                st["downloaded_bytes"] = 0
                st["remaining_bytes"] = 0
                st["total_bytes"] = 0
                st["percent"] = 0.0
                st["speed_bps"] = 0.0
                st["eta_sec"] = None

        entry = HistoryItem(
            id=meta["history_id"],
            timestamp=now_str(),
            source_type=meta["source_type"],
            source_label=meta["source_label"],
            files=meta["files"],
            total_size_bytes=int(meta["total_size"]),
            download_dir=str(dl_dir),
            duration_sec=elapsed,
            status="Завершено" if ok else ("Остановлено" if stopped else "Ошибка"),
            error_message="" if ok else final_msg,
            can_resume=True,
        )
        self.history = add_history_entry(entry)

        if ok:
            if self.settings.sound_on_finish:
                try:
                    winsound.MessageBeep(winsound.MB_OK)
                except Exception:
                    pass
            if self.settings.open_folder_on_finish:
                try:
                    os.startfile(str(dl_dir))
                except Exception:
                    pass

    def _process_output_buffer(self, buf: str, flush: bool = False) -> str:
        if "\x1b[A" in buf:
            parts = buf.split("\x1b[A")
            complete_frames = parts[:-1]
            rest = "\x1b[A" + parts[-1]
            for frame in complete_frames:
                self._process_frame(frame)
            if flush:
                self._process_frame(rest)
                return ""
            return rest

        if "\n" in buf:
            lines = buf.split("\n")
            complete = lines[:-1]
            rest = lines[-1]
            for ln in complete:
                cleaned = clean_ansi(ln)
                if cleaned:
                    self._process_tdl_line(cleaned, frame_idx=0)
            if flush and rest.strip():
                self._process_tdl_line(clean_ansi(rest), frame_idx=0)
                return ""
            return rest

        if flush and buf.strip():
            self._process_tdl_line(clean_ansi(buf), frame_idx=0)
            return ""
        return buf

    def _process_frame(self, raw_frame: str) -> None:
        raw_lines = [clean_ansi(x) for x in raw_frame.replace("\r", "\n").split("\n")]
        lines = [x for x in raw_lines if x]
        if not lines:
            return
        active_tracker_idx = 0
        for ln in lines:
            is_file_tracker = bool(PCT_RE.search(ln) or VALUE_IN_RE.search(ln)) and not self._is_overall_line(ln)
            self._process_tdl_line(ln, frame_idx=active_tracker_idx)
            if is_file_tracker and "done!" not in ln.lower():
                active_tracker_idx += 1

    def _is_overall_line(self, line: str) -> bool:
        s = line.lstrip()
        if "overall" in s.lower() or s.startswith("Total"):
            return True
        if s.startswith("[") and "%" not in s and "done!" not in s.lower() and "failed!" not in s.lower():
            return True
        return False

    def _append_log(self, line: str) -> None:
        with self._lock:
            logs = self._dl_state["logs"]
            if not logs or logs[-1] != line:
                logs.append(line)
                if len(logs) > 300:
                    del logs[:100]

    def _process_tdl_line(self, line: str, frame_idx: int = 0) -> None:
        if not line:
            return
        self._append_log(line)

        with self._lock:
            st = self._dl_state
            tasks = st["tasks"]

            if self._dl_target_dir:
                self._sync_disk_files_locked(self._dl_target_dir)

            if self._is_overall_line(line):
                m_spd = SPEED_RE.search(line)
                if m_spd:
                    st["speed_bps"] = parse_speed_to_bps(m_spd.group(1), m_spd.group(2))
                    self._overall_speed_ts = time.time()
                self._recompute_aggregates_locked()
                return

            matched_task = None
            m_dm = DIALOG_MSG_RE.search(line)
            m_elem = ELEM_RE.search(line)

            if m_dm:
                msg_id_str = m_dm.group(2)
                msg_id = int(msg_id_str)
                for t in tasks:
                    if t["id"] == msg_id:
                        matched_task = t
                        break
                if matched_task is None:
                    pref_matches = [t for t in tasks if str(t["id"]).startswith(msg_id_str)]
                    if len(pref_matches) == 1:
                        matched_task = pref_matches[0]
                if matched_task is None and m_elem:
                    path_part = Path(m_elem.group(2).strip()).name
                    for t in tasks:
                        if path_part and (path_part in t["name"] or t["name"] in path_part):
                            matched_task = t
                            break
                if matched_task is None and m_elem:
                    path_part = Path(m_elem.group(2).strip()).name
                    matched_task = {
                        "key": f"{msg_id}_{path_part}",
                        "id": msg_id,
                        "name": path_part,
                        "total_bytes": 0,
                        "downloaded_bytes": 0,
                        "remaining_bytes": 0,
                        "percent": 0.0,
                        "speed_bps": 0.0,
                        "eta_sec": None,
                        "status": "downloading",
                        "order": len(tasks),
                        "started_order": len(tasks) + 1,
                    }
                    tasks.append(matched_task)
                    st["total_count"] = len(tasks)
            else:
                for t in tasks:
                    if t["name"] and t["name"] in line:
                        matched_task = t
                        break

                if matched_task is None and (PCT_RE.search(line) or SPEED_RE.search(line) or VALUE_IN_RE.search(line)):
                    active = sorted(
                        [t for t in tasks if t["status"] == "downloading"],
                        key=lambda x: (x.get("started_order") or 999999, x.get("id") or 0),
                    )
                    if len(active) == 1:
                        matched_task = active[0]
                    elif 0 <= frame_idx < len(active):
                        matched_task = active[frame_idx]
                    elif len(tasks) == 1:
                        matched_task = tasks[0]

            if matched_task:
                old_done = int(matched_task.get("downloaded_bytes") or 0)
                old_pct = float(matched_task.get("percent") or 0.0)
                low = line.lower()
                if "done!" in low:
                    matched_task["status"] = "done"
                    matched_task["percent"] = 100.0
                    matched_task["downloaded_bytes"] = matched_task["total_bytes"]
                    matched_task["remaining_bytes"] = 0
                    matched_task["speed_bps"] = 0.0
                    matched_task["eta_sec"] = 0
                elif "failed!" in low or "error:" in low:
                    matched_task["status"] = "error"
                    matched_task["speed_bps"] = 0.0
                else:
                    if matched_task["status"] != "writing":
                        matched_task["status"] = "downloading"
                    m_pct = PCT_RE.search(line)
                    if m_pct:
                        pct = min(100.0, max(0.0, float(m_pct.group(1))))
                        matched_task["percent"] = pct
                        if matched_task["total_bytes"] > 0:
                            dl_b = int(matched_task["total_bytes"] * (pct / 100.0))
                            matched_task["downloaded_bytes"] = dl_b
                            matched_task["remaining_bytes"] = max(0, matched_task["total_bytes"] - dl_b)

                    m_val = VALUE_IN_RE.search(line)
                    if m_val:
                        val_b = parse_bytes_unit(m_val.group(1), m_val.group(2))
                        if matched_task["total_bytes"] > 0:
                            val_b = min(matched_task["total_bytes"], val_b)
                            matched_task["downloaded_bytes"] = max(matched_task["downloaded_bytes"], val_b)
                            matched_task["remaining_bytes"] = max(0, matched_task["total_bytes"] - matched_task["downloaded_bytes"])
                            if not m_pct:
                                matched_task["percent"] = round((matched_task["downloaded_bytes"] / matched_task["total_bytes"]) * 100.0, 1)
                        else:
                            matched_task["downloaded_bytes"] = val_b

                    m_spd = SPEED_RE.search(line)
                    if m_spd:
                        matched_task["speed_bps"] = parse_speed_to_bps(m_spd.group(1), m_spd.group(2))

                    m_eta = ETA_RE.search(line)
                    if m_eta:
                        matched_task["eta_sec"] = parse_eta_to_seconds(m_eta.group(1))
                    elif matched_task["speed_bps"] > 0 and matched_task["remaining_bytes"] > 0:
                        matched_task["eta_sec"] = int(matched_task["remaining_bytes"] / matched_task["speed_bps"])

                    if matched_task["downloaded_bytes"] > old_done or matched_task["percent"] > old_pct:
                        matched_task["last_prog_ts"] = time.time()
                        if matched_task["status"] == "writing" and matched_task.get("speed_bps", 0.0) > 250_000 and matched_task["percent"] < 96.5:
                            matched_task["status"] = "downloading"

            self._recompute_aggregates_locked()

    def _recompute_aggregates_locked(self) -> None:
        st = self._dl_state
        if st.get("phase") in ("unpacking", "swarm", "swarm_prep"):
            return
        tasks = st["tasks"]
        if not tasks:
            return

        total_b = sum(t["total_bytes"] for t in tasks)
        done_b = sum(t["downloaded_bytes"] for t in tasks)
        rem_b = max(0, total_b - done_b)
        active_speeds = sum(t["speed_bps"] for t in tasks if t["status"] == "downloading")

        if active_speeds > 0:
            if time.time() - self._overall_speed_ts > 1.5 or active_speeds > st["speed_bps"]:
                st["speed_bps"] = active_speeds

        st["total_bytes"] = total_b
        st["downloaded_bytes"] = done_b
        st["remaining_bytes"] = rem_b
        st["done_count"] = sum(1 for t in tasks if t["status"] == "done")
        if total_b > 0:
            st["percent"] = round((done_b / total_b) * 100.0, 1)
        elif tasks:
            st["percent"] = round(sum(t["percent"] for t in tasks) / len(tasks), 1)

        if st["speed_bps"] > 0 and rem_b > 0:
            st["eta_sec"] = int(rem_b / st["speed_bps"])
        elif st["done_count"] == len(tasks):
            st["eta_sec"] = 0

        writing_names = [t["name"] for t in tasks if t["status"] == "writing"]
        active_names = [t["name"] for t in tasks if t["status"] == "downloading"]
        if writing_names and (not active_names or all(t.get("speed_bps", 0.0) < 80_000 for t in tasks if t["status"] == "downloading")):
            st["phase"] = "finalizing"
            st["message"] = self._tr(
                f"Запись на диск и проверка файла: {writing_names[0]}",
                f"Writing & verifying on disk: {writing_names[0]}",
            )
        elif active_names:
            st["phase"] = "downloading"
            if done_b == 0 and st["percent"] < 0.5:
                st["message"] = self._tr("Подключение потоков к Telegram...", "Connecting streams to Telegram...")
            else:
                st["message"] = self._tr(
                    f"Скачивается ({len(active_names)}): {active_names[0]}",
                    f"Downloading ({len(active_names)}): {active_names[0]}",
                )
        elif st["done_count"] > 0:
            st["phase"] = "finalizing" if st["done_count"] < len(tasks) else "downloading"
            st["message"] = self._tr(
                f"Запись на диск ({st['done_count']}/{len(tasks)})...",
                f"Writing to disk ({st['done_count']}/{len(tasks)})...",
            )

    # --- History & File Cleanup ---
    def get_history(self) -> List[Dict[str, Any]]:
        return [asdict(h) for h in self.history]

    def delete_history_item(self, item_id: str) -> List[Dict[str, Any]]:
        self.history = [h for h in self.history if h.id != item_id]
        save_history(self.history)
        snap = SNAPSHOTS_DIR / f"{item_id}.json"
        if snap.exists():
            try:
                snap.unlink()
            except OSError:
                pass
        return [asdict(h) for h in self.history]

    def _find_matching_files_on_disk(self, dl_dir: Path, filename: str) -> List[Path]:
        if not dl_dir.exists() or not filename:
            return []
        target_low = filename.lower()
        found: List[Path] = []
        try:
            for p in dl_dir.iterdir():
                if not p.is_file():
                    continue
                low = p.name.lower()
                if (
                    low == target_low
                    or low.endswith(f"_{target_low}")
                    or low == f"{target_low}.tmp"
                    or low.endswith(f"_{target_low}.tmp")
                ):
                    found.append(p)
        except OSError:
            pass
        return found

    def delete_history_file(self, item_id: str, filename: str) -> Dict[str, Any]:
        deleted_count = 0
        for h in self.history:
            if h.id == item_id:
                dl_dir = Path(h.download_dir or self.settings.download_dir)
                for fp in self._find_matching_files_on_disk(dl_dir, filename):
                    try:
                        fp.unlink()
                        deleted_count += 1
                    except OSError:
                        pass
                h.files = [f for f in h.files if f != filename]
                break
        save_history(self.history)
        return {"deleted": deleted_count, "history": [asdict(h) for h in self.history]}

    def delete_history_all_files(self, item_id: str) -> Dict[str, Any]:
        deleted_count = 0
        for h in self.history:
            if h.id == item_id:
                dl_dir = Path(h.download_dir or self.settings.download_dir)
                for fname in list(h.files):
                    for fp in self._find_matching_files_on_disk(dl_dir, fname):
                        try:
                            fp.unlink()
                            deleted_count += 1
                        except OSError:
                            pass
                h.files = []
                break
        save_history(self.history)
        return {"deleted": deleted_count, "history": [asdict(h) for h in self.history]}

    def clear_history(self) -> List[Dict[str, Any]]:
        self.history = []
        save_history([])
        if SNAPSHOTS_DIR.exists():
            for p in SNAPSHOTS_DIR.glob("*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
        return []

    # --- GitHub Updates ---
    def check_for_updates(self) -> Dict[str, Any]:
        lang = self.settings.language or "ru"
        return check_github_update(timeout=6.0, lang=lang)

    def apply_update(self, download_url: str = "") -> Dict[str, Any]:
        lang = self.settings.language or "ru"
        res = download_and_apply_update(download_url, lang=lang)
        if res.get("ok") and res.get("restarting"):
            threading.Timer(0.35, self.shutdown).start()
        return res

    def open_github_repo(self) -> None:
        import webbrowser
        webbrowser.open(GITHUB_URL)
