"""Report-regeneration status page (#77) and its opt-in live-poll script (#90)."""

from __future__ import annotations

from typing import List, Optional

from ...web_rescan import RESCAN_ALREADY_RUNNING, RESCAN_STARTED, RESULT_FAILED, RESULT_SKIPPED, RescanStatus
from ..components import _esc, _js_literal, _utc_stamp
from ..layout import NavEntry, NavItems, _ACTION_FOOTER, _page

PATH = "/actions/rescan"
NAV = NavEntry(
    "Regeneration", PATH, lambda state: getattr(state.services, "rescan_service", None) is not None
)

#: How often (seconds) the no-JS rescan status page auto-refreshes while a regeneration
#: is running, so an operator sees it finish without clicking. Dropped once idle.
_RESCAN_POLL_SECONDS = 4

#: Consecutive failed polls the live-poll tolerates before it stops retrying and
#: navigates to the status page (#96). At :data:`_RESCAN_POLL_SECONDS` apart this is
#: ~1 min of solid failure — long enough to ride out a transient proxy blip, short
#: enough that an operator whose unlock session lapsed mid-scan (every poll then 403s,
#: :data:`Config.web_action_session_seconds` default 3600s) lands on the locked page
#: instead of a "Regenerating…" spinner that never resolves. A single valid ``running``
#: response resets the count, so only *sustained* failure ever trips it.
#:
#: A *hung* poll (#100) costs its abort deadline (:data:`_RESCAN_POLL_SECONDS`) on top of
#: the same backoff, so sustained hangs pace at ~2× that — ~2 min to the terminal
#: navigation rather than ~1. Bounded either way, which is the guarantee that matters;
#: shortening the deadline to hold a flat 60s would only make a merely-slow proxy look
#: hung, and skipping the backoff after an abort would hammer a server already failing.
_RESCAN_POLL_MAX_FAILURES = 15

#: The fixed, self-authored text the live-poll shows while it is failing but has not yet
#: exhausted :data:`_RESCAN_POLL_MAX_FAILURES` (#99), so a degrading poll reads as such
#: instead of an unchanging "Regenerating…". Deliberately a *constant*: the script assigns
#: it via ``textContent``, and no response body, status code, or error detail ever reaches
#: the DOM. Cleared on the next valid ``running`` poll.
_RESCAN_POLL_HINT = "still checking… (last attempt failed)"

#: The id of the empty inline element :func:`render_rescan_status_html` pre-renders to
#: carry :data:`_RESCAN_POLL_HINT`. Emitted only alongside the script (running + nonce),
#: so it is absent from terminal and non-enhanced pages that have nothing to fill it.
_RESCAN_POLL_HINT_ID = "rescan-poll-hint"


#: The opt-in JS live-poll (#90), admitted only under a matching ``script-src 'nonce-…'``
#: and a scoped ``connect-src 'self'``. Pure progressive enhancement over the no-JS
#: ``<meta http-equiv="refresh">`` fallback: while a run is in flight it silently GETs
#: ``/api/rescan`` (same-origin, carrying the unlock-session cookie) every
#: :data:`_RESCAN_POLL_SECONDS`; when the run leaves ``running`` it navigates to the
#: report (``/``) on success or back to the status page (which then shows the failed/
#: skipped result block) — so the operator lands on fresh data without a manual reload
#: and without the full-page meta-refresh.
#:
#: Failure handling (#96): a non-2xx response, a null/rejected JSON body, or a network
#: error is a *failure*; :data:`_RESCAN_POLL_MAX_FAILURES` of them in a row navigates to
#: ``/actions/rescan`` (which the server renders as the locked or terminal page) rather
#: than retrying forever. Any valid ``running`` response resets the failure count, so a
#: transient blip still just retries — only a persistent failure (e.g. a lapsed unlock
#: session mid-scan) trips the terminal navigation. Read-only: it only ever GETs the
#: status API, never triggers a scan or submits anything. Kept tiny and self-contained.
#:
#: Hung requests (#100): a fetch that opens a connection but never settles would otherwise
#: neither resolve nor reject — scheduling no next poll and counting toward no budget, so
#: the poll stalls silently until the browser's own (often minutes-long) network timeout
#: and #96's terminal-state guarantee quietly lapses. Each poll therefore gets its own
#: ``AbortController`` armed for ``ms``; the abort rejects the fetch into the *same*
#: ``fail`` path as every other failure, so a hang counts exactly once and needs no second
#: counter. The deadline covers body settlement too (a response whose JSON never arrives is
#: just as hung), and every settle path clears the timer so a finished poll leaves nothing
#: pending. ``window.AbortController`` is feature-detected rather than assumed: a browser
#: with ``fetch`` but no ``AbortController`` (Safari 10.1–12.0, Chrome 42–65) would throw
#: on construction, killing the poll chain outright and stranding the meta-refresh inside
#: ``<noscript>`` — the exact forever-spinner #96 exists to prevent. There it simply polls
#: unbounded, as it did before #100.
#:
#: Degrade hint (#99): while failing but still under budget the poll writes the fixed
#: :data:`_RESCAN_POLL_HINT` into the pre-rendered hint element via ``textContent``, so a
#: struggling poll is visible before it navigates away; a valid ``running`` poll clears it.
_RESCAN_POLL_SCRIPT = (
    "(function(){"
    "var ms=" + str(_RESCAN_POLL_SECONDS * 1000) + ";"
    "var max=" + str(_RESCAN_POLL_MAX_FAILURES) + ";"
    "var fails=0;"
    "var hint=function(m){"
    "var e=document.getElementById(" + _js_literal(_RESCAN_POLL_HINT_ID) + ");"
    "if(e){e.textContent=m;}};"
    "var fail=function(){"
    "if(++fails>=max){window.location.assign('/actions/rescan');return;}"
    "hint(" + _js_literal(_RESCAN_POLL_HINT) + ");"
    "setTimeout(poll,ms);};"
    "var poll=function(){"
    "var c=window.AbortController?new AbortController():null;"
    "var o={credentials:'same-origin'};"
    "var t=0;"
    "if(c){o.signal=c.signal;t=setTimeout(function(){c.abort();},ms);}"
    "var stop=function(){if(t){clearTimeout(t);t=0;}};"
    "fetch('/api/rescan',o).then(function(r){"
    "return r.ok?r.json():null;}).then(function(s){"
    "stop();"
    "if(!s){fail();return;}"
    "if(s.running){fails=0;hint('');setTimeout(poll,ms);return;}"
    "window.location.assign(s.last_status==='succeeded'?'/':'/actions/rescan');"
    "}).catch(function(){stop();fail();});};"
    "setTimeout(poll,ms);"
    "})();"
)


def render_rescan_unavailable_html(*, nav: Optional[NavItems] = None) -> str:
    """The page shown when a rescan is requested but no rescan service is attached —
    actions are on but ``PLEX_URL``/``PLEX_TOKEN`` are not configured, so this process
    cannot fan out to Plex to regenerate the report."""

    body = (
        "<h1>Report regeneration unavailable</h1>"
        '<div class="warn">This server cannot regenerate the duplicate report: '
        "set <code>PLEX_URL</code> and <code>PLEX_TOKEN</code> so it can query Plex.</div>"
        '<p class="sub"><a href="/">&larr; Back to the report</a></p>'
    )
    return _page(
        "Report regeneration unavailable", body, footer_note=_ACTION_FOOTER, nav=nav, active=PATH
    )


def render_rescan_status_html(
    status: RescanStatus,
    *,
    triggered: Optional[str] = None,
    script_nonce: Optional[str] = None,
    nav: Optional[NavItems] = None,
) -> str:
    """The rescan status page (#77): a pure in-memory view of the regeneration state.

    While a run is in flight the page carries a ``<meta http-equiv="refresh">`` so a
    no-JS browser polls itself until the scan finishes (no script, no fetch — the strict
    CSP is untouched). ``triggered`` is the just-submitted :meth:`ReportRescanService.trigger`
    outcome (``started``/``already-running``) when this page is the POST response, so the
    operator sees whether their click launched a run or joined one already going.

    ``script_nonce`` (#90): supplied only when the opt-in ``WEB_ACTION_INLINE_SCRIPT``
    enhancement is on *and* a run is in flight. It admits the single :data:`_RESCAN_POLL_SCRIPT`
    live-poll under a matching ``script-src 'nonce-…'`` (with a scoped ``connect-src 'self'``
    on the same response) and wraps the meta-refresh in ``<noscript>`` so a JS browser
    updates via ``fetch`` instead of a full-page reload while a scripts-off browser still
    polls. It also gates the empty :data:`_RESCAN_POLL_HINT_ID` span the poll fills while
    degrading (#99) — the span rides the same condition as the script that writes it, so a
    terminal or non-enhanced page never carries an element nothing can fill. Purely additive:
    with the enhancement off (``None``) the plain no-JS meta-refresh is the sole updater,
    exactly as before."""

    running = status.running
    head_extra = ""
    if running:
        meta = f'<meta http-equiv="refresh" content="{_RESCAN_POLL_SECONDS}; url=/actions/rescan">'
        # Under the JS enhancement, gate the meta-refresh behind <noscript>: a JS-enabled
        # browser never full-page-reloads (the poll script drives updates), while a
        # scripts-off browser still applies the meta and polls. Without the enhancement the
        # meta is emitted bare, unchanged from #77.
        head_extra = f"<noscript>{meta}</noscript>" if script_nonce else meta
    parts: List[str] = ["<h1>Report regeneration</h1>"]
    if triggered == RESCAN_STARTED:
        parts.append('<div class="ok">Started a report regeneration.</div>')
    elif triggered == RESCAN_ALREADY_RUNNING:
        parts.append('<div class="warn">A report regeneration was already in progress.</div>')

    if running:
        # #99: an empty hint span, pre-rendered only where something can fill it (the
        # live-poll enhancement). Inline, so while empty it costs no layout space and the
        # paragraph reads exactly as it did before; a degrading poll appends the fixed
        # _RESCAN_POLL_HINT to this same sentence via textContent.
        hint = f' <span id="{_esc(_RESCAN_POLL_HINT_ID)}"></span>' if script_nonce else ""
        parts.append(
            '<p class="sub">Regenerating the duplicate report&hellip; this fans out to '
            "Plex and can take a minute or two. This page refreshes itself; leave it open "
            f"or come back to the report shortly.{hint}</p>"
        )
    else:
        parts.append(_rescan_result_block(status))
    parts.append('<p class="nav"><a href="/">&larr; Back to the report</a></p>')
    if running and script_nonce:
        parts.append(f'<script nonce="{_esc(script_nonce)}">{_RESCAN_POLL_SCRIPT}</script>')
    return _page(
        "Report regeneration",
        "".join(parts),
        footer_note=_ACTION_FOOTER,
        head_extra=head_extra,
        nav=nav,
        active=PATH,
    )


def _rescan_result_block(status: RescanStatus) -> str:
    """The outcome block for a *finished* (or not-yet-run) regeneration."""

    if status.last_status is None:
        return '<p class="sub">No report regeneration has run yet in this session.</p>'
    css = {RESULT_FAILED: "err", RESULT_SKIPPED: "warn"}.get(status.last_status, "ok")
    when = f" ({_utc_stamp(status.finished_at)})" if status.finished_at else ""
    return (
        f'<div class="{css}">Last regeneration: {_esc(status.last_status)}{_esc(when)}<br>'
        f"{_esc(status.last_message)}</div>"
    )

