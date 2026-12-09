"""Local native-key and mocked-node tests; no external host is contacted."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from naza_rotation.ssh import BackendError, SSHBackend, _capture, _json_bytes, _verified_handshake


TX = "a" * 32
LOG = b'''debug1: kex: algorithm: mlkem768x25519-sha256
debug1: kex: host key algorithm: ssh-ed25519
debug1: kex: server->client cipher: aes256-gcm@openssh.com MAC: <implicit> compression: none
debug1: kex: client->server cipher: aes256-gcm@openssh.com MAC: <implicit> compression: none
Authenticated to synthetic.invalid ([127.0.0.1]:22) using "publickey".
'''


class FakeNode:
    """An idempotent provisioned-node model, not an SSH server."""
    def __init__(self, old):
        self.active = old
        self.pending = None
        self.pending_tx = None
        self.last_tx = None
        self.calls = []
        self.fail_probe = False
        self.lose_retire_reply = False

    def request(self, identity, request):
        from naza_rotation.ssh import _public_key
        op = request["op"]
        self.calls.append((identity["fingerprint"], op))
        if op == "stage":
            assert identity["fingerprint"] == request["old_fingerprint"] == self.active
            self.pending = _public_key(request["candidate_public_key"])[1]
            self.pending_tx = request["txid"]
        elif op == "probe":
            if self.fail_probe:
                raise BackendError("process_timeout_outcome_unknown")
            assert identity["fingerprint"] == request["expected_fingerprint"]
            assert identity["fingerprint"] in (self.active, self.pending)
        elif op == "retire":
            assert identity["fingerprint"] == request["candidate_fingerprint"]
            assert identity["fingerprint"] in (self.active, self.pending)
            self.active = request["candidate_fingerprint"]
            self.pending = self.pending_tx = None
            self.last_tx = request["txid"]
            if self.lose_retire_reply:
                self.lose_retire_reply = False
                raise BackendError("process_timeout_outcome_unknown")
        else:
            raise AssertionError(op)
        result = {"v": 1, "op": op, "active_fingerprint": self.active,
                  "pending_fingerprint": self.pending, "pending_txid": self.pending_tx,
                  "last_txid": self.last_tx}
        if op == "probe":
            result.update(challenge=request["challenge"], txid=request["txid"],
                          authenticated_fingerprint=identity["fingerprint"])
        return result


@unittest.skipUnless(shutil.which("ssh") and shutil.which("ssh-keygen"), "native OpenSSH required")
class SSHBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="naza-ssh-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.initial = self.directory / "initial"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.initial)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       check=True, timeout=10)
        self.trust = self.directory / "known hosts"
        self.trust.write_text("synthetic.invalid " + self.initial.with_suffix(".pub").read_text())
        self.state = self.directory / "state"
        self.config = {"host": "synthetic.invalid", "user": "service", "known_hosts": str(self.trust),
                       "node_helper": "/opt/naza/naza_node.py", "remote_state_dir": "/home/service/private state",
                       "key_type": "ed25519"}
        self.backend = SSHBackend(self.config, self.state)
        self.old = self.backend.initialize(self.initial)

    def candidate(self):
        return self.backend.stage(TX)

    def test_initialization_is_local_idempotent_and_private(self):
        before = self.initial.read_bytes()
        with patch.object(self.backend, "_run_request", side_effect=AssertionError("network")):
            self.assertEqual(self.backend.initialize(self.directory / "absent"), self.old)
            self.assertEqual(self.backend.current_identity(), self.old)
        self.assertEqual(self.initial.read_bytes(), before)
        for path in (self.state, self.state / "ssh", self.state / "ssh/bootstrap"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.backend.active_identity_path().stat().st_mode & 0o777, 0o600)

    def test_stage_reuses_candidate_across_instances_without_regenerating(self):
        with patch("naza_rotation.ssh._capture", wraps=_capture) as capture:
            first = self.candidate()
            second = self.backend.stage(TX)
            replacement = SSHBackend(self.config, self.state)
            third = replacement.stage(TX)
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        self.assertNotEqual(first["fingerprint"], self.old)
        keygens = [call for call in capture.call_args_list if "-q" in call.args[0]]
        self.assertEqual(len(keygens), 1)
        self.assertEqual(set(first), {"fingerprint"})

    def test_unknown_generation_is_not_silently_rerolled(self):
        path, journal = self.backend._journal(TX, create=True)
        journal["generation_started"] = True
        self.backend._save(path, journal)
        with patch("naza_rotation.ssh._capture", wraps=_capture) as capture:
            with self.assertRaisesRegex(BackendError, "key_generation_outcome_unknown"):
                self.backend.stage(TX)
        self.assertFalse(any("-q" in call.args[0] for call in capture.call_args_list))

    def test_complete_private_key_recovers_when_candidate_journal_write_was_lost(self):
        original_save = self.backend._save
        def fail_once(path, value):
            if path.name == "journal.json" and value.get("candidate"):
                raise BackendError("simulated_write_failure")
            return original_save(path, value)
        with patch.object(self.backend, "_save", side_effect=fail_once):
            with self.assertRaisesRegex(BackendError, "simulated_write_failure"):
                self.backend.stage(TX)
        with patch("naza_rotation.ssh._capture", wraps=_capture) as capture:
            candidate = self.backend.stage(TX)
        self.assertNotEqual(candidate["fingerprint"], self.old)
        self.assertFalse(any("-q" in call.args[0] for call in capture.call_args_list))

    def test_private_key_fsync_failure_does_not_publish_or_regenerate_candidate(self):
        original_fsync = os.fsync
        def fail_private_key_sync(descriptor):
            # Only the native candidate key is faulted. The intent journal and
            # directory synchronization still work, modeling a data-fsync error.
            target = self.state / "ssh/transactions" / TX / "id_key"
            if target.exists() and os.fstat(descriptor).st_ino == target.stat().st_ino:
                raise OSError("synthetic durability failure")
            return original_fsync(descriptor)
        with patch("naza_rotation.ssh.os.fsync", side_effect=fail_private_key_sync):
            with self.assertRaisesRegex(BackendError, "private_key_sync_failed"):
                self.backend.stage(TX)
        _, journal = self.backend._journal(TX)
        self.assertIsNone(journal["candidate"])
        self.assertTrue(journal["generation_started"])
        self.assertEqual(self.backend.current_identity(), self.old)
        key_path = self.state / "ssh/transactions" / TX / "id_key"
        before = key_path.read_bytes()
        with patch("naza_rotation.ssh._capture", wraps=_capture) as capture:
            candidate = self.backend.stage(TX)
        self.assertEqual(key_path.read_bytes(), before)
        self.assertNotEqual(candidate["fingerprint"], self.old)
        self.assertFalse(any("-q" in call.args[0] for call in capture.call_args_list))

    def test_failed_new_key_probe_preserves_old_identity(self):
        candidate = self.candidate()
        node = FakeNode(self.old)
        with patch.object(self.backend, "_run_request", side_effect=node.request):
            self.backend.add(TX, candidate)
            node.fail_probe = True
            with self.assertRaisesRegex(BackendError, "outcome_unknown"):
                self.backend.probe(TX, candidate)
            self.assertEqual(self.backend.current_identity(), self.old)
            with self.assertRaisesRegex(BackendError, "candidate_not_verified"):
                self.backend.activate(TX, candidate)
        self.assertEqual(node.active, self.old)

    def test_stale_probe_is_rechecked_immediately_before_pointer_change(self):
        candidate = self.candidate()
        node = FakeNode(self.old)
        with patch.object(self.backend, "_run_request", side_effect=node.request):
            self.backend.add(TX, candidate)
            self.backend.probe(TX, candidate)
            node.fail_probe = True
            with self.assertRaises(BackendError):
                self.backend.activate(TX, candidate)
        self.assertEqual(self.backend.current_identity(), self.old)

    def test_lost_retirement_reply_keeps_new_identity_and_reconciles_idempotently(self):
        candidate = self.candidate()
        node = FakeNode(self.old)
        with patch.object(self.backend, "_run_request", side_effect=node.request):
            self.backend.add(TX, candidate)
            self.backend.probe(TX, candidate)
            self.backend.activate(TX, candidate)
            node.lose_retire_reply = True
            with self.assertRaisesRegex(BackendError, "outcome_unknown"):
                self.backend.retire(TX, candidate)
            self.assertEqual(self.backend.current_identity(), candidate["fingerprint"])
            self.backend.retire(TX, candidate)
            self.backend.confirm(TX, candidate)
        self.assertEqual(node.active, candidate["fingerprint"])
        self.assertTrue((self.state / "ssh/bootstrap/id_key").exists())
        self.assertEqual(node.calls[0], (self.old, "stage"))
        self.assertTrue(all(fp == candidate["fingerprint"] for fp, op in node.calls if op != "stage"))

    def test_crash_after_pointer_commit_does_not_revert_to_old_key(self):
        candidate = self.candidate()
        node = FakeNode(self.old)
        real_save = self.backend._save
        with patch.object(self.backend, "_run_request", side_effect=node.request):
            self.backend.add(TX, candidate)
            self.backend.probe(TX, candidate)
            def save_then_fail(path, value):
                real_save(path, value)
                if path.name == "current.json":
                    raise BackendError("simulated_after_commit_failure")
            with patch.object(self.backend, "_save", side_effect=save_then_fail):
                with self.assertRaises(BackendError):
                    self.backend.activate(TX, candidate)
            self.assertEqual(self.backend.current_identity(), candidate["fingerprint"])
            self.backend.activate(TX, candidate)
            self.backend.retire(TX, candidate)
            self.backend.confirm(TX, candidate)

    def test_probe_requires_echo_and_actual_candidate_authentication_identity(self):
        candidate = self.candidate()
        node = FakeNode(self.old)
        def wrong_identity(identity, request):
            result = node.request(identity, request)
            result["authenticated_fingerprint"] = self.old
            return result
        with patch.object(self.backend, "_run_request", side_effect=node.request):
            self.backend.add(TX, candidate)
        with patch.object(self.backend, "_run_request", side_effect=wrong_identity):
            with self.assertRaisesRegex(BackendError, "authentication_not_proven"):
                self.backend.probe(TX, candidate)

    def test_fresh_argv_disables_agent_certificates_multiplexing_and_fallback(self):
        command = self.backend._command(self.backend._current())
        options = [command[index + 1] for index, word in enumerate(command) if word == "-o"]
        for expected in ("IdentityAgent=none", "CertificateFile=/dev/null", "IdentitiesOnly=yes",
                         "BatchMode=yes", "ControlMaster=no", "ControlPersist=no", "StrictHostKeyChecking=yes",
                         "PasswordAuthentication=no", "KbdInteractiveAuthentication=no", "ForwardAgent=no",
                         "PubkeyAcceptedAlgorithms=ssh-ed25519", "Ciphers=aes256-gcm@openssh.com"):
            self.assertIn(expected, options)
        self.assertEqual(command.count("-i"), 1)
        self.assertEqual(command[command.index("-F") + 1], "/dev/null")
        self.assertEqual(command[command.index("-S") + 1], "none")
        self.assertIn("'/home/service/private state'", command[-1])
        # -G parses the actual native configuration without making a connection.
        result = subprocess.run([command[0], "-G", *command[1:]], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertIn("identityagent none\n", result.stdout)
        self.assertIn("certificatefile /dev/null\n", result.stdout)
        self.assertEqual(sum(line.startswith("identityfile ") for line in result.stdout.splitlines()), 1)

    def test_negotiated_policy_and_authentication_are_checked_before_response_acceptance(self):
        response = {"v": 1, "op": "status", "active_fingerprint": self.old,
                    "pending_fingerprint": None, "pending_txid": None, "last_txid": None}
        self.backend._capabilities()
        for log in (b"", LOG.replace(b'"publickey"', b'"none"'), LOG.replace(b"mlkem768x25519-sha256", b"curve25519-sha256"),
                    LOG.replace(b"compression: none", b"compression: zlib")):
            with patch("naza_rotation.ssh._capture", return_value=(0, _json_bytes(response), log)):
                with self.assertRaisesRegex(BackendError, "not_verified_outcome_unknown"):
                    self.backend._run_request(self.backend._current(), {"v": 1, "op": "status"})
        with patch("naza_rotation.ssh._capture", return_value=(0, _json_bytes(response), LOG)):
            self.assertEqual(self.backend._run_request(self.backend._current(), {"v": 1, "op": "status"}), response)

    def test_untrusted_response_and_diagnostics_are_not_in_exception_text(self):
        self.backend._capabilities()
        with patch("naza_rotation.ssh._capture", return_value=(1, b"SECRET-MARKER", b"PRIVATE-PATH-MARKER")):
            with self.assertRaises(BackendError) as caught:
                self.backend._run_request(self.backend._current(), {"v": 1, "op": "status"})
        self.assertNotIn("MARKER", str(caught.exception))
        with patch("naza_rotation.ssh._capture", return_value=(0, b'{"v":1,"v":1,"op":"status"}', LOG)):
            with self.assertRaisesRegex(BackendError, "duplicate_json_field"):
                self.backend._run_request(self.backend._current(), {"v": 1, "op": "status"})

    def test_unsafe_configuration_and_transaction_paths_are_rejected(self):
        for changes in ({"host": "-oProxyCommand=bad"}, {"user": "x;bad"}, {"port": True},
                        {"node_helper": "/tmp/helper;bad"}, {"key_type": "rsa"}, {"unknown": "option"}):
            with self.assertRaises(BackendError):
                SSHBackend(dict(self.config, **changes), self.state)
        with self.assertRaisesRegex(BackendError, "invalid_transaction_id"):
            self.backend.stage("../escape")
        os.chmod(self.state / "ssh", 0o755)
        with self.assertRaisesRegex(BackendError, "permissions"):
            SSHBackend(self.config, self.state)

    def test_default_new_identity_is_pq_and_never_falls_back_silently(self):
        config = dict(self.config)
        config.pop("key_type")
        backend = SSHBackend(config, self.directory / "pq-state")
        backend.initialize(self.initial)
        self.assertEqual(backend.config["key_type"], "mldsa44-ed25519")
        backend._caps = {"kex": ["mlkem768x25519-sha256"], "hosts": ["ssh-ed25519"], "user": {"ssh-ed25519"}}
        with self.assertRaisesRegex(BackendError, "required_user_signature_unavailable"):
            backend.stage(TX)

    def test_target_and_policy_binding_cannot_change_silently_during_retries(self):
        self.candidate()
        for changes in ({"host": "different.invalid"}, {"user": "other"}, {"port": 2222},
                        {"remote_state_dir": "/home/service/other"}, {"node_helper": "/opt/naza/other.py"},
                        {"key_type": "mldsa44-ed25519"}):
            with self.assertRaisesRegex(BackendError, "ssh_configuration_changed"):
                SSHBackend(dict(self.config, **changes), self.state)
        self.assertEqual(self.backend.current_identity(), self.old)
        with self.assertRaises(TypeError):
            self.backend.config["host"] = "changed.invalid"

    def test_host_trust_changes_are_rejected_even_after_backend_construction(self):
        self.trust.write_text(self.trust.read_text() + "# changed pin set\n")
        with self.assertRaisesRegex(BackendError, "host_trust_changed"):
            self.backend._command(self.backend._current())
        with self.assertRaisesRegex(BackendError, "ssh_configuration_changed"):
            SSHBackend(self.config, self.state)

    def test_native_ssh_uses_private_trust_snapshot_not_mutable_source(self):
        enrolled = self.trust.read_bytes()
        command = self.backend._command(self.backend._current())
        expected = 'UserKnownHostsFile="' + str(self.backend.trust_snapshot) + '"'
        self.assertIn(expected, command)
        self.assertNotIn('UserKnownHostsFile="' + str(self.trust) + '"', command)
        self.assertEqual(self.backend.trust_snapshot.stat().st_mode & 0o777, 0o600)
        # An enrollment-source edit after command construction cannot change
        # the trust bytes that this already-constructed invocation will open.
        self.trust.write_text("different.invalid altered enrollment source\n")
        self.assertEqual(self.backend.trust_snapshot.read_bytes(), enrolled)
        with self.assertRaisesRegex(BackendError, "host_trust_changed"):
            self.backend._command(self.backend._current())

    def test_missing_trust_snapshot_recovers_only_from_bound_source(self):
        enrolled = self.trust.read_bytes()
        self.backend.trust_snapshot.unlink()
        recovered = SSHBackend(self.config, self.state)
        self.assertEqual(recovered.trust_snapshot.read_bytes(), enrolled)
        recovered.trust_snapshot.unlink()
        self.trust.write_text("changed source must not be adopted\n")
        with self.assertRaisesRegex(BackendError, "ssh_configuration_changed"):
            SSHBackend(self.config, self.state)
        self.assertFalse(recovered.trust_snapshot.exists())

    def test_mismatched_or_partial_trust_snapshot_is_never_replaced(self):
        snapshot = self.backend.trust_snapshot
        snapshot.write_bytes(b"partial snapshot")
        with self.assertRaisesRegex(BackendError, "host_trust_snapshot_mismatch"):
            SSHBackend(self.config, self.state)
        self.assertEqual(snapshot.read_bytes(), b"partial snapshot")
        with self.assertRaisesRegex(BackendError, "host_trust_snapshot_mismatch"):
            self.backend._command(self.backend._current())
        snapshot.write_bytes(b"")
        with self.assertRaisesRegex(BackendError, "empty_or_oversize"):
            SSHBackend(self.config, self.state)
        self.assertEqual(snapshot.read_bytes(), b"")

    def test_symlink_trust_snapshot_is_rejected(self):
        snapshot = self.backend.trust_snapshot
        snapshot.unlink()
        snapshot.symlink_to(self.trust)
        with self.assertRaisesRegex(BackendError, "state_file_unavailable"):
            SSHBackend(self.config, self.state)
        with self.assertRaisesRegex(BackendError, "state_file_unavailable"):
            self.backend._command(self.backend._current())


class BoundedProcessTests(unittest.TestCase):
    def test_timeout_and_output_overflow_are_bounded_fixed_errors(self):
        with self.assertRaisesRegex(BackendError, "process_timeout_outcome_unknown"):
            _capture([sys.executable, "-c", "import time; time.sleep(3)"], timeout=0.05)
        with self.assertRaisesRegex(BackendError, "process_output_limit"):
            _capture([sys.executable, "-c", "print('x'*200000)"], max_stdout=1024)
        with self.assertRaisesRegex(BackendError, "process_output_limit"):
            _capture([sys.executable, "-c", "import sys; sys.stderr.write('x'*200000)"], max_stderr=1024)

    def test_only_fresh_complete_pq_handshakes_verify(self):
        self.assertTrue(_verified_handshake(LOG, 0))
        self.assertFalse(_verified_handshake(LOG, 1))
        self.assertFalse(_verified_handshake(LOG + LOG.replace(b"aes256-gcm@openssh.com", b"aes128-ctr"), 0))


if __name__ == "__main__":
    unittest.main()
