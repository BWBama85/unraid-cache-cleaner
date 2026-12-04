"""Action-history page (#62): a read-only view of the web-reclaim audit rows."""

from __future__ import annotations

from typing import List, Optional

from ..components import _esc, _fmt_bytes, _path_html, _utc_stamp
from ..layout import NavEntry, NavItems, _READONLY_FOOTER, _page

PATH = "/actions"
NAV = NavEntry("History", PATH, lambda state: state.services.viewer.has_history)


def _action_backend(action: object) -> str:
    """The backend an audit row targeted, from its ``web-reclaim:<backend>`` action
    (``filesystem``/``radarr``/``sonarr``); unrecognized values pass through."""

    text = str(action or "")
    prefix = "web-reclaim:"
    return text[len(prefix):] if text.startswith(prefix) else (text or "?")


def _status_tag(status: object) -> str:
    text = str(status or "?")
    css = {"deleted": "keep", "error": "bad"}.get(text, "unknown")
    return f'<span class="tag {css}">{_esc(text)}</span>'


def _action_row(row: dict) -> str:
    occurred = row.get("occurred_at")
    stamp = _utc_stamp(occurred) if isinstance(occurred, (int, float)) else str(occurred)
    # An ``error`` row records the target's size for the audit trail, but nothing was
    # actually freed — so only a ``deleted`` row shows reclaimed bytes; a failure
    # shows a dash, never a misleading "N GiB reclaimed" next to a red error tag.
    reclaimed = _fmt_bytes(row.get("size", 0)) if row.get("status") == "deleted" else "—"
    return (
        "<tr>"
        f'<td class="num">{_esc(stamp)}</td>'
        f'<td>{_esc(_action_backend(row.get("action")))}</td>'
        f'<td>{_status_tag(row.get("status"))}</td>'
        f'<td class="num">{_esc(reclaimed)}</td>'
        f'<td>{_path_html(row.get("path", "?"))}</td>'
        f'<td>{_esc(row.get("message", ""))}</td>'
        "</tr>"
    )


def render_actions_html(rows: Optional[List[dict]], *, nav: Optional[NavItems] = None) -> str:
    """Render the read-only reclaim action-history page (pure).

    ``None`` (no store wired, or a missing/legacy DB) and an empty list each render a
    friendly empty state; a populated list renders a newest-first table. Every stored
    string (path, message) is HTML-escaped, exactly like the report viewer."""

    body: List[str] = [
        "<h1>Reclaim action history</h1>",
    ]
    if rows is None:
        body.append(
            '<div class="empty">No action history is available yet. Each delete the browser '
            "action layer makes (and any failure) is recorded in the SQLite state store and "
            "listed here, newest first. Enable actions "
            "(<code>WEB_ENABLE_ACTIONS=true</code>) and reclaim a copy to populate it.</div>"
        )
    elif not rows:
        body.append(
            '<div class="empty">No reclaim actions have been recorded yet. Deletes made '
            "through the browser action layer will appear here, newest first.</div>"
        )
    else:
        body.append(
            f'<p class="sub">{len(rows)} most recent reclaim action(s), newest first. '
            "Dry-run previews and refusals are not deletes, so they are not recorded.</p>"
        )
        table_rows = "".join(_action_row(row) for row in rows)
        body.append(
            "<table><thead><tr><th>Time (UTC)</th><th>Backend</th><th>Status</th>"
            "<th>Reclaimed</th><th>Path</th><th>Detail</th></tr></thead>"
            f"<tbody>{table_rows}</tbody></table>"
        )
    return _page(
        "Reclaim action history", "".join(body), footer_note=_READONLY_FOOTER, nav=nav, active=PATH
    )
