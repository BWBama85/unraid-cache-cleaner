"""The operations pages' data (#116 cleanup, #117 extraction, #118 logs).

:class:`OperationsViewer` turns the raw sources (the cleaner's ``last-run.json``, the
read-only state readers, the log buffer) into the JSON payloads the APIs serve and the
pages render. Every derived figure is computed against one ``now`` per request, from the
injected clock. A source that is missing or fails degrades to ``available: false``; it
never raises into the server.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs

from ..logbuffer import RingBufferHandler
from ..state import CLAIM_TTL_SECONDS
from .layout import NavItems
from .pages import cleanup as cleanup_page
from .pages import extraction as extraction_page
from .pages import logs as logs_page
from .viewer import ReportProvider

LOGGER = logging.getLogger(__name__)

#: ``() -> {"candidates", "candidate_count", "actions"}`` or ``None``; shaped to accept
#: :class:`~unraid_cache_cleaner.state.CleanupStateReader`.
CleanupStateProvider = Callable[[], Optional[dict]]

#: ``() -> {"archives", "outputs", "outcomes"}`` or ``None``; shaped to accept
#: :class:`~unraid_cache_cleaner.state.ExtractionLedgerReader`.
ExtractionLedgerProvider = Callable[[], Optional[dict]]

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_DEFERRED = "deferred_incomplete"
_FAILED = "failed"


def _number(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class OperationsViewer:
    """Builds and renders the cleanup, extraction and logs pages."""

    def __init__(
        self,
        *,
        report: Optional[ReportProvider] = None,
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

    def extraction_visible(self) -> bool:
        """Extraction is listed when the feature is on, or when the ledger still holds
        rows from when it was."""

        if self._extract_enabled:
            return True
        if self._extraction_has_rows is None:
            return False
        try:
            return bool(self._extraction_has_rows())
        except Exception:  # noqa: BLE001
            LOGGER.warning("reading the extraction ledger for navigation failed", exc_info=True)
            return False

    # -- sources ---------------------------------------------------------------- #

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
        report = self._call(self._report, "cleanup run report")
        state = self._call(self._cleanup_state, "cleanup state")
        state = state if isinstance(state, dict) else None
        candidates = [self._candidate(row, now) for row in (state or {}).get("candidates", [])]
        return {
            "available": isinstance(report, dict),
            "report": report if isinstance(report, dict) else None,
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
        }

    def render_cleanup_html(self, *, nav: Optional[NavItems] = None) -> str:
        try:
            payload = self.cleanup_api()
            return cleanup_page.render_cleanup_html(payload, nav=nav)
        except Exception:  # noqa: BLE001 — structural surprise degrades to the empty state
            LOGGER.warning("rendering the cleanup page failed; showing empty state", exc_info=True)
            return cleanup_page.render_cleanup_html(None, nav=nav)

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
            }
        for row in ledger.get("outcomes", []):
            path = str(row.get("path"))
            entry = merged.setdefault(
                path,
                {
                    "archive_path": path, "ledger_status": None, "claimed_at": None, "extracted_at": None,
                    "size": None, "mtime": None, "future_mtime": None, "claim_expired": False,
                },
            )
            entry.update(
                outcome=row.get("status"), outcome_message=row.get("message"),
                outcome_at=_number(row.get("occurred_at")),
            )
        for entry in merged.values():
            entry["state"] = self._archive_state(entry)
        return sorted(
            merged.values(),
            key=lambda e: (-max(e["extracted_at"] or 0, e["claimed_at"] or 0, e["outcome_at"] or 0), e["archive_path"]),
        )

    @staticmethod
    def _archive_state(entry: dict) -> str:
        if entry["ledger_status"] == "extracted":
            return "extracted"
        if entry["ledger_status"] == "claimed":
            return "claim expired" if entry["claim_expired"] else "claimed"
        outcome = entry.get("outcome")
        if outcome == _DEFERRED:
            return "deferred"
        if outcome == _FAILED:
            return "failed"
        return str(outcome or "unknown").replace("_", " ")

    def _output(self, row: dict, now: float) -> dict:
        created = _number(row.get("created_at"))
        until = None if created is None else created + self._protect
        return {
            "output_path": row.get("output_path"),
            "archive_path": row.get("archive_path"),
            "created_at": created,
            "protect_until": until,
            "protected": until is not None and now < until,
        }

    def render_extraction_html(self, *, nav: Optional[NavItems] = None) -> str:
        try:
            return extraction_page.render_extraction_html(self.extraction_api(), nav=nav)
        except Exception:  # noqa: BLE001
            LOGGER.warning("rendering the extraction page failed; showing empty state", exc_info=True)
            return extraction_page.render_extraction_html(None, nav=nav)

    # -- logs (#118) ------------------------------------------------------------ #

    def logs_api(self, query: str = "") -> dict:
        params = parse_qs(query or "", keep_blank_values=False)
        raw_level = (params.get("level") or [""])[0].strip()
        level = raw_level.upper() if raw_level.upper() in LOG_LEVELS else None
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
        try:
            return logs_page.render_logs_html(self.logs_api(query), nav=nav)
        except Exception:  # noqa: BLE001
            LOGGER.warning("rendering the logs page failed; showing empty state", exc_info=True)
            return logs_page.render_logs_html(None, nav=nav)
