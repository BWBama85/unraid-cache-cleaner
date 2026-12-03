"""Web GUI for the Plex duplicate report and its action layer (#34, #115).

The project's only inbound listener. GETs never regenerate the report or reach Plex;
the one GET that touches SQLite is the bounded, query-only action-history read. The
reclaim/rescan POSTs exist only when ``WEB_ENABLE_ACTIONS=true`` and delegate every
safety decision to :mod:`~unraid_cache_cleaner.web_actions`. Every response carries a
strict CSP (``default-src 'none'``, per-response script nonces) and is HTML-escaped.

Package layout:

* :mod:`.server` — route table, Host/origin/auth gates, headers, POST handlers.
* :mod:`.security` — pure CSP, CSRF/origin and Host-allow-list policy.
* :mod:`.viewer` — report/history providers and the per-request viewer.
* :mod:`.layout` — shell, design tokens, navigation registry types.
* :mod:`.components` — escaping, byte/time formatting, tiles.
* :mod:`.pages` — one module per page (renderer + ``NAV`` entry).
"""

from __future__ import annotations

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
