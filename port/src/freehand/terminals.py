"""User-operated PTYs. They do not send commands or output to the agent."""
from __future__ import annotations

import codecs
import os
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

OUTPUT_LIMIT = 1_000_000


class Terminal:
    def __init__(self, cwd: Path, owner: str) -> None:
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.lock = threading.Lock()
        self._chunks: deque[str] = deque()
        self._length = self._cursor = 0
        self.started = time.time()
        self.pty = None
        self.job = None
        self._pipe_mode = False
        self._encoding = "utf-8"
        self._pipe_lock = threading.Lock()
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
                       else [sys.executable, "-m", "freehand.terminal_child", shell])
            self.process = subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                            start_new_session=True, env=env)
        except BaseException:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)

    def _start_windows(self, cwd: Path) -> None:
        from freehand.runtime import host
        env = host.shell_env({**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"})
        if host.conpty_supported():
            from freehand import winpty
            if winpty.conpty_works():
                try:
                    self.pty = winpty.ConPty(host.interactive_shell_command(), str(cwd), env)
                except OSError:
                    pass                           # the selected shell or workspace may fail after the host probe
                else:
                    self.process = self.pty
                    return
        # A pseudo console can exist and still not deliver output in locked-down or remote sessions. A line-based
        # shell is not a terminal (no full-screen programs), but it keeps commands and their output usable.
        self._pipe_mode = True
        kind, executable = host.shell()
        if kind in ("bash", "sh"):
            command = [executable, "-ls"]
        elif kind == "powershell":
            command = [executable, "-NoLogo", "-Command", "-"]
            if Path(executable).stem.lower() == "powershell":
                self._encoding = "oem"              # Windows PowerShell uses the system console code page
        else:
            command = [executable, "/d", "/q"]
            self._encoding = "oem"
        self.process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, env=env,
                                        **host.group_kwargs())
        self.job = host.ProcessJob()
        self.job.assign(self.process)
        self._append_output("[Freehand] This Windows session does not provide a working pseudo console; "
                            "this terminal is line-based.\r\n")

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
                with self._pipe_lock:
                    self.process.stdin.close()
            elif self.pty is None:
                self.process.wait()
                os.close(self.fd)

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
                    "mode": "line" if self._pipe_mode else "pty"}

    def write(self, text: str) -> None:
        if self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        data = text.encode()
        if len(data) > 65536:
            raise ValueError("Terminal input is limited to 64 KB.")
        if self._pipe_mode:
            from freehand.runtime import host
            if data == b"\x03":                # a pipe has no console to deliver Ctrl-C to; stop the running child
                host.interrupt_children(self.process.pid, job=self.job)
                return
            line = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
            try:
                data = line.encode(self._encoding)
            except UnicodeEncodeError:
                raise ValueError("This shell's code page cannot read some characters in the command.") from None
            with self._pipe_lock:
                try:
                    while data:
                        data = data[self.process.stdin.write(data):]
                except (OSError, ValueError):
                    raise ValueError("This terminal has closed.") from None
            return
        if os.name == "nt":
            self.pty.write(data)
            return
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
        if self._pipe_mode:
            return
        if os.name == "nt":
            if self.process.poll() is None:
                self.pty.resize(rows, cols)
            return
        import fcntl
        import termios
        if self.process.poll() is None:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(2, min(rows, 200)), max(10, min(cols, 500)), 0, 0))
            os.killpg(self.process.pid, signal.SIGWINCH)

    def close(self) -> None:
        if self._pipe_mode:
            from freehand.runtime import host
            if self.job is not None:
                self.job.close()                 # kills a command that fork-reparented itself out of the tree
            host.terminate_tree(self.process)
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
