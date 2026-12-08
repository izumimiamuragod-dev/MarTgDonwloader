"""Network speed probing, sustained channel testing, proxy discovery, and OS memory trimming."""
from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import re
import socket
import ssl
import struct
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from mtproto_bridge import ping_mtproto_dc

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def trim_process_memory() -> None:
    """Hint Windows to trim idle working set pages when minimized/sleeping."""
    try:
        ctypes.windll.kernel32.SetProcessWorkingSetSize(
            ctypes.windll.kernel32.GetCurrentProcess(),
            ctypes.c_size_t(-1),
            ctypes.c_size_t(-1),
        )
    except Exception:
        pass


def get_ram_gb() -> float:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
    return round(stat.ullTotalPhys / (1024 ** 3), 1)


def socks5_connect(
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    user: str = "",
    password: str = "",
    timeout: float = 4.0,
) -> socket.socket:
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        sock.sendall(b"\x05\x02\x00\x02" if user else b"\x05\x01\x00")
        resp = sock.recv(2)
        if len(resp) < 2 or resp[0] != 5:
            raise OSError("Invalid SOCKS5 response")
        method = resp[1]
        if method == 2 and user:
            u_b = user.encode("utf-8")
            p_b = (password or "").encode("utf-8")
            sock.sendall(bytes([1, len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            aresp = sock.recv(2)
            if len(aresp) < 2 or aresp[1] != 0:
                raise OSError("SOCKS5 auth rejected")
        elif method != 0:
            raise OSError("SOCKS5 requires auth")

        try:
            addr_part = b"\x01" + socket.inet_aton(dest_host)
        except OSError:
            hb = dest_host.encode("utf-8")
            addr_part = bytes([3, len(hb)]) + hb

        sock.sendall(b"\x05\x01\x00" + addr_part + struct.pack("!H", dest_port))
        reply = sock.recv(10)
        if len(reply) < 4 or reply[1] != 0:
            code = reply[1] if len(reply) > 1 else -1
            raise OSError(f"SOCKS5 connect rejected ({code})")
        return sock
    except Exception:
        sock.close()
        raise


def http_connect(
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    user: str = "",
    password: str = "",
    timeout: float = 4.0,
) -> socket.socket:
    """Open an HTTP CONNECT tunnel to dest_host:dest_port bypassing system proxy."""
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
        sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("HTTP proxy closed CONNECT")
            buf += chunk
            if len(buf) > 16384:
                raise OSError("HTTP proxy header too large")
        status_line = buf.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        if " 200 " not in f"{status_line} " and not status_line.startswith(("HTTP/1.1 200", "HTTP/1.0 200")):
            raise OSError(f"HTTP proxy rejected tunnel ({status_line.strip()})")
        return sock
    except Exception:
        sock.close()
        raise


def _sample_http_stream(
    url: str,
    duration_sec: float,
    proxy_mode: str = "none",
    proxy_host: str = "",
    proxy_port: int = 1080,
    proxy_user: str = "",
    proxy_pass: str = "",
    bypass_proxy: bool = False,
) -> Tuple[Optional[float], Optional[float], int]:
    """Download from `url` for up to `duration_sec`, sampling 0.4s windows to compute (p90_mbps, peak_mbps, total_bytes)."""
    parsed = urllib.parse.urlparse(url)
    dest_host = parsed.hostname or ""
    dest_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path_q = parsed.path + (f"?{parsed.query}" if parsed.query else "")

    buckets: List[float] = []
    bucket_bytes = 0
    total_bytes = 0
    t_first: Optional[float] = None
    t_bucket_start: Optional[float] = None
    deadline = time.perf_counter() + max(3.0, min(14.0, duration_sec))

    def _record(nbytes: int) -> bool:
        nonlocal bucket_bytes, total_bytes, t_first, t_bucket_start
        now = time.perf_counter()
        if t_first is None:
            t_first = now
            t_bucket_start = now
        total_bytes += nbytes
        bucket_bytes += nbytes
        assert t_bucket_start is not None
        span = now - t_bucket_start
        if span >= 0.4:
            # Skip initial 1.0s TCP slow-start once stream has warmed up
            if now - t_first >= 1.0 or not buckets:
                buckets.append((bucket_bytes * 8.0) / span / 1_000_000.0)
            bucket_bytes = 0
            t_bucket_start = now
        return now < deadline

    mode = "none" if bypass_proxy else proxy_mode

    def _stream_once() -> None:
        nonlocal bucket_bytes, t_bucket_start
        bucket_bytes = 0
        t_bucket_start = time.perf_counter()
        if mode in ("socks5", "tgws") and proxy_host:
            raw_sock = socks5_connect(proxy_host, proxy_port, dest_host, dest_port, proxy_user, proxy_pass, timeout=5.0)
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(raw_sock, server_hostname=dest_host) as ssock:
                ssock.settimeout(5.0)
                req = (
                    f"GET {path_q} HTTP/1.1\r\nHost: {dest_host}\r\n"
                    f"User-Agent: MarTgDonwloader/1.0\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                ssock.sendall(req)
                buf = b""
                header_done = False
                while time.perf_counter() < deadline:
                    chunk = ssock.recv(65536)
                    if not chunk:
                        break
                    if not header_done:
                        buf += chunk
                        idx = buf.find(b"\r\n\r\n")
                        if idx != -1:
                            header_done = True
                            body_part = len(buf) - (idx + 4)
                            if body_part > 0 and not _record(body_part):
                                break
                    elif not _record(len(chunk)):
                        break
        else:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if mode == "http" and proxy_host:
                auth = ""
                if proxy_user:
                    auth = f"{urllib.parse.quote(proxy_user)}:{urllib.parse.quote(proxy_pass or '')}@"
                p_url = f"http://{auth}{proxy_host}:{proxy_port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": p_url, "https": p_url}))
            req = urllib.request.Request(url, headers={"User-Agent": "MarTgDonwloader/1.0"})
            with opener.open(req, timeout=6.0) as resp:
                while time.perf_counter() < deadline:
                    chunk = resp.read(65536)
                    if not chunk or not _record(len(chunk)):
                        break

    # Keep streaming consecutive chunks until full duration_sec elapses for consistent test duration
    while time.perf_counter() < deadline:
        _stream_once()
        if total_bytes == 0:
            break

    if total_bytes < 150_000 or t_first is None:
        return None, None, total_bytes

    if len(buckets) < 2:
        dur = max(0.2, time.perf_counter() - t_first)
        avg = round((total_bytes * 8.0) / dur / 1_000_000.0, 1)
        return avg, avg, total_bytes

    # Drop first warmup sample if we collected >= 4 samples
    clean_b = sorted(buckets[1:] if len(buckets) >= 4 else buckets)
    p90_idx = min(len(clean_b) - 1, max(0, int(math.floor(0.90 * (len(clean_b) - 1)))))
    p90 = round(clean_b[p90_idx], 1)
    peak = round(clean_b[-1], 1)
    return p90, peak, total_bytes


def measure_sustained_channel_mbps(
    proxy_mode: str = "none",
    proxy_host: str = "",
    proxy_port: int = 1080,
    proxy_user: str = "",
    proxy_pass: str = "",
    duration_sec: float = 8.5,
) -> Dict[str, Any]:
    """Run an ~8.5-10s sustained throughput measurement returning near-peak (P90) Mbps."""
    probe_urls = [
        "https://speed.cloudflare.com/__down?bytes=350000000",
        "https://proof.ovh.net/files/100Mb.dat",
    ]
    p90_mbps: Optional[float] = None
    peak_mbps: Optional[float] = None

    for url in probe_urls:
        try:
            p90, pk, tot = _sample_http_stream(
                url, duration_sec,
                proxy_mode=proxy_mode, proxy_host=proxy_host, proxy_port=proxy_port,
                proxy_user=proxy_user, proxy_pass=proxy_pass, bypass_proxy=False,
            )
            if p90 is not None and tot >= 250_000:
                p90_mbps, peak_mbps = p90, pk
                break
        except Exception:
            if proxy_mode == "tgws":
                try:
                    p90, pk, tot = _sample_http_stream(url, duration_sec, bypass_proxy=True)
                    if p90 is not None and tot >= 250_000:
                        p90_mbps, peak_mbps = p90, pk
                        break
                except Exception:
                    pass

    return {"p90_mbps": p90_mbps, "peak_mbps": peak_mbps}


def compute_bot_recommendations(
    p90_mbps: Optional[float],
    disk_mb_s: Optional[float],
    cpu_count: int,
    ram_gb: float,
) -> Dict[str, Any]:
    """Calculate realistic Recommended and Maximum swarm bot counts from real net, disk, and PC specs."""
    hw_rec = max(2, min(int(cpu_count * 1.5), int(ram_gb * 1.25), 10))
    hw_max = max(hw_rec + 1, min(int(cpu_count * 2.5), int(ram_gb * 2.0), 16))

    disk_max = 99
    if disk_mb_s and disk_mb_s > 0:
        disk_max = max(2, int((disk_mb_s * 0.78) / 4.2))

    if p90_mbps and p90_mbps > 0:
        # Leave ~25-30% ISP bandwidth headroom so Discord / voice / games don't lag
        net_rec = max(2, min(12, math.ceil((p90_mbps * 0.72) / 30.0)))
        net_max = max(net_rec + 1, min(16, math.ceil((p90_mbps * 1.10) / 24.0)))
        rec = max(2, min(hw_rec, disk_max, net_rec))
        mx = max(rec + 1, min(hw_max, max(2, disk_max), net_max))
    else:
        rec = hw_rec
        mx = max(rec + 1, min(hw_max, disk_max))

    return {
        "recommended_bots": int(rec),
        "max_bots": int(mx),
        "p90_mbps": p90_mbps,
        "chan_mbs": round(p90_mbps / 8.0, 1) if p90_mbps else None,
        "disk_mb_s": disk_mb_s,
        "cpu_count": cpu_count,
        "ram_gb": ram_gb,
    }


def get_windows_system_proxies() -> List[Tuple[str, int, str]]:
    found: List[Tuple[str, int, str]] = []
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return found
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            for part in str(server).split(";"):
                item = part.strip()
                if not item:
                    continue
                proto = "http"
                if "=" in item:
                    k, v = item.split("=", 1)
                    proto = k.strip().lower()
                    item = v.strip()
                if ":" in item:
                    h, p_s = item.rsplit(":", 1)
                    h = h.strip("[]") or "127.0.0.1"
                    if h in ("localhost", "0.0.0.0"):
                        h = "127.0.0.1"
                    try:
                        pv = int(p_s.strip())
                        if 1 <= pv <= 65535:
                            found.append((h, pv, f"win-proxy:{proto}"))
                    except ValueError:
                        pass
    except Exception:
        pass
    return found


def inspect_proxy_processes_cmdline() -> Dict[str, Dict[str, Any]]:
    info: Dict[str, Dict[str, Any]] = {}
    try:
        ps = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'ws|proxy|tg|xray|v2ray|sing|clash|mihomo|hiddify|neko|throne|shadow|tun|trojan|gost|warp|amnezia|outline|tor|lantern|privoxy|fiddler' } | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=4,
        )
        raw = (ps.stdout or "").strip()
        if not raw:
            return info
        items = json.loads(raw)
        if isinstance(items, dict):
            items = [items]
        for it in items:
            pid = str(it.get("ProcessId") or "")
            cmd = str(it.get("CommandLine") or "")
            name = str(it.get("Name") or "").lower()
            if not pid:
                continue
            secret = ""
            m_sec = re.search(r"(?:--secret|-s|secret=)\s*([0-9a-fA-F]{32,}|[A-Za-z0-9_-]{20,})", cmd)
            if m_sec:
                secret = m_sec.group(1)
            ports_found: List[int] = []
            for m_p in re.finditer(r"(?:--port|-p|:)(\d{2,5})\b", cmd):
                try:
                    pv = int(m_p.group(1))
                    if 80 <= pv <= 65535 and pv not in ports_found:
                        ports_found.append(pv)
                except ValueError:
                    pass
            info[pid] = {"name": name, "cmd": cmd, "secret": secret, "ports": ports_found}
    except Exception:
        pass
    return info


def _get_env_proxies() -> List[Tuple[str, int, str]]:
    found: List[Tuple[str, int, str]] = []
    for k in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        val = (os.environ.get(k) or "").strip()
        if not val:
            continue
        try:
            u = urllib.parse.urlparse(val if "://" in val else f"http://{val}")
            h = (u.hostname or "").strip()
            if h in ("localhost", "0.0.0.0", "::1"):
                h = "127.0.0.1"
            if h == "127.0.0.1" and u.port:
                found.append((h, int(u.port), f"env:{k.lower()}"))
        except Exception:
            pass
    return found


def discover_listening_proxy_ports() -> Tuple[List[Tuple[str, int, str, str]], List[Tuple[str, int, str, str]]]:
    named: List[Tuple[str, int, str, str]] = []
    fallback: List[Tuple[str, int, str, str]] = []
    seen: set[Tuple[str, int]] = set()
    proc_info = inspect_proxy_processes_cmdline()

    try:
        tl = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=3,
        )
        pid_names: Dict[str, str] = {}
        for line in tl.stdout.splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2:
                pid_names[parts[1]] = parts[0].lower()

        ns = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=3,
        )
        proxy_kw = (
            "ws", "proxy", "tg", "xray", "v2ray", "sing", "clash", "neko", "hiddify",
            "mihomo", "shadow", "throne", "trojan", "gost", "warp", "amnezia",
            "outline", "tor", "lantern", "privoxy", "fiddler", "charles",
        )
        for line in ns.stdout.splitlines():
            up = line.upper()
            if "LISTEN" not in up and "ПРОСЛУШ" not in up:
                continue
            cols = line.split()
            if len(cols) < 5:
                continue
            local_addr, pid = cols[1], cols[-1]
            pname = pid_names.get(pid, "")
            p_extra = proc_info.get(pid, {})
            sec = str(p_extra.get("secret") or "")
            if ":" not in local_addr:
                continue
            host_raw, port_str = local_addr.rsplit(":", 1)
            try:
                port = int(port_str)
            except ValueError:
                continue
            if port <= 0 or port > 65535:
                continue
            host = "127.0.0.1" if host_raw in ("0.0.0.0", "127.0.0.1", "[::]", "[::1]") else host_raw.strip("[]")
            if host not in ("127.0.0.1", "::1"):
                continue
            key = (host, port)
            if key in seen:
                continue
            if any(kw in pname for kw in proxy_kw):
                seen.add(key)
                named.append((host, port, pname, sec))
            elif host == "127.0.0.1" and port >= 1024:
                seen.add(key)
                fallback.append((host, port, pname, sec))
    except Exception:
        pass

    for wh, wp, wp_name in get_windows_system_proxies() + _get_env_proxies():
        if (wh, wp) not in seen:
            seen.add((wh, wp))
            named.append((wh, wp, wp_name, ""))

    for p_extra in proc_info.values():
        sec = str(p_extra.get("secret") or "")
        pname = str(p_extra.get("name") or "")
        for pv in p_extra.get("ports") or []:
            if ("127.0.0.1", pv) not in seen:
                seen.add(("127.0.0.1", pv))
                named.append(("127.0.0.1", pv, pname, sec))

    for p in (1443, 1080, 10800, 10808, 10809, 7890, 7891, 7897, 2080, 2081, 8080, 8888, 9050, 1081):
        if ("127.0.0.1", p) not in seen:
            seen.add(("127.0.0.1", p))
            fallback.append(("127.0.0.1", p, "", ""))
        if ("::1", p) not in seen:
            seen.add(("::1", p))
            fallback.append(("::1", p, "", ""))

    return named, fallback


def auto_detect_proxy(existing_secret: str = "", lang: str = "ru") -> Dict[str, Any]:
    """Scan active local proxy processes, OS proxy settings, and listening ports on this PC."""
    named, fallback = discover_listening_proxy_ports()
    candidates = named + fallback
    fallback_socks: Optional[Tuple[str, int, str]] = None
    named_non_socks: Optional[Tuple[str, int, str, str]] = None

    for host, port, pname, cmd_secret in candidates:
        try:
            with socket.create_connection((host, port), timeout=0.22):
                pass
        except Exception:
            continue

        is_tgws = ("ws" in pname or "tg" in pname)
        try:
            t0 = time.perf_counter()
            s = socks5_connect(host, port, "149.154.167.50", 443, timeout=2.6)
            s.close()
            ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            return {
                "ok": True,
                "mode": "tgws" if is_tgws else "socks5",
                "host": host,
                "port": port,
                "process": pname,
                "ping_ms": ms,
                "verified_tg": True,
            }
        except Exception:
            pass

        try:
            with socket.create_connection((host, port), timeout=0.35) as sock:
                sock.sendall(b"\x05\x01\x00")
                resp = sock.recv(2)
                if len(resp) == 2 and resp[0] == 5 and fallback_socks is None:
                    fallback_socks = (host, port, pname)
        except Exception:
            pass

        if cmd_secret:
            try:
                ms = ping_mtproto_dc(host, port, cmd_secret, dc_id=2, timeout=2.8)
                return {
                    "ok": True, "mode": "mtproto", "host": host, "port": port,
                    "secret": cmd_secret, "process": pname, "ping_ms": ms, "verified_tg": True,
                }
            except Exception:
                pass

        try:
            t0 = time.perf_counter()
            s = http_connect(host, port, "149.154.167.50", 443, timeout=2.2)
            s.close()
            ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
            return {"ok": True, "mode": "http", "host": host, "port": port, "process": pname, "ping_ms": ms, "verified_tg": True}
        except Exception:
            if pname and named_non_socks is None:
                named_non_socks = (host, port, pname, cmd_secret)

    if fallback_socks:
        h, p, pn = fallback_socks
        is_tgws = ("ws" in pn or "tg" in pn)
        return {"ok": True, "mode": "tgws" if is_tgws else "socks5", "host": h, "port": p, "process": pn, "verified_tg": False}

    if named_non_socks:
        h, p, pn, _ = named_non_socks
        return {
            "ok": False,
            "hint_host": h,
            "hint_port": p,
            "error": (
                f"Найден процесс {pn} на {h}:{p}, но он требует секрет MTProto или авторизацию. "
                f"Скопируйте ссылку tg://proxy?... и вставьте её в поле выше."
                if lang == "ru" else
                f"Found {pn} on {h}:{p}, but it requires an MTProto secret or auth. Paste its tg://proxy?... link above."
            ),
        }

    return {
        "ok": False,
        "error": (
            "Активный прокси на ПК не обнаружен. Запустите прокси (TG WS Proxy / Clash / v2rayN) или вставьте ссылку выше."
            if lang == "ru" else
            "No active local proxy detected on this PC. Start your proxy or paste its link above."
        ),
    }