"""The page shell: design tokens (CSS), the sidebar/top-bar navigation, and footers.

Pages register a :class:`NavEntry`; the server filters the registry by each entry's
predicate per request and hands the visible ``(title, path)`` pairs to the renderer,
which passes them to :func:`_page` together with the path to mark active.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple

from .components import _esc, _stamp

#: Visible navigation: ``(title, path)`` pairs in display order.
NavItems = Sequence[Tuple[str, str]]


@dataclass(frozen=True)
class NavState:
    """What a nav predicate consults: ``services``, the object the server hangs its
    attached surfaces on (``viewer``, ``rescan_service``, …), read by attribute — so a
    page whose visibility depends on its own provider needs no change here."""

    services: object
    #: Whether the request may read what the report gate protects; a predicate must not
    #: read gated data (or reveal it by its answer) when this is False.
    report_authorized: bool = True


@dataclass(frozen=True)
class NavEntry:
    title: str
    path: str
    enabled: Callable[[NavState], bool] = lambda state: True


def operations_of(state: NavState) -> Optional[object]:
    """The operations viewer attached to the server, or ``None``."""

    return getattr(state.services, "operations", None)


def visible_nav(entries: Sequence[NavEntry], state: NavState) -> Tuple[Tuple[str, str], ...]:
    return tuple((e.title, e.path) for e in entries if e.enabled(state))


#: The nav a renderer falls back to when called without one (pure-function callers
#: and tests): only the always-present report page.
BASE_NAV: Tuple[Tuple[str, str], ...] = (("Duplicates", "/"),)

BRAND = "unraid-cache-cleaner"

_STYLE = """
:root { color-scheme: dark light;
  --bg: #12161c; --panel: #1a2028; --raise: #212934; --line: #2a333f;
  --ink: #e8edf2; --muted: #8b98a5; --accent: #e8a33d; --accent-ink: #12161c;
  --ok: #4caf7d; --bad: #d16057; --hl: rgba(232,163,61,.16); }
@media (prefers-color-scheme: light) {
  :root { --bg: #f4f5f7; --panel: #ffffff; --raise: #eef1f4; --line: #dde2e8;
    --ink: #1a2028; --muted: #5d6975; --accent: #a8691a; --accent-ink: #ffffff;
    --ok: #2f8a5b; --bad: #b8443b; --hl: rgba(168,105,26,.14); }
}
* { box-sizing: border-box; }
body { margin: 0; font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
  Helvetica, Arial, sans-serif; color: var(--ink); background: var(--bg); }
a { color: var(--accent); }
.shell { display: grid; grid-template-columns: 13rem minmax(0, 1fr); min-height: 100vh; }
.sidebar { background: var(--panel); border-right: 1px solid var(--line); padding: 1.25rem .9rem; }
.brand { display: block; color: var(--ink); font-weight: 600; text-decoration: none;
  font-size: .95rem; padding: 0 .5rem; }
.sidebar ul { list-style: none; margin: 1rem 0 0; padding: 0; }
.sidebar li a { display: block; padding: .4rem .6rem; border-radius: 6px; color: var(--muted);
  text-decoration: none; }
.sidebar li a:hover { color: var(--ink); background: var(--raise); }
.sidebar li a[aria-current="page"] { color: var(--ink); background: var(--raise);
  box-shadow: inset 3px 0 0 var(--accent); }
main { padding: 1.5rem 2rem; max-width: 1150px; width: 100%; }
h1 { font-size: 1.5rem; font-weight: 600; margin: 0 0 .25rem; }
h2, th, .tile .l, .label { font-variant-caps: all-small-caps; letter-spacing: .06em; }
h2 { font-size: 1.15rem; font-weight: 600; margin: 2rem 0 .5rem; color: var(--muted); }
.sub { color: var(--muted); margin: 0 0 1rem; font-size: .9rem; }
.nav { margin: .1rem 0 1rem; font-size: .9rem; }
/* After the font shorthand, which would reset it. */
body, .num, td.num, .tile .n { font-variant-numeric: tabular-nums; }
.totals { display: flex; flex-wrap: wrap; gap: .75rem; margin: 1rem 0 .5rem; }
.tile { background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
  padding: .6rem .9rem; min-width: 9rem; }
.tile .n { font-size: 1.3rem; font-weight: 600; }
.tile .l { color: var(--muted); font-size: .85rem; }
.tile.primary .n { font-size: 2.4rem; font-weight: 300; line-height: 1.15; color: var(--accent); }
.statline, .diag { color: var(--muted); font-size: .85rem; margin: .25rem 0; }
.statline .num, .diag .num { color: var(--ink); }
table { width: 100%; border-collapse: collapse; background: var(--panel);
  border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }
th, td { text-align: left; padding: .5rem .7rem; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { background: var(--raise); font-size: .85rem; color: var(--muted); font-weight: 600; }
tr:last-child td { border-bottom: none; }
td.num { text-align: right; white-space: nowrap; }
td.fig { color: var(--accent); font-weight: 600; }
.copy { padding: .15rem .3rem; border-radius: 6px; margin: 0 -.3rem; }
.copy:target { background: var(--hl); box-shadow: 0 0 0 2px var(--accent); }
.parts { margin: .25rem 0 0; padding-left: 1rem; color: var(--muted); font-size: .85rem; }
.tag { display: inline-block; padding: 0 .4rem; border-radius: 4px; font-size: .75rem;
  font-weight: 600; border: 1px solid currentColor; }
.tag.tracked { color: var(--ink); }
.tag.bad { color: var(--bad); }
.tag.unknown, .tag.hash-unhashable { color: var(--muted); border-style: dashed; }
.tag.keep, .tag.hash-confirmed { color: var(--ok); }
.tag.hash-sample { color: var(--muted); }
.empty { background: var(--panel); border: 1px dashed var(--line); border-radius: 8px;
  padding: 1.5rem; color: var(--muted); }
.warn, .err, .ok { background: var(--panel); border: 1px solid var(--line); border-left-width: 4px;
  border-radius: 8px; padding: .6rem .9rem; margin: .4rem 0; }
.warn { border-left-color: var(--accent); }
.err { border-left-color: var(--bad); }
.ok { border-left-color: var(--ok); }
code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; word-break: break-all; }
code.path { color: var(--muted); font-size: .8rem; }
details.path { display: inline; }
details.path summary { display: inline; cursor: pointer; list-style: none; }
details.path summary::-webkit-details-marker { display: none; }
details.path[open] > code.path { display: block; margin-top: .15rem; }
.controls, .rescan { margin: 1rem 0; display: flex; flex-wrap: wrap; gap: .75rem; align-items: center; }
pre.log { margin: 0; white-space: pre-wrap; word-break: break-word; font: .85rem/1.4 ui-monospace,
  SFMono-Regular, Menlo, monospace; }
input[type="password"], input[type="text"], select { padding: .3rem .4rem; background: var(--bg); color: var(--ink);
  border: 1px solid var(--line); border-radius: 6px; }
button { padding: .4rem .9rem; border-radius: 6px; font-weight: 600; cursor: pointer; font: inherit; }
.controls button { border: 1px solid var(--accent); background: var(--accent); color: var(--accent-ink); }
.rescan button { border: 1px solid var(--line); background: var(--raise); color: var(--ink); }
footer { margin: 2rem 0 0; color: var(--muted); font-size: .8rem; }
@media (max-width: 760px) {
  .shell { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto 1fr; }
  .sidebar { border-right: none; border-bottom: 1px solid var(--line); padding: .6rem 16px;
    display: flex; align-items: center; gap: .75rem; overflow-x: auto; }
  .brand { padding: 0; white-space: nowrap; }
  .sidebar ul { display: flex; gap: .25rem; margin: 0; }
  .sidebar li a { white-space: nowrap; }
  .sidebar li a[aria-current="page"] { box-shadow: inset 0 -2px 0 var(--accent); }
  main { padding: 1rem 16px; }
  .tile { min-width: 0; flex: 1 1 7rem; }
  .tile.primary { flex-basis: 100%; }
}
"""

_READONLY_FOOTER = "read-only Plex duplicate viewer &middot; this page never deletes anything."
_ACTION_FOOTER = (
    "action layer enabled &middot; deletes are gated by WEB_ACTION_TOKEN and "
    "WEB_ACTIONS_DRY_RUN."
)


def ops_footer(now: object, extra: str = "") -> str:
    """The footer for a read-only operations page: what it is, and when its data was
    read, since nothing on it updates live. ``extra`` is trusted, self-authored HTML."""

    return f"read-only view &middot; this page never deletes anything &middot; as of {_esc(_stamp(now, '?'))}{extra}"


def _nav_html(nav: NavItems, active: Optional[str]) -> str:
    links = "".join(
        f'<li><a href="{_esc(path)}"'
        + (' aria-current="page"' if path == active else "")
        + f">{_esc(title)}</a></li>"
        for title, path in nav
    )
    return (
        f'<header class="sidebar"><a class="brand" href="/">{_esc(BRAND)}</a>'
        f'<nav aria-label="Pages"><ul>{links}</ul></nav></header>'
    )


def _page(
    title: str,
    body: str,
    *,
    footer_note: str = _READONLY_FOOTER,
    head_extra: str = "",
    nav: Optional[NavItems] = None,
    active: Optional[str] = None,
) -> str:
    """Wrap ``body`` in the shared shell. ``nav`` is the visible navigation (``None``
    falls back to :data:`BASE_NAV`; ``()`` shows the brand only) and ``active`` the
    path marked ``aria-current``. ``head_extra`` injects trusted, self-authored
    ``<head>`` markup (e.g. the rescan page's meta-refresh) — never user data."""

    items = BASE_NAV if nav is None else nav
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"{head_extra}"
        f"<title>{_esc(title)}</title>"
        f'<style>{_STYLE}</style></head><body><div class="shell">'
        f"{_nav_html(items, active)}<main>{body}"
        f"<footer>{_esc(BRAND)} &middot; {footer_note}</footer>"
        "</main></div></body></html>"
    )
