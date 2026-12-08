"""HTTP server: the route table, auth gates, CSP headers, and the reclaim/rescan POSTs.

Adding a GET page is a page module (renderer + ``NAV`` entry) plus one entry in
:data:`_GET_ROUTES`; giving that route a ``nav`` puts the page in the sidebar.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from dataclasses import dataclass
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlparse

from .. import logbuffer
from ..config import Config
from ..state import CleanupStateReader, ExtractionLedgerReader, WebActionHistoryReader
from ..web_actions import ReclaimService, ReclaimTarget
from ..web_rescan import RESCAN_STARTED, ReportRescanService, RescanStatus
from .components import _as_int
from .layout import (
    NavEntry,
    NavItems,
    NavState,
    _ACTION_FOOTER,
    _READONLY_FOOTER,
    _page,
    visible_nav,
)
from .operations import OperationsViewer, RunReportReader
from .pages import actions as actions_page
from .pages import cleanup as cleanup_page
from .pages import duplicates as duplicates_page
from .pages import extraction as extraction_page
from .pages import logs as logs_page
from .pages import rescan as rescan_page
from .pages.duplicates import (
    render_reclaim_confirm_html,
    render_reclaim_notice_html,
    render_reclaim_result_html,
)
from .pages.rescan import render_rescan_status_html, render_rescan_unavailable_html
from .pages.unlock import _unlock_next, render_history_locked_html, render_report_locked_html
from .security import (
    _csp,
    _effective_allowed_hosts,
    _host_allowed,
    _is_loopback_bind,
    _normalized_allowed_origins,
    _request_origin_ok,
)
from .viewer import ActionHistoryProvider, DuplicateReportViewer, ReportProvider, file_report_provider

LOGGER = logging.getLogger(__name__)


#: Cap on a reclaim request body — a duplicate report has at most a few thousand
#: groups, so a legitimate selection is small; anything larger is refused unread.
_MAX_ACTION_BODY_BYTES = 256 * 1024


#: Rows the ``/actions`` history endpoint requests per load (the reader caps this).
_ACTION_HISTORY_LIMIT = 200

#: Name of the browser unlock-session cookie (#68). Set on a successful preview,
#: carried (``SameSite=Strict``, ``HttpOnly``) on the confirm POST so the operator
#: does not re-paste ``WEB_ACTION_TOKEN`` per submit. The value is an HMAC minted by
#: :meth:`ReclaimService.mint_session` — it holds no secret and is validated only by
#: the service, so this module shuttles the opaque string and never inspects it.
_SESSION_COOKIE = "ucc_session"

_HTML = "text/html; charset=utf-8"
_JSON = "application/json; charset=utf-8"

#: Route auth gates: the opt-in report (#85) and history (#82) credential checks.
_GATE_REPORT = "report"
_GATE_HISTORY = "history"
#: The logs views: the report gate and the history gate both apply, since the log holds
#: reclaim and staging-sweep records the history gate protects on /actions.
_GATE_LOGS = "logs"



# --------------------------------------------------------------------------- #
# Request parsing (report-selection only; no trusted attributes of the delete) #
# --------------------------------------------------------------------------- #

def _parse_targets_json(raw: object) -> List[ReclaimTarget]:
    """Parse the JSON ``targets`` array into :class:`ReclaimTarget`s leniently — a
    malformed id becomes an invalid target the action layer refuses, never a parse
    error that drops the whole (possibly valid) batch."""

    if not isinstance(raw, list):
        return []
    targets: List[ReclaimTarget] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        targets.append(ReclaimTarget(str(item.get("rating_key") or ""), _as_int(item.get("part_id"))))
    return targets


def _parse_form_reclaim(raw: bytes) -> tuple:
    """Parse a form-encoded reclaim body into ``(token, report_generated_at, targets,
    session)``. Each ``target`` field is ``rating_key:part_id`` (split on the last
    ``:`` so a rating_key containing a colon still parses). ``session`` is the #79
    hidden confirm-form credential (a minted unlock token, never the raw secret) — the
    cookie-less fallback that authorizes the confirm when the browser drops cookies;
    it is a *distinct* field from ``token`` (the raw shared secret) so the two are
    never conflated."""

    token: Optional[str] = None
    generated_at: Optional[str] = None
    session: Optional[str] = None
    targets: List[ReclaimTarget] = []
    for key, value in parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True):
        if key == "token":
            token = value
        elif key == "report_generated_at":
            generated_at = value
        elif key == "session":
            session = value
        elif key == "target":
            rating_key, sep, part_id = value.rpartition(":")
            if sep:
                targets.append(ReclaimTarget(rating_key, _as_int(part_id)))
    return token, generated_at, targets, session


# --------------------------------------------------------------------------- #
# HTTP server                                                                  #
# --------------------------------------------------------------------------- #

class _Handler(BaseHTTPRequestHandler):
    """Explicit-route handler: only ``GET``/``HEAD`` of a known path is served.

    Left at the default HTTP/1.0 (no keep-alive) on purpose: every response then
    closes the connection, so a refused verb's body or a HEAD's absent body can
    never desync a persistent connection. ``timeout`` drops a slow/idle client so
    a single connection cannot pin a worker thread indefinitely, and
    ``sys_version = ""`` keeps the interpreter version out of the ``Server``
    header.
    """

    server_version = "unraid-cache-cleaner-web"
    sys_version = ""
    timeout = 15

    @property
    def _viewer(self) -> DuplicateReportViewer:
        return self.server.viewer  # type: ignore[attr-defined]

    @property
    def _reclaim(self) -> Optional[ReclaimService]:
        return getattr(self.server, "reclaim_service", None)

    @property
    def _rescan(self) -> Optional[ReportRescanService]:
        return getattr(self.server, "rescan_service", None)

    @property
    def _operations(self) -> OperationsViewer:
        # A server built without operations still answers those routes, as unavailable.
        return getattr(self.server, "operations", None) or _NO_OPERATIONS

    @property
    def _actions_enabled(self) -> bool:
        service = self._reclaim
        return bool(service is not None and service.enabled)

    @property
    def _allowed_origins(self) -> Sequence[str]:
        return getattr(self.server, "web_allowed_origins", ())  # type: ignore[attr-defined]

    @property
    def _require_browser_origin(self) -> bool:
        return bool(getattr(self.server, "require_browser_origin", False))  # type: ignore[attr-defined]

    @property
    def _allowed_hosts(self) -> Sequence[str]:
        return getattr(self.server, "web_allowed_hosts", ())  # type: ignore[attr-defined]

    @property
    def _history_auth_required(self) -> bool:
        return bool(getattr(self.server, "web_action_history_auth", False))  # type: ignore[attr-defined]

    @property
    def _report_auth_required(self) -> bool:
        return bool(getattr(self.server, "web_action_report_auth", False))  # type: ignore[attr-defined]

    @property
    def _inline_script_enabled(self) -> bool:
        # The enhancement script only exists alongside the reclaim form, so it is off
        # unless actions are enabled — no nonce is ever emitted for the read-only viewer.
        return (
            bool(getattr(self.server, "web_action_inline_script", False))  # type: ignore[attr-defined]
            and self._actions_enabled
        )

    def _host_gate(self, *, body: bool = True) -> bool:
        """Apply the DNS-rebinding Host policy (#67) *before* any routing, provider, or
        reclaim service runs. A duplicate ``Host`` (RFC-forbidden, never sent by a real
        browser) or a disallowed one is refused ``403``. Returns ``True`` when the
        request may proceed."""

        hosts = self.headers.get_all("Host") or []
        ok = len(hosts) <= 1 and _host_allowed(
            hosts[0] if hosts else None, self._allowed_hosts
        )
        if ok:
            return True
        # DEBUG, not WARNING: a rejected Host is an expected, per-request event once the
        # defense is deployed (a scanner or rebind attempt), so a warning per request
        # would flood the log and amplify a scan — matching the silent origin-refusal
        # precedent. The 403 page itself tells a locked-out operator to set
        # WEB_ALLOWED_HOSTS, so no diagnosis breadcrumb is lost.
        LOGGER.debug(
            "web: refusing request with unrecognized Host %r; add it to "
            "WEB_ALLOWED_HOSTS if you reach the UI through a hostname/proxy",
            hosts,
        )
        self._reject_host(body=body)
        return False

    def _reject_host(self, *, body: bool) -> None:
        footer = _ACTION_FOOTER if self._actions_enabled else _READONLY_FOOTER
        page = _page(
            "Forbidden",
            "<h1>403</h1><p>This host is not recognized. If you reach this UI through "
            "a hostname or reverse proxy, add it to <code>WEB_ALLOWED_HOSTS</code>.</p>",
            footer_note=footer,
            # A refused Host gets the brand only: no page list for an unrecognized client.
            nav=(),
        )
        data = page.encode("utf-8", errors="backslashreplace")
        self.send_response(HTTPStatus.FORBIDDEN)
        self._common_headers(len(data), "text/html; charset=utf-8")
        self.end_headers()
        if body:
            self.wfile.write(data)

    def _reclaim_credential_ok(self) -> bool:
        """Whether this request presents a valid reclaim credential — the shared
        ``WEB_ACTION_TOKEN`` (as an ``X-Action-Token`` header, the JSON/scripted path)
        or a valid unlock session (the ``ucc_session`` cookie a browser earns via the
        token→preview or ``/actions/unlock`` flow). The single primitive behind both
        opt-in read gates (#82 history, #85 report) so they never drift. Fail-closed:
        with no reclaim service attached (actions disabled) or no token configured,
        :meth:`ReclaimService.authorized` returns ``False`` for every request, so a
        gated view is *denied*, never silently reopened."""

        service = self._reclaim
        if service is None or not service.enabled:
            # Actions disabled → the reclaim endpoints are 405 and no unlock session can
            # be minted, so there is no credential to present. Deny rather than authorize
            # against a token that a browser could never turn into a session cookie.
            return False
        return service.authorized(
            token=self.headers.get("X-Action-Token"),
            session=self._read_session_cookie(),
        )

    def _history_view_authorized(self) -> bool:
        """Whether the read-only action-history views may be served (#82). Off by
        default, so ``True`` and the history stays LAN-readable; when the gate is on the
        request must present a valid reclaim credential. ``build_server`` warns at
        startup if the gate is on but no credential can ever be presented. Evaluated
        before the viewer touches the state DB, so an unauthorized request never reads
        the audit history."""

        return not self._history_auth_required or self._reclaim_credential_ok()

    def _report_view_authorized(self) -> bool:
        """Whether the report read surface (``/`` + ``/index.html`` + ``/api/report``)
        may be served (#85). Off by default (``True``, LAN-readable as before);
        independent of the history gate. When on, the request must present a valid
        reclaim credential — evaluated before the viewer reads the report provider, so
        an unauthorized request never triggers a report read."""

        return not self._report_auth_required or self._reclaim_credential_ok()

    def _can_unlock(self) -> bool:
        """Whether the no-JS unlock form can actually mint a session — a reclaim service
        is attached, actions are enabled, and a ``WEB_ACTION_TOKEN`` is configured. When
        ``False`` the locked page shows an honest "unlocking unavailable" state rather
        than a form that could never succeed."""

        service = self._reclaim
        return bool(service is not None and service.enabled and service.can_authenticate)

    def _history_auth_denied(self, path: str) -> tuple:
        """The ``403`` for a gated history request that failed auth — JSON for the API
        route, an HTML unlock page (with the no-JS token form) for the browser route."""

        if path.startswith("/api/"):
            what = "action history" if path == "/api/actions" else "this view"
            body = json.dumps({"message": f"{what} requires authentication"}, sort_keys=True).encode("utf-8", errors="backslashreplace")
            return HTTPStatus.FORBIDDEN, "application/json; charset=utf-8", body
        page = render_history_locked_html(
            can_unlock=self._can_unlock(), nav=self._nav(), active=_page_path(path)
        )
        return HTTPStatus.FORBIDDEN, "text/html; charset=utf-8", page.encode("utf-8", errors="backslashreplace")

    def _report_auth_denied(self, path: str) -> tuple:
        """The ``403`` for a request behind the report gate that failed auth (#85) —
        JSON for any ``/api/`` route, otherwise an HTML unlock page (the no-JS token
        entry point) that returns to the requested page once unlocked."""

        if path.startswith("/api/"):
            what = "report" if path == "/api/report" else "this view"
            body = json.dumps({"message": f"{what} requires authentication"}, sort_keys=True).encode("utf-8", errors="backslashreplace")
            return HTTPStatus.FORBIDDEN, "application/json; charset=utf-8", body
        active = _page_path(path)
        page = render_report_locked_html(
            can_unlock=self._can_unlock(), nav=self._nav(), active=active, next_path=active or "/"
        )
        return HTTPStatus.FORBIDDEN, "text/html; charset=utf-8", page.encode("utf-8", errors="backslashreplace")

    def _nav(self) -> NavItems:
        """The navigation visible on this server, filtered by each entry's predicate.
        Visibility only: routing and auth never consult it. A predicate that raises
        yields the brand-only shell, so navigation can never cost a response — in
        particular the result page of a reclaim that already deleted files."""

        try:
            return visible_nav(NAV_ENTRIES, NavState(self.server, report_authorized=self._report_view_authorized()))
        except Exception:  # noqa: BLE001
            LOGGER.warning("web: a navigation predicate failed; rendering without nav", exc_info=True)
            return ()

    def _resolve(self, path: str) -> tuple:
        """Return ``(status, content_type, body_bytes)`` for a GET/HEAD route.

        A route's auth gate runs before its handler, so no provider or SQLite read
        happens for an unauthorized request; GET and HEAD share this choke point, so a
        HEAD can never leak a 200 the GET would 403. A last-resort guard turns any
        renderer exception into a clean 500 instead of a dropped connection.
        """

        try:
            route = _GET_ROUTE_INDEX.get(path)
            if route is None:
                return HTTPStatus.NOT_FOUND, _HTML, self._viewer.render_not_found(nav=self._nav()).encode("utf-8", errors="backslashreplace")
            if route.gate == _GATE_HISTORY and not self._history_view_authorized():
                return self._history_auth_denied(path)
            if route.gate == _GATE_LOGS and not self._history_view_authorized():
                # The generic unlock page, which returns to /logs once unlocked.
                return self._report_auth_denied(path)
            if route.gate in (_GATE_REPORT, _GATE_LOGS) and not self._report_view_authorized():
                return self._report_auth_denied(path)
            self._csp_form_self = route.form_self
            return route.handle(self, path)
        except Exception:  # noqa: BLE001 — never drop the connection with no reply
            LOGGER.exception("web handler failed for %s", path)
            # The error page carries no script: drop any nonce/connect-src a handler set
            # before it failed, so the 500 never inherits the status page's CSP grant.
            self._csp_nonce = None
            self._csp_connect_self = False
            self._csp_form_self = False
            return (
                HTTPStatus.INTERNAL_SERVER_ERROR,
                _HTML,
                _page(
                    "Error", "<h1>500</h1><p>The report could not be rendered.</p>", nav=self._nav()
                ).encode("utf-8", errors="backslashreplace"),
            )

    def _resolve_rescan_status(self, path: str) -> tuple:
        """Serve the rescan status (#77) for a GET of ``/actions/rescan`` (HTML) or
        ``/api/rescan`` (JSON). A pure in-memory read: never touches Plex. Absent when no
        rescan service is attached; otherwise gated behind the reclaim credential."""

        rescan = self._rescan
        if rescan is None:
            if path == "/api/rescan":
                body = json.dumps(
                    {"message": "report regeneration is not available"}, sort_keys=True
                ).encode("utf-8", errors="backslashreplace")
                return HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", body
            return (
                HTTPStatus.NOT_FOUND,
                "text/html; charset=utf-8",
                self._viewer.render_not_found(nav=self._nav()).encode("utf-8", errors="backslashreplace"),
            )
        if not self._reclaim_credential_ok():
            if path == "/api/rescan":
                body = json.dumps(
                    {"message": "report regeneration requires authentication"}, sort_keys=True
                ).encode("utf-8", errors="backslashreplace")
                return HTTPStatus.FORBIDDEN, "application/json; charset=utf-8", body
            page = render_report_locked_html(
                can_unlock=self._can_unlock(),
                nav=self._nav(),
                active=rescan_page.PATH,
                next_path=rescan_page.PATH,
            )
            return HTTPStatus.FORBIDDEN, "text/html; charset=utf-8", page.encode("utf-8", errors="backslashreplace")
        status = rescan.status()
        if path == "/api/rescan":
            body = json.dumps(status.as_dict(), sort_keys=True).encode("utf-8", errors="backslashreplace")
            return HTTPStatus.OK, "application/json; charset=utf-8", body
        nonce = self._rescan_script_nonce(status)
        return (
            HTTPStatus.OK,
            "text/html; charset=utf-8",
            render_rescan_status_html(status, script_nonce=nonce, nav=self._nav()).encode("utf-8", errors="backslashreplace"),
        )

    #: The per-response CSP script nonce (#80). Defaults to ``None`` (scripts fully
    #: blocked); a GET/HEAD sets a fresh random value only when the inline-script
    #: enhancement is enabled, so the report page's ``<script>`` and the ``script-src``
    #: header always carry the same nonce and every other response stays script-free.
    _csp_nonce: Optional[str] = None

    #: Whether this response's CSP adds ``connect-src 'self'`` (#90). Off for every
    #: response except an in-flight rescan status page carrying the live-poll script, so
    #: the fetch relaxation never leaks onto the report page or any other route.
    _csp_connect_self: bool = False

    #: Whether this response's CSP allows ``form-action 'self'`` although actions are
    #: off: copied from the served route's ``Route.form_self``.
    _csp_form_self: bool = False

    #: The request's query string, for the GET routes that read one (``/logs``).
    _query: str = ""

    def _begin_request(self) -> None:
        """Reset per-request response state. A ``ThreadingHTTPServer`` reuses a handler
        instance across keep-alive requests on one connection, so a stale nonce (or the
        connect-src relaxation) from a prior GET must never linger onto a later response."""

        self._csp_nonce = (
            secrets.token_urlsafe(16) if self._inline_script_enabled else None
        )
        self._csp_connect_self = False
        self._csp_form_self = False
        # Read here so a GET route can use it, but never allowed to fail: a malformed target
        # must still reach the Host gate and the path handling exactly as before.
        try:
            self._query = urlparse(self.path).query
        except ValueError:
            self._query = ""

    def _rescan_script_nonce(self, status: RescanStatus) -> Optional[str]:
        """Wire the opt-in JS live-poll (#90) into a rescan status response.

        Returns the nonce to hand :func:`render_rescan_status_html` — non-``None`` only
        when the ``WEB_ACTION_INLINE_SCRIPT`` enhancement is on *and* a run is in flight,
        the sole case where the poll script is emitted. As a side effect it pins the
        per-response nonce (reusing the one ``_begin_request`` minted on a GET, or minting
        one on the POST path where nonces are cleared) and flips on ``connect-src 'self'``
        so the script may ``fetch('/api/rescan')``. Returns ``None`` otherwise, leaving the
        strict no-script/no-connect CSP and the no-JS meta-refresh as the only updater."""

        if not (self._inline_script_enabled and status.running):
            return None
        nonce = self._csp_nonce or secrets.token_urlsafe(16)
        self._csp_nonce = nonce
        self._csp_connect_self = True
        return nonce

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler dispatch name)
        self._begin_request()
        if not self._host_gate():
            return
        status, content_type, body = self._resolve(urlparse(self.path).path)
        self._respond(status, content_type, len(body))
        self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        # Same headers as the equivalent GET, but no body (RFC 9110) — so a health
        # check or proxy can probe any GET route with a cheap HEAD.
        self._begin_request()
        if not self._host_gate(body=False):
            return
        status, content_type, body = self._resolve(urlparse(self.path).path)
        self._respond(status, content_type, len(body))

    def do_POST(self) -> None:  # noqa: N802
        """Dispatch the reclaim endpoints when an action service is attached and
        actions are enabled; otherwise every POST is ``405`` (Phase 1 behavior).

        Routing on ``_actions_enabled`` (not merely on the service's presence)
        means a server built with actions disabled stays a read-only viewer whose
        every mutating verb is refused, exactly like the plain viewer."""

        # POST responses (confirm/result/unlock/notice pages) never carry the inline
        # enhancement script, so they stay script-free — clear any nonce/connect-src a
        # keep-alive GET on this reused handler instance may have left set. The rescan
        # POST re-mints its own nonce (via ``_rescan_script_nonce``) when it enhances.
        self._csp_nonce = None
        self._csp_connect_self = False
        self._csp_form_self = False
        if not self._host_gate():
            return
        service = self._reclaim
        if service is None or not service.enabled:
            self._method_not_allowed()
            return
        path = urlparse(self.path).path
        if path == "/api/reclaim":
            self._handle_reclaim_json(service)
        elif path == "/actions/preview":
            self._handle_reclaim_preview(service)
        elif path == "/actions/reclaim":
            self._handle_reclaim_form(service)
        elif path == "/actions/unlock":
            self._handle_unlock(service)
        elif path == "/api/rescan":
            self._handle_rescan_json(service)
        elif path == "/actions/rescan":
            self._handle_rescan_form(service)
        else:
            self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        # Also the direct handler for PUT/DELETE/PATCH/OPTIONS, so gate the Host here
        # too (#67) — an unknown-Host request to any verb is refused before a 405. A
        # request routed here from do_POST already passed the gate; the re-check is a
        # cheap no-op that writes nothing when the Host is fine.
        #
        # Clear any nonce/connect-src a prior keep-alive GET on this reused handler set, so
        # a 405 (which carries no script) never echoes a stale per-response nonce or the
        # connect-src relaxation in its CSP.
        self._csp_nonce = None
        self._csp_connect_self = False
        self._csp_form_self = False
        if not self._host_gate():
            return
        # Accurate whether actions are on or off: the reclaim POST routes are
        # matched before this fires, so a request reaching here is a verb/route this
        # server does not serve (every GET route is GET/HEAD only).
        body = json.dumps(
            {"error": "method not allowed", "detail": "no such method for this route"}
        ).encode("utf-8", errors="backslashreplace")
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", "GET, HEAD")
        self._common_headers(len(body), "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    # PUT/PATCH/OPTIONS are never used; DELETE (as an HTTP verb) is not the reclaim
    # channel — reclaim is a POST — so every one of these stays a flat 405.
    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed

    # -- reclaim endpoints --------------------------------------------------- #

    def _handle_reclaim_json(self, service: ReclaimService) -> None:
        """``POST /api/reclaim``: a JSON ``{report_generated_at, targets:[{rating_key,
        part_id}], token?}`` body. The token may also arrive as an ``X-Action-Token``
        header. Returns the reclaim result as JSON with the service's status code."""

        if not self._origin_ok(browser_path=False):
            self._write_json(HTTPStatus.FORBIDDEN, {"message": "cross-origin request refused"})
            return
        raw = self._read_body()
        if raw is None:  # a 413/400 was already written
            return
        try:
            data = json.loads(raw or b"{}")
        except (json.JSONDecodeError, ValueError):
            self._write_json(HTTPStatus.BAD_REQUEST, {"message": "request body is not valid JSON"})
            return
        if not isinstance(data, dict):
            self._write_json(HTTPStatus.BAD_REQUEST, {"message": "request body must be a JSON object"})
            return
        token = self.headers.get("X-Action-Token") or data.get("token")
        response = service.reclaim(
            _parse_targets_json(data.get("targets")),
            token=token if isinstance(token, str) else None,
            report_generated_at=data.get("report_generated_at"),
        )
        self._write_json(response.status_code, response.as_dict())

    def _handle_reclaim_preview(self, service: ReclaimService) -> None:
        """``POST /actions/preview``: the confirmation step (#62). Validates the same
        origin/token/freshness envelope as a reclaim but forces dry-run, so it renders
        a would-delete/refused breakdown instead of deleting. On success it mints the
        unlock session cookie (#68) so the confirm submit need not re-paste the token."""

        if not self._origin_ok(browser_path=True):
            self._write_html(HTTPStatus.FORBIDDEN, self._cross_origin_page())
            return
        raw = self._read_body()
        if raw is None:
            return
        token, generated_at, targets, form_session = _parse_form_reclaim(raw)
        response = service.preview(
            targets,
            token=token,
            report_generated_at=generated_at,
            session=self._read_session_cookie() or form_session,
        )
        if response.status_code != HTTPStatus.OK:
            # A gate refusal (bad/missing token → 403) or a stale report (409): show
            # the service message, and never mint a session — the credential is granted
            # only to a request that actually authenticated.
            title = "Reclaim refused" if response.status_code == 403 else "Report changed"
            self._write_html(
                response.status_code,
                render_reclaim_notice_html(title, response.message, nav=self._nav()),
            )
            return
        # Authenticated + validated: refresh the unlock session so the confirm submit
        # (and later reclaims within the window) need not re-paste the token. Mint it
        # ONCE and carry it two ways so the confirm works with or without cookies (#79):
        # the ``HttpOnly``/``SameSite=Strict`` cookie AND a hidden ``session`` field on
        # the confirm form (the cookie-less fallback). The page reflects the *configured*
        # reclaim mode (``service.dry_run``) — what the confirm will actually do — not the
        # preview's always-forced dry-run flag.
        session_value = service.mint_session()
        self._write_html(
            HTTPStatus.OK,
            render_reclaim_confirm_html(
                response,
                generated_at,
                dry_run=service.dry_run,
                session_token=session_value,
                nav=self._nav(),
            ),
            set_cookie=self._cookie_header_for(session_value, service.session_max_age),
        )

    def _handle_reclaim_form(self, service: ReclaimService) -> None:
        """``POST /actions/reclaim``: the destructive confirm submit (no-JS browser
        form). Form-encoded ``report_generated_at`` + repeated ``target=rating_key:part_id``;
        authorization is the unlock session cookie (#68), the #79 hidden ``session`` field
        (the cookie-less fallback), or, for backward compatibility, a raw ``token`` field.
        Renders an HTML result page and refreshes the session."""

        if not self._origin_ok(browser_path=True):
            self._write_html(HTTPStatus.FORBIDDEN, self._cross_origin_page())
            return
        raw = self._read_body()
        if raw is None:
            return
        token, generated_at, targets, form_session = _parse_form_reclaim(raw)
        response = service.reclaim(
            targets,
            token=token,
            report_generated_at=generated_at,
            # Prefer the cookie; fall back to the hidden field when the browser dropped
            # it (#79). Both are the same HMAC-signed value, validated identically — the
            # form field is no weaker than the cookie and only obtainable from an
            # already-authenticated preview, and the confirm re-validates every target
            # server-side regardless, so it authorizes *being unlocked*, not a plan.
            session=self._read_session_cookie() or form_session,
        )
        # Refresh the unlock session on a successful, authenticated reclaim so a
        # follow-up reclaim in the same window stays paste-free; a gate refusal
        # (403/409) grants nothing.
        set_cookie = (
            self._session_cookie_header(service)
            if response.status_code == HTTPStatus.OK
            else None
        )
        self._write_html(
            response.status_code,
            render_reclaim_result_html(response, nav=self._nav()),
            set_cookie=set_cookie,
        )

    def _handle_unlock(self, service: ReclaimService) -> None:
        """``POST /actions/unlock``: the no-JS unlock entry point (#85). Validates a bare
        ``WEB_ACTION_TOKEN`` under the same browser envelope as a reclaim (the Host gate
        already ran; here the Origin/Referer check and the body-size cap), and on success
        mints the ``ucc_session`` cookie and ``303``-redirects to the allow-listed ``next``
        target so an operator can unlock even when ``/`` — the page they normally unlock
        through — is itself gated. It NEVER reads the report provider: it authorizes *being
        unlocked*, nothing else. A bad/missing token re-renders the locked page with an
        error and mints nothing; the token is never echoed into the response."""

        if not self._origin_ok(browser_path=True):
            self._write_html(HTTPStatus.FORBIDDEN, self._cross_origin_page())
            return
        raw = self._read_body()
        if raw is None:  # a 413/400 was already written
            return
        fields = dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))
        next_path = _unlock_next(fields.get("next"))
        # A token authenticates; an already-valid session cookie also re-affirms the unlock.
        if service.authorized(token=fields.get("token"), session=self._read_session_cookie()):
            self._redirect(next_path, set_cookie=self._session_cookie_header(service))
            return
        # Re-render with the same can_unlock verdict the GET path uses, so a token-less
        # deployment (report auth on, actions on, no WEB_ACTION_TOKEN) keeps showing the
        # honest "unlocking unavailable" state instead of a form that can never succeed.
        can_unlock = self._can_unlock()
        locked = (
            render_history_locked_html(
                can_unlock=can_unlock, error=True, nav=self._nav(), active=actions_page.PATH
            )
            if next_path == "/actions"
            else render_report_locked_html(
                can_unlock=can_unlock,
                error=True,
                nav=self._nav(),
                active=next_path,
                next_path=next_path,
            )
        )
        self._write_html(HTTPStatus.FORBIDDEN, locked)

    def _handle_rescan_json(self, service: ReclaimService) -> None:
        """``POST /api/rescan``: trigger a report regeneration (JSON/scripted path).

        Token via ``X-Action-Token`` header or a ``{"token": …}`` body. Returns ``202``
        with the rescan status when a run was started, ``409`` when one is already in
        flight, ``403`` for a bad token or cross-origin request, and ``503`` when this
        server has no rescan service (Plex not configured). Never blocks on the scan."""

        rescan = self._rescan
        if rescan is None:
            self._write_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"message": "report regeneration is not available (PLEX_URL/PLEX_TOKEN not set)"},
            )
            return
        if not self._origin_ok(browser_path=False):
            self._write_json(HTTPStatus.FORBIDDEN, {"message": "cross-origin request refused"})
            return
        raw = self._read_body()
        if raw is None:  # a 413/400 was already written
            return
        try:
            data = json.loads(raw or b"{}")
        except (json.JSONDecodeError, ValueError):
            self._write_json(HTTPStatus.BAD_REQUEST, {"message": "request body is not valid JSON"})
            return
        if not isinstance(data, dict):
            self._write_json(HTTPStatus.BAD_REQUEST, {"message": "request body must be a JSON object"})
            return
        token = self.headers.get("X-Action-Token") or data.get("token")
        if not service.authorized(
            token=token if isinstance(token, str) else None,
            session=self._read_session_cookie(),
        ):
            self._write_json(HTTPStatus.FORBIDDEN, {"message": "invalid or missing action token"})
            return
        outcome = rescan.trigger()
        code = HTTPStatus.ACCEPTED if outcome == RESCAN_STARTED else HTTPStatus.CONFLICT
        payload = {"status": outcome}
        payload.update(rescan.status().as_dict())
        self._write_json(code, payload)

    def _handle_rescan_form(self, service: ReclaimService) -> None:
        """``POST /actions/rescan``: trigger a regeneration from the no-JS report-page
        button. Authorization is the unlock session cookie, the hidden/typed ``session``
        or ``token`` field; the same browser envelope (Host already gated, plus the Origin
        check + body-size cap) as a reclaim. Renders the status page (``202`` started /
        ``409`` already-running) and refreshes the unlock session."""

        rescan = self._rescan
        if rescan is None:
            self._write_html(HTTPStatus.SERVICE_UNAVAILABLE, render_rescan_unavailable_html(nav=self._nav()))
            return
        if not self._origin_ok(browser_path=True):
            self._write_html(HTTPStatus.FORBIDDEN, self._cross_origin_page())
            return
        raw = self._read_body()
        if raw is None:
            return
        fields = dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))
        session = self._read_session_cookie() or fields.get("session")
        if not service.authorized(token=fields.get("token"), session=session):
            self._write_html(
                HTTPStatus.FORBIDDEN,
                render_report_locked_html(
                    # The Regenerate button lives on the report, so unlocking returns
                    # there (next=/) to retry; the browser is at /actions/rescan, so that
                    # page stays marked current.
                    can_unlock=self._can_unlock(),
                    error=True,
                    nav=self._nav(),
                    active=rescan_page.PATH,
                ),
            )
            return
        outcome = rescan.trigger()
        code = HTTPStatus.ACCEPTED if outcome == RESCAN_STARTED else HTTPStatus.CONFLICT
        status = rescan.status()
        nonce = self._rescan_script_nonce(status)
        self._write_html(
            code,
            render_rescan_status_html(status, triggered=outcome, script_nonce=nonce, nav=self._nav()),
            set_cookie=self._session_cookie_header(service),
        )

    def _cross_origin_page(self) -> str:
        return _page(
            "Reclaim refused",
            '<h1>Cross-origin request refused</h1>'
            '<p class="sub">This reclaim form must be submitted from the report '
            "page on this same server. If you reach the UI through a reverse "
            "proxy, set <code>WEB_ALLOWED_ORIGINS</code> to its external origin.</p>"
            '<p class="sub"><a href="/">&larr; Back to the report</a></p>',
            footer_note=_ACTION_FOOTER,
            nav=self._nav(),
        )

    def _origin_ok(self, *, browser_path: bool) -> bool:
        """Apply the CSRF/origin policy (:func:`_request_origin_ok`) to this request,
        reading its ``Origin``/``Referer``/``Host`` headers. ``browser_path`` selects
        the stricter browser-form rule (Origin/Referer required on a non-loopback
        bind) over the token-only JSON-API rule."""

        return _request_origin_ok(
            origin=self.headers.get("Origin"),
            referer=self.headers.get("Referer"),
            host=self.headers.get("Host") or "",
            allowed_origins=self._allowed_origins,
            browser_path=browser_path,
            require_browser_origin=self._require_browser_origin,
        )

    def _read_body(self) -> Optional[bytes]:
        """Read the request body, enforcing the size cap. Returns ``None`` (after
        writing a 413/400) when the body is too large or the length is malformed."""

        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except (TypeError, ValueError):
            self._write_json(HTTPStatus.BAD_REQUEST, {"message": "invalid Content-Length"})
            return None
        if length < 0 or length > _MAX_ACTION_BODY_BYTES:
            # Drain the oversized body (bounded memory, discarded in chunks) BEFORE
            # replying, so the client reads a clean 413 rather than a connection
            # reset from a half-sent request; the socket timeout bounds a client
            # that keeps sending forever.
            self._drain(length)
            self._write_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"message": "request body too large"}
            )
            return None
        return self.rfile.read(length) if length else b""

    def _drain(self, length: int) -> None:
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _write_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8", errors="backslashreplace")
        self.send_response(status)
        self._common_headers(len(body), "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def _write_html(self, status: int, html: str, *, set_cookie: Optional[str] = None) -> None:
        body = html.encode("utf-8", errors="backslashreplace")
        self.send_response(status)
        self._common_headers(len(body), "text/html; charset=utf-8")
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str, *, set_cookie: Optional[str] = None) -> None:
        """A ``303 See Other`` (POST→redirect→GET) to a same-origin path, optionally
        setting the unlock cookie. Empty body; ``location`` is always one of our own
        allow-listed routes (see :func:`_unlock_next`), never a client-controlled URL, so
        this can never become an open redirect."""

        self.send_response(HTTPStatus.SEE_OTHER)
        self._common_headers(0, "text/plain; charset=utf-8")
        self.send_header("Location", location)
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()

    def _read_session_cookie(self) -> Optional[str]:
        """The unlock-session cookie value from the request, or ``None`` (no/blank/
        malformed ``Cookie`` header). Parsing never raises: a hostile cookie header is
        a missing session, refused by the service, not a crashed request thread."""

        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            jar = SimpleCookie()
            jar.load(raw)
        except Exception:  # noqa: BLE001 — a malformed cookie is simply "no session"
            return None
        morsel = jar.get(_SESSION_COOKIE)
        return morsel.value if morsel is not None else None

    def _session_cookie_header(self, service: ReclaimService) -> Optional[str]:
        """A ``Set-Cookie`` header carrying a freshly minted unlock session (#68), or
        ``None`` when the service cannot mint one (no token configured)."""

        return self._cookie_header_for(service.mint_session(), service.session_max_age)

    def _cookie_header_for(self, value: Optional[str], max_age: int) -> Optional[str]:
        """Build the unlock-session ``Set-Cookie`` for an already-minted ``value`` (so a
        caller can reuse one minted token for both the cookie and the #79 hidden field),
        or ``None`` when there is nothing to set. Always ``HttpOnly`` + ``SameSite=Strict``
        (so the browser never sends it cross-site, which is what defends the destructive
        confirm POST against CSRF on the loopback bind where the origin check is
        permissive); ``Secure`` is added only when the request arrived over HTTPS, so the
        default plain-HTTP LAN deployment does not set a ``Secure`` cookie the browser
        would drop."""

        if value is None:
            return None
        attrs = [
            f"{_SESSION_COOKIE}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self._request_is_https():
            attrs.append("Secure")
        return "; ".join(attrs)

    def _request_is_https(self) -> bool:
        """Whether this request demonstrably arrived over HTTPS, judged only from the
        client ``Origin``/``Referer`` scheme (never a spoofable ``X-Forwarded-*``,
        per #63/#67). The server itself terminates plain HTTP, so this is only true
        behind a TLS proxy where the browser sends an ``https`` origin."""

        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if value and value.strip().lower().startswith("https://"):
                return True
        return False

    def _respond(self, status: HTTPStatus, content_type: str, length: int) -> None:
        self.send_response(status)
        self._common_headers(length, content_type)
        self.end_headers()

    def _common_headers(self, length: int, content_type: str) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            _csp(
                self._actions_enabled,
                script_nonce=self._csp_nonce,
                connect_self=self._csp_connect_self,
                form_self=self._csp_form_self,
            ),
        )
        # Never let a shared cache/proxy store a response: a gated report (#85) is served
        # only to a cookie/token-authorized request, so a cached copy could otherwise be
        # replayed to an unauthenticated client. The payloads are small and dynamic, so
        # no-store costs nothing and applies uniformly to every route.
        self.send_header("Cache-Control", "no-store")
        # ``same-origin`` when the action form is served, so a same-origin form POST
        # carries a ``Referer`` the CSRF check can use as an ``Origin`` fallback while
        # still sending no referrer cross-site; ``no-referrer`` for the read-only
        # viewer, which has no form and leaks nothing.
        self.send_header(
            "Referrer-Policy", "same-origin" if self._actions_enabled else "no-referrer"
        )

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        LOGGER.debug("web %s - %s", self.address_string(), format % args)


# --------------------------------------------------------------------------- #
# GET route table                                                              #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Route:
    """One GET/HEAD route: the paths it answers, its ``(handler, path) -> (status,
    content_type, body)`` function, the auth gate checked before it runs, and the
    page's sidebar entry (``None`` for API/status-only routes). ``form_self`` grants the
    response ``form-action 'self'`` for a page whose same-origin GET form must work with
    actions off."""

    paths: Tuple[str, ...]
    handle: Callable[[_Handler, str], tuple]
    gate: Optional[str] = None
    nav: Optional[NavEntry] = None
    form_self: bool = False


def _json(payload: dict) -> tuple:
    return HTTPStatus.OK, _JSON, json.dumps(payload, sort_keys=True).encode("utf-8", errors="backslashreplace")


def _html(page: str) -> tuple:
    # A log line or path can hold a filename decoded with surrogateescape; it renders as a
    # visible escape instead of failing the page.
    return HTTPStatus.OK, _HTML, page.encode("utf-8", errors="backslashreplace")


def _get_report_html(handler: _Handler, path: str) -> tuple:
    return _html(handler._viewer.render_html(script_nonce=handler._csp_nonce, nav=handler._nav()))


def _get_report_api(handler: _Handler, path: str) -> tuple:
    return _json(handler._viewer.report_api())


def _get_actions_html(handler: _Handler, path: str) -> tuple:
    return _html(handler._viewer.render_actions_html(nav=handler._nav()))


def _get_actions_api(handler: _Handler, path: str) -> tuple:
    return _json(handler._viewer.actions_api())


def _get_rescan_status(handler: _Handler, path: str) -> tuple:
    # A pure in-memory read that never touches Plex; gated inside on the reclaim
    # credential so a locked deployment does not leak scan state.
    return handler._resolve_rescan_status(path)


def _get_healthz(handler: _Handler, path: str) -> tuple:
    return HTTPStatus.OK, "text/plain; charset=utf-8", b"ok\n"


def _get_cleanup_html(handler: _Handler, path: str) -> tuple:
    return _html(handler._operations.render_cleanup_html(nav=handler._nav()))


def _get_cleanup_api(handler: _Handler, path: str) -> tuple:
    return _json(handler._operations.cleanup_api())


def _get_extraction_html(handler: _Handler, path: str) -> tuple:
    return _html(handler._operations.render_extraction_html(nav=handler._nav()))


def _get_extraction_api(handler: _Handler, path: str) -> tuple:
    return _json(handler._operations.extraction_api())


def _get_logs_html(handler: _Handler, path: str) -> tuple:
    return _html(handler._operations.render_logs_html(handler._query, nav=handler._nav()))


def _get_logs_api(handler: _Handler, path: str) -> tuple:
    return _json(handler._operations.logs_api(handler._query))


_GET_ROUTES: Tuple[Route, ...] = (
    Route((duplicates_page.PATH, "/index.html"), _get_report_html, _GATE_REPORT, duplicates_page.NAV),
    Route(("/api/report",), _get_report_api, _GATE_REPORT),
    Route((actions_page.PATH,), _get_actions_html, _GATE_HISTORY, actions_page.NAV),
    Route(("/api/actions",), _get_actions_api, _GATE_HISTORY),
    Route((rescan_page.PATH, "/api/rescan"), _get_rescan_status, nav=rescan_page.NAV),
    # The operations pages expose download-tree paths and log lines: the same exposure
    # class as the report, so they sit behind the same WEB_ACTION_REPORT_AUTH gate.
    Route((cleanup_page.PATH,), _get_cleanup_html, _GATE_REPORT, cleanup_page.NAV),
    Route((cleanup_page.API_PATH,), _get_cleanup_api, _GATE_REPORT),
    Route((extraction_page.PATH,), _get_extraction_html, _GATE_REPORT, extraction_page.NAV),
    Route((extraction_page.API_PATH,), _get_extraction_api, _GATE_REPORT),
    Route((logs_page.PATH,), _get_logs_html, _GATE_LOGS, logs_page.NAV, form_self=True),
    Route((logs_page.API_PATH,), _get_logs_api, _GATE_LOGS),
    Route(("/healthz",), _get_healthz),
)

_NO_OPERATIONS = OperationsViewer()

#: The sidebar, in route-table order: a page appears by giving its route a ``nav``.
NAV_ENTRIES: Tuple[NavEntry, ...] = tuple(route.nav for route in _GET_ROUTES if route.nav is not None)

_GET_ROUTE_INDEX = {path: route for route in _GET_ROUTES for path in route.paths}


def _page_path(path: str) -> Optional[str]:
    """The nav path a request path belongs to (``/index.html`` → ``/``), or ``None``."""

    route = _GET_ROUTE_INDEX.get(path)
    return route.nav.path if route is not None and route.nav is not None else None


class DuplicateReportServer:
    """A ``ThreadingHTTPServer`` wrapper serving :class:`DuplicateReportViewer`.

    ``port``/``bind_address`` reflect the *actual* bound socket (so a test can
    pass port ``0`` and read the ephemeral port back). Each request is served on
    its own daemon thread; a GET only reads a file so it needs no lock, and the
    optional :class:`ReclaimService` serializes its own mutations internally.
    """

    def __init__(
        self,
        bind_address: str,
        port: int,
        viewer: DuplicateReportViewer,
        *,
        reclaim_service: Optional[ReclaimService] = None,
        rescan_service: Optional[ReportRescanService] = None,
        require_browser_origin: bool = False,
        allowed_origins: Sequence[str] = (),
        allowed_hosts: Sequence[str] = (),
        history_auth: bool = False,
        report_auth: bool = False,
        inline_script: bool = False,
        operations: Optional[OperationsViewer] = None,
    ) -> None:
        self._httpd = ThreadingHTTPServer((bind_address, port), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.viewer = viewer  # type: ignore[attr-defined]
        # The cleanup/extraction/logs pages (#116-#118); ``None`` hides them from the nav
        # and their routes render as unavailable.
        self._httpd.operations = operations  # type: ignore[attr-defined]
        # ``None`` (or a service whose actions are disabled) keeps the server a
        # read-only viewer — every POST is 405.
        self._httpd.reclaim_service = reclaim_service  # type: ignore[attr-defined]
        # Optional report-regeneration service (#77). Attached only when actions are on
        # and Plex is configured; ``None`` leaves the rescan routes 404/405 and the
        # "Regenerate report" control off.
        self._httpd.rescan_service = rescan_service  # type: ignore[attr-defined]
        # CSRF/origin policy (#63). ``require_browser_origin`` (set by ``build_server``
        # for a non-loopback bind) makes a browser reclaim form prove its origin;
        # ``allowed_origins`` is the normalized allow-list for a reverse-proxy setup.
        self._httpd.require_browser_origin = require_browser_origin  # type: ignore[attr-defined]
        self._httpd.web_allowed_origins = tuple(allowed_origins)  # type: ignore[attr-defined]
        # DNS-rebinding Host allow-list (#67): the normalized hostnames a ``Host``
        # header may carry beyond the always-accepted IP-literal/loopback set. Empty is
        # safe (only IP/loopback hosts pass), which is the config-free direct-LAN case.
        self._httpd.web_allowed_hosts = tuple(allowed_hosts)  # type: ignore[attr-defined]
        # Opt-in auth for the read-only ``/actions`` + ``/api/actions`` history (#82).
        # Off keeps the LAN-readable default; on requires the reclaim token/unlock
        # session and fails closed when neither can be presented (no service/token).
        self._httpd.web_action_history_auth = bool(history_auth)  # type: ignore[attr-defined]
        # Opt-in auth for the report read surface ``/`` + ``/index.html`` + ``/api/report``
        # (#85). Independent of the history gate; same fail-closed posture. The gated ``/``
        # 403 page carries a no-JS unlock form so an operator can still mint the session.
        self._httpd.web_action_report_auth = bool(report_auth)  # type: ignore[attr-defined]
        # Opt-in inline reclaim-form enhancement script (#80), admitted only under a fresh
        # per-response CSP nonce; off keeps the strict no-script CSP.
        self._httpd.web_action_inline_script = bool(inline_script)  # type: ignore[attr-defined]
        self._started = False

    @property
    def bind_address(self) -> str:
        return self._httpd.server_address[0]

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def serve_forever(self) -> None:
        """Block, serving requests until :meth:`shutdown` (or KeyboardInterrupt)."""

        self._started = True
        self._httpd.serve_forever()

    def start_background(self) -> threading.Thread:
        """Serve on a daemon thread and return it (for folding into ``service``)."""

        self._started = True
        thread = threading.Thread(
            target=self._httpd.serve_forever, name="web-viewer", daemon=True
        )
        thread.start()
        return thread

    def shutdown(self) -> None:
        # ``BaseServer.shutdown`` blocks on an event that only ``serve_forever``
        # sets, so calling it on a server that never started serving would hang
        # forever. Guard on the started flag and always release the socket.
        if self._started:
            self._httpd.shutdown()
        self._httpd.server_close()



def _default_action_history(config: Config) -> ActionHistoryProvider:
    """A history provider reading the config's state DB read-only (a long-lived,
    query-only connection that never creates or migrates it), so ``/actions`` works
    whether or not actions are enabled."""

    return WebActionHistoryReader(config.state_db_path, limit=_ACTION_HISTORY_LIMIT)


def _default_operations(config: Config) -> OperationsViewer:
    """The cleanup/extraction/logs sources for ``config``: the cleaner's run report, the
    state DB opened read-only (never created), and the process's log buffer, if any."""

    ledger = ExtractionLedgerReader(config.state_db_path)
    return OperationsViewer(
        report=RunReportReader(config.report_path),
        cleanup_state=CleanupStateReader(config.state_db_path, limit=_ACTION_HISTORY_LIMIT),
        extraction_ledger=ledger,
        extraction_has_rows=ledger.has_ledger_rows,
        log_buffer=logbuffer.active_buffer(),
        orphan_grace_seconds=config.orphan_grace_seconds,
        min_file_age_seconds=config.min_file_age_seconds,
        extract_enabled=config.extract_enabled,
        extract_protect_seconds=config.extract_protect_seconds,
    )


def build_server(
    config: Config,
    *,
    provider: Optional[ReportProvider] = None,
    reclaim_service: Optional[ReclaimService] = None,
    rescan_service: Optional[ReportRescanService] = None,
    action_history: Optional[ActionHistoryProvider] = None,
    operations: Optional[OperationsViewer] = None,
) -> DuplicateReportServer:
    """Construct a viewer server from ``config`` (tests inject a fake provider).

    ``reclaim_service`` is assembled by the CLI (it owns the ``*arr`` clients and
    the audit store) and passed in; when it is ``None`` — or its actions are
    disabled — the server is the Phase 1 read-only viewer. The page renders the
    action form only when the attached service actually has actions enabled.

    ``action_history`` backs the read-only ``/actions`` page; when omitted it reads
    the config's state DB read-only. The CSRF/origin posture is derived from the bind
    address (loopback stays permissive; a non-loopback bind requires a browser form
    to prove its origin) plus the ``WEB_ALLOWED_ORIGINS`` allow-list.
    """

    if provider is None:
        provider = file_report_provider(config.plex_duplicate_report_path)
    if action_history is None:
        action_history = _default_action_history(config)
    if operations is None:
        operations = _default_operations(config)
    actions_enabled = reclaim_service is not None and reclaim_service.enabled
    rescan_enabled = rescan_service is not None
    viewer = DuplicateReportViewer(
        provider,
        actions_enabled=actions_enabled,
        rescan_enabled=rescan_enabled,
        action_history=action_history,
    )
    allowed_origins = _normalized_allowed_origins(config.web_allowed_origins)
    # Require a browser form to prove its origin on a non-loopback bind OR whenever an
    # allow-list is configured: configuring ``WEB_ALLOWED_ORIGINS`` is the signal for a
    # reverse-proxy deployment, which can forward to a *loopback* bind — leaving
    # ``require_browser_origin`` off there would accept an origin-less cross-site form
    # POST through the proxy before the allow-list is ever consulted.
    require_browser_origin = bool(allowed_origins) or not _is_loopback_bind(config.web_bind_address)
    # DNS-rebinding defense (#67): a hostname ``Host`` must be listed. Fold in the
    # hostnames of any configured ``WEB_ALLOWED_ORIGINS`` so an existing reverse-proxy
    # deployment (#63) keeps working without a second knob; IP/loopback hosts always pass.
    allowed_hosts = _effective_allowed_hosts(config.web_allowed_hosts, allowed_origins)
    # Opt-in history auth (#82). It authenticates against the reclaim token/unlock
    # session, so with the gate on but no credential available (actions disabled, or no
    # WEB_ACTION_TOKEN) the history is *denied* to everyone — fail-closed, as configured.
    # Warn loudly so an operator who locked themselves out understands why, rather than
    # silently reopening a surface they asked to protect.
    if config.web_action_history_auth and not (actions_enabled and config.web_action_token):
        LOGGER.warning(
            "WEB_ACTION_HISTORY_AUTH is set but %s; the /actions and /api/actions "
            "history views will be denied to every request until both are in place",
            "web actions are disabled (set WEB_ENABLE_ACTIONS=true)"
            if not actions_enabled
            else "WEB_ACTION_TOKEN is not set",
        )
    # Same fail-closed lockout warning for the report gate (#85): with it on but no
    # credential presentable, ``/`` + ``/api/report`` are denied to everyone AND the
    # 403 unlock form can never mint a session, so surface it loudly.
    if config.web_action_report_auth and not (actions_enabled and config.web_action_token):
        LOGGER.warning(
            "WEB_ACTION_REPORT_AUTH is set but %s; the report, cleanup, extraction and logs "
            "views will be denied to every request — including the unlock form — until both "
            "are in place",
            "web actions are disabled (set WEB_ENABLE_ACTIONS=true)"
            if not actions_enabled
            else "WEB_ACTION_TOKEN is not set",
        )
    return DuplicateReportServer(
        config.web_bind_address,
        config.web_port,
        viewer,
        reclaim_service=reclaim_service,
        rescan_service=rescan_service,
        require_browser_origin=require_browser_origin,
        allowed_origins=allowed_origins,
        allowed_hosts=allowed_hosts,
        history_auth=config.web_action_history_auth,
        report_auth=config.web_action_report_auth,
        inline_script=config.web_action_inline_script,
        operations=operations,
    )
