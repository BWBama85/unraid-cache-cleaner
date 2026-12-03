"""Extraction page (#117): the RAR extraction ledger, each archive's latest recorded
outcome, and the protection window of every extracted file."""

from __future__ import annotations

from typing import List, Optional

from ..components import _esc, _fmt_bytes, _path_html, _tiles, _utc_stamp
from ..layout import NavEntry, NavItems, _page, ops_footer

PATH = "/extraction"
API_PATH = "/api/extraction"


def _visible(state: object) -> bool:
    operations = getattr(getattr(state, "services", None), "operations", None)
    return operations is not None and operations.extraction_visible()


NAV = NavEntry("Extraction", PATH, _visible)

_STATE_CSS = {"extracted": "keep", "failed": "bad", "claim expired": "bad", "deferred": "unknown"}


def _stamp(value: object) -> str:
    return _utc_stamp(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "—"


def _archive_row(row: dict) -> str:
    state = str(row.get("state") or "unknown")
    tags = f'<span class="tag {_STATE_CSS.get(state, "unknown")}">{_esc(state)}</span>'
    if row.get("future_mtime"):
        tags += ' <span class="tag bad">future mtime</span>'
    when = row.get("extracted_at") or row.get("claimed_at") or row.get("outcome_at")
    size = row.get("size")
    return (
        "<tr>"
        f'<td>{_path_html(row.get("archive_path", "?"))}</td>'
        f"<td>{tags}</td>"
        f'<td class="num">{_esc(_stamp(when))}</td>'
        f'<td class="num">{_esc(_fmt_bytes(size) if size is not None else "—")}</td>'
        f'<td>{_esc(row.get("outcome_message") or "")}</td>'
        "</tr>"
    )


def _output_row(row: dict) -> str:
    tag = (
        '<span class="tag keep">protected</span>'
        if row.get("protected")
        else '<span class="tag unknown">expired</span>'
    )
    return (
        "<tr>"
        f'<td>{_path_html(row.get("output_path", "?"))}</td>'
        f'<td>{_path_html(row.get("archive_path", "?"))}</td>'
        f'<td class="num">{_esc(_stamp(row.get("created_at")))}</td>'
        f'<td class="num">{_esc(_stamp(row.get("protect_until")))}</td>'
        f"<td>{tag}</td>"
        "</tr>"
    )


def render_extraction_html(payload: Optional[dict], *, nav: Optional[NavItems] = None) -> str:
    """Render the extraction page (pure). ``None`` or an unavailable ledger renders the
    empty state; every stored string is escaped."""

    payload = payload or {}
    body: List[str] = ["<h1>Extraction</h1>"]
    enabled = payload.get("extract_enabled")
    if not enabled:
        body.append(
            '<div class="warn">RAR extraction is disabled (<code>EXTRACT_ENABLED=false</code>). '
            "Rows below are history from when it was on.</div>"
        )
    archives = payload.get("archives") or []
    outputs = payload.get("outputs") or []
    if not payload.get("available"):
        body.append(
            '<div class="empty">The extraction ledger is not available yet. The cleaner creates the '
            "state database on its first cycle.</div>"
        )
    elif not archives and not outputs:
        body.append('<div class="empty">No archives have been claimed, extracted, deferred or failed yet.</div>')
    else:
        counts = payload.get("counts") or {}
        body.append(
            _tiles(
                (
                    ("Extracted", counts.get("extracted", 0), "primary"),
                    ("Deferred", counts.get("deferred", 0), ""),
                    ("Failed", counts.get("failed", 0), ""),
                )
            )
        )
        body.append("<h2>Archives</h2>")
        if archives:
            body.append(
                '<p class="sub">Newest first. The status is the ledger&#x27;s for claimed and extracted '
                "archives, otherwise the latest outcome the service recorded (deferrals and failures "
                "leave no ledger row). The one-shot <code>extract</code> command records no outcome.</p>"
                "<table><thead><tr><th>Archive</th><th>Status</th><th>Last change (UTC)</th>"
                "<th>Size</th><th>Detail</th></tr></thead>"
                f"<tbody>{''.join(_archive_row(row) for row in archives)}</tbody></table>"
            )
        else:
            body.append('<div class="empty">No archive rows.</div>')
        body.append("<h2>Extracted files</h2>")
        if outputs:
            body.append(
                '<p class="sub">An extracted file is protected from cleanup until '
                "<code>EXTRACT_PROTECT_SECONDS</code> after it was created, so Radarr or Sonarr "
                "can import it.</p>"
                "<table><thead><tr><th>File</th><th>Archive</th><th>Created (UTC)</th>"
                "<th>Protected until (UTC)</th><th>Protection</th></tr></thead>"
                f"<tbody>{''.join(_output_row(row) for row in outputs)}</tbody></table>"
            )
        else:
            body.append('<div class="empty">No extracted files are tracked.</div>')
    footer = ops_footer(
        payload.get("now"), " &middot; a claimed row may already be finishing; reload for the latest"
    )
    return _page("Extraction", "".join(body), footer_note=footer, nav=nav, active=PATH)
