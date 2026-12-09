"""Durable daily decisions and restartable SSH identity rotation.

Only the backend performs key or remote-node operations. It must implement the
idempotent contract documented on Controller. This engine does not import the
interactive NAZA model, quantum simulation, or model/history AES rotation code.
"""

import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import contextmanager
from datetime import datetime, timezone as utc_timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .simulator import PROMPT, SOURCE, sample_day, validate_node

EVIDENCE = frozenset({"key_exposure", "revoked_key_use", "endpoint_integrity_alert"})
PHASES = (
    "DECIDED", "KEY_STAGED", "REMOTE_ADDED", "NEW_KEY_VERIFIED",
    "ACTIVE_POINTER_COMMITTED", "OLD_KEY_REMOVED", "COMPLETE",
)
STEPS = ("stage", "add", "probe", "activate", "retire", "confirm")
FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}\Z")
MAX_DAYS = 10000


class ControllerError(RuntimeError):
    """A fixed, nonsecret error code safe for the CLI to display."""


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _fingerprint(value):
    if not isinstance(value, str) or not FINGERPRINT.fullmatch(value):
        raise ControllerError("invalid_backend_fingerprint")
    return value


def _candidate(value):
    if type(value) is not dict or set(value) != {"fingerprint"}:
        raise ControllerError("invalid_backend_candidate")
    return {"fingerprint": _fingerprint(value["fingerprint"])}


def _private(path, directory=False):
    info = path.lstat()
    wanted = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not wanted or stat.S_ISLNK(info.st_mode):
        raise ControllerError("state_path_type")
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ControllerError("state_path_must_be_private")


def _now(value):
    value = value if value is not None else datetime.now(utc_timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ControllerError("aware_clock_required")
    try:
        timestamp = int(value.timestamp())
    except (ValueError, OverflowError, OSError):
        raise ControllerError("invalid_clock") from None
    if timestamp < 0 or timestamp > 253402300799:
        raise ControllerError("invalid_clock")
    return value.astimezone(utc_timezone.utc), timestamp


class Controller:
    """One ordinary rotation per local calendar day, with durable retry.

    Backend methods:
      current_identity() -> 'SHA256:...'
      stage(txid) -> {'fingerprint': 'SHA256:...'}
      add/probe/activate/retire/confirm(txid, candidate) -> None

    Every mutation must be idempotent for txid, including a timeout after the
    mutation actually succeeded. stage must remember the old identity and its
    key paths in backend-private state. The engine persists only public key
    fingerprints. probe must prove a fresh authenticated candidate connection;
    activate must atomically select the candidate locally; retire may remove
    only the managed old authorization; confirm proves the candidate still
    works. Failures retain the transaction for retry, never blindly roll back.

    Configuration is pinned to the state directory. State rollback/deletion,
    hostile privileged local users, and trusted-clock failure are outside this
    local durability guarantee.
    """

    def __init__(self, state_dir, node_id, backend, *, timezone="America/New_York",
                 high_threshold_ppm=900000, max_key_age_days=30):
        try:
            validate_node(node_id)
        except ValueError:
            raise ControllerError("invalid_node_id") from None
        if (type(high_threshold_ppm) is not int or not 0 <= high_threshold_ppm <= 1_000_000 or
                type(max_key_age_days) is not int or not 1 <= max_key_age_days <= 365):
            raise ControllerError("invalid_policy")
        if not isinstance(timezone, str) or len(timezone) > 128:
            raise ControllerError("invalid_timezone")
        try:
            self.zone = ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ControllerError("invalid_timezone") from None
        if not isinstance(state_dir, (str, os.PathLike)):
            raise ControllerError("invalid_state_directory")
        self.directory = Path(state_dir).absolute()
        try:
            self.directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        _private(self.directory, directory=True)
        self.node_id = node_id
        self.backend = backend
        self.threshold = high_threshold_ppm
        self.max_age_seconds = max_key_age_days * 86400
        self.policy = {
            "format": 1, "node_id": node_id, "timezone": timezone,
            "high_threshold_ppm": high_threshold_ppm, "max_key_age_days": max_key_age_days,
        }
        self._db = None
        with self._locked():
            database = self.directory / "controller.sqlite"
            try:
                descriptor = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
            _private(database)
            self._db = sqlite3.connect(database, isolation_level=None, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            try:
                self._db.execute("PRAGMA busy_timeout=5000")
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=FULL")
                version = self._db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1):
                    raise ControllerError("unsupported_state_version")
                self._db.executescript("""
                    CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS days (
                        day TEXT PRIMARY KEY, draw TEXT NOT NULL, evidence TEXT NOT NULL,
                        reasons TEXT NOT NULL, signal INTEGER NOT NULL,
                        review_required INTEGER NOT NULL DEFAULT 0,
                        txid TEXT, created_at INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rotations (
                        txid TEXT PRIMARY KEY, day TEXT NOT NULL UNIQUE,
                        phase TEXT NOT NULL, old_identity TEXT NOT NULL,
                        candidate TEXT, created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL, completed_at INTEGER,
                        error_code TEXT, attempts INTEGER NOT NULL DEFAULT 0
                    );
                    PRAGMA user_version=1;
                """)
                with self._transaction():
                    saved = self._meta("policy")
                    if saved is None:
                        self._set_meta("policy", _canonical(self.policy))
                    elif saved != _canonical(self.policy):
                        raise ControllerError("state_policy_mismatch")
                self._seed = self._load_seed()
            except BaseException:
                self._db.close()
                self._db = None
                raise

    @contextmanager
    def _locked(self):
        filename = self.directory / "controller.lock"
        try:
            descriptor = os.open(filename, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise ControllerError("state_lock_unavailable") from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ControllerError("state_lock_must_be_private")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ControllerError("controller_busy") from None
            yield
        finally:
            os.close(descriptor)

    @contextmanager
    def _transaction(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _load_seed(self):
        path = self.directory / "policy-seed.bin"
        expected = self._meta("sampler_seed_commitment")
        if not path.exists() and not path.is_symlink():
            if expected is not None or self._db.execute("SELECT COUNT(*) FROM days").fetchone()[0]:
                raise ControllerError("sampler_seed_missing")
            # Seed creation is serialized. A partial seed after a crash is an
            # error, never permission to redraw prior calendar-day decisions.
            try:
                seed = secrets.token_bytes(32)
            except Exception:
                raise ControllerError("entropy_unavailable") from None
            if not isinstance(seed, bytes) or len(seed) != 32:
                raise ControllerError("entropy_unavailable")
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(descriptor, "wb", closefd=False) as output:
                    output.write(seed)
                    output.flush()
                    os.fsync(output.fileno())
            finally:
                os.close(descriptor)
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        _private(path)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            seed = os.read(descriptor, 33)
        finally:
            os.close(descriptor)
        if len(seed) != 32:
            raise ControllerError("invalid_sampler_seed")
        commitment = hashlib.sha256(b"NAZA/sampler-seed/v1\0" + seed).hexdigest()
        if expected is not None and expected != commitment:
            raise ControllerError("sampler_seed_changed")
        if expected is None:
            self._set_meta("sampler_seed_commitment", commitment)
        return seed

    def _meta(self, name):
        row = self._db.execute("SELECT value FROM metadata WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, name, value):
        self._db.execute("INSERT INTO metadata(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, value))

    def _alive(self):
        if self._db is None:
            raise ControllerError("controller_closed")

    def _pending(self):
        rows = self._db.execute("SELECT * FROM rotations WHERE phase != 'COMPLETE' ORDER BY created_at").fetchall()
        if len(rows) > 1:
            raise ControllerError("inconsistent_pending_state")
        return rows[0] if rows else None

    def _baseline(self, timestamp):
        try:
            current = _fingerprint(self.backend.current_identity())
        except Exception:
            raise ControllerError("active_identity_unavailable") from None
        active = self._meta("active_identity")
        if active is None:
            with self._transaction():
                self._set_meta("active_identity", current)
                # This anchors age to enrollment, not the unknown original
                # creation time of an imported authentication key.
                self._set_meta("active_since", str(timestamp))
        elif active != current:
            raise ControllerError("active_identity_drift")

    def _day(self, day):
        return self._db.execute("SELECT * FROM days WHERE day=?", (day,)).fetchone()

    def _report(self, day, outcome):
        decision = self._day(day)
        if decision is None:
            raise ControllerError("missing_daily_state")
        draw = json.loads(decision["draw"])
        rotation = self._db.execute("SELECT * FROM rotations WHERE day=?", (day,)).fetchone()
        candidate = json.loads(rotation["candidate"]) if rotation and rotation["candidate"] else None
        evidence = json.loads(decision["evidence"])
        return {
            "node_id": self.node_id,
            "date": day,
            "timezone": self.policy["timezone"],
            "prompt": PROMPT,
            "randomizer": draw,
            "simulation_signal": "HIGH" if draw["score_ppm"] >= self.threshold else "LOW",
            "reported_risk": evidence,
            "key_theft_assessment": "operator_reported_risk" if evidence else "not_assessed",
            "signal": "HIGH" if decision["signal"] else "LOW",
            "reasons": json.loads(decision["reasons"]),
            "review_required": bool(decision["review_required"]),
            "outcome": outcome,
            "phase": rotation["phase"] if rotation else "NO_ROTATION",
            "transaction_id": rotation["txid"] if rotation else None,
            "old_fingerprint": rotation["old_identity"] if rotation else None,
            "candidate_fingerprint": candidate["fingerprint"] if candidate else None,
            "active_fingerprint": self._meta("active_identity"),
            "error_code": rotation["error_code"] if rotation else None,
            "external_step_outcome": "unknown_pending_retry" if rotation and rotation["error_code"] else "last_confirmed_phase",
            "predictive_claim": False,
        }

    def _upgrade_evidence(self, decision, evidence):
        if evidence is None:
            return
        reported = json.loads(decision["evidence"])
        reasons = json.loads(decision["reasons"])
        if evidence not in reported:
            reported.append(evidence)
            reasons.append("operator_reported_" + evidence)
        rotation = self._db.execute("SELECT phase,error_code FROM rotations WHERE day=?", (decision["day"],)).fetchone()
        after_cutover = rotation and (
            rotation["phase"] in ("ACTIVE_POINTER_COMMITTED", "OLD_KEY_REMOVED", "COMPLETE") or
            # An activation timeout may have happened after the pointer moved.
            (rotation["phase"] == "NEW_KEY_VERIFIED" and rotation["error_code"] == "backend_activate_failed")
        )
        # An explicit later report cannot be assumed to describe the same
        # incident merely because its enum matches an earlier report. Finish
        # pending state reconciliation, but never label that risk resolved.
        self._db.execute("UPDATE days SET evidence=?, reasons=?, signal=1, review_required=? WHERE day=?",
                         (_canonical(reported), _canonical(reasons), int(bool(after_cutover) or bool(decision["review_required"])), decision["day"]))

    def run(self, *, now=None, evidence=None):
        """Perform/resume today's decision. Backend failures return pending_retry.

        evidence is an operator-reported enum, not an observed detector output.
        Explicit risk after cutover or today's completed rotation requires review;
        it is not silently declared resolved or used to reroll the daily draw.
        """
        self._alive()
        if evidence is not None and (not isinstance(evidence, str) or evidence not in EVIDENCE):
            raise ControllerError("invalid_reported_risk")
        instant, timestamp = _now(now)
        day = instant.astimezone(self.zone).date().isoformat()
        with self._locked():
            last_seen = self._meta("last_seen")
            if last_seen is not None and timestamp < int(last_seen):
                raise ControllerError("clock_moved_backwards")
            self._set_meta("last_seen", str(timestamp))
            pending = self._pending()
            if pending:
                # Finish a previous day's transaction before considering a new
                # draw. A later invocation can then evaluate the current day.
                with self._transaction():
                    self._upgrade_evidence(self._day(pending["day"]), evidence)
                return self._resume(pending["txid"], timestamp)
            self._baseline(timestamp)
            decision = self._day(day)
            if decision is None:
                if self._db.execute("SELECT COUNT(*) FROM days").fetchone()[0] >= MAX_DAYS:
                    raise ControllerError("history_capacity_exhausted")
                draw = sample_day(self._seed, self.node_id, day)
                reasons = []
                if draw["score_ppm"] >= self.threshold:
                    reasons.append("simulation_threshold")
                if timestamp - int(self._meta("active_since")) >= self.max_age_seconds:
                    reasons.append("maximum_key_age")
                if evidence:
                    reasons.append("operator_reported_" + evidence)
                with self._transaction():
                    self._db.execute("INSERT INTO days(day,draw,evidence,reasons,signal,created_at) VALUES(?,?,?,?,?,?)",
                                     (day, _canonical(draw), _canonical([evidence] if evidence else []), _canonical(reasons), int(bool(reasons)), timestamp))
            else:
                with self._transaction():
                    self._upgrade_evidence(decision, evidence)
                    # A second invocation can cross an age deadline without
                    # changing or resampling its calendar-day draw.
                    if not decision["txid"] and timestamp - int(self._meta("active_since")) >= self.max_age_seconds:
                        current = self._day(day)
                        reasons = json.loads(current["reasons"])
                        if "maximum_key_age" not in reasons:
                            reasons.append("maximum_key_age")
                            self._db.execute("UPDATE days SET reasons=?,signal=1 WHERE day=?", (_canonical(reasons), day))
            decision = self._day(day)
            if decision["review_required"]:
                return self._report(day, "evidence_after_rotation_requires_review")
            if decision["txid"]:
                return self._report(day, "already_completed_today")
            if not decision["signal"]:
                return self._report(day, "no_rotation")
            try:
                txid = secrets.token_hex(16)
            except Exception:
                raise ControllerError("entropy_unavailable") from None
            if not isinstance(txid, str) or re.fullmatch(r"[0-9a-f]{32}", txid) is None:
                raise ControllerError("entropy_unavailable")
            with self._transaction():
                self._db.execute("INSERT INTO rotations(txid,day,phase,old_identity,created_at,updated_at) VALUES(?,?,'DECIDED',?,?,?)",
                                 (txid, day, self._meta("active_identity"), timestamp, timestamp))
                self._db.execute("UPDATE days SET txid=? WHERE day=?", (txid, day))
            return self._resume(txid, timestamp)

    def _resume(self, txid, timestamp):
        while True:
            row = self._db.execute("SELECT * FROM rotations WHERE txid=?", (txid,)).fetchone()
            if row["phase"] not in PHASES:
                raise ControllerError("invalid_rotation_phase")
            if row["phase"] == "COMPLETE":
                outcome = ("evidence_after_rotation_requires_review"
                           if self._day(row["day"])["review_required"] else "completed")
                return self._report(row["day"], outcome)
            index = PHASES.index(row["phase"])
            method = STEPS[index]
            candidate = _candidate(json.loads(row["candidate"])) if row["candidate"] else None
            self._db.execute("UPDATE rotations SET attempts=attempts+1,error_code=NULL,updated_at=? WHERE txid=?", (timestamp, txid))
            try:
                if method == "stage":
                    candidate = _candidate(self.backend.stage(txid))
                    if candidate["fingerprint"] == row["old_identity"]:
                        raise ControllerError("candidate_not_new")
                else:
                    if candidate is None:
                        raise ControllerError("missing_candidate")
                    result = getattr(self.backend, method)(txid, dict(candidate))
                    if result is not None:
                        # A false/unknown probe value must never be mistaken
                        # for the contract's confirmed-success return.
                        raise ControllerError("invalid_backend_result")
            except Exception:
                # The mutation may have happened despite a timeout. Preserve
                # this phase and retry the exact same idempotent transaction.
                self._db.execute("UPDATE rotations SET error_code=? WHERE txid=?", ("backend_" + method + "_failed", txid))
                return self._report(row["day"], "pending_retry")
            next_phase = PHASES[index + 1]
            with self._transaction():
                self._db.execute("UPDATE rotations SET phase=?,candidate=?,updated_at=?,completed_at=?,error_code=NULL WHERE txid=?",
                                 (next_phase, _canonical(candidate), timestamp, timestamp if next_phase == "COMPLETE" else None, txid))
                if next_phase == "ACTIVE_POINTER_COMMITTED":
                    self._set_meta("active_identity", candidate["fingerprint"])
                    self._set_meta("active_since", str(row["created_at"]))

    def status(self, *, now=None):
        """Read current state without drawing or invoking the backend."""
        self._alive()
        if now is not None:
            _now(now)
        with self._locked():
            pending = self._pending()
            if pending:
                return self._report(pending["day"], "pending_retry")
            latest = self._db.execute("SELECT day,review_required,txid FROM days ORDER BY day DESC LIMIT 1").fetchone()
            if latest:
                outcome = ("evidence_after_rotation_requires_review" if latest["review_required"] else
                           "already_completed_today" if latest["txid"] else "no_rotation")
                return self._report(latest["day"], outcome)
            return {
                "node_id": self.node_id, "timezone": self.policy["timezone"],
                "outcome": "not_run", "phase": "NOT_RUN", "active_fingerprint": self._meta("active_identity"),
                "key_theft_assessment": "not_assessed", "predictive_claim": False,
            }

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None
        self._seed = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
