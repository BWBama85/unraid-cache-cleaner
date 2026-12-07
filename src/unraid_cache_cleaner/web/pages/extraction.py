"""Extraction page (#117): the RAR extraction ledger, each archive's latest recorded
outcome, and the protection window of every extracted file."""

from __future__ import annotations

from typing import List, Optional

from ..components import _esc, _fmt_bytes, _path_html, _stamp, _tag, _tiles
from ..layout import NavEntry, NavItems, _page, operations_of, ops_footer

PATH = "/extraction"
API_PATH = "/api/extraction"


NAV = NavEntry(
    "Extraction", PATH, lambda state: operations_of(state) is not None
    and operations_of(state).extraction_visible(read_ledger=state.report_authorized)
)

_STATE_CSS = {"extracted": "keep", "failed": "bad", "claim expired": "bad", "deferred": "unknown"}


def _archive_row(row: dict) -> str:
    state = str(row.get("state") or "unknown")
    tags = _tag(state, _STATE_CSS.get(state, "unknown"))
    if row.get("future_mtime"):
        tags += " " + _tag("future mtime", "bad")
    if row.get("newer_outcome"):
        # Recorded after the ledger row: a replacement download, or a dry run's check.
        tags += " " + _tag(f'newer: {str(row.get("newer_status")).replace("_", " ")}', "unknown")
        reason = f'at {_esc(_stamp(row.get("newer_at")))}'
        if row.get("newer_message"):
            reason += f': {_esc(row.get("newer_message"))}'
        tags += f'<br><span class="sub">{reason}</span>'
    if row.get("status_id") is not None and row.get("status_id") != row.get("outcome_id"):
        # The status was set by an earlier outcome than the latest one shown: give its reason.
        reason = f'since {_esc(_stamp(row.get("status_at")))}'
        if row.get("status_message"):
            reason += f': {_esc(row.get("status_message"))}'
        tags += f'<br><span class="sub">{reason}</span>'
    size = row.get("size")
    outcome = row.get("outcome")
    detail = ""
    if outcome:
        # The latest recorded outcome, labelled with its time: it may predate the ledger row.
        detail = f'{_esc(str(outcome).replace("_", " "))} at {_esc(_stamp(row.get("outcome_at")))}'
        if row.get("outcome_size") is not None:
            detail += f' ({_esc(_fmt_bytes(row.get("outcome_size")))} observed)'
        if row.get("outcome_message"):
            detail += f': {_esc(row.get("outcome_message"))}'
    return (
        "<tr>"
        f'<td>{_path_html(row.get("archive_path", "?"))}</td>'
        f"<td>{tags}</td>"
        f'<td class="num">{_esc(_stamp(row.get("claimed_at")))}</td>'
        f'<td class="num">{_esc(_stamp(row.get("extracted_at")))}</td>'
        f'<td class="num">{_esc(_fmt_bytes(size) if size is not None else "—")}</td>'
        f"<td>{detail}</td>"
        "</tr>"
    )


def _output_row(row: dict) -> str:
    tag = _tag("protected", "keep") if row.get("protected") else _tag("expired", "unknown")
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
            '<div class="warn">RAR extraction is disabled in this web process '
            "(<code>EXTRACT_ENABLED=false</code>). The rows below are whatever the ledger holds; a "
            "standalone <code>web</code> viewer should be given the cleaner&#x27;s setting.</div>"
        )
    # The settings this page used, shown whether or not any row is listed.
    body.append(
        f'<p class="sub">This web process&#x27;s settings: <code>EXTRACT_ENABLED</code> = '
        f'{"true" if enabled else "false"}, <code>EXTRACT_PROTECT_SECONDS</code> = '
        f"{_esc(payload.get('protect_seconds'))} s. A standalone <code>web</code> viewer must be given "
        "the cleaner&#x27;s values.</p>"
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
                "archives; other archives take it from the outcomes the service recorded (deferrals and "
                "failures leave no ledger row). A deferral or failure recorded after an archive&#x27;s "
                "ledger row (a replacement download at the same path, or a dry run&#x27;s check) is "
                "tagged <em>newer</em> beside the ledger&#x27;s status; the headline counts follow the "
                "status column. The claimed and extracted times and the size are the ledger&#x27;s "
                "when it holds the archive. The last column is the latest outcome the service "
                "recorded, with its time and the size it observed. A dry run reports every archive "
                "it would extract, extracted ones included. The one-shot <code>extract</code> command "
                "records no outcome.</p>"
                "<table><thead><tr><th>Archive</th><th>Status</th><th>Claimed (UTC)</th>"
                "<th>Extracted (UTC)</th><th>Size</th><th>Latest recorded outcome</th></tr></thead>"
                f"<tbody>{''.join(_archive_row(row) for row in archives)}</tbody></table>"
            )
        else:
            body.append('<div class="empty">No archive rows.</div>')
        body.append("<h2>Extracted files</h2>")
        if outputs:
            body.append(
                '<p class="sub">An extracted file is scheduled to stay protected from cleanup until '
                "<code>EXTRACT_PROTECT_SECONDS</code> after it was created, so Radarr or Sonarr can "
                "import it. The time shown is that schedule for the current ledger entry. A successful "
                "extraction of a replacement archive at the same path refreshes the protection of the "
                "files it produces again and ends it early for the old files it does not produce.</p>"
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
