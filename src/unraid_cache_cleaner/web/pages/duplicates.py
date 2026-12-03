"""The Plex duplicate report page and its reclaim flow pages (preview/confirm/result).

Pure functions over the report payload dict; the server supplies the nav.
"""

from __future__ import annotations

from typing import List, Optional, Sequence

from ... import dedupe, hasher
from ...web_actions import STATUS_WOULD_DELETE, ReclaimResponse
from ..components import (
    JS_FORMAT_BYTES,
    _as_int,
    _esc,
    _fmt_bytes,
    _path_html,
    _render_messages,
    _stat_line,
    _tiles,
    _utc_stamp,
)
from ..layout import BASE_NAV, NavEntry, NavItems, _ACTION_FOOTER, _READONLY_FOOTER, _page
from . import actions as actions_page

PATH = "/"
NAV = NavEntry("Duplicates", PATH)

def _rescan_control(show_rescan: bool) -> str:
    """The "Regenerate report" control (#77): a no-JS form that POSTs to
    ``/actions/rescan``. Rendered only when a rescan service is attached (actions on and
    Plex configured). Authorization is the unlock session (already held once the operator
    unlocked to reclaim) or the optional token field, so a locked browser can still start
    a regeneration by pasting the token — mirroring the reclaim form."""

    if not show_rescan:
        return ""
    return (
        '<form class="rescan" method="post" action="/actions/rescan">'
        '<button type="submit">Regenerate report</button>'
        '<input type="password" name="token" autocomplete="off" '
        'placeholder="action token (only if not unlocked)">'
        '<span class="sub">Fans out to Plex; runs in the background.</span>'
        "</form>"
    )


def render_report_html(
    payload: Optional[dict],
    *,
    actions_enabled: bool = False,
    show_history_link: bool = False,
    show_rescan: bool = False,
    script_nonce: Optional[str] = None,
    nav: Optional[NavItems] = None,
) -> str:
    """Render the report payload as a full HTML page (pure).

    When ``actions_enabled`` the reclaimable section is wrapped in a no-JS form
    (a checkbox per redundant copy + a token field) that POSTs to
    ``/actions/reclaim``; otherwise the page is the Phase 1 read-only viewer.
    ``nav`` is the visible navigation the server computed (see :mod:`..layout`);
    without one, ``show_history_link`` adds the History entry to the base nav.

    ``script_nonce`` (#80): when supplied *and* ``actions_enabled``, the reclaim
    form gains a single inline enhancement ``<script nonce="…">`` (select-all + a
    live selected count/size) plus the inert controls it drives. It is pure
    progressive enhancement — the form submits and every target is selectable with
    JavaScript disabled — and the nonce must equal the one the response's CSP
    ``script-src`` carries or the browser refuses to run it.
    """

    footer = _ACTION_FOOTER if actions_enabled else _READONLY_FOOTER
    rescan = _rescan_control(show_rescan)
    if nav is None and show_history_link:
        nav = BASE_NAV + ((actions_page.NAV.title, actions_page.NAV.path),)

    if payload is None:
        body = (
            "<h1>Plex duplicate report</h1>"
            + '<p class="sub">No report available yet.</p>'
            + rescan
            + '<div class="empty">Run <code>unraid-cache-cleaner plex-duplicates</code> '
            "(or wait for the scheduled scan) to generate a report, then reload this "
            "page. This viewer only displays an existing report — it never runs a "
            "scan itself.</div>"
        )
        return _page("Plex duplicate report", body, footer_note=footer, nav=nav, active=PATH)

    groups = payload.get("groups") or []
    totals = payload.get("totals") or {}
    arr_enabled = bool(payload.get("arr_enabled"))

    parts: List[str] = ["<h1>Plex duplicate report</h1>", rescan]
    parts.append(f'<p class="sub">{_render_meta(payload)}</p>')
    parts.append(_render_totals(totals, arr_enabled))
    parts.append(_render_messages(payload.get("warnings"), "warn"))
    parts.append(_render_messages(payload.get("errors"), "err"))

    if not groups:
        parts.append(
            '<div class="empty">No duplicate media found in the scanned sections. '
            "Nothing to reclaim.</div>"
        )
        return _page("Plex duplicate report", "".join(parts), footer_note=footer, nav=nav, active=PATH)

    # The reclaimable set is every group the shared predicate permits — excluding
    # both ``mismatch`` (different titles) and, when the content-hash pass ran,
    # ``different-content`` (hash-proven different bytes). Excluding the latter here
    # is what keeps a downgraded group out of the reclaim form's checkboxes.
    reclaimable = [g for g in groups if dedupe.is_reclaimable(g.get("classification", ""))]
    mismatches = [g for g in groups if g.get("classification") == dedupe.MISMATCH]
    different = [g for g in groups if g.get("classification") == dedupe.DIFFERENT]

    reclaimable_html = _render_reclaimable(
        reclaimable,
        actions_enabled=actions_enabled,
        # The run's HASH_MODE grades a redundancy badge (proof vs sample), so it rides
        # from the payload rather than being inferred from a bucket.
        hash_mode=str(payload.get("hash_mode") or ""),
    )
    if actions_enabled:
        reclaimable_html = _wrap_reclaim_form(
            reclaimable_html, payload.get("generated_at"), script_nonce=script_nonce
        )
    parts.append(reclaimable_html)
    parts.append(_render_mismatches(mismatches))
    if different:
        parts.append(_render_different_content(different))
    parts.append(_render_arr_tracked(reclaimable, arr_enabled))
    return _page("Plex duplicate report", "".join(parts), footer_note=footer, nav=nav, active=PATH)


#: The single inline enhancement script (#80), admitted only under a matching
#: ``script-src 'nonce-…'``. Pure progressive enhancement: wires the (otherwise
#: inert, no-``name`` so never submitted) "select all" box to toggle every reclaim
#: checkbox and shows a live selected count + size total from each checkbox's
#: ``data-bytes``, formatted by the shared ``fb`` (:data:`..components.JS_FORMAT_BYTES`). No fetch/XHR, no external asset, no auth, never submits a delete;
#: the form is fully usable with this disabled. Kept tiny and self-contained.
_INLINE_SCRIPT = (
    "(function(){"
    + JS_FORMAT_BYTES
    + "var f=document.querySelector('form.reclaim');if(!f)return;"
    "var boxes=[].slice.call(f.querySelectorAll('input[type=checkbox][name=target]'));"
    "var all=document.getElementById('ucc-select-all');"
    "var out=document.getElementById('ucc-selected');"
    "function upd(){var n=0,b=0;boxes.forEach(function(x){"
    "if(x.checked){n++;b+=parseInt(x.getAttribute('data-bytes')||'0',10)||0;}});"
    "if(all){all.checked=n>0&&n===boxes.length;}"
    "if(out){out.textContent=n+' selected \\u00b7 '+fb(b);}}"
    "if(all){all.addEventListener('change',function(){"
    "boxes.forEach(function(x){x.checked=all.checked;});upd();});}"
    "boxes.forEach(function(x){x.addEventListener('change',upd);});upd();"
    "})();"
)


def _wrap_reclaim_form(
    reclaimable_html: str, generated_at: object, *, script_nonce: Optional[str] = None
) -> str:
    """Wrap the reclaimable table in the no-JS action form: the checkboxes rendered
    inside it, plus the token field, the hidden ``generated_at`` freshness token,
    and the submit button. No JavaScript required — a native form POST keeps the
    strict CSP (only ``form-action 'self'`` is relaxed).

    The form posts to ``/actions/preview`` (not the destructive ``/actions/reclaim``):
    the operator lands on a confirmation page (#62) before anything is deleted. The
    token is optional (#68) — pasting it once establishes an unlock session so a
    later reclaim need not re-paste it; an already-unlocked browser can leave it
    blank and the preview authenticates via the session cookie.

    ``script_nonce`` (#80): when supplied, an inert "select all" checkbox + a live
    selected-total readout are rendered and the single :data:`_INLINE_SCRIPT` is
    emitted with that nonce. Purely additive — omitted entirely without a nonce, and
    inert (unchecked, unsubmitted) with scripts disabled."""

    gen = _esc("" if generated_at is None else generated_at)
    select_all = (
        '<label><input type="checkbox" id="ucc-select-all"> Select all</label> '
        '<span class="sub" id="ucc-selected"></span> '
        if script_nonce
        else ""
    )
    script = (
        f'<script nonce="{_esc(script_nonce)}">{_INLINE_SCRIPT}</script>'
        if script_nonce
        else ""
    )
    return (
        '<form method="post" action="/actions/preview" class="reclaim">'
        + reclaimable_html
        + f'<input type="hidden" name="report_generated_at" value="{gen}">'
        + '<div class="controls">'
        + select_all
        + '<label>Action token '
        + '<input type="password" name="token" autocomplete="off"></label> '
        + '<button type="submit">Preview reclaim&hellip;</button></div>'
        + '<p class="sub">Shows a confirmation page listing exactly what would be '
        + "deleted before anything is removed. Paste <code>WEB_ACTION_TOKEN</code> "
        + "once to unlock this browser for an hour; leave it blank if already "
        + "unlocked. An *arr-tracked copy is removed via Radarr/Sonarr so it does not "
        + "re-download. Refuses the keeper, mismatch groups, and unconfirmed copies. "
        + "Honors <code>WEB_ACTIONS_DRY_RUN</code>.</p>"
        + "</form>"
        + script
    )


def _fragment_safe(value: str) -> str:
    """Encode an arbitrary string into the fixed ``[A-Za-z0-9_]`` charset so it is
    byte-identical inside an HTML ``id`` attribute and a URL ``#fragment`` — no
    percent-encoding (which the browser decodes once, so a ``%20`` in the id would
    never match ``#…%20``) and no CSS/URL-fragment-special character survives.

    ASCII alphanumerics pass through unchanged — a numeric Plex ``rating_key`` keeps
    its literal form — and every other byte becomes ``_<hex>``. ``_`` is therefore
    only ever an escape marker, so the mapping is injective: distinct inputs yield
    distinct tokens (no two copies collide on one anchor)."""

    out: List[str] = []
    for ch in value:
        if ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.extend(f"_{byte:02x}" for byte in ch.encode("utf-8"))
    return "".join(out)


def _copy_anchor_token(rating_key: object, part_id: object) -> str:
    """The stable, round-trip-safe token shared by a copy's report-row ``id`` and the
    reclaim-result ``/#…`` link-back (#80/#87): ``copy-<rating_key>-<part_id>`` with
    each component :func:`_fragment_safe`-encoded. Because a literal ``-`` in a
    component is escaped, the two ``-`` in the template are unambiguous separators, so
    the token round-trips even for a ``rating_key`` carrying a space, ``#``, or other
    special character; numeric keys render exactly as before (``copy-900-2``)."""

    return f"copy-{_fragment_safe(str(rating_key))}-{_fragment_safe(str(part_id))}"


def _result_target_cell(result: object) -> str:
    """The Target cell for a reclaim-result row: the ``rating_key:part_id`` id, linked
    back to the exact report row it affected (#80) via the copy's stable ``/#copy-…``
    anchor. An unaddressable target (missing key/part) renders as plain text so the
    link never points at an anchor that cannot exist."""

    rating_key = getattr(result, "rating_key", "")
    part_id = getattr(result, "part_id", "")
    label = f"{_esc(rating_key)}:{_esc(part_id)}"
    if not rating_key or not part_id:
        return f"<td>{label}</td>"
    anchor = _esc("/#" + _copy_anchor_token(rating_key, part_id))
    return f'<td><a href="{anchor}">{label}</a></td>'


def render_reclaim_result_html(
    response: ReclaimResponse, *, nav: Optional[NavItems] = None
) -> str:
    """Render a reclaim outcome as an HTML result page (for the browser form).

    Each target links back to the exact report row it affected (#80); a same-origin
    ``/#copy-…`` fragment that the report highlights via ``:target`` CSS, so the
    operator lands on the copy they just acted on rather than a generic back-link."""

    rows: List[str] = []
    for result in response.results:
        rows.append(
            "<tr>"
            f'<td>{_esc(result.status)}</td>'
            f'<td>{_esc(result.backend or "-")}</td>'
            f'{_result_target_cell(result)}'
            f'<td class="num">{_esc(_fmt_bytes(result.reclaimed_bytes))}</td>'
            f'<td>{_esc(result.message)}</td>'
            "</tr>"
        )
    mode = "DRY-RUN (nothing was deleted)" if response.dry_run else "LIVE"
    body = [f"<h1>Reclaim result &mdash; {_esc(mode)}</h1>"]
    if response.message:
        body.append(f'<div class="warn">{_esc(response.message)}</div>')
    if rows:
        body.append(
            "<table><thead><tr><th>Status</th><th>Backend</th><th>Target</th>"
            "<th>Reclaimed</th><th>Detail</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
        )
        body.append(
            '<p class="sub">Each target links back to the copy it affected on the '
            "report. A deleted copy is gone from the next regenerated report; a "
            "refused one is still listed there for review.</p>"
        )
    elif not response.message:
        body.append('<div class="empty">No targets were selected.</div>')
    body.append('<p class="sub"><a href="/">&larr; Back to the report</a></p>')
    return _page("Reclaim result", "".join(body), footer_note=_ACTION_FOOTER, nav=nav)


# --------------------------------------------------------------------------- #
# Confirmation step (#62) — interstitial preview before the destructive POST    #
# --------------------------------------------------------------------------- #

def render_reclaim_confirm_html(
    response: ReclaimResponse,
    generated_at: object,
    *,
    dry_run: bool,
    session_token: Optional[str] = None,
    nav: Optional[NavItems] = None,
) -> str:
    """Render the interstitial confirmation page for a preview (#62).

    ``response`` is a forced-dry-run :class:`ReclaimResponse`, so its ``would-delete``
    results are what a confirm would act on and its ``refused`` results explain what
    the plan already excludes (keeper, mismatch, unknown, …). Only the ``would-delete``
    targets are carried into the confirm form as hidden fields; the confirm re-runs
    the full validation server-side, so these are a selection to re-check, never a
    trusted plan. No token field — the browser proves authorization with the unlock
    session cookie set alongside this page (#68).

    ``dry_run`` is the *configured* reclaim mode (``WEB_ACTIONS_DRY_RUN``) — i.e. what
    the confirm submit will actually do — **not** ``response.dry_run`` (which the
    preview always forces to ``True``). The two diverge whenever live mode is
    configured, so the page's "removes nothing" / "permanently deletes" wording must
    track ``dry_run`` or it would tell an operator in live mode that Confirm is
    harmless.

    ``session_token`` (#79) is the minted unlock credential embedded as a hidden field so
    the confirm authorizes without a cookie (the browser may have dropped it). It carries
    no secret — it is the same HMAC value as the unlock cookie — so putting it in the page
    is safe; ``None`` simply omits the field (cookie-only, as before)."""

    would = [r for r in response.results if r.status == STATUS_WOULD_DELETE]
    refused = [r for r in response.results if r.status != STATUS_WOULD_DELETE]
    total = sum(_as_int(r.reclaimed_bytes) for r in would)

    body: List[str] = ["<h1>Confirm reclaim</h1>"]
    if dry_run:
        body.append(
            '<div class="warn">Dry-run mode (<code>WEB_ACTIONS_DRY_RUN=true</code>): '
            "confirming reports what would be deleted but removes nothing.</div>"
        )
    elif would:
        body.append(
            '<div class="err">Live mode: clicking Confirm permanently deletes the '
            "files below.</div>"
        )

    if would:
        copies = f"cop{'y' if len(would) == 1 else 'ies'}"
        if dry_run:
            lead = (
                f"Dry run: <strong>{len(would)}</strong> redundant {copies} "
                f"({_esc(_fmt_bytes(total))}) would be deleted &mdash; confirming "
                "removes nothing."
            )
        else:
            lead = (
                f"You are about to delete <strong>{len(would)}</strong> redundant "
                f"{copies} totaling <strong>{_esc(_fmt_bytes(total))}</strong>. This "
                "permanently deletes these files and cannot be undone."
            )
        body.append(f'<p class="sub">{lead}</p>')
        body.append(_confirm_targets_table(would))
        body.append(_confirm_form(would, generated_at, session_token))
    else:
        body.append(
            '<div class="empty">Nothing selected would be deleted &mdash; every '
            "selected copy was refused or no copy was selected. Review the reasons "
            "below, then go back and adjust your selection.</div>"
        )

    if refused:
        body.append('<h2>Excluded from this reclaim</h2>')
        body.append(_confirm_targets_table(refused))

    body.append('<p class="sub"><a href="/">&larr; Cancel and go back to the report</a></p>')
    return _page("Confirm reclaim", "".join(body), footer_note=_ACTION_FOOTER, nav=nav)


def _confirm_targets_table(results: Sequence) -> str:
    rows: List[str] = []
    for result in results:
        rows.append(
            "<tr>"
            f'<td>{_esc(result.status)}</td>'
            f'<td>{_esc(result.backend or "-")}</td>'
            f'<td>{_esc(result.rating_key)}:{_esc(result.part_id)}</td>'
            f'<td class="num">{_esc(_fmt_bytes(result.reclaimed_bytes))}</td>'
            f'<td>{_esc(result.message)}</td>'
            "</tr>"
        )
    return (
        "<table><thead><tr><th>Plan</th><th>Backend</th><th>Target</th>"
        "<th>Size</th><th>Detail</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _confirm_form(would: Sequence, generated_at: object, session_token: Optional[str] = None) -> str:
    """The Confirm form: hidden ``target`` fields for the would-delete copies plus the
    freshness token, POSTing to the destructive ``/actions/reclaim``. Carries no raw
    token field — authorization rides on the unlock session cookie (#68) or, when
    ``session_token`` is supplied, a hidden ``session`` field (the #79 cookie-less
    fallback) holding that same signed, secret-free value."""

    gen = _esc("" if generated_at is None else generated_at)
    hidden = "".join(
        f'<input type="hidden" name="target" value="{_esc(f"{r.rating_key}:{r.part_id}")}">'
        for r in would
    )
    session_field = (
        f'<input type="hidden" name="session" value="{_esc(session_token)}">'
        if session_token
        else ""
    )
    return (
        '<form method="post" action="/actions/reclaim" class="reclaim">'
        + hidden
        + f'<input type="hidden" name="report_generated_at" value="{gen}">'
        + session_field
        + '<div class="controls"><button type="submit">'
        + f"Confirm delete of {len(would)} cop{'y' if len(would) == 1 else 'ies'}"
        + "</button></div></form>"
    )


def render_reclaim_notice_html(
    title: str, message: str, *, nav: Optional[NavItems] = None
) -> str:
    """A minimal action-layer notice page (a gate refusal or a stale-report warning
    surfaced by the preview step), escaping the service-supplied ``message`` and
    linking back to the report."""

    body = (
        f"<h1>{_esc(title)}</h1>"
        f'<div class="warn">{_esc(message)}</div>'
        '<p class="sub"><a href="/">&larr; Back to the report</a></p>'
    )
    return _page(title, body, footer_note=_ACTION_FOOTER, nav=nav)


def _render_meta(payload: dict) -> str:
    bits: List[str] = []
    generated = payload.get("generated_at")
    if isinstance(generated, (int, float)):
        # Rendered as the raw epoch plus a compact UTC stamp; no locale/tz guess.
        stamp = _utc_stamp(generated)
        bits.append(f"Generated {_esc(stamp)}")
    plex_url = payload.get("plex_url")
    if plex_url:
        bits.append(f"Plex: <code>{_esc(plex_url)}</code>")
    sections = payload.get("sections") or []
    if sections:
        names = ", ".join(
            f"{_esc(s.get('title', '?'))} (#{_esc(s.get('key', '?'))})" for s in sections
        )
        bits.append(f"Sections: {names}")
    return " &middot; ".join(bits) or "No scan metadata."



#: The content-hash diagnostic counters (#9, #93), in display order. They ride only on
#: a hashed report, so an ``off`` report shows no hash line at all.
_HASH_COUNTERS = (
    ("Hash-confirmed", "hash_confirmed_count"),
    # Sample-match is a successful partial-mode result; without it a partial run with
    # matching samples would read as size-only output.
    ("Sample-match", "hash_sample_match_count"),
    ("Different content (excluded)", "different_content_count"),
    ("Unhashable (size-only)", "hash_unhashable_count"),
    # Upgrades hiding a byte-identical same-size copy (#93): explains a reclaim, never
    # changes one.
    ("Redundant in upgrades", "hash_redundant_upgrade_count"),
)


def _render_totals(totals: dict, arr_enabled: bool) -> str:
    """At most three headline tiles (the reclaimable figure leads at display size),
    secondary figures on one stat line, and the hash diagnostics on one line that
    collapses to a summary when every counter is zero."""

    tiles = [
        ("Reclaimable", _fmt_bytes(totals.get("reclaimable_bytes", 0)), "primary"),
        ("Duplicate groups", totals.get("duplicate_group_count", 0), ""),
        ("Mismatches (excluded)", totals.get("mismatch_count", 0), ""),
    ]
    secondary = [
        ("Reclaimable (keep smallest)", _fmt_bytes(totals.get("reclaimable_bytes_keep_smallest", 0))),
    ]
    if arr_enabled:
        secondary.append(("*arr-tracked reclaimable", totals.get("arr_tracked_reclaimable_count", 0)))
    return _tiles(tiles) + _stat_line(secondary) + _render_hash_line(totals)


def _render_hash_line(totals: dict) -> str:
    if "hash_confirmed_count" not in totals:
        return ""
    counters = [(label, _as_int(totals.get(key, 0))) for label, key in _HASH_COUNTERS]
    if not any(value for _, value in counters):
        # Zero counters do not prove the pass ran (it can be skipped yet still emit them),
        # so the summary states the counts, not that hashing happened.
        return '<p class="diag"><span class="label">Content hash</span> no hash results (all counters 0)</p>'
    return _stat_line(counters, css="diag", lead="Content hash")


def _copy_label(copy: Optional[dict]) -> str:
    res = (copy or {}).get("resolution") or "?"
    return _esc(res)


def _file_li(entry: dict) -> str:
    """One physical-file list item: escaped path + right-aligned true size."""

    return (
        f'<li>{_path_html(entry.get("file", "?"))} '
        f'<span class="num">{_esc(_fmt_bytes(entry.get("size", 0)))}</span></li>'
    )


def _render_parts(copy: dict) -> str:
    """A <ul> of the copy's physical files at their true sizes (#17)."""

    files = copy.get("parts") or [{"file": copy.get("file"), "size": copy.get("size")}]
    return f'<ul class="parts">{"".join(_file_li(p) for p in files)}</ul>'


def _is_keeper(copy: dict, keeper: Optional[dict]) -> bool:
    """Identity match against the report's authoritative ``keeper`` copy.

    A logical copy is uniquely identified by its first-part ``file`` and its Plex
    ``media_id``; the serialized keeper carries the same two, so this holds even
    if ``copies`` were ever reordered for display.
    """

    if keeper is None:
        return False
    return copy.get("file") == keeper.get("file") and copy.get("media_id") == keeper.get(
        "media_id"
    )


def _reclaim_candidates(group: dict) -> List[dict]:
    """The redundant copies a reclaim would delete: every copy but the keeper.

    Uses the report's explicit ``keeper`` field rather than assuming ``copies`` is
    keeper-first, so the view can never mislabel the wrong copy as the keeper.
    Falls back to "all but the first" only when no keeper is serialized.
    """

    copies = group.get("copies") or []
    keeper = group.get("keeper")
    if keeper is None:
        return copies[1:]
    return [c for c in copies if not _is_keeper(c, keeper)]


def _assoc_tag(copy: dict) -> str:
    assoc = copy.get("association")
    if assoc == "tracked":
        svc = copy.get("arr_tracked") or "*arr"
        return f'<span class="tag tracked">{_esc(svc)}</span>'
    if assoc == "unknown":
        return '<span class="tag unknown">unknown</span>'
    return ""


def _copy_target(group: dict, copy: dict) -> Optional[tuple]:
    """The ``(rating_key, part_id)`` a reclaim addresses this copy by — its Plex
    ``rating_key`` and the copy's first physical ``part_id`` — or ``None`` when the
    copy is unaddressable (no rating_key or a zero/absent first part). Shared by the
    reclaim checkbox and the #80 report-row anchor so the checkbox value and the
    anchor a result page links back to are always the same id."""

    rating_key = group.get("rating_key")
    parts = copy.get("parts") or []
    part_id = parts[0].get("part_id") if parts and isinstance(parts[0], dict) else None
    if not rating_key or not part_id:
        return None
    return rating_key, part_id


def _copy_anchor_id(group: dict, copy: dict) -> Optional[str]:
    """The stable HTML ``id`` for an addressable reclaimable copy row (#80),
    ``copy-<rating_key>-<part_id>``, or ``None`` when the copy is unaddressable.
    A reclaim *result* row links back to ``/#<this id>`` so an operator lands on
    (and, via ``:target`` CSS, sees highlighted) the exact copy they acted on."""

    target = _copy_target(group, copy)
    if target is None:
        return None
    return _copy_anchor_token(target[0], target[1])


def _anchor_attr(anchor_id: Optional[str]) -> str:
    """An `` id="…"`` attribute (leading space, escaped) for a copy row, or ``""``
    when the copy has no stable anchor. The id is derived only from the report's own
    rating_key/part_id, but is HTML-escaped anyway so a hostile report can never break
    out of the attribute."""

    return f' id="{_esc(anchor_id)}"' if anchor_id else ""


def _checkbox(group: dict, copy: dict, actions_enabled: bool) -> str:
    """A reclaim checkbox for one redundant copy, valued ``{rating_key}:{part_id}``
    on the copy's first physical part. Targeting any one part reclaims the whole
    logical copy (all its parts), so one checkbox per copy is enough. Omitted when
    the copy is unaddressable (no rating_key or a zero/absent first part_id) so a
    row can never post an id the action layer would refuse anyway. Carries the copy's
    size as ``data-bytes`` for the optional live-total script (#80)."""

    if not actions_enabled:
        return ""
    target = _copy_target(group, copy)
    if target is None:
        return '<span class="tag unknown">n/a</span> '
    value = f"{target[0]}:{target[1]}"
    size = _as_int(copy.get("size"))
    return (
        f'<input type="checkbox" name="target" value="{_esc(value)}" '
        f'data-bytes="{size}"> '
    )


#: Allowlisted ``hash_status`` -> (badge label, css modifier, tooltip) for the
#: reclaimable rows (#94), mirroring the CLI table's ``[hash:…]`` tags. Any value not
#: listed — ``""`` on an ``HASH_MODE=off`` group, or an unknown status — renders no
#: badge, so an off report is byte-for-byte unchanged. ``different`` is absent by
#: design: those groups are excluded from reclaimable (shown in their own review
#: section), so they never reach a reclaimable row. An ``upgrade`` has no group-wide
#: status and falls through to the same-size redundancy badge below (#93).
_HASH_BADGES = {
    "confirmed": ("hash: confirmed", "hash-confirmed", "Byte-for-byte identical (full hash)"),
    "sample-match": (
        "hash: sample-match",
        "hash-sample",
        "Head and tail samples match (partial hash) — a strong signal, not proof",
    ),
    "unhashable": (
        "hash: unhashable",
        "hash-unhashable",
        "Contents could not be verified — reclaimable on size alone",
    ),
}


def _redundant_bucket_copies(group: dict) -> int:
    """Copies in this group's same-size buckets proven redundant (#93), from the payload.

    The JSON mirror of :func:`dedupe.redundant_bucket_copies`. Defensive about shape —
    the viewer renders whatever report file it is pointed at, including one written by
    an older version that has no ``hash_buckets`` at all — so anything unexpected reads
    as ``0`` (no badge) rather than raising.
    """

    buckets = group.get("hash_buckets")
    if not isinstance(buckets, list):
        return 0
    return sum(
        _as_int(bucket.get("redundant_count"))
        for bucket in buckets
        if isinstance(bucket, dict)
    )


def _redundant_badge(redundant: int, hash_mode: str) -> tuple:
    """The same-size redundancy badge for an ``upgrade`` row (#93).

    Graded by ``hash_mode``, because that — and nothing about the bucket itself — is
    what decides whether a match is proof: ``full`` read every byte, ``partial`` read
    only the head and tail. Claiming "byte-identical" for a ``partial`` match would
    assert proof the pass never obtained, so the two modes get different wording *and*
    different styling, exactly as the group-wide ``confirmed`` / ``sample-match`` badges
    above already do.
    """

    if hash_mode == hasher.HASH_FULL:
        return (
            f"hash: redundant ×{redundant}",
            "hash-confirmed",
            f"{redundant} same-size copies here are byte-identical to a sibling "
            "(full hash) — the keeper is unaffected",
        )
    return (
        f"hash: redundant ×{redundant} (sampled)",
        "hash-sample",
        f"{redundant} same-size copies here match a sibling on their head and tail "
        "samples (partial hash) — a strong signal, not proof; the keeper is unaffected",
    )


def _hash_badge(group: dict, hash_mode: str = "") -> str:
    """A small inline hash-status badge for a reclaimable row, or ``""`` (#94, #93).

    The group-wide verdict wins when present; an ``upgrade`` has none and instead earns
    a badge when its same-size buckets proved redundant copies. Mirrors the CLI table's
    tag rules exactly, including staying silent on a merely-``different`` bucket.
    """

    badge = _HASH_BADGES.get(str(group.get("hash_status") or ""))
    if badge is None:
        redundant = _redundant_bucket_copies(group)
        if not redundant:
            return ""
        badge = _redundant_badge(redundant, hash_mode)
    label, css, title = badge
    return f' <span class="tag {css}" title="{_esc(title)}">{_esc(label)}</span>'


def _render_reclaimable(
    groups: List[dict], *, actions_enabled: bool = False, hash_mode: str = ""
) -> str:
    groups = sorted(groups, key=lambda g: -_as_int(g.get("reclaimable_bytes")))
    total = sum(_as_int(g.get("reclaimable_bytes")) for g in groups)
    header = (
        f"<h2>Reclaimable (safe) &mdash; {_esc(_fmt_bytes(total))} "
        f"across {len(groups)} groups</h2>"
    )
    if not groups:
        return header + '<div class="empty">None.</div>'

    rows: List[str] = []
    for group in groups:
        copies = group.get("copies") or []
        candidates = _reclaim_candidates(group)
        keep_res = _copy_label(group.get("keeper"))
        detail = "".join(
            f'<div{_anchor_attr(_copy_anchor_id(group, c))} class="copy">'
            f'{_checkbox(group, c, actions_enabled)}{_assoc_tag(c)} '
            f'{_copy_label(c)}{_render_parts(c)}</div>'
            for c in candidates
        )
        rows.append(
            "<tr>"
            f'<td class="num fig">{_esc(_fmt_bytes(group.get("reclaimable_bytes", 0)))}</td>'
            f'<td>{_esc(group.get("classification", "?"))}'
            f"{_hash_badge(group, hash_mode)}</td>"
            f'<td>{_esc(group.get("kind", "?"))}</td>'
            f'<td><span class="tag keep">keep {keep_res}</span></td>'
            f'<td class="num">{len(copies)}</td>'
            f'<td>{_esc(group.get("title", "?"))}{detail}</td>'
            "</tr>"
        )
    return (
        header
        + "<table><thead><tr><th>Reclaimable</th><th>Class</th><th>Kind</th>"
        "<th>Keeper</th><th>Copies</th><th>Title &amp; redundant copies</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_mismatches(groups: List[dict]) -> str:
    header = (
        "<h2>Review &mdash; possible mismatches (never reclaimed) &mdash; "
        f"{len(groups)} groups</h2>"
    )
    if not groups:
        return header + '<div class="empty">None.</div>'
    rows: List[str] = []
    for group in sorted(groups, key=lambda g: (g.get("kind", ""), g.get("title", ""))):
        copies = group.get("copies") or []
        files = "".join(_file_li(c) for c in copies)
        rows.append(
            "<tr>"
            f'<td>{_esc(group.get("kind", "?"))}</td>'
            f'<td>{_esc(group.get("title", "?"))}<ul class="parts">{files}</ul></td>'
            "</tr>"
        )
    return (
        header
        + "<p class=\"sub\">Plex merged different titles under one item; a delete here "
        "would destroy a different film/episode. Check each by hand.</p>"
        "<table><thead><tr><th>Kind</th><th>Title &amp; conflicting files</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_different_content(groups: List[dict]) -> str:
    """Render groups the content-hash pass (#9) proved hold different bytes.

    Plex reported these as same-size copies of one item, but hashing found they are
    not byte-identical — so they are excluded from reclaimable (never in the reclaim
    form) and shown here for manual review, exactly like a mismatch."""

    header = (
        "<h2>Review &mdash; different content (hash mismatch, excluded) &mdash; "
        f"{len(groups)} groups</h2>"
    )
    if not groups:
        return header + '<div class="empty">None.</div>'
    rows: List[str] = []
    for group in sorted(groups, key=lambda g: (g.get("kind", ""), g.get("title", ""))):
        copies = group.get("copies") or []
        files = "".join(_file_li(c) for c in copies)
        rows.append(
            "<tr>"
            f'<td>{_esc(group.get("kind", "?"))}</td>'
            f'<td>{_esc(group.get("title", "?"))}<ul class="parts">{files}</ul></td>'
            "</tr>"
        )
    return (
        header
        + "<p class=\"sub\">These same-size copies are <strong>not</strong> byte-for-byte "
        "identical (content-hash pass). One is not a redundant copy of the other, so they "
        "are excluded from reclaim &mdash; review each by hand.</p>"
        "<table><thead><tr><th>Kind</th><th>Title &amp; differing files</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_arr_tracked(groups: List[dict], arr_enabled: bool) -> str:
    header = "<h2>&#9888; *arr-tracked (Radarr/Sonarr)</h2>"
    if not arr_enabled:
        return header + (
            '<div class="empty">Not configured. Set <code>RADARR_URL</code>/'
            "<code>RADARR_API_KEY</code> or <code>SONARR_URL</code>/"
            "<code>SONARR_API_KEY</code> to flag redundant copies that re-download "
            "when deleted.</div>"
        )
    rows: List[str] = []
    unknown_count = 0
    for group in groups:
        for copy in _reclaim_candidates(group):  # non-keeper reclaim candidates
            assoc = copy.get("association")
            if assoc == "unknown":
                unknown_count += 1
            if assoc != "tracked":
                continue
            rows.append(
                "<tr>"
                f'<td>{_esc(group.get("kind", "?"))}</td>'
                f'<td>{_esc(group.get("title", "?"))}</td>'
                f'<td>{_esc(copy.get("arr_tracked") or "*arr")}</td>'
                f'<td>{_render_parts(copy)}</td>'
                "</tr>"
            )
    if not rows:
        # "safe" is only honest when nothing is unconfirmed: an *arr outage, or a
        # TV copy whose filename didn't match, leaves reclaim candidates `unknown`,
        # which must never be presented as safe (mirrors the CLI's caveat).
        if unknown_count:
            return header + (
                f'<div class="empty">No reclaimable copy is *arr-tracked, but '
                f"{unknown_count} could not be confirmed (<code>unknown</code>) "
                "&mdash; verify those before deleting.</div>"
            )
        return header + (
            '<div class="empty">No reclaimable copy is *arr-tracked &mdash; the safe '
            "copies above are not managed by Radarr/Sonarr.</div>"
        )
    return (
        header
        + "<p class=\"sub\">Delete these via Radarr/Sonarr (or unmonitor first) or they "
        "re-download.</p>"
        "<table><thead><tr><th>Kind</th><th>Title</th><th>Tracked by</th>"
        "<th>File(s)</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
