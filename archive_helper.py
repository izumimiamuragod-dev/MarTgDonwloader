"""Archive completeness inspection and safe multi-part extraction helpers."""
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SPLIT_ZIP_PART_RE = re.compile(r"^(.+?)\.z(\d{2,4})$", re.IGNORECASE)
SPLIT_RAR_PART_RE = re.compile(r"^(.+?)\.part(\d+)\.rar$", re.IGNORECASE)
SPLIT_RAR_OLD_RE = re.compile(r"^(.+?)\.r(\d{2,4})$", re.IGNORECASE)
SPLIT_7Z_PART_RE = re.compile(r"^(.+?)\.7z\.(\d{3,4})$", re.IGNORECASE)
MAIN_ZIP_RE = re.compile(r"^(.+?)\.zip$", re.IGNORECASE)
MAIN_RAR_RE = re.compile(r"^(.+?)\.rar$", re.IGNORECASE)
MAIN_7Z_RE = re.compile(r"^(.+?)\.7z$", re.IGNORECASE)
TAR_RE = re.compile(r"^(.+?)\.(tar|tar\.gz|tgz|tar\.xz|txz|tar\.bz2|tbz2)$", re.IGNORECASE)


def _tr(lang: str, ru: str, en: str) -> str:
    return ru if (lang or "ru") == "ru" else en


def find_extractors() -> Dict[str, Optional[str]]:
    """Locate available extraction executables on Windows (prioritizes bundled x64 7z.exe)."""
    local_root = Path(__file__).resolve().parent
    seven_z: Optional[str] = None
    for cand_7z in (
        local_root / "7z.exe",
        Path(os.getcwd()) / "7z.exe",
    ):
        if cand_7z.exists():
            seven_z = str(cand_7z)
            break
    if not seven_z:
        seven_z = shutil.which("7z") or shutil.which("7za")
    if not seven_z:
        for cand in (
            r"C:\Program Files\7-Zip\7z.exe",
            r"C:\Program Files (x86)\7-Zip\7z.exe",
        ):
            if Path(cand).exists():
                seven_z = cand
                break

    winrar = shutil.which("winrar")
    if not winrar:
        for cand in (
            r"C:\Program Files\WinRAR\WinRAR.exe",
            r"C:\Program Files (x86)\WinRAR\WinRAR.exe",
        ):
            if Path(cand).exists():
                winrar = cand
                break

    unrar = shutil.which("unrar")
    if not unrar:
        for cand in (
            r"C:\Program Files\WinRAR\UnRAR.exe",
            r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        ):
            if Path(cand).exists():
                unrar = cand
                break

    bsdtar = shutil.which("tar")
    return {
        "7z": seven_z,
        "winrar": winrar,
        "unrar": unrar,
        "tar": bsdtar,
    }


def classify_archive_file(filename: str) -> Optional[Tuple[str, str, str]]:
    """Return (stem_key, role, kind) or None if not an archive file."""
    fn = filename.strip()
    m = SPLIT_ZIP_PART_RE.match(fn)
    if m:
        return m.group(1), f"zpart:{int(m.group(2))}", "split_zip"
    m = SPLIT_RAR_PART_RE.match(fn)
    if m:
        return m.group(1), f"rpart:{int(m.group(2))}", "split_rar"
    m = SPLIT_RAR_OLD_RE.match(fn)
    if m:
        return m.group(1), f"r_old:{int(m.group(2))}", "rar_old"
    m = SPLIT_7Z_PART_RE.match(fn)
    if m:
        return m.group(1), f"7zpart:{int(m.group(2))}", "split_7z"
    m = MAIN_ZIP_RE.match(fn)
    if m:
        return m.group(1), "main_zip", "zip"
    m = MAIN_RAR_RE.match(fn)
    if m:
        return m.group(1), "main_rar", "rar"
    m = MAIN_7Z_RE.match(fn)
    if m:
        return m.group(1), "main_7z", "7z"
    m = TAR_RE.match(fn)
    if m:
        return m.group(1), "main_tar", "tar"
    return None


def inspect_archives(
    selected_items: List[Dict[str, Any]],
    all_items: Optional[List[Dict[str, Any]]] = None,
    disk_free_bytes: int = 0,
    lang: str = "ru",
) -> Dict[str, Any]:
    """Analyze selected files for archive presence, missing split parts, disk space, and extractors."""
    tools = find_extractors()
    all_list = all_items or selected_items

    # Map every known archive part across exported chat items (so we detect missing unselected parts)
    available_by_stem: Dict[str, List[Dict[str, Any]]] = {}
    for it in all_list:
        cls = classify_archive_file(it.get("file", ""))
        if cls:
            stem_low = cls[0].lower()
            available_by_stem.setdefault(stem_low, []).append({**it, "_cls": cls})

    selected_by_stem: Dict[str, List[Dict[str, Any]]] = {}
    for it in selected_items:
        cls = classify_archive_file(it.get("file", ""))
        if cls:
            stem_low = cls[0].lower()
            selected_by_stem.setdefault(stem_low, []).append({**it, "_cls": cls})

    if not selected_by_stem:
        return {
            "has_archives": False,
            "groups": [],
            "total_archive_bytes": 0,
            "warnings": [],
            "can_extract": True,
            "extractor_label": "",
        }

    groups_out: List[Dict[str, Any]] = []
    warnings: List[str] = []
    total_archive_bytes = 0
    can_extract_all = True

    for stem_low, sel_list in selected_by_stem.items():
        display_stem = sel_list[0]["_cls"][0]
        all_group = available_by_stem.get(stem_low, sel_list)
        roles_covered = {x["_cls"][1] for x in sel_list}
        for x in all_group:
            if x.get("on_disk"):
                roles_covered.add(x["_cls"][1])

        kinds = {x["_cls"][2] for x in all_group}
        grp_bytes = sum(int(x.get("size") or 0) for x in sel_list)
        total_archive_bytes += grp_bytes
        missing: List[str] = []

        # 1. Split ZIP check (.z01.. + .zip)
        z_nums = sorted({int(x["_cls"][1].split(":")[1]) for x in all_group if x["_cls"][1].startswith("zpart:")})
        if z_nums or ("split_zip" in kinds):
            max_z = max(z_nums) if z_nums else 1
            for k in range(1, max_z + 1):
                if f"zpart:{k}" not in roles_covered:
                    pad = 3 if max_z >= 100 else 2
                    missing.append(f"{display_stem}.z{k:0{pad}d}")
            if "main_zip" not in roles_covered:
                missing.append(f"{display_stem}.zip")
            kind_label = "split-ZIP"
            if not (tools["7z"] or tools["winrar"]):
                can_extract_all = False
                warnings.append(_tr(
                    lang,
                    f"Для многотомного ZIP «{display_stem}» рекомендуется 7-Zip или WinRAR.",
                    f"7-Zip or WinRAR is recommended for split ZIP «{display_stem}».",
                ))

        # 2. Split RAR check (.part1.rar..)
        elif any(x["_cls"][1].startswith("rpart:") for x in all_group):
            r_nums = sorted({int(x["_cls"][1].split(":")[1]) for x in all_group if x["_cls"][1].startswith("rpart:")})
            max_r = max(r_nums)
            pad_w = max((len(m.group(2)) for x in all_group if (m := SPLIT_RAR_PART_RE.match(x.get("file", "")))), default=1)
            for k in range(1, max_r + 1):
                if f"rpart:{k}" not in roles_covered:
                    missing.append(f"{display_stem}.part{k:0{pad_w}d}.rar")
            kind_label = "split-RAR"
            if not (tools["7z"] or tools["winrar"] or tools["unrar"]):
                can_extract_all = False
                warnings.append(_tr(
                    lang,
                    "Для распаковки RAR нужен установленный WinRAR, UnRAR или 7-Zip.",
                    "WinRAR, UnRAR, or 7-Zip is required to extract RAR archives.",
                ))

        # 3. Split 7z check (.7z.001..)
        elif any(x["_cls"][1].startswith("7zpart:") for x in all_group):
            s_nums = sorted({int(x["_cls"][1].split(":")[1]) for x in all_group if x["_cls"][1].startswith("7zpart:")})
            max_s = max(s_nums)
            for k in range(1, max_s + 1):
                if f"7zpart:{k}" not in roles_covered:
                    missing.append(f"{display_stem}.7z.{k:03d}")
            kind_label = "split-7Z"
            if not (tools["7z"] or tools["winrar"]):
                can_extract_all = False
                warnings.append(_tr(
                    lang,
                    "Для многотомного 7z (.7z.001) требуется установленный 7-Zip или WinRAR.",
                    "7-Zip or WinRAR is required for multi-volume 7z (.7z.001).",
                ))
        else:
            # Single archive (.zip / .rar / .7z / .tar*)
            kind_label = next(iter(kinds)).upper()
            if "rar" in kinds and not (tools["7z"] or tools["winrar"] or tools["unrar"]):
                can_extract_all = False
                warnings.append(_tr(
                    lang,
                    "Для распаковки RAR требуется WinRAR, UnRAR или 7-Zip.",
                    "WinRAR, UnRAR, or 7-Zip is required to extract RAR files.",
                ))

        if missing:
            shown = ", ".join(missing[:5]) + (f" (+{len(missing) - 5})" if len(missing) > 5 else "")
            warnings.append(_tr(
                lang,
                f"Архив «{display_stem}»: не хватает частей ({shown}).",
                f"Archive «{display_stem}»: missing parts ({shown}).",
            ))

        groups_out.append({
            "stem": display_stem,
            "kind": kind_label,
            "count": len(sel_list),
            "total_bytes": grp_bytes,
            "complete": len(missing) == 0,
            "missing": missing,
        })

    if disk_free_bytes > 0 and total_archive_bytes > 0:
        needed = int(total_archive_bytes * 2.05)
        if needed > disk_free_bytes:
            need_gb = needed / (1024 ** 3)
            free_gb = disk_free_bytes / (1024 ** 3)
            warnings.append(_tr(
                lang,
                f"Мало места на диске для скачивания и распаковки (~нужно {need_gb:.1f} ГБ, свободно {free_gb:.1f} ГБ).",
                f"Low disk space for download + extraction (~{need_gb:.1f} GB needed, {free_gb:.1f} GB free).",
            ))

    ext_name = (
        "7-Zip" if tools["7z"] else
        ("WinRAR" if tools["winrar"] else ("UnRAR + tar" if tools["unrar"] else "Windows tar + Python zipfile"))
    )
    return {
        "has_archives": True,
        "groups": groups_out,
        "total_archive_bytes": total_archive_bytes,
        "warnings": warnings,
        "can_extract": can_extract_all,
        "extractor_label": ext_name,
    }


def _resolve_disk_archive_files(target_dir: Path, expected_names: List[str]) -> List[Path]:
    """Match downloaded archive files and all same-archive sibling volumes inside target_dir."""
    if not target_dir.exists():
        return []
    entries = [
        p for p in target_dir.iterdir()
        if p.is_file() and not p.name.lower().endswith((".tmp", ".part"))
    ]
    if not expected_names:
        return [p for p in entries if classify_archive_file(p.name)]

    matched: List[Path] = []
    seen = set()
    matched_stems = set()
    for raw_name in expected_names:
        low = raw_name.strip().lower()
        if not low:
            continue
        cls_exp = classify_archive_file(low)
        if cls_exp:
            matched_stems.add(_strip_tdl_prefix_stem(cls_exp[0]).lower())
        for p in entries:
            pl = p.name.lower()
            if pl == low or pl.endswith(f"_{low}"):
                cls_p = classify_archive_file(p.name)
                if cls_p:
                    matched_stems.add(_strip_tdl_prefix_stem(cls_p[0]).lower())
                    if p not in seen:
                        seen.add(p)
                        matched.append(p)

    # Discover all sibling parts (.z01.., .partN.rar, .7z.001..) belonging to the same archive stems
    if matched_stems:
        for p in entries:
            if p in seen:
                continue
            cls_p = classify_archive_file(p.name)
            if cls_p and _strip_tdl_prefix_stem(cls_p[0]).lower() in matched_stems:
                seen.add(p)
                matched.append(p)
    return matched


def _strip_tdl_prefix_stem(stem: str) -> str:
    """Turn '123456_789_myarchive' into 'myarchive' if formatted with tdl prefix, else keep stem."""
    m = re.match(r"^-?\d+_\d+_(.+)$", stem)
    return m.group(1) if m else stem


def _dir_size_and_latest(path: Path) -> Tuple[int, str]:
    """Return total byte size and newest filename under path."""
    if not path.exists():
        return 0, ""
    total = 0
    latest_name = ""
    latest_mtime = -1.0
    try:
        for root, _, files in os.walk(path):
            for fname in files:
                fp = Path(root) / fname
                try:
                    st = fp.stat()
                    total += st.st_size
                    if st.st_mtime >= latest_mtime:
                        latest_mtime = st.st_mtime
                        latest_name = fname
                except OSError:
                    pass
    except OSError:
        pass
    return total, latest_name


def _inspect_zip_eocd_disk_count(zip_path: Path) -> Optional[int]:
    """Return 1-based total volume count from a ZIP End-Of-Central-Directory record (or None if unreadable)."""
    try:
        sz = zip_path.stat().st_size
        if sz < 22:
            return None
        tail_len = min(65558, sz)
        with open(zip_path, "rb") as fh:
            fh.seek(sz - tail_len)
            tail = fh.read(tail_len)
        eocd_pos = tail.rfind(b"PK\x05\x06")
        if eocd_pos == -1 or len(tail) - eocd_pos < 22:
            return None
        disk_no = struct.unpack_from("<H", tail, eocd_pos + 4)[0]
        if disk_no == 0xFFFF:
            loc_pos = tail.rfind(b"PK\x06\x07", 0, eocd_pos)
            if loc_pos != -1 and eocd_pos - loc_pos >= 20:
                total_disks = struct.unpack_from("<I", tail, loc_pos + 16)[0]
                return max(1, int(total_disks))
            return None
        return disk_no + 1
    except OSError:
        return None


def _is_zip_encrypted(zip_path: Path) -> bool:
    """Return True if any entry in a single or split ZIP has encryption flag or AES method 99."""
    try:
        sz = zip_path.stat().st_size
        if sz < 22:
            return False
        tail_len = min(65558, sz)
        with open(zip_path, "rb") as fh:
            fh.seek(sz - tail_len)
            tail = fh.read(tail_len)
        eocd_pos = tail.rfind(b"PK\x05\x06")
        if eocd_pos == -1 or len(tail) - eocd_pos < 22:
            return False
        _, disk_no, cd_disk, _, _, cd_size, cd_off, _ = struct.unpack_from("<4sHHHHIIH", tail, eocd_pos)
        if disk_no == 0xFFFF or cd_disk == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:
            loc_pos = tail.rfind(b"PK\x06\x07", 0, eocd_pos)
            if loc_pos == -1 or eocd_pos - loc_pos < 20:
                return False
            _, l_disk, l_off, _ = struct.unpack_from("<4sIQI", tail, loc_pos)
            if l_disk != disk_no and disk_no != 0xFFFF:
                return False
            if l_off + 56 <= sz:
                with open(zip_path, "rb") as fh:
                    fh.seek(l_off)
                    z64 = fh.read(56)
                if len(z64) >= 56 and z64[:4] == b"PK\x06\x06":
                    _, _, _, _, _, cd_disk, _, _, cd_size, cd_off = struct.unpack_from("<4sQHHIIQQQQ", z64)
        # Central Directory always lives on cd_disk (typically the final .zip volume itself)
        if cd_off + min(cd_size, 512 * 1024) > sz and cd_disk != disk_no:
            return False
        with open(zip_path, "rb") as fh:
            fh.seek(cd_off)
            cd_data = fh.read(min(cd_size, 2 * 1024 * 1024))
        pos = 0
        while pos + 46 <= len(cd_data) and cd_data[pos:pos + 4] == b"PK\x01\x02":
            flags, method = struct.unpack_from("<HH", cd_data, pos + 8)
            fn_len, ex_len, cm_len = struct.unpack_from("<HHH", cd_data, pos + 28)
            if (flags & 0x1) or method == 99:
                return True
            pos += 46 + fn_len + ex_len + cm_len
        return False
    except Exception:
        return False


def _check_archive_encrypted(entry: Path, tools: Dict[str, Optional[str]]) -> bool:
    """Fast pre-flight check whether an archive requires a decryption password."""
    low = entry.name.lower()
    if low.endswith(".zip"):
        if _is_zip_encrypted(entry):
            return True
    if tools.get("7z") and not low.endswith(".tar"):
        try:
            p = subprocess.run(
                [tools["7z"], "l", "-slt", "-p-", str(entry)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW, timeout=6,
            )
            txt = (p.stdout or "") + "\n" + (p.stderr or "")
            if "Encrypted = +" in txt or p.returncode == 2 and "password" in txt.lower():
                return True
        except Exception:
            pass
    if (".rar" in low or re.search(r"\.r\d{2,4}$", low)) and tools.get("unrar"):
        try:
            p = subprocess.run(
                [tools["unrar"], "lt", "-y", "-p-", str(entry)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW, timeout=6,
            )
            if p.returncode == 11 or "password" in (p.stderr or "").lower():
                return True
        except Exception:
            pass
    return False


def _check_archive_group_completeness(
    staged_items: List[Tuple[Path, Tuple[str, str, str]]],
    entry: Path,
    clean_stem: str,
    lang: str = "ru",
) -> Optional[str]:
    """Validate that all required split archive volumes exist on disk before launching an extractor."""
    roles = {cls[1] for _, cls in staged_items}
    kinds = {cls[2] for _, cls in staged_items}

    z_nums = sorted({int(r.split(":")[1]) for r in roles if r.startswith("zpart:")})
    if z_nums or "split_zip" in kinds or entry.name.lower().endswith(".zip"):
        expected_volumes = _inspect_zip_eocd_disk_count(entry) if entry.name.lower().endswith(".zip") else None
        if expected_volumes and expected_volumes > 1:
            missing_nums = [k for k in range(1, expected_volumes) if f"zpart:{k}" not in roles]
            if missing_nums:
                pad = 3 if expected_volumes >= 100 else 2
                first_m = f"{clean_stem}.z{missing_nums[0]:0{pad}d}"
                last_m = f"{clean_stem}.z{missing_nums[-1]:0{pad}d}"
                miss_rng = first_m if len(missing_nums) == 1 else f"{first_m} … {last_m}"
                present_cnt = len(z_nums) + (1 if "main_zip" in roles else 0)
                return _tr(
                    lang,
                    f"Не хватает томов архива «{clean_stem}»: {miss_rng} (на диске {present_cnt} из {expected_volumes}). Докачайте недостающие части.",
                    f"Missing split-ZIP volumes for «{clean_stem}»: {miss_rng} ({present_cnt} of {expected_volumes} on disk). Download remaining parts.",
                )
        if z_nums and "main_zip" not in roles:
            return _tr(
                lang,
                f"Для многотомного ZIP «{clean_stem}» отсутствует главный файл {clean_stem}.zip.",
                f"Main volume {clean_stem}.zip is missing for split ZIP «{clean_stem}».",
            )
        if z_nums:
            max_z = max(z_nums)
            missing_nums = [k for k in range(1, max_z + 1) if f"zpart:{k}" not in roles]
            if missing_nums:
                pad = 3 if max_z >= 100 else 2
                miss_list = ", ".join(f"{clean_stem}.z{k:0{pad}d}" for k in missing_nums[:4])
                return _tr(
                    lang,
                    f"Не хватает томов архива «{clean_stem}»: {miss_list}.",
                    f"Missing split volumes for «{clean_stem}»: {miss_list}.",
                )

    r_nums = sorted({int(r.split(":")[1]) for r in roles if r.startswith("rpart:")})
    if r_nums:
        max_r = max(r_nums)
        missing_r = [k for k in range(1, max_r + 1) if f"rpart:{k}" not in roles]
        if missing_r:
            return _tr(
                lang,
                f"Не хватает частей RAR «{clean_stem}»: part{missing_r[0]}… (всего {len(r_nums)} из {max_r}).",
                f"Missing split RAR parts for «{clean_stem}»: part{missing_r[0]}… ({len(r_nums)} of {max_r}).",
            )

    s_nums = sorted({int(r.split(":")[1]) for r in roles if r.startswith("7zpart:")})
    if s_nums:
        max_s = max(s_nums)
        missing_s = [k for k in range(1, max_s + 1) if f"7zpart:{k}" not in roles]
        if missing_s:
            return _tr(
                lang,
                f"Не хватает томов 7z «{clean_stem}»: .{missing_s[0]:03d}…",
                f"Missing 7z volumes for «{clean_stem}»: .{missing_s[0]:03d}…",
            )
    return None


def _translate_extractor_exit(tool_label: str, rc: int, lang: str = "ru") -> str:
    """Translate WinRAR / 7z process exit codes into clear actionable messages."""
    if tool_label in ("WinRAR", "UnRAR"):
        winrar_map_ru = {
            1: "предупреждение при распаковке",
            2: "архив повреждён или критическая ошибка распаковки",
            3: "ошибка контрольной суммы (CRC) — файл повреждён или скачан не полностью",
            4: "файл архива заблокирован другим процессом",
            5: "ошибка записи на диск (проверьте свободное место или права)",
            6: "не удалось открыть файл или отсутствует следующий том архива",
            8: "недостаточно оперативной памяти",
            9: "ошибка создания файла (возможно слишком длинный путь)",
            10: "архив защищён паролем (либо указан неверный пароль)",
            11: "требуется пароль или указан неверный пароль",
            255: "операция прервана пользователем",
        }
        winrar_map_en = {
            1: "extraction warning",
            2: "fatal error or corrupt archive",
            3: "CRC checksum error — archive is damaged or incomplete",
            4: "archive file is locked by another process",
            5: "disk write error (check free space or permissions)",
            6: "cannot open file or next archive volume is missing",
            8: "not enough memory",
            9: "file create error (path may be too long)",
            10: "archive is password-protected or wrong password",
            11: "wrong or missing password",
            255: "operation cancelled",
        }
        m = winrar_map_ru if (lang or "ru") == "ru" else winrar_map_en
        if rc in m:
            return f"{tool_label}: {m[rc]}"
    return f"{tool_label} exit {rc}"


def _run_watched_extractor(
    cmd: List[str],
    tool_label: str,
    dest_dir: Path,
    total_src_bytes: int,
    fallback_name: str,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    lang: str = "ru",
) -> Tuple[bool, str]:
    """Run external extractor subprocess while tracking extracted byte progress."""
    baseline_bytes, _ = _dir_size_and_latest(dest_dir)
    denom = max(1, int(total_src_bytes or 0))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    out_chunks: List[bytes] = []
    err_chunks: List[bytes] = []

    def _drain(pipe: Any, bag: List[bytes]) -> None:
        if pipe is None:
            return
        try:
            while True:
                data = pipe.read(4096)
                if not data:
                    break
                bag.append(data)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    while proc.poll() is None:
        if progress_cb:
            cur_bytes, latest = _dir_size_and_latest(dest_dir)
            delta = max(0, cur_bytes - baseline_bytes)
            pct = min(98.5, (delta / denom) * 100.0) if total_src_bytes > 0 else 50.0
            progress_cb(pct, latest or fallback_name)
        time.sleep(0.18)

    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass
    if proc.returncode == 0:
        if progress_cb:
            progress_cb(100.0, fallback_name)
        return True, tool_label

    err_txt = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
    out_txt = b"".join(out_chunks).decode("utf-8", errors="replace").strip()
    detail = (err_txt or out_txt or _translate_extractor_exit(tool_label, proc.returncode, lang))[:260]
    return False, f"__RC_{proc.returncode}__|" + detail


def _extract_single_zip_python(
    entry: Path,
    dest_dir: Path,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    password: str = "",
) -> Tuple[bool, str]:
    """Extract standard single-volume ZIP via Python zipfile with CP866 fallback & per-member progress."""
    pwd_bytes = password.encode("utf-8") if password else None
    with zipfile.ZipFile(entry, "r") as zf:
        members = zf.infolist()
        total_uncomp = sum(max(1, m.file_size) for m in members if not m.is_dir()) or 1
        done_uncomp = 0
        last_emit = 0.0
        dest_root = dest_dir.resolve()
        for member in members:
            # Decode legacy non-UTF8 Windows Russian ZIP names using CP866 instead of CP437
            if not (member.flag_bits & 0x800):
                try:
                    raw_name = member.filename.encode("cp437")
                    member.filename = raw_name.decode("cp866")
                except Exception:
                    pass
            # Zip-slip path traversal guard
            rel_clean = member.filename.replace("\\", "/").lstrip("/")
            if not rel_clean:
                continue
            target_p = (dest_root / rel_clean).resolve()
            if dest_root not in target_p.parents and target_p != dest_root:
                continue
            if member.is_dir():
                target_p.mkdir(parents=True, exist_ok=True)
            else:
                target_p.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r", pwd=pwd_bytes) as src, open(target_p, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=262144)
                done_uncomp += max(1, member.file_size)
            now = time.perf_counter()
            if progress_cb and (now - last_emit >= 0.12 or done_uncomp >= total_uncomp):
                last_emit = now
                fname = member.filename.rstrip("/").rsplit("/", 1)[-1] or entry.name
                pct = min(99.5, (done_uncomp / total_uncomp) * 100.0)
                progress_cb(pct, fname)
        if progress_cb:
            progress_cb(100.0, entry.name)
    return True, "zipfile"


def _parse_extractor_rc_and_detail(detail: str) -> Tuple[Optional[int], str]:
    m = re.match(r"^__RC_(-?\d+)__\|(.*)$", detail or "", re.DOTALL)
    if m:
        return int(m.group(1)), m.group(2)
    return None, detail or ""


def _extract_single_entry(
    entry: Path,
    dest_dir: Path,
    tools: Dict[str, Optional[str]],
    total_src_bytes: int = 0,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    lang: str = "ru",
    is_split: bool = False,
    password: str = "",
) -> Tuple[bool, str, bool]:
    """Extract archive `entry` into `dest_dir`. Returns (ok, info_or_error, needs_password)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext_low = entry.name.lower()
    src_bytes = total_src_bytes or (entry.stat().st_size if entry.exists() else 0)
    is_enc = _check_archive_encrypted(entry, tools)

    if is_enc and not password:
        return False, _tr(
            lang,
            "Архив защищён паролем. Введите пароль для распаковки.",
            "Archive is password-protected. Enter the password to extract.",
        ), True

    p_arg = f"-p{password}" if password else "-p-"
    last_err = ""
    needs_pwd = False

    if tools["7z"] and not TAR_RE.match(entry.name):
        ok, raw_d = _run_watched_extractor(
            [tools["7z"], "x", "-y", "-mmt=on", p_arg, f"-o{dest_dir}", str(entry)],
            "7z", dest_dir, src_bytes, entry.name, progress_cb, lang=lang,
        )
        if ok:
            return True, raw_d, False
        rc, detail = _parse_extractor_rc_and_detail(raw_d)
        if "wrong password" in detail.lower() or "encrypted" in detail.lower() or (is_enc and rc == 2):
            needs_pwd = True
            last_err = _tr(lang, "Неверный пароль архива.", "Wrong archive password.")
        else:
            last_err = detail

    # Single-volume unencrypted .zip (or legacy ZipCrypto with password): Python zipfile gives exact progress + CP866 names
    if ext_low.endswith(".zip") and not is_split:
        try:
            ok_z, info_z = _extract_single_zip_python(entry, dest_dir, progress_cb, password=password)
            return ok_z, info_z, False
        except RuntimeError as exc:
            low_exc = str(exc).lower()
            if "encrypted" in low_exc or "password" in low_exc or "bad password" in low_exc:
                # May be ZipCrypto wrong password OR AES-99 ZIP requiring WinRAR/7z below
                needs_pwd = True
                last_err = _tr(lang, "Неверный пароль или метод шифрования.", "Wrong password or AES encryption.")
            elif "compression method" not in low_exc:
                last_err = str(exc)
        except Exception as exc:
            last_err = str(exc)

    is_rar = ".rar" in ext_low or bool(re.search(r"\.r\d{2,4}$", ext_low))
    if tools["winrar"] and (ext_low.endswith(".zip") or is_rar or ext_low.endswith(".7z") or is_split):
        ok, raw_d = _run_watched_extractor(
            [tools["winrar"], "x", "-y", p_arg, "-ibck", "-inul", str(entry), str(dest_dir) + os.sep],
            "WinRAR", dest_dir, src_bytes, entry.name, progress_cb, lang=lang,
        )
        if ok:
            return True, raw_d, False
        rc, detail = _parse_extractor_rc_and_detail(raw_d)
        if rc == 11 or (is_enc and rc == 10):
            needs_pwd = True
            last_err = _tr(
                lang,
                "Архив защищён паролем (неверный или отсутствует пароль).",
                "Wrong or missing archive password.",
            )
        else:
            last_err = detail

    if is_rar and tools["unrar"]:
        ok, raw_d = _run_watched_extractor(
            [tools["unrar"], "x", "-y", p_arg, str(entry), str(dest_dir) + os.sep],
            "UnRAR", dest_dir, src_bytes, entry.name, progress_cb, lang=lang,
        )
        if ok:
            return True, raw_d, False
        rc, detail = _parse_extractor_rc_and_detail(raw_d)
        if rc == 11 or (is_enc and rc == 10):
            needs_pwd = True
            last_err = _tr(lang, "Неверный пароль архива.", "Wrong archive password.")
        elif not last_err:
            last_err = detail

    # Never invoke bsdtar on multi-volume archives, RAR, 7z, or encrypted ZIPs (it cannot read them)
    if tools["tar"] and (TAR_RE.match(entry.name) or (ext_low.endswith(".zip") and not is_split and not is_enc)):
        ok, raw_d = _run_watched_extractor(
            [tools["tar"], "-xf", str(entry), "-C", str(dest_dir)],
            "tar", dest_dir, src_bytes, entry.name, progress_cb, lang=lang,
        )
        if ok:
            return True, raw_d, False
        _, detail = _parse_extractor_rc_and_detail(raw_d)
        if not last_err:
            last_err = detail

    return False, last_err or _tr(lang, "Не найден подходящий распаковщик (установите 7-Zip или WinRAR).", "No compatible archive extractor found (install 7-Zip or WinRAR)."), needs_pwd


def unpack_archives_in_dir(
    target_dir: Path,
    expected_filenames: List[str],
    delete_sources: bool = False,
    lang: str = "ru",
    log_cb: Optional[Callable[[str], None]] = None,
    unpack_dir: Optional[Path] = None,
    progress_cb: Optional[Callable[[float, str, str], None]] = None,
    password: str = "",
) -> Dict[str, Any]:
    """Group archive parts in target_dir, extract each archive cleanly, and optionally remove sources."""
    tools = find_extractors()
    disk_files = _resolve_disk_archive_files(target_dir, expected_filenames)
    if not disk_files:
        return {
            "ok": False,
            "unpacked_count": 0,
            "deleted_sources": 0,
            "dest_folders": [],
            "error": _tr(lang, "На диске не найдены файлы архивов для распаковки.", "No downloaded archive files found on disk."),
        }

    # Group physical files on disk by stripped archive stem (handles different tdl <chat>_<id>_ prefixes per part)
    groups: Dict[str, List[Tuple[Path, Tuple[str, str, str]]]] = {}
    for p in disk_files:
        cls = classify_archive_file(p.name)
        if cls:
            clean_key = _strip_tdl_prefix_stem(cls[0]).lower()
            groups.setdefault(clean_key, []).append((p, cls))

    if not groups:
        return {
            "ok": False,
            "unpacked_count": 0,
            "deleted_sources": 0,
            "dest_folders": [],
            "error": _tr(lang, "Не распознано ни одного поддерживаемого архива.", "No supported archive sets found."),
        }

    base_dest = Path(unpack_dir) if unpack_dir and str(unpack_dir).strip() else target_dir
    try:
        base_dest.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return {
            "ok": False,
            "unpacked_count": 0,
            "deleted_sources": 0,
            "dest_folders": [],
            "error": _tr(lang, f"Не удалось создать папку распаковки: {exc}", f"Could not create extraction folder: {exc}"),
        }

    group_list = list(groups.items())
    group_sizes: List[int] = []
    for _, items in group_list:
        sz = 0
        for p, _ in items:
            try:
                sz += p.stat().st_size
            except OSError:
                pass
        group_sizes.append(max(1, sz))
    total_all_bytes = sum(group_sizes) or 1

    unpacked_count = 0
    deleted_sources = 0
    errors: List[str] = []
    dest_folders: List[str] = []
    needs_password = False
    done_weight = 0

    for g_idx, (_, items) in enumerate(group_list):
        clean_stem = _strip_tdl_prefix_stem(items[0][1][0])
        safe_folder = (re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", clean_stem).strip(" .") or "Unpacked")[:64]
        dest_dir = base_dest / safe_folder
        g_size = group_sizes[g_idx]

        # For multi-volume archives where tdl prepended <chat>_<msg_id>_, stage clean hardlinks
        # (instant, 0 extra disk space on NTFS) so WinRAR/7-Zip sees matching volume names.
        staged_links: List[Path] = []
        staged_items: List[Tuple[Path, Tuple[str, str, str]]] = []
        stage_dir: Optional[Path] = None
        needs_stage = len(items) > 1 and any(_strip_tdl_prefix_stem(cls[0]) != cls[0] for _, cls in items)
        if needs_stage:
            stage_dir = target_dir / f"._stage_{safe_folder[:32]}"
            stage_dir.mkdir(parents=True, exist_ok=True)
            for orig_p, cls in items:
                clean_filename = re.sub(r"^-?\d+_\d+_", "", orig_p.name)
                link_p = stage_dir / clean_filename
                try:
                    if link_p.exists():
                        link_p.unlink()
                    os.link(orig_p, link_p)
                    staged_links.append(link_p)
                    staged_items.append((link_p, cls))
                except OSError:
                    staged_items.append((orig_p, cls))
        else:
            staged_items = items

        # Pick primary archive entry point from staged items
        entry: Optional[Path] = None
        for p, cls in staged_items:
            if cls[1] in ("main_zip", "main_7z", "main_tar"):
                entry = p
                break
        if entry is None:
            rparts = [(int(cls[1].split(":")[1]), p) for p, cls in staged_items if cls[1].startswith("rpart:")]
            if rparts:
                entry = min(rparts, key=lambda x: x[0])[1]
        if entry is None:
            for p, cls in staged_items:
                if cls[1] == "main_rar":
                    entry = p
                    break
        if entry is None:
            szparts = [(int(cls[1].split(":")[1]), p) for p, cls in staged_items if cls[1].startswith("7zpart:")]
            if szparts:
                entry = min(szparts, key=lambda x: x[0])[1]
        if entry is None:
            entry = staged_items[0][0]

        stage_txt = _tr(
            lang,
            f"Распаковка {entry.name} → {safe_folder}/ ({g_idx + 1}/{len(group_list)})",
            f"Extracting {entry.name} → {safe_folder}/ ({g_idx + 1}/{len(group_list)})",
        )
        if log_cb:
            log_cb(stage_txt)
        if progress_cb:
            progress_cb(round((done_weight / total_all_bytes) * 100.0, 1), entry.name, stage_txt)

        def _group_prog(local_pct: float, cur_file: str) -> None:
            if progress_cb:
                overall = ((done_weight + (g_size * (max(0.0, min(100.0, local_pct)) / 100.0))) / total_all_bytes) * 100.0
                progress_cb(round(min(99.9, overall), 1), cur_file or entry.name, stage_txt)

        missing_vol_msg = _check_archive_group_completeness(staged_items, entry, clean_stem, lang=lang)
        is_split_group = len(staged_items) > 1 or bool(SPLIT_ZIP_PART_RE.match(entry.name)) or bool(SPLIT_RAR_PART_RE.match(entry.name)) or bool(SPLIT_7Z_PART_RE.match(entry.name))
        group_needs_pwd = False
        try:
            if missing_vol_msg:
                ok, info, group_needs_pwd = False, missing_vol_msg, False
            else:
                ok, info, group_needs_pwd = _extract_single_entry(
                    entry, dest_dir, tools,
                    total_src_bytes=g_size,
                    progress_cb=_group_prog,
                    lang=lang,
                    is_split=is_split_group,
                    password=password,
                )
        except Exception as exc:
            ok, info, group_needs_pwd = False, str(exc), False

        if group_needs_pwd:
            needs_password = True
        done_weight += g_size
        extracted_files = [f for f in dest_dir.rglob("*") if f.is_file()] if dest_dir.exists() else []

        # Clean temporary hardlink staging directory immediately
        for lp in staged_links:
            try:
                if lp.exists():
                    lp.unlink()
            except OSError:
                pass
        if stage_dir and stage_dir.exists():
            try:
                shutil.rmtree(stage_dir, ignore_errors=True)
            except OSError:
                pass

        if ok and extracted_files:
            unpacked_count += 1
            dest_folders.append(str(dest_dir))
            if log_cb:
                log_cb(_tr(
                    lang,
                    f"Архив {entry.name} распакован ({len(extracted_files)} файл., {info}).",
                    f"Extracted {entry.name} ({len(extracted_files)} files via {info}).",
                ))
            if delete_sources:
                for orig_p, _ in items:
                    try:
                        if orig_p.exists():
                            orig_p.unlink()
                            deleted_sources += 1
                    except OSError:
                        pass
        else:
            err_detail = info or _tr(lang, "архив не содержит файлов", "no files extracted")
            errors.append(f"{entry.name}: {err_detail}")
            if log_cb:
                log_cb(_tr(lang, f"Ошибка распаковки {entry.name}: {err_detail}", f"Extract failed ({entry.name}): {err_detail}"))

    if progress_cb and not errors:
        progress_cb(100.0, "", _tr(lang, "Распаковка завершена", "Extraction complete"))

    if unpacked_count == 0 and errors:
        return {
            "ok": False,
            "unpacked_count": 0,
            "deleted_sources": deleted_sources,
            "dest_folders": dest_folders,
            "needs_password": needs_password,
            "error": "; ".join(errors),
        }

    return {
        "ok": True,
        "unpacked_count": unpacked_count,
        "deleted_sources": deleted_sources,
        "dest_folders": dest_folders,
        "needs_password": needs_password,
        "warnings": errors,
    }
