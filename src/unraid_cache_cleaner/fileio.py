"""Atomic file publication shared by every report writer."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def atomic_write_text(target: Path, data: str) -> None:
    """Publish ``data`` at ``target`` so a concurrent reader sees the old file or the
    new one, never a torn write.

    The temp file is a unique, short ``mkstemp`` name in ``target``'s directory, so it stays on
    the same filesystem for ``os.replace`` and two writers sharing a volume never share
    a scratch path. ``mkstemp`` creates it ``0600``; it is published with the existing
    target's mode, or ``0644`` on the first write, so a separate reader can open it.
    """

    # A short fixed prefix, so a report name near the filesystem's name limit still leaves room.
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".publish-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
