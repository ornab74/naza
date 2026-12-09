# Daily simulated signal and staged SSH key rotation

NAZA now has an additive controller for one configured SSH node. It evaluates
one stable randomized policy signal per local calendar day and can rotate the
node's **client user-authentication identity** when the signal is HIGH, an
operator reports a supported risk, or the managed identity reaches its age
limit. The controller verifies a fresh candidate connection before selecting
that identity and retiring the previous managed authorization.

The research prompt is retained exactly:

> signal high if key theft risk exists in our quantum simcaster futuretuned casting

The output distinguishes a simulation signal from an operator-reported risk.
It is not a theft detector, calibrated theft probability, future prediction,
quantum entropy measurement, or proof of stronger cryptography. Existing
`main.py` and `maintheft.py` system-metric/PennyLane scoring and model-history
AES rotation are separate and are not called by this controller.

## What runs once per day

A private 32-byte seed is obtained from the operating system's cryptographic
randomness source. HMAC-SHA-512 derives a domain-separated score for the exact
node identifier and calendar date. Four separately labeled palette values
(`cyan`, `amber`, `violet`, `silver`) describe that simulated run. They are not
independent physical entropy sources or secret-key material.

The daily score is an integer from 0 through 999,999. The example threshold,
900,000, selects approximately one tenth of daily scores as HIGH. This is a
randomized rotation policy, not a statement that theft has a ten-percent
probability. The deterministic daily derivation and persistent decision prevent
manual repeats or a restart from rerolling the same node/date.

Native `ssh-keygen` generates actual authentication keys independently. No score,
palette, model output, or simulator seed is passed to it. Python's
[secrets documentation](https://docs.python.org/3/library/secrets.html) explains
the operating-system randomness interface and its distinction from the
ordinary simulation-oriented `random` module.

The policy also contains:

- An explicit IANA timezone; the example uses `America/New_York`.
- A maximum managed identity age of 30 days, so LOW draws cannot postpone
  rotation indefinitely. The initial age starts when the controller first
  observes the bootstrap identity; it is not evidence of that key's original
  creation date.
- Supported operator reports: `key_exposure`, `revoked_key_use`, and
  `endpoint_integrity_alert`. These override a LOW draw without resampling.

There is at most one ordinary completed rotation per calendar day. Any explicit
report after that day's completed rotation remains HIGH and returns
`evidence_after_rotation_requires_review`; it is not claimed to be resolved.
The same risk category may describe a new incident, so repeated explicit reports
are treated conservatively. Evidence received after cutover or an uncertain
cutover attempt also remains flagged for review while the transaction finishes.
This bounded first version is not a complete incident-response system. Backward
clock movement is rejected, and changing the pinned node/timezone/threshold/age
policy requires an explicit migration rather than silently replacing state.

## Rotation transaction

| Durable phase | Meaning |
| --- | --- |
| `DECIDED` | The reason and transaction identifier have been persisted |
| `KEY_STAGED` | One candidate identity exists in private local transaction state |
| `REMOTE_ADDED` | Its public key has been staged in the managed authorization file |
| `NEW_KEY_VERIFIED` | A fresh connection has authenticated using the candidate |
| `ACTIVE_POINTER_COMMITTED` | The local active-identity pointer selects the candidate |
| `OLD_KEY_REMOVED` | The previous entry has been removed from the managed file |
| `COMPLETE` | Another fresh candidate connection confirms the resulting state |

The controller serializes operations with a local process lock and persists
decisions/phases in SQLite with durable synchronization. Backend operations are
idempotent by transaction identifier. A timeout can mean that an operation
succeeded but its response was lost; retry reconciles that transaction instead
of generating another key or blindly restoring an old file.

Before local cutover, a failure retains the old active identity. After cutover,
a retirement failure retains the new active identity and retries retirement.
It never automatically reverts to a key that may have been retired. Partial or
uncertain key-generation state fails explicitly instead of silently replacing
the candidate. Old private files are retained locally for controlled recovery;
they are not automatically erased or advertised as securely destroyed.

State deletion, restoration from an older snapshot, privileged local compromise,
and an untrusted system clock remain outside this local durability guarantee.
Independent controllers must not manage the same remote authorization slot.

## SSH protection and scope

The default new identity type is `mldsa44-ed25519`, whose wire signature name is
`ssh-mldsa44-ed25519`. A client/server version supporting that algorithm is
required. The adapter does not silently fall back. An explicit `ed25519`
configuration exists for compatibility tests and supported deployments; that
choice uses classical user signatures while still requiring hybrid PQ key
exchange. See the official [key-generation manual](https://man.openbsd.org/ssh-keygen.1).

Every node request requires an approved hybrid PQ key exchange and
`aes256-gcm@openssh.com`. A fresh session uses one explicit identity, disables
the agent, automatic certificates, connection sharing, forwarding, compression,
password methods and inherited SSH configuration, and requires an independently
enrolled host key. The helper's response must match a fresh challenge and the
candidate fingerprint. Raw SSH diagnostics and private paths are not printed in
the controller's reports.

The adapter stores a private snapshot of the enrolled `known_hosts` bytes and
uses that snapshot for every SSH request. The configured source file and the
snapshot must still match the enrolled digest. Changing either requires a
reviewed trust migration rather than silently accepting a new server key.

The node helper requires the authentication information supplied by
`sshd`'s `ExposeAuthInfo` through `SSH_USER_AUTH`. It checks the actual raw
public key used for the login before a request can stage or retire a key.
Generic SSH exit status zero is insufficient. These mechanisms are described in
the official [client](https://man.openbsd.org/ssh_config) and
[daemon](https://man.openbsd.org/sshd_config) manuals.

This first adapter supports a dedicated, unattended public-key-only account.
It does not inherit bastion, MFA, agent, or certificate workflows. Preserve
required controls on other accounts and use an explicit adapter for those paths.
The unattended private file must be usable without a passphrase; the current
adapter does not provide a hardware signer or password-unlocking service.

The helper manages one dedicated authorization file. It preserves its configured
`restrict` or `restrict,pty` option prefix across rotation and refuses unexpected
file changes. It does not edit other authorized-key files or replace server host
keys. Removing one managed entry does not revoke duplicates in another file,
`AuthorizedKeysCommand`, certificate trust, another account, or already
authenticated sessions. Completion means the **new independent connection**
works and the prior managed entry has been retired.

## Local simulation

The new modules use Python's standard library and native OpenSSH. They do not
require NAZA's model, PennyLane, or other application dependencies. Python 3.12
was used for local verification.

From the repository root:

```bash
python naza_rotate.py demo
python -m unittest discover -s tests -p 'test_rotation_*.py' -v
```

The demo uses disposable state and a clearly identified simulated backend. It
generates no SSH keys and makes no network or model calls. Its 14 assertions
cover a HIGH-driven rotation, one daily draw, controller restart, failures on
both sides of cutover, recovery of the same transaction, and an operator report
overriding a LOW score. These assertions exercise the controller; real SSH
authentication needs the separate native integration checks.

With the pinned OpenSSH source already compiled, run the native check using:

```bash
python3 tests/loopback_rotation.py --build-dir /ABSOLUTE/PATH/openssh-portable
```

The [rotation workflow](../.github/workflows/daily-key-rotation.yml) defines
separate unit/demo and native SSH jobs. The native job verifies official OpenSSH
tag `V_10_6_P2` against commit `d449e662b6b8b8cb20e852d8084c269af1c5e8f1`
before building it in the runner's temporary directory. Its daemon listens on
loopback for disposable tests; it does not install a global daemon or upload
runtime key artifacts. A workflow definition is not evidence of a passing run;
check the results for the exact commit being deployed.

If the runtime has no usable default temporary directory, set `TMPDIR` to an
existing writable directory before running the demo or tests.

## Provision a configured node

The repository supplies code and templates; no production node, daemon,
credential, or timer is configured merely by running the demo.

1. **Prepare the account and recovery path.** Use a dedicated account and keep
   an independent administrator/recovery route available. Install the reviewed
   NAZA source on the controller and node in a directory the runtime account
   cannot replace. Ensure Python and the required OpenSSH algorithms exist.
2. **Enroll the host identity.** Independently verify the node's host public key
   and place it in a dedicated `known_hosts` file. A network key scan alone does
   not establish trust.
3. **Prepare private local configuration.** Copy
   [rotation-config.json](../examples/rotation-config.json), replace the reserved
   `.invalid` example hostname and paths, and set mode `0600`, owned by the
   account running the controller. The state directory must be owner-private
   (`0700`). Configurations reject unknown/duplicate fields, invalid ranges,
   relative state/trust paths, oversized input and symlink files. Once enrolled,
   the backend pins its target/settings and the known-hosts content digest.
   Changing those requires a planned migration; editing the file during a retry
   is refused. Do not delete state as a shortcut to changing policy or trust.
4. **Initialize the local identity.** Run as the eventual controller account:

   ```bash
   python naza_rotate.py init \
     --config /etc/naza-rotation/config.json \
     --identity /ABSOLUTE/PATH/bootstrap_identity
   ```

   This copies the private identity into protected local state and derives its
   public key. It contacts no server and does not claim remote enrollment. With
   the example configuration, the public enrollment file is
   `/var/lib/naza-rotation/ssh/bootstrap/id_key.pub`. Transfer only that public
   file to the node through an authenticated administration path.
5. **Initialize the node helper locally on the node.** Ensure the remote state
   and `.ssh` parent directories are private and belong to the target account.
   The dedicated authorization file must not already exist. For example, as the
   node account:

   ```bash
   python /opt/naza/naza_node.py init \
     --state-dir /home/naza-node/.naza-node \
     --authorized-file /home/naza-node/.ssh/naza_authorized_keys \
     --public-key /ABSOLUTE/PATH/bootstrap.pub \
     --key-options restrict
   ```

6. **Stage the daemon policy for that dedicated account.** The daemon must use
   the managed authorization file, enforce actual public-key authentication,
   and enable `ExposeAuthInfo`. A narrowly scoped example is:

   ```text
   Match User naza-node
       AuthenticationMethods publickey
       ExposeAuthInfo yes
       AuthorizedKeysFile .ssh/naza_authorized_keys
       DisableForwarding yes
       PermitTTY no
       ForceCommand /usr/bin/python3 /opt/naza/naza_node.py serve --state-dir /home/naza-node/.naza-node
   ```

   The forced helper command limits this account to the bounded rotation
   protocol. Adjust the surrounding account policy through the normal
   administration process. Validate with the actual daemon's `sshd -t` and
   inspect effective `sshd -T -C ...` results before reloading its correct
   service. Do not replace an existing MFA-protected account configuration with
   this dedicated-account example.
7. **Run and inspect the controller.**

   ```bash
   python naza_rotate.py status --config /etc/naza-rotation/config.json
   python naza_rotate.py run --config /etc/naza-rotation/config.json
   ```

   `status` reads only local state and does not construct an SSH backend. `run`
   evaluates the current date or resumes a pending transaction. A LOW decision
   need not make any connection. A HIGH or age-due decision performs the staged
   native SSH workflow. Inspect the redacted JSON outcome; a partial operation
   is not reported as complete.

Report an actual operator-known risk explicitly when applicable:

```bash
python naza_rotate.py run --config /etc/naza-rotation/config.json --evidence key_exposure
```

The controller records this as **operator-reported risk**, not an independently
verified detector finding. No CLI argument can inject a live clock or manually
replace that date's score.

## Schedule and retries

The example [timer](../deploy/naza-rotation.timer) runs at **03:15 each day in
America/New_York**. Its `Persistent=true` setting catches up a missed activation
after downtime; it does not replay every missed day. The controller's own durable
date and lock enforce the daily decision rule. Calendar semantics are documented
in [systemd.timer](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html).

The [service](../deploy/naza-rotation.service) assumes code under `/opt/naza`,
private configuration under `/etc/naza-rotation`, and state under
`/var/lib/naza-rotation`, owned/accessed by `naza-rotation` as appropriate. It has
an owner-private umask, restricted filesystem writes, no new privileges, and
finite retry limits. Adapt and validate the templates for the actual OS; install
and enable them only after enrollment and a successful native connection test.
Termux/proot does not necessarily run systemd; another scheduler may invoke the
same `run` command, while the controller retains its daily/resume protections.

| CLI exit | Meaning | Template retry behavior |
| --- | --- | --- |
| `0` | Completed, already completed, LOW/no rotation, or local status success | Wait for next scheduled activation |
| `1` | Transaction remains pending after a backend failure | Retry after 60 seconds, at most three starts within ten minutes |
| `2` | Configuration, state, initialization, or local operation error | No automatic retry |
| `3` | A reported risk requires review after the daily rotation | No automatic retry; do not treat the risk as resolved |

The service does not terminate existing SSH sessions, distribute active identity
changes to arbitrary applications, prove that a key was never copied, or repair
a compromised endpoint. Applications integrating this backend must obtain its
current identity through `SSHBackend.active_identity_path()` for each newly
established connection. Other tools retaining an older private-key path will not
automatically follow the controller's committed pointer.
