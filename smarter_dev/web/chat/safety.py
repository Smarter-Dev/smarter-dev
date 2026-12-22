"""Filename safety boundary for agent-controlled uploads.

URL safety lives in ``smarter_dev.shared.public_http``."""

from __future__ import annotations

from pathlib import PurePath


def safe_filename(value: str) -> str:
    """Return a basename after rejecting paths/control characters."""
    name = (value or "").strip()
    if not name or "\x00" in name or any(ord(c) < 32 for c in name):
        raise ValueError("invalid filename")
    if PurePath(name).name != name or "/" in name or "\\" in name:
        raise ValueError("paths are not allowed in filenames")
    return name
