"""Tests for the qBittorrent client login and redirect handling."""

from __future__ import annotations

import io
import json
import urllib.error
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from _fake_http import FakeHTTPHandler as _FakeHTTPHandler
from _fake_http import FakeHTTPResponse as _FakeHTTPResponse
from unraid_cache_cleaner.qbittorrent import QbittorrentClient, QbittorrentClientError


# --------------------------------------------------------------------------- #
# Redirect safety — real opener, fake socket layer (see tests/_fake_http.py)    #
# --------------------------------------------------------------------------- #

def _client_with_fake(base_url: str, responder):
    client = QbittorrentClient(base_url, "admin", "secret")
    fake = _FakeHTTPHandler(responder)
    client._opener.add_handler(fake)
    return client, fake


_LOGIN_HEADERS = "Set-Cookie: SID=SECRET-SID-COOKIE; path=/\n"


class RedirectSafetyTests(unittest.TestCase):
    def test_cross_host_redirect_refused_no_cookie_or_referer_leak(self) -> None:
        def responder(req):
            if req.get_method() == "POST":  # /api/v2/auth/login
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            return _FakeHTTPResponse(302, "Location: http://evil.example/steal\n")

        client, fake = _client_with_fake("http://qbt:8080", responder)

        with self.assertRaises(QbittorrentClientError) as ctx:
            client.fetch_torrents()

        self.assertIn("refusing to follow", str(ctx.exception))
        # Login populated the SID cookie, so a credential existed that *could*
        # have leaked — the guard is what stops it.
        self.assertIn("SID", {c.name for c in client._cookie_jar})
        # The redirect target is never contacted, so neither the SID cookie nor
        # the Referer base URL can reach it.
        hosts = [urlparse(r.full_url).hostname for r in fake.requests]
        self.assertEqual(set(hosts), {"qbt"})
        for req in fake.requests:
            self.assertNotIn("evil.example", req.full_url)

    def test_tls_downgrade_redirect_refused(self) -> None:
        def responder(req):
            if req.get_method() == "POST":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            return _FakeHTTPResponse(302, "Location: http://qbt:8080/steal\n")

        client, fake = _client_with_fake("https://qbt:8080", responder)

        with self.assertRaises(QbittorrentClientError) as ctx:
            client.fetch_torrents()

        self.assertIn("refusing to follow", str(ctx.exception))
        self.assertEqual({urlparse(r.full_url).scheme for r in fake.requests}, {"https"})

    def test_same_host_redirect_followed_recarries_cookie_and_referer(self) -> None:
        torrents = json.dumps(
            [{"hash": "abc", "name": "t", "state": "pausedUP",
              "save_path": "/data", "content_path": "/data/t", "progress": 1.0}]
        ).encode("utf-8")

        def responder(req):
            if req.get_method() == "POST":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            if urlparse(req.full_url).path == "/api/v2/torrents/info":
                return _FakeHTTPResponse(302, "Location: http://qbt:8080/relocated\n")
            return _FakeHTTPResponse(200, "Content-Type: application/json\n", torrents)

        client, fake = _client_with_fake("http://qbt:8080", responder)

        result = client.fetch_torrents()

        self.assertEqual(len(result), 1)
        followed = fake.requests[-1]
        self.assertEqual(urlparse(followed.full_url).path, "/relocated")
        # The followed same-host request still carries the cookie and Referer.
        self.assertIn("SID=SECRET-SID-COOKIE", followed.get_header("Cookie", ""))
        self.assertEqual(followed.get_header("Referer"), "http://qbt:8080")


class RetryTests(unittest.TestCase):
    """Inherited JsonHttpClient retry, exercised through the real qBittorrent flow."""

    @staticmethod
    def _client(responder, *, max_attempts):
        client = QbittorrentClient(
            "http://qbt:8080", "admin", "secret", max_attempts=max_attempts
        )
        client.backoff_seconds = 0  # no real waiting in tests
        client._slept = []
        client._sleep = client._slept.append
        fake = _FakeHTTPHandler(responder)
        client._opener.add_handler(fake)
        return client

    def test_login_post_is_never_retried(self) -> None:
        # A 5xx on the login POST must not be replayed even with retries enabled —
        # re-POSTing a credential is not idempotent.
        posts = {"n": 0}

        def responder(req):
            if req.get_method() == "POST":
                posts["n"] += 1
                return _FakeHTTPResponse(503, "", b"busy")
            return _FakeHTTPResponse(200, "Content-Type: application/json\n", b"[]")

        client = self._client(responder, max_attempts=3)
        with self.assertRaises(QbittorrentClientError) as ctx:
            client.fetch_torrents()  # calls login() first
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(posts["n"], 1)  # login attempted exactly once
        self.assertEqual(client._slept, [])  # no backoff for a POST

    def test_get_torrents_retries_5xx_then_succeeds(self) -> None:
        state = {"info": 0}

        def responder(req):
            if req.get_method() == "POST":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            state["info"] += 1
            if state["info"] == 1:
                return _FakeHTTPResponse(503, "", b"busy")
            return _FakeHTTPResponse(200, "Content-Type: application/json\n", b"[]")

        client = self._client(responder, max_attempts=3)
        self.assertEqual(client.fetch_torrents(), [])
        self.assertEqual(state["info"], 2)  # the GET was retried once
        self.assertEqual(client._slept, [0])


class LoginTests(unittest.TestCase):
    def _client(self) -> QbittorrentClient:
        return QbittorrentClient("http://qbt:8080", "admin", "secret")

    def test_login_accepts_ok(self) -> None:
        client = self._client()
        with mock.patch.object(client, "_request", return_value="Ok."):
            client.login()
        self.assertTrue(client._authenticated)

    def test_login_accepts_empty_bypass_response(self) -> None:
        # qBittorrent returns an empty 204 body when the client is auth-bypassed
        # (whitelisted subnet or localhost). That must count as success.
        client = self._client()
        with mock.patch.object(client, "_request", return_value=""):
            client.login()
        self.assertTrue(client._authenticated)

    def test_login_rejects_fails(self) -> None:
        client = self._client()
        with mock.patch.object(client, "_request", return_value="Fails."):
            with self.assertRaises(QbittorrentClientError):
                client.login()
        self.assertFalse(client._authenticated)

    def test_a_login_error_never_carries_the_response_body(self) -> None:
        # A proxy that rejects the login can echo the submitted form, JSON-escaped or not.
        echoed = json.dumps({"error": "denied", "form": {"username": "admin", "password": 'ab"cd'}})
        client = self._client()
        # Through the real error mapping: a 400 whose body echoes the form.
        error = urllib.error.HTTPError("http://qbt:8080/api/v2/auth/login", 400, "Bad", {}, io.BytesIO(echoed.encode()))
        with mock.patch.object(client._opener, "open", side_effect=error):
            with self.assertRaises(QbittorrentClientError) as raised:
                client.login()
        self.assertEqual(
            str(raised.exception),
            "qBittorrent login failed at /api/v2/auth/login (HTTP 400 Bad Request): "
            "HTTP 400 from qBittorrent (Bad Request)",
        )
        self.assertEqual(raised.exception.status_code, 400)
        # A refused login redirect, through the real redirect handler, keeps its diagnosis and
        # shows the status with its standard phrase.
        redirecting, _fake = _client_with_fake(
            "http://qbt:8080", lambda req: _FakeHTTPResponse(302, "Location: http://evil.example/\n")
        )
        with self.assertRaises(QbittorrentClientError) as redirected:
            redirecting.login()
        self.assertIn("HTTP 302 Found", str(redirected.exception))
        self.assertIn("refusing to follow", str(redirected.exception))
        with mock.patch.object(client, "_request", return_value=f"rejected {echoed}"):
            with self.assertRaises(QbittorrentClientError) as unexpected:
                client.login()
        self.assertNotIn("cd", str(unexpected.exception))
        self.assertNotIn("password", str(unexpected.exception))


if __name__ == "__main__":
    unittest.main()
