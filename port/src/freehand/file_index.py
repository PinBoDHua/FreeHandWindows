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

    def __init__(self, names: Iterable[str | tuple[str, str]], *, terminal: bool = False) -> None:
        # In the terminal, ties are alphabetical and folders have a trailing slash. Web ties follow scan order.
        # A name is what is shown and inserted; a (shown, searched) pair searches another spelling of it: a folder
        # added to @ completion is found by its folder name and inserted as an absolute path. An absolute query
        # matches the path that is shown.
        self.terminal = terminal
        pairs = [name if isinstance(name, tuple) else (name, name) for name in names]
        ordered = (sorted(pairs, key=lambda p: (len(p[1]), p[0])) if terminal
                   else sorted(pairs, key=lambda p: len(p[1])))
        self.entries = []
        for shown, searched in ordered:
            search = searched.rstrip("/").lower()
            path = shown.rstrip("/").lower()
            self.entries.append((shown, search, search.rpartition("/")[2], path, path.rpartition("/")[2]))

    def matches(self, query: str, limit: int = 30) -> list[str]:
        if limit <= 0:
            return []
        q = query.replace(os.sep, "/").removeprefix("./").lower()
        if not q:
            return [shown for shown, _, _, _, _ in self.entries[:limit]]
        absolute = Path(query).is_absolute()
        best, prefix, inside, other = [], [], [], []
        for shown, search, search_base, shown_path, shown_base in self.entries:
            path, base = (shown_path, shown_base) if absolute else (search, search_base)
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
                bucket.append(shown)
            if len(best) == limit:
                return best
        hits = (best + prefix + inside + other)[:limit]
        if self.terminal and len(hits) < limit:
            # Only look for letters in order if there is still space after the literal matches.
            for shown, search, _, shown_path, _ in self.entries:
                path = shown_path if absolute else search
                if q[0] not in path or q[-1] not in path or q in path:
                    continue
                it = iter(path)
                if all(ch in it for ch in q):
                    hits.append(shown)
                    if len(hits) == limit:
                        break
        return hits
