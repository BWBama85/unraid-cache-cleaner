"""Guards scripts/announce-disruption.sh: its two channels, exit codes, and that the webhook stays secret."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "announce-disruption.sh"
HOOK = "https://discord.com/api/webhooks/123456789/AbC_dEf-123"

STUB_CURL = """#!/bin/sh
dir=$(dirname "$0")
printf '%s\\n' "$@" > "$dir/curl.args"
cat > "$dir/curl.stdin"
printf '%s' "${STUB_HTTP_CODE:-204}"
"""
STUB_NOTIFY = """#!/bin/sh
printf '%s\\n' "$@" > "$(dirname "$0")/notify.args"
exit "${STUB_NOTIFY_RC:-0}"
"""
STUB_LOGGER = """#!/bin/sh
printf '%s\\n' "$@" > "$(dirname "$0")/logger.args"
"""


class AnnounceDisruptionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        for name, body in (("curl", STUB_CURL), ("notify", STUB_NOTIFY), ("logger", STUB_LOGGER)):
            path = self.dir / name
            path.write_text(body)
            path.chmod(0o755)
        self.hook_file = self.dir / "discord-webhook"
        self.hook_file.write_text(HOOK + "\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_script(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        base = dict(os.environ)
        base.update({
            "ANNOUNCE_WEBHOOK_FILE": str(self.hook_file),
            "ANNOUNCE_NOTIFY": str(self.dir / "notify"),
            "ANNOUNCE_CURL": str(self.dir / "curl"),
            "ANNOUNCE_LOGGER": str(self.dir / "logger"),
            "ANNOUNCE_HOST": "unraid",
        })
        base.update(env)
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=base)

    def curl_body(self) -> dict:
        args = (self.dir / "curl.args").read_text().splitlines()
        return json.loads(args[args.index("--data-binary") + 1])

    def test_start_reaches_both_channels(self) -> None:
        proc = self.run_script("start", "dk-predictions #7", "reboot test", "10")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["discord: sent", "notify: sent"])
        body = self.curl_body()
        self.assertIn("**unraid**: dk-predictions #7 is starting: reboot test (expect ~10 min)", body["content"])
        self.assertEqual(body["allowed_mentions"], {"parse": []})
        notify = (self.dir / "notify.args").read_text().splitlines()
        self.assertEqual(notify[notify.index("-i") + 1], "warning")
        self.assertEqual(notify[notify.index("-e") + 1], "unraid-disruption")
        logged = (self.dir / "logger.args").read_text().splitlines()
        self.assertEqual(logged[:2], ["-t", "announce-disruption"])
        self.assertIn("start who=dk-predictions #7 what=reboot test minutes=10", logged)

    def test_done_is_a_normal_notice(self) -> None:
        proc = self.run_script("done", "dk-predictions #7", "reboot test")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("finished: reboot test", self.curl_body()["content"])
        notify = (self.dir / "notify.args").read_text().splitlines()
        self.assertEqual(notify[notify.index("-i") + 1], "normal")

    def test_webhook_only_reaches_curl_on_stdin(self) -> None:
        proc = self.run_script("start", "me", "array stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.dir / "curl.stdin").read_text(), 'url = "%s"\n' % HOOK)
        self.assertNotIn(HOOK, (self.dir / "curl.args").read_text())
        self.assertNotIn(HOOK, proc.stdout + proc.stderr)
        self.assertNotIn("webhooks", (self.dir / "logger.args").read_text())

    def test_quotes_and_control_characters_stay_valid_json(self) -> None:
        proc = self.run_script("start", 'a "quoted" \\ name', "line\none\tstop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        content = self.curl_body()["content"]
        self.assertIn('a "quoted" \\ name is starting: lineonestop', content)

    def test_missing_webhook_still_notifies(self) -> None:
        self.hook_file.unlink()
        proc = self.run_script("start", "me", "reboot")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(),
                         ["discord: not sent (no webhook at %s)" % self.hook_file, "notify: sent"])
        self.assertFalse((self.dir / "curl.args").exists())

    def test_webhook_file_that_is_not_a_webhook_is_not_used(self) -> None:
        self.hook_file.write_text("https://example.com/collect?x=1\n")
        proc = self.run_script("start", "me", "reboot")
        self.assertIn("discord: not sent (webhook file is not a Discord webhook URL)", proc.stdout)
        self.assertNotIn("example.com", proc.stdout)
        self.assertFalse((self.dir / "curl.args").exists())

    def test_discord_error_is_reported_with_its_status(self) -> None:
        proc = self.run_script("start", "me", "reboot", STUB_HTTP_CODE="500")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("discord: not sent (HTTP 500)", proc.stdout)

    def test_nothing_delivered_exits_1(self) -> None:
        proc = self.run_script("start", "me", "reboot", STUB_HTTP_CODE="000", STUB_NOTIFY_RC="1")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.splitlines(), ["discord: not sent (no answer from Discord)",
                                                    "notify: not sent (notify failed or took over 20 s)"])

    def test_bad_arguments_exit_2_and_send_nothing(self) -> None:
        for args in ((), ("start", "me"), ("reboot", "me", "now"), ("start", "me", "x", "soon"),
                     ("done", "me", "x", "5"), ("start", "", "x"), ("start", "me", "\n")):
            with self.subTest(args=args):
                proc = self.run_script(*args)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("usage:", proc.stderr)
                self.assertFalse((self.dir / "curl.args").exists())
                self.assertFalse((self.dir / "notify.args").exists())


if __name__ == "__main__":
    unittest.main()
