"""Logs page (#118): this process's recent log records from the in-memory buffer,
filtered by a plain GET form (no script)."""

from __future__ import annotations

from typing import List, Optional

from ..components import _esc, _utc_stamp
from ..layout import NavEntry, NavItems, _page, ops_footer

PATH = "/logs"
API_PATH = "/api/logs"


def _visible(state: object) -> bool:
    operations = getattr(getattr(state, "services", None), "operations", None)
    return operations is not None and operations.logs_enabled


NAV = NavEntry("Logs", PATH, _visible)

_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LEVEL_CSS = {"WARNING": "unknown", "ERROR": "bad", "CRITICAL": "bad"}

_LIMITATION = (
    "The buffer holds only this process&#x27;s records since it started, newest kept. "
    "A standalone <code>web</code> container shows only its own records, and a restart "
    "empties it; <code>docker logs</code> is the durable source."
)


def _filter_form(filters: dict) -> str:
    current = filters.get("level") or ""
    options = '<option value="">any level</option>' + "".join(
        f'<option value="{name}"{" selected" if name == current else ""}>{name} and above</option>'
        for name in _LEVELS
    )
    return (
        f'<form method="get" action="{PATH}" class="controls">'
        f'<label>Level <select name="level">{options}</select></label> '
        '<label>Logger prefix <input type="text" name="logger" '
        f'value="{_esc(filters.get("logger") or "")}" placeholder="unraid_cache_cleaner.service"></label> '
        '<button type="submit">Filter</button></form>'
    )


def _line_row(line: dict) -> str:
    level = str(line.get("level") or "?")
    css = _LEVEL_CSS.get(level, "tracked")
    ts = line.get("ts")
    stamp = _utc_stamp(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else "?"
    return (
        "<tr>"
        f'<td class="num">{_esc(stamp)}</td>'
        f'<td><span class="tag {css}">{_esc(level)}</span></td>'
        f'<td><code class="path">{_esc(line.get("logger", ""))}</code></td>'
        f'<td><pre class="log">{_esc(line.get("message", ""))}</pre></td>'
        "</tr>"
    )


def render_logs_html(payload: Optional[dict], *, nav: Optional[NavItems] = None) -> str:
    """Render the logs page (pure): newest first, every message escaped."""

    payload = payload or {}
    body: List[str] = ["<h1>Logs</h1>"]
    if not payload.get("available"):
        body.append(
            '<div class="empty">Log buffer is disabled (<code>WEB_LOG_BUFFER_LINES=0</code>).</div>'
        )
    else:
        filters = payload.get("filters") or {}
        body.append(_filter_form(filters))
        if payload.get("invalid_level"):
            body.append(
                f'<div class="warn">Unknown level {_esc(payload["invalid_level"])}; showing every level.</div>'
            )
        lines = payload.get("lines") or []
        body.append(
            f'<p class="sub">{len(lines)} of {_esc(payload.get("retained", 0))} retained line(s) '
            f'(buffer holds {_esc(payload.get("capacity", 0))}), newest first. DEBUG records are '
            "never retained.</p>"
        )
        if lines:
            body.append(
                "<table><thead><tr><th>Time (UTC)</th><th>Level</th><th>Logger</th><th>Message</th>"
                f"</tr></thead><tbody>{''.join(_line_row(line) for line in lines)}</tbody></table>"
            )
        else:
            body.append('<div class="empty">No log lines match.</div>')
    body.append(f'<p class="sub">{_LIMITATION}</p>')
    return _page("Logs", "".join(body), footer_note=ops_footer(payload.get("now")), nav=nav, active=PATH)
