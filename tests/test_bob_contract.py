"""Offline tests for Bob contract ver_1.3 proposals, apply entry points, run.py and BOB_SETTINGS."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from apply import main as apply_main
from tools.gwoscrm import cli, client
from tools.gwoscrm.errors import CRMError
from tools.gwoscrm.settings import load_settings


def _sample_spec():
    return {
        "account": "demand",
        "name": "Bob test push",
        "segment_id": 123,
        "title": "Hello",
        "body": "A ride awaits",
        "devices": ["android", "ios"],
        "android_channel_id": "test-channel",
        "delivery": {"type": "now"},
    }


class BobContractTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.create_connection"):
            blocker = patch(target, side_effect=AssertionError("Network is forbidden in offline tests"))
            blocker.start()
            self.addCleanup(blocker.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.spec_file = self.root / "spec.json"
        self.spec_file.write_text(json.dumps(_sample_spec()), encoding="utf-8")
        self.result_dir = self.root / "result"
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()

    def _invoke_cli(self, *args, env=None):
        stream = io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), redirect_stdout(stream):
            code = cli.main(list(args))
        return code, json.loads(stream.getvalue())

    def test_launch_propose_writes_bob_result_without_credentials_or_network(self):
        code, result = self._invoke_cli(
            "launch-propose", "--spec", str(self.spec_file), "--rationale", "Weekly nudge",
            env={"BOB_RESULT_DIR": str(self.result_dir)},
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["operation"], "launch-propose")
        self.assertFalse(result["campaign_created"])
        self.assertNotIn("approval_id", result)
        saved = json.loads((self.result_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["kind"], "proposal")
        self.assertEqual(saved["proposal"]["kind"], "launch")
        self.assertEqual(saved["proposal"]["spec"], _sample_spec())
        self.assertEqual(saved["proposal"]["rationale"], "Weekly nudge")
        self.assertEqual(len(saved["proposal"]["changes"]), 1)

    def test_launch_propose_includes_approval_id_without_leaking_secrets(self):
        code, result = self._invoke_cli(
            "launch-propose", "--spec", str(self.spec_file),
            env={
                "BOB_RESULT_DIR": str(self.result_dir),
                "DEMAND_CLEVERTAP_ACCOUNT_ID": "dummy-id",
                "DEMAND_CLEVERTAP_PASSCODE": "dummy-pass",
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(result["approval_id"]), 64)
        self.assertNotIn("dummy-id", json.dumps(result))
        self.assertNotIn("dummy-pass", json.dumps(result))

    def test_stop_propose_writes_bob_result_without_network(self):
        code, result = self._invoke_cli(
            "stop-propose", "--account", "supply", "--campaign-id", "424242", "--rationale", "Copy typo",
            env={"BOB_RESULT_DIR": str(self.result_dir)},
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["operation"], "stop-propose")
        self.assertFalse(result["stopped"])
        saved = json.loads((self.result_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["kind"], "proposal")
        self.assertEqual(saved["proposal"]["kind"], "stop")
        self.assertEqual(saved["proposal"]["account"], "supply")
        self.assertEqual(saved["proposal"]["campaign_id"], 424242)

    def test_apply_launch_executes_once_and_blocks_duplicate_via_bob_data_dir(self):
        _, proposed = self._invoke_cli(
            "launch-propose", "--spec", str(self.spec_file),
            env={"BOB_RESULT_DIR": str(self.result_dir)},
        )
        proposal_file = self.root / "proposal.json"
        proposal_file.write_text(json.dumps(proposed["proposal"]), encoding="utf-8")
        env = {
            "BOB_PROPOSAL_FILE": str(proposal_file),
            "BOB_RESULT_DIR": str(self.result_dir),
            "BOB_DATA_DIR": str(self.data_dir),
            "DEMAND_CLEVERTAP_ACCOUNT_ID": "dummy-id",
            "DEMAND_CLEVERTAP_PASSCODE": "dummy-pass",
        }
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"status":"success","id":777888}'

        with patch.object(client, "build_opener", return_value=opener):
            out = io.StringIO()
            with redirect_stdout(out):
                code = apply_main.main(["launch"], env=env)
            self.assertEqual(code, 0)
            self.assertIn("777888", out.getvalue())
            saved = json.loads((self.result_dir / "result.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["complete"])
            self.assertEqual(saved["receipts"][0]["campaign_id"], 777888)
            self.assertTrue((self.data_dir / ".crm-state").is_dir())

            err = io.StringIO()
            with redirect_stderr(err):
                dup_code = apply_main.main(["launch"], env=env)
            self.assertEqual(dup_code, 2)
            opener.open.assert_called_once()

    def test_apply_stop_executes_with_approved_proposal(self):
        _, proposed = self._invoke_cli(
            "stop-propose", "--account", "demand", "--campaign-id", "555666",
            env={"BOB_RESULT_DIR": str(self.result_dir)},
        )
        proposal_file = self.root / "stop-proposal.json"
        proposal_file.write_text(json.dumps(proposed["proposal"]), encoding="utf-8")
        env = {
            "BOB_PROPOSAL_FILE": str(proposal_file),
            "BOB_RESULT_DIR": str(self.result_dir),
            "DEMAND_CLEVERTAP_ACCOUNT_ID": "dummy-id",
            "DEMAND_CLEVERTAP_PASSCODE": "dummy-pass",
        }
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"status":"success","campaign_id":555666,"state":"stopped"}'
        with patch.object(client, "build_opener", return_value=opener):
            out = io.StringIO()
            with redirect_stdout(out):
                code = apply_main.main(["stop"], env=env)
        self.assertEqual(code, 0)
        saved = json.loads((self.result_dir / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["complete"])
        self.assertEqual(saved["receipts"][0]["state"], "stopped")

    def test_apply_rejects_mismatched_kind_without_network(self):
        proposal_file = self.root / "bad.json"
        proposal_file.write_text(json.dumps({"kind": "stop", "account": "demand", "campaign_id": 1}), encoding="utf-8")
        err = io.StringIO()
        with patch.object(client, "build_opener") as factory, redirect_stderr(err):
            code = apply_main.main(["launch"], env={"BOB_PROPOSAL_FILE": str(proposal_file)})
        self.assertEqual(code, 2)
        factory.assert_not_called()

    def test_bob_settings_sets_region_and_timeout_below_explicit_env(self):
        env_file = self.root / "missing.env"
        settings = load_settings(
            "demand", env_file,
            environ={"BOB_SETTINGS": json.dumps({"clevertap_region": "in1", "clevertap_timeout_seconds": 90})},
        )
        self.assertEqual(settings.region, "in1")
        self.assertEqual(settings.base_url, "https://in1.api.clevertap.com")
        self.assertEqual(settings.timeout_seconds, 90)
        override = load_settings(
            "demand", env_file,
            environ={
                "BOB_SETTINGS": json.dumps({"clevertap_region": "in1", "clevertap_timeout_seconds": 90}),
                "CLEVERTAP_TIMEOUT_SECONDS": "60",
            },
        )
        self.assertEqual(override.timeout_seconds, 60)
        with self.assertRaises(CRMError):
            load_settings("demand", env_file, environ={"BOB_SETTINGS": "not-json"})

    def test_run_py_help_lists_all_documented_flags(self):
        plugin_root = Path(__file__).resolve().parents[1]
        expected = {
            "config-check": ["--account"],
            "plan": ["--spec"],
            "estimate": ["--spec", "--dry-run"],
            "launch-propose": ["--spec", "--rationale"],
            "stop-propose": ["--account", "--campaign-id", "--rationale"],
        }
        for cmd, flags in expected.items():
            proc = subprocess.run(
                [sys.executable, "run.py", cmd, "--help"],
                cwd=plugin_root, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{cmd}: {proc.stderr}")
            for flag in flags:
                self.assertIn(flag, proc.stdout + proc.stderr, msg=f"{cmd} missing {flag}")


if __name__ == "__main__":
    unittest.main()
