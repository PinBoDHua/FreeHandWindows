"""User-operated PTYs. They do not send commands or output to the agent."""
from __future__ import annotations

import codecs
import contextlib
import os
import queue
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from freehand.runtime import host, pylaunch

OUTPUT_LIMIT = 1_000_000
INPUT_LIMIT = 65_536


def windows_terminal_profiles(cwd: Path | None = None) -> dict[str, tuple[str, str]]:
    if os.name != "nt":
        return {}
    candidates = (
        ("bash", "bash", host.bash_path(cwd)),
        ("pwsh", "powershell", host.path_executable("pwsh", cwd)),
        ("powershell", "powershell", host.powershell_path(cwd, windows_only=True)),
        ("cmd", "cmd", host.cmd_path()),
    )
    return {profile: (kind, executable) for profile, kind, executable in candidates if executable}


def windows_terminal_env(kind: str) -> dict[str, str]:
    env = host.shell_env(dict(os.environ), kind=kind)
    if kind in ("bash", "sh"):
        # Git for Windows' login profile otherwise starts in HOME instead of the workspace.
        env["CHERE_INVOKING"] = "1"
    return env


class Terminal:
    def __init__(self, cwd: Path, owner: str, windows_shell: tuple[str, str] | None = None) -> None:
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.windows_shell = windows_shell
        self.profile = ""
        self.lock = threading.Lock()
        self._chunks: deque[str] = deque()
        self._length = self._cursor = 0
        self.started = time.time()
        self.pty = None
        self.job = None
        self._pipe_mode = False
        self._encoding = "utf-8"
        self._close_lock = threading.Lock()
        self._posix_io_lock = threading.Lock()
        self._closing = threading.Event()
        self._closed = False
        if os.name == "nt":
            self._start_windows(cwd)
        else:
            self._start_posix(cwd)
        threading.Thread(target=self._read, daemon=True, name="freehand-terminal").start()

    def _start_posix(self, cwd: Path) -> None:
        import fcntl
        import termios
        self.fd, slave = os.openpty()
        try:
            os.set_blocking(self.fd, False)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            shell = os.environ.get("SHELL") or "/bin/bash"
            env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
            command = ([sys.executable, "__terminal__", shell] if getattr(sys, "frozen", False)
                       else pylaunch.module_command("freehand.terminal_child", shell))
            self.process = subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                            start_new_session=True, env=env)
        except BaseException:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)

    def _start_windows(self, cwd: Path) -> None:
        self.windows_shell = self.windows_shell or host.shell(cwd)
        kind, executable = self.windows_shell
        power_shell_7 = kind == "powershell" and Path(executable).stem.lower() == "pwsh"
        self.profile = "pwsh" if power_shell_7 else "bash" if kind == "sh" else kind
        command = host.interactive_shell_command(self.windows_shell)
        env = {**windows_terminal_env(kind), "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        if host.conpty_supported():
            from freehand import winpty
            if winpty.conpty_works():
                try:
                    self.pty = winpty.ConPty(command, str(cwd), env)
                except OSError:
                    pass                           # the selected shell or workspace may fail after the host probe
                else:
                    self.process = self.pty
                    return
        # A pseudo console can exist and still not deliver output in locked-down or remote sessions. A line-based
        # shell is not a terminal (no full-screen programs), but it keeps commands and their output usable.
        self._pipe_mode = True
        if kind in ("bash", "sh"):
            command = [executable, "-ls"]
        elif kind == "powershell":
            command = [executable, "-NoLogo", "-Command", "-"]
            # With redirected handles in a hidden console, pwsh also uses the console code page for stdin/stdout.
            self._encoding = "oem"
        else:
            command = [executable, "/d", "/q"]
            self._encoding = "oem"
        self.process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, env=env,
                                        **host.group_kwargs())
        job = host.ProcessJob()
        if job.assign(self.process):
            self.job = job
        else:
            job.close()
        self._line_input: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
        self._line_lock = threading.Lock()
        self._line_stopped = threading.Event()
        self._line_writer = threading.Thread(target=self._write_pipe, daemon=True, name="freehand-line-input")
        self._line_writer.start()
        self._append_output("[Freehand] This Windows session does not provide a working pseudo console; "
                            "this terminal is line-based.\r\n")

    def _write_pipe(self) -> None:
        # Only this thread touches stdin. A program may stop consuming its pipe until interrupted or closed.
        with self.process.stdin as stream:
            try:
                while not self._line_stopped.is_set():
                    data = self._line_input.get()
                    if data is None:
                        break
                    pending = memoryview(data)
                    while pending and not self._line_stopped.is_set():
                        written = stream.write(pending)
                        if not written:
                            return
                        pending = pending[written:]
            except OSError:
                pass
            finally:
                self._line_stopped.set()

    def _read(self) -> None:
        decoder = codecs.getincrementaldecoder(self._encoding)("replace")
        previous_cr = False
        try:
            while True:
                if self._pipe_mode:
                    assert self.process.stdout is not None
                    data = self.process.stdout.read(16384)
                elif self.pty is not None:
                    data = self.pty.read(16384)
                else:
                    select.select([self.fd], [], [])
                    try:
                        data = os.read(self.fd, 16384)
                    except BlockingIOError:
                        continue
                if not data:
                    break
                text = decoder.decode(data)
                if self._pipe_mode and text:
                    # Pipe output may use LF alone. The terminal renderer treats LF as a vertical move only.
                    prefix = "\r" if previous_cr else ""
                    previous_cr = text.endswith("\r")
                    text = re.sub(r"(?<!\r)\n", "\r\n", prefix + text)[len(prefix):]
                self._append_output(text)
        except OSError:
            pass
        finally:
            self._append_output(decoder.decode(b"", final=True))
            if self._pipe_mode:
                self.process.stdout.close()
                self.process.wait()
                self.close()
            elif self.pty is None:
                self.process.wait()
                with self._posix_io_lock:
                    os.close(self.fd)
                    self.fd = -1

    def _append_output(self, text: str) -> None:
        if not text:
            return
        with self.lock:
            # Bound the chunk count even when a shell produces output one keystroke at a time.
            if self._chunks and len(self._chunks[-1]) + len(text) <= 4096:
                self._chunks[-1] += text
            else:
                self._chunks.append(text)
            self._length += len(text)
            self._cursor += len(text)
            cut = self._length - OUTPUT_LIMIT
            if cut > 0:
                self._length = OUTPUT_LIMIT
                while cut >= len(self._chunks[0]):
                    cut -= len(self._chunks.popleft())
                if cut:
                    self._chunks[0] = self._chunks[0][cut:]

    def read(self, after: int = 0, *, include_output: bool = True) -> dict[str, Any]:
        with self.lock:
            remaining = min(self._length, self._cursor - after) if include_output else 0
            chunks = []
            for chunk in reversed(self._chunks):
                if remaining <= 0:
                    break
                chunks.append(chunk[-remaining:])
                remaining -= len(chunk)
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started, "name": self.name,
                    "output": "".join(reversed(chunks)), "reset": after < self._cursor - self._length,
                    "cursor": self._cursor, "exit": self.process.poll(),
                    "mode": "line" if self._pipe_mode else "pty", "profile": self.profile}

    def write(self, text: str) -> None:
        if self._closing.is_set() or self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        data = text.encode()
        if len(data) > INPUT_LIMIT:
            raise ValueError("Terminal input is limited to 64 KB.")
        if self._pipe_mode:
            if data == b"\x03":                # a pipe has no console to deliver Ctrl-C to; stop the running child
                with self._close_lock:
                    if self._closing.is_set():
                        raise ValueError("This terminal has closed.")
                    with self._line_lock:
                        self._discard_line_input()
                    host.interrupt_children(self.process.pid, job=self.job)
                return
            line = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
            try:
                data = line.encode(self._encoding)
            except UnicodeEncodeError:
                raise ValueError("This shell's code page cannot read some characters in the command.") from None
            if len(data) > INPUT_LIMIT:
                raise ValueError("Terminal input is limited to 64 KB.")
            with self._line_lock:
                if self._line_stopped.is_set():
                    raise ValueError("This terminal has closed.")
                try:
                    self._line_input.put_nowait(data)
                except queue.Full:
                    raise ValueError(
                        "Terminal input is busy. Try again once the running command reads input.") from None
            return
        if os.name == "nt":
            self.pty.write(data)
            return
        with self._posix_io_lock:
            if self.fd < 0 or self._closing.is_set():
                raise ValueError("This terminal has closed.")
            deadline = time.monotonic() + 2
            while data:
                if time.monotonic() >= deadline:
                    raise ValueError("Terminal input is blocked; only part of the paste may have been accepted.")
                try:
                    data = data[os.write(self.fd, data):]
                except BlockingIOError:
                    select.select([], [self.fd], [], 0.1)
                except OSError:
                    raise ValueError("This terminal has closed.") from None

    def resize(self, rows: int, cols: int) -> None:
        if self._pipe_mode or self._closing.is_set():
            return
        if os.name == "nt":
            if self.process.poll() is None:
                self.pty.resize(rows, cols)
            return
        import fcntl
        import termios
        with self._posix_io_lock:
            if self.fd >= 0 and self.process.poll() is None and not self._closing.is_set():
                fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                            struct.pack("HHHH", max(2, min(rows, 200)), max(10, min(cols, 500)), 0, 0))
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGWINCH)

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closing.set()
            self._close()
            self._closed = True

    def _discard_line_input(self) -> None:
        with contextlib.suppress(queue.Empty):
            while True:
                self._line_input.get_nowait()

    def _close(self) -> None:
        if self._pipe_mode:
            with self._line_lock:
                self._line_stopped.set()
                # Keep scrollback in closed tabs without retaining any pending input.
                self._discard_line_input()
                self._line_input.put_nowait(None)
            if self.job is not None:
                self.job.close()                 # kills a command that fork-reparented itself out of the tree
            host.terminate_tree(self.process)
            self._line_writer.join(timeout=1)
            return
        if os.name == "nt":
            if self.pty is not None:
                self.pty.close()
            return
        if self.process.poll() is not None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGHUP)
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=2)
        except ProcessLookupError:
            pass
