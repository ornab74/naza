"""Local controller fault tests; no node connections or private keys are used."""

import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from naza_rotation.controller import Controller, ControllerError, PHASES, STEPS
from naza_rotation.simulator import PROMPT, sample_day


def fingerprint(label):
    return "SHA256:" + base64.b64encode(hashlib.sha256(label.encode()).digest()).decode().rstrip("=")


class FakeBackend:
    """An idempotent, side-effect-recording backend for crash-boundary tests."""

    def __init__(self):
        self.current = fingerprint("original")
        self.authorized = {self.current}
        self.transactions = {}
        self.generated = 0
        self.events = []
        self.fail = None
        self.entered = None
        self.release = None

    def current_identity(self):
        self.events.append("current_identity")
        return self.current

    def _perform(self, name, action):
        self.events.append(name)
        if self.fail == (name, "before"):
            self.fail = None
            raise RuntimeError("PRIVATE_BACKEND_DETAIL /private/identity secret-payload")
        result = action()
        if self.fail == (name, "after"):
            self.fail = None
            raise RuntimeError("PRIVATE_BACKEND_DETAIL after unknown mutation")
        return result

    def stage(self, txid):
        def action():
            if self.entered is not None:
                self.entered.set()
                if not self.release.wait(5):
                    raise RuntimeError("test gate timed out")
            if txid not in self.transactions:
                self.generated += 1
                self.transactions[txid] = {"old": self.current, "new": fingerprint(txid)}
            return {"fingerprint": self.transactions[txid]["new"]}
        return self._perform("stage", action)

    def add(self, txid, candidate):
        return self._perform("add", lambda: self.authorized.add(candidate["fingerprint"]))

    def probe(self, txid, candidate):
        def action():
            if candidate["fingerprint"] not in self.authorized:
                raise RuntimeError("candidate not authorized")
        return self._perform("probe", action)

    def activate(self, txid, candidate):
        def action():
            if candidate["fingerprint"] not in self.authorized:
                raise RuntimeError("unsafe activation")
            self.current = candidate["fingerprint"]
        return self._perform("activate", action)

    def retire(self, txid, candidate):
        def action():
            if self.current != candidate["fingerprint"]:
                raise RuntimeError("old retired before cutover")
            self.authorized.discard(self.transactions[txid]["old"])
        return self._perform("retire", action)

    def confirm(self, txid, candidate):
        def action():
            if self.current != candidate["fingerprint"] or self.current not in self.authorized:
                raise RuntimeError("new connection failed")
        return self._perform("confirm", action)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="naza-controller-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "state"
        self.backend = FakeBackend()
        self.now = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)

    def controller(self, **kwargs):
        controller = Controller(self.path, "demo-node", self.backend, **kwargs)
        self.addCleanup(controller.close)
        return controller

    def test_daily_sample_is_stable_domain_separated_and_not_a_prediction(self):
        seed = bytes(range(32))
        first = sample_day(seed, "node-a", "2026-12-09")
        self.assertEqual(first, sample_day(seed, "node-a", "2026-12-09"))
        self.assertNotEqual(first["commitment"], sample_day(seed, "node-b", "2026-12-09")["commitment"])
        self.assertNotEqual(first["commitment"], sample_day(seed, "node-a", "2026-12-10")["commitment"])
        self.assertFalse(first["predictive_claim"])
        for value in [first["score_ppm"], *first["palette_channels_ppm"].values()]:
            self.assertGreaterEqual(value, 0)
            self.assertLess(value, 1_000_000)
        self.assertNotIn(seed.hex(), json.dumps(first))

    def test_daily_draw_is_persisted_and_not_rerolled_on_restart(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        self.assertEqual(controller.status()["outcome"], "not_run")
        self.assertEqual(self.backend.events, [])
        first = controller.run(now=self.now)
        controller.close()
        second = self.controller(high_threshold_ppm=1_000_000)
        with patch("naza_rotation.controller.sample_day", side_effect=AssertionError("must not redraw")):
            again = second.run(now=self.now + timedelta(hours=1))
        self.assertEqual(first["randomizer"], again["randomizer"])
        self.assertEqual(again["outcome"], "no_rotation")
        self.assertEqual(again["key_theft_assessment"], "not_assessed")
        self.assertEqual(self.backend.generated, 0)

    def test_high_simulation_runs_one_complete_staged_rotation(self):
        controller = self.controller(high_threshold_ppm=0)
        old = self.backend.current
        result = controller.run(now=self.now)
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(result["phase"], "COMPLETE")
        self.assertEqual(result["simulation_signal"], "HIGH")
        self.assertEqual(result["key_theft_assessment"], "not_assessed")
        self.assertEqual(result["prompt"], PROMPT)
        self.assertEqual(self.backend.events[1:], list(STEPS))
        self.assertNotIn(old, self.backend.authorized)
        self.assertIn(result["candidate_fingerprint"], self.backend.authorized)
        self.assertEqual(controller.run(now=self.now)["outcome"], "already_completed_today")
        self.assertEqual(self.backend.generated, 1)

    def test_reported_risk_escalates_low_day_without_resampling(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        low = controller.run(now=self.now)
        with patch("naza_rotation.controller.sample_day", side_effect=AssertionError("must not redraw")):
            high = controller.run(now=self.now, evidence="key_exposure")
        self.assertEqual(low["randomizer"], high["randomizer"])
        self.assertEqual(high["simulation_signal"], "LOW")
        self.assertEqual(high["signal"], "HIGH")
        self.assertEqual(high["reported_risk"], ["key_exposure"])
        self.assertEqual(high["key_theft_assessment"], "operator_reported_risk")
        self.assertEqual(high["outcome"], "completed")

    def test_new_risk_after_completed_rotation_requires_review_without_extra_key(self):
        controller = self.controller(high_threshold_ppm=0)
        original = controller.run(now=self.now)
        reported = controller.run(now=self.now, evidence="endpoint_integrity_alert")
        self.assertEqual(reported["outcome"], "evidence_after_rotation_requires_review")
        self.assertTrue(reported["review_required"])
        self.assertEqual(reported["signal"], "HIGH")
        self.assertEqual(reported["transaction_id"], original["transaction_id"])
        self.assertEqual(self.backend.generated, 1)
        self.assertEqual(controller.status()["outcome"], reported["outcome"])

    def test_repeated_same_kind_explicit_risk_after_completion_is_not_assumed_handled(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        first = controller.run(now=self.now, evidence="key_exposure")
        self.assertEqual(first["outcome"], "completed")
        ordinary_retry = controller.run(now=self.now)
        self.assertEqual(ordinary_retry["outcome"], "already_completed_today")
        repeated = controller.run(now=self.now, evidence="key_exposure")
        self.assertEqual(repeated["outcome"], "evidence_after_rotation_requires_review")
        self.assertTrue(repeated["review_required"])
        self.assertEqual(repeated["reported_risk"], ["key_exposure"])
        self.assertEqual(self.backend.generated, 1)

    def test_reported_risk_after_cutover_or_unknown_activation_survives_resume(self):
        for method, boundary in (("retire", "before"), ("activate", "after")):
            with self.subTest(method=method), tempfile.TemporaryDirectory(prefix="naza-evidence-") as directory:
                backend = FakeBackend()
                backend.fail = (method, boundary)
                with Controller(Path(directory) / "state", "demo", backend, high_threshold_ppm=0) as controller:
                    first = controller.run(now=self.now)
                    self.assertEqual(first["outcome"], "pending_retry")
                    resumed = controller.run(now=self.now, evidence="key_exposure")
                    self.assertEqual(resumed["phase"], "COMPLETE")
                    self.assertEqual(resumed["outcome"], "evidence_after_rotation_requires_review")
                    self.assertTrue(resumed["review_required"])
                    self.assertEqual(backend.generated, 1)

    def test_maximum_age_triggers_rotation_even_when_randomizer_is_low(self):
        controller = self.controller(high_threshold_ppm=1_000_000, max_key_age_days=1)
        controller.run(now=self.now)
        result = controller.run(now=self.now + timedelta(days=1))
        self.assertEqual(result["simulation_signal"], "LOW")
        self.assertIn("maximum_key_age", result["reasons"])
        self.assertEqual(result["outcome"], "completed")

    def test_age_deadline_can_upgrade_an_existing_day_without_resampling(self):
        controller = self.controller(high_threshold_ppm=1_000_000, max_key_age_days=1)
        controller.run(now=self.now)
        morning = controller.run(now=self.now + timedelta(hours=23))
        self.assertEqual(morning["outcome"], "no_rotation")
        with patch("naza_rotation.controller.sample_day", side_effect=AssertionError("must not redraw")):
            afternoon = controller.run(now=self.now + timedelta(hours=24))
        self.assertEqual(morning["randomizer"], afternoon["randomizer"])
        self.assertEqual(afternoon["outcome"], "completed")

    def test_every_external_step_recovers_before_and_after_an_unknown_mutation(self):
        for method in STEPS:
            for boundary in ("before", "after"):
                with self.subTest(method=method, boundary=boundary), tempfile.TemporaryDirectory(prefix="naza-phase-") as directory:
                    backend = FakeBackend()
                    old = backend.current
                    backend.fail = (method, boundary)
                    with Controller(Path(directory) / "state", "demo", backend, high_threshold_ppm=0) as controller:
                        result = controller.run(now=self.now)
                        self.assertEqual(result["outcome"], "pending_retry")
                        self.assertEqual(result["phase"], PHASES[STEPS.index(method)])
                        self.assertEqual(result["error_code"], "backend_" + method + "_failed")
                        self.assertEqual(result["external_step_outcome"], "unknown_pending_retry")
                        self.assertNotIn("PRIVATE_BACKEND_DETAIL", json.dumps(result))
                        self.assertNotIn("secret-payload", json.dumps(result))
                        self.assertNotIn("/private/identity", json.dumps(result))
                        txid = result["transaction_id"]
                        if STEPS.index(method) < STEPS.index("activate"):
                            self.assertEqual(backend.current, old)
                            self.assertIn(old, backend.authorized)
                    with Controller(Path(directory) / "state", "demo", backend, high_threshold_ppm=0) as reopened:
                        complete = reopened.run(now=self.now + timedelta(seconds=1))
                        self.assertEqual(complete["outcome"], "completed")
                        self.assertEqual(complete["transaction_id"], txid)
                        self.assertEqual(backend.generated, 1)
                        self.assertEqual(backend.authorized, {backend.current})
                        self.assertNotEqual(backend.current, old)

    def test_pending_previous_day_is_resumed_before_new_daily_draw(self):
        controller = self.controller(high_threshold_ppm=0)
        self.backend.fail = ("retire", "before")
        pending = controller.run(now=self.now)
        current_after_cutover = self.backend.current
        with patch("naza_rotation.controller.sample_day", side_effect=AssertionError("must resume first")):
            result = controller.run(now=self.now + timedelta(days=1))
        self.assertEqual(result["date"], pending["date"])
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(self.backend.current, current_after_cutover)
        self.assertEqual(self.backend.generated, 1)

    def test_day_boundaries_follow_configured_timezone_and_dst_does_not_redraw(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        before = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        first = controller.run(now=before)
        repeated_hour = controller.run(now=before + timedelta(hours=1))
        self.assertEqual(first["date"], "2026-11-01")
        self.assertEqual(first["randomizer"], repeated_hour["randomizer"])
        late = controller.run(now=datetime(2026, 12, 10, 4, 59, tzinfo=timezone.utc))
        next_day = controller.run(now=datetime(2026, 12, 10, 5, 1, tzinfo=timezone.utc))
        self.assertEqual(late["date"], "2026-12-09")
        self.assertEqual(next_day["date"], "2026-12-10")
        self.assertNotEqual(late["randomizer"]["commitment"], next_day["randomizer"]["commitment"])

    def test_clock_rollback_and_naive_clocks_are_rejected(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        controller.run(now=self.now)
        with self.assertRaisesRegex(ControllerError, "clock_moved_backwards"):
            controller.run(now=self.now - timedelta(seconds=1))
        with self.assertRaisesRegex(ControllerError, "aware_clock_required"):
            controller.run(now=self.now.replace(tzinfo=None))
        self.assertEqual(self.backend.generated, 0)

    def test_concurrent_controller_is_rejected_while_a_transaction_is_active(self):
        first = self.controller(high_threshold_ppm=0)
        second = self.controller(high_threshold_ppm=0)
        self.backend.entered = threading.Event()
        self.backend.release = threading.Event()
        results = []
        worker = threading.Thread(target=lambda: results.append(first.run(now=self.now)))
        worker.start()
        try:
            self.assertTrue(self.backend.entered.wait(3))
            with self.assertRaisesRegex(ControllerError, "controller_busy"):
                second.run(now=self.now)
        finally:
            self.backend.release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["outcome"], "completed")
        self.assertEqual(self.backend.generated, 1)

    def test_configuration_is_pinned_and_invalid_inputs_fail_closed(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        controller.close()
        with self.assertRaisesRegex(ControllerError, "state_policy_mismatch"):
            self.controller(high_threshold_ppm=0)
        for kwargs in ({"high_threshold_ppm": -1}, {"high_threshold_ppm": True},
                       {"max_key_age_days": 0}, {"max_key_age_days": 366},
                       {"timezone": "Not/A_Zone"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ControllerError):
                self.controller(**kwargs)
        reopened = self.controller(high_threshold_ppm=1_000_000)
        for value in ("predicted_theft", [], 3):
            with self.subTest(value=value), self.assertRaisesRegex(ControllerError, "invalid_reported_risk"):
                reopened.run(now=self.now, evidence=value)

    def test_seed_loss_change_or_partial_write_never_silently_rerolls(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        controller.run(now=self.now)
        controller.close()
        seed = self.path / "policy-seed.bin"
        original = seed.read_bytes()
        seed.unlink()
        with self.assertRaisesRegex(ControllerError, "sampler_seed_missing"):
            self.controller(high_threshold_ppm=1_000_000)
        seed.write_bytes(b"short")
        seed.chmod(0o600)
        with self.assertRaisesRegex(ControllerError, "invalid_sampler_seed"):
            self.controller(high_threshold_ppm=1_000_000)
        seed.write_bytes(bytes(value ^ 1 for value in original))
        with self.assertRaisesRegex(ControllerError, "sampler_seed_changed"):
            self.controller(high_threshold_ppm=1_000_000)

    def test_entropy_failure_prevents_initialization_without_generating_a_key(self):
        with patch("naza_rotation.controller.secrets.token_bytes", side_effect=OSError("sensitive entropy details")):
            with self.assertRaisesRegex(ControllerError, "entropy_unavailable"):
                self.controller()
        self.assertFalse((self.path / "policy-seed.bin").exists())
        self.assertEqual(self.backend.generated, 0)

    def test_private_paths_and_seed_permissions_are_enforced(self):
        controller = self.controller()
        for filename in ("controller.lock", "controller.sqlite", "policy-seed.bin"):
            self.assertEqual((self.path / filename).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        controller.close()
        (self.path / "policy-seed.bin").chmod(0o644)
        with self.assertRaisesRegex(ControllerError, "state_path_must_be_private"):
            self.controller()

    def test_symlink_state_and_seed_are_rejected(self):
        target = Path(self.temporary.name) / "elsewhere"
        target.mkdir(mode=0o700)
        self.path.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ControllerError, "state_path_type"):
            self.controller()
        self.path.unlink()
        controller = self.controller()
        controller.close()
        seed = self.path / "policy-seed.bin"
        seed.unlink()
        seed.symlink_to(target / "missing")
        with self.assertRaisesRegex(ControllerError, "state_path_type"):
            self.controller()

    def test_external_active_identity_drift_is_not_silently_adopted(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        controller.run(now=self.now)
        self.backend.current = fingerprint("operator-changed-outside-controller")
        with self.assertRaisesRegex(ControllerError, "active_identity_drift"):
            controller.run(now=self.now)

    def test_candidate_cannot_contain_private_material_or_reuse_old_identity(self):
        controller = self.controller(high_threshold_ppm=0)
        for candidate in ({"fingerprint": fingerprint("new"), "private_key": "SECRET"},
                          {"fingerprint": self.backend.current}, {"fingerprint": "invalid"}):
            with self.subTest(candidate=list(candidate)):
                with patch.object(self.backend, "stage", return_value=candidate):
                    result = controller.run(now=self.now)
                self.assertEqual(result["phase"], "DECIDED")
                self.assertEqual(result["outcome"], "pending_retry")
                self.assertNotIn("SECRET", json.dumps(result))
                self.assertEqual(self.backend.authorized, {self.backend.current})

    def test_false_probe_result_cannot_advance_to_cutover(self):
        controller = self.controller(high_threshold_ppm=0)
        old = self.backend.current
        with patch.object(self.backend, "probe", return_value=False):
            result = controller.run(now=self.now)
        self.assertEqual(result["phase"], "REMOTE_ADDED")
        self.assertEqual(result["error_code"], "backend_probe_failed")
        self.assertEqual(self.backend.current, old)
        self.assertIn(old, self.backend.authorized)

    def test_history_capacity_and_closed_controller_fail_without_mutation(self):
        controller = self.controller(high_threshold_ppm=1_000_000)
        controller.run(now=self.now)
        with patch("naza_rotation.controller.MAX_DAYS", 1):
            with self.assertRaisesRegex(ControllerError, "history_capacity_exhausted"):
                controller.run(now=self.now + timedelta(days=1))
        controller.close()
        with self.assertRaisesRegex(ControllerError, "controller_closed"):
            controller.status()


if __name__ == "__main__":
    unittest.main()
