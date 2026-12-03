"""The web package's shared shell (#115): navigation, byte formatting, tile hierarchy,
and the byte-stable JSON API contract the package split must not move."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from unraid_cache_cleaner.logbuffer import RingBufferHandler  # noqa: E402
from unraid_cache_cleaner.web import (  # noqa: E402
    DuplicateReportServer,
    DuplicateReportViewer,
    OperationsViewer,
    render_actions_html,
    render_report_html,
)
from unraid_cache_cleaner.web.components import JS_FORMAT_BYTES, _fmt_bytes, _path_html  # noqa: E402
from unraid_cache_cleaner.web.server import NAV_ENTRIES  # noqa: E402
from unraid_cache_cleaner.web.pages.duplicates import _INLINE_SCRIPT  # noqa: E402
from unraid_cache_cleaner.web_rescan import ReportRescanService  # noqa: E402

import test_web_actions as wa  # noqa: E402

GiB = 1024 ** 3
NODE = shutil.which("node")


def _fetch(url: str, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        with err:
            return err.code, err.read()


@contextmanager
def _serve_viewer(viewer, **kwargs):
    server = DuplicateReportServer("127.0.0.1", 0, viewer, **kwargs)
    server.start_background()
    try:
        yield f"http://127.0.0.1:{server.port}"
    finally:
        server.shutdown()


def _nav_links(html: str) -> list:
    nav = re.search(r'<nav aria-label="Pages">(.*?)</nav>', html, re.S)
    assert nav is not None, "page has no nav shell"
    return re.findall(r'<a href="([^"]+)"( aria-current="page")?>', nav.group(1))


def _active(html: str) -> list:
    return [href for href, current in _nav_links(html) if current]


# --------------------------------------------------------------------------- #
# Byte-stable JSON API (regression contract)                                   #
# --------------------------------------------------------------------------- #

class ApiByteStabilityTests(unittest.TestCase):
    """Literal bodies captured from the pre-split ``web.py``; a key-order, escaping, or
    whitespace drift fails here even where a decoded-JSON assertion would pass."""

    REPORT = {
        "generated_at": 1.5,
        "totals": {"reclaimable_bytes": 52428800},
        "groups": [{"title": "Amélie — <x>", "copies": []}],
        "plex_url": "http://p",
    }
    ROWS = [{
        "action": "web-reclaim:filesystem", "status": "deleted", "size": 52428800,
        "path": "/m/Amélie.mkv", "message": "ok", "occurred_at": 100.0,
    }]

    def _body(self, report, history, path):
        viewer = DuplicateReportViewer(lambda: report, action_history=history)
        with _serve_viewer(viewer) as base:
            return _fetch(base + path)

    def test_report_api_populated(self) -> None:
        self.assertEqual(
            self._body(self.REPORT, None, "/api/report"),
            (200, b'{"available": true, "report": {"generated_at": 1.5, "groups": [{"copies": [], '
                  b'"title": "Am\\u00e9lie \\u2014 <x>"}], "plex_url": "http://p", "totals": '
                  b'{"reclaimable_bytes": 52428800}}}'),
        )

    def test_report_api_unavailable(self) -> None:
        self.assertEqual(self._body(None, None, "/api/report"), (200, b'{"available": false, "report": null}'))

    def test_actions_api_populated_empty_and_unavailable(self) -> None:
        self.assertEqual(
            self._body(None, lambda: self.ROWS, "/api/actions"),
            (200, b'{"actions": [{"action": "web-reclaim:filesystem", "message": "ok", '
                  b'"occurred_at": 100.0, "path": "/m/Am\\u00e9lie.mkv", "size": 52428800, '
                  b'"status": "deleted"}], "available": true}'),
        )
        self.assertEqual(self._body(None, lambda: [], "/api/actions"), (200, b'{"actions": [], "available": true}'))
        self.assertEqual(self._body(None, None, "/api/actions"), (200, b'{"actions": [], "available": false}'))

    def test_auth_denied_bodies(self) -> None:
        viewer = DuplicateReportViewer(lambda: self.REPORT, action_history=lambda: [])
        with _serve_viewer(viewer, report_auth=True, history_auth=True) as base:
            self.assertEqual(_fetch(base + "/api/report"), (403, b'{"message": "report requires authentication"}'))
            self.assertEqual(
                _fetch(base + "/api/actions"), (403, b'{"message": "action history requires authentication"}')
            )


# --------------------------------------------------------------------------- #
# Navigation shell                                                             #
# --------------------------------------------------------------------------- #

class NavShellTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _rescan(self):
        return ReportRescanService(lambda: None, Path(self._tmp.name) / "r.lock", spawn=lambda t: t())

    @contextmanager
    def _full_server(self, *, rescan=True, operations=None):
        payload = wa._untracked_payload()
        service = wa._service(payload)
        viewer = DuplicateReportViewer(
            lambda: payload,
            actions_enabled=True,
            rescan_enabled=rescan,
            action_history=lambda: [],
        )
        with _serve_viewer(
            viewer,
            reclaim_service=service,
            rescan_service=self._rescan() if rescan else None,
            operations=operations,
        ) as base:
            yield base

    def test_every_registered_page_marks_itself_active(self) -> None:
        registered = [entry.path for entry in NAV_ENTRIES]
        self.assertEqual(
            registered, ["/", "/actions", "/actions/rescan", "/cleanup", "/extraction", "/logs"]
        )
        auth = {"X-Action-Token": "tok"}
        operations = OperationsViewer(extract_enabled=True, log_buffer=RingBufferHandler(10))
        with self._full_server(operations=operations) as base:
            pages = {path: _fetch(base + path, auth) for path in registered + ["/index.html"]}
        for path, (status, body) in pages.items():
            html = body.decode("utf-8")
            with self.subTest(path=path):
                self.assertEqual(status, 200)
                self.assertEqual([href for href, _ in _nav_links(html)], registered)
                self.assertEqual(_active(html), ["/" if path == "/index.html" else path])

    def test_locked_pages_mark_the_requested_page(self) -> None:
        payload = wa._untracked_payload()
        service = wa._service(payload)
        viewer = DuplicateReportViewer(lambda: payload, actions_enabled=True, action_history=lambda: [])
        with _serve_viewer(
            viewer, reclaim_service=service, rescan_service=self._rescan(), report_auth=True, history_auth=True
        ) as base:
            for path, active in (("/", "/"), ("/index.html", "/"), ("/actions", "/actions"), ("/actions/rescan", "/actions/rescan")):
                status, body = _fetch(base + path)
                with self.subTest(path=path):
                    self.assertEqual(status, 403)
                    self.assertEqual(_active(body.decode("utf-8")), [active])

    def test_post_refusals_keep_the_server_nav_and_active_page(self) -> None:
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        with self._full_server() as base:
            cases = {
                "history unlock, wrong token": (wa._post(base + "/actions/unlock", b"next=/actions&token=bad", form), "/actions"),
                "report unlock, wrong token": (wa._post(base + "/actions/unlock", b"next=/&token=bad", form), "/"),
                "rescan form, wrong token": (wa._post(base + "/actions/rescan", b"token=bad", form), "/actions/rescan"),
            }
            cross = wa._post(base + "/actions/preview", b"", {**form, "Origin": "http://evil.example"})
        for name, ((status, body), active) in cases.items():
            with self.subTest(name):
                self.assertEqual(status, 403)
                self.assertEqual(_active(body.decode("utf-8")), [active])
        self.assertEqual(cross[0], 403)
        self.assertEqual([href for href, _ in _nav_links(cross[1].decode("utf-8"))], ["/", "/actions", "/actions/rescan"])

    def test_regeneration_unlock_returns_to_the_status_page(self) -> None:
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        with self._full_server() as base:
            _, locked = _fetch(base + "/actions/rescan")
            bad = wa._post(base + "/actions/unlock", b"next=/actions/rescan&token=bad", form)
            good = wa._post_noredirect(base + "/actions/unlock", b"next=/actions/rescan&token=tok", form)
        self.assertIn('name="next" value="/actions/rescan"', locked.decode("utf-8"))
        self.assertEqual(_active(bad[1].decode("utf-8")), ["/actions/rescan"])
        self.assertIn('name="next" value="/actions/rescan"', bad[1].decode("utf-8"))
        self.assertEqual(good[0], 303)
        self.assertEqual(good[1].get("Location"), "/actions/rescan")

    def test_500_after_rescan_grant_drops_connect_src(self) -> None:
        from unittest import mock

        payload = wa._untracked_payload()
        service = wa._service(payload)
        rescan = ReportRescanService(lambda: None, Path(self._tmp.name) / "r2.lock", spawn=lambda t: None)
        rescan.trigger()  # spawn never runs it, so the scan stays in flight
        viewer = DuplicateReportViewer(lambda: payload, actions_enabled=True, rescan_enabled=True)
        with mock.patch(
            "unraid_cache_cleaner.web.server.render_rescan_status_html", side_effect=RuntimeError("boom")
        ), self.assertLogs("unraid_cache_cleaner.web.server", level="ERROR"):
            with _serve_viewer(viewer, reclaim_service=service, rescan_service=rescan, inline_script=True) as base:
                request = urllib.request.Request(base + "/actions/rescan", headers={"X-Action-Token": "tok"})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=5)
        with caught.exception as err:
            self.assertEqual(err.code, 500)
            csp = err.headers.get("Content-Security-Policy")
        self.assertNotIn("connect-src", csp)
        self.assertNotIn("script-src", csp)

    def test_rejected_rescan_post_unlocks_back_to_the_report(self) -> None:
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        with self._full_server() as base:
            _, body = wa._post(base + "/actions/rescan", b"token=bad", form)
        self.assertIn('name="next" value="/"', body.decode("utf-8"))

    def test_reclaim_result_survives_a_failing_nav_predicate(self) -> None:
        payload = wa._untracked_payload()
        service = wa._service(payload)

        class Broken(DuplicateReportViewer):
            @property
            def has_history(self) -> bool:
                raise RuntimeError("boom")

        with _serve_viewer(Broken(lambda: payload, actions_enabled=True), reclaim_service=service) as base:
            status, body = wa._post(
                base + "/actions/reclaim",
                b"token=tok&report_generated_at=" + str(payload["generated_at"]).encode(),
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
        self.assertEqual(status, 200)
        self.assertIn(b"Reclaim result", body)

    def test_failing_nav_predicate_degrades_to_brand_only(self) -> None:
        class Broken(DuplicateReportViewer):
            @property
            def has_history(self) -> bool:
                raise RuntimeError("boom")

        with self.assertLogs("unraid_cache_cleaner.web.server", level="WARNING"):
            with _serve_viewer(Broken(lambda: None)) as base:
                status, body = _fetch(base + "/")
        self.assertEqual(status, 200)
        self.assertEqual(_nav_links(body.decode("utf-8")), [])

    def test_direct_viewer_calls_derive_nav_from_their_own_wiring(self) -> None:
        viewer = DuplicateReportViewer(lambda: None, action_history=lambda: [], rescan_enabled=True)
        expected = ["/", "/actions", "/actions/rescan"]
        self.assertEqual([href for href, _ in _nav_links(viewer.render_html())], expected)
        self.assertEqual(_active(viewer.render_actions_html()), ["/actions"])
        plain = DuplicateReportViewer(lambda: None)
        self.assertEqual([href for href, _ in _nav_links(plain.render_html())], ["/"])

    def test_show_history_link_keyword_still_supported(self) -> None:
        html = render_report_html(None, show_history_link=True)
        self.assertEqual([href for href, _ in _nav_links(html)], ["/", "/actions"])

    def test_false_predicate_hides_entry_but_not_route(self) -> None:
        with self._full_server(rescan=False) as base:
            _, body = _fetch(base + "/")
            status, _ = _fetch(base + "/actions/rescan", {"X-Action-Token": "tok"})
        self.assertEqual([href for href, _ in _nav_links(body.decode("utf-8"))], ["/", "/actions"])
        self.assertEqual(status, 404)  # unchanged: no rescan service is a 404, nav or not

    def test_plain_viewer_shows_only_duplicates(self) -> None:
        with _serve_viewer(DuplicateReportViewer(lambda: None)) as base:
            _, body = _fetch(base + "/")
        self.assertEqual(_nav_links(body.decode("utf-8")), [("/", ' aria-current="page"')])

    def test_rejected_host_page_lists_no_pages(self) -> None:
        with _serve_viewer(DuplicateReportViewer(lambda: None, action_history=lambda: [])) as base:
            status, body = _fetch(base + "/", {"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(_nav_links(body.decode("utf-8")), [])

    def test_pure_renderers_default_to_base_nav(self) -> None:
        self.assertEqual(_active(render_report_html(None)), ["/"])
        self.assertEqual(_nav_links(render_actions_html(None)), [("/", "")])


# --------------------------------------------------------------------------- #
# Byte formatting                                                              #
# --------------------------------------------------------------------------- #

#: (bytes, expected) — unit boundaries, the issue's examples, and a round-half case
#: (1.25 MiB) where Python's half-even ``:.1f`` and JS ``toFixed`` would disagree.
FORMAT_CASES = (
    (0, "0 B"),
    (1, "1 B"),
    (1023, "1023 B"),
    (1024, "1.0 KiB"),
    (1048524, "1023.9 KiB"),
    (1048575, "1.0 MiB"),
    (1310720, "1.3 MiB"),
    (52428800, "50.0 MiB"),
    (58562452889, "54.5 GiB"),
    (8 * GiB, "8.0 GiB"),
    (3 * 1024 ** 4, "3.0 TiB"),
    (5000 * 1024 ** 4, "5000.0 TiB"),
)


class ByteFormatTests(unittest.TestCase):
    def test_python_formatter(self) -> None:
        for value, expected in FORMAT_CASES:
            with self.subTest(value=value):
                self.assertEqual(_fmt_bytes(value), expected)

    def test_long_path_expands_without_script(self) -> None:
        short = "/m/a.mkv"
        self.assertEqual(_path_html(short), '<code class="path">/m/a.mkv</code>')
        long_path = "/mnt/user/media/movies/" + "x" * 80 + "/Film.2160p.mkv"
        html = _path_html(long_path)
        self.assertIn("<details", html)
        self.assertIn("&hellip;", html)
        self.assertIn(f'<code class="path">{long_path}</code></details>', html)
        # The summary stays rendered when open, so it remains the collapse control.
        from unraid_cache_cleaner.web.layout import _STYLE
        self.assertNotIn("[open] summary { display: none", _STYLE)

    def test_non_numeric_is_question_mark(self) -> None:
        for value in (None, "abc", float("nan"), float("inf")):
            self.assertEqual(_fmt_bytes(value), "?")

    def test_history_row_shows_adaptive_unit(self) -> None:
        html = render_actions_html([{
            "action": "web-reclaim:filesystem", "status": "deleted", "size": 52428800,
            "path": "/m/a.mkv", "message": "", "occurred_at": 100.0,
        }])
        self.assertIn("50.0 MiB", html)
        self.assertNotIn("0.0 GiB", html)

    @unittest.skipUnless(NODE, "node is not installed")
    def test_js_formatter_matches_python(self) -> None:
        values = [value for value, _ in FORMAT_CASES]
        script = JS_FORMAT_BYTES + f"console.log(JSON.stringify({json.dumps(values)}.map(fb)));"
        out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [expected for _, expected in FORMAT_CASES])

    @unittest.skipUnless(NODE, "node is not installed")
    def test_select_all_script_live_total(self) -> None:
        # Execute the emitted enhancement script against a minimal DOM: select a
        # 50 MiB copy, then select-all, then clear.
        harness = """
        function box(bytes){var l={};return {checked:false,getAttribute:function(){return String(bytes);},
          addEventListener:function(e,f){l[e]=f;},fire:function(){l.change();}};}
        var boxes=[box(52428800), box(1073741824)];
        var all=box(0), out={textContent:''};
        var form={querySelectorAll:function(){return boxes;}};
        var document={querySelector:function(){return form;},
          getElementById:function(id){return id==='ucc-select-all'?all:out;}};
        var seen=[out.textContent];
        """ + _INLINE_SCRIPT + """
        seen.push(out.textContent);
        boxes[0].checked=true; boxes[0].fire(); seen.push(out.textContent);
        all.checked=true; all.fire(); seen.push(out.textContent);
        all.checked=false; all.fire(); seen.push(out.textContent);
        console.log(JSON.stringify(seen));
        """
        out = subprocess.run([NODE, "-e", harness], capture_output=True, text=True, check=True).stdout
        self.assertEqual(
            json.loads(out),
            ["", "0 selected · 0 B", "1 selected · 50.0 MiB",
             "2 selected · 1.0 GiB", "0 selected · 0 B"],
        )


# --------------------------------------------------------------------------- #
# Tile hierarchy                                                               #
# --------------------------------------------------------------------------- #

def _report(**totals) -> dict:
    base = {
        "duplicate_group_count": 2,
        "reclaimable_bytes": 8 * GiB,
        "reclaimable_bytes_keep_smallest": 4 * GiB,
        "mismatch_count": 1,
        "arr_tracked_reclaimable_count": 1,
    }
    base.update(totals)
    return {"generated_at": 1.0, "arr_enabled": True, "totals": base, "groups": []}


_ZERO_HASH = {
    "hash_confirmed_count": 0,
    "hash_sample_match_count": 0,
    "different_content_count": 0,
    "hash_unhashable_count": 0,
    "hash_redundant_upgrade_count": 0,
}


class TileHierarchyTests(unittest.TestCase):
    def test_at_most_three_tiles_with_reclaimable_primary(self) -> None:
        html = render_report_html(_report(**{**_ZERO_HASH, "hash_sample_match_count": 2}))
        self.assertEqual(html.count('<div class="tile'), 3)
        self.assertIn('<div class="tile primary"><div class="n">8.0 GiB</div><div class="l">Reclaimable</div>', html)
        self.assertIn("Reclaimable (keep smallest)", html)
        self.assertIn("*arr-tracked reclaimable", html)

    def test_all_zero_hash_counters_collapse_to_one_line(self) -> None:
        html = render_report_html(_report(**_ZERO_HASH))
        self.assertEqual(html.count('class="diag"'), 1)
        self.assertIn("all counters 0", html)
        self.assertNotIn(" ran ", html)
        for label in ("Hash-confirmed", "Sample-match", "Unhashable", "Redundant in upgrades"):
            self.assertNotIn(label, html)

    def test_mixed_hash_counters_stay_labeled(self) -> None:
        html = render_report_html(_report(**{**_ZERO_HASH, "different_content_count": 1}))
        self.assertEqual(html.count('class="diag"'), 1)
        self.assertIn('Hash-confirmed <span class="num">0</span>', html)
        self.assertIn('Different content (excluded) <span class="num">1</span>', html)

    def test_hash_off_report_has_no_hash_line(self) -> None:
        html = render_report_html(_report())
        self.assertNotIn('class="diag"', html)
        self.assertNotIn("Content hash", html)


if __name__ == "__main__":
    unittest.main()
