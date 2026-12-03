"""A bounded in-memory copy of this process's log records, for the web ``/logs`` page (#118)."""

from __future__ import annotations

import collections
import logging
from typing import Deque, List, Optional

#: Upper bound on ``WEB_LOG_BUFFER_LINES``, so a typo cannot pin unbounded memory.
MAX_BUFFER_LINES = 50_000


class RingBufferHandler(logging.Handler):
    """Keeps the newest ``capacity`` records as immutable dicts.

    Each record is formatted at emit time (``ts``, ``level``, ``levelno``, ``logger``,
    ``message``, with any traceback appended to ``message``), so a later reader never
    sees a record whose arguments changed. ``emit`` runs under the handler's own lock
    (``Handler.handle``), and :meth:`snapshot` takes the same lock, so readers on other
    threads never iterate the live deque.
    """

    def __init__(self, capacity: int, level: int = logging.NOTSET) -> None:
        super().__init__(level)
        self.capacity = max(1, min(int(capacity), MAX_BUFFER_LINES))
        self._records: Deque[dict] = collections.deque(maxlen=self.capacity)
        self._formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + self._formatter.formatException(record.exc_info)
            self._records.append(
                {
                    "ts": record.created,
                    "level": record.levelname,
                    "levelno": record.levelno,
                    "logger": record.name,
                    "message": message,
                }
            )
        except Exception:  # noqa: BLE001 — logging must never raise into the caller
            self.handleError(record)

    def snapshot(self) -> List[dict]:
        """The retained records, oldest first, as a list copied under the handler lock."""

        self.acquire()
        try:
            return list(self._records)
        finally:
            self.release()


def install(capacity: int, level: int) -> Optional[RingBufferHandler]:
    """Attach a fresh buffer to the root logger, replacing any earlier one, and return it.

    The buffer never retains DEBUG records, whatever ``level`` is: those include the
    web access log (every request line, so the page's own polling) and full request
    URLs. ``capacity <= 0`` disables the buffer and returns ``None``.
    """

    root = logging.getLogger()
    for existing in [h for h in root.handlers if isinstance(h, RingBufferHandler)]:
        root.removeHandler(existing)
    if capacity <= 0:
        return None
    handler = RingBufferHandler(capacity, level=max(level, logging.INFO))
    root.addHandler(handler)
    return handler


def active_buffer() -> Optional[RingBufferHandler]:
    """The buffer installed on the root logger, or ``None`` when it is disabled."""

    for handler in logging.getLogger().handlers:
        if isinstance(handler, RingBufferHandler):
            return handler
    return None
