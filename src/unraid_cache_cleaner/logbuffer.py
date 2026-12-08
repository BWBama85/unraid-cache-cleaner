"""A bounded in-memory copy of this process's log records, for the web ``/logs`` page (#118)."""

from __future__ import annotations

import collections
import logging
import re
from urllib.parse import quote, quote_plus
from typing import Deque, Iterable, List, Optional

#: Upper bound on ``WEB_LOG_BUFFER_LINES``, so a typo cannot pin unbounded memory.
MAX_BUFFER_LINES = 50_000

#: What a configured secret is replaced with in a retained line.
REDACTED = "[redacted]"

#: The user information of a URL (``scheme://user:password@host``): a service URL can carry
#: its own credentials, and a connection error quotes the URL.
_URL_USERINFO = re.compile(r"(?<=://)[^/\s@\"<>]+@")  # an apostrophe is legal in user information


def _secret_forms(secrets: Iterable[str]) -> List[str]:
    """Each configured secret as written and trimmed, and as an exception message can quote
    it: the ``repr`` of the text, and of its UTF-8 and Latin-1 bytes (``http.client``
    rejects a header value with a stray newline by quoting its Latin-1 bytes), and its URL-
    and form-encoded spellings (the qBittorrent login posts the password form-encoded, and an
    error can echo that body). Longest first, so a longer form is replaced before a shorter
    one inside it."""

    forms = set()
    for secret in secrets:
        for value in (secret, secret.strip()):
            if not value:
                continue
            forms.update((value, repr(value)[1:-1]))
            # URL- and form-encoded, when the value can be encoded at all (an environment
            # value with a non-UTF-8 byte arrives surrogate-escaped and cannot).
            try:
                forms.update((quote(value, safe=""), quote_plus(value)))
            except UnicodeEncodeError:
                pass
            for encoding in ("utf-8", "latin-1"):
                try:
                    forms.add(repr(value.encode(encoding))[2:-1])
                except UnicodeEncodeError:
                    pass
    return sorted(forms, key=len, reverse=True)


class RingBufferHandler(logging.Handler):
    """Keeps the newest ``capacity`` records as immutable dicts.

    Each record is formatted at emit time (``ts``, ``level``, ``levelno``, ``logger``,
    ``message``, with any traceback appended to ``message``), so a later reader never
    sees a record whose arguments changed. Every configured secret in ``secrets`` is
    replaced with ``[redacted]`` before the line is kept, since the page is LAN-readable
    and an exception chain can quote a credential. ``emit`` runs under the handler's own
    lock (``Handler.handle``), and :meth:`snapshot` takes the same lock, so readers on
    other threads never iterate the live deque.
    """

    def __init__(self, capacity: int, level: int = logging.NOTSET, *, secrets: Iterable[str] = ()) -> None:
        super().__init__(level)
        self.capacity = max(1, min(int(capacity), MAX_BUFFER_LINES))
        self._records: Deque[dict] = collections.deque(maxlen=self.capacity)
        self._formatter = logging.Formatter()
        self._secrets = _secret_forms(secrets)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + self._formatter.formatException(record.exc_info)
            message = self._redact(message)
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

    def _redact(self, message: str) -> str:
        """Replace every configured secret and every URL's user information with
        ``[redacted]``. All spans are found in the original text and merged before anything is
        replaced, so one redaction can never split or hide another (a secret shaped like a URL,
        or one that contains the "@" ending a URL's user information)."""

        spans = [(m.start(), m.end() - 1) for m in _URL_USERINFO.finditer(message)]  # keep the "@"
        for secret in self._secrets:
            start = message.find(secret)
            while start >= 0:
                spans.append((start, start + len(secret)))
                start = message.find(secret, start + 1)
        if not spans:
            return message
        merged: List[List[int]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        out, last = [], 0
        for start, end in merged:
            out.append(message[last:start])
            out.append(REDACTED)
            last = end
        out.append(message[last:])
        return "".join(out)

    def snapshot(self) -> List[dict]:
        """The retained records, oldest first, as a list copied under the handler lock."""

        self.acquire()
        try:
            return list(self._records)
        finally:
            self.release()


def install(capacity: int, level: int, secrets: Iterable[str] = ()) -> Optional[RingBufferHandler]:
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
    handler = RingBufferHandler(capacity, level=max(level, logging.INFO), secrets=secrets)
    root.addHandler(handler)
    return handler


def active_buffer() -> Optional[RingBufferHandler]:
    """The buffer installed on the root logger, or ``None`` when it is disabled."""

    for handler in logging.getLogger().handlers:
        if isinstance(handler, RingBufferHandler):
            return handler
    return None
