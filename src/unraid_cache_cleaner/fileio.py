"""Atomic file publication shared by every report writer."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path
from typing import Optional


def atomic_write_text(
    target: Path,
    data: str,
    *,
    first_mode: Optional[int] = 0o644,
    follow_symlinks: bool = False,
) -> None:
    """Publish ``data`` at ``target`` so a concurrent reader sees the old file or the
    new one, never a torn write.

    The temp file gets a unique name in the destination's directory (created with
    ``O_EXCL``), so it stays on the same filesystem for ``os.replace`` and two writers
    sharing a volume never share a scratch path. An existing destination's mode is
    kept, and the temp is created ``0600`` and widened to it only after the data is
    written, so a private report is never readable mid-write. On the first write it
    gets ``first_mode``, or with ``first_mode=None`` the mode a plain
    ``open(..., "w")`` would give (``0666`` less the process umask).

    With ``follow_symlinks`` a symlink at ``target`` is kept and its destination is
    replaced, as a plain write would, and a destination that exists but is not a
    regular file (``/dev/null``, a FIFO) is written to in place rather than replaced.
    Without it the link itself is replaced.
    """

    if follow_symlinks:
        target = Path(os.path.realpath(target))
    try:
        existing: Optional[os.stat_result] = target.stat()
    except FileNotFoundError:
        existing = None
    if follow_symlinks and existing is not None and not stat.S_ISREG(existing.st_mode):
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(data)
        return
    widest = 0o666 if existing is None and first_mode is None else 0o600
    tmp = target.parent / f"{target.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, widest)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        if existing is not None:
            os.chmod(tmp, stat.S_IMODE(existing.st_mode))
        elif first_mode is not None:
            os.chmod(tmp, first_mode)
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
