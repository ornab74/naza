"""Disposable controller exercises. No SSH process, real key, or model is used."""

import base64
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .controller import Controller
from .simulator import PROMPT


def _fingerprint(label):
    return "SHA256:" + base64.b64encode(hashlib.sha256(label.encode()).digest()).decode().rstrip("=")


class SimulationBackend:
    """Explicit fake backend for demonstrating the controller's transitions."""
    def __init__(self, fail_once=None):
        self.active = _fingerprint("NAZA demo initial synthetic identity")
        self.remote = {self.active}
        self.transactions = {}
        self.events = []
        self.fail_once = fail_once

    def _event(self, name):
        self.events.append(name)
        if self.fail_once == name:
            self.fail_once = None
            raise RuntimeError("synthetic_failure")

    def current_identity(self):
        return self.active

    def stage(self, txid):
        self._event("stage")
        self.transactions.setdefault(txid, {"old": self.active, "fingerprint": _fingerprint("NAZA demo candidate " + txid)})
        return {"fingerprint": self.transactions[txid]["fingerprint"]}

    def add(self, txid, candidate):
        self._event("add")
        self.remote.add(candidate["fingerprint"])

    def probe(self, txid, candidate):
        self._event("probe")
        if candidate["fingerprint"] not in self.remote:
            raise RuntimeError("synthetic_candidate_not_enrolled")

    def activate(self, txid, candidate):
        self._event("activate")
        if candidate["fingerprint"] not in self.remote:
            raise RuntimeError("synthetic_candidate_not_enrolled")
        self.active = candidate["fingerprint"]

    def retire(self, txid, candidate):
        self._event("retire")
        if self.active != candidate["fingerprint"]:
            raise RuntimeError("synthetic_active_identity_mismatch")
        self.remote.discard(self.transactions[txid]["old"])

    def confirm(self, txid, candidate):
        self._event("confirm")
        if self.active != candidate["fingerprint"] or candidate["fingerprint"] not in self.remote:
            raise RuntimeError("synthetic_candidate_unavailable")


def run_demo():
    now = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
    checks = {}
    phases = {}
    with TemporaryDirectory(prefix="naza-rotation-demo-") as parent:
        parent = Path(parent)
        backend = SimulationBackend()
        state = parent / "daily"
        controller = Controller(state, "demo-daily", backend, high_threshold_ppm=0)
        try:
            first = controller.run(now=now)
            second = controller.run(now=now)
            checks["high_signal_rotates"] = first["outcome"] == "completed"
            checks["same_day_reuses_draw"] = first["randomizer"] == second["randomizer"]
            checks["same_day_does_not_generate_another_identity"] = len(backend.transactions) == 1
        finally:
            controller.close()
        reopened = Controller(state, "demo-daily", backend, high_threshold_ppm=0)
        try:
            checks["controller_restart_preserves_daily_decision"] = reopened.run(now=now)["randomizer"] == first["randomizer"]
        finally:
            reopened.close()

        for failure, name in (("probe", "before_cutover"), ("retire", "after_cutover")):
            failing = SimulationBackend(fail_once=failure)
            initial = failing.active
            controller = Controller(parent / name, "demo-" + name.replace("_", "-"), failing, high_threshold_ppm=0)
            try:
                paused = controller.run(now=now)
                phases[name] = paused["phase"]
                checks[name + "_pending_is_explicit"] = paused["outcome"] == "pending_retry"
                checks[name + "_preserves_working_identity"] = (
                    failing.active == initial if failure == "probe" else
                    failing.active == paused["candidate_fingerprint"] and failing.active != initial
                )
                completed = controller.run(now=now)
                checks[name + "_resumes_same_transaction"] = (
                    completed["outcome"] == "completed" and len(failing.transactions) == 1 and
                    completed["transaction_id"] == paused["transaction_id"]
                )
            finally:
                controller.close()

        backend = SimulationBackend()
        controller = Controller(parent / "evidence", "demo-evidence", backend, high_threshold_ppm=1_000_000)
        try:
            low = controller.run(now=now)
            reported = controller.run(now=now, evidence="key_exposure")
            after = controller.run(now=now, evidence="endpoint_integrity_alert")
            checks["low_signal_does_not_mutate_keys"] = low["outcome"] == "no_rotation"
            checks["operator_reported_risk_overrides_low_draw"] = reported["outcome"] == "completed"
            checks["evidence_upgrade_does_not_redraw"] = low["randomizer"] == reported["randomizer"]
            checks["new_risk_after_rotation_is_not_claimed_resolved"] = after["review_required"]
        finally:
            controller.close()
    if not all(checks.values()):
        raise RuntimeError("demonstration_assertion_failed")
    return {
        "mode": "simulation", "prompt": PROMPT,
        "predictive_claim": False, "real_keys_generated": False, "network_contacted": False,
        "checks": checks, "passed": len(checks), "paused_phases": phases,
        "limits": "Synthetic backend exercises control flow; real SSH authentication requires separate integration tests.",
    }
