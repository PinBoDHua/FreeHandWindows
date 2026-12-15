"""Errors raised by the native Computer Use backend; messages start with a stable CODE for the model."""
from __future__ import annotations


class CuaError(RuntimeError):
    """A computer-use failure with a machine-readable code prefix (e.g. ``WINDOW_NOT_FOUND: ...``)."""


def coded(code: str, message: str) -> CuaError:
    return CuaError(f"{code}: {message}")
