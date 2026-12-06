"""Lightweight local SOCKS5 -> MTProto (plain, dd & ee FakeTLS) relay for tdl."""
import base64
import hashlib
import hmac
import os
import select
import selectors
import socket
import struct
import threading
import time
from typing import Optional, Tuple

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

TLS_CCS = b"\x14\x03\x03\x00\x01\x01"
TLS_MAX_RECORD = 16384


# Telegram Production DC IP prefixes -> DC IDs
def infer_dc_id(ip: str) -> int:
    if ip.startswith("149.154.175.5"):
        return 1
    if ip.startswith("149.154.167.5") or ip.startswith("149.154.167.4"):
        return 2
    if ip.startswith("149.154.175.10"):
        return 3
    if ip.startswith("149.154.167.9") or ip.startswith("91.108.4.") or ip.startswith("91.108.8."):
        return 4
    if ip.startswith("91.108.56."):
        return 5
    return 2


def parse_mtproto_secret(raw_secret: str) -> Tuple[str, bytes, str]:
    """Parse MTProto secret (hex or base64url) -> (mode, secret16, faketls_domain)."""
    s = (raw_secret or "").strip()
    if not s:
        raise ValueError("Укажите секрет MTProto-прокси.")

    low = s.lower()
    is_hex = all(c in "0123456789abcdef" for c in low)
    if is_hex:
        if low.startswith("ee") and len(low) >= 34 and len(low) % 2 == 0:
            sec = bytes.fromhex(low[2:34])
            dom_bytes = bytes.fromhex(low[34:]) if len(low) > 34 else b""
            domain = dom_bytes.decode("utf-8", errors="ignore").strip() or "google.com"
            return "faketls", sec, domain
        if low.startswith("dd") and len(low) == 34:
            return "dd", bytes.fromhex(low[2:34]), ""
        if len(low) == 32:
            return "plain", bytes.fromhex(low), ""

    # Support Telegram base64url secrets (e.g., from t.me/proxy?secret=7jK...)
    try:
        padded = s.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        raw = base64.b64decode(padded, validate=True)
        if len(raw) == 16:
            return "plain", raw, ""
        if len(raw) == 17 and raw[0] == 0xDD:
            return "dd", raw[1:17], ""
        if len(raw) >= 17 and raw[0] == 0xEE:
            domain = raw[17:].decode("utf-8", errors="ignore").strip() or "google.com"
            return "faketls", raw[1:17], domain
    except Exception:
        pass

    raise ValueError(
        "Некорректный секрет MTProto: ожидается 32 hex (обычный), 34 hex (dd...), или FakeTLS (ee... / base64)."
    )


class _IdentityCipher:
    """No-op cipher when local SOCKS5 client sends raw MTProto transport (e.g. tdl Intermediate)."""
    def update(self, data: bytes) -> bytes:
        return data


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return b""
        buf.extend(chunk)
    return bytes(buf)


def _make_ctr_cipher(key: bytes, iv: bytes):
    return Cipher(algorithms.AES(key), modes.CTR(iv))


def _build_proxy_init(proto_tag: bytes, dc_id: int, secret_bytes: bytes) -> Tuple[bytes, object, object]:
    forbidden = {
        b"HEAD", b"POST", b"GET ", b"OPTI",
        b"\x16\x03\x01\x02", b"\xef\xef\xef\xef", b"\xee\xee\xee\xee", b"\xdd\xdd\xdd\xdd",
    }
    while True:
        buf = bytearray(os.urandom(64))
        if buf[0] == 0xEF:
            continue
        if bytes(buf[:4]) in forbidden:
            continue
        if buf[4:8] == b"\x00\x00\x00\x00":
            continue
        break

    buf[56:60] = proto_tag
    buf[60:62] = struct.pack("<h", dc_id)

    enc_key = hashlib.sha256(bytes(buf[8:40]) + secret_bytes).digest()
    enc_iv = bytes(buf[40:56])

    rev = bytes(buf[8:56])[::-1]
    dec_key = hashlib.sha256(rev[:32] + secret_bytes).digest()
    dec_iv = rev[32:48]

    enc = _make_ctr_cipher(enc_key, enc_iv).encryptor()
    dec = _make_ctr_cipher(dec_key, dec_iv).decryptor()

    encrypted_init = enc.update(bytes(buf))
    final_init = bytearray(buf)
    final_init[56:64] = encrypted_init[56:64]
    return bytes(final_init), enc, dec


def _unwrap_client_init(client_init: bytes) -> Tuple[bytes, object, object]:
    dec_key = bytes(client_init[8:40])
    dec_iv = bytes(client_init[40:56])
    rev = client_init[8:56][::-1]
    enc_key = rev[:32]
    enc_iv = rev[32:48]

    c_dec = _make_ctr_cipher(dec_key, dec_iv).decryptor()
    c_enc = _make_ctr_cipher(enc_key, enc_iv).encryptor()

    decrypted = c_dec.update(client_init)
    proto_tag = decrypted[56:60]
    return proto_tag, c_dec, c_enc


def _tls_ext(ext_type: int, data: bytes) -> bytes:
    return struct.pack(">HH", ext_type, len(data)) + data


def build_faketls_client_hello(secret16: bytes, domain: str, ts: Optional[int] = None) -> bytes:
    """Construct an authentic TLS 1.3 ClientHello signed with FakeTLS HMAC-SHA256."""
    host_bytes = (domain or "google.com").encode("ascii", errors="ignore") or b"google.com"
    sni_entry = b"\x00" + struct.pack(">H", len(host_bytes)) + host_bytes
    sni_payload = struct.pack(">H", len(sni_entry)) + sni_entry

    x25519_pub = X25519PrivateKey.generate().public_key().public_bytes_raw()
    key_share_entry = b"\x00\x1d\x00\x20" + x25519_pub
    key_share_payload = struct.pack(">H", len(key_share_entry)) + key_share_entry

    exts_base = b"".join([
        _tls_ext(0x0000, sni_payload),
        _tls_ext(0x0017, b""),
        _tls_ext(0xFF01, b"\x00"),
        _tls_ext(0x000A, b"\x00\x06\x00\x1D\x00\x17\x00\x18"),
        _tls_ext(0x000B, b"\x01\x00"),
        _tls_ext(0x0023, b""),
        _tls_ext(0x0010, b"\x00\x0C\x02h2\x08http/1.1"),
        _tls_ext(0x0005, b"\x01\x00\x00\x00\x00"),
        _tls_ext(0x000D, b"\x00\x10\x04\x03\x08\x04\x04\x01\x05\x03\x08\x05\x05\x01\x08\x06\x06\x01"),
        _tls_ext(0x0012, b""),
        _tls_ext(0x0033, key_share_payload),
        _tls_ext(0x002D, b"\x01\x01"),
        _tls_ext(0x002B, b"\x04\x03\x04\x03\x03"),
    ])

    ciphers = bytes.fromhex("130113021303c02bc02fc02cc030cca9cca8c013c014009c009d002f0035")
    session_id = os.urandom(32)

    prefix = (
        b"\x03\x03"
        + (b"\x00" * 32)
        + b"\x20" + session_id
        + struct.pack(">H", len(ciphers)) + ciphers
        + b"\x01\x00"
    )

    # Pad total record to 517 bytes (standard BoringSSL ClientHello size)
    # 5 (record) + 4 (handshake) + len(prefix) + 2 (exts len) + len(exts_base)
    cur_total = 5 + 4 + len(prefix) + 2 + len(exts_base)
    if cur_total + 4 < 517:
        pad_len = 517 - cur_total - 4
        exts = exts_base + _tls_ext(0x0015, b"\x00" * pad_len)
    else:
        exts = exts_base

    body = prefix + struct.pack(">H", len(exts)) + exts
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    record = bytearray(b"\x16\x03\x01" + struct.pack(">H", len(handshake)) + handshake)

    digest = hmac.new(secret16, bytes(record), hashlib.sha256).digest()
    now_ts = int(time.time()) if ts is None else int(ts)
    ts_bytes = struct.pack("<I", now_ts & 0xFFFFFFFF)
    rnd = bytearray(digest)
    for i in range(4):
        rnd[28 + i] ^= ts_bytes[i]

    # ClientHello.random sits at bytes [11:43] inside the TLS record
    record[11:43] = rnd
    return bytes(record)


def wrap_tls_app_data(payload: bytes) -> bytes:
    """Wrap arbitrary payload bytes into one or more TLS 1.2 ApplicationData records."""
    if not payload:
        return b""
    out = bytearray()
    for off in range(0, len(payload), TLS_MAX_RECORD):
        chunk = payload[off:off + TLS_MAX_RECORD]
        out.extend(b"\x17\x03\x03")
        out.extend(struct.pack(">H", len(chunk)))
        out.extend(chunk)
    return bytes(out)


def unwrap_tls_records(buf: bytearray) -> Tuple[list, Optional[int]]:
    """Extract complete TLS records -> ([(rtype, payload), ...], needed_more_bytes)."""
    records = []
    pos = 0
    total = len(buf)
    while total - pos >= 5:
        rtype = buf[pos]
        rec_len = struct.unpack(">H", buf[pos + 3:pos + 5])[0]
        if total - pos < 5 + rec_len:
            break
        payload = bytes(buf[pos + 5:pos + 5 + rec_len])
        records.append((rtype, payload))
        pos += 5 + rec_len
    if pos > 0:
        del buf[:pos]
    return records, None


def _faketls_client_handshake(remote: socket.socket, secret16: bytes, domain: str) -> bytearray:
    """Perform FakeTLS ClientHello/ServerHello handshake, returning leftover bytes after CCS flight."""
    hello = build_faketls_client_hello(secret16, domain)
    remote.sendall(hello)

    rx = bytearray()
    got_sh = False
    got_ccs = False
    deadline = time.monotonic() + 6.0

    while not (got_sh and got_ccs):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("Истекло время ожидания ответа FakeTLS ServerHello от прокси.")
        remote.settimeout(min(rem, 2.0))
        chunk = remote.recv(16384)
        if not chunk:
            raise ConnectionError("Прокси закрыл соединение при проверке FakeTLS (проверьте секрет ee...).")
        rx.extend(chunk)
        recs, _ = unwrap_tls_records(rx)
        for rtype, payload in recs:
            if rtype == 0x16 and len(payload) > 4 and payload[0] == 0x02:
                got_sh = True
            elif rtype == 0x14:
                got_ccs = True
            elif rtype == 0x15:
                raise ConnectionError("Прокси отклонил FakeTLS рукопожатие (TLS Alert).")

    # Drain any dummy TLS 1.3 EncryptedExtensions / Certificate (0x17) sent in ServerHello flight
    # before we send CCS + obfuscated2 init (DC never sends MTProto before client init).
    drain_until = time.monotonic() + 0.04
    while time.monotonic() < drain_until:
        r, _, _ = select.select([remote], [], [], 0.015)
        if not r:
            break
        chunk = remote.recv(16384)
        if not chunk:
            break
        rx.extend(chunk)
        recs, _ = unwrap_tls_records(rx)
        for rtype, _ in recs:
            if rtype == 0x15:
                raise ConnectionError("Прокси разорвал FakeTLS соединение.")
    return rx


def ping_mtproto_dc(host: str, port: int, secret: str, dc_id: int = 2, timeout: float = 4.0) -> int:
    """Connect through MTProto proxy and perform a real req_pq_multi ping to Telegram DC."""
    sec_mode, sec_bytes, domain = parse_mtproto_secret(secret)
    remote = socket.create_connection((host, int(port)), timeout=timeout)
    try:
        remote.settimeout(timeout)
        rx_leftover = bytearray()
        if sec_mode == "faketls":
            rx_leftover = _faketls_client_handshake(remote, sec_bytes, domain)
            remote.sendall(TLS_CCS)

        proto_tag = b"\xdd\xdd\xdd\xdd" if sec_mode in ("dd", "faketls") else b"\xee\xee\xee\xee"
        proxy_init, rem_enc, rem_dec = _build_proxy_init(proto_tag, dc_id, sec_bytes)

        # Build unencrypted MTProto req_pq_multi packet inside intermediate framing
        msg_id = (int(time.time()) << 32) | 4
        req_pq_body = struct.pack("<I", 0xBE7E8EF1) + os.urandom(16)
        mtproto_msg = struct.pack("<qqi", 0, msg_id, len(req_pq_body)) + req_pq_body
        if sec_mode in ("dd", "faketls"):
            # Padded intermediate: length + payload + random padding (0..15)
            pad = os.urandom(4)
            pkt = mtproto_msg + pad
            framed = struct.pack("<i", len(pkt)) + pkt
        else:
            framed = struct.pack("<i", len(mtproto_msg)) + mtproto_msg

        enc_pkt = proxy_init + rem_enc.update(framed)
        t0 = time.perf_counter()
        if sec_mode == "faketls":
            remote.sendall(wrap_tls_app_data(enc_pkt))
        else:
            remote.sendall(enc_pkt)

        # Wait for Telegram DC resPQ reply (> 40 bytes decrypted)
        dec_buf = bytearray()
        deadline = time.monotonic() + timeout
        while len(dec_buf) < 40:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Прокси не получил ответ от серверов Telegram (таймаут resPQ).")
            remote.settimeout(rem)
            if rx_leftover:
                data = bytes(rx_leftover)
                rx_leftover.clear()
            else:
                data = remote.recv(4096)
                if not data:
                    raise ConnectionError("Прокси закрыл канал до ответа серверов Telegram (неверный секрет или порт).")
            if sec_mode == "faketls":
                rx_leftover.extend(data)
                recs, _ = unwrap_tls_records(rx_leftover)
                for rtype, payload in recs:
                    if rtype == 0x17:
                        dec_buf.extend(rem_dec.update(payload))
                    elif rtype == 0x15:
                        raise ConnectionError("Прокси закрыл FakeTLS-канал (проверьте секрет).")
            else:
                dec_buf.extend(rem_dec.update(data))

        return max(1, int(round((time.perf_counter() - t0) * 1000)))
    finally:
        try:
            remote.close()
        except OSError:
            pass


def _tune_socket(sock: socket.socket) -> None:
    """Maximize TCP buffer throughput and reduce Nagle latency on relay sockets."""
    for opt in (
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        (socket.SOL_SOCKET, socket.SO_RCVBUF, 524288),
        (socket.SOL_SOCKET, socket.SO_SNDBUF, 524288),
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    ):
        try:
            sock.setsockopt(*opt)
        except OSError:
            pass


class MtprotoLocalBridge:
    def __init__(self) -> None:
        self._server: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self.local_port: int = 0
        self.remote_host: str = ""
        self.remote_port: int = 0
        self.secret_bytes: bytes = b""
        self.sec_mode: str = "plain"
        self.sni_domain: str = ""
        self._raw_secret: str = ""

    def start(self, host: str, port: int, secret: str) -> int:
        if (
            self._running
            and self._server is not None
            and self.local_port > 0
            and self.remote_host == host
            and self.remote_port == int(port)
            and self._raw_secret == secret
        ):
            return self.local_port

        self.stop()
        mode, sec_bytes, domain = parse_mtproto_secret(secret)

        self.remote_host = host
        self.remote_port = int(port)
        self.secret_bytes = sec_bytes
        self.sec_mode = mode
        self.sni_domain = domain
        self._raw_secret = secret

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        srv.settimeout(1.0)
        self._server = srv
        self.local_port = srv.getsockname()[1]
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.local_port

    def stop(self) -> None:
        self._running = False
        if self._server:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        self.local_port = 0
        self._raw_secret = ""

    def _accept_loop(self) -> None:
        while self._running and self._server:
            try:
                cli, _ = self._server.accept()
                threading.Thread(target=self._handle_client, args=(cli,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break

    def _handle_client(self, cli: socket.socket) -> None:
        remote: Optional[socket.socket] = None
        try:
            cli.settimeout(15.0)
            # 1. SOCKS5 Greeting
            ver_n = cli.recv(2)
            if len(ver_n) < 2 or ver_n[0] != 5:
                return
            _methods = cli.recv(ver_n[1])
            cli.sendall(b"\x05\x00")  # No auth

            # 2. SOCKS5 CONNECT Request
            req = cli.recv(4)
            if len(req) < 4 or req[1] != 1:
                return
            atyp = req[3]
            if atyp == 1:
                dest_ip = socket.inet_ntoa(cli.recv(4))
            elif atyp == 3:
                dlen = cli.recv(1)[0]
                dest_ip = cli.recv(dlen).decode("utf-8", errors="ignore")
            elif atyp == 4:
                dest_ip = socket.inet_ntop(socket.AF_INET6, cli.recv(16))
            else:
                return
            _dest_port = struct.unpack("!H", cli.recv(2))[0]

            # Connect to MTProto proxy server
            remote = socket.create_connection((self.remote_host, self.remote_port), timeout=15.0)
            _tune_socket(remote)
            _tune_socket(cli)

            tls_rx = bytearray()
            is_faketls = self.sec_mode == "faketls"
            if is_faketls:
                tls_rx = _faketls_client_handshake(remote, self.secret_bytes, self.sni_domain)

            # Reply SOCKS5 success
            cli.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")

            # 3. Inspect client's initial MTProto header:
            #    tdl/gotd sends 4-byte raw Intermediate (0xeeeeeeee) / Padded (0xdddddddd) / Abridged (0xefefefef),
            #    while obfuscated2 clients send a 64-byte encrypted header.
            hdr4 = _recv_exact(cli, 4)
            if len(hdr4) < 4:
                return

            if hdr4 in (b"\xee\xee\xee\xee", b"\xdd\xdd\xdd\xdd", b"\xef\xef\xef\xef"):
                proto_tag = hdr4
                cli_dec = _IdentityCipher()
                cli_enc = _IdentityCipher()
            else:
                rest60 = _recv_exact(cli, 60)
                if len(rest60) < 60:
                    return
                proto_tag, cli_dec, cli_enc = _unwrap_client_init(hdr4 + rest60)

            dc_id = infer_dc_id(dest_ip)
            proxy_init, rem_enc, rem_dec = _build_proxy_init(proto_tag, dc_id, self.secret_bytes)

            if is_faketls:
                remote.sendall(TLS_CCS + wrap_tls_app_data(proxy_init))
            else:
                remote.sendall(proxy_init)

            cli.settimeout(None)
            remote.settimeout(None)

            # Flush any buffered TLS ApplicationData that arrived after CCS
            if is_faketls and tls_rx:
                recs, _ = unwrap_tls_records(tls_rx)
                for rtype, payload in recs:
                    if rtype == 0x17 and payload:
                        cli.sendall(cli_enc.update(rem_dec.update(payload)))

            sel = selectors.DefaultSelector()
            sel.register(cli, selectors.EVENT_READ, data=0)
            sel.register(remote, selectors.EVENT_READ, data=1)
            chunk_sz = 262144
            try:
                while self._running:
                    events = sel.select(timeout=30.0)
                    if not events:
                        continue
                    for key, _ in events:
                        if key.data == 0:
                            data = cli.recv(chunk_sz)
                            if not data:
                                return
                            out = rem_enc.update(cli_dec.update(data))
                            remote.sendall(wrap_tls_app_data(out) if is_faketls else out)
                        else:
                            data = remote.recv(chunk_sz)
                            if not data:
                                return
                            if is_faketls:
                                tls_rx.extend(data)
                                recs, _ = unwrap_tls_records(tls_rx)
                                for rtype, payload in recs:
                                    if rtype == 0x17 and payload:
                                        cli.sendall(cli_enc.update(rem_dec.update(payload)))
                                    elif rtype == 0x15:
                                        return
                            else:
                                cli.sendall(cli_enc.update(rem_dec.update(data)))
            finally:
                try:
                    sel.close()
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            try:
                cli.close()
            except OSError:
                pass
            if remote:
                try:
                    remote.close()
                except OSError:
                    pass
