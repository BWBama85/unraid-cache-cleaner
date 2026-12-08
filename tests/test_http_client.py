"""Tests for the shared ``JsonHttpClient`` base (no network — fake transport).

The three service clients (:mod:`plex`, :mod:`arr`, :mod:`qbittorrent`) exercise
this base through their own suites; these tests pin the base contract directly so
a future edit to the shared plumbing is caught at the source.
"""

from __future__ import annotations

import io
import json
import socket
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Sequence, Tuple
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from _fake_http import FakeHTTPHandler as _FakeHTTPHandler
from _fake_http import FakeHTTPResponse as _FakeHTTPResponse
from unraid_cache_cleaner.http_client import JsonHttpClient


class _DemoError(RuntimeError):
    """Stand-in ``*ClientError`` mirroring the real clients' signature."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _DemoClient(JsonHttpClient):
    """Minimal concrete subclass: one secret auth header."""

    service_name = "Demo"
    error_class = _DemoError

    def __init__(self, base_url: str, token: str, **kwargs) -> None:
        self.token = token
        kwargs.setdefault("timeout_seconds", 5)
        kwargs.setdefault("verify_tls", True)
        super().__init__(base_url, **kwargs)

    def _auth_headers(self) -> Sequence[Tuple[str, str]]:
        return (("X-Demo-Token", self.token),)

    # Expose the protected helpers for the transport tests.
    def get_json(self, api_path, params=None):
        return self._get_json(api_path, params)


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _RecordingOpener:
    def __init__(self, responder) -> None:
        self.requests = []
        self._responder = responder

    def open(self, request, timeout=None):
        self.requests.append(request)
        return _FakeResponse(self._responder(request))


class _SequenceOpener:
    """Yields a scripted outcome per ``open`` call: raise an ``Exception`` or
    return ``bytes``. Lets a test script "fail twice then succeed"."""

    def __init__(self, outcomes) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _FakeResponse(outcome)


def _http_error(code: int, body: bytes = b"") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://demo:9000", code, "err", {}, io.BytesIO(body))


def _raiser(exc: Exception):
    def responder(_request):
        raise exc

    return responder


def _client(opener) -> _DemoClient:
    client = _DemoClient("http://demo:9000", "SECRET-TOKEN")
    client._opener = opener
    return client


def _retry_client(opener, *, max_attempts):
    """A ``_DemoClient`` with retries enabled and a recording, no-wait sleeper."""

    slept: list = []
    client = _DemoClient(
        "http://demo:9000",
        "SECRET-TOKEN",
        max_attempts=max_attempts,
        backoff_seconds=0.5,
        sleep=slept.append,
    )
    client._opener = opener
    return client, slept


class OpenerConstructionTests(unittest.TestCase):
    def test_base_url_is_stripped_of_trailing_slash(self) -> None:
        self.assertEqual(_DemoClient("http://demo:9000/", "t").base_url, "http://demo:9000")

    def test_auth_header_and_user_agent_are_headers_not_url(self) -> None:
        client = _DemoClient("http://demo:9000", "SECRET-TOKEN")
        keys = [k for k, _ in client._opener.addheaders]
        self.assertIn(("X-Demo-Token", "SECRET-TOKEN"), client._opener.addheaders)
        # The User-Agent is always appended after the subclass's auth headers.
        self.assertEqual(keys[-1], "User-Agent")

    def test_build_url_appends_query_only_when_params_present(self) -> None:
        client = _DemoClient("http://demo:9000", "t")
        self.assertEqual(client._build_url("/x"), "http://demo:9000/x")
        self.assertEqual(client._build_url("/x", {"a": "1"}), "http://demo:9000/x?a=1")


class TaxonomyTests(unittest.TestCase):
    def test_get_json_returns_parsed_body(self) -> None:
        opener = _RecordingOpener(lambda req: json.dumps({"ok": True}).encode("utf-8"))
        client = _client(opener)
        self.assertEqual(client.get_json("/thing"), {"ok": True})
        self.assertEqual(urlparse(opener.requests[0].full_url).path, "/thing")

    def test_http_error_carries_status_and_service_name(self) -> None:
        client = _client(_RecordingOpener(_raiser(_http_error(500, b"boom"))))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("HTTP 500 Internal Server Error from Demo", str(ctx.exception))

    def test_http_error_never_carries_the_response_body(self) -> None:
        # A proxy can echo a request credential back, JSON-escaped, in its error body.
        echoed = json.dumps({"error": "bad header", "X-Plex-Token": 'tok"en'}).encode("utf-8")
        client = _client(_RecordingOpener(_raiser(_http_error(400, echoed))))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertNotIn("tok", str(ctx.exception))
        self.assertNotIn("X-Plex-Token", str(ctx.exception))

    def test_the_server_reason_phrase_and_raw_error_stay_out_of_the_traceback(self) -> None:
        import traceback

        error = urllib.error.HTTPError("http://demo/thing", 401, "token=SYNTHETIC-SECRET", {}, io.BytesIO(b""))
        client = _client(_RecordingOpener(_raiser(error)))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        formatted = "".join(traceback.format_exception(type(ctx.exception), ctx.exception, ctx.exception.__traceback__))
        self.assertNotIn("SYNTHETIC-SECRET", formatted)
        self.assertIn("HTTP 401 Unauthorized from Demo", str(ctx.exception))

    def test_a_retried_error_is_logged_without_the_server_reason_and_its_response_is_closed(self) -> None:
        first = urllib.error.HTTPError("http://demo/thing", 503, "SYNTHETIC-SECRET", {}, io.BytesIO(b"body"))
        closed_before_retry = []

        def responder(request):
            if not closed_before_retry:
                closed_before_retry.append(None)
                raise first
            closed_before_retry[0] = first.fp is None or getattr(first.fp, "closed", False)
            return json.dumps({"ok": True}).encode("utf-8")

        client = _client(_RecordingOpener(responder))
        client.max_attempts, client.backoff_seconds = 2, 0
        with self.assertLogs("unraid_cache_cleaner.http_client", level="DEBUG") as logs:
            self.assertEqual(client.get_json("/thing"), {"ok": True})
        self.assertNotIn("SYNTHETIC-SECRET", "\n".join(logs.output))
        self.assertIn("HTTP 503 Service Unavailable from Demo", "\n".join(logs.output))
        self.assertTrue(closed_before_retry[0], "the failed response is closed before the retry")

    def test_the_final_error_response_is_closed(self) -> None:
        error = _http_error(500, b"boom")
        client = _client(_RecordingOpener(_raiser(error)))
        with self.assertRaises(_DemoError):
            client.get_json("/thing")
        self.assertTrue(error.fp is None or error.fp.closed)

    def test_service_overrides_and_refused_redirects_show_the_standard_status(self) -> None:
        from unraid_cache_cleaner.arr import ArrClientError, RadarrClient
        from unraid_cache_cleaner.plex import PlexClient, PlexClientError

        plex = PlexClient("http://plex:32400", "TOKEN")
        plex._opener.add_handler(_FakeHTTPHandler(lambda req: _FakeHTTPResponse(401, "", b"no")))
        with self.assertRaises(PlexClientError) as unauthorized:
            plex.fetch_sections()
        self.assertIn("HTTP 401 Unauthorized", str(unauthorized.exception))
        self.assertIn("Re-copy X-Plex-Token", str(unauthorized.exception))

        radarr = RadarrClient("http://radarr:7878", "KEY")
        radarr._opener.add_handler(
            _FakeHTTPHandler(lambda req: _FakeHTTPResponse(302, "Location: http://evil.example/\n"))
        )
        with self.assertRaises(ArrClientError) as redirected:
            radarr._get_object("/api/v3/system/status")
        self.assertIn("HTTP 302 Found", str(redirected.exception))
        self.assertIn("refusing to follow", str(redirected.exception))

    def test_a_refused_proxy_tunnel_never_carries_the_proxy_reason(self) -> None:
        import traceback

        refused = urllib.error.URLError(OSError("Tunnel connection failed: 407 SYNTHETIC-SECRET"))
        client = _client(_RecordingOpener(_raiser(refused)))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        formatted = "".join(traceback.format_exception(type(ctx.exception), ctx.exception, ctx.exception.__traceback__))
        self.assertNotIn("SYNTHETIC-SECRET", formatted)
        self.assertIn("the proxy refused the tunnel (HTTP 407 Proxy Authentication Required)", str(ctx.exception))
        self.assertNotIn("demo:9000", str(ctx.exception))
        self.assertIn("Demo", str(ctx.exception))

    def test_a_malformed_status_line_never_reaches_the_traceback(self) -> None:
        import http.client
        import traceback

        client = _DemoClient("http://user:URLPASS@demo:9000", "SECRET-TOKEN")
        client._opener = _RecordingOpener(_raiser(http.client.BadStatusLine("HTTP/1.1 SYNTHETIC-SECRET")))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        formatted = "".join(traceback.format_exception(type(ctx.exception), ctx.exception, ctx.exception.__traceback__))
        self.assertNotIn("SYNTHETIC-SECRET", formatted)
        self.assertNotIn("URLPASS", formatted)
        self.assertIn("sent a malformed HTTP response (BadStatusLine)", str(ctx.exception))

    def test_the_retry_log_never_carries_the_configured_url(self) -> None:
        import http.client

        calls = []

        def responder(request):
            calls.append(request)
            if len(calls) == 1:
                raise http.client.BadStatusLine("garbage")
            return json.dumps({"ok": True}).encode("utf-8")

        client = _DemoClient("http://user:URLPASS@demo:9000", "SECRET-TOKEN", max_attempts=2)
        client._opener, client.backoff_seconds = _RecordingOpener(responder), 0
        with self.assertLogs("unraid_cache_cleaner.http_client", level="DEBUG") as logs:
            self.assertEqual(client.get_json("/thing?x=1"), {"ok": True})
        output = "\n".join(logs.output)
        self.assertNotIn("URLPASS", output)
        self.assertNotIn("x=1", output)
        self.assertIn("Demo GET request failed (attempt 1/2)", output)

    def test_connect_and_read_failures_never_carry_url_credentials(self) -> None:
        for failure in (urllib.error.URLError("refused"), socket.timeout("timed out")):
            with self.subTest(failure=type(failure).__name__):
                slept: list = []
                client = _DemoClient(
                    "http://user:URLPASS@demo:9000", "SECRET-TOKEN", max_attempts=2, backoff_seconds=0,
                    sleep=slept.append,
                )
                client._opener = _RecordingOpener(_raiser(failure))
                with self.assertLogs("unraid_cache_cleaner.http_client", level="DEBUG") as logs:
                    with self.assertRaises(_DemoError) as ctx:
                        client.get_json("/thing")
                self.assertNotIn("URLPASS", "\n".join(logs.output))
                self.assertNotIn("URLPASS", str(ctx.exception))
                self.assertIn("http://demo:9000", str(ctx.exception))

    def test_a_credential_in_the_base_path_never_reaches_the_retry_log(self) -> None:
        client = _DemoClient("https://gateway/PATHSECRET/plex", "T", max_attempts=2, backoff_seconds=0,
                             sleep=lambda _s: None)
        client._opener = _RecordingOpener(_raiser(urllib.error.URLError("refused")))
        with self.assertLogs("unraid_cache_cleaner.http_client", level="DEBUG") as logs:
            with self.assertRaises(_DemoError):
                client.get_json("/library/sections")
        self.assertNotIn("PATHSECRET", "\n".join(logs.output))

    def test_a_malformed_redirect_location_is_the_service_error(self) -> None:
        from unraid_cache_cleaner.plex import PlexClient, PlexClientError

        plex = PlexClient("http://plex:32400", "TOKEN")
        plex._opener.add_handler(
            _FakeHTTPHandler(lambda req: _FakeHTTPResponse(302, "Location: http://[::1/next\n"))
        )
        with self.assertRaises(PlexClientError) as ctx:
            plex.fetch_sections()
        self.assertIn("HTTP 302 Found: Plex sent a redirect with a malformed location", str(ctx.exception))

    def test_a_credential_in_the_base_url_query_never_reaches_messages(self) -> None:
        client = _DemoClient("http://demo:9000/?X-Plex-Token=QUERYSECRET", "T", max_attempts=2, backoff_seconds=0,
                             sleep=lambda _s: None)
        client._opener = _RecordingOpener(_raiser(urllib.error.URLError("refused")))
        with self.assertLogs("unraid_cache_cleaner.http_client", level="DEBUG") as logs:
            with self.assertRaises(_DemoError) as ctx:
                client.get_json("/thing")
        self.assertNotIn("QUERYSECRET", "\n".join(logs.output))
        self.assertNotIn("QUERYSECRET", str(ctx.exception))

    def test_an_invalid_configured_url_fails_once_without_backoff(self) -> None:
        import http.client

        client, slept = _retry_client(_RecordingOpener(_raiser(http.client.InvalidURL("nonnumeric port: 'x'"))), max_attempts=3)
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertEqual(slept, [])
        self.assertEqual(len(client._opener.requests), 1)
        self.assertIn("URL is invalid", str(ctx.exception))
        self.assertNotIn("nonnumeric", str(ctx.exception))

    def test_url_error_maps_to_error_class_with_base_url(self) -> None:
        client = _client(_RecordingOpener(_raiser(urllib.error.URLError("refused"))))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertIn("Unable to connect to Demo at http://demo:9000", str(ctx.exception))

    def test_read_phase_os_error_is_wrapped(self) -> None:
        # socket.timeout is an OSError urllib does NOT wrap in URLError; the base
        # must still normalize it onto error_class so a read degrades gracefully.
        client = _client(_RecordingOpener(_raiser(socket.timeout("timed out"))))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertIn("Unable to reach Demo", str(ctx.exception))

    def test_invalid_json_becomes_error_class(self) -> None:
        client = _client(_RecordingOpener(lambda req: b"not json"))
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertIn("Demo returned invalid JSON from /thing", str(ctx.exception))


class SecretSafetyTests(unittest.TestCase):
    def test_secret_never_in_url_or_transport_error(self) -> None:
        opener = _RecordingOpener(_raiser(urllib.error.URLError("refused")))
        client = _client(opener)
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing", {"q": "x"})
        self.assertNotIn("SECRET-TOKEN", str(ctx.exception))
        self.assertNotIn("SECRET-TOKEN", opener.requests[0].full_url)

    def test_cross_host_redirect_refused_secret_not_leaked(self) -> None:
        # Real opener, fake socket layer: the shared redirect guard must refuse a
        # cross-host redirect before the secret header reaches the target.
        def responder(req):
            return _FakeHTTPResponse(302, "Location: http://evil.example/steal\n")

        client = _DemoClient("http://demo:9000", "SECRET-TOKEN")
        fake = _FakeHTTPHandler(responder)
        client._opener.add_handler(fake)

        with self.assertRaises(_DemoError) as ctx:
            client._get_json("/thing")

        self.assertIn("refusing to follow", str(ctx.exception))
        self.assertNotIn("SECRET-TOKEN", str(ctx.exception))
        self.assertEqual([urlparse(r.full_url).hostname for r in fake.requests], ["demo"])
        for req in fake.requests:
            self.assertNotIn("evil.example", req.full_url)


class RetryTests(unittest.TestCase):
    _BODY = json.dumps({"ok": True}).encode("utf-8")

    def test_retries_5xx_then_succeeds(self) -> None:
        opener = _SequenceOpener([_http_error(503, b"busy"), self._BODY])
        client, slept = _retry_client(opener, max_attempts=3)
        self.assertEqual(client.get_json("/thing"), {"ok": True})
        self.assertEqual(opener.calls, 2)
        self.assertEqual(slept, [0.5])  # one backoff before the successful retry

    def test_retries_connection_error_then_succeeds(self) -> None:
        opener = _SequenceOpener([urllib.error.URLError("refused"), self._BODY])
        client, slept = _retry_client(opener, max_attempts=3)
        self.assertEqual(client.get_json("/thing"), {"ok": True})
        self.assertEqual(opener.calls, 2)

    def test_retries_read_timeout_then_succeeds(self) -> None:
        opener = _SequenceOpener([socket.timeout("timed out"), self._BODY])
        client, slept = _retry_client(opener, max_attempts=3)
        self.assertEqual(client.get_json("/thing"), {"ok": True})
        self.assertEqual(opener.calls, 2)

    def test_exhausts_attempts_and_raises_the_final_error(self) -> None:
        opener = _SequenceOpener(
            [_http_error(500, b"a"), _http_error(500, b"b"), _http_error(500, b"c")]
        )
        client, slept = _retry_client(opener, max_attempts=3)
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(opener.calls, 3)
        # Exponential backoff between the three attempts: 0.5, then 1.0.
        self.assertEqual(slept, [0.5, 1.0])

    def test_does_not_retry_4xx(self) -> None:
        opener = _SequenceOpener([_http_error(404, b"nope"), self._BODY])
        client, slept = _retry_client(opener, max_attempts=3)
        with self.assertRaises(_DemoError) as ctx:
            client.get_json("/thing")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(opener.calls, 1)  # a 4xx is deterministic — never retried
        self.assertEqual(slept, [])

    def test_does_not_retry_a_non_idempotent_post(self) -> None:
        # A POST could be double-applied, so it stays single-attempt even with a
        # retryable 5xx and max_attempts > 1 (this is what keeps qBittorrent's
        # login POST safe).
        opener = _SequenceOpener([_http_error(503, b"busy"), self._BODY])
        client, slept = _retry_client(opener, max_attempts=3)
        request = urllib.request.Request("http://demo:9000/login", method="POST")
        with self.assertRaises(_DemoError):
            client._read_text(request)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(slept, [])

    def test_backoff_is_capped(self) -> None:
        # A large max_attempts + exponential growth must not stall a request for
        # minutes: each delay is capped (_MAX_BACKOFF_SECONDS = 30).
        opener = _SequenceOpener([_http_error(500)] * 5)
        client = _DemoClient(
            "http://demo:9000", "t", max_attempts=5, backoff_seconds=10, sleep=(slept := []).append
        )
        client._opener = opener
        with self.assertRaises(_DemoError):
            client.get_json("/thing")
        # 10, 20, min(40,30)=30, min(80,30)=30
        self.assertEqual(slept, [10, 20, 30, 30])

    def test_default_client_makes_a_single_attempt(self) -> None:
        # max_attempts defaults to 1: retries are opt-in, so a transient failure
        # surfaces immediately (the historical behavior).
        opener = _SequenceOpener([urllib.error.URLError("refused"), self._BODY])
        client = _client(opener)
        with self.assertRaises(_DemoError):
            client.get_json("/thing")
        self.assertEqual(opener.calls, 1)


class EnsureJsonObjectTests(unittest.TestCase):
    def test_returns_a_dict_unchanged(self) -> None:
        client = _DemoClient("http://demo:9000", "t")
        payload = {"MediaContainer": {}}
        self.assertIs(client._ensure_json_object(payload, "/x"), payload)

    def test_non_object_becomes_error_class_naming_the_path(self) -> None:
        client = _DemoClient("http://demo:9000", "t")
        for payload in ([1, 2, 3], "text", 5):
            with self.assertRaises(_DemoError) as ctx:
                client._ensure_json_object(payload, "/library/sections")
            self.assertIn("non-object JSON body from /library/sections", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
