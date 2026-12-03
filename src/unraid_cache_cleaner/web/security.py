"""Pure request-policy functions: CSP, CSRF/origin (#63), and Host/DNS-rebinding (#67).

Pure so the whole decision matrix is unit-testable without a socket.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import List, Optional, Sequence
from urllib.parse import urlparse

LOGGER = logging.getLogger(__name__)


def _csp(
    actions_enabled: bool,
    *,
    script_nonce: Optional[str] = None,
    connect_self: bool = False,
    form_self: bool = False,
) -> str:
    """The Content-Security-Policy. Nothing loads by default; the only relaxations
    are the page's own inline ``<style>`` and — only when the action form is
    served — a same-origin ``form-action`` so the reclaim POST is permitted. No
    images, fonts, or frames: the page ships zero external assets.

    ``script_nonce`` is the sole path to any script execution (#80): when the opt-in
    ``WEB_ACTION_INLINE_SCRIPT`` enhancement is on, a fresh per-response nonce admits
    the page's single self-contained inline ``<script>`` via ``script-src
    'nonce-…'`` — still no ``'unsafe-inline'`` for scripts and no external ``src``,
    so only that exact inline block (which the same response emits with a matching
    ``nonce``) can run. ``None`` keeps scripts fully blocked by ``default-src
    'none'``.

    ``connect_self`` (#90) adds ``connect-src 'self'`` — the *only* response that
    sets it is the in-flight rescan status page, whose opt-in live-poll script
    ``fetch``\\es same-origin ``/api/rescan``. Every other response leaves it off, so
    ``default-src 'none'`` still blocks all fetch/XHR/WebSocket by default.

    ``form_self`` grants ``form-action 'self'`` to one response whose page carries a
    same-origin GET form (the ``/logs`` filter) when actions are off."""

    form_action = "'self'" if actions_enabled or form_self else "'none'"
    policy = (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        f"form-action {form_action}"
    )
    if script_nonce:
        policy += f"; script-src 'nonce-{script_nonce}'"
    if connect_self:
        policy += "; connect-src 'self'"
    return policy


# --------------------------------------------------------------------------- #
# CSRF / origin policy (#63) — pure, so the whole matrix is unit-testable       #
# --------------------------------------------------------------------------- #

def _is_loopback_bind(address: str) -> bool:
    """Whether ``address`` binds only loopback (so the default posture is unchanged).

    ``0.0.0.0``/``::``/``""`` bind *all* interfaces — reachable off-box — so they are
    treated as exposed (non-loopback). ``localhost`` and any loopback IP are
    loopback. An unresolvable/hostname bind is treated as exposed (fail-closed to the
    stricter browser-origin requirement)."""

    addr = (address or "").strip()
    if addr in ("", "0.0.0.0", "::", "*"):
        return False
    if addr == "localhost":
        return True
    if addr.startswith("[") and addr.endswith("]"):
        addr = addr[1:-1]  # a bracketed IPv6 literal, e.g. [::1]
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def _normalize_origin(value: Optional[str]) -> Optional[str]:
    """Normalize a URL to its ``scheme://host[:port]`` origin, dropping the default
    port (browsers omit ``:80``/``:443`` in ``Origin``). Returns ``None`` for a
    missing, opaque (``"null"``), or malformed value so it can never match."""

    if not value:
        return None
    try:
        parsed = urlparse(value.strip())
        # ``.port`` raises ValueError on a non-numeric or out-of-range port; a client
        # controls this header, so a hostile ``Origin: http://h:999999`` must refuse
        # (return None), never crash the request thread with an uncaught exception.
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if not scheme or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # re-bracket an IPv6 literal for the reassembled origin
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _origin_matches(candidate: Optional[str], host: str, allowed_origins: Sequence[str]) -> bool:
    """Whether a request ``Origin``/``Referer`` origin is permitted.

    With an explicit ``allowed_origins`` allow-list (for a TLS-terminating proxy),
    the origin must be one of those exactly (scheme + host + port). Without one, it
    must be same-origin against the client ``Host`` at the server's real scheme
    (plain ``http``) — so an ``https`` origin behind a proxy is refused unless the
    operator lists it, rather than trusting an unverifiable scheme."""

    normalized = _normalize_origin(candidate)
    if normalized is None:
        return False
    if allowed_origins:
        return normalized in allowed_origins
    return normalized == _normalize_origin(f"http://{host}")


def _request_origin_ok(
    *,
    origin: Optional[str],
    referer: Optional[str],
    host: str,
    allowed_origins: Sequence[str],
    browser_path: bool,
    require_browser_origin: bool,
) -> bool:
    """The CSRF/origin decision for one reclaim request.

    * **JSON API** (``browser_path=False``): an ``Origin``, if present, must match;
      its absence is allowed (the token still gates ``curl``/programmatic clients).
    * **Browser form** (``browser_path=True``): an ``Origin`` — or a same-origin
      ``Referer`` fallback — must match. When ``require_browser_origin`` (a
      non-loopback bind), the *absence* of both is refused, so a cross-site form POST
      that omits ``Origin`` is rejected. On a loopback bind the absence is tolerated,
      keeping the default deployment's behavior unchanged."""

    if not browser_path:
        if not origin:
            return True
        return _origin_matches(origin, host, allowed_origins)

    candidate = origin or referer
    if not candidate:
        return not require_browser_origin
    return _origin_matches(candidate, host, allowed_origins)


# --------------------------------------------------------------------------- #
# Host-header / DNS-rebinding policy (#67) — pure, applied before routing       #
# --------------------------------------------------------------------------- #

def _host_only(value: str) -> Optional[str]:
    """The host portion of a ``Host`` header value (``host``/``host:port``/
    ``[ipv6]``/``[ipv6]:port``), dropping any port. ``None`` for a malformed value
    (an unclosed IPv6 bracket) so the caller fails closed. A bare unbracketed IPv6
    literal (multiple colons, no brackets) is passed through whole for
    :func:`ipaddress.ip_address` to judge."""

    v = value.strip()
    if v.startswith("["):
        end = v.find("]")
        if end == -1:
            return None
        return v[1:end]
    if v.count(":") == 1:  # host:port (a bare IPv6 has >1 colon and is left intact)
        return v.split(":", 1)[0]
    return v


def _host_allowed(host_value: Optional[str], allowed_hosts: Sequence[str]) -> bool:
    """Whether a request's ``Host`` may be served — the DNS-rebinding defense (#67).

    Rebinding is a *browser* attack: the victim's browser always sends the attacker's
    rebound **hostname** as ``Host``. So the policy accepts only what an attacker
    cannot forge into a victim browser targeting this server:

    * a missing/blank ``Host`` — a non-browser client (``curl``, an HTTP/1.0 health
      probe); never a rebinding vector, so it is allowed (the token still gates any
      mutation);
    * an **IP-literal** host (v4/v6) — an IP is reached directly with no DNS lookup, so
      it cannot be rebound; this is what keeps direct LAN-by-IP access config-free;
    * ``localhost`` — resolves to loopback, not attacker-controllable;
    * a hostname in ``allowed_hosts`` (from ``WEB_ALLOWED_HOSTS`` and the hostnames of
      ``WEB_ALLOWED_ORIGINS``), pre-normalized to lowercase, dot-stripped, port-free.

    Any other hostname — including one whose ``Origin`` matches it (the classic rebind,
    where ``Origin`` and ``Host`` are the same forged name) — is refused. A malformed
    or empty parsed host fails closed."""

    if host_value is None:
        return True
    raw = host_value.strip()
    if raw == "":
        return True
    hostname = _host_only(raw)
    if hostname is None:
        return False
    hostname = hostname.strip().rstrip(".").lower()
    if hostname == "":
        return False
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    if hostname == "localhost":
        return True
    return hostname in allowed_hosts


def _effective_allowed_hosts(
    raw_hosts: Sequence[str], allowed_origins: Sequence[str]
) -> tuple:
    """The normalized hostname allow-list the Host gate compares against: every
    ``WEB_ALLOWED_HOSTS`` entry (port stripped) plus the hostname of each already-
    normalized ``WEB_ALLOWED_ORIGINS`` entry — so a reverse-proxy operator who already
    set ``WEB_ALLOWED_ORIGINS`` (per #63) is not locked out by the new Host check.
    Lowercased, trailing-dot-stripped, de-duplicated; IP literals and ``localhost`` are
    omitted (always accepted by :func:`_host_allowed`)."""

    hosts: List[str] = []

    def _add(name: Optional[str]) -> None:
        if not name:
            return
        normalized = name.strip().rstrip(".").lower()
        if normalized and normalized not in hosts:
            hosts.append(normalized)

    for entry in raw_hosts or ():
        _add(_host_only(entry or ""))
    for origin in allowed_origins or ():
        parsed = urlparse(origin)
        _add(parsed.hostname)
    return tuple(hosts)


def _normalized_allowed_origins(raw: Sequence[str]) -> tuple:
    """Normalize the configured allow-list to comparable ``scheme://host[:port]``
    origins, dropping unparseable entries and duplicates."""

    normalized: List[str] = []
    for entry in raw or ():
        origin = _normalize_origin(entry)
        if origin is None:
            # A dropped entry silently collapses the allow-list toward the weaker
            # same-origin-vs-Host fallback, so surface the misconfiguration loudly.
            LOGGER.warning(
                "ignoring unparseable WEB_ALLOWED_ORIGINS entry %r "
                "(expected a full origin like https://media.example.com)",
                entry,
            )
            continue
        if origin not in normalized:
            normalized.append(origin)
    return tuple(normalized)
