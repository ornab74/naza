#!/usr/bin/env python3
"""Daily NAZA SSH identity rotation; no interactive-model imports."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_CONFIG_BYTES = 16384
EVIDENCE = ("key_exposure", "revoked_key_use", "endpoint_integrity_alert")
TOP_FIELDS = {"version", "node_id", "state_dir", "timezone", "high_threshold_ppm", "max_key_age_days", "ssh"}
SSH_REQUIRED = {"host", "user", "known_hosts", "node_helper", "remote_state_dir"}
SSH_OPTIONAL = {"port", "ssh_binary", "keygen_binary", "key_type"}


class ConfigurationError(ValueError):
    """A fixed nonsecret diagnostic code."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Do not reflect arbitrary arguments (possibly containing credentials).
        self.exit(2, '{"error":"invalid_arguments","hint":"use --help"}\n')


def _absolute(value):
    return (isinstance(value, str) and 0 < len(value) <= 4096 and
            Path(value).is_absolute() and ".." not in Path(value).parts and
            all(32 <= ord(character) <= 126 for character in value))


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ConfigurationError("duplicate_config_field")
        result[key] = value
    return result


def load_config(filename):
    """Read a bounded, owner-private, non-symlink configuration."""
    descriptor = None
    try:
        descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            raise ConfigurationError("config_type_or_size")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConfigurationError("config_must_be_owner_private")
        raw = bytearray()
        while len(raw) <= MAX_CONFIG_BYTES:
            chunk = os.read(descriptor, min(4096, MAX_CONFIG_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        if not raw or len(raw) > MAX_CONFIG_BYTES:
            raise ConfigurationError("config_type_or_size")
    except OSError:
        raise ConfigurationError("config_unavailable") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    try:
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ConfigurationError("invalid_config_number")))
    except (ValueError, UnicodeError, RecursionError) as error:
        if isinstance(error, ConfigurationError):
            raise
        raise ConfigurationError("invalid_config_json") from None
    if type(value) is not dict or set(value) != TOP_FIELDS or type(value["version"]) is not int or value["version"] != 1:
        raise ConfigurationError("invalid_config_schema")
    if (not isinstance(value["node_id"], str) or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value["node_id"])):
        raise ConfigurationError("invalid_node_id")
    if not _absolute(value["state_dir"]):
        raise ConfigurationError("absolute_state_directory_required")
    if (type(value["high_threshold_ppm"]) is not int or not 0 <= value["high_threshold_ppm"] <= 1_000_000 or
            type(value["max_key_age_days"]) is not int or not 1 <= value["max_key_age_days"] <= 365):
        raise ConfigurationError("invalid_rotation_policy")
    try:
        if not isinstance(value["timezone"], str) or len(value["timezone"]) > 128:
            raise ValueError
        ZoneInfo(value["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise ConfigurationError("invalid_timezone") from None
    ssh = value["ssh"]
    if (type(ssh) is not dict or not SSH_REQUIRED <= set(ssh) or
            set(ssh) - SSH_REQUIRED - SSH_OPTIONAL):
        raise ConfigurationError("invalid_ssh_schema")
    if any(not _absolute(ssh[name]) for name in ("known_hosts", "node_helper", "remote_state_dir")):
        raise ConfigurationError("absolute_ssh_paths_required")
    if any(not isinstance(ssh[name], str) or not ssh[name] or len(ssh[name]) > 255 or
           any(ord(character) < 33 or ord(character) > 126 for character in ssh[name])
           for name in ("host", "user")):
        raise ConfigurationError("invalid_ssh_target")
    if "port" in ssh and (type(ssh["port"]) is not int or not 1 <= ssh["port"] <= 65535):
        raise ConfigurationError("invalid_ssh_port")
    if ssh.get("key_type", "mldsa44-ed25519") not in ("mldsa44-ed25519", "ed25519"):
        raise ConfigurationError("unsupported_key_type")
    for field in ("ssh_binary", "keygen_binary"):
        if field in ssh and (not isinstance(ssh[field], str) or not ssh[field] or
                             not (_absolute(ssh[field]) or re.fullmatch(r"[A-Za-z0-9_.-]+", ssh[field]))):
            raise ConfigurationError("invalid_ssh_binary")
    return value


def _controller(config, backend):
    from naza_rotation.controller import Controller
    return Controller(config["state_dir"], config["node_id"], backend,
                      timezone=config["timezone"], high_threshold_ppm=config["high_threshold_ppm"],
                      max_key_age_days=config["max_key_age_days"])


def _backend(config):
    from naza_rotation.ssh import SSHBackend
    return SSHBackend(config["ssh"], Path(config["state_dir"]))


def _emit(value, *, stream=None):
    print(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False), file=stream or sys.stdout)


def _exit_code(report):
    if report.get("review_required") or report.get("outcome") == "evidence_after_rotation_requires_review":
        return 3
    if report.get("outcome") == "pending_retry":
        return 1
    return 0


def main(argv=None):
    parser = Parser(description="Daily randomized SSH identity rotation with durable staged recovery.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="run disposable simulations; no SSH or network")
    initialize = commands.add_parser("init", help="prepare local state; does not enroll the remote node")
    initialize.add_argument("--config", required=True)
    initialize.add_argument("--identity", required=True)
    run = commands.add_parser("run", help="evaluate/resume the configured node's daily rotation")
    run.add_argument("--config", required=True)
    run.add_argument("--evidence", choices=EVIDENCE, help="operator-reported risk; not a detector output")
    status = commands.add_parser("status", help="read local controller status without contacting SSH")
    status.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            from naza_rotation.demo import run_demo
            _emit(run_demo())
            return 0
        config = load_config(args.config)
        if args.command == "status":
            database = Path(config["state_dir"]) / "controller.sqlite"
            if not database.exists() and not database.is_symlink():
                _emit({"mode": "live", "outcome": "not_initialized", "network_contacted": False})
                return 0
            controller = _controller(config, None)
            try:
                report = controller.status()
            finally:
                controller.close()
            _emit({"mode": "live", "network_contacted": False, **report})
            return _exit_code(report)
        if args.command == "run" and not (Path(config["state_dir"]) / "ssh" / "current.json").is_file():
            raise ConfigurationError("local_initialization_required")
        backend = _backend(config)
        if args.command == "init":
            fingerprint = backend.initialize(Path(args.identity))
            controller = _controller(config, backend)
            controller.close()
            _emit({"mode": "live", "outcome": "initialized_local", "fingerprint": fingerprint,
                   "remote_enrollment": "required", "network_contacted": False})
            return 0
        controller = _controller(config, backend)
        try:
            report = controller.run(evidence=args.evidence)
        finally:
            controller.close()
        _emit({"mode": "live", **report})
        return _exit_code(report)
    except Exception as error:
        from naza_rotation.controller import ControllerError
        from naza_rotation.ssh import BackendError
        code = str(error) if isinstance(error, (ConfigurationError, ControllerError, BackendError)) else "operation_failed"
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", code):
            code = "operation_failed"
        _emit({"error": code}, stream=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
