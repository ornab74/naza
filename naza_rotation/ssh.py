"""Strict, resumable SSH *user identity* rotation for a provisioned node.

The node helper and independently enrolled host key are prerequisites. This
backend never changes server host keys, runs model text, or derives credentials
from the simulation sampler. Native ssh-keygen owns key generation.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import threading
from types import MappingProxyType


PQ_KEX = ("mlkem768x25519-sha256", "sntrup761x25519-sha512", "sntrup761x25519-sha512@openssh.com")
CIPHER = "aes256-gcm@openssh.com"
KEY_TYPES = {"mldsa44-ed25519": "ssh-mldsa44-ed25519", "ed25519": "ssh-ed25519"}
HOST_ALGORITHMS = ("ssh-mldsa44-ed25519", "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "rsa-sha2-512", "rsa-sha2-256")
FP = re.compile(r"SHA256:[A-Za-z0-9+/]{43}\Z")
TXID = re.compile(r"[a-f0-9]{32}\Z")
IDENTITY = re.compile(r"(?:bootstrap|transactions/[a-f0-9]{32})/id_key\Z")
MAX_STDOUT = 64 * 1024
MAX_STDERR = 128 * 1024
MAX_PRIVATE = 64 * 1024


class BackendError(Exception):
    """Fixed nonsecret error code; raw subprocess output is never reported."""


def _fail(code):
    raise BackendError(code)


def _private_dir(path):
    path = Path(path)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        _fail("state_directory_type")
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        _fail("state_directory_permissions")
    return path


def _read(path, maximum, *, secret=True):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
                _fail("state_file_type_or_size")
            if secret and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                _fail("state_file_permissions")
            if not secret and info.st_mode & 0o022:
                _fail("trust_file_writable_by_others")
            result = bytearray()
            while len(result) <= maximum:
                block = os.read(descriptor, min(8192, maximum + 1 - len(result)))
                if not block:
                    break
                result.extend(block)
            if not result or len(result) > maximum:
                _fail("state_file_empty_or_oversize")
            return bytes(result)
        finally:
            os.close(descriptor)
    except OSError:
        _fail("state_file_unavailable")


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_private_key(path):
    """Persist native keygen output before publishing its candidate identity."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o077 or not 0 < info.st_size <= MAX_PRIVATE):
                _fail("private_key_sync_precondition")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _sync_directory(Path(path).parent)
    except OSError:
        _fail("private_key_sync_failed")


def _write(path, data, *, replace=True):
    path = Path(path)
    _private_dir(path.parent)
    if path.exists() or path.is_symlink():
        _read(path, MAX_PRIVATE, secret=True)
        if not replace:
            _fail("state_file_already_exists")
    temporary = path.parent / (".write-" + secrets.token_hex(16))
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            # link() is exclusive even if an unexpected concurrent writer has
            # appeared. Both names are within the private state directory.
            os.link(temporary, path, follow_symlinks=False)
            temporary.unlink()
        _sync_directory(path.parent)
    except OSError:
        _fail("state_write_failed")
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _parse_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("duplicate_json_field")
            result[key] = value
        return result
    try:
        result = json.loads(data, object_pairs_hook=pairs, parse_constant=lambda _: _fail("invalid_json_number"))
    except (ValueError, UnicodeError, RecursionError):
        _fail("invalid_json")
    if not isinstance(result, dict):
        _fail("invalid_json_schema")
    return result


def _path_text(value, *, remote=False):
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 4096:
        _fail("absolute_path_required")
    if any(ord(c) < 32 or ord(c) > 126 or c in '"\\%$' for c in value):
        _fail("unsupported_path_spelling")
    if ".." in Path(value).parts or (remote and not re.fullmatch(r"/[A-Za-z0-9_./ -]+", value)):
        _fail("unsupported_path_spelling")
    return value


def _binary(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        _fail("invalid_binary")
    if "/" in value:
        _path_text(value)
    elif not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        _fail("invalid_binary")
    found = shutil.which(value)
    if not found:
        _fail("local_binary_unavailable")
    return str(Path(found).absolute())


def _public_key(text):
    if not isinstance(text, str) or len(text) > 16384 or "\n" in text.strip() or "\r" in text:
        _fail("invalid_public_key")
    fields = text.strip().split()
    if len(fields) < 2 or fields[0] not in KEY_TYPES.values():
        _fail("unsupported_public_key")
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except ValueError:
        _fail("invalid_public_key")
    if len(blob) < 8 or len(blob) > 12288:
        _fail("invalid_public_key")
    size = int.from_bytes(blob[:4], "big")
    if blob[4:4 + size] != fields[0].encode() or size > 128 or len(blob) <= 4 + size or base64.b64encode(blob).decode() != fields[1]:
        _fail("public_key_type_mismatch")
    if fields[0] == "ssh-ed25519" and (len(blob) != 51 or blob[15:19] != b"\x00\x00\x00\x20"):
        _fail("invalid_public_key")
    canonical = fields[0] + " " + base64.b64encode(blob).decode()
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return canonical, fingerprint, fields[0]


def _capture(argv, *, data=b"", timeout=30, max_stdout=MAX_STDOUT, max_stderr=MAX_STDERR):
    """Bound both streams and the process deadline without shell invocation."""
    environment = dict(os.environ, LC_ALL="C", LANG="C", SSH_ASKPASS_REQUIRE="never")
    environment.pop("SSH_ASKPASS", None)
    environment.pop("SSH_AUTH_SOCK", None)
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=environment)
    except OSError:
        _fail("local_process_unavailable")
    output, diagnostic = bytearray(), bytearray()
    overflow, failure = threading.Event(), threading.Event()

    def reader(stream, target, limit):
        try:
            while True:
                block = stream.read1(8192)
                if not block:
                    break
                if len(target) + len(block) > limit:
                    overflow.set()
                    process.kill()
                    break
                target.extend(block)
        except OSError:
            failure.set()

    def writer():
        try:
            process.stdin.write(data)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass

    threads = [threading.Thread(target=reader, args=(process.stdout, output, max_stdout), daemon=True),
               threading.Thread(target=reader, args=(process.stderr, diagnostic, max_stderr), daemon=True),
               threading.Thread(target=writer, daemon=True)]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        for thread in threads:
            thread.join(timeout=1)
        if not any(thread.is_alive() for thread in threads):
            process.stdout.close()
            process.stderr.close()
    if timed_out:
        _fail("process_timeout_outcome_unknown")
    if overflow.is_set():
        _fail("process_output_limit")
    if failure.is_set() or any(thread.is_alive() for thread in threads):
        _fail("process_capture_incomplete")
    return process.returncode, bytes(output), bytes(diagnostic)


def _verified_handshake(log, returncode):
    text = log.decode("utf-8", errors="replace")
    exchanges = re.findall(r"^debug1: kex: algorithm: (\S+)\s*$", text, re.MULTILINE)
    hosts = re.findall(r"^debug1: kex: host key algorithm: (\S+)\s*$", text, re.MULTILINE)
    if returncode or not exchanges or len(exchanges) > 8 or len(hosts) != len(exchanges):
        return False
    if any(value not in PQ_KEX for value in exchanges) or any(value not in HOST_ALGORITHMS for value in hosts):
        return False
    for direction in ("server->client", "client->server"):
        records = re.findall(r"^debug1: kex: " + re.escape(direction) +
                             r" cipher: (\S+) MAC: \S+ compression: (\S+)\s*$", text, re.MULTILINE)
        if len(records) != len(exchanges) or any(cipher != CIPHER or compression != "none" for cipher, compression in records):
            return False
    return bool(re.search(r'^Authenticated to .+ using "publickey"\.\s*$', text, re.MULTILINE))


class SSHBackend:
    def __init__(self, config: dict, state_dir: Path):
        required = {"host", "user", "known_hosts", "node_helper", "remote_state_dir"}
        optional = {"port", "ssh_binary", "keygen_binary", "key_type"}
        if not isinstance(config, dict) or not required <= config.keys() or config.keys() - required - optional:
            _fail("invalid_ssh_configuration")
        self.config = dict(config)
        host = config["host"]
        if not isinstance(host, str) or len(host) > 253:
            _fail("invalid_host")
        try:
            ipaddress.ip_address(host)
            if "%" in host:
                _fail("invalid_host")
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9.])?", host) or any(
                not label or len(label) > 63 for label in host.rstrip(".").split(".")):
                _fail("invalid_host")
        if not isinstance(config["user"], str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", config["user"]):
            _fail("invalid_user")
        port = config.get("port", 22)
        if type(port) is not int or not 1 <= port <= 65535:
            _fail("invalid_port")
        self.config["port"] = port
        self.config["key_type"] = config.get("key_type", "mldsa44-ed25519")
        if self.config["key_type"] not in KEY_TYPES:
            _fail("unsupported_key_type")
        self.config["known_hosts"] = _path_text(config["known_hosts"])
        trust = _read(self.config["known_hosts"], 1024 * 1024, secret=False)
        for name in ("node_helper", "remote_state_dir"):
            self.config[name] = _path_text(config[name], remote=True)
        self.ssh = _binary(config.get("ssh_binary", "ssh"))
        self.keygen = _binary(config.get("keygen_binary", "ssh-keygen"))
        self.config["ssh_binary"] = self.ssh
        self.config["keygen_binary"] = self.keygen
        state_path = Path(state_dir).absolute()
        _path_text(str(state_path))
        self.directory = _private_dir(state_path) / "ssh"
        _private_dir(self.directory)
        self._trust_digest = hashlib.sha256(trust).hexdigest()
        binding = {"v": 1, "ssh": self.config, "known_hosts_sha256": self._trust_digest}
        binding_path = self.directory / "configuration.json"
        if binding_path.exists() or binding_path.is_symlink():
            if _parse_json(_read(binding_path, MAX_PRIVATE)) != binding:
                _fail("ssh_configuration_changed")
        else:
            if (self.directory / "current.json").exists() or (self.directory / "transactions").exists():
                _fail("unbound_existing_ssh_state")
            _write(binding_path, _json_bytes(binding), replace=False)
        # Native SSH must not reopen an independently writable enrollment
        # source after our digest check. Keep a private, write-once snapshot of
        # the accepted bytes; recovery may recreate a missing snapshot only
        # after the persisted configuration/source digest matched above.
        self.trust_snapshot = self.directory / "known_hosts.enrolled"
        if not self.trust_snapshot.exists() and not self.trust_snapshot.is_symlink():
            _write(self.trust_snapshot, trust, replace=False)
        if hashlib.sha256(_read(self.trust_snapshot, 1024 * 1024)).hexdigest() != self._trust_digest:
            _fail("host_trust_snapshot_mismatch")
        self.config = MappingProxyType(dict(self.config))
        _private_dir(self.directory / "transactions")
        self._caps = None

    def _save(self, path, value):
        _write(path, _json_bytes(value))

    def _identity(self, value):
        if not isinstance(value, dict) or set(value) != {"identity", "public_key", "fingerprint"}:
            _fail("invalid_identity_state")
        if not isinstance(value["identity"], str) or not IDENTITY.fullmatch(value["identity"]):
            _fail("invalid_identity_state")
        public, fingerprint, _ = _public_key(value["public_key"])
        if public != value["public_key"] or fingerprint != value["fingerprint"]:
            _fail("identity_fingerprint_mismatch")
        path = self.directory / value["identity"]
        _private_dir(path.parent)
        _read(path, MAX_PRIVATE)
        return dict(value)

    def _current(self):
        value = _parse_json(_read(self.directory / "current.json", MAX_PRIVATE))
        if set(value) != {"v", "identity"} or type(value["v"]) is not int or value["v"] != 1:
            _fail("invalid_identity_state")
        return self._identity(value["identity"])

    def current_identity(self):
        return self._current()["fingerprint"]

    def active_identity_path(self):
        """Local path for an explicitly configured client; never in public reports."""
        return self.directory / self._current()["identity"]

    def _derive_public(self, path):
        _read(path, MAX_PRIVATE)
        code, output, _ = _capture([self.keygen, "-y", "-P", "", "-f", str(path)], timeout=15, max_stdout=16384)
        if code:
            _fail("unencrypted_identity_required")
        try:
            return _public_key(output.decode("ascii").strip())
        except UnicodeError:
            _fail("invalid_public_key")

    def initialize(self, initial_identity: Path):
        pointer = self.directory / "current.json"
        if pointer.exists() or pointer.is_symlink():
            return self.current_identity()
        bootstrap = _private_dir(self.directory / "bootstrap")
        destination = bootstrap / "id_key"
        initial = _read(Path(initial_identity), MAX_PRIVATE)
        if destination.exists() or destination.is_symlink():
            if not secrets.compare_digest(_read(destination, MAX_PRIVATE), initial):
                _fail("bootstrap_identity_conflict")
        else:
            _write(destination, initial, replace=False)
        public, fingerprint, _ = self._derive_public(destination)
        _write(bootstrap / "id_key.pub", (public + "\n").encode())
        self._save(pointer, {"v": 1, "identity": {"identity": "bootstrap/id_key", "public_key": public, "fingerprint": fingerprint}})
        return fingerprint

    def _capabilities(self):
        if self._caps is None:
            values = {}
            for kind in ("kex", "cipher", "HostKeyAlgorithms", "PubkeyAcceptedAlgorithms"):
                code, output, _ = _capture([self.ssh, "-Q", kind], timeout=10)
                if code:
                    _fail("ssh_capability_query_failed")
                values[kind] = set(output.decode("ascii", errors="replace").splitlines())
            approved = [algorithm for algorithm in PQ_KEX if algorithm in values["kex"]]
            hosts = [algorithm for algorithm in HOST_ALGORITHMS if algorithm in values["HostKeyAlgorithms"]]
            if not approved or not hosts or CIPHER not in values["cipher"]:
                _fail("required_pq_transport_unavailable")
            self._caps = {"kex": approved, "hosts": hosts, "user": values["PubkeyAcceptedAlgorithms"]}
        return self._caps

    def _journal(self, txid, *, create=False):
        if not isinstance(txid, str) or not TXID.fullmatch(txid):
            _fail("invalid_transaction_id")
        directory = _private_dir(self.directory / "transactions" / txid)
        path = directory / "journal.json"
        if not path.exists() and not path.is_symlink() and create:
            self._save(path, {"v": 1, "txid": txid, "old": self._current(), "candidate": None,
                              "key_type": self.config["key_type"], "generation_started": False,
                              "verified": False, "activated": False, "retired": False, "confirmed": False})
        journal = _parse_json(_read(path, MAX_PRIVATE))
        expected = {"v", "txid", "old", "candidate", "key_type", "generation_started", "verified", "activated", "retired", "confirmed"}
        if set(journal) != expected or type(journal["v"]) is not int or journal["v"] != 1 or journal["txid"] != txid or journal["key_type"] != self.config["key_type"]:
            _fail("invalid_transaction_state")
        for flag in ("generation_started", "verified", "activated", "retired", "confirmed"):
            if type(journal[flag]) is not bool:
                _fail("invalid_transaction_state")
        self._identity(journal["old"])
        if journal["candidate"] is not None:
            self._identity(journal["candidate"])
        return path, journal

    def stage(self, txid):
        caps = self._capabilities()
        if KEY_TYPES[self.config["key_type"]] not in caps["user"]:
            _fail("required_user_signature_unavailable")
        journal_path, journal = self._journal(txid, create=True)
        key_path = journal_path.parent / "id_key"
        if journal["candidate"] is None:
            if not key_path.exists() and not key_path.is_symlink():
                if journal["generation_started"]:
                    _fail("key_generation_outcome_unknown")
                journal["generation_started"] = True
                self._save(journal_path, journal)
                code, _, _ = _capture([self.keygen, "-q", "-t", self.config["key_type"], "-N", "",
                                       "-C", "naza-rotation-" + txid, "-f", str(key_path)], timeout=60)
                if code:
                    _fail("key_generation_failed")
                _sync_directory(key_path.parent)
            # A crash after complete private-key creation can be reconciled from
            # that key. Incomplete/absent keys are never silently regenerated.
            public, fingerprint, algorithm = self._derive_public(key_path)
            if algorithm != KEY_TYPES[journal["key_type"]] or fingerprint == journal["old"]["fingerprint"]:
                _fail("candidate_identity_invalid")
            # ssh-keygen has closed the file, but close alone does not promise
            # persistence across power loss. Publish no candidate until both
            # its private data and directory entry have been synchronized.
            _sync_private_key(key_path)
            public_path = key_path.with_suffix(".pub")
            if public_path.exists() or public_path.is_symlink():
                existing, _, _ = _public_key(_read(public_path, 16384, secret=False).decode("ascii"))
                if existing != public:
                    _fail("candidate_public_key_mismatch")
                # ssh-keygen creates a public file with normal public-file mode.
                # Replace it atomically with our private-state representation.
                public_path.unlink()
            _write(public_path, (public + "\n").encode(), replace=False)
            journal["candidate"] = {"identity": "transactions/" + txid + "/id_key", "public_key": public, "fingerprint": fingerprint}
            self._save(journal_path, journal)
        else:
            public, fingerprint, _ = self._derive_public(key_path)
            if public != journal["candidate"]["public_key"] or fingerprint != journal["candidate"]["fingerprint"]:
                _fail("candidate_private_key_mismatch")
            _sync_private_key(key_path)
        return {"fingerprint": journal["candidate"]["fingerprint"]}

    def _candidate(self, txid, candidate):
        path, journal = self._journal(txid)
        if not isinstance(candidate, dict) or set(candidate) != {"fingerprint"} or journal["candidate"] is None or candidate["fingerprint"] != journal["candidate"]["fingerprint"]:
            _fail("candidate_transaction_mismatch")
        return path, journal

    def _command(self, identity):
        identity = self._identity(identity)
        algorithm = _public_key(identity["public_key"])[2]
        caps = self._capabilities()
        if algorithm not in caps["user"]:
            _fail("required_user_signature_unavailable")
        trust = _read(self.config["known_hosts"], 1024 * 1024, secret=False)
        if hashlib.sha256(trust).hexdigest() != self._trust_digest:
            _fail("host_trust_changed")
        if hashlib.sha256(_read(self.trust_snapshot, 1024 * 1024)).hexdigest() != self._trust_digest:
            _fail("host_trust_snapshot_mismatch")
        options = [
            "KexAlgorithms=" + ",".join(caps["kex"]), "Ciphers=" + CIPHER,
            "HostKeyAlgorithms=" + ",".join(caps["hosts"]), "PubkeyAcceptedAlgorithms=" + algorithm,
            "StrictHostKeyChecking=yes", 'UserKnownHostsFile="' + str(self.trust_snapshot) + '"',
            "GlobalKnownHostsFile=none", "VerifyHostKeyDNS=no", "UpdateHostKeys=no",
            "ControlMaster=no", "ControlPersist=no", "IdentityAgent=none", "CertificateFile=/dev/null",
            "IdentitiesOnly=yes", "BatchMode=yes", "PreferredAuthentications=publickey",
            "PasswordAuthentication=no", "KbdInteractiveAuthentication=no", "GSSAPIAuthentication=no",
            "HostbasedAuthentication=no", "NumberOfPasswordPrompts=0", "ForwardAgent=no",
            "ForwardX11=no", "ClearAllForwardings=yes", "PermitLocalCommand=no", "Compression=no",
            "ConnectTimeout=15", "ConnectionAttempts=1",
        ]
        command = [self.ssh, "-F", "/dev/null", "-S", "none", "-v", "-T"]
        for option in options:
            command.extend(["-o", option])
        remote = " ".join(shlex.quote(value) for value in
                          ("/usr/bin/python3", self.config["node_helper"], "serve", "--state-dir", self.config["remote_state_dir"]))
        command.extend(["-p", str(self.config["port"]), "-l", self.config["user"], "-i",
                        str(self.directory / identity["identity"]), "--", self.config["host"], remote])
        return command

    def _run_request(self, identity, request):
        encoded = _json_bytes(request)
        if len(encoded) > 32768:
            _fail("request_too_large")
        code, output, diagnostic = _capture(self._command(identity), data=encoded, timeout=45)
        if not _verified_handshake(diagnostic, code):
            _fail("ssh_request_not_verified_outcome_unknown")
        response = _parse_json(output)
        if type(response.get("v")) is not int or response.get("v") != 1 or response.get("op") != request["op"] or "error" in response:
            _fail("remote_request_rejected")
        fields = {"v", "op", "active_fingerprint", "pending_fingerprint", "pending_txid", "last_txid"}
        if request["op"] == "probe":
            fields |= {"authenticated_fingerprint", "challenge", "txid"}
        if set(response) != fields:
            _fail("invalid_remote_status")
        for field in ("active_fingerprint", "pending_fingerprint"):
            value = response.get(field)
            if value is None and field == "pending_fingerprint":
                continue
            if not isinstance(value, str) or not FP.fullmatch(value):
                _fail("invalid_remote_status")
        for field in ("pending_txid", "last_txid"):
            value = response.get(field)
            if value is not None and (not isinstance(value, str) or not TXID.fullmatch(value)):
                _fail("invalid_remote_status")
        if (response.get("pending_fingerprint") is None) != (response.get("pending_txid") is None):
            _fail("invalid_remote_status")
        return response

    def add(self, txid, candidate):
        _, journal = self._candidate(txid, candidate)
        response = self._run_request(journal["old"], {"v": 1, "op": "stage", "txid": txid,
                                     "old_fingerprint": journal["old"]["fingerprint"],
                                     "candidate_public_key": journal["candidate"]["public_key"]})
        if response["active_fingerprint"] != journal["old"]["fingerprint"] or response["pending_fingerprint"] != candidate["fingerprint"] or response["pending_txid"] != txid:
            _fail("remote_stage_mismatch")

    def _probe(self, txid, journal):
        challenge = secrets.token_hex(32)
        response = self._run_request(journal["candidate"], {"v": 1, "op": "probe", "txid": txid,
                                     "expected_fingerprint": journal["candidate"]["fingerprint"], "challenge": challenge})
        if response.get("challenge") != challenge or response.get("txid") != txid or response.get("authenticated_fingerprint") != journal["candidate"]["fingerprint"]:
            _fail("candidate_authentication_not_proven")
        pending = (response["pending_fingerprint"] == journal["candidate"]["fingerprint"] and
                   response["pending_txid"] == txid and response["active_fingerprint"] == journal["old"]["fingerprint"])
        active = response["active_fingerprint"] == journal["candidate"]["fingerprint"] and response.get("last_txid") == txid
        if not (pending or active):
            _fail("remote_candidate_state_mismatch")
        return response

    def probe(self, txid, candidate):
        path, journal = self._candidate(txid, candidate)
        self._probe(txid, journal)
        journal["verified"] = True
        self._save(path, journal)

    def activate(self, txid, candidate):
        path, journal = self._candidate(txid, candidate)
        if not journal["verified"]:
            _fail("candidate_not_verified")
        current = self._current()["fingerprint"]
        if current == journal["old"]["fingerprint"]:
            # A persisted earlier probe may be stale after downtime. Recheck
            # immediately before a first pointer change; never trust an agent.
            self._probe(txid, journal)
            self._save(self.directory / "current.json", {"v": 1, "identity": journal["candidate"]})
        elif current != candidate["fingerprint"]:
            _fail("active_identity_conflict")
        journal["activated"] = True
        self._save(path, journal)

    def retire(self, txid, candidate):
        path, journal = self._candidate(txid, candidate)
        if self.current_identity() != candidate["fingerprint"]:
            _fail("candidate_not_active")
        response = self._run_request(journal["candidate"], {"v": 1, "op": "retire", "txid": txid,
                                     "old_fingerprint": journal["old"]["fingerprint"],
                                     "candidate_fingerprint": candidate["fingerprint"]})
        if response["active_fingerprint"] != candidate["fingerprint"] or response["pending_fingerprint"] is not None or response.get("last_txid") != txid:
            _fail("remote_retirement_unconfirmed")
        journal["retired"] = True
        self._save(path, journal)

    def confirm(self, txid, candidate):
        path, journal = self._candidate(txid, candidate)
        if not journal["retired"] or self.current_identity() != candidate["fingerprint"]:
            _fail("retirement_not_recorded")
        response = self._probe(txid, journal)
        if response["active_fingerprint"] != candidate["fingerprint"] or response["pending_fingerprint"] is not None or response.get("last_txid") != txid:
            _fail("remote_retirement_unconfirmed")
        journal["confirmed"] = True
        self._save(path, journal)
