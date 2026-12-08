"""GitHub Releases auto-updater for MarTgDonwloader."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Tuple

APP_VERSION = "1.1.2"
GITHUB_OWNER = "izumimiamuragod-dev"
GITHUB_REPO = "MarTgDonwloader"
GITHUB_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
TAGS_API_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/tags?per_page=5"
RELEASES_WEB_LATEST = f"{GITHUB_URL}/releases/latest"
RELEASES_ATOM_URL = f"{GITHUB_URL}/releases.atom"


def _tr(lang: str, ru: str, en: str) -> str:
    return ru if (lang or "ru") == "ru" else en


def parse_version(raw: str) -> Tuple[int, ...]:
    """Parse version string like 'v1.2.3' into a comparable integer tuple."""
    cleaned = (raw or "").strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:4])


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    """Return True if `latest` represents a strictly newer version than `current`."""
    return parse_version(latest) > parse_version(current)


def _open_url(url: str, headers: Dict[str, str], timeout: float = 6.0):
    req = urllib.request.Request(url, headers=headers)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        return direct.open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except Exception:
        # Retry with default OS/env proxy handler if direct connection failed
        return urllib.request.build_opener().open(req, timeout=timeout)


def _http_get_json(url: str, timeout: float = 6.0) -> Tuple[int, Any]:
    headers = {
        "User-Agent": f"MarTgDonwloader/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
    }
    try:
        with _open_url(url, headers, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return exc.code, None


def _check_github_web_release(timeout: float = 6.0) -> Dict[str, Any]:
    """Query public github.com release pages & atom feed (avoids api.github.com 403 rate limits)."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MarTgDonwloader"}
    tag = ""
    rel_url = f"{GITHUB_URL}/releases"

    try:
        with _open_url(RELEASES_WEB_LATEST, headers, timeout=timeout) as resp:
            final_url = resp.geturl() or ""
            m = re.search(r"/releases/tag/([^/?#]+)", final_url)
            if m:
                tag = urllib.request.unquote(m.group(1)).strip()
                rel_url = final_url
            else:
                html = resp.read().decode("utf-8", errors="ignore")
                m2 = re.search(r"/releases/tag/([^\"/?#<>]+)", html)
                if m2:
                    tag = urllib.request.unquote(m2.group(1)).strip()
                    rel_url = f"{GITHUB_URL}/releases/tag/{tag}"
    except Exception:
        pass

    if not tag:
        try:
            with _open_url(RELEASES_ATOM_URL, headers, timeout=timeout) as resp:
                xml_txt = resp.read().decode("utf-8", errors="ignore")
                root = ET.fromstring(xml_txt)
                for elem in root.iter():
                    if elem.tag.endswith("entry"):
                        for ch in elem:
                            if ch.tag.endswith("link") and ch.attrib.get("href"):
                                m = re.search(r"/releases/tag/([^/?#]+)", ch.attrib["href"])
                                if m:
                                    tag = urllib.request.unquote(m.group(1)).strip()
                                    rel_url = ch.attrib["href"]
                                    break
                        if tag:
                            break
        except Exception:
            pass

    if not tag:
        return {"ok": False}

    dl_url = ""
    asset_name = ""
    try:
        assets_url = f"{GITHUB_URL}/releases/expanded_assets/{urllib.request.quote(tag)}"
        with _open_url(assets_url, headers, timeout=timeout) as resp:
            ahtml = resp.read().decode("utf-8", errors="ignore")
            matches = re.findall(r'href="([^"]*/releases/download/[^"]+\.exe)"', ahtml, flags=re.IGNORECASE)
            if matches:
                chosen = matches[0]
                for m_href in matches:
                    if "martgdonwloader" in m_href.lower():
                        chosen = m_href
                        break
                dl_url = chosen if chosen.startswith("http") else f"https://github.com{chosen}"
                asset_name = dl_url.rsplit("/", 1)[-1]
    except Exception:
        pass

    latest_ver = tag.lstrip("vV") or APP_VERSION
    return {
        "ok": True,
        "latest_version": latest_ver,
        "release_url": rel_url,
        "download_url": dl_url or f"{GITHUB_URL}/releases/download/{tag}/MarTgDonwloader.exe",
        "asset_name": asset_name or "MarTgDonwloader.exe",
    }


def check_github_update(timeout: float = 6.0, lang: str = "ru") -> Dict[str, Any]:
    """Check GitHub Releases (web endpoint + API fallback) for a newer version without surfacing 403 rate limits."""
    base: Dict[str, Any] = {
        "ok": True,
        "has_update": False,
        "current_version": APP_VERSION,
        "latest_version": APP_VERSION,
        "release_url": f"{GITHUB_URL}/releases",
        "download_url": "",
        "asset_name": "",
        "asset_size": 0,
        "notes": "",
        "message": _tr(lang, f"Установлена актуальная версия v{APP_VERSION}", f"You are up to date (v{APP_VERSION})"),
    }
    try:
        # Prefer github.com web release check first (no 60 req/hr 403 rate limit)
        web_res = _check_github_web_release(timeout=timeout)
        if web_res.get("ok"):
            latest_ver = web_res["latest_version"]
            newer = is_newer_version(latest_ver, APP_VERSION)
            base.update({
                "has_update": newer,
                "latest_version": latest_ver,
                "release_url": web_res.get("release_url") or base["release_url"],
                "download_url": web_res.get("download_url") or "",
                "asset_name": web_res.get("asset_name") or "",
                "message": (
                    _tr(lang, f"Доступно обновление: v{latest_ver}", f"Update available: v{latest_ver}")
                    if newer
                    else _tr(lang, f"Установлена актуальная версия v{APP_VERSION}", f"You are up to date (v{APP_VERSION})")
                ),
            })
            return base

        code, data = _http_get_json(RELEASES_API_URL, timeout=timeout)
        if code == 200 and isinstance(data, dict):
            tag = str(data.get("tag_name") or data.get("name") or APP_VERSION).strip()
            latest_ver = tag.lstrip("vV") or APP_VERSION
            rel_url = str(data.get("html_url") or base["release_url"])
            notes = str(data.get("body") or "").strip()[:500]
            dl_url = ""
            asset_name = ""
            asset_size = 0
            for asset in data.get("assets") or []:
                aname = str(asset.get("name") or "")
                if aname.lower().endswith(".exe"):
                    dl_url = str(asset.get("browser_download_url") or "")
                    asset_name = aname
                    asset_size = int(asset.get("size") or 0)
                    if "martgdonwloader" in aname.lower():
                        break
            newer = is_newer_version(latest_ver, APP_VERSION)
            base.update({
                "has_update": newer,
                "latest_version": latest_ver,
                "release_url": rel_url,
                "download_url": dl_url,
                "asset_name": asset_name,
                "asset_size": asset_size,
                "notes": notes,
                "message": (
                    _tr(lang, f"Доступно обновление: v{latest_ver}", f"Update available: v{latest_ver}")
                    if newer
                    else _tr(lang, f"Установлена актуальная версия v{APP_VERSION}", f"You are up to date (v{APP_VERSION})")
                ),
            })
            return base

        if code == 404:
            tcode, tdata = _http_get_json(TAGS_API_URL, timeout=timeout)
            if tcode == 200 and isinstance(tdata, list) and tdata:
                tag = str(tdata[0].get("name") or APP_VERSION).strip()
                latest_ver = tag.lstrip("vV") or APP_VERSION
                newer = is_newer_version(latest_ver, APP_VERSION)
                base.update({
                    "has_update": newer,
                    "latest_version": latest_ver,
                    "release_url": f"{GITHUB_URL}/releases/tag/{tag}" if newer else base["release_url"],
                    "message": (
                        _tr(lang, f"Доступна новая версия: v{latest_ver}", f"New version available: v{latest_ver}")
                        if newer
                        else _tr(lang, f"Установлена актуальная версия v{APP_VERSION}", f"You are up to date (v{APP_VERSION})")
                    ),
                })
            return base

        if code in (403, 429):
            base["ok"] = False
            base["message"] = _tr(
                lang,
                "GitHub временно ограничил запросы — проверьте релиз позже или откройте GitHub вручную.",
                "GitHub temporarily rate-limited requests — check again shortly or open GitHub manually.",
            )
            return base

        base["ok"] = False
        base["message"] = _tr(lang, f"GitHub вернул код {code}", f"GitHub returned HTTP {code}")
        return base
    except Exception as exc:
        base["ok"] = False
        base["message"] = _tr(lang, f"Не удалось проверить обновления: {exc}", f"Update check failed: {exc}")
        return base


def download_and_apply_update(download_url: str, lang: str = "ru") -> Dict[str, Any]:
    """Download new .exe asset and schedule self-replacing restart via batch script."""
    if not download_url:
        return {"ok": False, "error": _tr(lang, "Нет прямой ссылки на .exe в релизе", "No .exe download link found in release")}
    if not getattr(sys, "frozen", False):
        return {
            "ok": False,
            "dev_mode": True,
            "error": _tr(
                lang,
                "Автозамена EXE работает только в собранном MarTgDonwloader.exe — откройте релиз на GitHub.",
                "Self-update is only active in compiled MarTgDonwloader.exe — open GitHub release instead.",
            ),
        }

    cur_exe = Path(sys.executable).resolve()
    new_exe = cur_exe.with_name(f"{cur_exe.name}.update.tmp")
    req = urllib.request.Request(download_url, headers={"User-Agent": f"MarTgDonwloader/{APP_VERSION}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=60.0) as resp, open(new_exe, "wb") as out:
            while True:
                chunk = resp.read(131072)
                if not chunk:
                    break
                out.write(chunk)
        if not new_exe.exists() or new_exe.stat().st_size < 1_000_000:
            raise ValueError("Downloaded binary is too small")
        with open(new_exe, "rb") as chk:
            if chk.read(2) != b"MZ":
                raise ValueError("Downloaded file is not a valid Windows executable")
    except Exception as exc:
        try:
            if new_exe.exists():
                new_exe.unlink()
        except OSError:
            pass
        return {"ok": False, "error": _tr(lang, f"Ошибка скачивания обновления: {exc}", f"Update download failed: {exc}")}

    pid = os.getpid()
    bat_path = Path(tempfile.gettempdir()) / f"martg_update_{pid}.bat"
    bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        ":waitloop\r\n"
        f"tasklist /FI \"PID eq {pid}\" 2>NUL | find /I \"{pid}\" >NUL\r\n"
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        "  goto waitloop\r\n"
        ")\r\n"
        f"move /Y \"{new_exe}\" \"{cur_exe}\" >nul\r\n"
        f"start \"\" \"{cur_exe}\"\r\n"
        "del \"%~f0\"\r\n"
    )
    bat_path.write_text(bat_content, encoding="utf-8")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(["cmd", "/c", str(bat_path)], creationflags=creationflags)
    return {"ok": True, "restarting": True}
