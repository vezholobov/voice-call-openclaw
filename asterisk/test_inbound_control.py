"""Deterministic tests for the fail-closed inbound Asterisk control path."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HELPER = ROOT / "scripts" / "novofon_inbound_session.sh"
EXTENSIONS = ROOT / "conf" / "extensions.conf"
COMPOSE = ROOT / "docker-compose.yml"
VALID_UUID = "11111111-2222-3333-4444-555555555555"


class HelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = Path(self.tmp_ctx.name)
        self.curl_log = self.tmp / "curl.log"
        self.curl_config = self.tmp / "control.curlrc"
        self.curl_config.write_text('header = "X-Test: enabled"\n', encoding="utf-8")
        curl = self.tmp / "curl"
        curl.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$FAKE_CURL_LOG\"\n"
            "printf '%s' \"$FAKE_CURL_RESPONSE\"\nexit \"$FAKE_CURL_EXIT\"\n",
            encoding="utf-8",
        )
        curl.chmod(curl.stat().st_mode | stat.S_IXUSR)

    def run_helper(
        self,
        call_id: str = VALID_UUID,
        caller: str = "+1234567",
        called: str = "+7654321",
        response: str = '{"ok":true,"callId":"test"}',
        curl_exit: int = 0,
        config: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            PATH=f"{self.tmp}:{env.get('PATH', '')}",
            FAKE_CURL_LOG=str(self.curl_log),
            FAKE_CURL_RESPONSE=response,
            FAKE_CURL_EXIT=str(curl_exit),
            NOVOFON_CONTROL_CURL_CONFIG=str(config or self.curl_config),
        )
        return subprocess.run(
            [str(HELPER), call_id, caller, called],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_success_posts_sanitized_json_with_short_timeouts(self) -> None:
        result = self.run_helper(caller="+1 (234) 567; rm -rf /", called="+7ABC654321")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"ok":true}')
        args = self.curl_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("--config", args)
        self.assertIn(str(self.curl_config), args)
        self.assertIn("--connect-timeout", args)
        self.assertIn("1.5", args)
        self.assertIn("--max-time", args)
        self.assertIn("3", args)
        self.assertIn("Content-Type: application/json", args)
        body = args[args.index("--data") + 1]
        parsed = json.loads(body)
        self.assertEqual(parsed["callId"], VALID_UUID)
        self.assertEqual(parsed["caller"], "+1234567")
        self.assertEqual(parsed["from"], "+1234567")
        self.assertEqual(parsed["to"], "+7654321")
        self.assertNotIn("test-only-value", "\n".join(args))

    def test_success_output_stays_small_when_briefing_is_larger_than_asterisk_variable(self) -> None:
        response = json.dumps(
            {"ok": True, "briefing": "длинный briefing " * 1000},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        result = self.run_helper(response=response)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"ok":true}')
        self.assertLess(len(result.stdout), 32)

    def test_invalid_uuid_never_calls_control_plane(self) -> None:
        result = self.run_helper(call_id="not-a-uuid")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.curl_log.exists())

    def test_missing_curl_config_fails_closed(self) -> None:
        result = self.run_helper(config=self.tmp / "missing.curlrc")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.curl_log.exists())

    def test_http_or_invalid_json_response_fails_closed(self) -> None:
        http_error = self.run_helper(response="", curl_exit=22)
        self.assertNotEqual(http_error.returncode, 0)
        bad_json = self.run_helper(response='{"ok":false}')
        self.assertNotEqual(bad_json.returncode, 0)
        self.assertNotIn('"ok":true', bad_json.stdout)


class DialplanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = EXTENSIONS.read_text(encoding="utf-8")
        start = cls.text.index("[from-novofon]")
        end = cls.text.index("[from-internal]")
        cls.inbound = cls.text[start:end]
        cls.outbound = cls.text[end:]

    def test_control_check_and_rejection_precede_answer(self) -> None:
        helper = self.inbound.index("novofon_inbound_session.sh")
        decode = self.inbound.index("JSON_DECODE")
        reject = self.inbound.index("Hangup(21)")
        answer = self.inbound.index("n(duty-active),Answer()")
        self.assertLess(helper, decode)
        self.assertLess(decode, reject)
        self.assertLess(reject, answer)

    def test_success_reaches_audiosocket_and_outbound_is_untouched(self) -> None:
        self.assertLess(self.inbound.index("Answer()"), self.inbound.index("AudioSocket("))
        self.assertIn("PJSIP/${EXTEN}@novofon-out", self.outbound)
        self.assertNotIn("novofon_inbound_session.sh", self.outbound)

    def test_portable_mount_and_placeholders_exist(self) -> None:
        compose = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("./scripts/novofon_inbound_session.sh:/var/lib/asterisk/voice/novofon/novofon_inbound_session.sh:ro", compose)
        self.assertIn("__AST_HOST__", self.text)
        self.assertIn("__AS_PORT__", self.text)


if __name__ == "__main__":
    unittest.main()
