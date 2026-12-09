import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import naza_rotate
from naza_rotation.controller import Controller
from naza_rotation.demo import SimulationBackend, run_demo


class RotationCLITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="naza-cli-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.config_path = self.directory / "config.json"
        self.config = {
            "version": 1, "node_id": "test-node", "state_dir": str(self.directory / "state"),
            "timezone": "America/New_York", "high_threshold_ppm": 1_000_000, "max_key_age_days": 30,
            "ssh": {
                "host": "private-node.example.invalid", "user": "naza-node",
                "known_hosts": str(self.directory / "known_hosts"),
                "node_helper": "/opt/naza/naza_node.py", "remote_state_dir": "/home/naza-node/.naza-node",
            },
        }
        self.write()

    def write(self, text=None):
        self.config_path.write_text(text if text is not None else json.dumps(self.config))
        self.config_path.chmod(0o600)

    def invoke(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = naza_rotate.main(argv)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_private_bounded_config_loads_without_resolving_ssh(self):
        with mock.patch("naza_rotate._backend", side_effect=AssertionError("unexpected backend")):
            self.assertEqual(naza_rotate.load_config(self.config_path), self.config)

    def test_symlink_public_permissions_and_oversized_files_are_rejected(self):
        self.config_path.chmod(0o644)
        with self.assertRaisesRegex(naza_rotate.ConfigurationError, "owner_private"):
            naza_rotate.load_config(self.config_path)
        self.config_path.chmod(0o600)
        alias = self.directory / "alias.json"
        alias.symlink_to(self.config_path)
        with self.assertRaisesRegex(naza_rotate.ConfigurationError, "unavailable"):
            naza_rotate.load_config(alias)
        self.write(" " * (naza_rotate.MAX_CONFIG_BYTES + 1))
        with self.assertRaisesRegex(naza_rotate.ConfigurationError, "type_or_size"):
            naza_rotate.load_config(self.config_path)

    def test_duplicate_unknown_and_invalid_fields_fail_before_backend(self):
        original = json.dumps(self.config)
        mutations = [
            original.replace('"version": 1', '"version": 2, "version": 1'),
            original[:-1] + ', "execute": "arbitrary"}',
            original.replace('"version": 1', '"version": true'),
            original.replace('"high_threshold_ppm": 1000000', '"high_threshold_ppm": NaN'),
            original.replace('"max_key_age_days": 30', '"max_key_age_days": 0'),
            original.replace('"test-node"', '"../test-node"'),
            original.replace('"America/New_York"', '"not-a-timezone"'),
            original.replace('"remote_state_dir": "/home/naza-node/.naza-node"', '"remote_state_dir": "relative"'),
            original.replace('"user": "naza-node"', '"user": "naza-node", "command": "arbitrary"'),
        ]
        for text in mutations:
            with self.subTest(text=text[:30]):
                self.write(text)
                with self.assertRaises(naza_rotate.ConfigurationError):
                    naza_rotate.load_config(self.config_path)

    def test_uninitialized_status_never_constructs_backend(self):
        with mock.patch("naza_rotate._backend", side_effect=AssertionError("network path reached")):
            code, stdout, stderr = self.invoke(["status", "--config", str(self.config_path)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["outcome"], "not_initialized")
        self.assertEqual(stderr, "")
        self.assertFalse(Path(self.config["state_dir"]).exists())

    def test_initialized_status_uses_no_backend_or_process_and_redacts_target(self):
        controller = Controller(self.config["state_dir"], "test-node", SimulationBackend(), high_threshold_ppm=1_000_000)
        try:
            controller.run()
        finally:
            controller.close()
        with mock.patch("naza_rotate._backend", side_effect=AssertionError("backend constructed")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("process started")):
            code, stdout, stderr = self.invoke(["status", "--config", str(self.config_path)])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(stdout)["network_contacted"])
        self.assertNotIn(self.config["ssh"]["host"], stdout + stderr)
        self.assertNotIn(str(self.directory), stdout + stderr)

    def test_run_requires_explicit_local_initialization(self):
        with mock.patch("naza_rotate._backend", side_effect=AssertionError("backend constructed")):
            code, stdout, stderr = self.invoke(["run", "--config", str(self.config_path)])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr)["error"], "local_initialization_required")

    def test_init_is_local_and_does_not_claim_remote_enrollment(self):
        backend, controller = mock.Mock(), mock.Mock()
        backend.initialize.return_value = SimulationBackend().active
        identity = self.directory / "secret-bootstrap"
        with mock.patch("naza_rotate._backend", return_value=backend), \
                mock.patch("naza_rotate._controller", return_value=controller):
            code, stdout, stderr = self.invoke(["init", "--config", str(self.config_path), "--identity", str(identity)])
        self.assertEqual(code, 0)
        backend.initialize.assert_called_once_with(identity)
        controller.close.assert_called_once()
        report = json.loads(stdout)
        self.assertFalse(report["network_contacted"])
        self.assertEqual(report["remote_enrollment"], "required")
        self.assertNotIn(str(identity), stdout + stderr)

    def test_pending_failure_requests_retry_but_review_does_not_autoretry(self):
        state = Path(self.config["state_dir"])
        (state / "ssh").mkdir(parents=True)
        (state / "ssh" / "current.json").write_text("{}")
        for outcome, expected in (("pending_retry", 1), ("evidence_after_rotation_requires_review", 3), ("completed", 0)):
            controller = mock.Mock()
            controller.run.return_value = {"outcome": outcome, "phase": "COMPLETE" if expected == 0 else "KEY_STAGED"}
            with mock.patch("naza_rotate._backend", return_value=mock.Mock()), \
                    mock.patch("naza_rotate._controller", return_value=controller):
                code, stdout, stderr = self.invoke(["run", "--config", str(self.config_path), "--evidence", "key_exposure"])
            self.assertEqual(code, expected)
            controller.run.assert_called_once_with(evidence="key_exposure")
            controller.close.assert_called_once()
            self.assertEqual(json.loads(stdout)["mode"], "live")
            self.assertEqual(stderr, "")

    def test_unexpected_exception_text_is_not_logged(self):
        with mock.patch("naza_rotate._backend", side_effect=RuntimeError("PRIVATE_KEY_OR_TARGET_DATA")):
            code, stdout, stderr = self.invoke(["init", "--config", str(self.config_path), "--identity", "/private/path"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stderr), {"error": "operation_failed"})
        self.assertNotIn("PRIVATE", stdout + stderr)

    def test_live_cli_has_no_clock_or_score_override(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped:
            naza_rotate.main(["run", "--config", str(self.config_path), "--now", "SECRET_ARGUMENT"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertNotIn("SECRET_ARGUMENT", stderr.getvalue())

    def test_demo_runs_control_flow_without_native_processes_or_real_keys(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("native process started")):
            report = run_demo()
        self.assertEqual(report["mode"], "simulation")
        self.assertFalse(report["network_contacted"])
        self.assertFalse(report["real_keys_generated"])
        self.assertTrue(all(report["checks"].values()))
        self.assertEqual(report["passed"], len(report["checks"]))


if __name__ == "__main__":
    unittest.main()
