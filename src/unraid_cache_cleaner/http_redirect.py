"""Shared fail-closed redirect handler for the ``urllib`` service clients.

Every client (:mod:`plex`, :mod:`arr`, :mod:`qbittorrent`) authenticates by
attaching a secret to the opener's ``addheaders`` (or a domain-scoped cookie).
urllib re-applies those headers as *unredirected* headers on every request it
opens — including the one it builds internally to follow a 3xx — so a
misconfigured endpoint or an interposing reverse proxy that 301/302s to a
different host would otherwise receive the secret. :class:`HostBoundRedirectHandler`
is the one guard all three share (see #12 for the original Plex-only fix and #22
for the extraction); the shared JSON-HTTP base
(:class:`~unraid_cache_cleaner.http_client.JsonHttpClient`, #20) installs it on
every client opener via :func:`build_handler`.
"""

from __future__ import annotations

import http
import urllib.parse
import urllib.request
from typing import Callable, Optional


def _close(fp: object) -> None:
    """Close a redirect response that will not be followed, so a retained error does not
    keep its connection open."""

    close = getattr(fp, "close", None)
    if close is not None:
        try:
            close()
        except Exception:  # noqa: BLE001 — releasing is best effort
            pass


def status_text(code: int) -> str:
    """``HTTP <code> <standard phrase>`` for an operator-visible error. The phrase is looked
    up locally, never taken from the server, whose reason text a proxy could fill with a
    request's credentials."""

    try:
        return f"HTTP {code} {http.HTTPStatus(code).phrase}"
    except ValueError:
        return f"HTTP {code}"


class HostBoundRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects that would carry credentials off the configured host.

    A redirect is followed only when it stays on ``allowed_host`` and does not
    downgrade TLS (an ``https`` deployment never follows a redirect to plaintext
    ``http``, which would leak the secret in the clear). Everything else raises —
    via ``error_factory``, so each client surfaces its own ``*ClientError`` —
    before the redirected request is issued. Same-host port changes and
    ``http`` -> ``https`` upgrades — common reverse-proxy behaviour — stay allowed.

    ``error_factory`` is called ``error_factory(message, status_code=code)``; the
    per-client ``*ClientError`` types all accept that signature. ``service_name``
    only labels the message (e.g. ``"Plex"``) — never interpolate a secret into it.
    """

    def __init__(
        self,
        allowed_host: str,
        *,
        require_tls: bool,
        service_name: str,
        error_factory: Callable[..., Exception],
    ) -> None:
        super().__init__()
        self._allowed_host = allowed_host.lower()
        self._require_tls = require_tls
        self._service_name = service_name
        self._error_factory = error_factory

    def http_error_302(self, req, fp, code, msg, headers):  # type: ignore[override]
        # urllib parses the Location header before ``redirect_request`` runs; a malformed one
        # (an unmatched "[") raises ValueError there. Map it to the service's own error.
        try:
            return super().http_error_302(req, fp, code, msg, headers)
        except ValueError:
            _close(fp)  # urllib raised before closing it
            raise self._error_factory(
                f"{status_text(code)}: {self._service_name} sent a redirect with a malformed "
                "location; refusing to follow it.",
                status_code=code,
            ) from None

    http_error_301 = http_error_303 = http_error_307 = http_error_302
    if hasattr(urllib.request.HTTPRedirectHandler, "http_error_308"):  # Python 3.11+ follows 308
        http_error_308 = http_error_302

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        target = urllib.parse.urlparse(newurl)
        try:
            target.port  # a non-numeric or out-of-range port raises here
        except ValueError:
            _close(fp)
            raise self._error_factory(
                f"{status_text(code)}: {self._service_name} sent a redirect with an invalid port; "
                "refusing to follow it.",
                status_code=code,
            ) from None
        target_host = (target.hostname or "").lower()
        if target_host != self._allowed_host or (self._require_tls and target.scheme != "https"):
            _close(fp)  # the refused response is never read: release its connection now
            # The destination is not quoted: it is server-supplied, and a proxy could reflect a
            # request's credential into it.
            reason = "a TLS-downgrading" if target_host == self._allowed_host else "a cross-host"
            raise self._error_factory(
                f"{status_text(code)}: {self._service_name} sent {reason} redirect; refusing to "
                "follow it so credentials stay on-box.",
                status_code=code,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_handler(
    base_url: str,
    *,
    service_name: str,
    error_factory: Callable[..., Exception],
) -> HostBoundRedirectHandler:
    """Construct a :class:`HostBoundRedirectHandler` bound to ``base_url``.

    Derives the allowed host and whether to require TLS from ``base_url`` — an
    ``https`` base refuses redirects that downgrade to ``http`` — so callers don't
    repeat the ``urlparse`` dance in every ``_build_opener``.
    """

    parsed = urllib.parse.urlparse(base_url)
    return HostBoundRedirectHandler(
        parsed.hostname or "",
        require_tls=parsed.scheme == "https",
        service_name=service_name,
        error_factory=error_factory,
    )
