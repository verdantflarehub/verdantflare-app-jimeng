"""Exercise the real CLI wrapper with isolated child processes and no network."""
import json
from pathlib import Path
import sys
import subprocess
from unittest.mock import patch
import tempfile
import unittest

from jimeng_gateway.cli import DreaminaCLI, ProviderError


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cli = DreaminaCLI(self.root / "fixture", self.root / "state")

    def run_cli(self, *, stdout=b"", stderr=b"", exit_code=1):
        # Use real stdout/stderr file descriptors, including non-UTF8 and empty output.
        self.cli.executable.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"sys.stdout.buffer.write({stdout!r})\n"
            f"sys.stderr.buffer.write({stderr!r})\n"
            f"sys.exit({exit_code})\n"
        )
        self.cli.executable.chmod(0o700)
        args = ["node", "promote", "video-sample"]
        if sys.platform == "win32":
            # Windows CreateProcess cannot invoke a shebang script directly.
            launch = subprocess.Popen
            with patch("jimeng_gateway.cli.subprocess.Popen",
                       side_effect=lambda cmd, **kwargs: launch([sys.executable, *cmd], **kwargs)):
                return self.cli.run_json(args)
        return self.cli.run_json(args)

    def test_official_failure_envelope_on_either_stream(self):
        for code, exit_code, message, expected in [
            (2, 2, "The request parameters are invalid.", "invalid_request"),
            (3, 3, "Authentication is required.", "authorization_required"),
            (11, 11, "The video sample has expired.", "sample_expired"),
            (11, 11, "视频样片已过期。", "sample_expired"),
            (10, 10, "There are insufficient credits.", "quota_exhausted"),
            (10, 10, "It was not approved, submitted, or charged.", "cost_unknown"),
            (11, 11, "Risk control rejected the request.", "provider_rejected"),
            (40011, 10, "insufficient credits", "acceptance_unknown"),
            (40012, 1, "Authentication is required.", "acceptance_unknown"),
            (40014, 1, "credit check", "acceptance_unknown"),
            (2, 20, "The request parameters are invalid.", "acceptance_unknown"),
            (999, 1, "network unavailable", "acceptance_unknown"),
        ]:
            data = json.dumps({"schemaVersion": "2", "ok": False,
                               "error": {"code": code, "message": message, "reason": "private"}}).encode()
            for stream in ("stdout", "stderr"):
                with self.subTest(stream=stream, code=code, message=message):
                    with self.assertRaises(ProviderError) as result:
                        self.run_cli(**{stream: data}, exit_code=exit_code)
                    self.assertEqual(result.exception.code, expected)
                    self.assertEqual(result.exception.exit_code, exit_code)
                    self.assertNotIn("private", repr(vars(result.exception)))

    def test_only_stdout_and_clean_exit_can_confirm_success(self):
        success = b'{"ok":true,"data":{"submitId":"abc"}}'
        problem = b'{"ok":false,"error":{"code":2}}'
        self.assertEqual(self.run_cli(stdout=success, stderr=problem, exit_code=0)["data"]["submitId"], "abc")
        for stdout, stderr, rc, expected in [
            (success, problem, 2, "acceptance_unknown"),
            (b"", success, 0, "provider_failed"),
            (b"warning", problem, 2, "invalid_request"),
            (b"[]", b"\xff", 2, "provider_failed"),
            (b"", b"", 1, "provider_failed"),
            (b"", b'{"ok":false,"error":"private"}', 2, "provider_failed"),
        ]:
            with self.subTest(expected=expected, rc=rc):
                with self.assertRaises(ProviderError) as result:
                    self.run_cli(stdout=stdout, stderr=stderr, exit_code=rc)
                self.assertEqual(result.exception.code, expected)
