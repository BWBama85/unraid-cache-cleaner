"""Cleanup page (#116): the cleaner's last run, its orphan candidates and their grace
timers, and its recent actions."""

from __future__ import annotations

from typing import List, Optional

from ..components import _esc, _fmt_bytes, _path_html, _render_messages, _stamp, _stat_line, _tag, _tiles
from ..layout import NavEntry, NavItems, _page, operations_of, ops_footer

PATH = "/cleanup"
API_PATH = "/api/cleanup"
NAV = NavEntry("Cleanup", PATH, lambda state: operations_of(state) is not None)


def _duration(seconds: object) -> str:
    try:
        total = int(round(float(seconds)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "?"
    if total < 0:
        return "-" + _duration(-total)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _run_summary(report: dict) -> str:
    started, finished = report.get("started_at"), report.get("finished_at")
    took = (
        _duration(finished - started)
        if isinstance(started, (int, float)) and isinstance(finished, (int, float))
        else "?"
    )
    mode = "dry run (nothing deleted)" if report.get("dry_run") else "live (deletes eligible files)"
    roots = report.get("watch_roots") or []
    parts = [
        f'<p class="sub">Last run started {_esc(_stamp(started))} UTC and finished '
        f"{_esc(_stamp(finished))} UTC after {_esc(took)} &middot; {_esc(mode)}</p>",
        _tiles(
            (
                ("Eligible", report.get("eligible_count", 0), "primary"),
                ("Orphan candidates", report.get("orphan_candidate_count", 0), ""),
                ("Actions", len(report.get("actions") or []), ""),
            )
        ),
        _stat_line(
            (
                ("torrents", report.get("torrent_count", 0)),
                ("tracked files", report.get("tracked_file_count", 0)),
                ("protected dirs", report.get("protected_dir_count", 0)),
                ("scanned files", report.get("scanned_file_count", 0)),
            ),
            lead="Last run",
        ),
    ]
    if roots:
        parts.append(
            '<p class="statline"><span class="label">Watch roots</span> '
            + " ".join(_path_html(root) for root in roots)
            + "</p>"
        )
    parts.append(_render_messages(report.get("errors"), "err"))
    parts.append(_render_messages(report.get("warnings"), "warn"))
    actions = [a for a in report.get("actions") or [] if isinstance(a, dict)]
    if actions:
        parts.append(
            f'<p class="sub">The last run&#x27;s {len(actions)} action(s), from its report:</p>'
            "<table><thead><tr><th>Action</th><th>Status</th><th>Size</th><th>Path</th>"
            "<th>Detail</th></tr></thead>"
            f"<tbody>{''.join(_report_action_row(a) for a in actions)}</tbody></table>"
        )
    return "".join(parts)


def _status_tag(status: str) -> str:
    return _tag(status, {"deleted": "keep", "extracted": "keep", "failed": "bad"}.get(status, "unknown"))


def _action_size(row: dict) -> str:
    """An action's size: a deletion's bytes, or for an extract outcome the first volume's
    measured size, unknown ("—") when nothing was measured (every older row)."""

    if row.get("action") == "extract":
        observed = row.get("observed_size")
        return "—" if observed is None else _fmt_bytes(observed)
    return _fmt_bytes(row.get("size", 0))


def _report_action_row(row: dict) -> str:
    return (
        "<tr>"
        f'<td>{_esc(row.get("action", "?"))}</td>'
        f'<td>{_status_tag(str(row.get("status") or "?"))}</td>'
        f'<td class="num">{_esc(_action_size(row))}</td>'
        f'<td>{_path_html(row.get("path", "?"))}</td>'
        f'<td>{_esc(row.get("message", ""))}</td>'
        "</tr>"
    )


def _candidate_row(row: dict) -> str:
    if row.get("future_mtime_blocks"):
        status = _tag("future mtime — never eligible", "bad")
        age = (
            "never eligible while its mtime is in the future; "
            f'eligible {_esc(_stamp(row.get("eligible_at")))} at the earliest'
        )
    else:
        status = _tag("eligible", "keep") if row.get("eligible") else _tag("waiting", "unknown")
        left = row.get("age_remaining_seconds") or 0
        age = "reached" if not left else f"{_esc(_duration(left))} left"
        if row.get("future_mtime"):
            status += " " + _tag("future mtime", "bad")
            when = _esc(_stamp(row.get("eligible_at")))
            age += f"; eligible since {when}" if row.get("eligible") else f"; eligible {when} at the earliest"
    grace_left = row.get("grace_remaining_seconds") or 0
    grace = "passed" if not grace_left else f"{_esc(_duration(grace_left))} left"
    return (
        "<tr>"
        f'<td>{_path_html(row.get("path", "?"))}</td>'
        f'<td class="num">{_esc(_fmt_bytes(row.get("size", 0)))}</td>'
        f'<td class="num">{_esc(_stamp(row.get("first_seen")))}</td>'
        f"<td>{grace}</td>"
        f"<td>{age}</td>"
        f"<td>{status}</td>"
        "</tr>"
    )


def _settings(payload: dict) -> str:
    """The thresholds this page used, shown whether or not any candidate is listed."""

    return (
        '<p class="sub">A scan treats a file as eligible once it has been an orphan for '
        f"{_esc(_duration(payload.get('orphan_grace_seconds')))} "
        f"(<code>ORPHAN_GRACE_SECONDS</code> = {_esc(payload.get('orphan_grace_seconds'))} s) and is at least "
        f"{_esc(_duration(payload.get('min_file_age_seconds')))} old "
        f"(<code>MIN_FILE_AGE_SECONDS</code> = {_esc(payload.get('min_file_age_seconds'))} s). A dry run only "
        "records the deletion it would make; a live run still checks each eligible file before deleting "
        "it and can skip it or fail. The file-age check passes at the file&#x27;s mtime plus "
        "<code>MIN_FILE_AGE_SECONDS</code>, so with a non-negative minimum a future mtime keeps a file "
        "young until that time passes. These are "
        "this web process&#x27;s settings: a standalone <code>web</code> viewer must be given the "
        "cleaner&#x27;s values, or its timers will not match the cleaner&#x27;s decisions.</p>"
    )


def _candidates(payload: dict) -> str:
    if not payload.get("state_available"):
        return (
            '<div class="empty">The state database is not available yet. The cleaner creates it '
            "on its first cycle.</div>"
        )
    rows = payload.get("candidates") or []
    if not rows:
        return '<div class="empty">No orphan candidates. Nothing is waiting to be deleted.</div>'
    count = payload.get("candidate_count", len(rows))
    shown = f"{len(rows)} of {count}" if count > len(rows) else str(count)
    head = f'<p class="sub">{_esc(shown)} candidate(s), oldest first.</p>'
    return head + (
        "<table><thead><tr><th>Path</th><th>Size</th><th>First seen (UTC)</th><th>Grace</th>"
        "<th>File age</th><th>Status</th></tr></thead>"
        f"<tbody>{''.join(_candidate_row(row) for row in rows)}</tbody></table>"
    )


def _action_row(row: dict) -> str:
    return (
        "<tr>"
        f'<td class="num">{_esc(_stamp(row.get("occurred_at")))}</td>'
        f'<td>{_esc(row.get("action", "?"))}</td>'
        f'<td>{_status_tag(str(row.get("status") or "?"))}</td>'
        f'<td class="num">{_esc(_action_size(row))}</td>'
        f'<td>{_path_html(row.get("path", "?"))}</td>'
        f'<td>{_esc(row.get("message", ""))}</td>'
        "</tr>"
    )


def _actions(payload: dict) -> str:
    if not payload.get("state_available"):
        return ""
    rows = payload.get("actions") or []
    if not rows:
        return '<div class="empty">No cleanup or extraction actions have been recorded yet.</div>'
    return (
        f'<p class="sub">{len(rows)} most recent, newest first. In dry-run mode every cycle '
        "records the files it would delete.</p>"
        "<table><thead><tr><th>Time (UTC)</th><th>Action</th><th>Status</th><th>Size</th>"
        "<th>Path</th><th>Detail</th></tr></thead>"
        f"<tbody>{''.join(_action_row(row) for row in rows)}</tbody></table>"
    )


def render_cleanup_html(payload: Optional[dict], *, nav: Optional[NavItems] = None) -> str:
    """Render the cleanup page (pure). ``None`` renders the no-run empty state."""

    payload = payload or {}
    body: List[str] = ["<h1>Cleanup</h1>"]
    report = payload.get("report")
    if payload.get("report_unreadable"):
        body.append(
            '<div class="err">The last-run report exists but this web process cannot read it '
            "(permissions, or not a regular file). The database half below is unaffected.</div>"
        )
    elif payload.get("report_malformed"):
        body.append(
            '<div class="err">The last-run report could not be read: it does not have the shape '
            "the service writes. The database half below is unaffected.</div>"
        )
    elif isinstance(report, dict):
        body.append(_run_summary(report))
    else:
        body.append(
            '<div class="empty">No cleanup run recorded yet — the service writes one after its '
            "first cycle.</div>"
        )
    body.append("<h2>Orphan candidates</h2>")
    body.append(_settings(payload))
    body.append(_candidates(payload))
    body.append("<h2>Recent actions</h2>")
    body.append(_actions(payload) or '<div class="empty">No action history is available yet.</div>')
    return _page("Cleanup", "".join(body), footer_note=ops_footer(payload.get("now")), nav=nav, active=PATH)
