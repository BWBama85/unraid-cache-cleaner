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
    sharing a volume never share a scratch path. It is published with the existing
    destination's mode. On the first write it gets ``first_mode``, or with
    ``first_mode=None`` the mode a plain ``open(..., "w")`` would give (``0666`` less
    the process umask). With ``follow_symlinks`` a symlink at ``target`` is kept and
    its destination is replaced, as a plain write would; otherwise the link itself is
    replaced.
    """

    if follow_symlinks:
        target = Path(os.path.realpath(target))
    tmp = target.parent / f"{target.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if first_mode is None else 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        try:
            os.chmod(tmp, stat.S_IMODE(target.stat().st_mode))
        except FileNotFoundError:
            if first_mode is not None:
                os.chmod(tmp, first_mode)
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
