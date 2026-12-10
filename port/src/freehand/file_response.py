"""Bounded file responses for the workbench and isolated preview server."""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler


CHUNK_SIZE = 256 * 1024


@contextmanager
def open_regular_file(path: Path) -> Iterator[tuple[BinaryIO, int]]:
    """Open a path already resolved and authorized by the caller."""
    def open_fd(name: str, flags: int) -> int:
        # If the entry changed, opening a pipe must not block this check on POSIX.
        return os.open(name, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))

    with open(path, "rb", opener=open_fd) as stream:
        info = os.fstat(stream.fileno())
        if (not S_ISREG(info.st_mode) or path.resolve(strict=True) != path
                or not os.path.samestat(info, path.stat(follow_symlinks=False))):
            raise OSError("The requested file changed while it was being opened.")
        yield stream, info.st_size


def _range_number(digits: str, size: int) -> int:
    digits = digits.lstrip("0")
    # Anything beyond this width already exceeds the representation size.
    return int(digits or "0") if len(digits) <= len(str(size)) else size


def _range(value: str, size: int) -> tuple[int, int, int, dict[str, str]]:
    headers = {"Accept-Ranges": "bytes"}
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value.strip(), re.IGNORECASE)
    if not size or not match or not any(match.groups()):
        return 200, 0, size, headers

    first, last = match.groups()
    if first:
        start = _range_number(first, size)
        end = min(_range_number(last, size), size - 1) if last else size - 1
    else:
        start, end = max(0, size - _range_number(last, size)), size - 1
    if start > end:
        headers["Content-Range"] = f"bytes */{size}"
        return 416, 0, 0, headers
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return 206, start, end - start + 1, headers


def send_file(handler: BaseHTTPRequestHandler, stream: BinaryIO, size: int,
              send_headers: Callable[[int, int, dict[str, str]], None]) -> None:
    ranges = handler.headers.get_all("Range", [])
    # Without a validator, an If-Range request needs the complete current representation.
    value = ranges[0] if len(ranges) == 1 and "If-Range" not in handler.headers else ""
    status, start, remaining, headers = _range(value, size)
    stream.seek(start)
    try:
        send_headers(status, remaining, headers)
        buffer = memoryview(bytearray(min(CHUNK_SIZE, remaining)))
        while remaining:
            count = stream.readinto(buffer[:remaining])
            if not count:
                # The file shrank. End this response so the client can detect the incomplete transfer.
                handler.close_connection = True
                break
            handler.wfile.write(buffer[:count])
            remaining -= count
    except OSError:
        # A client may cancel a download or skip to another media range after headers have been sent.
        handler.close_connection = True
