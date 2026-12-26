"""Windows integrated terminal: input pacing, backpressure and resource release."""
import os
import queue
import threading

import pytest

from freehand import terminals, winpty


def test_a_large_paste_is_queued_and_written_completely_without_blocking_the_caller():
    # The port writes pastes from a bounded queue on its own thread: a full pipe cannot stall the page, and
    # partial os.write results are continued until the whole paste is accepted.
    read_fd, write_fd = os.pipe()
    pty = winpty.ConPty.__new__(winpty.ConPty)
    pty._closed, pty._queue, pty._input_fd = threading.Event(), queue.Queue(maxsize=32), write_fd
    pty._lock, pty._process, pty.exit_code = threading.Lock(), None, None
    pty._writer = threading.Thread(target=pty._write_loop, daemon=True)
    pty._writer.start()
    try:
        text = "".join(f"{i:05d}终" for i in range(8192))  # a full-size paste, 64 KiB with distinguishable chunks
        data = text.encode("utf-8")
        assert len(data) == terminals.INPUT_LIMIT
        term = terminals.Terminal.__new__(terminals.Terminal)
        term.console, term._closing, term._pipe_mode = True, threading.Event(), False
        term.process = type("Process", (), {"poll": staticmethod(lambda: None)})()
        term.pty = pty
        term.write(text)
        received = bytearray()
        while len(received) < len(data):
            received.extend(os.read(read_fd, 65536))
        assert bytes(received) == data
    finally:
        pty._closed.set()
        pty._queue.put_nowait(None)
        pty._writer.join(5)
        os.close(write_fd)
        os.close(read_fd)


def test_terminal_write_refuses_an_oversized_paste_and_a_full_input_queue():
    term = terminals.Terminal.__new__(terminals.Terminal)
    term.console, term._closing, term._pipe_mode = True, threading.Event(), False
    term.process = type("Process", (), {"poll": staticmethod(lambda: None)})()
    term.pty = type("Pty", (), {"write": lambda self, data: None})()
    with pytest.raises(ValueError, match="Terminal input is limited to 64 KB"):
        term.write("x" * (terminals.INPUT_LIMIT + 1))

    pty = winpty.ConPty.__new__(winpty.ConPty)
    pty._closed, pty._queue, pty._lock = threading.Event(), queue.Queue(maxsize=1), threading.Lock()
    pty._process, pty.exit_code = None, None
    pty._writer = type("Writer", (), {"is_alive": staticmethod(lambda: True)})()
    pty._queue.put_nowait(b"first")
    with pytest.raises(ValueError, match="Terminal input is busy"):
        pty.write(b"second")
    pty._closed.set()
    with pytest.raises(ValueError, match="This terminal has exited"):
        pty.write(b"third")


def test_close_stops_the_writer_and_releases_both_descriptors():
    read_fd, write_fd = os.pipe()
    pty = winpty.ConPty.__new__(winpty.ConPty)
    pty._closed, pty._queue = threading.Event(), queue.Queue()
    pty._lock, pty._read_lock = threading.Lock(), threading.Lock()
    pty._input_fd, pty._output_fd, pty._hpc, pty._process = write_fd, read_fd, None, None
    pty.exit_code, pty.pid = None, 0
    pty._writer = threading.Thread(target=pty._write_loop, daemon=True)
    pty._writer.start()
    pty.close()
    assert pty._closed.is_set() and not pty._writer.is_alive()
    for fd in (write_fd, read_fd):
        with pytest.raises(OSError):
            os.fstat(fd)
    pty.close()  # idempotent
