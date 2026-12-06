"""Multi-Bot MTProto Swarm Downloader using a shared private group buffer."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import math
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Deque, Dict, List, Optional, Set, Tuple

import cryptg  # noqa: F401 - keep bundled so Telethon uses native AES-IGE acceleration
import socks
from telethon import TelegramClient
from telethon.errors import FileReferenceExpiredError, FloodWaitError
from telethon.tl.functions.channels import GetChannelsRequest
from telethon.tl.types import InputChannel, PeerChannel, PeerChat

from storage import BOT_SESSIONS_DIR

# Telegram Desktop public open-source API credentials
TG_API_ID = 2040
TG_API_HASH = "b18441a1ff607e10a989891a5462e627"

MTPROTO_CHUNK_SIZE = 524288  # 512 KB (max Telegram upload.getFile request size)
SLICE_SIZE_LARGE = 4 * 1024 * 1024  # 4 MB = 8 x 512 KB chunks
SLICE_SIZE_MEDIUM = 2 * 1024 * 1024  # 2 MB = 4 x 512 KB chunks


def _tr(lang: str, ru: str, en: str) -> str:
    return ru if (lang or "ru") == "ru" else en


def parse_telethon_proxy(proxy_url: str) -> Optional[Tuple[Any, ...]]:
    """Convert socks5:// or http:// URL into a Telethon/PySocks proxy tuple."""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    u = urllib.parse.urlparse(raw)
    scheme = (u.scheme or "").lower()
    host = u.hostname or ""
    port = int(u.port or 0)
    if not host or port <= 0:
        return None
    user = urllib.parse.unquote(u.username) if u.username else None
    pwd = urllib.parse.unquote(u.password) if u.password else None
    if scheme.startswith("socks5"):
        return (socks.SOCKS5, host, port, True, user, pwd)
    if scheme.startswith("socks4"):
        return (socks.SOCKS4, host, port, True, user, pwd)
    if scheme.startswith("http"):
        return (socks.HTTP, host, port, True, user, pwd)
    return None


def _bot_api_get(
    token: str,
    method: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 6.0,
    proxy_url: str = "",
) -> Dict[str, Any]:
    """Call api.telegram.org Bot API via active proxy (if configured) or directly."""
    q = f"?{urllib.parse.urlencode(params)}" if params else ""
    path = f"/bot{token.strip()}/{method}{q}"
    px = parse_telethon_proxy(proxy_url)
    if px:
        p_type, p_host, p_port, p_rdns, p_user, p_pwd = px
        raw = socks.socksocket()
        raw.set_proxy(p_type, p_host, p_port, rdns=p_rdns, username=p_user, password=p_pwd)
        raw.settimeout(timeout)
        try:
            raw.connect(("api.telegram.org", 443))
            ctx = ssl.create_default_context()
            tls = ctx.wrap_socket(raw, server_hostname="api.telegram.org")
            req_bytes = (
                f"GET {path} HTTP/1.1\r\n"
                "Host: api.telegram.org\r\n"
                "User-Agent: MarTgDonwloader/1.0\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            tls.sendall(req_bytes)
            chunks: List[bytes] = []
            while True:
                b = tls.recv(16384)
                if not b:
                    break
                chunks.append(b)
            tls.close()
            raw_resp = b"".join(chunks)
            _, _, body_b = raw_resp.partition(b"\r\n\r\n")
            return json.loads(body_b.decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"ok": False, "description": str(exc)}

    url = f"https://api.telegram.org{path}"
    req = urllib.request.Request(url, headers={"User-Agent": "MarTgDonwloader/1.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "error_code": exc.code, "description": str(exc)}
    except Exception as exc:
        return {"ok": False, "description": str(exc)}


def resolve_peer_from_chat_id(chat_id_str: str) -> Any:
    """Convert '-5227539746' or '-100123456' to Telethon PeerChat/PeerChannel."""
    s = str(chat_id_str or "").strip()
    if s.startswith("-100"):
        return PeerChannel(int(s[4:]))
    if s.startswith("-"):
        return PeerChat(int(s[1:]))
    val = int(s)
    return PeerChat(val)


def tdl_id_from_bot_chat_id(bot_chat_id: str) -> str:
    """Convert Bot API chat_id ('-5227539746' / '-1001234') -> tdl numeric ID ('5227539746' / '1234')."""
    s = str(bot_chat_id or "").strip()
    if s.startswith("-100"):
        return s[4:]
    if s.startswith("-"):
        return s[1:]
    return s


def check_swarm_health(
    tokens: List[str],
    active_count: int,
    group_id: str,
    group_invite: str = "",
    tdl_chats_hint: Optional[List[Dict[str, Any]]] = None,
    proxy_url: str = "",
    lang: str = "ru",
) -> Dict[str, Any]:
    """Probe active bots via Bot API to report online status, group membership, and admin/read ability."""
    clean_tokens = [t.strip() for t in (tokens or []) if ":" in t.strip()]
    req_count = int(active_count or 0)
    use_cnt = len(clean_tokens) if req_count <= 0 else min(len(clean_tokens), max(1, req_count))
    use_tokens = clean_tokens[:use_cnt]
    if not use_tokens:
        return {
            "ok": False,
            "bots": [],
            "group_id": group_id,
            "tdl_group_id": tdl_id_from_bot_chat_id(group_id),
            "group_title": "",
            "ready_count": 0,
            "needs_admin_hint": False,
            "error": _tr(lang, "Не указаны токены ботов.", "No bot tokens configured."),
        }

    resolved_gid = (group_id or "").strip()
    group_title = ""

    # Detect group migration (-522... -> -100...) if Telegram upgraded the group to a supergroup
    if resolved_gid:
        chat_res = _bot_api_get(use_tokens[0], "getChat", {"chat_id": resolved_gid}, timeout=5.0, proxy_url=proxy_url)
        if not chat_res.get("ok"):
            mig = (chat_res.get("parameters") or {}).get("migrate_to_chat_id")
            if mig:
                resolved_gid = str(mig)
                chat_res = _bot_api_get(use_tokens[0], "getChat", {"chat_id": resolved_gid}, timeout=5.0, proxy_url=proxy_url)
        if chat_res.get("ok"):
            group_title = str((chat_res.get("result") or {}).get("title") or "")

    # Auto-discover from tdl chat list if group_id wasn't resolved yet
    if not group_title and tdl_chats_hint:
        for ch in tdl_chats_hint:
            if str(ch.get("type") or "").lower() not in ("group", "channel"):
                continue
            raw_cid = str(ch.get("id") or "")
            if not raw_cid.isdigit():
                continue
            for pref in ("-100", "-"):
                cand = f"{pref}{raw_cid}"
                r = _bot_api_get(use_tokens[0], "getChat", {"chat_id": cand}, timeout=3.0, proxy_url=proxy_url)
                if r.get("ok"):
                    resolved_gid = cand
                    group_title = str((r.get("result") or {}).get("title") or "")
                    break
            if group_title:
                break

    def _probe_one(idx_and_tok: Tuple[int, str]) -> Dict[str, Any]:
        idx, tok = idx_and_tok
        bot_uid = tok.split(":", 1)[0].strip()
        me_res = _bot_api_get(tok, "getMe", timeout=5.0, proxy_url=proxy_url)
        if not me_res.get("ok"):
            return {
                "idx": idx,
                "id": bot_uid,
                "username": f"bot_{idx}",
                "ok": False,
                "in_group": False,
                "can_read": False,
                "can_delete": False,
                "status": "error",
                "error": str(me_res.get("description") or "getMe failed"),
            }
        me = me_res["result"]
        uname = str(me.get("username") or f"bot_{idx}")
        privacy_off = bool(me.get("can_read_all_group_messages", False))
        in_group = False
        is_admin = False
        can_delete = False
        mem_status = "unknown"

        if resolved_gid:
            cm_res = _bot_api_get(tok, "getChatMember", {"chat_id": resolved_gid, "user_id": me["id"]}, timeout=5.0, proxy_url=proxy_url)
            if cm_res.get("ok"):
                cm = cm_res["result"]
                mem_status = str(cm.get("status") or "member")
                in_group = mem_status in ("member", "administrator", "creator", "restricted")
                is_admin = mem_status in ("administrator", "creator")
                can_delete = mem_status == "creator" or bool(cm.get("can_delete_messages", False))

        return {
            "idx": idx,
            "id": str(me["id"]),
            "username": uname,
            "ok": True,
            "in_group": in_group,
            "can_read": in_group and (is_admin or privacy_off),
            "can_delete": is_admin and can_delete,
            "status": mem_status,
            "privacy_off": privacy_off,
            "error": "",
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(use_tokens))) as pool:
        bots = list(pool.map(_probe_one, enumerate(use_tokens, 1)))

    ready_count = sum(1 for b in bots if b["ok"] and b["can_read"])
    in_group_count = sum(1 for b in bots if b["ok"] and b["in_group"])
    needs_admin_hint = in_group_count > 0 and ready_count == 0

    return {
        "ok": True,
        "bots": bots,
        "group_id": resolved_gid,
        "tdl_group_id": tdl_id_from_bot_chat_id(resolved_gid),
        "group_title": group_title,
        "ready_count": ready_count,
        "total_checked": len(bots),
        "needs_admin_hint": needs_admin_hint,
        "error": "",
    }


@dataclass
class SwarmTarget:
    task_idx: int
    task_key: str
    msg_id: int
    filename: str
    dest_path: Path
    total_bytes: int


@dataclass
class WorkSlice:
    file_idx: int
    slice_idx: int
    start: int
    end: int
    status: str = "pending"  # pending | in_progress | done | error
    claimed_by: int = 0
    attempts: int = 0
    last_error: str = ""


@dataclass
class FileWorkState:
    target: SwarmTarget
    part_path: Path
    slices: List[WorkSlice] = field(default_factory=list)
    done_slices: int = 0
    written_bytes: int = 0
    written_offsets: Set[int] = field(default_factory=set)
    active_bots: Set[int] = field(default_factory=set)
    status: str = "queued"  # queued | downloading | writing | done | error
    fh: Optional[BinaryIO] = None
    file_lock: threading.Lock = field(default_factory=threading.Lock)
    is_photo: bool = False
    dc_id: int = 0
    msg_cache: Dict[int, Any] = field(default_factory=dict)  # bot_idx -> Message
    error: str = ""

    def ensure_open(self) -> BinaryIO:
        if self.fh is None:
            self.part_path.parent.mkdir(parents=True, exist_ok=True)
            mode = "r+b" if self.part_path.exists() else "w+b"
            self.fh = open(self.part_path, mode)
        return self.fh

    def close_handle(self) -> None:
        if self.fh is not None:
            try:
                self.fh.flush()
            except Exception:
                pass
            try:
                self.fh.close()
            except Exception:
                pass
            self.fh = None


@dataclass
class BotTelemetry:
    idx: int
    token: str
    username: str = ""
    status: str = "connecting"  # connecting | downloading | idle | reconnect | error | done
    current_file: str = ""
    slice_idx: int = 0
    downloaded_bytes: int = 0
    helping: bool = False
    finished_file: str = ""
    recent_samples: Deque[Tuple[float, int]] = field(default_factory=deque)
    error: str = ""

    def record_bytes(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        self.downloaded_bytes += nbytes
        now = time.monotonic()
        self.recent_samples.append((now, nbytes))
        self._trim(now)

    def _trim(self, now: float) -> None:
        cutoff = now - 2.2
        while self.recent_samples and self.recent_samples[0][0] < cutoff:
            self.recent_samples.popleft()

    def speed_bps(self) -> float:
        now = time.monotonic()
        self._trim(now)
        if not self.recent_samples:
            return 0.0
        tot = sum(b for _, b in self.recent_samples)
        span = max(0.8, now - self.recent_samples[0][0])
        return tot / span


def natural_sort_key(text: str) -> List[Any]:
    """Natural alphanumeric key (e.g. .z01 < .z02 < .z10 < .zip)."""
    parts = re.split(r"(\d+)", str(text or "").lower())
    return [int(p) if p.isdigit() else p for p in parts if p != ""]


class BotSwarmCoordinator:
    """Coordinates K Telethon bot clients downloading unique 4 MB file slices from one Swarm Group."""

    def __init__(
        self,
        tokens: List[str],
        group_id: str,
        targets: Optional[List[SwarmTarget]] = None,
        proxy_url: str = "",
        auto_clean: bool = True,
        distribution_mode: str = "spread",
        lang: str = "ru",
        stop_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.tokens = [t.strip() for t in tokens if ":" in t.strip()]
        self.group_id = str(group_id).strip()
        self.targets: List[SwarmTarget] = sorted(list(targets or []), key=lambda t: natural_sort_key(t.filename))
        self.proxy_url = proxy_url
        self.auto_clean = auto_clean
        self.distribution_mode = distribution_mode if distribution_mode in ("spread", "focus") else "spread"
        self.lang = lang
        self.stop_event = stop_event or threading.Event()
        self.progress_cb = progress_cb
        self.log_cb = log_cb

        self.bot_states: Dict[int, BotTelemetry] = {
            i: BotTelemetry(idx=i, token=tok) for i, tok in enumerate(self.tokens, 1)
        }
        self.file_works: List[FileWorkState] = []
        self._bot_pinned_file: Dict[int, Optional[int]] = {}
        self._queue_lock: Optional[asyncio.Lock] = None
        self._clients: Dict[int, TelegramClient] = {}
        self._forwarded_msg_ids: List[int] = [t.msg_id for t in self.targets]
        self._peer: Any = resolve_peer_from_chat_id(self.group_id)

        self._connected_event = threading.Event()
        self._targets_ready_event = threading.Event()
        self._finished_event = threading.Event()
        self._aborted = False
        self._bg_thread: Optional[threading.Thread] = None
        self._run_result: Dict[str, Any] = {"ok": False, "reason": "", "done": 0, "failed": 0}
        if self.targets:
            self._targets_ready_event.set()

    def start_background(self) -> None:
        """Start asyncio event loop and connect bots immediately before forwarding."""
        if self.progress_cb:
            self.progress_cb(self._build_snapshot())
        self._bg_thread = threading.Thread(target=self._run_bg_thread, daemon=True)
        self._bg_thread.start()

    def _run_bg_thread(self) -> None:
        try:
            self._run_result = self.run()
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            done_cnt = sum(1 for fw in self.file_works if fw.status == "done")
            fail_cnt = max(0, len(self.file_works or self.targets) - done_cnt)
            self._run_result = {
                "ok": False,
                "reason": str(exc) or type(exc).__name__,
                "done": done_cnt,
                "failed": fail_cnt,
            }
        finally:
            self._connected_event.set()
            self._finished_event.set()

    def wait_connected(self, timeout: float = 12.0) -> int:
        self._connected_event.wait(timeout=timeout)
        return len(self._clients)

    def submit_targets(self, targets: List[SwarmTarget], auto_clean: Optional[bool] = None) -> None:
        self.targets = sorted(list(targets), key=lambda t: natural_sort_key(t.filename))
        self._forwarded_msg_ids = [t.msg_id for t in self.targets]
        if auto_clean is not None:
            self.auto_clean = auto_clean
        self._targets_ready_event.set()

    def abort(self) -> None:
        self._aborted = True
        self._targets_ready_event.set()

    def wait_finished(self) -> Dict[str, Any]:
        while not self._finished_event.wait(timeout=0.3):
            if self.stop_event.is_set() and not self._bg_thread:
                break
        if self._bg_thread:
            self._bg_thread.join(timeout=3.0)
        return self._run_result

    def _log(self, text: str) -> None:
        if self.log_cb:
            self.log_cb(text)

    def _build_snapshot(self) -> Dict[str, Any]:
        bots_out = []
        total_speed = 0.0
        for idx in sorted(self.bot_states):
            b = self.bot_states[idx]
            spd = b.speed_bps() if b.status == "downloading" else 0.0
            total_speed += spd
            bots_out.append({
                "idx": b.idx,
                "username": b.username or f"bot_{b.idx}",
                "status": b.status,
                "current_file": b.current_file,
                "helping": b.helping,
                "finished_file": b.finished_file,
                "slice_idx": b.slice_idx,
                "downloaded_bytes": b.downloaded_bytes,
                "speed_bps": round(spd, 1),
                "error": b.error,
            })

        files_out = []
        for fw in self.file_works:
            tot = fw.target.total_bytes
            dl = min(tot, fw.written_bytes) if tot > 0 else fw.written_bytes
            pct = 100.0 if fw.status == "done" else (round((dl / tot) * 100.0, 1) if tot > 0 else 0.0)
            active_bots_list = [] if fw.status in ("writing", "done", "error") else sorted(fw.active_bots)
            files_out.append({
                "task_idx": fw.target.task_idx,
                "task_key": fw.target.task_key,
                "status": fw.status,
                "total_bytes": tot,
                "downloaded_bytes": dl,
                "percent": pct,
                "active_bots": active_bots_list,
                "error": fw.error,
            })

        return {
            "swarm_bots": bots_out,
            "total_speed_bps": total_speed,
            "files": files_out,
        }

    def run(self) -> Dict[str, Any]:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(self._run_async())
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            asyncio.set_event_loop(None)
            loop.close()

    async def _connect_bot(self, idx: int, tok: str, tg_proxy: Any) -> Optional[TelegramClient]:
        BOT_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        bot_uid = tok.split(":", 1)[0].strip()
        sess_path = str(BOT_SESSIONS_DIR / f"bot_{bot_uid}")
        st = self.bot_states[idx]
        client = TelegramClient(
            sess_path,
            TG_API_ID,
            TG_API_HASH,
            proxy=tg_proxy,
            connection_retries=5,
            retry_delay=1,
            timeout=15,
            flood_sleep_threshold=30,
        )
        try:
            await client.start(bot_token=tok)
            me = await client.get_me()
            st.username = str(getattr(me, "username", "") or f"bot_{idx}")
            if isinstance(self._peer, PeerChannel):
                try:
                    await client(GetChannelsRequest([InputChannel(self._peer.channel_id, 0)]))
                except Exception:
                    pass
            st.status = "idle"
            return client
        except Exception as exc:
            st.status = "error"
            st.error = str(exc)[:140]
            self._log(_tr(self.lang, f"Бот #{idx} не подключился: {exc}", f"Bot #{idx} connect error: {exc}"))
            try:
                await client.disconnect()
            except Exception:
                pass
            return None

    async def _populate_slices_and_refs(self) -> bool:
        """Let connected bots fetch message handles once so all slices & total sizes are exact."""
        msg_ids = [t.msg_id for t in self.targets]
        for idx, t in enumerate(self.targets):
            part = t.dest_path.with_name(f"{t.dest_path.name}.part")
            self.file_works.append(FileWorkState(target=t, part_path=part))

        # Fetch handles in parallel on all connected bots
        async def _fetch_for_bot(bot_idx: int, client: TelegramClient) -> int:
            got = 0
            try:
                msgs = await client.get_messages(self._peer, ids=msg_ids)
                for f_idx, msg in enumerate(msgs):
                    if msg and getattr(msg, "media", None):
                        self.file_works[f_idx].msg_cache[bot_idx] = msg
                        got += 1
            except Exception as exc:
                self._log(_tr(self.lang, f"Бот #{bot_idx} ошибка чтения группы: {exc}", f"Bot #{bot_idx} read error: {exc}"))
            return got

        counts = await asyncio.gather(*[_fetch_for_bot(i, c) for i, c in self._clients.items()])
        if not any(c > 0 for c in counts):
            return False

        for f_idx, fw in enumerate(self.file_works):
            sample_msg = next(iter(fw.msg_cache.values()), None)
            if sample_msg is None:
                fw.status = "error"
                fw.error = _tr(self.lang, "Бот не получил доступ к сообщению (проверьте права в группе).", "Bot could not read message (check group admin rights).")
                continue

            doc = getattr(sample_msg, "document", None)
            if doc is not None:
                size = int(getattr(doc, "size", 0) or 0)
                if size > 0:
                    fw.target.total_bytes = size
                fw.dc_id = int(getattr(doc, "dc_id", 0) or 0)
                fw.is_photo = False
            else:
                fw.is_photo = True
                f_sz = int(getattr(getattr(sample_msg, "file", None), "size", 0) or 0)
                if f_sz > 0:
                    fw.target.total_bytes = f_sz

            tot = fw.target.total_bytes
            if fw.is_photo or tot <= 4 * 1024 * 1024:
                fw.slices = [WorkSlice(file_idx=f_idx, slice_idx=0, start=0, end=max(1, tot))]
            else:
                sl_size = SLICE_SIZE_LARGE if tot >= 32 * 1024 * 1024 else SLICE_SIZE_MEDIUM
                s_idx = 0
                pos = 0
                while pos < tot:
                    end = min(tot, pos + sl_size)
                    fw.slices.append(WorkSlice(file_idx=f_idx, slice_idx=s_idx, start=pos, end=end))
                    pos = end
                    s_idx += 1
        return True

    async def _claim_slice(self, bot_idx: int) -> Tuple[Optional[WorkSlice], bool]:
        """Claim next slice under strict 1-file-per-bot lock. Returns (slice, should_wait)."""
        assert self._queue_lock is not None
        async with self._queue_lock:
            bstate = self.bot_states[bot_idx]

            # Never allow one bot to download 2 different files at the exact same moment
            busy_files = {
                s.file_idx
                for fw_item in self.file_works
                for s in fw_item.slices
                if s.status == "in_progress" and s.claimed_by == bot_idx
            }

            pinned = self._bot_pinned_file.get(bot_idx)
            if pinned is not None and 0 <= pinned < len(self.file_works):
                fw_pin = self.file_works[pinned]
                if fw_pin.status in ("queued", "downloading") and bot_idx in fw_pin.msg_cache:
                    for sl in fw_pin.slices:
                        if sl.status == "pending":
                            sl.status = "in_progress"
                            sl.claimed_by = bot_idx
                            fw_pin.status = "downloading"
                            fw_pin.active_bots.add(bot_idx)
                            return sl, False

                # Pinned file has no more pending slices; wait if our other coroutine slot is finishing its slice
                if pinned in busy_files:
                    return None, True

                # This bot finished all claimable work on its pinned file -> release to help another file
                if fw_pin.target.filename and bstate.finished_file != fw_pin.target.filename:
                    bstate.finished_file = fw_pin.target.filename
                self._bot_pinned_file[bot_idx] = None

            if busy_files:
                return None, True

            candidates = []
            for f_idx, fw in enumerate(self.file_works):
                if fw.status not in ("queued", "downloading") or bot_idx not in fw.msg_cache:
                    continue
                rem_slices = sum(1 for s in fw.slices if s.status == "pending")
                if rem_slices <= 0:
                    continue
                pinned_cnt = sum(1 for b, pf in self._bot_pinned_file.items() if pf == f_idx)
                candidates.append((pinned_cnt, -rem_slices, f_idx, fw))

            if not candidates:
                return None, False

            if self.distribution_mode == "focus":
                # All bots concentrate on file #0 first, then #1, etc.
                candidates.sort(key=lambda x: x[2])
            else:
                # Spread bots evenly across files; surplus bots join files with fewest bots & largest remaining work
                candidates.sort(key=lambda x: (x[0], x[1], x[2]))

            _, _, best_f_idx, best_fw = candidates[0]
            self._bot_pinned_file[bot_idx] = best_f_idx

            if bstate.finished_file:
                if not bstate.helping:
                    bstate.helping = True
                    self._log(_tr(
                        self.lang,
                        f"Бот #{bot_idx} завершил {bstate.finished_file} и перешёл помогать с {best_fw.target.filename}",
                        f"Bot #{bot_idx} finished {bstate.finished_file} and joined {best_fw.target.filename} as helper",
                    ))
            else:
                bstate.helping = False

            for sl in best_fw.slices:
                if sl.status == "pending":
                    sl.status = "in_progress"
                    sl.claimed_by = bot_idx
                    best_fw.status = "downloading"
                    best_fw.active_bots.add(bot_idx)
                    return sl, False
            return None, False

    async def _finalize_file(self, fw: FileWorkState) -> None:
        fw.status = "writing"
        if self.progress_cb:
            self.progress_cb(self._build_snapshot())
        loop = asyncio.get_running_loop()

        def _flush_and_rename() -> None:
            with fw.file_lock:
                if fw.fh is not None:
                    fw.fh.flush()
                    try:
                        os.fsync(fw.fh.fileno())
                    except OSError:
                        pass
                    fw.fh.close()
                    fw.fh = None
                fw.target.dest_path.parent.mkdir(parents=True, exist_ok=True)
                if fw.part_path.exists():
                    for attempt in range(4):
                        try:
                            if fw.target.dest_path.exists():
                                fw.target.dest_path.unlink()
                            fw.part_path.replace(fw.target.dest_path)
                            break
                        except PermissionError:
                            if attempt == 3:
                                raise
                            time.sleep(0.15)

        await loop.run_in_executor(None, _flush_and_rename)
        fw.status = "done"
        if self.progress_cb:
            self.progress_cb(self._build_snapshot())

    async def _write_chunk_to_disk(self, fw: FileWorkState, offset: int, data: bytes) -> int:
        """Write exact bytes at `offset` cleanly; returns newly written unique byte count."""
        loop = asyncio.get_running_loop()

        def _write() -> int:
            with fw.file_lock:
                fh = fw.ensure_open()
                fh.seek(offset)
                fh.write(data)
                if offset not in fw.written_offsets:
                    fw.written_offsets.add(offset)
                    fw.written_bytes += len(data)
                    return len(data)
                return 0

        return await loop.run_in_executor(None, _write)

    async def _worker_loop(self, bot_idx: int, worker_slot: int, tg_proxy: Any) -> None:
        client = self._clients[bot_idx]
        bstate = self.bot_states[bot_idx]

        while not self.stop_event.is_set():
            sl, should_wait = await self._claim_slice(bot_idx)
            if sl is None:
                if should_wait:
                    await asyncio.sleep(0.18)
                    continue
                has_active_slices = any(
                    s.status in ("pending", "in_progress")
                    for fw_item in self.file_works
                    for s in fw_item.slices
                )
                if worker_slot == 0:
                    bstate.status = "idle"
                    bstate.current_file = ""
                    bstate.helping = False
                if has_active_slices and worker_slot == 0:
                    await asyncio.sleep(0.25)
                    continue
                return

            fw = self.file_works[sl.file_idx]
            if fw.status == "error":
                async with self._queue_lock:
                    sl.status = "error"
                continue
            bstate.status = "downloading"
            bstate.current_file = fw.target.filename
            bstate.slice_idx = sl.slice_idx + 1

            completed_ok = False
            err_text = ""
            try:
                msg = fw.msg_cache.get(bot_idx)
                if msg is None:
                    msg = await client.get_messages(self._peer, ids=fw.target.msg_id)
                    if msg:
                        fw.msg_cache[bot_idx] = msg
                if msg is None or not getattr(msg, "media", None):
                    raise RuntimeError("Message media unavailable for bot")

                if fw.is_photo:
                    bstate.record_bytes(0)
                    fw.target.dest_path.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.wait_for(
                        client.download_media(msg, file=str(fw.part_path)),
                        timeout=60.0,
                    )
                    if fw.part_path.exists():
                        sz = fw.part_path.stat().st_size
                        fw.written_bytes = sz
                        if fw.target.total_bytes <= 0:
                            fw.target.total_bytes = sz
                        bstate.record_bytes(sz)
                    completed_ok = True
                else:
                    num_chunks = max(1, math.ceil((sl.end - sl.start) / MTPROTO_CHUNK_SIZE))
                    cur_pos = sl.start
                    remaining = sl.end - sl.start
                    it = client.iter_download(
                        msg.media,
                        offset=sl.start,
                        request_size=MTPROTO_CHUNK_SIZE,
                        chunk_size=MTPROTO_CHUNK_SIZE,
                        limit=num_chunks,
                        file_size=fw.target.total_bytes or None,
                        dc_id=fw.dc_id or None,
                    )
                    async for chunk in _async_iter_with_timeout(it, timeout=14.0):
                        if self.stop_event.is_set():
                            break
                        if not chunk:
                            break
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        added = await self._write_chunk_to_disk(fw, cur_pos, chunk)
                        if added > 0:
                            bstate.record_bytes(added)
                        cur_pos += len(chunk)
                        remaining -= len(chunk)
                        if remaining <= 0:
                            break
                    if remaining <= 0 or (fw.target.total_bytes == 0 and cur_pos > sl.start):
                        completed_ok = True
            except FileReferenceExpiredError as exc:
                err_text = str(exc)[:100]
                try:
                    refreshed = await client.get_messages(self._peer, ids=fw.target.msg_id)
                    if refreshed and getattr(refreshed, "media", None):
                        fw.msg_cache[bot_idx] = refreshed
                except Exception:
                    pass
            except FloodWaitError as fw_err:
                wait_s = min(15, int(getattr(fw_err, "seconds", 3) or 3))
                err_text = f"FloodWait {wait_s}s"
                bstate.status = "reconnect"
                self._log(_tr(self.lang, f"Бот #{bot_idx}: пауза {wait_s}с (лимит Telegram)...", f"Bot #{bot_idx}: FloodWait {wait_s}s..."))
                await asyncio.sleep(wait_s)
            except Exception as exc:
                err_text = str(exc)[:100]
                bstate.status = "reconnect"
                bstate.error = err_text
                await asyncio.sleep(0.5)

            should_finalize = False
            assert self._queue_lock is not None
            async with self._queue_lock:
                if completed_ok and not self.stop_event.is_set():
                    sl.status = "done"
                    fw.done_slices += 1
                    if fw.done_slices >= len(fw.slices):
                        fw.active_bots.clear()
                        for b_k, pf in list(self._bot_pinned_file.items()):
                            if pf == sl.file_idx:
                                self._bot_pinned_file[b_k] = None
                                st_k = self.bot_states.get(b_k)
                                if st_k and fw.target.filename:
                                    st_k.finished_file = fw.target.filename
                        should_finalize = True
                elif not self.stop_event.is_set():
                    sl.attempts += 1
                    sl.last_error = err_text
                    if sl.attempts >= 8:
                        sl.status = "error"
                        fw.status = "error"
                        fw.error = err_text or "Slice failed"
                        for s_other in fw.slices:
                            if s_other.status == "pending":
                                s_other.status = "error"
                    else:
                        sl.status = "pending"
                        sl.claimed_by = 0
                else:
                    sl.status = "pending"
                    sl.claimed_by = 0
                if not any(s.status == "in_progress" and s.claimed_by == bot_idx for s in fw.slices):
                    fw.active_bots.discard(bot_idx)

            if should_finalize:
                try:
                    await self._finalize_file(fw)
                    self._log(_tr(self.lang, f"Готово: {fw.target.filename}", f"Completed: {fw.target.filename}"))
                except Exception as exc:
                    fw.status = "error"
                    fw.error = str(exc)[:180]
                    self._log(_tr(self.lang, f"Ошибка записи {fw.target.filename}: {exc}", f"Disk write error ({fw.target.filename}): {exc}"))

    async def _run_async(self) -> Dict[str, Any]:
        self._queue_lock = asyncio.Lock()
        tg_proxy = parse_telethon_proxy(self.proxy_url)

        conn_results = await asyncio.gather(
            *[self._connect_bot(idx, tok, tg_proxy) for idx, tok in enumerate(self.tokens, 1)]
        )
        for idx, client in enumerate(conn_results, 1):
            if client is not None:
                self._clients[idx] = client

        self._connected_event.set()
        if self.progress_cb:
            self.progress_cb(self._build_snapshot())

        if not self._clients:
            return {"ok": False, "reason": "no_bots_connected", "done": 0, "failed": len(self.targets)}

        try:
            # Wait for targets if coordinator was launched ahead of forwarding
            while not self._targets_ready_event.is_set():
                if self.stop_event.is_set() or self._aborted:
                    return {"ok": False, "reason": "aborted", "done": 0, "failed": len(self.targets)}
                await asyncio.sleep(0.08)

            if self._aborted or self.stop_event.is_set() or not self.targets:
                return {"ok": False, "reason": "aborted", "done": 0, "failed": len(self.targets)}

            can_read = await self._populate_slices_and_refs()
            if not can_read:
                return {"ok": False, "reason": "bots_cannot_read_group", "done": 0, "failed": len(self.targets)}

            # Progress emitter background task
            stop_emitter = False

            async def _emitter() -> None:
                while not stop_emitter and not self.stop_event.is_set():
                    if self.progress_cb:
                        self.progress_cb(self._build_snapshot())
                    await asyncio.sleep(0.25)

            emit_task = asyncio.create_task(_emitter())
            workers: List[asyncio.Task[Any]] = []
            # 2 concurrent pipelines per bot keeps Telegram DC throughput flat at maximum
            total_big_slices = sum(len(fw.slices) for fw in self.file_works)
            slots_per_bot = 2 if total_big_slices >= len(self._clients) * 2 else 1

            try:
                for b_idx in sorted(self._clients):
                    for slot in range(slots_per_bot):
                        workers.append(asyncio.create_task(self._worker_loop(b_idx, slot, tg_proxy)))
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                stop_emitter = True
                emit_task.cancel()
                try:
                    await emit_task
                except BaseException:
                    pass
                for fw in self.file_works:
                    fw.close_handle()
                    if self.stop_event.is_set() and fw.status != "done" and fw.part_path.exists():
                        try:
                            fw.part_path.unlink()
                        except OSError:
                            pass

            if self.progress_cb:
                self.progress_cb(self._build_snapshot())

            done_cnt = sum(1 for fw in self.file_works if fw.status == "done")
            failed_cnt = sum(1 for fw in self.file_works if fw.status != "done")

            # Clean temporary messages from the Swarm Group using any admin bot (silently ignores if not admin)
            if self.auto_clean and self._forwarded_msg_ids:
                for b_idx, client in self._clients.items():
                    try:
                        await client.delete_messages(self._peer, self._forwarded_msg_ids)
                        self._log(_tr(self.lang, "Временные сообщения очищены из группы.", "Cleaned up temporary messages from Swarm group."))
                        break
                    except Exception:
                        continue

            first_err = next((fw.error for fw in self.file_works if fw.status != "done" and fw.error), "")
            return {
                "ok": len(self.file_works) > 0 and done_cnt == len(self.file_works) and not self.stop_event.is_set(),
                "reason": "stopped" if self.stop_event.is_set() else first_err,
                "done": done_cnt,
                "failed": failed_cnt,
            }
        finally:
            await asyncio.gather(*[c.disconnect() for c in self._clients.values()], return_exceptions=True)
            self._clients.clear()


async def _async_iter_with_timeout(ait: Any, timeout: float):
    """Yield items from an async iterator enforcing a per-chunk timeout."""
    it = ait.__aiter__()
    while True:
        try:
            chunk = await asyncio.wait_for(it.__anext__(), timeout=timeout)
            yield chunk
        except StopAsyncIteration:
            return
