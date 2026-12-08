import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
LOCAL_APPDATA_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
USER_DATA_ROOT = (LOCAL_APPDATA_DIR / "MarLanLan" / "MarTgDonwloader") if IS_FROZEN else APP_DIR

DATA_DIR = USER_DATA_ROOT / "app_data"
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
BOT_SESSIONS_DIR = DATA_DIR / "bot_sessions"
LANGUAGES_DIR = USER_DATA_ROOT / "languages"
FONTS_DIR = USER_DATA_ROOT / "fonts"
BUNDLED_LANGUAGES_DIR = BUNDLE_DIR / "languages"
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"
TDL_EXE = (APP_DIR / "tdl.exe") if (APP_DIR / "tdl.exe").exists() else (BUNDLE_DIR / "tdl.exe")

SPEED_PRESETS: Dict[str, Dict[str, int]] = {
    "quiet": {"threads": 2, "limit": 1, "pool": 4},
    "balanced": {"threads": 4, "limit": 2, "pool": 8},
    "fast": {"threads": 8, "limit": 4, "pool": 16},
    "turbo": {"threads": 12, "limit": 6, "pool": 32},
}


@dataclass
class AppSettings:
    download_dir: str = str(USER_DATA_ROOT / "downloads")
    recent_dirs: List[str] = field(default_factory=lambda: [str(USER_DATA_ROOT / "downloads")])
    subfolder_by_source: bool = False
    speed_preset: str = "fast"  # quiet | balanced | fast | turbo | custom
    threads: int = 8
    limit: int = 4
    pool: int = 16
    skip_same: bool = True
    takeout: bool = False
    auto_continue: bool = True
    auto_heal_stall: bool = True
    realtime_speed_opt: bool = True
    group_links: bool = True
    open_folder_on_finish: bool = False
    sound_on_finish: bool = True
    session_ns: str = "default"  # "default" (shared w/ Desktop) | "martg" (independent)
    # Proxy settings
    proxy_mode: str = "none"  # none | tgws | socks5 | http | mtproto
    proxy: str = ""
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 1080
    proxy_user: str = ""
    proxy_pass: str = ""
    proxy_secret: str = ""
    # UI settings
    language: str = "ru"
    graphics_mode: str = "full"  # "full" | "simple"
    accent_theme: str = "coral"
    ui_font: str = "inter"  # inter | manrope | onest | rubik | geologica | ibmplex | file:<name>
    ui_scale: float = 1.0
    last_source_mode: str = "saved"  # "saved" | "chat" | "links"
    last_chat_id: str = ""
    last_chat_name: str = ""
    last_export_count: int = 50
    # Bot Swarm (Multi-Bot MTProto Group Acceleration — configured by user)
    swarm_enabled: bool = True
    swarm_mode: str = "spread"  # "spread" (distribute across files) | "focus" (all bots on 1 file at a time)
    swarm_bot_count: int = 0
    swarm_group_invite: str = ""
    swarm_group_id: str = ""
    swarm_group_tdl_id: str = ""
    swarm_auto_clean: bool = True
    swarm_bots: List[str] = field(default_factory=list)
    hotkeys: Dict[str, str] = field(default_factory=dict)
    onboarding_dismissed: bool = False


@dataclass
class HistoryItem:
    id: str
    timestamp: str
    source_type: str
    source_label: str
    files: List[str] = field(default_factory=list)
    total_size_bytes: int = 0
    download_dir: str = ""
    duration_sec: int = 0
    status: str = "Завершено"
    error_message: str = ""
    can_resume: bool = False


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    BOT_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    LANGUAGES_DIR.mkdir(parents=True, exist_ok=True)
    FONTS_DIR.mkdir(parents=True, exist_ok=True)
    readme_font = FONTS_DIR / "README.txt"
    if not readme_font.exists():
        try:
            readme_font.write_text(
                "Положите сюда свои шрифты (.ttf, .otf, .woff, .woff2) и нажмите «Обновить шрифты» в Настройках.\n"
                "Если в выбранном шрифте нет какого-то символа (например кириллицы), программа автоматически подставит его из базового шрифта.\n",
                encoding="utf-8",
            )
        except OSError:
            pass
    if BUNDLED_LANGUAGES_DIR.exists() and BUNDLED_LANGUAGES_DIR != LANGUAGES_DIR:
        for fp in BUNDLED_LANGUAGES_DIR.iterdir():
            if fp.is_file():
                dst = LANGUAGES_DIR / fp.name
                if not dst.exists():
                    try:
                        shutil.copy2(fp, dst)
                    except OSError:
                        pass


def load_settings() -> AppSettings:
    ensure_data_dir()
    if not SETTINGS_FILE.exists():
        s = AppSettings()
        save_settings(s)
        return s
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        defaults = asdict(AppSettings())
        defaults.update({k: v for k, v in raw.items() if k in defaults})
        if not defaults.get("recent_dirs"):
            defaults["recent_dirs"] = [defaults["download_dir"]]
        return AppSettings(**defaults)
    except Exception:
        return AppSettings()


def save_settings(settings: AppSettings) -> None:
    ensure_data_dir()
    SETTINGS_FILE.write_text(
        json.dumps(asdict(settings), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_history() -> List[HistoryItem]:
    ensure_data_dir()
    if not HISTORY_FILE.exists():
        return []
    try:
        raw = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        valid_keys = set(asdict(HistoryItem(id="", timestamp="", source_type="", source_label="")).keys())
        items: List[HistoryItem] = []
        for entry in raw:
            filtered = {k: v for k, v in entry.items() if k in valid_keys}
            items.append(HistoryItem(**filtered))
        return items
    except Exception:
        return []


def save_history(items: List[HistoryItem]) -> None:
    ensure_data_dir()
    HISTORY_FILE.write_text(
        json.dumps([asdict(i) for i in items], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def add_history_entry(item: HistoryItem) -> List[HistoryItem]:
    items = load_history()
    items.insert(0, item)
    items = items[:250]
    save_history(items)
    return items


def format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 Б"
    units = ["Б", "КБ", "МБ", "ГБ", "ТБ"]
    size = float(num_bytes)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == "Б":
                return f"{int(size)} Б"
            if unit == "КБ":
                return f"{int(round(size))} КБ"
            if unit == "МБ":
                return f"{size:.1f} МБ"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} Б"


def now_str() -> str:
    return datetime.now().strftime("%d.%m.%Y %H:%M")