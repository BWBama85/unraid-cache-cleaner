"""The locked pages and the no-JS unlock form (#82, #85)."""

from __future__ import annotations

from typing import Optional

from ..components import _esc
from ..layout import NavItems, _ACTION_FOOTER, _READONLY_FOOTER, _page

#: The routes an ``/actions/unlock`` may redirect back to after minting a session.
#: A closed allow-list (never the raw client value) so the ``next`` field can never
#: become an open redirect — an unrecognized value falls back to the report root.
_UNLOCK_NEXT_ALLOWED = ("/", "/actions", "/actions/rescan", "/cleanup", "/extraction", "/logs")


def _unlock_next(raw: object) -> str:
    """Normalize a submitted ``next`` target to a member of the closed allow-list,
    defaulting to ``/`` — so a hostile ``next`` can never redirect off-site."""

    return raw if raw in _UNLOCK_NEXT_ALLOWED else "/"


def _unlock_form(next_path: str) -> str:
    """The no-JS unlock form (#85): a bare ``WEB_ACTION_TOKEN`` field POSTing to
    ``/actions/unlock`` with the (allow-listed) ``next`` target. Mirrors the reclaim
    form's ``form-action 'self'`` CSP; the token is a password field and is never
    echoed back into any page."""

    return (
        '<form method="post" action="/actions/unlock" class="reclaim">'
        f'<input type="hidden" name="next" value="{_esc(_unlock_next(next_path))}">'
        '<div class="controls"><label>Action token '
        '<input type="password" name="token" autocomplete="off"></label> '
        '<button type="submit">Unlock</button></div></form>'
    )


def _render_locked(
    title: str,
    lead_html: str,
    *,
    next_path: str,
    can_unlock: bool,
    error: bool,
    nav: Optional[NavItems] = None,
    active: Optional[str] = None,
) -> str:
    body = [f"<h1>{_esc(title)}</h1>", f'<p class="sub">{lead_html}</p>']
    if error:
        body.append('<div class="err">Invalid or missing action token.</div>')
    if can_unlock:
        body.append(_unlock_form(next_path))
    else:
        body.append(
            '<div class="empty">Unlocking is unavailable: web actions are disabled or no '
            "<code>WEB_ACTION_TOKEN</code> is configured.</div>"
        )
    # When the form can mint a session the action layer is genuinely enabled; when it
    # cannot (the fail-closed lockout), the read-only footer states the truth rather
    # than claiming an action layer that is disabled.
    footer = _ACTION_FOOTER if can_unlock else _READONLY_FOOTER
    return _page(title, "".join(body), footer_note=footer, nav=nav, active=active)


def render_report_locked_html(
    *,
    can_unlock: bool = True,
    error: bool = False,
    nav: Optional[NavItems] = None,
    active: Optional[str] = None,
    next_path: str = "/",
) -> str:
    """The ``403`` for a gated report request from a browser (#85): the unlock entry
    point. Carries the no-JS token form so an operator can establish the ``ucc_session``
    even though ``/`` — the page they normally unlock through — is itself gated."""

    what = "This report is" if next_path in ("/", "/actions/rescan") else "This page is"
    lead = (
        f"{what} protected. Enter the <code>WEB_ACTION_TOKEN</code> to unlock this "
        "browser, or send it as an <code>X-Action-Token</code> header."
    )
    return _render_locked(
        "Report locked" if what == "This report is" else "Page locked", lead, next_path=next_path, can_unlock=can_unlock, error=error, nav=nav, active=active
    )


def render_history_locked_html(
    *,
    can_unlock: bool = True,
    error: bool = False,
    nav: Optional[NavItems] = None,
    active: Optional[str] = None,
) -> str:
    """The ``403`` for a gated action-history request from a browser (#82). Now carries
    the same no-JS unlock form (#85) so the history is reachable even when the report
    page is empty (the old "unlock from the report page" hint had no form to offer
    there)."""

    lead = (
        "The reclaim action history is protected. Enter the <code>WEB_ACTION_TOKEN</code> "
        "to unlock this browser, or send it as an <code>X-Action-Token</code> header."
    )
    return _render_locked(
        "Action history locked", lead, next_path="/actions", can_unlock=can_unlock, error=error, nav=nav, active=active
    )
