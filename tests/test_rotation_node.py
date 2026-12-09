import base64
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from naza_rotation import node


def synthetic_public(label):
    algorithm = b"ssh-ed25519"
    blob = struct.pack(">I", len(algorithm)) + algorithm + struct.pack(">I", 32) + hashlib.sha256(label.encode()).digest()
    return algorithm.decode() + " " + base64.b64encode(blob).decode()


class NodeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="naza-node-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.authorized = self.directory / "managed_keys"
        self.old = synthetic_public("old")
        self.new = synthetic_public("new")
        self.old_fp = node.public_key(self.old)[1]
        self.new_fp = node.public_key(self.new)[1]
        self.store = node.NodeStore(self.directory / "state")
        self.store.initialize(self.authorized, self.old, "restrict,pty")
        self.txid = "1" * 32

    def stage(self, **updates):
        return {"v": 1, "op": "stage", "txid": self.txid,
                "old_fingerprint": self.old_fp, "candidate_public_key": self.new, **updates}

    def retire(self, **updates):
        return {"v": 1, "op": "retire", "txid": self.txid,
                "old_fingerprint": self.old_fp, "candidate_fingerprint": self.new_fp, **updates}

    def probe(self, **updates):
        return {"v": 1, "op": "probe", "txid": self.txid,
                "expected_fingerprint": self.new_fp, "challenge": "a" * 64, **updates}

    def test_stage_probe_retire_are_identity_bound_and_idempotent(self):
        first = self.store.handle(self.stage(), self.old_fp)
        second = self.store.handle(self.stage(), self.old_fp)
        self.assertEqual(first, second)
        text = self.authorized.read_text()
        self.assertIn("restrict,pty " + self.old, text)
        self.assertIn("restrict,pty " + self.new, text)
        result = self.store.handle(self.probe(), self.new_fp)
        self.assertEqual(result["challenge"], "a" * 64)
        self.assertEqual(result["authenticated_fingerprint"], self.new_fp)
        with self.assertRaisesRegex(node.NodeError, "candidate_authentication"):
            self.store.handle(self.retire(), self.old_fp)
        retired = self.store.handle(self.retire(), self.new_fp)
        self.assertEqual(retired, self.store.handle(self.retire(), self.new_fp))
        self.assertEqual(retired["active_fingerprint"], self.new_fp)
        self.assertIsNone(retired["pending_fingerprint"])
        self.assertNotIn(self.old, self.authorized.read_text())
        self.assertIn(self.new, self.authorized.read_text())
        self.store.handle(self.probe(), self.new_fp)
        with self.assertRaisesRegex(node.NodeError, "unenrolled"):
            self.store.handle({"v": 1, "op": "status"}, self.old_fp)

    def test_unknown_identity_cannot_stage_or_read_state(self):
        unknown = node.public_key(synthetic_public("unknown"))[1]
        original = self.authorized.read_bytes()
        for request in [self.stage(), {"v": 1, "op": "status"}]:
            with self.assertRaisesRegex(node.NodeError, "unenrolled"):
                self.store.handle(request, unknown)
        self.assertEqual(original, self.authorized.read_bytes())

    def test_competing_transactions_and_same_key_are_rejected(self):
        with self.assertRaisesRegex(node.NodeError, "stage_identity"):
            self.store.handle(self.stage(candidate_public_key=self.old), self.old_fp)
        self.store.handle(self.stage(), self.old_fp)
        with self.assertRaisesRegex(node.NodeError, "transaction_conflict"):
            self.store.handle(self.stage(txid="2" * 32), self.old_fp)
        with self.assertRaisesRegex(node.NodeError, "retirement_transaction"):
            self.store.handle(self.retire(txid="2" * 32), self.new_fp)

    def test_probe_cannot_claim_another_authenticated_key(self):
        self.store.handle(self.stage(), self.old_fp)
        for request, identity in [(self.probe(), self.old_fp),
                                  (self.probe(challenge="bad"), self.new_fp),
                                  (self.probe(txid="2" * 32), self.new_fp)]:
            with self.assertRaisesRegex(node.NodeError, "probe_identity"):
                self.store.handle(request, identity)

    def test_interrupted_file_update_reconciles_from_intent(self):
        original_atomic = node._atomic
        failed = False

        def crash_before_state(path, data):
            nonlocal failed
            if path == self.store.state_path and not failed:
                failed = True
                raise OSError("simulated power loss")
            return original_atomic(path, data)

        with patch.object(node, "_atomic", side_effect=crash_before_state):
            with self.assertRaises(OSError):
                self.store.handle(self.stage(), self.old_fp)
        self.assertTrue(self.store.intent_path.exists())
        resumed = node.NodeStore(self.directory / "state")
        result = resumed.handle({"v": 1, "op": "status"}, self.old_fp)
        self.assertEqual(result["pending_fingerprint"], self.new_fp)
        self.assertFalse(resumed.intent_path.exists())
        self.assertEqual(result, resumed.handle({"v": 1, "op": "status"}, self.old_fp))

    def test_interrupted_retirement_completes_with_new_identity(self):
        self.store.handle(self.stage(), self.old_fp)
        original_atomic = node._atomic

        def fail_state(path, data):
            if path == self.store.state_path:
                raise OSError("after old entry removed")
            return original_atomic(path, data)

        with patch.object(node, "_atomic", side_effect=fail_state):
            with self.assertRaises(OSError):
                self.store.handle(self.retire(), self.new_fp)
        self.assertNotIn(self.old, self.authorized.read_text())
        result = self.store.handle(self.retire(), self.new_fp)
        self.assertEqual(result["active_fingerprint"], self.new_fp)
        self.assertIsNone(result["pending_txid"])

    def test_unknown_identity_cannot_trigger_pending_journal_recovery(self):
        original_atomic = node._atomic

        def crash_before_authorized(path, data):
            if path == self.authorized:
                raise OSError("interrupted before managed file update")
            return original_atomic(path, data)

        with patch.object(node, "_atomic", side_effect=crash_before_authorized):
            with self.assertRaises(OSError):
                self.store.handle(self.stage(), self.old_fp)
        before = {path: path.read_bytes() for path in
                  (self.authorized, self.store.state_path, self.store.intent_path)}
        unknown = node.public_key(synthetic_public("outside-managed-slot"))[1]
        with self.assertRaisesRegex(node.NodeError, "unenrolled"):
            self.store.handle({"v": 1, "op": "status"}, unknown)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        result = self.store.handle({"v": 1, "op": "status"}, self.old_fp)
        self.assertEqual(result["pending_fingerprint"], self.new_fp)

    def test_manual_edits_are_preserved_and_cause_conflict(self):
        unrelated = synthetic_public("unrelated")
        with self.authorized.open("a") as stream:
            stream.write(unrelated + "\n")
        before = self.authorized.read_bytes()
        with self.assertRaisesRegex(node.NodeError, "authorization_file_conflict"):
            self.store.handle(self.stage(), self.old_fp)
        self.assertEqual(before, self.authorized.read_bytes())

    def test_init_never_replaces_existing_authorizations(self):
        existing = self.directory / "other_authorizations"
        existing.write_text("unrelated content")
        os.chmod(existing, 0o600)
        other = node.NodeStore(self.directory / "other_state")
        with self.assertRaises(FileExistsError):
            other.initialize(existing, self.old)
        self.assertEqual(existing.read_text(), "unrelated content")

    def test_schema_public_key_and_size_boundaries(self):
        for value in [b'{"v":1,"v":1}', b'{"number":NaN}', b"x" * (node.MAX_BYTES + 1)]:
            with self.assertRaises(node.NodeError):
                node.strict_json(value)
        for key in [self.new + "\n" + self.old, "ssh-rsa AAAA", self.new.replace("ssh-ed25519", "ssh-mldsa44-ed25519", 1), "ssh-ed25519 AAAA"]:
            with self.assertRaises(node.NodeError):
                node.public_key(key)
        for request in [{"v": 1, "op": "shell"}, {"v": True, "op": "status"},
                        {"v": 1, "op": "status", "command": "unused"}, self.stage(txid="../bad")]:
            with self.assertRaises(node.NodeError):
                self.store.handle(request, self.old_fp)

    def test_private_state_and_authorized_file_permissions(self):
        self.assertEqual(self.authorized.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.directory.stat().st_mode & 0o777, 0o700)
        os.chmod(self.authorized, 0o644)
        with self.assertRaisesRegex(node.NodeError, "private_regular"):
            self.store.handle({"v": 1, "op": "status"}, self.old_fp)

    def test_symlink_authorization_is_rejected(self):
        target = self.directory / "target"
        self.authorized.rename(target)
        self.authorized.symlink_to(target)
        with self.assertRaises(OSError):
            self.store.handle({"v": 1, "op": "status"}, self.old_fp)

    def test_auth_info_requires_actual_raw_public_key_method(self):
        path = self.directory / "auth_info"
        path.write_text("publickey " + self.new + "\n")
        os.chmod(path, 0o600)
        with patch.dict(os.environ, {"SSH_USER_AUTH": str(path)}):
            self.assertEqual(node.authenticated_fingerprint(), self.new_fp)
            for data in ["none\n", "password\n", "publickey " + self.new + "\npassword\n"]:
                path.write_text(data)
                with self.assertRaises(node.NodeError):
                    node.authenticated_fingerprint()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(node.NodeError, "ssh_auth_info_required"):
                node.authenticated_fingerprint()


if __name__ == "__main__":
    unittest.main()
