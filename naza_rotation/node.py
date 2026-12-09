"""Provisioned SSH node helper; manages one dedicated public-key file only."""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tempfile
from contextlib import contextmanager

MAX_BYTES = 65536
TXID = re.compile(r"[0-9a-f]{32}\Z")
FP = re.compile(r"SHA256:[A-Za-z0-9+/]{43}\Z")
KEY_TYPES = {"ssh-ed25519", "ssh-mldsa44-ed25519"}
OPTIONS = {"restrict", "restrict,pty"}


class NodeError(ValueError):
    """A bounded public error code, never raw file contents or credentials."""


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise NodeError("duplicate_json_field")
        result[key] = value
    return result


def strict_json(data: bytes):
    if len(data) > MAX_BYTES:
        raise NodeError("request_size")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(NodeError("invalid_json")))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise NodeError("invalid_json") from error


def _exact(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise NodeError("invalid_schema")


def public_key(text: str) -> tuple[str, str]:
    """Return normalized raw public key and its OpenSSH SHA-256 fingerprint."""
    if not isinstance(text, str) or len(text) > 16384 or "\n" in text.strip() or "\r" in text:
        raise NodeError("invalid_public_key")
    fields = text.strip().split()
    if len(fields) < 2 or fields[0] not in KEY_TYPES:
        raise NodeError("unsupported_public_key")
    try:
        blob = base64.b64decode(fields[1], validate=True)
        size = struct.unpack(">I", blob[:4])[0]
        embedded = blob[4:4 + size].decode("ascii")
    except (ValueError, UnicodeError, struct.error) as error:
        raise NodeError("invalid_public_key") from error
    if (embedded != fields[0] or len(blob) <= 4 + size or len(blob) > 12288 or
            base64.b64encode(blob).decode() != fields[1]):
        raise NodeError("invalid_public_key")
    if fields[0] == "ssh-ed25519" and (len(blob) != 51 or blob[15:19] != b"\x00\x00\x00\x20"):
        raise NodeError("invalid_public_key")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return fields[0] + " " + fields[1], fingerprint


def _private_directory(path: Path, *, create=False):
    if not path.is_absolute():
        raise NodeError("absolute_path_required")
    if create:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise NodeError("private_directory_required")


def _read(path: Path, maximum=MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise NodeError("private_regular_file_required")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise NodeError("file_size")
        return data
    finally:
        os.close(fd)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic(path: Path, content: bytes):
    _private_directory(path.parent)
    if path.exists() or path.is_symlink():
        _read(path)
    fd, temporary = tempfile.mkstemp(prefix=".naza-write-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def authenticated_fingerprint() -> str:
    """Require actual sshd ExposeAuthInfo evidence for one raw public-key login."""
    filename = os.environ.get("SSH_USER_AUTH")
    if not filename or not Path(filename).is_absolute():
        raise NodeError("ssh_auth_info_required")
    lines = _read(Path(filename), 32768).decode("ascii").splitlines()
    if len(lines) != 1 or not lines[0].startswith("publickey "):
        raise NodeError("single_public_key_auth_required")
    _, fingerprint = public_key(lines[0][len("publickey "):])
    return fingerprint


class NodeStore:
    def __init__(self, state_dir):
        self.directory = Path(state_dir).absolute()
        _private_directory(self.directory, create=True)
        self.state_path = self.directory / "node.json"
        self.intent_path = self.directory / "intent.json"

    @contextmanager
    def _lock(self):
        fd = os.open(self.directory / "node.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise NodeError("private_lock_required")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _validate(state):
        _exact(state, {"v", "authorized_file", "key_options", "active_public_key", "pending", "last"})
        if type(state["v"]) is not int or state["v"] != 1 or state["key_options"] not in OPTIONS:
            raise NodeError("invalid_node_state")
        if not isinstance(state["authorized_file"], str):
            raise NodeError("invalid_node_state")
        path = Path(state["authorized_file"])
        if not path.is_absolute():
            raise NodeError("absolute_path_required")
        _private_directory(path.parent)
        public_key(state["active_public_key"])
        if state["pending"] is not None:
            p = state["pending"]
            _exact(p, {"txid", "old_fingerprint", "candidate_public_key"})
            if not isinstance(p["txid"], str) or not TXID.fullmatch(p["txid"]):
                raise NodeError("invalid_transaction")
            if p["old_fingerprint"] != public_key(state["active_public_key"])[1]:
                raise NodeError("invalid_node_state")
            if public_key(p["candidate_public_key"])[1] == p["old_fingerprint"]:
                raise NodeError("candidate_must_change")
        if state["last"] is not None:
            last = state["last"]
            _exact(last, {"txid", "old_fingerprint", "candidate_fingerprint"})
            if not isinstance(last["txid"], str) or not TXID.fullmatch(last["txid"]):
                raise NodeError("invalid_transaction")
            if not all(isinstance(last[k], str) and FP.fullmatch(last[k]) for k in ("old_fingerprint", "candidate_fingerprint")):
                raise NodeError("invalid_node_state")
        return state

    @staticmethod
    def _render(state):
        keys = [public_key(state["active_public_key"])[0]]
        if state["pending"]:
            keys.append(public_key(state["pending"]["candidate_public_key"])[0])
        return ("# Dedicated NAZA-managed authorization file. Do not add unrelated keys.\n" +
                "".join(state["key_options"] + " " + key + " naza-managed\n" for key in keys)).encode()

    def initialize(self, authorized_file, key_text, key_options="restrict"):
        with self._lock():
            if self.state_path.exists() or self.intent_path.exists():
                raise NodeError("node_already_initialized")
            target = Path(authorized_file)
            state = self._validate({"v": 1, "authorized_file": str(target), "key_options": key_options,
                                    "active_public_key": public_key(key_text)[0], "pending": None, "last": None})
            # Never overwrite a pre-existing authorization source during enrollment.
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(self._render(state))
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(target.parent)
            _atomic(self.state_path, _encode(state))
            return self._status(state, "init")

    def _load(self, authenticated):
        current_bytes = _read(self.state_path)
        state = self._validate(strict_json(current_bytes))
        # Recovery is a write operation too. Require an enrolled identity before
        # completing a previously authorized intent, then re-check after recovery.
        before = self._status(state, "status")
        if authenticated is None or authenticated not in {before["active_fingerprint"], before["pending_fingerprint"]}:
            raise NodeError("unenrolled_authentication")
        if self.intent_path.exists() or self.intent_path.is_symlink():
            intent = strict_json(_read(self.intent_path))
            _exact(intent, {"before_state", "next_state", "before_authorized", "after_authorized"})
            next_state = self._validate(intent["next_state"])
            if (state["authorized_file"] != next_state["authorized_file"] or
                    state["key_options"] != next_state["key_options"] or
                    _digest(current_bytes) not in {intent["before_state"], _digest(_encode(next_state))}):
                raise NodeError("node_journal_conflict")
            path = Path(state["authorized_file"])
            observed = _digest(_read(path))
            if (observed not in {intent["before_authorized"], intent["after_authorized"]} or
                    _digest(self._render(next_state)) != intent["after_authorized"]):
                raise NodeError("authorization_file_conflict")
            _atomic(path, self._render(next_state))
            _atomic(self.state_path, _encode(next_state))
            self.intent_path.unlink()
            _sync_directory(self.directory)
            state = next_state
        if _read(Path(state["authorized_file"])) != self._render(state):
            raise NodeError("authorization_file_conflict")
        return state

    def _transition(self, before, after):
        self._validate(after)
        path = Path(before["authorized_file"])
        before_bytes = _read(self.state_path)
        if _read(path) != self._render(before):
            raise NodeError("authorization_file_conflict")
        intent = {"before_state": _digest(before_bytes), "next_state": after,
                  "before_authorized": _digest(self._render(before)),
                  "after_authorized": _digest(self._render(after))}
        _atomic(self.intent_path, _encode(intent))
        _atomic(path, self._render(after))
        _atomic(self.state_path, _encode(after))
        self.intent_path.unlink()
        _sync_directory(self.directory)

    @staticmethod
    def _status(state, op):
        pending = state["pending"]
        return {"v": 1, "op": op, "active_fingerprint": public_key(state["active_public_key"])[1],
                "pending_fingerprint": public_key(pending["candidate_public_key"])[1] if pending else None,
                "pending_txid": pending["txid"] if pending else None,
                "last_txid": state["last"]["txid"] if state["last"] else None}

    def handle(self, request, authenticated):
        schemas = {"status": {"v", "op"},
                   "stage": {"v", "op", "txid", "old_fingerprint", "candidate_public_key"},
                   "probe": {"v", "op", "txid", "expected_fingerprint", "challenge"},
                   "retire": {"v", "op", "txid", "old_fingerprint", "candidate_fingerprint"}}
        if not isinstance(request, dict) or not isinstance(request.get("op"), str) or request["op"] not in schemas:
            raise NodeError("unsupported_operation")
        op = request["op"]
        _exact(request, schemas[op])
        if type(request["v"]) is not int or request["v"] != 1:
            raise NodeError("unsupported_version")
        if op != "status" and (not isinstance(request["txid"], str) or not TXID.fullmatch(request["txid"])):
            raise NodeError("invalid_transaction")
        with self._lock():
            state = self._load(authenticated)
            status = self._status(state, op)
            if authenticated not in {status["active_fingerprint"], status["pending_fingerprint"]} or authenticated is None:
                raise NodeError("unenrolled_authentication")
            if op == "status":
                return status
            if op == "probe":
                if (authenticated != request["expected_fingerprint"] or
                        not isinstance(request["challenge"], str) or
                        not re.fullmatch(r"[0-9a-f]{64}", request["challenge"]) or
                        request["txid"] not in {status["pending_txid"], status["last_txid"]}):
                    raise NodeError("probe_identity_mismatch")
                return {**status, "authenticated_fingerprint": authenticated,
                        "challenge": request["challenge"], "txid": request["txid"]}
            if op == "stage":
                candidate, fingerprint = public_key(request["candidate_public_key"])
                if (authenticated != request["old_fingerprint"] or
                        authenticated != status["active_fingerprint"] or fingerprint == authenticated):
                    raise NodeError("stage_identity_mismatch")
                pending = {"txid": request["txid"], "old_fingerprint": authenticated,
                           "candidate_public_key": candidate}
                if state["pending"] is not None and state["pending"] != pending:
                    raise NodeError("transaction_conflict")
                if state["last"] and state["last"]["txid"] == request["txid"]:
                    raise NodeError("transaction_reuse")
                if state["pending"] is None:
                    updated = {**state, "pending": pending}
                    self._transition(state, updated)
                    state = updated
                return self._status(state, op)
            if authenticated != request["candidate_fingerprint"]:
                raise NodeError("retirement_requires_candidate_authentication")
            last = {"txid": request["txid"], "old_fingerprint": request["old_fingerprint"],
                    "candidate_fingerprint": request["candidate_fingerprint"]}
            if state["last"] == last and status["active_fingerprint"] == authenticated and state["pending"] is None:
                return status
            if (not state["pending"] or state["pending"]["txid"] != request["txid"] or
                    state["pending"]["old_fingerprint"] != request["old_fingerprint"] or
                    status["pending_fingerprint"] != authenticated):
                raise NodeError("retirement_transaction_mismatch")
            updated = {**state, "active_public_key": state["pending"]["candidate_public_key"],
                       "pending": None, "last": last}
            self._transition(state, updated)
            return self._status(updated, op)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="locally enroll a dedicated authorization file")
    init.add_argument("--state-dir", required=True)
    init.add_argument("--authorized-file", required=True)
    init.add_argument("--public-key", required=True)
    init.add_argument("--key-options", choices=sorted(OPTIONS), default="restrict")
    serve = sub.add_parser("serve", help="handle one bounded authenticated SSH request")
    serve.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    try:
        store = NodeStore(args.state_dir)
        if args.command == "init":
            # Public enrollment input need not be secret, but is still bounded.
            with open(args.public_key, "rb") as stream:
                public = stream.read(16385)
            if len(public) > 16384:
                raise NodeError("invalid_public_key")
            result = store.initialize(args.authorized_file, public.decode("ascii"), args.key_options)
        else:
            authenticated = authenticated_fingerprint()
            result = store.handle(strict_json(sys.stdin.buffer.read(MAX_BYTES + 1)), authenticated)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (NodeError, OSError, UnicodeError, ValueError, TypeError, RecursionError) as error:
        code = str(error) if isinstance(error, NodeError) else "node_operation_failed"
        print(json.dumps({"v": 1, "error": code}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
