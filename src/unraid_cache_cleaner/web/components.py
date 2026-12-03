"""Shared rendering primitives: escaping, figure formatting, and small HTML pieces.

Every page module builds its markup from these, so a figure renders the same way on
every page and in the one inline script that recomputes a figure client-side.
"""

from __future__ import annotations

import json
import math
import time
from html import escape as _escape
from typing import List, Optional, Sequence, Tuple

_BYTE_UNITS = ("KiB", "MiB", "GiB", "TiB")

#: Paths longer than this are shown middle-truncated; the full path rides in ``title``.
_PATH_DISPLAY_MAX = 64


def _esc(value: object) -> str:
    # ``quote=True`` (the default) also escapes quotes, which matters for any
    # value that lands inside an HTML attribute.
    return _escape(str(value))


def _js_literal(value: str) -> str:
    """``value`` as a quoted JS string literal, safe to embed in an inline ``<script>``.

    The enhancement scripts are assembled as one long string, so a hand-wrapped
    ``'...'`` makes correctness depend on the *content* of every constant it quotes: a
    single apostrophe in UI copy would close the literal early and kill the whole
    script. :func:`json.dumps` produces a correctly escaped (ASCII-only) literal; ``<``
    is additionally escaped so no value can close the enclosing ``<script>`` element.
    """

    return json.dumps(value).replace("<", "\\u003c")


def _round1(value: float) -> float:
    # Round half up to one decimal. Python's ``:.1f`` rounds half-even and JS's
    # ``toFixed`` rounds half-up, so both sides round explicitly with the same IEEE
    # arithmetic (see ``JS_FORMAT_BYTES``) to stay byte-identical.
    return math.floor(value * 10 + 0.5) / 10


def _fmt_bytes(num_bytes: object) -> str:
    """A byte count in the largest binary unit that keeps it under 1024 (one decimal),
    or whole bytes below 1 KiB: ``0 B``, ``50.0 MiB``, ``54.5 GiB``. Non-numeric or
    non-finite input renders ``?``."""

    try:
        value = float(num_bytes)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "?"
    if not math.isfinite(value):
        return "?"
    if abs(value) < 1024:
        return f"{int(value)} B"
    for index, unit in enumerate(_BYTE_UNITS):
        value /= 1024
        rounded = _round1(value)
        if index == len(_BYTE_UNITS) - 1 or abs(rounded) < 1024:
            return f"{rounded:.1f} {unit}"
    raise AssertionError("unreachable")  # pragma: no cover


#: The JS twin of :func:`_fmt_bytes`, a self-contained ``function fb(b)`` for inline
#: scripts. Must produce exactly the Python output for the same integer input.
JS_FORMAT_BYTES = (
    "function fb(b){"
    "if(!isFinite(b))return '?';"
    "if(Math.abs(b)<1024)return (b<0?Math.ceil(b):Math.floor(b))+' B';"
    "var u=['KiB','MiB','GiB','TiB'],v=b;"
    "for(var i=0;i<u.length;i++){"
    "v=v/1024;var r=Math.floor(v*10+0.5)/10;"
    "if(i===u.length-1||Math.abs(r)<1024){return r.toFixed(1)+' '+u[i];}}"
    "}"
)


def _utc_stamp(epoch: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(epoch))
    except (OverflowError, OSError, ValueError):
        return str(epoch)


def _number(value: object) -> Optional[float]:
    """``value`` as a float when it is a real number (not a bool), else ``None``."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _stamp(value: object, missing: str = "—") -> str:
    """:func:`_utc_stamp` of a stored epoch, or ``missing`` when it is not a number."""

    number = _number(value)
    return missing if number is None else _utc_stamp(number)


def _tag(text: object, css: str) -> str:
    return f'<span class="tag {css}">{_esc(text)}</span>'


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _render_messages(messages: Optional[list], css_class: str) -> str:
    if not messages:
        return ""
    return "".join(f'<div class="{css_class}">{_esc(m)}</div>' for m in messages)


def _path_html(path: object) -> str:
    """A demoted file path: monospace and muted. A long path shows middle-truncated
    inside a no-JS ``<details>`` that expands to the full path on tap, click or keyboard
    (and on hover via ``title``); the JSON API always carries it whole."""

    text = str(path)
    if len(text) <= _PATH_DISPLAY_MAX:
        return f'<code class="path">{_esc(text)}</code>'
    head = text[: _PATH_DISPLAY_MAX // 3]
    tail = text[-(_PATH_DISPLAY_MAX - len(head) - 1):]
    return (
        f'<details class="path"><summary title="{_esc(text)}"><code class="path">'
        f"{_esc(head)}&hellip;{_esc(tail)}</code></summary>"
        f'<code class="path">{_esc(text)}</code></details>'
    )


def _tiles(tiles: Sequence[Tuple[str, object, str]]) -> str:
    """A row of stat tiles from ``(label, value, css modifier)`` triples. The first
    tile with the ``primary`` modifier gets the display-size figure."""

    cells = "".join(
        f'<div class="tile{(" " + css) if css else ""}"><div class="n">{_esc(value)}</div>'
        f'<div class="l">{_esc(label)}</div></div>'
        for label, value, css in tiles
    )
    return f'<div class="totals">{cells}</div>'


def _stat_line(
    items: Sequence[Tuple[str, object]], *, css: str = "statline", lead: str = ""
) -> str:
    """Secondary figures as one compact ``label value · label value`` line, optionally
    introduced by a small-caps ``lead`` label."""

    parts: List[str] = [
        f'<span>{_esc(label)} <span class="num">{_esc(value)}</span></span>' for label, value in items
    ]
    head = f'<span class="label">{_esc(lead)}</span> ' if lead else ""
    return f'<p class="{css}">{head}{" &middot; ".join(parts)}</p>'
