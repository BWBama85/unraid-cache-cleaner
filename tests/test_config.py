"""Configuration parsing tests."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.config import (
    DEFAULT_EXCLUDED_GLOBS,
    Config,
    _parse_glob_list,
    _parse_hash_mode,
    _parse_str_list,
)


class ConfigTests(unittest.TestCase):
    def test_excluded_globs_default_when_unset(self) -> None:
        self.assertEqual(_parse_glob_list(None), DEFAULT_EXCLUDED_GLOBS)
        self.assertEqual(_parse_glob_list(""), DEFAULT_EXCLUDED_GLOBS)

    def test_parse_str_list(self) -> None:
        self.assertEqual(_parse_str_list(None), ())
        self.assertEqual(_parse_str_list("  "), ())
        self.assertEqual(_parse_str_list("1, 2 ,,3"), ("1", "2", "3"))

    def test_excluded_globs_merge_with_defaults(self) -> None:
        result = _parse_glob_list("*.nfo, *.part , keep.log")
        # defaults come first, in order
        self.assertEqual(result[: len(DEFAULT_EXCLUDED_GLOBS)], DEFAULT_EXCLUDED_GLOBS)
        # user globs are appended
        self.assertIn("*.nfo", result)
        self.assertIn("keep.log", result)
        # a user glob that is already a default is not duplicated
        self.assertEqual(result.count("*.part"), 1)

    def test_from_env_parses_lists_and_booleans(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "QBITTORRENT_URL": "http://qbt:8080",
                "QBITTORRENT_USERNAME": "admin",
                "QBITTORRENT_PASSWORD": "secret",
                "WATCH_PATHS": "/data,/downloads/media",
                "DRY_RUN": "false",
                "DELETE_EMPTY_DIRS": "true",
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertEqual(config.qbittorrent_url, "http://qbt:8080")
                self.assertEqual(config.watch_paths, (Path("/data"), Path("/downloads/media")))
                self.assertFalse(config.dry_run)
                self.assertTrue(config.delete_empty_dirs)
                self.assertTrue(config.state_db_path.parent.exists())
                self.assertTrue(config.report_path.parent.exists())
                self.assertTrue(config.plex_duplicate_report_path.parent.exists())

    def test_http_max_attempts_defaults_to_single_attempt(self) -> None:
        # Retries are opt-in: unset ⇒ 1 attempt, preserving the historical
        # single-try behavior for every service client.
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(Config.from_env().http_max_attempts, 1)

    def test_http_max_attempts_parsed_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
                "HTTP_MAX_ATTEMPTS": "3",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(Config.from_env().http_max_attempts, 3)

    def test_web_log_buffer_lines_default_zero_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            base = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            for raw, expected in ((None, 2000), ("0", 0), ("-5", 0), ("300", 300)):
                env = dict(base) if raw is None else {**base, "WEB_LOG_BUFFER_LINES": raw}
                with self.subTest(raw=raw), mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(Config.from_env().web_log_buffer_lines, expected)

    def test_plex_defaults_when_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertEqual(config.plex_url, "")
                self.assertEqual(config.plex_token, "")
                self.assertEqual(config.plex_sections, ())
                self.assertEqual(config.plex_timeout_seconds, 30)
                self.assertTrue(config.plex_verify_tls)

    def test_plex_env_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_URL": "http://plex:32400",
                "PLEX_TOKEN": "abc123",
                "PLEX_SECTIONS": "1, 2 ,3",
                "PLEX_TIMEOUT_SECONDS": "45",
                "PLEX_VERIFY_TLS": "false",
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertEqual(config.plex_url, "http://plex:32400")
                self.assertEqual(config.plex_token, "abc123")
                self.assertEqual(config.plex_sections, ("1", "2", "3"))
                self.assertEqual(config.plex_timeout_seconds, 45)
                self.assertFalse(config.plex_verify_tls)
                self.assertEqual(
                    config.plex_duplicate_report_path,
                    Path(tempdir) / "plex" / "dupes.json",
                )
                self.assertTrue(config.plex_duplicate_report_path.parent.exists())

    def test_arr_defaults_when_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertEqual(config.radarr_url, "")
                self.assertEqual(config.radarr_api_key, "")
                self.assertEqual(config.radarr_timeout_seconds, 30)
                self.assertTrue(config.radarr_verify_tls)
                self.assertEqual(config.sonarr_url, "")
                self.assertEqual(config.sonarr_api_key, "")
                self.assertEqual(config.sonarr_timeout_seconds, 30)
                self.assertTrue(config.sonarr_verify_tls)

    def test_arr_env_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
                "RADARR_URL": "http://radarr:7878",
                "RADARR_API_KEY": "rkey",
                "RADARR_TIMEOUT_SECONDS": "20",
                "RADARR_VERIFY_TLS": "false",
                "SONARR_URL": "http://sonarr:8989",
                "SONARR_API_KEY": "skey",
                "SONARR_TIMEOUT_SECONDS": "25",
                "SONARR_VERIFY_TLS": "false",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertEqual(config.radarr_url, "http://radarr:7878")
                self.assertEqual(config.radarr_api_key, "rkey")
                self.assertEqual(config.radarr_timeout_seconds, 20)
                self.assertFalse(config.radarr_verify_tls)
                self.assertEqual(config.sonarr_url, "http://sonarr:8989")
                self.assertEqual(config.sonarr_api_key, "skey")
                self.assertEqual(config.sonarr_timeout_seconds, 25)
                self.assertFalse(config.sonarr_verify_tls)

    def test_extract_defaults_when_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                # Extraction mutates the download path, so it is off by default.
                self.assertFalse(config.extract_enabled)
                self.assertEqual(config.extract_tool, "unar")
                self.assertEqual(config.extract_owner, "")
                self.assertEqual(config.extract_min_age_seconds, 300)
                self.assertEqual(config.extract_protect_seconds, 86400)

    def test_extract_env_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
                "EXTRACT_ENABLED": "true",
                "EXTRACT_TOOL": "/usr/bin/unar",
                "EXTRACT_OWNER": "99:100",
                "EXTRACT_MIN_AGE_SECONDS": "60",
                "EXTRACT_PROTECT_SECONDS": "3600",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertTrue(config.extract_enabled)
                self.assertEqual(config.extract_tool, "/usr/bin/unar")
                self.assertEqual(config.extract_owner, "99:100")
                self.assertEqual(config.extract_min_age_seconds, 60)
                self.assertEqual(config.extract_protect_seconds, 3600)

    def test_hash_mode_defaults_off(self) -> None:
        self.assertEqual(_parse_hash_mode(None), "off")
        self.assertEqual(_parse_hash_mode(""), "off")
        self.assertEqual(_parse_hash_mode("   "), "off")

    def test_hash_mode_parses_case_insensitively(self) -> None:
        self.assertEqual(_parse_hash_mode("PARTIAL"), "partial")
        self.assertEqual(_parse_hash_mode(" Full "), "full")
        self.assertEqual(_parse_hash_mode("off"), "off")

    def test_hash_mode_invalid_raises(self) -> None:
        with self.assertRaises(ValueError):
            _parse_hash_mode("sometimes")

    def test_hash_mode_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            base_env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, base_env, clear=True):
                self.assertEqual(Config.from_env().hash_mode, "off")  # default
            with mock.patch.dict(os.environ, {**base_env, "HASH_MODE": "full"}, clear=True):
                self.assertEqual(Config.from_env().hash_mode, "full")

    def test_hash_cache_from_env(self) -> None:
        # #92: the persistent hash cache is on by default with a /config sidecar path;
        # HASH_CACHE=false disables it and HASH_CACHE_PATH overrides the location.
        with tempfile.TemporaryDirectory() as tempdir:
            base_env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, base_env, clear=True):
                config = Config.from_env()
                self.assertTrue(config.hash_cache_enabled)  # default
                self.assertEqual(config.hash_cache_path, Path("/config/hash-cache.sqlite3"))
            override = {
                **base_env,
                "HASH_CACHE": "false",
                "HASH_CACHE_PATH": str(Path(tempdir) / "hc" / "cache.sqlite3"),
            }
            with mock.patch.dict(os.environ, override, clear=True):
                config = Config.from_env()
                self.assertFalse(config.hash_cache_enabled)
                self.assertEqual(config.hash_cache_path, Path(tempdir) / "hc" / "cache.sqlite3")
                # ensure_directories must NOT create the cache sidecar dir (off = no I/O);
                # it is created lazily by HashCache only when the hash pass runs.
                self.assertFalse((Path(tempdir) / "hc").exists())

    def test_web_defaults_are_fail_closed(self) -> None:
        # #34: the web viewer is opt-in for `service` (web_enabled=False) and
        # binds to loopback by default (fail-closed); exposing it on the LAN is an
        # explicit opt-in (the Unraid template sets 0.0.0.0).
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertFalse(config.web_enabled)
                self.assertEqual(config.web_bind_address, "127.0.0.1")
                self.assertEqual(config.web_port, 8080)

    def test_web_bind_blank_falls_back_to_loopback(self) -> None:
        # A present-but-blank WEB_BIND_ADDRESS (env-file `WEB_BIND_ADDRESS=`) must
        # not become "" (which binds all interfaces); it falls back to loopback.
        with tempfile.TemporaryDirectory() as tempdir:
            base = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            for blank in ("", "   "):
                with mock.patch.dict(os.environ, {**base, "WEB_BIND_ADDRESS": blank}, clear=True):
                    self.assertEqual(Config.from_env().web_bind_address, "127.0.0.1")

    def test_web_env_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
                "WEB_ENABLED": "true",
                "WEB_BIND_ADDRESS": "127.0.0.1",
                "WEB_PORT": "9191",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

                self.assertTrue(config.web_enabled)
                self.assertEqual(config.web_bind_address, "127.0.0.1")
                self.assertEqual(config.web_port, 9191)

    def test_web_action_defaults_are_fail_closed(self) -> None:
        # With nothing set, the Phase 2 action layer is off and dry-run-on: no
        # token, no path map. (#34)
        with tempfile.TemporaryDirectory() as tempdir:
            base = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
            }
            with mock.patch.dict(os.environ, base, clear=True):
                config = Config.from_env()
                self.assertFalse(config.web_actions_enabled)
                self.assertTrue(config.web_actions_dry_run)
                self.assertEqual(config.web_action_token, "")
                self.assertEqual(config.web_media_path_map, ())
                self.assertEqual(config.web_allowed_origins, ())
                # The action-history views stay LAN-readable by default (#82).
                self.assertFalse(config.web_action_history_auth)

    def test_web_action_env_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
                "WEB_ENABLE_ACTIONS": "true",
                "WEB_ACTIONS_DRY_RUN": "false",
                "WEB_ACTION_TOKEN": "s3cr3t",
                "WEB_MEDIA_PATH_MAP": "/mnt/user/Media:/media, /mnt/user/TV:/tv",
                "WEB_ALLOWED_ORIGINS": "https://media.example.com, http://192.168.1.5:8080",
                "WEB_ACTION_HISTORY_AUTH": "true",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()
                self.assertTrue(config.web_actions_enabled)
                self.assertFalse(config.web_actions_dry_run)
                self.assertEqual(config.web_action_token, "s3cr3t")
                self.assertTrue(config.web_action_history_auth)
                self.assertEqual(
                    config.web_media_path_map,
                    ((Path("/mnt/user/Media"), Path("/media")), (Path("/mnt/user/TV"), Path("/tv"))),
                )
                self.assertEqual(
                    config.web_allowed_origins,
                    ("https://media.example.com", "http://192.168.1.5:8080"),
                )

    def test_web_media_path_map_skips_malformed_entries(self) -> None:
        # An entry without a colon (or a blank side) can't map anything, so it is
        # dropped rather than raising — an unmapped path is later refused.
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "STATE_DB_PATH": str(Path(tempdir) / "state" / "db.sqlite3"),
                "REPORT_PATH": str(Path(tempdir) / "reports" / "last-run.json"),
                "PLEX_DUPLICATE_REPORT_PATH": str(Path(tempdir) / "plex" / "dupes.json"),
                "WEB_MEDIA_PATH_MAP": "no-colon-here,/plex:/ok,:blank,/other:",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config = Config.from_env()
                self.assertEqual(config.web_media_path_map, ((Path("/plex"), Path("/ok")),))

    def test_positional_config_still_constructs_without_action_fields(self) -> None:
        # The new fields are appended-with-defaults, so a positional Config(...)
        # that omits them still builds (CLAUDE.md contract).
        config = Config(
            "http://qbt:8080", "u", "p", 15, True, (Path("/data"),), 300, 0, 0,
            False, True, True, (), Path("/tmp/s.sqlite3"), Path("/tmp/r.json"), "INFO",
        )
        self.assertFalse(config.web_actions_enabled)
        self.assertTrue(config.web_actions_dry_run)
        self.assertEqual(config.web_media_path_map, ())


if __name__ == "__main__":
    unittest.main()
