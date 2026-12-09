#!/usr/bin/env python3
"""Native PQ identity rotation against a disposable, unprivileged SSH node.

Run from the repository root with a compiled OpenSSH 10.6p2 source directory:
    python3 tests/loopback_rotation.py --build-dir /absolute/openssh-build

Only 127.0.0.1 is contacted. Generated test files are removed and the temporary
listener is stopped on exit. The daemon forces this repository's bounded node
helper; it cannot run arbitrary requested commands. No installed daemon is
modified. Run in an isolated job: native SSH session children can use separate
process groups and could outlive listener cleanup after a hung helper.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from naza_rotation.controller import Controller
from naza_rotation.node import NodeStore, public_key
from naza_rotation.ssh import CIPHER, PQ_KEX, SSHBackend

PQ_SIGNATURE = "ssh-mldsa44-ed25519"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def configuration_path(path):
    value = str(Path(path).resolve())
    require(not any(c in value for c in ('"', "\\", "%", "$")) and
            all(32 <= ord(c) < 127 for c in value), "Unsupported test path spelling")
    return '"' + value + '"'


def native(command, *, data=None):
    environment = dict(os.environ, LC_ALL="C", LANG="C", SSH_ASKPASS_REQUIRE="never")
    environment.pop("SSH_AUTH_SOCK", None)
    environment.pop("SSH_ASKPASS", None)
    return subprocess.run(command, input=data, capture_output=True, text=True,
                          timeout=50, check=False, env=environment)


def generate(build, destination, key_type):
    result = native([str(build / "ssh-keygen"), "-q", "-t", key_type, "-N", "",
                     "-C", "disposable-naza-test", "-f", str(destination)])
    require(result.returncode == 0, "Native test-key generation failed")


def public(identity):
    return public_key(Path(str(identity) + ".pub").read_text())[0]


@contextmanager
def serve(build, directory, user, host_key, authorized, node_state, *, kex=PQ_KEX):
    directory.mkdir(mode=0o700)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    require(port >= 1024, "Expected an unprivileged local port")
    helper = ROOT / "naza_node.py"
    force = " ".join(shlex.quote(value) for value in
                     ("/usr/bin/python3", str(helper), "serve", "--state-dir", str(node_state)))
    config = directory / "sshd_config"
    config.write_text("\n".join([
        f"Port {port}", "AddressFamily inet", "ListenAddress 127.0.0.1",
        "PidFile " + configuration_path(directory / "sshd.pid"),
        "HostKey " + configuration_path(host_key),
        "AuthorizedKeysFile " + configuration_path(authorized),
        "SshdSessionPath " + configuration_path(build / "sshd-session"),
        "SshdAuthPath " + configuration_path(build / "sshd-auth"),
        "AllowUsers " + user, "PermitRootLogin no", "StrictModes yes",
        "PasswordAuthentication no", "KbdInteractiveAuthentication no",
        "PubkeyAuthentication yes", "AuthenticationMethods publickey",
        "HostbasedAuthentication no", "ExposeAuthInfo yes", "PermitUserEnvironment no",
        "PermitUserRC no", "ForceCommand " + force, "DisableForwarding yes",
        "X11Forwarding no", "PermitTTY no", "MaxAuthTries 2", "MaxSessions 1",
        "LoginGraceTime 10", "Compression no", "KexAlgorithms " + ",".join(kex),
        "Ciphers " + CIPHER, "HostKeyAlgorithms " + PQ_SIGNATURE,
        "PubkeyAcceptedAlgorithms " + PQ_SIGNATURE + ",ssh-ed25519",
        "LogLevel VERBOSE", "",
    ]))
    config.chmod(0o600)
    syntax = native([str(build / "sshd"), "-t", "-f", str(config)])
    require(syntax.returncode == 0, "Temporary daemon configuration failed: " + syntax.stderr[-2000:])
    log_path = directory / "sshd.log"
    with log_path.open("w") as log:
        daemon = subprocess.Popen([str(build / "sshd"), "-D", "-e", "-f", str(config)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=log, start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                require(daemon.poll() is None, "Temporary daemon exited: " + log_path.read_text()[-2000:])
                if f"Server listening on 127.0.0.1 port {port}" in log_path.read_text():
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("Loopback daemon did not become ready")
            yield port, log_path
        finally:
            try:
                os.killpg(daemon.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(daemon.pid, signal.SIGKILL)
                daemon.wait(timeout=5)


def backend_for(build, temporary, label, user, port, host_key, node_state, bootstrap):
    trust = temporary / (label + "_known_hosts")
    trust.write_text(f"[127.0.0.1]:{port} {public(host_key)}\n")
    trust.chmod(0o600)
    state = temporary / label
    config = {"host": "127.0.0.1", "port": port, "user": user, "known_hosts": str(trust),
              "node_helper": str(ROOT / "naza_node.py"), "remote_state_dir": str(node_state),
              "ssh_binary": str(build / "ssh"), "keygen_binary": str(build / "ssh-keygen"),
              "key_type": "mldsa44-ed25519"}
    backend = SSHBackend(config, state)
    backend.initialize(bootstrap)
    return backend, state, config


def rejected_old_identity(backend, identity):
    result = native(backend._command(identity), data='{"v":1,"op":"status"}\n')
    require(result.returncode != 0 and "Permission denied (publickey)" in result.stderr and
            'using "publickey".' not in result.stderr and not result.stdout.strip(),
            "Retired identity was not rejected during SSH authentication")


def node_snapshot(authorized, node_state):
    intent = node_state / "intent.json"
    return (authorized.read_bytes(), (node_state / "node.json").read_bytes(),
            intent.read_bytes() if intent.exists() else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--temp-parent", type=Path, default=Path.cwd())
    args = parser.parse_args()
    require(os.getuid() != 0 and os.geteuid() != 0, "Run as an unprivileged local account")
    user = pwd.getpwuid(os.getuid()).pw_name
    require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", user), "Unsupported local account name")
    build = args.build_dir.resolve()
    for name in ("ssh", "sshd", "sshd-session", "sshd-auth", "ssh-keygen"):
        binary = build / name
        require(binary.is_file() and os.access(binary, os.X_OK), "Missing native build executable: " + name)
        configuration_path(binary)
    require(Path("/usr/bin/python3").is_file(), "The node helper requires /usr/bin/python3")

    with tempfile.TemporaryDirectory(prefix="naza-loopback-", dir=args.temp_parent) as raw:
        temporary = Path(raw).resolve()
        host, wrong_host, bootstrap = (temporary / name for name in ("host", "wrong_host", "bootstrap"))
        generate(build, host, "mldsa44-ed25519")
        generate(build, wrong_host, "mldsa44-ed25519")
        generate(build, bootstrap, "ed25519")
        node_state, authorized = temporary / "node", temporary / "authorized_keys"
        node = NodeStore(node_state)
        node.initialize(authorized, public(bootstrap))
        initial_node = node_snapshot(authorized, node_state)
        when = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)

        with serve(build, temporary / "server", user, host, authorized, node_state) as (port, log):
            wrong, wrong_state, _ = backend_for(build, temporary, "wrong_pin", user, port,
                                                wrong_host, node_state, bootstrap)
            wrong_probe = native(wrong._command(wrong._current()), data='{"v":1,"op":"status"}\n')
            require(wrong_probe.returncode != 0 and "Host key verification failed" in wrong_probe.stderr and
                    'using "publickey".' not in wrong_probe.stderr and not wrong_probe.stdout.strip(),
                    "Wrong-pin rejection was not confirmed during SSH host authentication")
            with Controller(wrong_state, "loopback-wrong-pin", wrong, high_threshold_ppm=0) as controller:
                report = controller.run(now=when)
            require(report["outcome"] == "pending_retry" and report["phase"] == "KEY_STAGED" and
                    node_snapshot(authorized, node_state) == initial_node,
                    "Wrong host pin did not block authorization mutation")
            print("PASS: wrong host pin blocks remote staging")

            backend, state, config = backend_for(build, temporary, "controller", user, port,
                                                 host, node_state, bootstrap)
            old_identity = backend._current()
            with Controller(state, "loopback-native", backend, high_threshold_ppm=0) as controller:
                report = controller.run(now=when)
            if report["phase"] != "COMPLETE":
                # Only this disposable test daemon's diagnostics are shown; no
                # production credentials/configuration are present in this test.
                raise RuntimeError("Native rotation incomplete: " + json.dumps(report, sort_keys=True) +
                                   "\nLocal test daemon: " + log.read_text()[-4000:])
            active = backend._current()
            require(active["public_key"].startswith(PQ_SIGNATURE + " ") and
                    active["fingerprint"] != old_identity["fingerprint"],
                    "Native candidate did not become a distinct PQ identity")
            remote = node.handle({"v": 1, "op": "status"}, active["fingerprint"])
            require(remote["active_fingerprint"] == active["fingerprint"] and
                    remote["pending_fingerprint"] is None, "Node did not commit candidate")
            print("PASS: native PQ identity rotation with actual SSH_USER_AUTH proof")
            rejected_old_identity(backend, old_identity)
            print("PASS: retired bootstrap identity is rejected by SSH authentication")

            before_retry = authorized.read_bytes()
            restarted = SSHBackend(config, state)
            with Controller(state, "loopback-native", restarted, high_threshold_ppm=0) as controller:
                again = controller.run(now=when)
                require(again["transaction_id"] == report["transaction_id"] and
                        again["randomizer"] == report["randomizer"] and
                        again["phase"] == "COMPLETE" and authorized.read_bytes() == before_retry,
                        "Same-day restart repeated rotation")
                tomorrow = controller.run(now=when + timedelta(days=1))
            require(tomorrow["phase"] == "COMPLETE" and
                    tomorrow["transaction_id"] != report["transaction_id"],
                    "Next day's PQ-to-PQ rotation failed")
            successor = restarted._current()
            require(successor["public_key"].startswith(PQ_SIGNATURE + " ") and
                    successor["fingerprint"] != active["fingerprint"],
                    "Next day's candidate did not become a distinct PQ identity")
            rejected_old_identity(restarted, active)
            print("PASS: restart preserves the daily decision; next day replaces the PQ identity")
            final_identity = restarted.active_identity_path()

        with serve(build, temporary / "classical_server", user, host, authorized, node_state,
                   kex=("curve25519-sha256",)) as (port, log):
            classical, classical_state, _ = backend_for(build, temporary, "classical_only", user,
                                                        port, host, node_state, final_identity)
            before = node_snapshot(authorized, node_state)
            with Controller(classical_state, "loopback-classical-only", classical, high_threshold_ppm=0) as controller:
                rejected = controller.run(now=when)
            require(rejected["outcome"] == "pending_retry" and rejected["phase"] == "KEY_STAGED" and
                    node_snapshot(authorized, node_state) == before and
                    "no matching key exchange" in log.read_text().lower(),
                    "Classical-only peer was not rejected during key exchange")
            print("PASS: classical-only peer is rejected before authorization mutation")

    print("Five native rotation cases passed; temporary daemons and test keys removed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        raise SystemExit(1)
