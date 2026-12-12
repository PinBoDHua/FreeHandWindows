"""Bounded Git scans and reusable filename rankings for the two @ menus."""
from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

from freehand.runtime import host


def git_names(stream: BinaryIO, limit: int, skip: re.Pattern[str] | None = None) -> Iterator[str]:
    # Split before decoding so neither a chunk boundary nor universal newlines change a filename.
    tail = b""
    while chunk := stream.read1(65536):
        records = (tail + chunk).split(b"\0")
        tail = records.pop()
        for record in records:
            name = record.decode("utf-8", "replace")
            if name and not (skip and skip.search(name)):
                yield name
                limit -= 1
                if not limit:
                    return
        if len(tail) > 131072:
            raise ValueError("Unterminated Git filename")


def git_files(root: Path, limit: int, timeout: int, skip: re.Pattern[str] | None = None) -> list[str] | None:
    """Read only the usable prefix of git ls-files. None asks the caller to walk a non-repository."""
    try:
        command = host.git_command("ls-files", "-z", "-co", "--exclude-standard", cwd=root)
        with subprocess.Popen(command, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, **host.group_kwargs(new_group=False)) as proc:
            assert proc.stdout is not None
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            try:
                names = list(git_names(proc.stdout, limit, skip))
                if len(names) == limit or proc.wait() == 0:
                    return names
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


class PathMatches:
    """Keep the tie order fixed for one scan. Each keystroke only needs the first few hits of each rank."""

    def __init__(self, names: Iterable[str], *, terminal: bool = False) -> None:
        # In the terminal, ties are alphabetical and folders have a trailing slash. Web ties follow scan order.
        self.terminal = terminal
        ordered = sorted(names, key=lambda p: (len(p), p)) if terminal else sorted(names, key=len)
        self.entries = []
        for name in ordered:
            path = name.rstrip("/").lower()
            self.entries.append((name, path, path.rpartition("/")[2]))

    def matches(self, query: str, limit: int = 30) -> list[str]:
        if limit <= 0:
            return []
        q = query.replace(os.sep, "/").removeprefix("./").lower()
        if not q:
            return [name for name, _, _ in self.entries[:limit]]
        best, prefix, inside, other = [], [], [], []
        for name, path, base in self.entries:
            if q not in path:
                continue
            if self.terminal and path.startswith(q):
                bucket = best
            elif base.startswith(q):
                bucket = prefix if self.terminal else best
            elif q in base:
                bucket = inside
            else:
                bucket = other
            if len(bucket) < limit:
                bucket.append(name)
            if len(best) == limit:
                return best
        hits = (best + prefix + inside + other)[:limit]
        if self.terminal and len(hits) < limit:
            # Only look for letters in order if there is still space after the literal matches.
            for name, path, _ in self.entries:
                if q[0] not in path or q[-1] not in path or q in path:
                    continue
                it = iter(path)
                if all(ch in it for ch in q):
                    hits.append(name)
                    if len(hits) == limit:
                        break
        return hits
