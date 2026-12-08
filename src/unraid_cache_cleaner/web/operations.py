"""The operations pages' data (#116 cleanup, #117 extraction, #118 logs).

:class:`OperationsViewer` turns the raw sources (the cleaner's ``last-run.json``, the
read-only state readers, the log buffer) into the JSON payloads the APIs serve and the
pages render. Every derived figure is computed against one ``now`` per request, from the
injected clock. A source that is missing or fails degrades to ``available: false``; it
never raises into the server.
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat as stat_module
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

from ..extractor import DEFERRED_INCOMPLETE, EXTRACTED, FAILED, FUTURE_MTIME_MESSAGES
from ..logbuffer import RingBufferHandler
from ..state import CLAIM_TTL_SECONDS
from .components import _number
from .layout import NavItems
from .pages import cleanup as cleanup_page
from .pages import extraction as extraction_page
from .pages import logs as logs_page

LOGGER = logging.getLogger(__name__)

#: ``() -> {"candidates", "candidate_count", "actions"}`` or ``None``; shaped to accept
#: :class:`~unraid_cache_cleaner.state.CleanupStateReader`.
CleanupStateProvider = Callable[[], Optional[dict]]

#: ``() -> (status, report)``; shaped to accept :class:`RunReportReader`.
RunReportProvider = Callable[[], Tuple[str, Optional[dict]]]

#: ``() -> {"archives", "outputs", "outcomes"}`` or ``None``; shaped to accept
#: :class:`~unraid_cache_cleaner.state.ExtractionLedgerReader`.
ExtractionLedgerProvider = Callable[[], Optional[dict]]

def _iso(epoch: Optional[float]) -> Optional[str]:
    """An epoch as ISO-8601 UTC (``2027-01-15T08:00:00Z``), or ``None``."""

    if epoch is None:
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    except (OverflowError, OSError, ValueError):
        return None


def is_run_report(value: object) -> bool:
    """Whether ``value`` has the shape ``CleanerService.write_report`` publishes: every field,
    with its type. Anything else (an empty object, a wrong type) is not a usable run report."""

    if not isinstance(value, dict):
        return False
    numbers = ("started_at", "finished_at")
    counts = ("torrent_count", "protected_dir_count", "tracked_file_count", "scanned_file_count",
              "orphan_candidate_count", "eligible_count")
    lists = ("watch_roots", "actions", "warnings", "errors")

    def is_number(item: object) -> bool:
        # A real, renderable time: finite and within what the clock functions accept.
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            return False
        try:
            time.gmtime(item)
        except (OverflowError, OSError, ValueError):
            return False
        return math.isfinite(item)

    def is_count(item: object) -> bool:
        # A count or byte size: a non-negative integer in the range a file size can take.
        return isinstance(item, int) and not isinstance(item, bool) and 0 <= item < 2**63

    return (
        all(is_number(value.get(key)) for key in numbers)
        and all(is_count(value.get(key)) for key in counts)
        and isinstance(value.get("dry_run"), bool)
        and all(isinstance(value.get(key), list) for key in lists)
        and all(isinstance(item, str) for key in ("watch_roots", "warnings", "errors") for item in value[key])
        and all(
            isinstance(item, dict)
            and all(isinstance(item.get(key), str) for key in ("path", "action", "status", "message"))
            and is_count(item.get("size"))
            # Absent from reports written before it existed; None when nothing was measured.
            and (item.get("observed_size") is None or is_count(item.get("observed_size")))
            for item in value["actions"]
        )
    )


#: The fields of a run report and of each of its actions: only these are forwarded, so the API
#: never passes on a value it did not validate.
_REPORT_FIELDS = (
    "started_at", "finished_at", "dry_run", "watch_roots", "torrent_count", "protected_dir_count",
    "tracked_file_count", "scanned_file_count", "orphan_candidate_count", "eligible_count", "actions",
    "warnings", "errors",
)
_ACTION_FIELDS = ("path", "action", "status", "size", "message")


def validated_report(value: object) -> Optional[dict]:
    """The run report reduced to its validated fields, or ``None`` when it is not one."""

    if not is_run_report(value):
        return None
    report = {key: value[key] for key in _REPORT_FIELDS}  # type: ignore[index]
    report["actions"] = [
        dict({key: action[key] for key in _ACTION_FIELDS}, observed_size=action.get("observed_size"))
        for action in report["actions"]
    ]
    return report


#: How an archive's latest recorded outcome reads when the ledger has no row for it.
_OUTCOME_STATE = {DEFERRED_INCOMPLETE: "deferred", FAILED: "failed"}


#: What the cleanup page knows about the run report file: absent, there but not readable by
#: this process (or not a regular file), there but not a run report, or usable.
REPORT_MISSING, REPORT_UNREADABLE, REPORT_MALFORMED, REPORT_OK = "missing", "unreadable", "malformed", "ok"


class RunReportReader:
    """The cleaner's ``last-run.json`` for the cleanup page (#116), as ``(status, report)``.

    ``report`` is the run report validated and reduced to its fields (``validated_report``)
    when ``status`` is ``"ok"``, else ``None``. Nothing is logged: the page and API show the
    status, so polling cannot flood the log. Only a regular file is read, without ever
    opening a data stream on anything else (see ``_open_regular``). A parsed version is
    cached against its device, inode, mtime and size, parsed once even when requests arrive
    together, and published only if the path still names it after the read. A read that
    fails is not cached, so the next request retries it. This reader is display-only; the
    Plex reclaim path keeps its own provider.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._entry: Optional[tuple] = None

    def __call__(self) -> Tuple[str, Optional[dict]]:
        try:
            opened = _open_regular(self._path)
        except FileNotFoundError:
            return REPORT_MISSING, None
        except OSError:
            return REPORT_UNREADABLE, None
        if opened is None:
            return REPORT_UNREADABLE, None
        fd, st = opened
        try:
            key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
            entry = self._entry
            if entry is not None and entry[0] == key:
                return entry[1]
            with self._lock:
                entry = self._entry
                if entry is not None and entry[0] == key:
                    return entry[1]
                try:
                    os.set_blocking(fd, True)
                    with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
                        text = handle.read()
                except UnicodeDecodeError:
                    result: Tuple[str, Optional[dict]] = (REPORT_MALFORMED, None)
                except OSError:
                    return REPORT_UNREADABLE, None
                else:
                    try:
                        report = validated_report(json.loads(text))
                    except (ValueError, RecursionError):
                        report = None
                    result = (REPORT_OK, report) if report is not None else (REPORT_MALFORMED, None)
                if _still_current(self._path, st):
                    self._entry = (key, result)
                return result
        finally:
            os.close(fd)


def _still_current(path: Path, opened: os.stat_result) -> bool:
    """Whether ``path`` still names the version that was opened and read, so a slow read of a
    version that has since been replaced is not cached over the current one."""

    try:
        now = os.stat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino, now.st_mtime_ns, now.st_size) == (
        opened.st_dev, opened.st_ino, opened.st_mtime_ns, opened.st_size
    )


def _open_regular(path: Path) -> Optional[Tuple[int, os.stat_result]]:
    """A read descriptor for the object at ``path`` and its stat, or ``None`` when it is not a
    regular file; an ``OSError`` (``FileNotFoundError`` when it is absent) propagates. Only a
    regular file is a snapshot: opening a FIFO for reading would unblock its waiting writer
    and take its data, and a device may never end.

    On Linux the object is pinned with ``O_PATH`` (which opens no data stream), checked, and
    the same inode reopened for reading through ``/proc/self/fd``, so the path cannot be
    swapped for a FIFO between the check and the read. Elsewhere (a developer's macOS) the
    path is checked with ``stat`` and the opened descriptor must be that same regular file.
    """

    o_path = getattr(os, "O_PATH", None)
    if o_path is not None:
        pin = os.open(path, o_path | os.O_CLOEXEC)
        try:
            st = os.fstat(pin)
            if not stat_module.S_ISREG(st.st_mode):
                return None
            return os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC), st
        finally:
            os.close(pin)
    before = os.stat(path)
    if not stat_module.S_ISREG(before.st_mode):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    st = os.fstat(fd)
    if (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino) or not stat_module.S_ISREG(st.st_mode):
        os.close(fd)
        return None
    return fd, st


class OperationsViewer:
    """Builds and renders the cleanup, extraction and logs pages."""

    def __init__(
        self,
        *,
        report: Optional[RunReportProvider] = None,
        cleanup_state: Optional[CleanupStateProvider] = None,
        extraction_ledger: Optional[ExtractionLedgerProvider] = None,
        extraction_has_rows: Optional[Callable[[], bool]] = None,
        log_buffer: Optional[RingBufferHandler] = None,
        orphan_grace_seconds: int = 0,
        min_file_age_seconds: int = 0,
        extract_enabled: bool = False,
        extract_protect_seconds: int = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._report = report
        self._cleanup_state = cleanup_state
        self._extraction_ledger = extraction_ledger
        self._extraction_has_rows = extraction_has_rows
        self._log_buffer = log_buffer
        self._grace = int(orphan_grace_seconds)
        self._min_age = int(min_file_age_seconds)
        self._extract_enabled = bool(extract_enabled)
        self._protect = int(extract_protect_seconds)
        self._clock = clock

    # -- nav predicates (must never raise) ------------------------------------ #

    @property
    def logs_enabled(self) -> bool:
        return self._log_buffer is not None

    def extraction_visible(self, *, read_ledger: bool = True) -> bool:
        """Extraction is listed when the feature is on, or when the ledger still holds
        rows from when it was. ``read_ledger=False`` (a request not authorized for the
        report gate) never reads SQLite, so the nav cannot reveal whether history exists."""

        if self._extract_enabled:
            return True
        if self._extraction_has_rows is None or not read_ledger:
            return False
        try:
            return bool(self._extraction_has_rows())
        except Exception:  # noqa: BLE001
            LOGGER.warning("reading the extraction ledger for navigation failed", exc_info=True)
            return False

    # -- sources ---------------------------------------------------------------- #

    @staticmethod
    def _render(build: Callable[[], dict], render: Callable[..., str], what: str, nav: Optional[NavItems]) -> str:
        """``render(build())``, or the page's empty state if either step raises."""

        try:
            return render(build(), nav=nav)
        except Exception:  # noqa: BLE001 — structural surprise degrades to the empty state
            LOGGER.warning("rendering the %s page failed; showing empty state", what, exc_info=True)
            return render(None, nav=nav)

    @staticmethod
    def _call(source: Optional[Callable[[], object]], what: str) -> object:
        if source is None:
            return None
        try:
            return source()
        except Exception:  # noqa: BLE001 — a broken source reads as unavailable
            LOGGER.warning("reading the %s failed; showing unavailable", what, exc_info=True)
            return None

    # -- cleanup (#116) --------------------------------------------------------- #

    def cleanup_api(self) -> dict:
        now = self._clock()
        read = self._call(self._report, "cleanup run report")
        status, report = read if isinstance(read, tuple) and len(read) == 2 else (REPORT_MISSING, None)
        report = report if status == REPORT_OK and isinstance(report, dict) else None
        state = self._call(self._cleanup_state, "cleanup state")
        state = state if isinstance(state, dict) else None
        candidates = [self._candidate(row, now) for row in (state or {}).get("candidates", [])]
        return {
            # #116: false when either source is missing; each half is still returned on its own.
            "available": report is not None and state is not None,
            "report_available": report is not None,
            # A report file that exists but is not a run report the service writes, or that
            # this process cannot read.
            "report_malformed": status == REPORT_MALFORMED,
            "report_unreadable": status == REPORT_UNREADABLE,
            "report": report,
            "state_available": state is not None,
            "now": now,
            "orphan_grace_seconds": self._grace,
            "min_file_age_seconds": self._min_age,
            "candidate_count": int((state or {}).get("candidate_count", len(candidates)) or 0),
            "candidates": candidates,
            "actions": list((state or {}).get("actions", [])),
        }

    def _candidate(self, row: dict, now: float) -> dict:
        """One candidate with the same two clocks ``StateStore.get_eligible_candidates``
        applies: grace since ``first_seen`` and file age since ``mtime``."""

        first_seen = _number(row.get("first_seen")) or 0.0
        mtime = _number(row.get("mtime")) or 0.0
        grace_left = max(0.0, first_seen + self._grace - now)
        age_left = max(0.0, mtime + self._min_age - now)
        return {
            **row,
            "grace_remaining_seconds": grace_left,
            "age_remaining_seconds": age_left,
            "eligible": grace_left == 0 and age_left == 0,
            "eligible_at": max(first_seen + self._grace, mtime + self._min_age),
            "future_mtime": mtime > now,
            # With MIN_FILE_AGE_SECONDS >= 0 a future mtime blocks the age check until it
            # passes; a negative minimum can accept it earlier, so no such claim is made.
            "future_mtime_blocks": mtime > now and self._min_age >= 0,
        }

    def render_cleanup_html(self, *, nav: Optional[NavItems] = None) -> str:
        return self._render(self.cleanup_api, cleanup_page.render_cleanup_html, "cleanup", nav)

    # -- extraction (#117) ------------------------------------------------------ #

    def extraction_api(self) -> dict:
        now = self._clock()
        ledger = self._call(self._extraction_ledger, "extraction ledger")
        ledger = ledger if isinstance(ledger, dict) else None
        archives = self._archives(ledger or {}, now)
        outputs = [self._output(row, now) for row in (ledger or {}).get("outputs", [])]
        counts = {"extracted": 0, "deferred": 0, "failed": 0}
        for archive in archives:
            if archive["state"] in counts:
                counts[archive["state"]] += 1
        return {
            "available": ledger is not None,
            "extract_enabled": self._extract_enabled,
            "now": now,
            "protect_seconds": self._protect,
            "counts": counts,
            "archives": archives,
            "outputs": outputs,
        }

    def _archives(self, ledger: dict, now: float) -> List[dict]:
        merged: Dict[str, dict] = {}
        for row in ledger.get("archives", []):
            path = str(row.get("archive_path"))
            mtime = _number(row.get("mtime"))
            claimed_at = _number(row.get("claimed_at"))
            merged[path] = {
                "archive_path": path,
                "ledger_status": row.get("status"),
                "claimed_at": claimed_at,
                "extracted_at": _number(row.get("extracted_at")),
                "size": row.get("size"),
                "mtime": mtime,
                "future_mtime": None if mtime is None else mtime > now,
                "claim_expired": bool(
                    row.get("status") == "claimed" and claimed_at is not None and now - claimed_at >= CLAIM_TTL_SECONDS
                ),
                "outcome": None,
                "outcome_message": None,
                "outcome_at": None,
                "outcome_size": None,
                "live": None,
            }
        blank = {
            "ledger_status": None, "claimed_at": None, "extracted_at": None, "size": None, "mtime": None,
            "future_mtime": None, "claim_expired": False, "outcome": None, "outcome_message": None,
            "outcome_at": None, "outcome_size": None, "live": None,
        }
        for row in ledger.get("outcomes", []):
            path = str(row.get("path"))
            entry = merged.setdefault(path, dict(blank, archive_path=path))
            entry.update(
                outcome=row.get("status"), outcome_message=row.get("message"),
                outcome_at=_number(row.get("occurred_at")), outcome_id=row.get("id"),
                # The size measured with the outcome (0 is a measured empty volume); None when
                # nothing was measured, as in every row recorded before the column existed.
                outcome_size=row.get("observed_size"),
            )
        for row in ledger.get("live_outcomes", []):
            path = str(row.get("path"))
            entry = merged.setdefault(path, dict(blank, archive_path=path))
            entry["live"] = row
        problems = {str(row.get("path")): row for row in ledger.get("problem_outcomes", [])}
        for entry in merged.values():
            status_source = self._status_outcome(entry)
            entry["outcome_current"] = status_source is not None
            # The latest deferral or failure recorded after the ledger row (a replacement download
            # at the same path, or a dry run's check, which never consults the ledger), even if a
            # later dry run's would_extract followed it: shown beside the ledger's status with
            # its reason, never in place of it.
            problem = problems.get(entry["archive_path"])
            newer = (
                entry["ledger_status"] is not None
                and problem is not None
                and self._is_after_ledger(entry, _number(problem.get("occurred_at")))
            )
            entry["newer_outcome"] = bool(newer)
            entry["newer_status"] = problem.get("status") if newer else None
            entry["newer_message"] = problem.get("message") if newer else None
            entry["newer_at"] = _number(problem.get("occurred_at")) if newer else None
            if status_source is not None:
                # Only an archive the ledger does not hold takes its status from an outcome,
                # and then also its flag and size.
                entry["future_mtime"] = status_source.get("message") in FUTURE_MTIME_MESSAGES
                entry["size"] = status_source.get("observed_size")
                entry["state"] = _OUTCOME_STATE.get(status_source.get("status")) or str(
                    status_source.get("status") or "unknown"
                ).replace("_", " ")
                # Why the archive has this status: the outcome that set it, which a later dry
                # run's observation does not replace.
                entry["status_message"] = status_source.get("message")
                entry["status_at"] = _number(status_source.get("occurred_at", entry["outcome_at"]))
                entry["status_id"] = status_source.get("id", entry.get("outcome_id"))
            else:
                entry["state"] = self._ledger_state(entry)
                entry["status_message"] = entry["status_at"] = entry["status_id"] = None
            del entry["live"]
            stamps = [t for t in (entry["extracted_at"], entry["claimed_at"], entry["outcome_at"]) if t is not None]
            entry["last_change"] = max(stamps) if stamps else None
            for key in ("claimed_at", "extracted_at", "outcome_at", "status_at", "newer_at", "last_change"):
                entry[key + "_iso"] = _iso(entry[key])
        return sorted(merged.values(), key=lambda e: (-(e["last_change"] or 0), e["archive_path"]))

    @staticmethod
    def _is_after_ledger(entry: dict, when: Optional[float]) -> bool:
        stamps = [s for s in (entry["extracted_at"], entry["claimed_at"]) if s is not None]
        return when is not None and (not stamps or when > max(stamps))

    @staticmethod
    def _status_outcome(entry: dict) -> Optional[dict]:
        """The recorded outcome that gives the archive's status, or ``None`` when the ledger
        row does. The ledger's row always does when there is one: telling a replacement
        download from a dry run's or a transient result needs more than the actions table
        records. Without a ledger row, the latest outcome other than a dry run's
        ``would_extract`` does, else the latest outcome."""

        if entry["ledger_status"] is not None:
            return None
        if entry.get("live") is not None:
            return entry["live"]
        if entry.get("outcome") is None:
            return None
        return {"status": entry["outcome"], "message": entry["outcome_message"], "observed_size": entry["outcome_size"]}

    @staticmethod
    def _ledger_state(entry: dict) -> str:
        if entry["ledger_status"] == EXTRACTED:
            return EXTRACTED
        if entry["ledger_status"] == "claimed":
            return "claim expired" if entry["claim_expired"] else "claimed"
        return "unknown"

    def _output(self, row: dict, now: float) -> dict:
        created = _number(row.get("created_at"))
        until = None if created is None else created + self._protect
        return {
            "output_path": row.get("output_path"),
            "archive_path": row.get("archive_path"),
            "created_at": created,
            "created_at_iso": _iso(created),
            "protect_until": until,
            "protect_until_iso": _iso(until),
            "protected": until is not None and now < until,
        }

    def render_extraction_html(self, *, nav: Optional[NavItems] = None) -> str:
        return self._render(self.extraction_api, extraction_page.render_extraction_html, "extraction", nav)

    # -- logs (#118) ------------------------------------------------------------ #

    def logs_api(self, query: str = "") -> dict:
        params = parse_qs(query or "", keep_blank_values=False)
        raw_level = (params.get("level") or [""])[0].strip()
        level = raw_level.upper() if raw_level.upper() in logs_page.LEVELS else None
        prefix = (params.get("logger") or [""])[0].strip() or None
        payload = {
            "available": self._log_buffer is not None,
            "capacity": self._log_buffer.capacity if self._log_buffer is not None else 0,
            "retained": 0,
            "now": self._clock(),
            "filters": {"level": level, "logger": prefix},
            "invalid_level": raw_level if raw_level and level is None else None,
            "lines": [],
        }
        if self._log_buffer is None:
            return payload
        records = self._log_buffer.snapshot()
        floor = getattr(logging, level) if level else 0
        payload["retained"] = len(records)
        payload["lines"] = [
            r for r in reversed(records)
            if r["levelno"] >= floor and (prefix is None or str(r["logger"]).startswith(prefix))
        ]
        return payload

    def render_logs_html(self, query: str = "", *, nav: Optional[NavItems] = None) -> str:
        return self._render(lambda: self.logs_api(query), logs_page.render_logs_html, "logs", nav)
