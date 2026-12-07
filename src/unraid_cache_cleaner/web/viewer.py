"""Report and history providers plus the viewer that renders them per request."""

from __future__ import annotations

import json
import logging
import os
import stat as stat_module
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, List, Optional, Tuple

from .layout import NavItems, NavState, _page, visible_nav
from .pages.actions import render_actions_html
from .pages.duplicates import render_report_html

LOGGER = logging.getLogger(__name__)

#: A provider returns the parsed report payload dict, or ``None`` when no usable
#: report exists yet (missing file, unreadable, malformed, or not an object).
ReportProvider = Callable[[], Optional[dict]]

#: A provider returns the recent web-reclaim audit rows (newest first), or ``None``
#: when no audit store is available (a missing/legacy DB). Backs the read-only
#: ``/actions`` history viewer (#62); shaped to accept ``state.WebActionHistoryReader``.
ActionHistoryProvider = Callable[[], Optional[List[dict]]]


def file_report_provider(
    path: Path,
    *,
    label: str = "Plex duplicate report",
    malformed: Optional[dict] = None,
    prepare: Optional[Callable[[dict], Optional[dict]]] = None,
) -> ReportProvider:
    """A provider that reads and parses the on-disk report at ``path``.

    Returns ``None`` — an empty-state signal, never an exception — when the file
    is missing, unreadable, not valid JSON (e.g. a reader that raced a
    non-atomic writer, though :meth:`PlexDuplicateReporter.write_report` now
    writes atomically), or not a JSON object.

    Parses lazily: the result is memoized against the file's ``(mtime, size)`` so
    a page refresh or a polling ``/api/report`` client does not re-read and
    re-parse an unchanged report (which can be large) on every request; the
    atomic writer bumps ``mtime`` on publish, so a fresh report is picked up on
    the next request.

    ``prepare`` turns a JSON object into the value to serve (``None`` when it lacks the
    expected shape), once per version under the lock, and ``malformed`` is
    returned (a fresh copy per file version) for a file that is there but unusable, so a
    caller can tell it from a missing one. Each version is parsed, and warned about, once:
    one request populates the cache while concurrent ones wait for it, and a version is
    published only if the path still names it after the read, so a slow read of a version
    replaced meanwhile cannot displace the current one.
    """

    cache: dict = {}  # {"entry": ((dev, ino, mtime, size), Optional[dict]), "read_failed": key}
    # One reader populates the cache for a file version; concurrent requests wait and reuse
    # it, so a bad version is parsed, and warned about, once.
    populate = threading.Lock()

    def provide() -> Optional[dict]:
        opened = _open_regular(path)
        if opened is None:
            return None
        fd, stat = opened
        try:
            # The file's identity too: a same-size replacement with a preserved mtime is another version.
            key = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            # The (key, value) pair is stored and read as ONE tuple assignment, so a
            # reader that races the writer (the viewer and the action layer share this
            # provider across threads) can never observe a new key paired with the old
            # value — it sees either the whole old snapshot or the whole new one.
            entry = cache.get("entry")
            if entry is not None and entry[0] == key:
                return entry[1]
            with populate:
                entry = cache.get("entry")
                if entry is not None and entry[0] == key:
                    return entry[1]
                try:
                    value, problem = _parse_report(fd)
                except OSError as exc:
                    # A failed read says nothing about the content: not cached, so the next
                    # request retries, and warned about once per version, and only while that
                    # version still occupies the path (an overtaken read stays silent).
                    if cache.get("read_failed") != key and _still_current(path, stat):
                        cache["read_failed"] = key
                        LOGGER.warning("%s at %s could not be read (%s); showing it as unavailable", label, path, exc)
                    return None
                if value is not None and prepare is not None:
                    value = prepare(value)
                    problem = None if value is not None else "does not have the expected shape"
                if value is None and malformed is not None:
                    value = dict(malformed)
                if not _still_current(path, stat):
                    return value  # replaced while it was read: neither published nor warned
                if problem:
                    LOGGER.warning("%s at %s %s; showing it as unavailable", label, path, problem)
                cache["entry"] = (key, value)
                return value
        finally:
            os.close(fd)

    return provide


def _still_current(path: Path, opened: os.stat_result) -> bool:
    """Whether ``path`` still names the version that was opened and read, so a slow read of a
    version that has since been replaced is not published over the current one."""

    try:
        now = os.stat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino, now.st_mtime_ns, now.st_size) == (
        opened.st_dev, opened.st_ino, opened.st_mtime_ns, opened.st_size
    )


def _open_regular(path: Path) -> Optional[Tuple[int, os.stat_result]]:
    """A read descriptor for the object at ``path`` and its stat, only when it is a regular
    file. Only a regular file is a snapshot: opening a FIFO for reading would unblock its
    waiting writer and take its data, and a device may never end.

    On Linux the object is pinned with ``O_PATH`` (which opens no data stream), checked,
    and the same inode reopened for reading through ``/proc/self/fd``, so the path cannot
    be swapped for a FIFO between the check and the read. Elsewhere the path is checked
    with ``stat`` and the opened descriptor must be that same regular file.
    """

    o_path = getattr(os, "O_PATH", None)
    try:
        if o_path is not None:
            pin = os.open(path, o_path | os.O_CLOEXEC)
            try:
                stat = os.fstat(pin)
                if not stat_module.S_ISREG(stat.st_mode):
                    return None
                return os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC), stat
            finally:
                os.close(pin)
        before = os.stat(path)
        if not stat_module.S_ISREG(before.st_mode):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        stat = os.fstat(fd)
        if (stat.st_dev, stat.st_ino) != (before.st_dev, before.st_ino) or not stat_module.S_ISREG(stat.st_mode):
            os.close(fd)
            return None
        return fd, stat
    except OSError:
        return None


def _parse_report(fd: int) -> Tuple[Optional[dict], Optional[str]]:
    """The report as a JSON object, or ``None`` and why it is not one (the caller decides
    whether to warn). A read that fails raises ``OSError``: it says nothing about the content."""

    try:
        os.set_blocking(fd, True)
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
            text = handle.read()
    except UnicodeDecodeError:
        return None, "is not valid UTF-8"
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None, "is not valid JSON"
    if not isinstance(data, dict):
        return None, "is not a JSON object"
    return data, None


class DuplicateReportViewer:
    """Renders the current report payload as HTML or a JSON API response.

    Holds only its :data:`ReportProvider`, so it constructs no service clients and
    is trivially unit-testable with an injected fake provider.
    """

    def __init__(
        self,
        provider: ReportProvider,
        *,
        actions_enabled: bool = False,
        rescan_enabled: bool = False,
        action_history: Optional[ActionHistoryProvider] = None,
    ) -> None:
        self._provider = provider
        # When True the page renders the no-JS reclaim form (checkboxes + a token
        # field). Off for the plain read-only viewer, so the form and its relaxed
        # ``form-action`` CSP never appear unless an operator opted into actions.
        self._actions_enabled = actions_enabled
        # When True the page renders the "Regenerate report" control (#77); set only
        # when a rescan service is attached (actions on and Plex configured).
        self._rescan_enabled = rescan_enabled
        # Optional read-only audit history (#62). When wired, ``/actions`` and
        # ``/api/actions`` surface the recent web-reclaim rows and the report page
        # links to them. ``None`` (the plain viewer) leaves those routes an empty,
        # "unavailable" state — they never construct a store themselves.
        self._action_history = action_history

    @property
    def has_history(self) -> bool:
        """Whether an audit-history provider is wired (the History nav predicate)."""

        return self._action_history is not None

    def _default_nav(self, nav: Optional[NavItems]) -> NavItems:
        """``nav`` as given, or — for a direct call without one — the registry filtered
        by what this viewer itself knows (history wired, rescan enabled)."""

        if nav is not None:
            return nav
        from .server import NAV_ENTRIES  # deferred: server imports this module

        services = SimpleNamespace(viewer=self, rescan_service=self if self._rescan_enabled else None)
        return visible_nav(NAV_ENTRIES, NavState(services))

    def render_html(
        self, *, script_nonce: Optional[str] = None, nav: Optional[NavItems] = None
    ) -> str:
        """Render the current report, degrading a corrupt one to the empty state.

        The provider only guarantees the payload is a JSON object; a report whose
        *nested* shape is wrong (a hand-edited or schema-drifted file where, say,
        ``groups`` is not a list of dicts) would raise inside the renderer. Catch
        that here so the documented "malformed report → empty-state page, never a
        500" guarantee holds for structural corruption, not just a bad top level.

        ``script_nonce`` (#80), when supplied, admits the optional inline reclaim-form
        enhancement script under a matching ``script-src 'nonce-…'`` — see
        :func:`render_report_html`.
        """

        nav = self._default_nav(nav)
        try:
            return render_report_html(
                self._provider(),
                actions_enabled=self._actions_enabled,
                nav=nav,
                show_rescan=self._rescan_enabled,
                script_nonce=script_nonce,
            )
        except Exception:  # noqa: BLE001 — any structural corruption degrades gracefully
            LOGGER.warning("rendering the duplicate report failed; showing empty state", exc_info=True)
            return render_report_html(
                None,
                actions_enabled=self._actions_enabled,
                nav=nav,
                show_rescan=self._rescan_enabled,
                script_nonce=script_nonce,
            )

    def report_api(self) -> dict:
        """The JSON API contract: a stable wrapper around the report snapshot.

        Wrapping (rather than serving the on-disk bytes verbatim) keeps the API
        contract independent of the on-disk file and lets a polling client read a
        steady ``200`` with ``available: false`` before the first report exists.
        A provider failure degrades to ``available: false`` rather than raising.
        """

        try:
            payload = self._provider()
        except Exception:  # noqa: BLE001
            LOGGER.warning("reading the duplicate report failed; reporting unavailable", exc_info=True)
            payload = None
        return {"available": payload is not None, "report": payload}

    def _read_action_history(self) -> Optional[List[dict]]:
        """The recent web-reclaim audit rows, or ``None`` when no store is wired or a
        read failed. A read failure degrades to "unavailable" rather than raising, so
        a page load never 500s on a locked/absent DB."""

        if self._action_history is None:
            return None
        try:
            return self._action_history()
        except Exception:  # noqa: BLE001 — a broken/locked store degrades to unavailable
            LOGGER.warning("reading the reclaim action history failed; showing unavailable", exc_info=True)
            return None

    def actions_api(self) -> dict:
        """The JSON contract for ``/api/actions``: ``{available, actions:[...]}``.

        ``available`` is ``False`` when no audit store is wired or the DB is
        missing/legacy; a readable-but-empty store is ``available: true`` with an
        empty list."""

        rows = self._read_action_history()
        return {"available": rows is not None, "actions": rows or []}

    def render_actions_html(self, *, nav: Optional[NavItems] = None) -> str:
        """Render the read-only action-history page, degrading to an empty/unavailable
        state rather than raising on a broken store."""

        nav = self._default_nav(nav)
        try:
            return render_actions_html(self._read_action_history(), nav=nav)
        except Exception:  # noqa: BLE001 — structural surprise degrades gracefully
            LOGGER.warning("rendering the action history failed; showing empty state", exc_info=True)
            return render_actions_html(None, nav=nav)

    @staticmethod
    def render_not_found(*, nav: Optional[NavItems] = None) -> str:
        return _page(
            "Not found",
            "<h1>404</h1><p>No such page. Try <a href=\"/\">the report</a>.</p>",
            nav=nav,
        )
