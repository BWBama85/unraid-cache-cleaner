"""Web GUI for the Plex duplicate report and its action layer (#34, #115).

The project's only inbound listener. GETs never regenerate the report or reach Plex;
the GETs that touch SQLite (action history, cleanup, extraction, and the extraction nav
check while extraction is off) read through a ``mode=ro``, query-only connection that can
never create or write the DB. The database's recent-action lists are capped and the nav
check is existence queries; the candidate and extraction views read their full result sets,
and the cleanup view also returns the last run's own actions from ``last-run.json`` in full. The
reclaim/rescan POSTs exist only when ``WEB_ENABLE_ACTIONS=true`` and delegate every
safety decision to :mod:`~unraid_cache_cleaner.web_actions`. Every response carries a
strict CSP (``default-src 'none'``, per-response script nonces) and is HTML-escaped.

Package layout:

* :mod:`.server` — route table, Host/origin/auth gates, headers, POST handlers.
* :mod:`.security` — pure CSP, CSRF/origin and Host-allow-list policy.
* :mod:`.viewer` — report/history providers and the per-request viewer.
* :mod:`.operations` — cleanup/extraction/logs payloads (#116-#118).
* :mod:`.layout` — shell, design tokens, navigation registry types.
* :mod:`.components` — escaping, byte/time formatting, tiles.
* :mod:`.pages` — one module per page (renderer + ``NAV`` entry).
"""

from __future__ import annotations

from .operations import OperationsViewer
from .pages.actions import render_actions_html
from .pages.duplicates import (
    render_reclaim_confirm_html,
    render_reclaim_notice_html,
    render_reclaim_result_html,
    render_report_html,
)
from .pages.rescan import render_rescan_status_html, render_rescan_unavailable_html
from .pages.unlock import render_history_locked_html, render_report_locked_html
from .server import DuplicateReportServer, build_server
from .viewer import (
    ActionHistoryProvider,
    DuplicateReportViewer,
    ReportProvider,
    file_report_provider,
)

__all__ = [
    "ActionHistoryProvider",
    "DuplicateReportServer",
    "DuplicateReportViewer",
    "OperationsViewer",
    "ReportProvider",
    "build_server",
    "file_report_provider",
    "render_actions_html",
    "render_history_locked_html",
    "render_reclaim_confirm_html",
    "render_reclaim_notice_html",
    "render_reclaim_result_html",
    "render_report_html",
    "render_report_locked_html",
    "render_rescan_status_html",
    "render_rescan_unavailable_html",
]
