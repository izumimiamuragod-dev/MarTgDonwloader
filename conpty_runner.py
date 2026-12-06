"""Minimal Win32 ConPTY (CreatePseudoConsole) subprocess runner for interactive CLI prompts on Windows."""
import ctypes
import ctypes.wintypes as wt
import subprocess
import time
from typing import Dict, List, Optional

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

HPCON = wt.HANDLE
SIZE_T = ctypes.c_size_t
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STILL_ACTIVE = 259


class _COORD(ctypes.Structure):
    _fields_ = [("X", wt.SHORT), ("Y", wt.SHORT)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("lpReserved", wt.LPWSTR),
        ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR),
        ("dwX", wt.DWORD),
        ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD),
        ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD),
        ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD),
        ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wt.HANDLE),
        ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE),
        ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD),
        ("dwThreadId", wt.DWORD),
    ]


kernel32.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.c_void_p, wt.DWORD]
kernel32.CreatePipe.restype = wt.BOOL
kernel32.CreatePseudoConsole.argtypes = [_COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(HPCON)]
kernel32.CreatePseudoConsole.restype = ctypes.HRESULT
kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(SIZE_T)]
kernel32.InitializeProcThreadAttributeList.restype = wt.BOOL
kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wt.DWORD, SIZE_T, ctypes.c_void_p, SIZE_T, ctypes.c_void_p, ctypes.c_void_p]
kernel32.UpdateProcThreadAttribute.restype = wt.BOOL
kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
kernel32.CreateProcessW.argtypes = [
    wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD,
    ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(_STARTUPINFOEXW), ctypes.POINTER(_PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = wt.BOOL
kernel32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.ReadFile.restype = wt.BOOL
kernel32.PeekNamedPipe.argtypes = [
    wt.HANDLE, ctypes.c_void_p, wt.DWORD,
    ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
]
kernel32.PeekNamedPipe.restype = wt.BOOL
kernel32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.WriteFile.restype = wt.BOOL
kernel32.ClosePseudoConsole.argtypes = [HPCON]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.GetExitCodeProcess.restype = wt.BOOL
kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
kernel32.TerminateProcess.restype = wt.BOOL


class ConPtyProcess:
    """Headless Windows PseudoConsole process supporting Console stdin (e.g. Go term.ReadPassword)."""

    def __init__(self, cmd: List[str], env: Optional[Dict[str, str]] = None, cols: int = 120, rows: int = 70) -> None:
        self._in_w: Optional[wt.HANDLE] = None
        self._out_r: Optional[wt.HANDLE] = None
        self._hpc: Optional[HPCON] = None
        self._pi = _PROCESS_INFORMATION()
        self._attr_buf = None
        self._closed = False

        in_r, in_w = wt.HANDLE(), wt.HANDLE()
        out_r, out_w = wt.HANDLE(), wt.HANDLE()
        if not kernel32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0):
            raise OSError("CreatePipe(in) failed")
        if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
            kernel32.CloseHandle(in_r)
            kernel32.CloseHandle(in_w)
            raise OSError("CreatePipe(out) failed")

        hpc = HPCON()
        hr = kernel32.CreatePseudoConsole(_COORD(cols, rows), in_r, out_w, 0, ctypes.byref(hpc))
        kernel32.CloseHandle(in_r)
        kernel32.CloseHandle(out_w)
        if hr != 0:
            kernel32.CloseHandle(in_w)
            kernel32.CloseHandle(out_r)
            raise OSError(f"CreatePseudoConsole failed: 0x{hr & 0xFFFFFFFF:08x}")

        self._in_w = in_w
        self._out_r = out_r
        self._hpc = hpc

        attr_size = SIZE_T(0)
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            self.close()
            raise OSError("InitializeProcThreadAttributeList failed")
        self._attr_buf = attr_buf

        if not kernel32.UpdateProcThreadAttribute(
            attr_buf, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, hpc, ctypes.sizeof(HPCON), None, None
        ):
            self.close()
            raise OSError("UpdateProcThreadAttribute failed")

        si = _STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        # Prevent child from inheriting parent's redirected pipe handles so it binds to ConPTY CONIN$/CONOUT$
        si.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES (with NULL std handles)
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        env_buf = None
        flags = EXTENDED_STARTUPINFO_PRESENT
        if env is not None:
            env_str = "\0".join(f"{k}={v}" for k, v in env.items()) + "\0\0"
            env_raw = env_str.encode("utf-16-le")
            env_buf = ctypes.create_string_buffer(env_raw, len(env_raw))
            flags |= CREATE_UNICODE_ENVIRONMENT

        cmd_line = subprocess.list2cmdline(cmd)
        ok = kernel32.CreateProcessW(
            None,
            cmd_line,
            None,
            None,
            False,
            flags,
            env_buf,
            None,
            ctypes.byref(si),
            ctypes.byref(self._pi),
        )
        if not ok:
            err = ctypes.get_last_error()
            self.close()
            raise OSError(f"CreateProcessW failed (err={err})")

    def read_chunk(self, size: int = 4096) -> bytes:
        if not self._out_r or self._closed:
            return b""
        avail = wt.DWORD(0)
        exited_at: Optional[float] = None
        while not self._closed and self._out_r:
            ok_peek = kernel32.PeekNamedPipe(self._out_r, None, 0, None, ctypes.byref(avail), None)
            if not ok_peek:
                return b""
            if avail.value > 0:
                to_read = min(size, int(avail.value))
                buf = ctypes.create_string_buffer(to_read)
                read_n = wt.DWORD(0)
                ok = kernel32.ReadFile(self._out_r, buf, to_read, ctypes.byref(read_n), None)
                if not ok or read_n.value == 0:
                    return b""
                return buf.raw[:read_n.value]
            if self.poll() is not None:
                if exited_at is None:
                    exited_at = time.monotonic()
                elif time.monotonic() - exited_at >= 0.08:
                    return b""
            time.sleep(0.015)
        return b""

    def write_input(self, data: bytes) -> None:
        if not self._in_w or not data:
            raise OSError("ConPTY input closed")
        written = wt.DWORD(0)
        buf = ctypes.create_string_buffer(data, len(data))
        if not kernel32.WriteFile(self._in_w, buf, len(data), ctypes.byref(written), None):
            raise OSError(f"WriteFile failed (err={ctypes.get_last_error()})")

    def poll(self) -> Optional[int]:
        if not self._pi.hProcess:
            return 0
        ec = wt.DWORD(STILL_ACTIVE)
        if kernel32.GetExitCodeProcess(self._pi.hProcess, ctypes.byref(ec)):
            return None if ec.value == STILL_ACTIVE else int(ec.value)
        return 0

    def wait(self, timeout_ms: int = 10000) -> int:
        if self._pi.hProcess:
            kernel32.WaitForSingleObject(self._pi.hProcess, timeout_ms)
        rc = self.poll()
        return 0 if rc is None else rc

    def terminate(self) -> None:
        try:
            if self._pi.hProcess and self.poll() is None:
                kernel32.TerminateProcess(self._pi.hProcess, 1)
        except Exception:
            pass
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Close input & output pipe handles BEFORE ClosePseudoConsole so Windows conhost never deadlocks flushing unread bytes
        for attr in ("_in_w", "_out_r"):
            h = getattr(self, attr, None)
            if h:
                try:
                    kernel32.CloseHandle(h)
                except Exception:
                    pass
                setattr(self, attr, None)
        if self._hpc:
            try:
                kernel32.ClosePseudoConsole(self._hpc)
            except Exception:
                pass
            self._hpc = None
        if self._attr_buf is not None:
            try:
                kernel32.DeleteProcThreadAttributeList(self._attr_buf)
            except Exception:
                pass
            self._attr_buf = None
        for h in (self._pi.hThread, self._pi.hProcess):
            if h:
                try:
                    kernel32.CloseHandle(h)
                except Exception:
                    pass
        self._pi.hThread = None
        self._pi.hProcess = None
