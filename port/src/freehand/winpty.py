"""A Windows pseudo console (ConPTY) for the web's integrated terminals, with no third-party package.

ConPTY is the Win32 API Windows Terminal uses: a console host with no window, fed by two pipes. Python's `pty` and
`termios` do not exist on Windows, so the few calls needed are made here through ctypes. Windows 10 1809 (build
17763) or later has it; `Terminal` checks before asking for one.
"""
from __future__ import annotations

import ctypes
import msvcrt
import os
import queue
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from typing import Any

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESTDHANDLES = 0x00000100
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
WAIT_TIMEOUT = 258


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)), ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


kernel32.CreatePseudoConsole.argtypes = [COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.HANDLE)]
kernel32.CreatePseudoConsole.restype = ctypes.c_long
kernel32.ResizePseudoConsole.argtypes = [wintypes.HANDLE, COORD]
kernel32.ResizePseudoConsole.restype = ctypes.c_long
kernel32.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
kernel32.ClosePseudoConsole.restype = None
kernel32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
                                ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD]
kernel32.CreatePipe.restype = wintypes.BOOL
kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                       ctypes.POINTER(ctypes.c_size_t)]
kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                               ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
kernel32.DeleteProcThreadAttributeList.restype = None
kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                    wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                    ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION)]
kernel32.CreateProcessW.restype = wintypes.BOOL
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def _check(ok: Any, what: str) -> None:
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error(), what)


def _environment_block(env: dict[str, str], cwd: str) -> ctypes.Array[Any]:
    r"""A CREATE_UNICODE_ENVIRONMENT block: sorted `NAME=value` entries and the per-drive current directories
    (`=C:=C:\dir`) Windows expects to find."""
    entries = [f"{k}={v}" for k, v in env.items() if k and "=" not in k]
    drive = os.path.splitdrive(cwd)[0]
    if len(drive) == 2 and drive.endswith(":"):
        entries.append(f"={drive.upper()}={cwd}")
    entries.sort(key=str.casefold)
    text = chr(0).join(entries) + chr(0) + chr(0)
    return ctypes.create_unicode_buffer(text)


class ConPty:
    """One shell attached to a pseudo console with separate input and output pipes."""

    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], rows: int = 30, cols: int = 100) -> None:
        if sys.platform != "win32":
            raise OSError("ConPTY is Windows-only")
        self.argv, self.pid, self.exit_code = argv, 0, None
        self._hpc = wintypes.HANDLE()
        self._process: wintypes.HANDLE | None = None
        self._output_fd = -1
        self._input_fd = -1
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
        self._closed = threading.Event()
        self._writer = threading.Thread(target=self._write_loop, daemon=True, name="freehand-conpty-writer")
        try:
            self._open_pipes(rows, cols)
            self._spawn(cwd, env)
            self._writer.start()
        except BaseException:
            # No reader has started, so ClosePseudoConsole can only finish if the output pipe is closed first.
            if self._output_fd >= 0:
                os.close(self._output_fd)
                self._output_fd = -1
            self.close()
            raise

    def _open_pipes(self, rows: int, cols: int) -> None:
        handles = []
        try:
            input_read, input_write = self._pipe()
            handles.extend((input_read, input_write))
            output_read, output_write = self._pipe()
            handles.extend((output_read, output_write))
            size = COORD(max(10, min(cols, 500)), max(2, min(rows, 200)))
            result = kernel32.CreatePseudoConsole(size, input_read, output_write, 0, ctypes.byref(self._hpc))
            if result != 0:
                raise OSError(f"CreatePseudoConsole failed (0x{result & 0xFFFFFFFF:08x})")
            self._output_fd = self._take_fd(output_read, os.O_RDONLY)
            self._input_fd = self._take_fd(input_write, os.O_WRONLY)
        finally:
            for handle in handles:
                if handle.value is not None:
                    kernel32.CloseHandle(handle)

    @staticmethod
    def _pipe() -> tuple[wintypes.HANDLE, wintypes.HANDLE]:
        read, write = wintypes.HANDLE(), wintypes.HANDLE()
        _check(kernel32.CreatePipe(ctypes.byref(read), ctypes.byref(write), None, 0), "CreatePipe")
        return read, write

    @staticmethod
    def _take_fd(handle: wintypes.HANDLE, mode: int) -> int:
        fd = msvcrt.open_osfhandle(int(handle.value), mode | os.O_BINARY | os.O_NOINHERIT)
        handle.value = None
        return fd

    def _spawn(self, cwd: str, env: dict[str, str]) -> None:
        size = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        _check(kernel32.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)),
               "InitializeProcThreadAttributeList")
        process = PROCESS_INFORMATION()
        try:
            startup = self._startup_info(attributes)
            _check(kernel32.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                                                      self._hpc, ctypes.sizeof(wintypes.HANDLE),
                                                      None, None), "UpdateProcThreadAttribute")
            environment = _environment_block(env, cwd)
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(self.argv))
            _check(kernel32.CreateProcessW(self.argv[0], command, None, None, False,
                                           EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                                           ctypes.cast(environment, ctypes.c_void_p), cwd,
                                           ctypes.byref(startup), ctypes.byref(process)), "CreateProcessW")
        finally:
            kernel32.DeleteProcThreadAttributeList(attributes)
        kernel32.CloseHandle(process.hThread)
        self._process = process.hProcess
        self.pid = process.dwProcessId

    @staticmethod
    def _startup_info(attributes: Any) -> STARTUPINFOEXW:
        """The STARTUPINFOEX a child of a pseudo console starts with.

        STARTF_USESTDHANDLES is what makes the console handles the child's own: without it a child of a process whose
        stdout is redirected (Freehand's web server, the desktop app, `freehand doctor | tee`) keeps the parent's
        pipe and writes there instead of into the pseudo console, so the terminal stays empty. Windows Terminal sets
        the same flag, with the hStd* fields left null.
        """
        startup = STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
        return startup

    def _write_loop(self) -> None:
        try:
            while not self._closed.is_set():
                data = self._queue.get()
                while data and not self._closed.is_set():
                    data = data[os.write(self._input_fd, data):]
        except OSError:
            return

    def read(self, size: int) -> bytes:
        with self._read_lock:
            return os.read(self._output_fd, size) if self._output_fd >= 0 else b""

    def write(self, data: bytes) -> None:
        with self._lock:
            if self._closed.is_set() or self._poll() is not None or not self._writer.is_alive():
                raise ValueError("This terminal has exited. Start a new terminal.")
            try:
                self._queue.put_nowait(data)
            except queue.Full:
                raise ValueError("Terminal input is busy. Try again once the running command reads input.") from None

    def resize(self, rows: int, cols: int) -> None:
        with self._lock:
            if not self._closed.is_set() and self._poll() is None:
                kernel32.ResizePseudoConsole(self._hpc, COORD(max(10, min(cols, 500)), max(2, min(rows, 200))))

    def poll(self) -> int | None:
        with self._lock:
            return self._poll()

    def _poll(self) -> int | None:
        if self._process is None:
            return self.exit_code
        if kernel32.WaitForSingleObject(self._process, 0) == WAIT_TIMEOUT:
            return None
        code = wintypes.DWORD()
        self.exit_code = code.value if kernel32.GetExitCodeProcess(self._process, ctypes.byref(code)) else 1
        return self.exit_code

    def wait(self, timeout: float | None = None) -> int | None:
        end = time.monotonic() + timeout if timeout is not None else None
        while self.poll() is None:
            if end is not None and time.monotonic() >= end:
                raise subprocess.TimeoutExpired(self.argv[0], timeout)
            time.sleep(0.05)
        return self.exit_code

    def close(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            running = self._process is not None and self._poll() is None
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass                             # the writer will see _closed before waiting for input again
        try:
            if running:
                from freehand.runtime import host
                host.kill_pid(self.pid)
                try:
                    self.wait(2)
                except subprocess.TimeoutExpired:
                    kernel32.TerminateProcess(self._process, 1)
        finally:
            # Leave the output reader running while conhost writes its final screen update.
            if self._hpc:
                kernel32.ClosePseudoConsole(self._hpc)
            if self._writer.ident is not None:
                self._writer.join()
            if self._input_fd >= 0:
                os.close(self._input_fd)
            with self._read_lock:
                if self._output_fd >= 0:
                    os.close(self._output_fd)
                    self._output_fd = -1
            with self._lock:
                if self._process is not None:
                    code = self._poll()
                    self.exit_code = code if code is not None else 1
                    kernel32.CloseHandle(self._process)
                    self._process = None


_probe: bool | None = None
_probe_lock = threading.Lock()


def conpty_works(timeout: float = 4.0) -> bool:
    """Whether this Windows session actually delivers a child's output through a pseudo console.

    CreatePseudoConsole can succeed and a headless conhost start while the child still lands on the parent console
    (seen in some locked-down or remote sessions). The web terminal probes once, then says so instead of showing a
    blank screen. The answer is cached for the process.
    """
    global _probe
    with _probe_lock:
        if _probe is None:
            _probe = _probe_console(timeout)
        return _probe


def _probe_console(timeout: float) -> bool:
    from freehand.runtime import host
    marker = b"freehand-conpty"
    ready = threading.Event()
    found = threading.Event()

    def drain(console: ConPty) -> None:
        tail = b""
        try:
            while data := console.read(4096):
                if marker in tail + data:
                    found.set()
                    ready.set()
                tail = data[-len(marker):]
        except OSError:
            pass
        finally:
            ready.set()

    console = None
    try:
        env = host.shell_env(dict(os.environ))
        console = ConPty([os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe"),
                          "/d", "/c", "echo freehand-conpty"], os.environ["SystemRoot"], env,
                         24, 80)
        reader = threading.Thread(target=drain, args=(console,), daemon=True)
        reader.start()
        ready.wait(timeout)
        return found.is_set()
    except (OSError, KeyError):
        return False
    finally:
        if console is not None:
            console.close()
