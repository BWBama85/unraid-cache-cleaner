"""The cleanup (#116), extraction (#117) and logs (#118) pages, their read-only state
readers, the log buffer, and the atomic run-report writer."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from unraid_cache_cleaner import cli, fileio, logbuffer  # noqa: E402
from unraid_cache_cleaner.logbuffer import RingBufferHandler  # noqa: E402
from unraid_cache_cleaner.models import ActionRecord, FileRecord  # noqa: E402
from unraid_cache_cleaner.state import (  # noqa: E402
    CLAIM_TTL_SECONDS,
    CleanupStateReader,
    ExtractionLedgerReader,
    StateStore,
)
from unraid_cache_cleaner.web import DuplicateReportServer, DuplicateReportViewer, OperationsViewer  # noqa: E402
from unraid_cache_cleaner.web.operations import RunReportReader  # noqa: E402

import test_extractor as tx  # noqa: E402
import test_web_actions as wa  # noqa: E402
from unraid_cache_cleaner.extractor import FUTURE_MTIME_MESSAGE, Extractor  # noqa: E402

NOW = 1_800_000_000.0
GRACE = 3600
MIN_AGE = 600
PROTECT = 86400


def _fetch(url: str, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as err:
        with err:
            return err.code, err.headers, err.read()


def _nav_paths(html: str) -> list:
    import re

    nav = re.search(r'<nav aria-label="Pages">(.*?)</nav>', html, re.S)
    return re.findall(r'<a href="([^"]+)"', nav.group(1)) if nav else []


@contextmanager
def _serve(operations, **kwargs):
    viewer = kwargs.pop("viewer", None) or DuplicateReportViewer(lambda: None)
    server = DuplicateReportServer("127.0.0.1", 0, viewer, operations=operations, **kwargs)
    server.start_background()
    try:
        yield f"http://127.0.0.1:{server.port}"
    finally:
        server.shutdown()


@contextmanager
def _fifo_writer(fifo: Path, data: str, wait_for=None):
    """A daemon thread writing ``data`` into ``fifo``, which blocks until a reader opens it.
    ``wait_for`` (a list) delays the open until something is appended to it. On exit a
    still-blocked writer is released by opening the FIFO for reading, so a failed assertion
    can never leave the suite hanging."""

    attempted = threading.Event()

    def write() -> None:
        while wait_for is not None and not wait_for:
            __import__("time").sleep(0.01)
        attempted.set()
        fifo.write_text(data)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    try:
        if wait_for is None:
            attempted.wait(5)
        yield writer
    finally:
        if writer.is_alive():
            try:
                fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                writer.join(2)
                os.close(fd)
            except OSError:
                pass
        writer.join(2)


class _Tmp(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "state.sqlite3"

    def store(self) -> StateStore:
        store = StateStore(self.db)
        self.addCleanup(store._connection.close)
        return store


# --------------------------------------------------------------------------- #
# #116 cleanup                                                                 #
# --------------------------------------------------------------------------- #

class CleanupTests(_Tmp):
    REPORT = {
        "started_at": NOW - 30, "finished_at": NOW - 10, "dry_run": True, "watch_roots": ["/data"],
        "torrent_count": 4, "protected_dir_count": 2, "tracked_file_count": 9, "scanned_file_count": 12,
        "orphan_candidate_count": 3, "eligible_count": 1, "actions": [], "warnings": ["w <b>"], "errors": [],
    }

    def _seed(self) -> None:
        store = self.store()
        store.sync_candidates(
            {
                Path("/data/ready.mkv"): FileRecord(Path("/data/ready.mkv"), 10, NOW - MIN_AGE),
                Path("/data/young.mkv"): FileRecord(Path("/data/young.mkv"), 20, NOW - 60),
                Path("/data/future.mkv"): FileRecord(Path("/data/future.mkv"), 30, NOW + 5000),
            },
            NOW - GRACE,
        )
        store.record_actions(
            [
                ActionRecord(Path("/data/old.mkv"), "delete", "would_delete", 5, "dry-run mode"),
                ActionRecord(Path("/data/a.rar"), "extract", "extracted", 0, "ok"),
                ActionRecord(Path("/data/b.rar"), "extract", "skipped_present", 0, "already extracted"),
                ActionRecord(Path("/m/x.mkv"), "web-reclaim:filesystem", "deleted", 7, "ok"),
            ],
            NOW - 20,
        )
        (self.dir / "last-run.json").write_text(json.dumps(self.REPORT))

    def _ops(self, now: float = NOW) -> OperationsViewer:
        return OperationsViewer(
            report=RunReportReader(self.dir / "last-run.json"),
            cleanup_state=CleanupStateReader(self.db),
            orphan_grace_seconds=GRACE,
            min_file_age_seconds=MIN_AGE,
            clock=lambda: now,
        )

    def test_api_returns_summary_candidates_timers_and_cleaner_actions(self) -> None:
        self._seed()
        with _serve(self._ops()) as base:
            status, _, body = _fetch(base + "/api/cleanup")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["available"])
        self.assertTrue(payload["state_available"])
        self.assertEqual(payload["report"]["eligible_count"], 1)
        by_path = {c["path"]: c for c in payload["candidates"]}
        self.assertTrue(by_path["/data/ready.mkv"]["eligible"])
        self.assertEqual(by_path["/data/young.mkv"]["age_remaining_seconds"], MIN_AGE - 60)
        self.assertFalse(by_path["/data/young.mkv"]["eligible"])
        self.assertTrue(by_path["/data/future.mkv"]["future_mtime"])
        self.assertEqual(by_path["/data/future.mkv"]["eligible_at"], NOW + 5000 + MIN_AGE)
        actions = [(a["action"], a["status"]) for a in payload["actions"]]
        self.assertIn(("delete", "would_delete"), actions)
        self.assertIn(("extract", "extracted"), actions)
        self.assertIn(("extract", "skipped_present"), actions)
        self.assertFalse(any(a.startswith("web-reclaim:") for a, _ in actions))

    def test_a_negative_minimum_age_is_not_called_never_eligible(self) -> None:
        store = self.store()
        store.sync_candidates(
            {
                Path("/data/f"): FileRecord(Path("/data/f"), 1, NOW + 30),
                Path("/data/g"): FileRecord(Path("/data/g"), 1, NOW + 90),
            },
            NOW - GRACE,
        )
        ops = OperationsViewer(
            cleanup_state=CleanupStateReader(self.db), orphan_grace_seconds=GRACE, min_file_age_seconds=-60,
            clock=lambda: NOW,
        )
        rows = {r["path"]: r for r in ops.cleanup_api()["candidates"]}
        # 30 s ahead is eligible now; 90 s ahead becomes eligible in 30 s, mtime still ahead.
        self.assertEqual((rows["/data/f"]["eligible"], rows["/data/f"]["future_mtime_blocks"]), (True, False))
        self.assertEqual((rows["/data/g"]["eligible"], rows["/data/g"]["future_mtime_blocks"]), (False, False))
        self.assertEqual(rows["/data/g"]["eligible_at"], NOW + 30)
        eligible = store.get_eligible_candidates(NOW, orphan_grace_seconds=GRACE, min_file_age_seconds=-60)
        self.assertEqual([c.path for c in eligible], [Path("/data/f")])
        later = store.get_eligible_candidates(NOW + 30, orphan_grace_seconds=GRACE, min_file_age_seconds=-60)
        self.assertIn(Path("/data/g"), [c.path for c in later])
        html = ops.render_cleanup_html()
        self.assertIn("passes at the file&#x27;s mtime plus", html)
        self.assertIn("MIN_FILE_AGE_SECONDS</code> = -60 s", html)
        self.assertNotIn("never eligible", html)
        self.assertIn("future mtime", html)
        import re

        rows_html = {m.group(1): m.group(0) for m in re.finditer(r"<tr><td>.*?(/data/[fg]).*?</tr>", html)}
        self.assertIn("eligible 2027-01-15 08:00:30", rows_html["/data/g"])  # its real eligibility time
        self.assertIn("eligible since 2027-01-15 08:00:00", rows_html["/data/f"])
        self.assertIn("at least -1m 0s old", html)

    def test_grace_and_age_thresholds_match_the_deletion_query(self) -> None:
        store = self.store()
        store.sync_candidates({Path("/data/x"): FileRecord(Path("/data/x"), 1, NOW - MIN_AGE)}, NOW - GRACE)
        exact = self._ops(NOW).cleanup_api()["candidates"][0]
        before = self._ops(NOW - 1).cleanup_api()["candidates"][0]
        self.assertTrue(exact["eligible"])
        self.assertFalse(before["eligible"])
        eligible = store.get_eligible_candidates(NOW, orphan_grace_seconds=GRACE, min_file_age_seconds=MIN_AGE)
        self.assertEqual([c.path for c in eligible], [Path("/data/x")])

    def test_html_renders_summary_candidates_and_escapes(self) -> None:
        self._seed()
        with _serve(self._ops()) as base:
            status, headers, body = _fetch(base + "/cleanup")
        html = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("w &lt;b&gt;", html)
        self.assertIn("future mtime — never eligible", html)
        self.assertIn("never eligible while its mtime is in the future", html)
        self.assertIn("/data/ready.mkv", html)
        self.assertIn("form-action 'none'", headers["Content-Security-Policy"])
        self.assertIn("as of 2027-01-15 08:00:00 UTC", html)

    def test_missing_report_and_db_render_empty_states(self) -> None:
        with _serve(self._ops()) as base:
            api = json.loads(_fetch(base + "/api/cleanup")[2])
            status, _, body = _fetch(base + "/cleanup")
        self.assertFalse(api["available"])
        self.assertFalse(api["state_available"])
        self.assertEqual(api["candidates"], [])
        self.assertEqual(status, 200)
        self.assertIn("No cleanup run recorded yet", body.decode("utf-8"))
        self.assertFalse(self.db.exists(), "a page load must never create the state DB")

    def test_report_without_db_and_db_without_report_are_independent(self) -> None:
        (self.dir / "last-run.json").write_text(json.dumps(self.REPORT))
        only_report = self._ops().cleanup_api()
        self.assertEqual(
            (only_report["available"], only_report["report_available"], only_report["state_available"]),
            (False, True, False),
        )
        (self.dir / "last-run.json").write_text("{torn")
        self.store().sync_candidates({Path("/data/x"): FileRecord(Path("/data/x"), 1, NOW)}, NOW)
        only_db = self._ops().cleanup_api()
        self.assertEqual(
            (only_db["available"], only_db["report_available"], only_db["state_available"]), (False, False, True)
        )
        self.assertEqual(len(only_db["candidates"]), 1)

    def test_a_malformed_report_is_unavailable_and_does_not_hide_the_database_half(self) -> None:
        from unraid_cache_cleaner.web import server

        self.store().sync_candidates({Path("/data/x"): FileRecord(Path("/data/x"), 1, NOW)}, NOW)
        config = mock.Mock(
            report_path=self.dir / "last-run.json", state_db_path=self.db, orphan_grace_seconds=GRACE,
            min_file_age_seconds=MIN_AGE, extract_enabled=False, extract_protect_seconds=PROTECT,
        )
        bad_reports = (
            json.dumps({"actions": 1, "watch_roots": 5}), "{}", json.dumps(dict(self.REPORT, eligible_count="1")),
            "[]", '{"started_at": 1', json.dumps(self.REPORT).replace(str(NOW - 10), "1e400"),
            json.dumps(dict(self.REPORT, actions=[{"path": "/d/a", "action": "delete", "status": "deleted",
                                                   "size": 1, "message": "MSG"}])).replace('"MSG"', "1e400"),
            json.dumps(dict(self.REPORT, actions=[{"path": "/d/a", "action": "delete", "status": "deleted",
                                                   "size": 10**400, "message": ""}])),
            "[" * 100000 + "]" * 100000,
        )
        for bad in bad_reports:
            with self.subTest(report=bad[:40]):
                (self.dir / "last-run.json").write_text(bad)
                # The production wiring, so a decode failure reads as malformed too.
                with _serve(server._default_operations(config)) as base:
                    raw = _fetch(base + "/api/cleanup")[2]
                    api = json.loads(raw, parse_constant=lambda name: self.fail(f"non-standard JSON {name}"))
                    html = _fetch(base + "/cleanup")[2].decode("utf-8")
                self.assertEqual(
                    (api["available"], api["report_available"], api["report_malformed"], api["report"]),
                    (False, False, True, None),
                )
                self.assertTrue(api["state_available"])
                self.assertIn("could not be read", html)
                self.assertIn("/data/x", html)
                self.assertNotIn("Last run started", html)

    def test_a_report_version_is_validated_once_even_under_concurrent_first_reads(self) -> None:
        from unraid_cache_cleaner.web import operations, server

        (self.dir / "last-run.json").write_text(json.dumps(self.REPORT))
        config = mock.Mock(
            report_path=self.dir / "last-run.json", state_db_path=self.db, orphan_grace_seconds=GRACE,
            min_file_age_seconds=MIN_AGE, extract_enabled=False, extract_protect_seconds=PROTECT,
        )
        with mock.patch.object(operations, "is_run_report", wraps=operations.is_run_report) as spy:
            ops = server._default_operations(config)
            start = threading.Barrier(8)
            results = []

            def read() -> None:
                start.wait(5)
                results.append(ops.cleanup_api()["report_available"])

            threads = [threading.Thread(target=read) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            for _ in range(3):
                results.append(ops.cleanup_api()["report_available"])
        self.assertEqual(results, [True] * 11)
        self.assertEqual(spy.call_count, 1)

    def test_a_failed_read_is_unreadable_and_retried(self) -> None:
        from unraid_cache_cleaner.web import operations

        report = self.dir / "last-run.json"
        report.write_text(json.dumps(self.REPORT))
        reader = RunReportReader(report)
        with mock.patch.object(operations.os, "fdopen", side_effect=OSError("I/O error")):
            self.assertEqual(reader(), ("unreadable", None))
        status, value = reader()  # same metadata, read again
        self.assertEqual((status, value["torrent_count"]), ("ok", 4))

    def test_a_report_this_process_cannot_read_is_unreadable_until_access_returns(self) -> None:
        report = self.dir / "last-run.json"
        report.write_text(json.dumps(self.REPORT))
        os.chmod(report, 0)
        self.addCleanup(os.chmod, report, 0o644)
        if os.access(report, os.R_OK):
            self.skipTest("running with privileges that ignore file modes")
        reader = RunReportReader(report)
        self.assertEqual(reader(), ("unreadable", None))
        payload = OperationsViewer(report=reader, clock=lambda: NOW).cleanup_api()
        self.assertEqual((payload["report_unreadable"], payload["report_available"]), (True, False))
        self.assertIn("cannot read it", OperationsViewer(report=reader, clock=lambda: NOW).render_cleanup_html())
        os.chmod(report, 0o644)
        self.assertEqual(reader()[0], "ok")

    def test_only_validated_report_fields_are_forwarded(self) -> None:
        extra = json.dumps(dict(self.REPORT, extra="EXTRA")).replace('"EXTRA"', "1e400")
        (self.dir / "last-run.json").write_text(extra)
        with _serve(self._ops()) as base:
            raw = _fetch(base + "/api/cleanup")[2]
        api = json.loads(raw, parse_constant=lambda name: self.fail(f"non-standard JSON {name}"))
        self.assertTrue(api["report_available"])
        self.assertNotIn("extra", api["report"])

    def test_grace_remaining_counts_down_to_the_grace_boundary(self) -> None:
        self.store().sync_candidates({Path("/data/new"): FileRecord(Path("/data/new"), 1, NOW - 10 * MIN_AGE)}, NOW - 100)
        with _serve(self._ops(NOW)) as base:
            (row,) = json.loads(_fetch(base + "/api/cleanup")[2])["candidates"]
        self.assertEqual((row["grace_remaining_seconds"], row["eligible"]), (GRACE - 100, False))
        (at_boundary,) = self._ops(NOW - 100 + GRACE).cleanup_api()["candidates"]
        self.assertEqual((at_boundary["grace_remaining_seconds"], at_boundary["eligible"]), (0, True))

    def test_report_actions_and_start_render_without_a_database(self) -> None:
        report = dict(
            self.REPORT,
            actions=[{"path": "/data/gone.mkv", "action": "delete", "status": "would_delete", "size": 5,
                      "message": "dry-run mode"}],
        )
        (self.dir / "last-run.json").write_text(json.dumps(report))
        html = self._ops().render_cleanup_html()
        self.assertIn("/data/gone.mkv", html)
        self.assertIn("would_delete", html)
        self.assertIn("started 2027-01-15 07:59:30", html)
        self.assertFalse(self.db.exists())

    def test_extract_sizes_in_both_cleanup_tables_tell_measured_zero_from_unknown(self) -> None:
        import re

        report = dict(self.REPORT, actions=[
            {"path": "/r/empty.rar", "action": "extract", "status": "deferred_incomplete", "size": 0,
             "message": "integrity", "observed_size": 0},
            {"path": "/r/gone.rar", "action": "extract", "status": "deferred_incomplete", "size": 0,
             "message": "stat failed", "observed_size": None},
        ])
        (self.dir / "last-run.json").write_text(json.dumps(report))
        self.store().record_actions(
            [
                ActionRecord(Path("/d/empty.rar"), "extract", "deferred_incomplete", 0, "integrity", observed_size=0),
                ActionRecord(Path("/d/gone.rar"), "extract", "deferred_incomplete", 0, "stat failed"),
            ],
            NOW - 1,
        )
        html = self._ops().render_cleanup_html()
        rows = {m.group(1): m.group(0) for m in re.finditer(r"<tr>(?:(?!</tr>).)*?(/[rd]/\w+\.rar)(?:(?!</tr>).)*</tr>", html)}
        for path in ("/r/empty.rar", "/d/empty.rar"):
            self.assertIn(">0 B<", rows[path])
        for path in ("/r/gone.rar", "/d/gone.rar"):
            self.assertIn(">—<", rows[path])

    def test_both_pages_show_the_thresholds_this_viewer_used(self) -> None:
        # A standalone viewer configured unlike the cleaner: the pages name the values they used.
        store = self.store()
        store.sync_candidates({Path("/data/x"): FileRecord(Path("/data/x"), 1, NOW - 10 * 3600)}, NOW - 8 * 3600)
        claim = store.claim_extraction(Path("/data/a.rar"), NOW - 100, size=5, mtime=NOW - 200)
        store.complete_extraction(Path("/data/a.rar"), [Path("/data/a/m.mkv")], NOW - 90, token=claim.token)
        ops = OperationsViewer(
            cleanup_state=CleanupStateReader(self.db), extraction_ledger=ExtractionLedgerReader(self.db),
            orphan_grace_seconds=6 * 3600, min_file_age_seconds=MIN_AGE, extract_enabled=True,
            extract_protect_seconds=7200, clock=lambda: NOW,
        )
        cleanup = ops.render_cleanup_html()
        self.assertIn("orphan for 6h 0m", cleanup)
        self.assertIn("standalone <code>web</code> viewer must be given the cleaner", cleanup)
        self.assertIn("<code>EXTRACT_PROTECT_SECONDS</code> = 7200 s", ops.render_extraction_html())
        # Shown with no rows at all, too.
        empty = OperationsViewer(extract_protect_seconds=7200, orphan_grace_seconds=88200, clock=lambda: NOW)
        self.assertIn("<code>EXTRACT_PROTECT_SECONDS</code> = 7200 s", empty.render_extraction_html())
        self.assertIn("ORPHAN_GRACE_SECONDS</code> = 88200 s", empty.render_cleanup_html())

    def test_exact_threshold_seconds_are_shown(self) -> None:
        self.store().sync_candidates({Path("/data/x"): FileRecord(Path("/data/x"), 1, NOW - 99999)}, NOW)
        ops = OperationsViewer(
            cleanup_state=CleanupStateReader(self.db), orphan_grace_seconds=88200, min_file_age_seconds=MIN_AGE,
            clock=lambda: NOW,
        )
        self.assertIn("ORPHAN_GRACE_SECONDS</code> = 88200 s", ops.render_cleanup_html())

    def test_a_read_overtaken_by_a_replacement_is_not_cached(self) -> None:
        from unraid_cache_cleaner.web import operations

        report = self.dir / "last-run.json"
        report.write_text('{"a": 1}')
        reader = RunReportReader(report)
        real_loads = operations.json.loads

        def loads_then_replace(text):
            replacement = self.dir / "next.json"
            replacement.write_text(json.dumps(dict(self.REPORT, torrent_count=22)))
            os.replace(replacement, report)  # the writer publishes a new version mid-read
            return real_loads(text)

        with mock.patch.object(operations.json, "loads", side_effect=loads_then_replace):
            self.assertEqual(reader(), ("malformed", None))  # the version it read
        status, value = reader()  # the current version, read now rather than the stale result
        self.assertEqual((status, value["torrent_count"]), ("ok", 22))

    def test_a_same_size_replacement_with_a_preserved_mtime_is_a_new_version(self) -> None:
        report = self.dir / "last-run.json"
        report.write_text(json.dumps(CleanupTests.REPORT))
        os.utime(report, (NOW, NOW))
        reader = RunReportReader(report)
        self.assertEqual(reader()[1]["torrent_count"], 4)
        replacement = self.dir / "next.json"
        replacement.write_text(json.dumps(dict(CleanupTests.REPORT, torrent_count=7)))
        os.utime(replacement, (NOW, NOW))
        self.assertEqual(replacement.stat().st_size, report.stat().st_size)
        os.replace(replacement, report)
        self.assertEqual(reader()[1]["torrent_count"], 7)

    def test_a_restored_report_with_an_earlier_mtime_is_read_and_cached(self) -> None:
        report = self.dir / "last-run.json"
        reader = RunReportReader(report)
        report.write_text(json.dumps(self.REPORT))
        os.utime(report, (NOW + 10, NOW + 10))
        self.assertEqual(reader()[0], "ok")
        report.write_text('{"a": 1}')  # restored from a backup, with an older mtime
        os.utime(report, (NOW, NOW))
        first = reader()
        self.assertEqual(first, ("malformed", None))
        self.assertIs(reader(), first, "the restored version is cached")

    def test_the_reader_logs_nothing_however_often_a_bad_report_is_polled(self) -> None:
        from unraid_cache_cleaner.web import operations

        (self.dir / "last-run.json").write_text("{torn")
        ops = self._ops()
        with mock.patch.object(operations.LOGGER, "warning") as warning:
            for _ in range(5):
                self.assertTrue(ops.cleanup_api()["report_malformed"])
        warning.assert_not_called()

    def test_every_candidate_is_reachable(self) -> None:
        records = {
            Path(f"/data/c{i:04d}"): FileRecord(Path(f"/data/c{i:04d}"), 1, NOW - MIN_AGE) for i in range(1001)
        }
        self.store().sync_candidates(records, NOW - GRACE)
        payload = self._ops().cleanup_api()
        self.assertEqual((payload["candidate_count"], len(payload["candidates"])), (1001, 1001))
        self.assertIn("/data/c1000", self._ops().render_cleanup_html())

    def test_the_reader_follows_the_database_file_at_its_path(self) -> None:
        self.store().sync_candidates({Path("/data/a"): FileRecord(Path("/data/a"), 1, NOW)}, NOW)
        reader = CleanupStateReader(self.db)
        self.assertEqual([c["path"] for c in reader()["candidates"]], ["/data/a"])
        aside = self.dir / "aside.sqlite3"
        os.replace(self.db, aside)
        self.assertIsNone(reader(), "a database moved aside reads as unavailable")
        replacement = StateStore(self.db)
        replacement.sync_candidates({Path("/data/b"): FileRecord(Path("/data/b"), 1, NOW)}, NOW)
        replacement._connection.close()
        self.assertEqual([c["path"] for c in reader()["candidates"]], ["/data/b"])

    def test_a_database_swapped_in_during_the_open_is_not_cached_as_the_old_one(self) -> None:
        from unraid_cache_cleaner import state

        self.store().sync_candidates({Path("/data/a"): FileRecord(Path("/data/a"), 1, NOW)}, NOW)
        other = self.dir / "other.sqlite3"
        other_store = StateStore(other)
        other_store.sync_candidates({Path("/data/b"): FileRecord(Path("/data/b"), 1, NOW)}, NOW)
        other_store._connection.close()
        aside = self.dir / "aside.sqlite3"
        real_connect = state.sqlite3.connect
        swapped = []

        def swap_then_connect(*args, **kwargs):
            if not swapped:
                os.replace(self.db, aside)  # A moves aside and B takes its path mid-open
                os.replace(other, self.db)
                swapped.append(True)
            return real_connect(*args, **kwargs)

        reader = CleanupStateReader(self.db)
        with mock.patch.object(state.sqlite3, "connect", side_effect=swap_then_connect):
            first = reader()
        self.assertIsNone(first, "a database that changed during the open is not served or cached")
        os.replace(self.db, other)  # B leaves, A is restored
        os.replace(aside, self.db)
        self.assertEqual([c["path"] for c in reader()["candidates"]], ["/data/a"])

    def test_a_fifo_at_the_database_path_reads_as_unavailable_without_blocking(self) -> None:
        os.mkfifo(self.db)
        started = __import__("time").monotonic()
        self.assertIsNone(CleanupStateReader(self.db)())
        self.assertFalse(ExtractionLedgerReader(self.db).has_ledger_rows())
        self.assertLess(__import__("time").monotonic() - started, 2)
        ops = OperationsViewer(extraction_has_rows=ExtractionLedgerReader(self.db).has_ledger_rows)
        self.assertFalse(ops.extraction_visible())

    def test_corrupt_db_reads_as_unavailable(self) -> None:
        self.db.write_bytes(b"not a sqlite database" * 100)
        self.assertIsNone(CleanupStateReader(self.db)())
        self.assertIsNone(ExtractionLedgerReader(self.db)())
        self.assertFalse(ExtractionLedgerReader(self.db).has_ledger_rows())

    def test_a_failed_open_closes_its_connection(self) -> None:
        from unraid_cache_cleaner import state

        self.db.write_bytes(b"not a sqlite database" * 100)
        opened = []
        real_connect = state.sqlite3.connect

        def tracking_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        reader = CleanupStateReader(self.db)
        with mock.patch.object(state.sqlite3, "connect", side_effect=tracking_connect):
            for _ in range(3):
                self.assertIsNone(reader())
        self.assertEqual(len(opened), 3)
        for conn in opened:
            with self.assertRaises(state.sqlite3.ProgrammingError):  # closed
                conn.execute("SELECT 1")

    def test_report_auth_gates_page_and_api(self) -> None:
        self._seed()
        service = wa._service(wa._untracked_payload())
        with _serve(self._ops(), reclaim_service=service, report_auth=True) as base:
            page = _fetch(base + "/cleanup")
            api = _fetch(base + "/api/cleanup")
            head = urllib.request.urlopen(
                urllib.request.Request(base + "/api/cleanup", method="HEAD", headers={"X-Action-Token": "tok"}),
                timeout=5,
            )
            ok = _fetch(base + "/api/cleanup", {"X-Action-Token": "tok"})
        self.assertEqual(page[0], 403)
        self.assertIn('name="next" value="/cleanup"', page[2].decode("utf-8"))
        self.assertEqual(api[:1] + (api[2],), (403, b'{"message": "this view requires authentication"}'))
        self.assertEqual(head.status, 200)
        self.assertEqual(ok[0], 200)

    def test_gate_runs_before_any_read(self) -> None:
        reads = []

        def spy():
            reads.append(1)
            return None

        def has_rows():
            reads.append("nav")
            return True

        ops = OperationsViewer(
            report=spy, cleanup_state=spy, extraction_ledger=spy, extraction_has_rows=has_rows, extract_enabled=False
        )
        with _serve(ops, report_auth=True) as base:
            for path in ("/cleanup", "/api/cleanup", "/extraction", "/api/extraction", "/", "/actions"):
                status, _, body = _fetch(base + path)
                if not path.startswith("/api/"):
                    self.assertNotIn("/extraction", _nav_paths(body.decode("utf-8")), path)
        self.assertEqual(reads, [], "a request the report gate refuses read gated data")


class AtomicReportWriterTests(_Tmp):
    def test_publishes_readable_json_and_keeps_old_file_on_failure(self) -> None:
        target = self.dir / "last-run.json"
        fileio.atomic_write_text(target, '{"n": 1}')
        self.assertEqual(json.loads(target.read_text()), {"n": 1})
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o644)
        os.chmod(target, 0o640)
        with mock.patch.object(fileio.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                fileio.atomic_write_text(target, '{"n": 2}')
        self.assertEqual(json.loads(target.read_text()), {"n": 1})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["last-run.json"])
        fileio.atomic_write_text(target, '{"n": 3}')
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o640)

    def test_a_report_swapped_for_a_fifo_after_inspection_is_not_read(self) -> None:
        from unraid_cache_cleaner.web import operations as viewer

        report = self.dir / "last-run.json"
        report.write_text('{"n": 1}')
        real_open = os.open

        def swap_then_open(path, *args, **kwargs):
            # The path becomes a FIFO just before it is opened: after the stat check
            # elsewhere, before the O_PATH pin on Linux (which then pins the FIFO).
            if Path(path) == report and report.is_file():
                report.unlink()
                os.mkfifo(report)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(viewer.os, "open", side_effect=swap_then_open):
            self.assertEqual(RunReportReader(report)(), ("unreadable", None))

    @unittest.skipUnless(hasattr(os, "O_PATH"), "the pinned read is the Linux path")
    def test_a_swap_after_pinning_reads_the_pinned_file_and_leaves_a_fifo_writer_blocked(self) -> None:
        from unraid_cache_cleaner.web import operations as viewer

        report = self.dir / "last-run.json"
        report.write_text(json.dumps(CleanupTests.REPORT))
        real_open = os.open
        swapped = []

        def open_then_swap(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if flags & os.O_PATH and not swapped:
                # Replace the report with a FIFO, after it was pinned.
                report.unlink()
                os.mkfifo(report)
                swapped.append(True)
            return fd

        # The writer waits on the path from the start; it blocks only once the FIFO exists.
        with _fifo_writer(report, '{"n": 2}', wait_for=swapped) as writer:
            with mock.patch.object(viewer.os, "open", side_effect=open_then_swap):
                status, value = RunReportReader(report)()
            self.assertEqual((status, value["torrent_count"]), ("ok", 4))  # the pinned file
            writer.join(0.3)
            self.assertTrue(writer.is_alive(), "the waiting FIFO writer must stay blocked")
            self.assertEqual(report.read_text(), '{"n": 2}')

    def test_the_report_reader_skips_a_fifo_without_blocking_or_reading_it(self) -> None:
        fifo = self.dir / "last-run.json"
        os.mkfifo(fifo)
        with _fifo_writer(fifo, '{"n": 1}') as writer:
            started = __import__("time").monotonic()
            self.assertEqual(RunReportReader(fifo)(), ("unreadable", None))
            self.assertLess(__import__("time").monotonic() - started, 2)
            writer.join(0.3)
            self.assertTrue(writer.is_alive(), "the waiting writer must stay blocked: no reader was opened")
            self.assertEqual(fifo.read_text(), '{"n": 1}')  # its intended consumer still gets the data

    def test_a_malformed_target_with_a_bad_host_still_gets_the_host_refusal(self) -> None:
        import socket

        with _serve(OperationsViewer(), allowed_hosts=("good.example",)) as base:
            port = int(base.rsplit(":", 1)[1])
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(b"GET http://[::1/logs?level=x HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
                reply = b""
                while chunk := sock.recv(4096):
                    reply += chunk
        self.assertTrue(reply.startswith(b"HTTP/1.0 403") or reply.startswith(b"HTTP/1.1 403"), reply[:60])

    def test_a_report_name_near_the_filesystem_limit_is_published_and_replaced(self) -> None:
        target = self.dir / ("r" * 250 + ".json")
        fileio.atomic_write_text(target, '{"n": 1}')
        fileio.atomic_write_text(target, '{"n": 2}')
        self.assertEqual(json.loads(target.read_text()), {"n": 2})
        self.assertEqual([p.name for p in self.dir.iterdir()], [target.name])

    def test_cleaner_service_writes_through_the_atomic_writer(self) -> None:
        from unraid_cache_cleaner.models import RunReport
        from unraid_cache_cleaner.service import CleanerService

        config = mock.Mock(report_path=self.dir / "last-run.json")
        service = CleanerService(config, client=mock.Mock(), state_store=mock.Mock())
        report = RunReport(
            started_at=1.0, finished_at=2.0, dry_run=True, watch_roots=(Path("/data"),), torrent_count=0,
            protected_dir_count=0, tracked_file_count=0, scanned_file_count=0, orphan_candidate_count=0,
            eligible_count=0, actions=[], warnings=[], errors=[],
        )
        with mock.patch("unraid_cache_cleaner.service.atomic_write_text", wraps=fileio.atomic_write_text) as spy:
            service.write_report(report)
        spy.assert_called_once()
        self.assertEqual(json.loads((self.dir / "last-run.json").read_text())["watch_roots"], ["/data"])


# --------------------------------------------------------------------------- #
# #117 extraction                                                              #
# --------------------------------------------------------------------------- #

class ExtractionTests(_Tmp):
    def _seed(self) -> None:
        store = self.store()
        done = store.claim_extraction(Path("/data/done.rar"), NOW - 100, size=50, mtime=NOW - 200)
        store.complete_extraction(
            Path("/data/done.rar"), [Path("/data/done/movie.mkv")], NOW - 90, token=done.token
        )
        store.claim_extraction(Path("/data/busy.rar"), NOW - 10, size=60, mtime=NOW - 400)
        store.claim_extraction(Path("/data/stale.rar"), NOW - CLAIM_TTL_SECONDS, size=1, mtime=NOW - 9999)
        store.record_actions(
            [
                ActionRecord(Path("/data/wait.rar"), "extract", "deferred_incomplete", 0, "volume missing"),
                ActionRecord(Path("/data/bad.rar"), "extract", "failed", 0, "<script>alert(1)</script>"),
            ],
            NOW - 5,
        )
        store._connection.execute(
            "INSERT INTO extraction_outputs (output_path, archive_path, created_at) VALUES (?, ?, ?)",
            ("/data/gone/old.mkv", "/data/gone.rar", NOW - PROTECT),
        )
        store._connection.commit()

    def _ops(self, *, enabled: bool = True) -> OperationsViewer:
        ledger = ExtractionLedgerReader(self.db)
        return OperationsViewer(
            extraction_ledger=ledger, extraction_has_rows=ledger.has_ledger_rows, extract_enabled=enabled,
            extract_protect_seconds=PROTECT, clock=lambda: NOW,
        )

    def test_api_merges_ledger_and_outcomes_without_the_claim_token(self) -> None:
        self._seed()
        with _serve(self._ops()) as base:
            status, _, raw = _fetch(base + "/api/extraction")
            _, _, page = _fetch(base + "/extraction")
        payload = json.loads(raw)
        self.assertEqual(status, 200)
        states = {a["archive_path"]: a["state"] for a in payload["archives"]}
        self.assertEqual(
            states,
            {
                "/data/done.rar": "extracted", "/data/busy.rar": "claimed", "/data/stale.rar": "claim expired",
                "/data/wait.rar": "deferred", "/data/bad.rar": "failed",
            },
        )
        self.assertEqual(payload["counts"], {"extracted": 1, "deferred": 1, "failed": 1})
        busy = next(a for a in payload["archives"] if a["archive_path"] == "/data/busy.rar")
        self.assertFalse(busy["future_mtime"])
        outputs = {o["output_path"]: o for o in payload["outputs"]}
        self.assertEqual(outputs["/data/done/movie.mkv"]["protect_until"], NOW - 90 + PROTECT)
        self.assertTrue(outputs["/data/done/movie.mkv"]["protected"])
        self.assertEqual(outputs["/data/done/movie.mkv"]["created_at_iso"], "2027-01-15T07:58:30Z")
        done = next(a for a in payload["archives"] if a["archive_path"] == "/data/done.rar")
        self.assertEqual(done["extracted_at_iso"], "2027-01-15T07:58:30Z")
        self.assertEqual(done["last_change"], NOW - 90)
        self.assertEqual(payload["archives"][0]["last_change"], max(a["last_change"] for a in payload["archives"]))
        self.assertFalse(outputs["/data/gone/old.mkv"]["protected"], "expiry is exclusive at the boundary")
        token = self.store()._connection.execute(
            "SELECT token FROM extractions WHERE archive_path = '/data/busy.rar'"
        ).fetchone()[0]
        self.assertTrue(token)
        self.assertNotIn(token, raw.decode("utf-8"))
        self.assertNotIn(token, page.decode("utf-8"))
        self.assertNotIn("token", raw.decode("utf-8"))

    def test_a_negative_extract_minimum_age_extracts_a_future_dated_archive_without_waiting(self) -> None:
        with tx._Fixture() as fx:
            archive = fx.write_rar("rel/movie.rar")
            os.utime(archive, (NOW + 90, NOW + 90))
            config = fx.config(extract_min_age_seconds=-60)
            early = Extractor(config, tool=tx.FakeTool(), clock=lambda: NOW).extract_all((fx.watch_root,), dry_run=True)
            later = Extractor(config, tool=tx.FakeTool(), clock=lambda: NOW + 30).extract_all((fx.watch_root,), dry_run=True)
        self.assertEqual((early[0].status, early[0].message), ("deferred_incomplete", FUTURE_MTIME_MESSAGE))
        self.assertNotIn("until it passes", FUTURE_MTIME_MESSAGE)
        self.assertEqual(later[0].status, "would_extract", "the age check passes 30 s in, mtime still ahead")

    def test_an_outcome_with_the_earlier_wording_is_still_flagged(self) -> None:
        self.store().record_actions(
            [ActionRecord(Path("/data/old.rar"), "extract", "deferred_incomplete", 0,
                          "newest volume mtime is in the future; deferred until it passes")],
            NOW - 1,
        )
        (entry,) = self._ops().extraction_api()["archives"]
        self.assertTrue(entry["future_mtime"])

    def test_future_mtime_archive_is_flagged_from_the_real_deferral(self) -> None:
        with tx._Fixture() as fx:
            archive = fx.write_rar("rel/movie.rar")
            os.utime(archive, (NOW + 5000, NOW + 5000))
            config = fx.config(extract_min_age_seconds=300)
            results = Extractor(config, tool=tx.FakeTool(), clock=lambda: NOW).extract_all(
                (fx.watch_root,), dry_run=False
            )
            store = StateStore(config.state_db_path)
            self.addCleanup(store._connection.close)
            store.record_actions(
                [ActionRecord(r.archive, "extract", r.status, 0, r.message) for r in results], NOW
            )
            ops = OperationsViewer(
                extraction_ledger=ExtractionLedgerReader(config.state_db_path), extract_enabled=True,
                clock=lambda: NOW,
            )
            payload = ops.extraction_api()
            html = ops.render_extraction_html()
        (entry,) = payload["archives"]
        self.assertEqual((entry["state"], entry["future_mtime"]), ("deferred", True))
        self.assertIn("future mtime", html)

    def test_html_shows_claimed_and_extracted_times_after_a_later_scan(self) -> None:
        self._seed()
        self.store().record_actions(
            [ActionRecord(Path("/data/done.rar"), "extract", "skipped_present", 0, "already extracted")], NOW - 1
        )
        html = self._ops().render_extraction_html()
        self.assertIn("2027-01-15 07:58:20", html)  # claimed at NOW - 100
        self.assertIn("2027-01-15 07:58:30", html)  # extracted at NOW - 90
        self.assertIn("skipped present at 2027-01-15 07:59:59", html)

    def test_a_newer_deferral_of_a_reused_path_is_tagged_beside_the_extraction(self) -> None:
        self._seed()
        self.store().record_actions(
            [ActionRecord(Path("/data/done.rar"), "extract", "deferred_incomplete", 0, "settling")], NOW - 1
        )
        payload = self._ops().extraction_api()
        done = next(a for a in payload["archives"] if a["archive_path"] == "/data/done.rar")
        self.assertEqual((done["state"], done["newer_outcome"], done["outcome"]), ("extracted", True, "deferred_incomplete"))
        self.assertEqual(done["extracted_at"], NOW - 90)
        self.assertEqual(payload["counts"], {"extracted": 1, "deferred": 1, "failed": 1})
        self.assertIn("newer: deferred incomplete", self._ops().render_extraction_html())

    def test_an_old_future_mtime_deferral_does_not_flag_a_later_extraction(self) -> None:
        store = self.store()
        store.record_actions(
            [ActionRecord(Path("/data/late.rar"), "extract", "deferred_incomplete", 0, FUTURE_MTIME_MESSAGE)],
            NOW - 500,
        )
        claim = store.claim_extraction(Path("/data/late.rar"), NOW - 100, size=5, mtime=NOW - 200)
        store.complete_extraction(Path("/data/late.rar"), [Path("/data/late/a.mkv")], NOW - 90, token=claim.token)
        (entry,) = self._ops().extraction_api()["archives"]
        self.assertEqual((entry["state"], entry["future_mtime"]), ("extracted", False))

    def test_the_ledger_row_keeps_its_own_flag_and_size_beside_a_newer_failure(self) -> None:
        store = self.store()
        claim = store.claim_extraction(Path("/data/re.rar"), NOW - 100, size=50, mtime=NOW + 9000)
        store.complete_extraction(Path("/data/re.rar"), [], NOW - 90, token=claim.token)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "failed", 77, "crc error", observed_size=77)], NOW - 1)
        store.record_actions([ActionRecord(Path("/data/new.rar"), "extract", "failed", 0, "old row")], NOW - 1)
        archives = {a["archive_path"]: a for a in self._ops().extraction_api()["archives"]}
        reused = archives["/data/re.rar"]
        self.assertEqual(
            (reused["state"], reused["future_mtime"], reused["size"], reused["outcome_size"], reused["newer_outcome"]),
            ("extracted", True, 50, 77, True),
        )
        self.assertIsNone(archives["/data/new.rar"]["size"], "a row without a recorded size stays unknown")

    def test_each_outcome_carries_the_size_observed_when_its_archive_was_processed(self) -> None:
        from unraid_cache_cleaner.extractor import ExtractionResult
        from unraid_cache_cleaner.service import CleanerService

        first, second = self.dir / "a.rar", self.dir / "b.rar"
        first.write_bytes(b"x" * 123)
        second.write_bytes(b"y" * 7)
        with tx._Fixture() as fx:
            extractor = Extractor(fx.config(), tool=tx.FakeTool(), clock=lambda: NOW)

        def process(archive, *_args, **_kwargs):
            if archive == second:
                first.write_bytes(b"z")  # the first archive changes while the second is processed
            return ExtractionResult(archive, "failed", "crc")

        with mock.patch.object(extractor, "find_first_volumes", return_value=[(first, NOW - 999), (second, NOW - 999)]), \
                mock.patch.object(extractor, "_process_one", side_effect=process):
            results = extractor.extract_all((self.dir,), dry_run=True)
        self.assertEqual([r.size for r in results], [123, 7])
        service = CleanerService(
            mock.Mock(extract_enabled=True, dry_run=True), client=mock.Mock(), state_store=mock.Mock(),
            extractor=mock.Mock(extract_all=mock.Mock(return_value=results + [ExtractionResult(self.dir / "c.rar", "failed")])),
        )
        actions, _ = service._run_extraction([], (self.dir,))
        self.assertEqual([a.size for a in actions], [123, 7, 0])

    def test_a_newer_dry_run_outcome_supplies_the_size_over_an_old_ledger_row(self) -> None:
        store = self.store()
        claim = store.claim_extraction(Path("/data/re.rar"), NOW - 100, size=50, mtime=NOW - 200)
        store.complete_extraction(Path("/data/re.rar"), [], NOW - 90, token=claim.token)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "would_extract", 77, "dry-run", observed_size=77)], NOW - 1)
        ops = self._ops()
        (entry,) = ops.extraction_api()["archives"]
        # A dry run does not consult the ledger, so it establishes no identity: the ledger's
        # fields stay the ledger's, and the outcome column carries what the dry run observed.
        self.assertEqual((entry["state"], entry["size"], entry["outcome_size"]), ("extracted", 50, 77))
        self.assertIn("would extract at 2027-01-15 07:59:59", ops.render_extraction_html())
        self.assertIn("77 B observed", ops.render_extraction_html())

    def test_outcomes_after_a_ledger_row_are_tagged_not_promoted(self) -> None:
        store = self.store()
        claim = store.claim_extraction(Path("/data/re.rar"), NOW - 100, size=50, mtime=NOW - 200)
        store.complete_extraction(Path("/data/re.rar"), [], NOW - 90, token=claim.token)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "deferred_incomplete", 60, "settling", observed_size=60)], NOW - 50)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "would_extract", 60, "dry-run", observed_size=60)], NOW - 1)
        ops = self._ops()
        payload = ops.extraction_api()
        (entry,) = payload["archives"]
        # The ledger's row gives the status; the deferral after it stays tagged with its reason
        # even though a later dry run's would_extract is the latest outcome.
        self.assertEqual((entry["state"], entry["size"], entry["outcome"]), ("extracted", 50, "would_extract"))
        self.assertEqual(
            (entry["newer_outcome"], entry["newer_status"], entry["newer_message"]),
            (True, "deferred_incomplete", "settling"),
        )
        self.assertEqual(payload["counts"], {"extracted": 1, "deferred": 0, "failed": 0})
        self.assertIn("at 2027-01-15 07:59:10 UTC: settling", ops.render_extraction_html())

    def test_the_status_reason_shows_when_a_dry_run_shares_its_timestamp(self) -> None:
        store = self.store()
        store.record_actions(
            [
                ActionRecord(Path("/data/x.rar"), "extract", "failed", 9, "crc error", observed_size=9),
                ActionRecord(Path("/data/x.rar"), "extract", "would_extract", 9, "dry-run", observed_size=9),
            ],
            NOW - 5,
        )
        ops = self._ops()
        (entry,) = ops.extraction_api()["archives"]
        self.assertEqual((entry["state"], entry["status_message"], entry["outcome"]), ("failed", "crc error", "would_extract"))
        self.assertIn(": crc error</span>", ops.render_extraction_html())

    def test_a_dry_run_integrity_failure_does_not_unseat_an_extraction(self) -> None:
        store = self.store()
        claim = store.claim_extraction(Path("/data/re.rar"), NOW - 100, size=50, mtime=NOW - 200)
        store.complete_extraction(Path("/data/re.rar"), [], NOW - 90, token=claim.token)
        store.record_actions(
            [ActionRecord(Path("/data/re.rar"), "extract", "deferred_incomplete", 0, "integrity test error: tool",
                          observed_size=50)],
            NOW - 1,
        )
        payload = self._ops().extraction_api()
        (entry,) = payload["archives"]
        self.assertEqual((entry["state"], entry["outcome"]), ("extracted", "deferred_incomplete"))
        self.assertEqual(payload["counts"]["extracted"], 1)

    def test_a_later_skip_does_not_hide_a_newer_deferral(self) -> None:
        store = self.store()
        claim = store.claim_extraction(Path("/data/re.rar"), NOW - 100, size=50, mtime=NOW - 200)
        store.complete_extraction(Path("/data/re.rar"), [], NOW - 90, token=claim.token)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "deferred_incomplete", 0, "integrity")], NOW - 50)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "skipped_present", 0, "already extracted")], NOW - 1)
        (entry,) = self._ops().extraction_api()["archives"]
        self.assertEqual(
            (entry["state"], entry["outcome"], entry["newer_status"], entry["newer_message"]),
            ("extracted", "skipped_present", "deferred_incomplete", "integrity"),
        )

    def test_a_newer_same_size_outcome_keeps_the_extracted_state(self) -> None:
        store = self.store()
        claim = store.claim_extraction(Path("/data/re.rar"), NOW - 100, size=50, mtime=NOW - 200)
        store.complete_extraction(Path("/data/re.rar"), [], NOW - 90, token=claim.token)
        store.record_actions([ActionRecord(Path("/data/re.rar"), "extract", "skipped_present", 50, "present", observed_size=50)], NOW - 1)
        (entry,) = self._ops().extraction_api()["archives"]
        self.assertEqual((entry["state"], entry["size"]), ("extracted", 50))

    def test_a_measured_empty_volume_is_0_b_and_an_unmeasured_one_is_unknown(self) -> None:
        self.store().record_actions(
            [
                ActionRecord(Path("/data/empty.rar"), "extract", "deferred_incomplete", 0, "integrity", observed_size=0),
                ActionRecord(Path("/data/gone.rar"), "extract", "deferred_incomplete", 0, "stat failed"),
            ],
            NOW - 1,
        )
        ops = self._ops()
        archives = {a["archive_path"]: a for a in ops.extraction_api()["archives"]}
        self.assertEqual((archives["/data/empty.rar"]["size"], archives["/data/gone.rar"]["size"]), (0, None))
        html = ops.render_extraction_html()
        self.assertIn("0 B observed", html)

    def test_a_dry_run_outcome_without_a_ledger_row_shows_its_size(self) -> None:
        self.store().record_actions([ActionRecord(Path("/data/d.rar"), "extract", "would_extract", 55, "dry-run", observed_size=55)], NOW - 1)
        ops = self._ops()
        (entry,) = ops.extraction_api()["archives"]
        self.assertEqual(entry["size"], 55)
        self.assertIn("55 B", ops.render_extraction_html())

    def test_outcomes_and_outputs_are_complete_over_long_histories(self) -> None:
        store = self.store()
        store.record_actions([ActionRecord(Path("/data/bad.rar"), "extract", "failed", 0, "crc")], NOW - 9000)
        for i in range(60):
            store.record_actions(
                [ActionRecord(Path("/data/ok.rar"), "extract", "skipped_present", 0, "present")] * 100, NOW - i
            )
        store._connection.executemany(
            "INSERT INTO extraction_outputs (output_path, archive_path, created_at) VALUES (?, ?, ?)",
            [(f"/data/big/{i:04d}.mkv", "/data/big.rar", NOW) for i in range(1001)],
        )
        store._connection.commit()
        payload = self._ops().extraction_api()
        states = {a["archive_path"]: a["state"] for a in payload["archives"]}
        self.assertEqual(states["/data/bad.rar"], "failed")
        self.assertEqual(len(payload["outputs"]), 1001)
        self.assertEqual(payload["counts"]["failed"], 1)

    def test_a_pre_41_ledger_still_renders_its_history_and_is_not_migrated(self) -> None:
        import sqlite3

        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE extractions (archive_path TEXT PRIMARY KEY, status TEXT NOT NULL, "
            "claimed_at REAL NOT NULL, extracted_at REAL)"
        )
        conn.execute("INSERT INTO extractions VALUES ('/data/old.rar', 'extracted', ?, ?)", (NOW - 100, NOW - 90))
        conn.execute(
            "CREATE TABLE actions (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, action TEXT NOT NULL, "
            "status TEXT NOT NULL, size INTEGER NOT NULL, message TEXT NOT NULL, occurred_at REAL NOT NULL)"
        )
        conn.commit()
        schema = conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        conn.close()
        ops = self._ops()
        payload = ops.extraction_api()
        self.assertTrue(payload["available"])
        (entry,) = payload["archives"]
        self.assertEqual((entry["archive_path"], entry["state"], entry["size"]), ("/data/old.rar", "extracted", None))
        self.assertTrue(ExtractionLedgerReader(self.db).has_ledger_rows())
        self.assertIn("/data/old.rar", ops.render_extraction_html())
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall(), schema)
        conn.close()

    def test_a_disabled_viewer_reading_an_active_claim_does_not_call_it_history(self) -> None:
        store = self.store()
        store.claim_extraction(Path("/data/busy.rar"), NOW - 10, size=60, mtime=NOW - 400)
        html = self._ops(enabled=False).render_extraction_html()
        self.assertIn("disabled in this web process", html)
        self.assertNotIn("history from when it was on", html)
        self.assertIn("/data/busy.rar", html)

    def test_failure_message_is_escaped(self) -> None:
        self._seed()
        html = self._ops().render_extraction_html()
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_disabled_and_empty_hides_nav_but_route_answers(self) -> None:
        self.store()
        with _serve(self._ops(enabled=False)) as base:
            status, _, body = _fetch(base + "/extraction")
        html = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertNotIn("/extraction", _nav_paths(html))
        self.assertIn("EXTRACT_ENABLED=false", html)

    def test_disabled_with_history_keeps_nav_and_rows(self) -> None:
        self._seed()
        with _serve(self._ops(enabled=False)) as base:
            _, _, body = _fetch(base + "/extraction")
        html = body.decode("utf-8")
        self.assertIn("/extraction", _nav_paths(html))
        self.assertIn("/data/done.rar", html)

    def test_missing_db_is_unavailable_and_not_created(self) -> None:
        with _serve(self._ops()) as base:
            api = json.loads(_fetch(base + "/api/extraction")[2])
            status, _, body = _fetch(base + "/extraction")
        self.assertFalse(api["available"])
        self.assertEqual(status, 200)
        self.assertIn("not available yet", body.decode("utf-8"))
        self.assertFalse(self.db.exists())


# --------------------------------------------------------------------------- #
# #118 logs                                                                    #
# --------------------------------------------------------------------------- #

def _record(name: str, level: int, msg: str) -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, msg, None, None)


class LogBufferTests(unittest.TestCase):
    def test_capacity_drops_oldest(self) -> None:
        handler = RingBufferHandler(2000)
        for i in range(2100):
            handler.handle(_record("x", logging.INFO, f"line {i}"))
        lines = OperationsViewer(log_buffer=handler).logs_api()["lines"]
        self.assertEqual(len(lines), 2000)
        self.assertEqual(lines[0]["message"], "line 2099")
        self.assertEqual(lines[-1]["message"], "line 100")

    def test_concurrent_emit_and_snapshot(self) -> None:
        handler = RingBufferHandler(500)
        errors = []

        def emit(n: int) -> None:
            for i in range(2000):
                handler.handle(_record(f"t{n}", logging.INFO, str(i)))

        def read() -> None:
            try:
                for _ in range(200):
                    snap = handler.snapshot()
                    self.assertLessEqual(len(snap), 500)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=emit, args=(n,)) for n in range(4)] + [threading.Thread(target=read)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(handler.snapshot()), 500)

    def test_install_replaces_floors_at_info_and_disables_at_zero(self) -> None:
        root = logging.getLogger()
        before = list(root.handlers)
        self.addCleanup(lambda: root.handlers.__setitem__(slice(None), before))
        first = logbuffer.install(10, logging.DEBUG)
        second = logbuffer.install(10, logging.DEBUG)
        self.assertEqual([h for h in root.handlers if isinstance(h, RingBufferHandler)], [second])
        self.assertIsNot(first, second)
        self.assertIs(logbuffer.active_buffer(), second)
        self.assertEqual(second.level, logging.INFO)
        self.assertIsNone(logbuffer.install(0, logging.INFO))
        self.assertIsNone(logbuffer.active_buffer())

    def test_configure_logging_keeps_stderr_and_adds_the_buffer(self) -> None:
        root = logging.getLogger()
        before, level = list(root.handlers), root.level
        self.addCleanup(lambda: (root.handlers.__setitem__(slice(None), before), root.setLevel(level)))
        root.handlers[:] = []
        cli.configure_logging("INFO", 5)
        kinds = [type(h) for h in root.handlers]
        self.assertIn(logging.StreamHandler, kinds)
        self.assertIn(RingBufferHandler, kinds)
        cli.configure_logging("INFO", 5)
        self.assertEqual(sum(1 for h in root.handlers if isinstance(h, RingBufferHandler)), 1)
        self.assertEqual(sum(1 for h in root.handlers if type(h) is logging.StreamHandler), 1)

    def test_exception_text_is_kept(self) -> None:
        handler = RingBufferHandler(5)
        logger = logging.getLogger("ucc.test.exc")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("failed")
        self.assertIn("ValueError: boom", handler.snapshot()[0]["message"])


class LogsPageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.handler = RingBufferHandler(100)
        for name, level, msg in (
            ("unraid_cache_cleaner.service", logging.INFO, "Run complete"),
            ("unraid_cache_cleaner.service", logging.WARNING, "Skipping root"),
            ("unraid_cache_cleaner.extractor", logging.ERROR, "<script>alert(1)</script>"),
        ):
            self.handler.handle(_record(name, level, msg))

    def test_filters_through_http(self) -> None:
        with _serve(OperationsViewer(log_buffer=self.handler, clock=lambda: NOW)) as base:
            warn = json.loads(_fetch(base + "/api/logs?level=warning")[2])
            svc = json.loads(_fetch(base + "/api/logs?logger=unraid_cache_cleaner.service")[2])
            both = json.loads(_fetch(base + "/api/logs?level=WARNING&logger=unraid_cache_cleaner.service")[2])
            bogus = json.loads(_fetch(base + "/api/logs?level=LOUD")[2])
            status, headers, page = _fetch(base + "/logs?level=ERROR")
        self.assertEqual([l["level"] for l in warn["lines"]], ["ERROR", "WARNING"])
        self.assertEqual([l["message"] for l in svc["lines"]], ["Skipping root", "Run complete"])
        self.assertEqual([l["message"] for l in both["lines"]], ["Skipping root"])
        self.assertEqual((bogus["invalid_level"], len(bogus["lines"])), ("LOUD", 3))
        html = page.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("Run complete", html)
        self.assertIn('<option value="ERROR" selected>', html)
        self.assertIn("form-action 'self'", headers["Content-Security-Policy"])
        self.assertIn("docker logs", html)

    def test_a_surrogate_escaped_filename_renders_instead_of_failing(self) -> None:
        name = b"/data/caf\xe9.mkv".decode("utf-8", "surrogateescape")
        self.handler.handle(_record("unraid_cache_cleaner.service", logging.WARNING, "odd name %s" % name))
        with _serve(OperationsViewer(log_buffer=self.handler, clock=lambda: NOW)) as base:
            status, _, page = _fetch(base + "/logs")
        html = page.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("odd name /data/caf\\udce9.mkv", html)
        self.assertIn("Run complete", html)

    def test_configured_secrets_are_redacted_from_retained_lines(self) -> None:
        import http.client

        token = "s" + chr(0xE9) + "cret" + "-9\n"  # built at runtime: the traceback quotes source lines
        conn = http.client.HTTPConnection("127.0.0.1")
        try:
            conn.putrequest("GET", "/")
            conn.putheader("X-Plex-Token", token)
        except ValueError:
            latin = sys.exc_info()
        conn.close()
        lat = RingBufferHandler(10, secrets=(token,))
        record = _record("unraid_cache_cleaner.web_rescan", logging.ERROR, "rescan failed")
        record.exc_info = latin
        lat.handle(record)
        self.assertNotIn("cret-9", lat.snapshot()[0]["message"])
        handler = RingBufferHandler(10, secrets=("tok-123\n", ""))
        try:
            raise ValueError("Invalid header value b'X-Plex-Token: tok-123\\n'")
        except ValueError:
            record = _record("unraid_cache_cleaner.web_rescan", logging.ERROR, "rescan failed with tok-123")
            record.exc_info = sys.exc_info()
            handler.handle(record)
        (line,) = handler.snapshot()
        self.assertNotIn("tok-123", line["message"])
        self.assertIn("[redacted]", line["message"])

    def test_history_auth_gates_the_logs_even_with_report_auth_off(self) -> None:
        self.handler.handle(_record("unraid_cache_cleaner.web_actions", logging.INFO, "staging sweep restored /m/x.mkv"))
        service = wa._service(wa._untracked_payload())
        ops = OperationsViewer(log_buffer=self.handler, clock=lambda: NOW)
        with _serve(ops, reclaim_service=service, history_auth=True) as base:
            api = _fetch(base + "/api/logs")
            page = _fetch(base + "/logs")
            ok = _fetch(base + "/api/logs", {"X-Action-Token": "tok"})
        self.assertEqual(api[0], 403)
        self.assertNotIn(b"/m/x.mkv", api[2])
        self.assertEqual(json.loads(api[2]), {"message": "this view requires authentication"})
        self.assertEqual(page[0], 403)
        self.assertNotIn(b"/m/x.mkv", page[2])
        self.assertIn('name="next" value="/logs"', page[2].decode("utf-8"), "unlocking returns to Logs")
        self.assertEqual(ok[0], 200)
        self.assertIn(b"/m/x.mkv", ok[2])

    def test_credentials_carried_in_a_configured_url_are_redacted(self) -> None:
        secrets = cli._url_credentials("http://proxy:it's%20private@qbittorrent:8080", "", "http://plex:32400")
        handler = RingBufferHandler(10, secrets=secrets)
        try:
            raise OSError("cannot reach http://proxy:it's%20private@qbittorrent:8080 (it's private)")
        except OSError:
            record = _record("unraid_cache_cleaner.service", logging.ERROR, "scan failed")
            record.exc_info = sys.exc_info()
            handler.handle(record)
        with _serve(OperationsViewer(log_buffer=handler, clock=lambda: NOW)) as base:
            bodies = (_fetch(base + "/api/logs")[2], _fetch(base + "/logs")[2])
        for body in bodies:
            self.assertNotIn(b"private", body)
            self.assertNotIn(b"it's", body)
            self.assertNotIn(b"it&#x27;s", body)

    def test_a_form_encoded_password_echoed_in_an_error_is_redacted(self) -> None:
        from urllib.parse import urlencode

        password = "a+b c&d"
        body = urlencode({"username": "admin", "password": password})
        handler = RingBufferHandler(10, secrets=(password,))
        try:
            raise RuntimeError(f"qBittorrent login rejected: HTTP 400: {body}")
        except RuntimeError:
            record = _record("unraid_cache_cleaner.qbittorrent", logging.ERROR, "login failed")
            record.exc_info = sys.exc_info()
            handler.handle(record)
        with _serve(OperationsViewer(log_buffer=handler, clock=lambda: NOW)) as base:
            bodies = (_fetch(base + "/api/logs")[2], _fetch(base + "/logs")[2])
        for out in bodies:
            self.assertNotIn(b"a%2Bb+c%26d", out)
            self.assertIn(b"password=[redacted]", out)

    def test_a_surrogate_escaped_credential_does_not_stop_logging_setup(self) -> None:
        secret = b"tok\xff9".decode("utf-8", "surrogateescape")
        handler = RingBufferHandler(10, secrets=(secret,))
        handler.handle(_record("unraid_cache_cleaner.cli", logging.WARNING, "using " + secret))
        self.assertEqual(handler.snapshot()[0]["message"], "using [redacted]")

    def test_a_url_shaped_token_quoted_in_an_exception_is_redacted_whole(self) -> None:
        import http.client

        token = "https://reader@tokens.example/" + "private" + "-key\n"
        conn = http.client.HTTPConnection("127.0.0.1")
        try:
            conn.putrequest("GET", "/")
            conn.putheader("X-Plex-Token", token)
        except ValueError:
            info = sys.exc_info()
        conn.close()
        handler = RingBufferHandler(10, secrets=(token,))
        record = _record("unraid_cache_cleaner.web_rescan", logging.ERROR, "rescan failed")
        record.exc_info = info
        handler.handle(record)
        (line,) = handler.snapshot()
        self.assertNotIn("private-key", line["message"])
        self.assertNotIn("reader", line["message"])

    def test_a_secret_that_is_the_at_sign_cannot_expose_url_credentials(self) -> None:
        handler = RingBufferHandler(10, secrets=("@",))
        handler.handle(_record("unraid_cache_cleaner.service", logging.ERROR,
                               "cannot reach https://reader:private@proxy.example/"))
        (line,) = handler.snapshot()
        self.assertNotIn("private", line["message"])
        self.assertNotIn("reader", line["message"])

    def test_url_user_information_with_an_apostrophe_is_redacted(self) -> None:
        handler = RingBufferHandler(10)
        handler.handle(_record("unraid_cache_cleaner.service", logging.ERROR,
                               "cannot reach https://reader:it's-private@proxy.example/"))
        with _serve(OperationsViewer(log_buffer=handler, clock=lambda: NOW)) as base:
            bodies = (_fetch(base + "/api/logs")[2], _fetch(base + "/logs")[2])
        for out in bodies:
            self.assertNotIn(b"private", out)
            self.assertNotIn(b"reader", out)

    def test_credentials_in_a_service_url_are_redacted(self) -> None:
        handler = RingBufferHandler(10, secrets=("app-password",))
        try:
            raise OSError("cannot reach http://proxyuser:proxy-pass@qbittorrent:8080/api/v2")
        except OSError:
            record = _record("unraid_cache_cleaner.service", logging.ERROR, "scan failed")
            record.exc_info = sys.exc_info()
            handler.handle(record)
        with _serve(OperationsViewer(log_buffer=handler, clock=lambda: NOW)) as base:
            api = _fetch(base + "/api/logs")[2]
            page = _fetch(base + "/logs")[2]
        for body in (api, page):
            self.assertNotIn(b"proxy-pass", body)
            self.assertNotIn(b"proxyuser", body)
            self.assertIn(b"[redacted]@qbittorrent", body)

    def test_disabled_buffer(self) -> None:
        with _serve(OperationsViewer()) as base:
            api = json.loads(_fetch(base + "/api/logs")[2])
            status, _, body = _fetch(base + "/logs")
        html = body.decode("utf-8")
        self.assertEqual((api["available"], api["lines"]), (False, []))
        self.assertEqual(status, 200)
        self.assertIn("WEB_LOG_BUFFER_LINES=0", html)
        self.assertNotIn("/logs", _nav_paths(html))
        self.assertIn("/cleanup", _nav_paths(html))

    def test_auth_gate(self) -> None:
        with _serve(OperationsViewer(log_buffer=self.handler), report_auth=True) as base:
            page = _fetch(base + "/logs")
            api = _fetch(base + "/api/logs")
        self.assertEqual(page[0], 403)
        self.assertNotIn("Skipping root", page[2].decode("utf-8"))
        self.assertEqual(api[0], 403)
        self.assertEqual(json.loads(api[2]), {"message": "this view requires authentication"})


if __name__ == "__main__":
    unittest.main()
